"""Source-aware Markdown chunking and CJK-friendly FTS5 tokenization."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any

# Platform groupings for chunking strategy
REPO_PLATFORMS = {"github"}
NOTE_WEB_PLATFORMS = {"webdav", "web_fetch", "files"}
# All other platforms (gemini, ai_mode, chatgpt, claude_web, and agent CLI platforms)
# default to conversation turn/section chunking.

DEFAULT_MAX_CHARS = 1200
DEFAULT_MIN_CHARS = 120
DEFAULT_OVERLAP_CHARS = 150

_FRONTMATTER_RE = re.compile(r"\A---\s*\r?\n(.*?)\r?\n---\s*\r?\n?", re.DOTALL)
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff]+")


@dataclass(frozen=True)
class Chunk:
    conversation_id: int
    platform: str
    cid: str
    title: str
    file_path: str
    chunk_index: int
    heading: str
    source_url: str
    content: str
    content_hash: str
    char_count: int


def compute_content_hash(content: str, heading: str = "", title: str = "") -> str:
    """Stable SHA-256 hash used to skip unchanged chunks during incremental indexing."""
    h = hashlib.sha256()
    h.update(title.strip().encode("utf-8", errors="ignore"))
    h.update(b"\x00")
    h.update(heading.strip().encode("utf-8", errors="ignore"))
    h.update(b"\x00")
    h.update(content.strip().encode("utf-8", errors="ignore"))
    return h.hexdigest()


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Extract simple key: value YAML frontmatter without adding a PyYAML runtime dependency."""
    m = _FRONTMATTER_RE.match(text or "")
    if not m:
        return {}, text or ""
    raw_block = m.group(1)
    body = text[m.end() :]
    meta: dict[str, str] = {}
    for line in raw_block.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        k, v = line.split(":", 1)
        key = k.strip().lower()
        val = v.strip().strip('"').strip("'")
        if key and val:
            meta[key] = val
    return meta, body


def _resolve_source_url(meta: dict[str, str], file_path: str, chunk_index: int) -> str:
    for key in ("source_url", "url", "deepwiki_url", "link"):
        val = (meta.get(key) or "").strip()
        if val.startswith(("http://", "https://")):
            return f"{val}"
    if file_path:
        return f"{file_path}#chunk-{chunk_index}"
    return f"#chunk-{chunk_index}"


def _split_oversized_text(text: str, max_chars: int, overlap_chars: int) -> list[str]:
    """Split a long block by paragraphs, then lines/sentences, then hard window with overlap."""
    text = text.strip()
    if len(text) <= max_chars:
        return [text] if text else []

    paragraphs = [p.strip() for p in re.split(r"\n{2,}", text) if p.strip()]
    pieces: list[str] = []
    current = ""

    def flush() -> None:
        nonlocal current
        if current.strip():
            pieces.append(current.strip())
        current = ""

    for para in paragraphs:
        if len(para) <= max_chars:
            candidate = f"{current}\n\n{para}" if current else para
            if len(candidate) <= max_chars:
                current = candidate
            else:
                flush()
                if overlap_chars > 0 and pieces:
                    tail = pieces[-1][-overlap_chars:].strip()
                    if tail and len(tail) + len(para) + 2 <= max_chars:
                        current = f"{tail}\n\n{para}"
                    else:
                        current = para
                else:
                    current = para
            continue

        # Paragraph itself exceeds max_chars: split on sentence / newline boundaries first.
        flush()
        sentences = [s.strip() for s in re.split(r"(?<=[。！？；.!?;])\s+|\n+", para) if s.strip()]
        if len(sentences) <= 1:
            step = max(1, max_chars - overlap_chars)
            for start in range(0, len(para), step):
                part = para[start : start + max_chars].strip()
                if part:
                    pieces.append(part)
                if start + max_chars >= len(para):
                    break
            continue

        buf = ""
        for sent in sentences:
            if len(sent) > max_chars:
                if buf:
                    pieces.append(buf.strip())
                    buf = ""
                step = max(1, max_chars - overlap_chars)
                for start in range(0, len(sent), step):
                    part = sent[start : start + max_chars].strip()
                    if part:
                        pieces.append(part)
                    if start + max_chars >= len(sent):
                        break
                continue
            cand = f"{buf} {sent}" if buf else sent
            if len(cand) <= max_chars:
                buf = cand
            else:
                if buf:
                    pieces.append(buf.strip())
                tail = buf[-overlap_chars:].strip() if (overlap_chars > 0 and buf) else ""
                buf = f"{tail} {sent}".strip() if (tail and len(tail) + len(sent) + 1 <= max_chars) else sent
        if buf:
            pieces.append(buf.strip())

    flush()
    return pieces


def _parse_markdown_sections(body: str, max_level: int = 4) -> list[tuple[str, str]]:
    """Split markdown into (heading_path, text) sections tracking heading hierarchy."""
    sections: list[tuple[str, str]] = []
    stack: list[tuple[int, str]] = []
    lines: list[str] = []
    in_code = False

    def flush() -> None:
        nonlocal lines
        text = "\n".join(lines).strip()
        if text:
            heading_path = " > ".join(h for _, h in stack)
            sections.append((heading_path, text))
        lines = []

    for raw_line in body.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("```"):
            in_code = not in_code
            lines.append(raw_line)
            continue
        if not in_code:
            m = _HEADING_RE.match(raw_line)
            if m and len(m.group(1)) <= max_level:
                flush()
                level = len(m.group(1))
                title = m.group(2).strip()
                while stack and stack[-1][0] >= level:
                    stack.pop()
                stack.append((level, title))
                continue
        lines.append(raw_line)
    flush()
    return sections


def _chunk_conversation(body: str, max_chars: int, overlap_chars: int) -> list[tuple[str, str]]:
    """Chunk chat conversations by turn/heading boundaries (e.g., ## User / ## Assistant)."""
    sections = _parse_markdown_sections(body, max_level=3)
    if not sections:
        return [("", part) for part in _split_oversized_text(body, max_chars, overlap_chars)]

    out: list[tuple[str, str]] = []
    for heading, text in sections:
        # Keep heading prefix clear for retrieval context while splitting oversized turns.
        for part in _split_oversized_text(text, max_chars, overlap_chars):
            out.append((heading, part))
    return out


def _chunk_note_or_web(body: str, max_chars: int, overlap_chars: int, min_chars: int) -> list[tuple[str, str]]:
    """Chunk notes/web pages by heading hierarchy and paragraphs, merging tiny adjacent fragments."""
    sections = _parse_markdown_sections(body, max_level=4)
    if not sections:
        return [("", part) for part in _split_oversized_text(body, max_chars, overlap_chars)]

    merged: list[tuple[str, str]] = []
    for heading, text in sections:
        if (
            merged
            and len(merged[-1][1]) < min_chars
            and len(merged[-1][1]) + len(text) + 4 <= max_chars
            and (merged[-1][0] == heading or not heading)
        ):
            prev_h, prev_t = merged[-1]
            merged[-1] = (prev_h, f"{prev_t}\n\n{text}")
        else:
            merged.append((heading, text))

    out: list[tuple[str, str]] = []
    for heading, text in merged:
        for part in _split_oversized_text(text, max_chars, overlap_chars):
            out.append((heading, part))
    return out


def _chunk_repo(body: str, max_chars: int, overlap_chars: int) -> list[tuple[str, str]]:
    """Chunk repository summaries/docs by file & heading sections."""
    sections = _parse_markdown_sections(body, max_level=4)
    if not sections:
        return [("", part) for part in _split_oversized_text(body, max_chars, overlap_chars)]

    out: list[tuple[str, str]] = []
    for heading, text in sections:
        for part in _split_oversized_text(text, max_chars, overlap_chars):
            out.append((heading, part))
    return out


def chunk_document(
    *,
    conversation_id: int,
    platform: str,
    cid: str,
    title: str,
    file_path: str,
    markdown_text: str,
    extra_meta: dict[str, Any] | None = None,
    max_chars: int = DEFAULT_MAX_CHARS,
    overlap_chars: int = DEFAULT_OVERLAP_CHARS,
    min_chars: int = DEFAULT_MIN_CHARS,
) -> list[Chunk]:
    """Split a Markdown document into metadata-rich chunks using source-specific strategy."""
    plat = (platform or "gemini").strip().lower()
    fm, body = parse_frontmatter(markdown_text or "")
    if isinstance(extra_meta, dict):
        for k in ("source_url", "url", "deepwiki_url"):
            if not fm.get(k) and isinstance(extra_meta.get(k), str) and extra_meta[k].strip():
                fm[k] = extra_meta[k].strip()

    body = body.strip()
    if not body:
        return []

    if plat in REPO_PLATFORMS:
        raw_chunks = _chunk_repo(body, max_chars=max_chars, overlap_chars=overlap_chars)
    elif plat in NOTE_WEB_PLATFORMS:
        raw_chunks = _chunk_note_or_web(
            body, max_chars=max_chars, overlap_chars=overlap_chars, min_chars=min_chars
        )
    else:
        raw_chunks = _chunk_conversation(body, max_chars=max_chars, overlap_chars=overlap_chars)

    chunks: list[Chunk] = []
    for idx, (heading, content) in enumerate(raw_chunks):
        text = content.strip()
        if not text:
            continue
        source_url = _resolve_source_url(fm, file_path, idx)
        content_hash = compute_content_hash(text, heading=heading, title=title)
        chunks.append(
            Chunk(
                conversation_id=int(conversation_id),
                platform=plat,
                cid=cid or "",
                title=title or "",
                file_path=file_path or "",
                chunk_index=len(chunks),
                heading=heading,
                source_url=source_url,
                content=text,
                content_hash=content_hash,
                char_count=len(text),
            )
        )
    return chunks


def tokenize_for_fts(text: str) -> str:
    """Expand CJK runs into overlapping bigrams + single chars so SQLite FTS5 unicode61 recalls Chinese well."""
    if not text:
        return ""

    def _expand_cjk(match: re.Match[str]) -> str:
        run = match.group(0)
        tokens: list[str] = []
        if len(run) == 1:
            tokens.append(run)
        else:
            for i in range(len(run) - 1):
                tokens.append(run[i : i + 2])
            if len(run) <= 8:
                tokens.extend(list(run))
        return " " + " ".join(tokens) + " "

    expanded = _CJK_RUN_RE.sub(_expand_cjk, text.lower())
    # Keep alphanumeric tokens and expanded CJK tokens separated by single spaces.
    cleaned = re.sub(r"[^\w\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff]+", " ", expanded)
    return " ".join(cleaned.split())


def build_fts_query(query: str) -> str:
    """Build a safe OR-based FTS5 MATCH expression from user query text."""
    tokenized = tokenize_for_fts(query)
    if not tokenized:
        return ""
    seen: set[str] = set()
    terms: list[str] = []
    for tok in tokenized.split():
        if not tok or tok in seen:
            continue
        seen.add(tok)
        escaped = tok.replace('"', '""')
        terms.append(f'"{escaped}"')
        if len(terms) >= 24:
            break
    return " OR ".join(terms)

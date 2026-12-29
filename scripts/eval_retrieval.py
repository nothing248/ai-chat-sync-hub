"""Retrieval evaluation script for A/B testing (Hit@5, average rank, MRR, latency).

Expected eval JSON format (list of items, or {"items": [...]}):
[
  {
    "id": "q1",
    "query": "如何防止 Gemini Cookie 过期？",
    "expected_ids": ["gemini_cookie_keepalive", "doc-001"],
    "platforms": []
  }
]
Each entry in `expected_ids` (or `expected_id`) matches against retrieved chunk's
`cid`, `conversation_id` (str), `title`, or `file_path` (substring/exact).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import statistics
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class _DeterministicFakeEmbedder:
    """Offline hash-based embedder strictly for smoke-testing the eval script without API keys."""

    provider_name = "fake"
    model_name = "fake-eval-hash-64"
    output_dim = 64

    def embed_texts(self, texts: list[str], *, task_type: str = "RETRIEVAL_DOCUMENT") -> list[list[float]]:
        out: list[list[float]] = []
        for text in texts:
            vec = [0.0] * self.output_dim
            tokens = [t for t in text.lower().replace("\n", " ").split() if t]
            for i in range(len(text) - 1):
                bi = text[i : i + 2].lower().strip()
                if bi:
                    tokens.append(bi)
            for tok in tokens:
                digest = hashlib.sha256(tok.encode("utf-8", errors="ignore")).digest()
                idx = digest[0] % self.output_dim
                sign = 1.0 if digest[1] % 2 == 0 else -1.0
                vec[idx] += sign
            norm = math.sqrt(sum(v * v for v in vec)) or 1.0
            out.append([v / norm for v in vec])
        return out


def _matches_expected(result: dict[str, Any], expected: list[str]) -> bool:
    exp_set = [str(e).strip().lower() for e in expected if str(e).strip()]
    if not exp_set:
        return False
    fields = [
        str(result.get("cid") or "").lower(),
        str(result.get("conversation_id") or "").lower(),
        str(result.get("title") or "").lower(),
        str(result.get("file_path") or "").lower(),
        str(result.get("source_url") or "").lower(),
    ]
    for e in exp_set:
        if any(e == f or (len(e) >= 4 and e in f) for f in fields):
            return True
    return False


def _load_eval_cases(path: Path) -> list[dict[str, Any]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        items = raw.get("items") or raw.get("cases") or []
    elif isinstance(raw, list):
        items = raw
    else:
        raise ValueError(f"Unsupported eval JSON format in {path}")
    cases: list[dict[str, Any]] = []
    for idx, it in enumerate(items, start=1):
        if not isinstance(it, dict):
            continue
        q = str(it.get("query") or it.get("question") or "").strip()
        exp = it.get("expected_ids")
        if exp is None and it.get("expected_id") is not None:
            exp = [it["expected_id"]]
        if exp is None and it.get("expected") is not None:
            exp = it["expected"] if isinstance(it["expected"], list) else [it["expected"]]
        exp_list = [str(x).strip() for x in (exp or []) if str(x).strip()]
        if not q or not exp_list:
            continue
        cases.append(
            {
                "id": str(it.get("id") or f"q{idx}"),
                "query": q,
                "expected_ids": exp_list,
                "platforms": it.get("platforms") or [],
            }
        )
    return cases


def _query_http(
    api_url: str,
    query: str,
    top_k: int,
    mode: str,
    platforms: list[str],
    cookie: str = "",
) -> dict[str, Any]:
    import httpx

    headers = {"Content-Type": "application/json"}
    if cookie:
        headers["Cookie"] = cookie
    url = api_url.rstrip("/") + "/api/retrieval/query"
    with httpx.Client(timeout=30.0) as client:
        resp = client.post(
            url,
            headers=headers,
            json={
                "query": query,
                "top_k": top_k,
                "mode": mode,
                "platforms": platforms,
            },
        )
        resp.raise_for_status()
        return resp.json()


def evaluate(
    eval_path: Path,
    *,
    top_k: int = 5,
    mode: str = "hybrid",
    api_url: str = "",
    cookie: str = "",
    use_fake_embedder: bool = False,
) -> dict[str, Any]:
    cases = _load_eval_cases(eval_path)
    if not cases:
        raise ValueError("No valid evaluation cases found.")

    provider = _DeterministicFakeEmbedder() if use_fake_embedder else None
    latencies: list[float] = []
    hits = 0
    hit_ranks: list[int] = []
    rr_scores: list[float] = []
    details: list[dict[str, Any]] = []
    degraded_count = 0

    from app.retrieval.search import retrieve

    for case in cases:
        t0 = time.perf_counter()
        if api_url:
            res = _query_http(api_url, case["query"], top_k, mode, case["platforms"], cookie=cookie)
        else:
            res = retrieve(
                case["query"],
                top_k=top_k,
                mode=mode,
                platforms=case["platforms"],
                provider=provider,
            )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        latencies.append(elapsed_ms)
        if res.get("degraded"):
            degraded_count += 1

        rank_found: int | None = None
        for r_idx, item in enumerate(res.get("results") or [], start=1):
            if _matches_expected(item, case["expected_ids"]):
                rank_found = r_idx
                break

        if rank_found is not None:
            hits += 1
            hit_ranks.append(rank_found)
            rr_scores.append(1.0 / rank_found)
        else:
            rr_scores.append(0.0)

        details.append(
            {
                "id": case["id"],
                "query": case["query"],
                "expected_ids": case["expected_ids"],
                "hit": rank_found is not None,
                "rank": rank_found,
                "mode_used": res.get("mode_used", mode),
                "degraded": bool(res.get("degraded")),
                "latency_ms": round(elapsed_ms, 2),
                "top_cids": [r.get("cid") for r in (res.get("results") or [])],
            }
        )

    total = len(cases)
    hit_rate = hits / total
    avg_rank = statistics.mean(hit_ranks) if hit_ranks else None
    mrr = statistics.mean(rr_scores) if rr_scores else 0.0
    lat_sorted = sorted(latencies)
    p95_idx = min(len(lat_sorted) - 1, max(0, math.ceil(len(lat_sorted) * 0.95) - 1))

    return {
        "eval_file": str(eval_path),
        "mode_requested": mode,
        "top_k": top_k,
        "total_queries": total,
        "hit_at_k": hits,
        "hit_rate": round(hit_rate, 4),
        "avg_rank_on_hits": round(avg_rank, 3) if avg_rank is not None else None,
        "mrr": round(mrr, 4),
        "avg_latency_ms": round(statistics.mean(latencies), 2),
        "p50_latency_ms": round(statistics.median(latencies), 2),
        "p95_latency_ms": round(lat_sorted[p95_idx], 2),
        "degraded_count": degraded_count,
        "details": details,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate thin retrieval layer (Hit@5, Avg Rank, Latency)")
    parser.add_argument("eval_file", type=Path, help="Path to evaluation JSON file")
    parser.add_argument("--top-k", type=int, default=5, help="Cutoff K (default: 5)")
    parser.add_argument("--mode", choices=["hybrid", "fts", "vector"], default="hybrid")
    parser.add_argument("--api-url", default="", help="Optional running server URL (e.g. http://127.0.0.1:8787)")
    parser.add_argument("--cookie", default="", help="Optional Cookie header for authenticated API calls")
    parser.add_argument("--fake-embedder", action="store_true", help="Use offline hash embedder (smoke test only)")
    parser.add_argument("--output", type=Path, default=None, help="Optional JSON report output path")
    args = parser.parse_args()

    report = evaluate(
        args.eval_file,
        top_k=args.top_k,
        mode=args.mode,
        api_url=args.api_url,
        cookie=args.cookie,
        use_fake_embedder=args.fake_embedder,
    )
    print(f"Eval file:       {report['eval_file']}")
    print(f"Mode / Top-K:    {report['mode_requested']} / {report['top_k']}")
    print(f"Queries:         {report['total_queries']} (degraded: {report['degraded_count']})")
    print(f"Hit@{report['top_k']}:          {report['hit_at_k']}/{report['total_queries']} ({report['hit_rate']*100:.1f}%)")
    avg_r = f"{report['avg_rank_on_hits']:.3f}" if report["avg_rank_on_hits"] is not None else "N/A"
    print(f"Avg rank (hits): {avg_r} | MRR: {report['mrr']:.4f}")
    print(
        f"Latency (ms):    avg={report['avg_latency_ms']} p50={report['p50_latency_ms']} p95={report['p95_latency_ms']}"
    )
    if args.output:
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Saved report to: {args.output}")


if __name__ == "__main__":
    main()

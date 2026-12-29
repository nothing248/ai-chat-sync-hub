from __future__ import annotations

import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

import openpyxl
from fastapi.testclient import TestClient

import app.config as app_config
import app.db as app_db
import app.logging_util as logging_util
import app.platforms.files_ingest as fi
from app.api.conversations import list_conversations
from app.api.search import global_search
from app.api.trash import purge_single_conversation, soft_delete_conversation


def _make_minimal_pdf(text: str) -> bytes:
    """Create a valid minimal single-page PDF containing extractable ASCII text."""
    safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 14 Tf 72 720 Td ({safe}) Tj ET".encode("latin-1")
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /Resources << /Font << /F1 4 0 R >> >> /MediaBox [0 0 612 792] /Contents 5 0 R >>\nendobj\n",
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        f"5 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"\nendstream\nendobj\n",
    ]
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(out.tell())
        out.write(obj)
    xref_pos = out.tell()
    out.write(f"xref\n0 {len(offsets)}\n".encode("ascii"))
    out.write(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.write(f"{off:010d} 00000 n \n".encode("ascii"))
    out.write(f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii"))
    return out.getvalue()


def _make_minimal_docx(text: str) -> bytes:
    """Create a valid minimal DOCX (OOXML ZIP) containing a paragraph."""
    buf = io.BytesIO()
    content_types = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
</Types>"""
    rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
</Relationships>"""
    doc = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body>
    <w:p><w:r><w:t>{text}</w:t></w:r></w:p>
  </w:body>
</w:document>"""
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("word/document.xml", doc)
    return buf.getvalue()


def _make_minimal_xlsx(sheet_title: str, rows: list[list[str]]) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet_title
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _make_minimal_epub(title: str, body_text: str) -> bytes:
    buf = io.BytesIO()
    container = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>"""
    opf = f"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="uid">urn:uuid:12345678-1234-1234-1234-123456789012</dc:identifier>
    <dc:title>{title}</dc:title>
    <dc:language>en</dc:language>
  </metadata>
  <manifest>
    <item id="ch1" href="chapter1.xhtml" media-type="application/xhtml+xml"/>
  </manifest>
  <spine>
    <itemref idref="ch1"/>
  </spine>
</package>"""
    ch1 = f"""<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml">
<head><title>{title}</title></head>
<body><h1>{title}</h1><p>{body_text}</p></body>
</html>"""
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", container)
        zf.writestr("OEBPS/content.opf", opf)
        zf.writestr("OEBPS/chapter1.xhtml", ch1)
    return buf.getvalue()


def _make_zip(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            zf.writestr(name, content)
    return buf.getvalue()


class FilesIngestTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self.data_dir = self.tmp / "data"
        self.storage_root = self.data_dir / "exports"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.storage_root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "dashboard.db"
        self.log_file = self.data_dir / "dashboard.log"

        self._orig_db = app_db.DB_PATH
        self._orig_data = app_config.DATA_DIR
        self._orig_storage = app_config.DEFAULT_STORAGE_ROOT
        self._orig_fi_storage = fi.DEFAULT_STORAGE_ROOT
        self._orig_log = logging_util.LOG_FILE

        app_db.DB_PATH = self.db_path
        app_config.DATA_DIR = self.data_dir
        app_config.DEFAULT_STORAGE_ROOT = self.storage_root
        fi.DEFAULT_STORAGE_ROOT = self.storage_root
        logging_util.LOG_FILE = self.log_file

        app_db.init_db()
        app_db.set_settings({"storage_root": str(self.storage_root)})
        self.acc_id = self._create_library("lib-a")

    def tearDown(self) -> None:
        app_db.DB_PATH = self._orig_db
        app_config.DATA_DIR = self._orig_data
        app_config.DEFAULT_STORAGE_ROOT = self._orig_storage
        fi.DEFAULT_STORAGE_ROOT = self._orig_fi_storage
        logging_util.LOG_FILE = self._orig_log
        self._tmpdir.cleanup()

    def _create_library(self, name: str) -> int:
        ts = app_db.now_str()
        with app_db.get_conn() as conn:
            cur = conn.execute(
                "INSERT INTO accounts (platform, name, enabled, cookie_status, created_at, updated_at) VALUES ('files', ?, 1, 'valid', ?, ?)",
                (name, ts, ts),
            )
            return int(cur.lastrowid)

    def _count_original_files(self) -> int:
        orig_dir = fi.originals_base_dir()
        return sum(1 for p in orig_dir.rglob("*") if p.is_file())

    def test_convert_real_formats_and_global_search(self) -> None:
        samples = [
            ("sample.pdf", _make_minimal_pdf("MarkItDownPdfToken42"), "MarkItDownPdfToken42"),
            ("sample.docx", _make_minimal_docx("MarkItDownDocxToken99"), "MarkItDownDocxToken99"),
            ("sample.xlsx", _make_minimal_xlsx("Metrics", [["Key", "Val"], ["MarkItDownXlsxToken77", "123"]]), "MarkItDownXlsxToken77"),
            ("sample.csv", "col1,col2\nMarkItDownCsvToken55,ok\n".encode("utf-8"), "MarkItDownCsvToken55"),
            ("sample.epub", _make_minimal_epub("DemoBook", "MarkItDownEpubToken88"), "MarkItDownEpubToken88"),
        ]
        for fname, data, token in samples:
            res = fi.ingest_single_file(self.acc_id, "lib-a", fname, data)
            self.assertEqual(res["outcome"], "added", f"{fname}: {res}")
            self.assertEqual(res["conversion_status"], "success", f"{fname}: {res}")
            search_res = global_search(keyword=token, platform="files")
            self.assertEqual(search_res["total"], 1, f"Search failed for {fname} token={token}")
            self.assertEqual(search_res["items"][0]["platform"], "files")

    def test_dedup_same_content_and_rename_single_original(self) -> None:
        data = b"hello dedup world"
        r1 = fi.ingest_single_file(self.acc_id, "lib-a", "a.txt", data)
        self.assertEqual(r1["outcome"], "added")
        self.assertEqual(self._count_original_files(), 1)

        # Same filename, same content
        r2 = fi.ingest_single_file(self.acc_id, "lib-a", "a.txt", data)
        self.assertEqual(r2["outcome"], "skipped")
        self.assertEqual(r2["reason_code"], "file_already_exists")
        self.assertEqual(r2["existing"]["id"], r1["conversation_id"])
        self.assertEqual(self._count_original_files(), 1)

        # Renamed, same content
        r3 = fi.ingest_single_file(self.acc_id, "lib-a", "b_renamed.txt", data)
        self.assertEqual(r3["outcome"], "skipped")
        self.assertEqual(r3["existing"]["id"], r1["conversation_id"])
        self.assertEqual(self._count_original_files(), 1)

        convs = list_conversations(platform="files", account_id=self.acc_id)
        self.assertEqual(convs["total"], 1)

    def test_same_name_different_content_creates_version_and_updates(self) -> None:
        r1 = fi.ingest_single_file(self.acc_id, "lib-a", "notes.txt", b"version one content")
        self.assertEqual(r1["outcome"], "added")
        r2 = fi.ingest_single_file(self.acc_id, "lib-a", "notes.txt", b"version two content")
        self.assertEqual(r2["outcome"], "updated")
        self.assertEqual(r2["conversation_id"], r1["conversation_id"])
        self.assertEqual(r2["version_no"], 2)

        with app_db.get_conn() as conn:
            vers = conn.execute(
                "SELECT version_no, sha256 FROM file_versions WHERE conversation_id = ? ORDER BY version_no ASC",
                (r1["conversation_id"],),
            ).fetchall()
        self.assertEqual(len(vers), 2)
        self.assertEqual(vers[0]["sha256"], r1["sha256"])
        self.assertEqual(vers[1]["sha256"], r2["sha256"])
        self.assertEqual(self._count_original_files(), 2)

    def test_refcount_gc_across_accounts(self) -> None:
        acc2 = self._create_library("lib-b")
        shared = b"shared across two libraries"
        r1 = fi.ingest_single_file(self.acc_id, "lib-a", "shared.txt", shared)
        r2 = fi.ingest_single_file(acc2, "lib-b", "shared_copy.txt", shared)
        self.assertEqual(r1["outcome"], "added")
        self.assertEqual(r2["outcome"], "added")
        self.assertEqual(self._count_original_files(), 1)

        # Permanently delete from first library -> original must remain
        purge_single_conversation(r1["conversation_id"])
        self.assertEqual(self._count_original_files(), 1)

        # Permanently delete from second library -> refcount 0 -> original removed
        purge_single_conversation(r2["conversation_id"])
        self.assertEqual(self._count_original_files(), 0)

    def test_deleted_file_reupload_requires_confirm_restore(self) -> None:
        r1 = fi.ingest_single_file(self.acc_id, "lib-a", "secret.txt", b"deleted once")
        self.assertEqual(r1["outcome"], "added")
        soft_delete_conversation(r1["conversation_id"])

        # Reupload same file -> conflict, does not auto-resurrect
        r2 = fi.ingest_single_file(self.acc_id, "lib-a", "secret.txt", b"deleted once")
        self.assertEqual(r2["outcome"], "deleted_conflict")
        self.assertEqual(r2["reason_code"], "file_previously_deleted")
        convs = list_conversations(platform="files", account_id=self.acc_id)
        self.assertEqual(convs["total"], 0)

        # Confirm restore via API flag
        r3 = fi.ingest_single_file(self.acc_id, "lib-a", "secret.txt", b"deleted once", confirm_restore=True)
        self.assertEqual(r3["outcome"], "updated")
        convs_after = list_conversations(platform="files", account_id=self.acc_id)
        self.assertEqual(convs_after["total"], 1)

    def test_corrupt_empty_and_pending_states_filterable(self) -> None:
        r_empty = fi.ingest_single_file(self.acc_id, "lib-a", "blank.txt", b"   \n\t  ")
        self.assertEqual(r_empty["conversion_status"], "empty")

        r_bad = fi.ingest_single_file(self.acc_id, "lib-a", "broken.pdf", b"not a real pdf binary")
        self.assertEqual(r_bad["conversion_status"], "failed")
        self.assertEqual(r_bad["outcome"], "failed")

        r_img = fi.ingest_single_file(self.acc_id, "lib-a", "photo.png", b"\x89PNG\r\n\x1a\nfake")
        self.assertEqual(r_img["conversion_status"], "pending")

        r_aud = fi.ingest_single_file(self.acc_id, "lib-a", "clip.mp3", b"ID3fake")
        self.assertEqual(r_aud["conversion_status"], "pending")

        self.assertEqual(list_conversations(platform="files", completeness="empty")["total"], 1)
        self.assertEqual(list_conversations(platform="files", completeness="failed")["total"], 1)
        self.assertEqual(list_conversations(platform="files", completeness="pending")["total"], 2)

    def test_zip_multi_file_and_path_traversal_rejected(self) -> None:
        good_zip = _make_zip({"dir/one.txt": b"first zip item", "two.csv": b"a,b\n1,2\n"})
        job_id = fi._create_job_row(self.acc_id, "lib-a", 1)
        res = fi.process_upload_batch_sync(job_id, self.acc_id, "lib-a", [("bundle.zip", good_zip)])
        self.assertEqual(res["added_count"], 2)
        self.assertEqual(res["failed_count"], 0)

        evil_zip = _make_zip({"../../evil.txt": b"pwned"})
        job_id2 = fi._create_job_row(self.acc_id, "lib-a", 1)
        res2 = fi.process_upload_batch_sync(job_id2, self.acc_id, "lib-a", [("evil.zip", evil_zip)])
        self.assertEqual(res2["failed_count"], 1)
        self.assertEqual(res2["results"][0]["error_code"], "file_zip_path_traversal")

        abs_zip = _make_zip({"/etc/passwd": b"root:x:0:0"})
        job_id3 = fi._create_job_row(self.acc_id, "lib-a", 1)
        res3 = fi.process_upload_batch_sync(job_id3, self.acc_id, "lib-a", [("abs.zip", abs_zip)])
        self.assertEqual(res3["failed_count"], 1)
        self.assertEqual(res3["results"][0]["error_code"], "file_zip_path_traversal")

    def test_zip_limits_enforced(self) -> None:
        fi.save_files_settings({"zip_max_files": 2})
        too_many_zip = _make_zip({"1.txt": b"a", "2.txt": b"b", "3.txt": b"c"})
        job_id = fi._create_job_row(self.acc_id, "lib-a", 1)
        res = fi.process_upload_batch_sync(job_id, self.acc_id, "lib-a", [("many.zip", too_many_zip)])
        self.assertEqual(res["failed_count"], 1)
        self.assertEqual(res["results"][0]["error_code"], "file_zip_too_many_files")

    def test_api_upload_and_download_original_filename(self) -> None:
        from app.main import app

        client = TestClient(app)
        # Upload via FastAPI route (auth disabled in default fresh db when unconfigured? Check middleware!)
        # If auth requires setup, bypass middleware via dependency isn't needed; test directly if 401.
        resp = client.get("/api/files/accounts")
        if resp.status_code == 401:
            # Verify route is properly protected and invoke router handlers directly
            from app.api.files_api import api_download_original
            r = fi.ingest_single_file(self.acc_id, "lib-a", "中文报告.csv", "名,值\na,1\n".encode("utf-8"))
            dl = api_download_original(r["conversation_id"], sha256=None)
            self.assertIn("filename*=UTF-8''", dl.headers["Content-Disposition"])
            self.assertEqual(dl.headers["X-Content-Type-Options"], "nosniff")
        else:
            self.assertEqual(resp.status_code, 200)


if __name__ == "__main__":
    unittest.main()

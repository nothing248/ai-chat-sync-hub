"""Unit and integration tests for the thin retrieval layer (offline, fake embedder)."""
from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from app import config, db
from app.retrieval import chunking, embeddings, indexer, search


class FakeEmbedder:
    """Deterministic local embedder that tracks call count and texts without network access."""

    def __init__(self, *, dim: int = 32, model_name: str = "fake-embed-32") -> None:
        self.provider_name = "gemini"
        self.model_name = model_name
        self.output_dim = dim
        self.calls: list[list[str]] = []

    def embed_texts(self, texts: list[str], *, task_type: str = "RETRIEVAL_DOCUMENT") -> list[list[float]]:
        self.calls.append(list(texts))
        out: list[list[float]] = []
        for text in texts:
            vec = [0.0] * self.output_dim
            lowered = (text or "").lower()
            tokens = [t for t in lowered.replace("\n", " ").split() if t]
            for i in range(max(0, len(lowered) - 1)):
                bi = lowered[i : i + 2].strip()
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


class FailingEmbedder:
    def __init__(self, code: str = "retrieval_invalid_api_key", message: str = "bad key") -> None:
        self.provider_name = "gemini"
        self.model_name = "gemini-embedding-001"
        self.output_dim = 32
        self.code = code
        self.message = message

    def embed_texts(self, texts: list[str], *, task_type: str = "RETRIEVAL_DOCUMENT") -> list[list[float]]:
        raise embeddings.EmbeddingError(self.code, self.message, status_code=401)


class RetrievalLayerTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.data_dir = self.tmp_dir / "data"
        self.storage_root = self.data_dir / "exports"
        self.db_path = self.data_dir / "dashboard.db"

        self._patches = [
            mock.patch.object(config, "DATA_DIR", self.data_dir),
            mock.patch.object(config, "COOKIES_DIR", self.data_dir / "cookies"),
            mock.patch.object(config, "DB_PATH", self.db_path),
            mock.patch.object(config, "LOG_FILE", self.data_dir / "dashboard.log"),
            mock.patch.object(config, "DEFAULT_STORAGE_ROOT", self.storage_root),
            mock.patch.object(db, "DB_PATH", self.db_path),
        ]
        for p in self._patches:
            p.start()
        db.init_db()
        db.set_settings({"storage_root": str(self.storage_root)})

        with db.get_conn() as conn:
            ts = db.now_str()
            conn.execute(
                "INSERT INTO accounts (id, platform, name, created_at, updated_at) VALUES (1, 'gemini', 'acc-g', ?, ?)",
                (ts, ts),
            )
            conn.execute(
                "INSERT INTO accounts (id, platform, name, created_at, updated_at) VALUES (2, 'webdav', 'acc-w', ?, ?)",
                (ts, ts),
            )
            conn.execute(
                "INSERT INTO accounts (id, platform, name, created_at, updated_at) VALUES (3, 'web_fetch', 'acc-f', ?, ?)",
                (ts, ts),
            )
            conn.execute(
                "INSERT INTO accounts (id, platform, name, created_at, updated_at) VALUES (4, 'github', 'acc-gh', ?, ?)",
                (ts, ts),
            )

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def _add_doc(
        self,
        *,
        account_id: int,
        platform: str,
        cid: str,
        title: str,
        filename: str,
        content: str,
        extra_meta: dict | None = None,
    ) -> tuple[int, Path]:
        plat_dir = self.storage_root / platform / "acc"
        plat_dir.mkdir(parents=True, exist_ok=True)
        fp = plat_dir / filename
        fp.write_text(content, encoding="utf-8")
        ts = db.now_str()
        with db.get_conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO conversations (
                    platform, account_id, cid, title, file_path, conv_date, extra_meta,
                    first_synced_at, last_synced_at
                ) VALUES (?, ?, ?, ?, ?, '2026-12-29', ?, ?, ?)
                """,
                (
                    platform,
                    account_id,
                    cid,
                    title,
                    str(fp),
                    json.dumps(extra_meta or {}, ensure_ascii=False),
                    ts,
                    ts,
                ),
            )
            return int(cur.lastrowid), fp

    def test_source_specific_chunking_and_metadata(self) -> None:
        conv_md = (
            "## User\n如何防止 Gemini Cookie 过期？\n\n"
            "## Assistant\n定期调用 RotateCookies 并避免触发 DBSC 设备绑定。\n"
        )
        conv_chunks = chunking.chunk_document(
            conversation_id=10,
            platform="gemini",
            cid="g-10",
            title="Cookie Keepalive",
            file_path="/tmp/conv.md",
            markdown_text=conv_md,
        )
        self.assertEqual(len(conv_chunks), 2)
        self.assertEqual(conv_chunks[0].heading, "User")
        self.assertEqual(conv_chunks[1].heading, "Assistant")
        self.assertEqual(conv_chunks[0].source_url, "/tmp/conv.md#chunk-0")

        web_md = (
            "---\nurl: https://example.com/guide\ntitle: Guide\n---\n"
            "# Overview\n" + ("这是网页正文段落内容。" * 15) + "\n\n"
            "## Details\n" + ("更详细的实现细节和质量门禁。" * 15) + "\n"
        )
        web_chunks = chunking.chunk_document(
            conversation_id=11,
            platform="web_fetch",
            cid="wf-11",
            title="Guide",
            file_path="/tmp/web.md",
            markdown_text=web_md,
        )
        self.assertGreaterEqual(len(web_chunks), 2)
        self.assertEqual(web_chunks[0].source_url, "https://example.com/guide")
        self.assertIn("Overview", web_chunks[0].heading)
        self.assertIn("Details", web_chunks[1].heading)

        repo_md = (
            "---\ndeepwiki_url: https://deepwiki.com/org/repo\n---\n"
            "## Description\nA lightweight retrieval prototype.\n\n"
            "### Wiki Structure\n- Architecture\n- API\n"
        )
        repo_chunks = chunking.chunk_document(
            conversation_id=12,
            platform="github",
            cid="gh-12",
            title="org/repo",
            file_path="/tmp/repo.md",
            markdown_text=repo_md,
        )
        self.assertEqual(len(repo_chunks), 2)
        self.assertEqual(repo_chunks[0].source_url, "https://deepwiki.com/org/repo")
        self.assertIn("Wiki Structure", repo_chunks[1].heading)

    def test_incremental_index_reembeds_only_changed_chunk_and_handles_delete(self) -> None:
        conv_id, fp_conv = self._add_doc(
            account_id=1,
            platform="gemini",
            cid="conv-gemini-01",
            title="Cookie Keepalive",
            filename="c1.md",
            content="## User\n如何防止 Gemini Cookie 过期？\n\n## Assistant\n使用 RotateCookies 定时保活机制。\n",
        )
        self._add_doc(
            account_id=2,
            platform="webdav",
            cid="note-obsidian-01",
            title="SQLite Notes",
            filename="n1.md",
            content="# SQLite\nSQLite WAL 模式支持并发读写。\n\n## Hybrid\n结合 FTS5 全文检索和 RRF 融合排序。\n",
        )

        embedder = FakeEmbedder(dim=32)
        job1 = indexer.run_index_job(mode="incremental", provider=embedder)
        self.assertEqual(job1["status"], "completed")
        self.assertEqual(job1["embedded_chunks"], 4)
        self.assertEqual(job1["failed_chunks"], 0)
        status1 = indexer.get_retrieval_status()
        self.assertTrue(status1["is_complete"])
        self.assertEqual(status1["embedded_chunks"], 4)

        # Second identical incremental run must call embedder 0 times (idempotent)
        embedder.calls.clear()
        job2 = indexer.run_index_job(mode="incremental", provider=embedder)
        self.assertEqual(job2["status"], "completed")
        self.assertEqual(job2["embedded_chunks"], 0)
        self.assertEqual(job2["skipped_chunks"], 4)
        self.assertEqual(len(embedder.calls), 0)

        # Modify only the second turn of conv-gemini-01: only 1 chunk should be re-embedded
        fp_conv.write_text(
            "## User\n如何防止 Gemini Cookie 过期？\n\n## Assistant\n使用 RotateCookies 定时保活并监控 1PSIDTS。\n",
            encoding="utf-8",
        )
        embedder.calls.clear()
        job3 = indexer.run_index_job(mode="incremental", provider=embedder)
        self.assertEqual(job3["embedded_chunks"], 1)
        self.assertEqual(job3["skipped_chunks"], 3)
        self.assertEqual(sum(len(c) for c in embedder.calls), 1)

        # Soft-delete conv-gemini-01: chunks must disappear and never match retrieval
        with db.get_conn() as conn:
            conn.execute("UPDATE conversations SET deleted_at = ? WHERE id = ?", (db.now_str(), conv_id))
        job4 = indexer.run_index_job(mode="incremental", provider=embedder)
        self.assertEqual(job4["deleted_docs"], 1)
        res = search.retrieve("RotateCookies 保活", top_k=5, mode="hybrid", provider=embedder)
        self.assertNotIn("conv-gemini-01", [r["cid"] for r in res["results"]])
        res_fts = search.retrieve("RotateCookies 保活", top_k=5, mode="fts", provider=embedder)
        self.assertEqual(res_fts["total"], 0)

    def test_hybrid_rrf_fusion_and_platform_filter(self) -> None:
        self._add_doc(
            account_id=1,
            platform="gemini",
            cid="conv-gemini-01",
            title="Gemini Session",
            filename="c1.md",
            content="## User\nGemini Cookie 过期怎么办\n\n## Assistant\n使用 RotateCookies 保活机制。\n",
        )
        self._add_doc(
            account_id=2,
            platform="webdav",
            cid="note-obsidian-01",
            title="Retrieval Design",
            filename="n1.md",
            content="# Architecture\nSQLite WAL 模式配合 FTS5 全文检索和 RRF 融合。\n",
        )
        self._add_doc(
            account_id=3,
            platform="web_fetch",
            cid="web-fetch-01",
            title="Fetch Quality Gate",
            filename="w1.md",
            content="---\nurl: https://example.com/fetch\n---\n# Quality Gate\n网页抓取清洗与质量门禁规则。\n",
        )
        embedder = FakeEmbedder(dim=32)
        indexer.run_index_job(mode="incremental", provider=embedder)

        res = search.retrieve("FTS5 RRF 融合", top_k=5, mode="hybrid", provider=embedder)
        self.assertGreaterEqual(res["total"], 1)
        self.assertEqual(res["results"][0]["cid"], "note-obsidian-01")
        self.assertIsNotNone(res["results"][0]["vector_rank"])
        self.assertIsNotNone(res["results"][0]["fts_rank"])

        # Platform filter restricts results strictly to requested platform
        filtered = search.retrieve("FTS5", top_k=5, mode="hybrid", platforms=["gemini"], provider=embedder)
        for item in filtered["results"]:
            self.assertEqual(item["platform"], "gemini")

        # Pure RRF math check
        fused = search.rrf_fuse([(1, 0.9), (2, 0.8)], [(2, -10.0), (3, -5.0)], rrf_k=60)
        self.assertEqual(fused[0]["chunk_id"], 2)

    def test_missing_and_invalid_key_behavior_and_masking(self) -> None:
        self._add_doc(
            account_id=2,
            platform="webdav",
            cid="note-01",
            title="Test Note",
            filename="n1.md",
            content="# Title\n关于向量索引选型 SQLite BLOB。\n",
        )
        # Missing API key: vector mode must raise explicit error
        with self.assertRaises(embeddings.EmbeddingError) as ctx:
            search.retrieve("SQLite", mode="vector")
        self.assertEqual(ctx.exception.code, "retrieval_no_api_key")

        # Missing API key: hybrid mode explicitly reports degraded=True + warning_code
        res = search.retrieve("SQLite", mode="hybrid")
        self.assertTrue(res["degraded"])
        self.assertEqual(res["warning_code"], "retrieval_no_api_key")
        self.assertEqual(res["mode_used"], "fts")

        # Invalid API key during indexing marks chunks failed and job failed
        bad_embedder = FailingEmbedder()
        job = indexer.run_index_job(mode="incremental", provider=bad_embedder)
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["error_code"], "retrieval_invalid_api_key")
        self.assertGreater(job["failed_chunks"], 0)
        status = indexer.get_retrieval_status()
        self.assertFalse(status["is_complete"])
        self.assertEqual(status["failed_chunks"], 1)

        # Save key and verify masking never leaks full secret
        secret = "AIzaSyTestSecretKeyValue1234567890"
        pub = embeddings.save_retrieval_config({"api_key": secret, "model": "gemini-embedding-001"})
        self.assertTrue(pub["has_api_key"])
        self.assertNotIn(secret, json.dumps(pub))
        self.assertEqual(pub["api_key_masked"], "AIza****7890")

    def test_stop_requested_and_idempotent_rerun(self) -> None:
        for i in range(4):
            self._add_doc(
                account_id=2,
                platform="webdav",
                cid=f"note-{i}",
                title=f"Note {i}",
                filename=f"n{i}.md",
                content=f"# Heading {i}\n段落内容编号 {i} 测试停止与幂等重跑。\n",
            )
        embedder = FakeEmbedder(dim=32)
        job_id = indexer._create_job("incremental", False, "gemini", embedder.model_name)
        indexer._update_job(job_id, stop_requested=1)
        stopped_job = indexer.run_index_job(mode="incremental", provider=embedder, job_id=job_id)
        self.assertEqual(stopped_job["status"], "stopped")
        self.assertEqual(stopped_job["processed_docs"], 0)

        # Rerun cleanly completes all docs
        done_job = indexer.run_index_job(mode="incremental", provider=embedder)
        self.assertEqual(done_job["status"], "completed")
        self.assertEqual(done_job["embedded_chunks"], 4)

    def test_api_endpoints_and_eval_script(self) -> None:
        from app.main import app

        self._add_doc(
            account_id=1,
            platform="gemini",
            cid="conv-gemini-01",
            title="Cookie Keepalive",
            filename="c1.md",
            content="## User\nGemini Cookie 过期\n\n## Assistant\nRotateCookies 保活机制。\n",
        )
        self._add_doc(
            account_id=2,
            platform="webdav",
            cid="note-obsidian-01",
            title="SQLite Hybrid",
            filename="n1.md",
            content="# Hybrid\nSQLite WAL 模式与 FTS5 混合检索 RRF 融合。\n",
        )
        self._add_doc(
            account_id=3,
            platform="web_fetch",
            cid="web-fetch-01",
            title="Fetch Pipeline",
            filename="w1.md",
            content="# Fetch\nDeepWiki MCP 仓库摘要与质量门禁抓取。\n",
        )
        self._add_doc(
            account_id=4,
            platform="github",
            cid="repo-github-01",
            title="Files Ingest",
            filename="r1.md",
            content="## Summary\nMarkItDown 文件转换 SHA-256 去重。\n",
        )

        # Temporarily bypass auth middleware for isolated TestClient verification
        with mock.patch("app.main.is_auth_enabled", return_value=False):
            client = TestClient(app)
            r = client.get("/api/retrieval/status")
            self.assertEqual(r.status_code, 200)
            self.assertFalse(r.json()["config"]["has_api_key"])

            # Starting index without key must fail cleanly with 400
            r_start = client.post("/api/retrieval/index/start", json={"mode": "incremental"})
            self.assertEqual(r_start.status_code, 400)
            self.assertEqual(r_start.json()["detail"]["code"], "retrieval_no_api_key")

            # Config save masks key
            secret = "AIzaSyApiSecretDoNotEcho9876"
            r_cfg = client.put("/api/retrieval/config", json={"api_key": secret, "output_dim": 768})
            self.assertEqual(r_cfg.status_code, 200)
            self.assertNotIn(secret, r_cfg.text)
            self.assertEqual(r_cfg.json()["config"]["api_key_masked"], "AIza****9876")

            # Clear key
            r_del = client.delete("/api/retrieval/config/api-key")
            self.assertEqual(r_del.status_code, 200)
            self.assertFalse(r_del.json()["config"]["has_api_key"])

        # Index with fake embedder and run eval script
        indexer.run_index_job(mode="incremental", provider=FakeEmbedder(dim=64))
        from scripts.eval_retrieval import evaluate

        fixture = Path(__file__).resolve().parent / "fixtures" / "retrieval_eval_sample.json"
        report = evaluate(fixture, top_k=5, mode="hybrid", use_fake_embedder=True)
        self.assertEqual(report["total_queries"], 4)
        self.assertEqual(report["hit_at_k"], 4)
        self.assertEqual(report["hit_rate"], 1.0)
        self.assertIsNotNone(report["avg_rank_on_hits"])

    def test_retry_after_parsing_and_default_throttle_config(self) -> None:
        from datetime import datetime, timedelta, timezone
        from email.utils import format_datetime

        self.assertEqual(embeddings.DEFAULT_BATCH_SIZE, 20)
        self.assertEqual(embeddings.DEFAULT_MIN_BATCH_INTERVAL_SECONDS, 20.0)
        cfg = embeddings.load_retrieval_config()
        self.assertEqual(cfg.batch_size, 20)
        self.assertEqual(cfg.min_batch_interval_seconds, 20.0)

        self.assertEqual(embeddings.parse_retry_after("12"), 12.0)
        self.assertEqual(embeddings.parse_retry_after("3.5"), 3.5)
        self.assertIsNone(embeddings.parse_retry_after("-5"))
        self.assertIsNone(embeddings.parse_retry_after("not-a-date"))
        future = datetime.now(timezone.utc) + timedelta(seconds=30)
        parsed = embeddings.parse_retry_after(format_datetime(future, usegmt=True))
        self.assertIsNotNone(parsed)
        self.assertGreater(parsed, 15.0)
        self.assertLessEqual(parsed, 31.0)

        # Provider _map_http_error propagates Retry-After header
        prov = embeddings.GeminiEmbeddingProvider(api_key="test-key")
        err = prov._map_http_error(429, "quota exceeded", {"Retry-After": "9"})
        self.assertEqual(err.code, "retrieval_rate_limited")
        self.assertEqual(err.retry_after_seconds, 9.0)

        # Config update validates interval
        saved = embeddings.save_retrieval_config({"batch_size": 10, "min_batch_interval_seconds": 15})
        self.assertEqual(saved["batch_size"], 10)
        self.assertEqual(saved["min_batch_interval_seconds"], 15.0)
        with self.assertRaises(ValueError):
            embeddings.save_retrieval_config({"min_batch_interval_seconds": -1})

    def test_rate_limit_exponential_backoff_retry_after_and_waiting_status(self) -> None:
        self._add_doc(
            account_id=2,
            platform="webdav",
            cid="rl-doc-1",
            title="Rate Limit Recovery",
            filename="rl1.md",
            content="# Retry\n测试 429 指数退避与 Retry-After。\n",
        )
        delegate = FakeEmbedder(dim=32)
        responses: list[float | None | str] = [None, None, 7.0, "ok"]

        class FlakyRateLimitEmbedder:
            provider_name = "gemini"
            model_name = delegate.model_name
            output_dim = delegate.output_dim

            def __init__(self) -> None:
                self.attempts = 0

            def embed_texts(self, texts: list[str], *, task_type: str = "RETRIEVAL_DOCUMENT") -> list[list[float]]:
                step = responses[self.attempts]
                self.attempts += 1
                if step == "ok":
                    return delegate.embed_texts(texts, task_type=task_type)
                raise embeddings.EmbeddingError(
                    "retrieval_rate_limited",
                    "HTTP 429",
                    status_code=429,
                    retry_after_seconds=step,
                )

        sleeps: list[float] = []
        observed_statuses: list[dict] = []

        def fake_sleeper(seconds: float) -> None:
            sleeps.append(seconds)
            st = indexer.get_retrieval_status()
            active = st.get("active_job")
            self.assertIsNotNone(active)
            observed_statuses.append(dict(active))

        embedder = FlakyRateLimitEmbedder()
        job = indexer.run_index_job(
            mode="incremental",
            provider=embedder,
            sleeper=fake_sleeper,
            min_batch_interval_seconds=0.0,
            backoff_base_seconds=15.0,
            backoff_max_seconds=120.0,
            max_consecutive_failures=5,
        )

        self.assertEqual(embedder.attempts, 4)
        self.assertEqual(sleeps, [15.0, 30.0, 7.0])
        self.assertEqual([s["status"] for s in observed_statuses], ["waiting", "waiting", "waiting"])
        self.assertEqual([s["consecutive_failures"] for s in observed_statuses], [1, 2, 3])
        self.assertTrue(all(s["retry_after_at"] for s in observed_statuses))
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["consecutive_failures"], 0)
        self.assertEqual(job["embedded_chunks"], 1)
        self.assertEqual(job["failed_chunks"], 0)
        self.assertTrue(indexer.get_retrieval_status()["is_complete"])

    def test_rate_limit_circuit_breaker_and_idempotent_rerun_only_failed(self) -> None:
        embeddings.save_retrieval_config({"batch_size": 1})
        for i in range(3):
            self._add_doc(
                account_id=2,
                platform="webdav",
                cid=f"cb-{i}",
                title=f"CB Doc {i}",
                filename=f"cb{i}.md",
                content=f"# Doc {i}\n测试熔断与增量只补失败块 {i}。\n",
            )
        delegate = FakeEmbedder(dim=32)

        class Always429AfterOneEmbedder:
            provider_name = "gemini"
            model_name = delegate.model_name
            output_dim = delegate.output_dim

            def __init__(self) -> None:
                self.calls = 0

            def embed_texts(self, texts: list[str], *, task_type: str = "RETRIEVAL_DOCUMENT") -> list[list[float]]:
                self.calls += 1
                if self.calls == 1:
                    return delegate.embed_texts(texts, task_type=task_type)
                raise embeddings.EmbeddingError("retrieval_rate_limited", "HTTP 429", status_code=429)

        sleeps: list[float] = []
        flaky = Always429AfterOneEmbedder()
        job1 = indexer.run_index_job(
            mode="incremental",
            provider=flaky,
            sleeper=sleeps.append,
            min_batch_interval_seconds=0.0,
            backoff_base_seconds=15.0,
            backoff_max_seconds=120.0,
            max_consecutive_failures=5,
        )

        # 1 success + 5 consecutive 429s -> circuit breaker aborts job as failed
        self.assertEqual(flaky.calls, 6)
        self.assertEqual(sleeps, [15.0, 30.0, 60.0, 120.0])
        self.assertEqual(job1["status"], "failed")
        self.assertEqual(job1["error_code"], "retrieval_rate_limit_aborted")
        self.assertEqual(job1["embedded_chunks"], 1)
        self.assertEqual(job1["failed_chunks"], 1)
        status1 = indexer.get_retrieval_status()
        self.assertFalse(status1["is_complete"])
        self.assertEqual(status1["failed_chunks"], 1)

        # Rerun with healthy embedder: skips already-embedded doc 0, embeds only failed doc 1 + unvisited doc 2
        healthy = FakeEmbedder(dim=32)
        job2 = indexer.run_index_job(
            mode="incremental",
            provider=healthy,
            sleeper=lambda _s: None,
            min_batch_interval_seconds=0.0,
        )
        self.assertEqual(job2["status"], "completed")
        self.assertEqual(job2["skipped_chunks"], 1)
        self.assertEqual(job2["embedded_chunks"], 2)
        self.assertEqual(job2["failed_chunks"], 0)
        self.assertEqual(len(healthy.calls), 2)
        self.assertTrue(indexer.get_retrieval_status()["is_complete"])

    def test_batch_min_interval_throttling_and_stop_during_wait(self) -> None:
        embeddings.save_retrieval_config({"batch_size": 1})
        for i in range(2):
            self._add_doc(
                account_id=2,
                platform="webdav",
                cid=f"thr-{i}",
                title=f"Throttle {i}",
                filename=f"thr{i}.md",
                content=f"# Throttle {i}\n测试批次间隔节流 {i}。\n",
            )
        clock_now = [100.0]
        sleeps: list[float] = []

        def fake_clock() -> float:
            return clock_now[0]

        def fake_sleeper(seconds: float) -> None:
            sleeps.append(seconds)
            clock_now[0] += seconds

        embedder = FakeEmbedder(dim=32)
        job = indexer.run_index_job(
            mode="incremental",
            provider=embedder,
            clock=fake_clock,
            sleeper=fake_sleeper,
            min_batch_interval_seconds=20.0,
        )
        self.assertEqual(job["status"], "completed")
        self.assertEqual(sleeps, [20.0])

        # Stop requested while waiting for 429 backoff exits cleanly as stopped
        self._add_doc(
            account_id=2,
            platform="webdav",
            cid="stop-wait",
            title="Stop Wait",
            filename="sw.md",
            content="# Stop\n测试等待期间停止。\n",
        )
        jid = indexer._create_job("incremental", False, "gemini", "gemini-embedding-001")

        class Always429:
            provider_name = "gemini"
            model_name = "gemini-embedding-001"
            output_dim = 32

            def embed_texts(self, texts: list[str], *, task_type: str = "RETRIEVAL_DOCUMENT") -> list[list[float]]:
                raise embeddings.EmbeddingError("retrieval_rate_limited", "HTTP 429", status_code=429)

        def stop_on_sleep(_seconds: float) -> None:
            indexer._update_job(jid, stop_requested=1)

        stopped = indexer.run_index_job(
            mode="incremental",
            provider=Always429(),
            job_id=jid,
            sleeper=stop_on_sleep,
            min_batch_interval_seconds=0.0,
        )
        self.assertEqual(stopped["status"], "stopped")
        self.assertEqual(stopped["failed_chunks"], 0)
        self.assertFalse(indexer.get_retrieval_status()["is_complete"])


if __name__ == "__main__":
    unittest.main()

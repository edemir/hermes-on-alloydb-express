"""End-to-end provider lifecycle, API v2 checkpoint, and zero-GCS file sync tests."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import hermes_memory_alloydb
from hermes_memory_alloydb.provider import AlloyDBMemoryProvider


class FakeCursor:
    def __init__(self, pool: "FakePool") -> None:
        self._pool = pool
        self.description: list[tuple[str]] = []
        self._rows: list[tuple[Any, ...]] = []

    def __enter__(self) -> "FakeCursor":
        return self

    def __exit__(self, *args: Any) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        self._pool.executed.append((sql.strip(), params))
        norm = " ".join(sql.split()).upper()

        if self._pool.fail_on_checkpoint and "INSERT INTO HERMES_CHECKPOINTS" in norm:
            raise RuntimeError("simulated AlloyDB outage")

        if "SELECT COALESCE(MAX(SEQ_NO), 0)" in norm:
            sid = params[0]
            self.description = [("max",)]
            self._rows = [(self._pool.max_seq.get(sid, 0),)]
            return

        if "INSERT INTO HERMES_EVENTS" in norm:
            sid, seq_no = params[0], params[1]
            self._pool.max_seq[sid] = max(self._pool.max_seq.get(sid, 0), int(seq_no))
            ev_id = f"ev-{sid}-{seq_no}"
            self._pool.events.append((ev_id, params))
            self.description = [("event_id",)]
            self._rows = [(ev_id,)]
            return

        if "INSERT INTO HERMES_CHECKPOINTS" in norm:
            cp_id = f"cp-{len(self._pool.checkpoints) + 1}"
            self._pool.checkpoints.append((cp_id, params))
            self.description = [("checkpoint_id",)]
            self._rows = [(cp_id,)]
            return

        if "INSERT INTO HERMES_AGENT_FILES" in norm:
            rel_path, content = params[0], params[1]
            self._pool.files[rel_path] = content
            self.description = []
            self._rows = []
            return

        if "SELECT REL_PATH, CONTENT FROM HERMES_AGENT_FILES" in norm:
            self.description = [("rel_path",), ("content",)]
            self._rows = sorted(self._pool.files.items())
            return

        if "FROM HERMES_SESSIONS" in norm and norm.startswith("SELECT SESSION_ID"):
            self.description = [
                ("session_id",),
                ("platform",),
                ("title",),
                ("model",),
                ("message_count",),
                ("parent_session_id",),
                ("lineage_path",),
                ("summary",),
                ("started_at",),
                ("last_active_at",),
            ]
            self._rows = [
                ("sess-1", "telegram", "Deploy planning", "gemini-4-neon", 4, None, "sess_1", None, "2026-12-07T00:00:00Z", "2026-12-07T01:00:00Z")
            ]
            return

        if "FROM UNION_IDS U" in norm:
            self.description = [
                ("event_id",),
                ("session_id",),
                ("seq_no",),
                ("role",),
                ("tool_name",),
                ("created_at",),
                ("snippet",),
                ("rrf_score",),
                ("fts_rank",),
                ("trgm_rank",),
                ("bm25_rank",),
                ("semantic_rank",),
                ("semantic_distance",),
            ]
            self._rows = [
                ("ev-1", "sess-1", 2, "assistant", None, "2026-12-07T00:05:00Z", "Blue Bottle latte", 0.032, 1, 2, None, None, None)
            ]
            return

        if "SELECT EVENT_ID::TEXT AS EVENT_ID, SEQ_NO" in norm:
            self.description = [
                ("event_id",),
                ("seq_no",),
                ("turn_number",),
                ("role",),
                ("author_name",),
                ("tool_name",),
                ("tool_call_id",),
                ("content",),
                ("tool_calls",),
                ("created_at",),
            ]
            self._rows = [
                ("ev-1", 1, 1, "user", "alice", None, None, "I am out early", None, "2026-12-07T00:04:00Z"),
                ("ev-2", 2, 1, "assistant", None, None, None, "Ordering from Blue Bottle", None, "2026-12-07T00:05:00Z"),
            ]
            return

        if "_HERMES_RO_Q" in norm:
            self.description = [("total_events",)]
            self._rows = [(42,)]
            return

        self.description = []
        self._rows = []

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)


class FakeConn:
    def __init__(self, pool: "FakePool") -> None:
        self._pool = pool
        self.committed = False
        self.rolled_back = False

    def cursor(self) -> FakeCursor:
        return FakeCursor(self._pool)

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        self.rolled_back = True


class FakePool:
    def __init__(self) -> None:
        self.executed: list[tuple[str, Any]] = []
        self.events: list[tuple[str, Any]] = []
        self.checkpoints: list[tuple[str, Any]] = []
        self.files: dict[str, str] = {}
        self.max_seq: dict[str, int] = {}
        self.closed = False
        self.fail_on_checkpoint = False

    @contextmanager
    def connection(self) -> Iterator[FakeConn]:
        yield FakeConn(self)

    def close(self) -> None:
        self.closed = True


class TestAlloyDBMemoryProvider(unittest.TestCase):
    def _make_provider(
        self,
        pool: FakePool,
        *,
        dsn: str = "postgresql://sa@127.0.0.1:5432/postgres?connect_timeout=35",
    ) -> AlloyDBMemoryProvider:
        return AlloyDBMemoryProvider(
            pool_override=pool,
            secret_lookup=lambda k: dsn if k == "HERMES_ALLOYDB_DSN" else None,
            sync_inline_for_tests=True,
        )

    def test_register_returns_distinct_instances_for_multiplexed_gateways(self) -> None:
        registered: list[Any] = []
        skills: list[tuple[str, Path, str]] = []

        class FakeCtx:
            def register_memory_provider(self, prov: Any) -> None:
                registered.append(prov)

            def register_skill(self, name: str, path: Path, desc: str) -> None:
                skills.append((name, path, desc))

        hermes_memory_alloydb.register(FakeCtx())
        hermes_memory_alloydb.register(FakeCtx())

        self.assertEqual(len(registered), 2)
        self.assertIsNot(registered[0], registered[1])
        self.assertEqual(registered[0].name, "alloydb")
        self.assertEqual(skills, [])

    def test_is_available_does_no_network_io(self) -> None:
        pool = FakePool()
        no_dsn = AlloyDBMemoryProvider(pool_override=pool, secret_lookup=lambda _: None)
        self.assertFalse(no_dsn.is_available())
        self.assertEqual(pool.executed, [])

        with_dsn = self._make_provider(pool)
        self.assertTrue(with_dsn.is_available())
        self.assertEqual(pool.executed, [])

    def test_sync_turn_and_four_read_only_tools_work_without_rls_overhead(self) -> None:
        pool = FakePool()
        prov = self._make_provider(pool)
        with tempfile.TemporaryDirectory() as tmpdir:
            prov.initialize(
                "sess-1",
                hermes_home=tmpdir,
                platform="telegram",
                user_id="u-123",
                user_name="Alice",
            )
            self.assertEqual(prov._config.pool_min, 0)  # type: ignore[union-attr]
            self.assertGreaterEqual(prov._config.connect_timeout, 35)  # type: ignore[union-attr]
            self.assertIsNone(prov._config.gcs_bucket)  # type: ignore[union-attr]

            prov.on_turn_start(1, "hello", model="gemini-4-neon")
            prov.sync_turn(
                "I am out early",
                "Ordering from Blue Bottle",
                session_id="sess-1",
                messages=[
                    {"role": "user", "content": "I am out early"},
                    {"role": "assistant", "content": "Checking coffee preference", "tool_calls": [{"id": "tc1", "name": "alloydb_search_events"}]},
                    {"role": "tool", "name": "alloydb_search_events", "tool_call_id": "tc1", "content": "Blue Bottle"},
                    {"role": "assistant", "content": "Ordering from Blue Bottle"},
                ],
            )
            self.assertEqual(len(pool.events), 4)

            # Confirm zero RLS set_config overhead in dedicated single-owner mode
            rls_calls = [sql for sql, _ in pool.executed if "app.tenant_profile" in sql]
            self.assertEqual(rls_calls, [])

            # Verify all 4 Bitter-Lesson tools work and enforce READ ONLY transactions
            schemas = prov.get_tool_schemas()
            self.assertEqual(
                {s["name"] for s in schemas},
                {"alloydb_list_sessions", "alloydb_search_events", "alloydb_read_window", "alloydb_sql_query"},
            )

            s_out = json.loads(prov.handle_tool_call("alloydb_list_sessions", {"after": "7d"}))
            self.assertEqual(s_out["count"], 1)

            h_out = json.loads(prov.handle_tool_call("alloydb_search_events", {"query": "Blue Bottle"}))
            self.assertEqual(h_out["count"], 1)

            w_out = json.loads(prov.handle_tool_call("alloydb_read_window", {"session_id": "sess-1", "around_seq_no": 2}))
            self.assertEqual(w_out["returned_count"], 2)

            q_out = json.loads(prov.handle_tool_call("alloydb_sql_query", {"sql": "SELECT COUNT(*) AS total_events FROM hermes_events"}))
            self.assertEqual(q_out["rows"][0]["total_events"], 42)

            # Verify write SQL is blocked before touching DB
            bad_out = json.loads(prov.handle_tool_call("alloydb_sql_query", {"sql": "DELETE FROM hermes_events"}))
            self.assertIn("Read-only SQL policy violation", bad_out["error"])

            ro_calls = [sql for sql, _ in pool.executed if "SET LOCAL TRANSACTION READ ONLY" in sql]
            self.assertGreaterEqual(len(ro_calls), 4)

            prov.shutdown()
            self.assertTrue(pool.closed)

    def test_api_v2_pre_compress_checkpoint_works_on_subagent_and_fails_closed(self) -> None:
        pool = FakePool()
        prov = self._make_provider(pool)
        self.assertEqual(prov.pre_compress_checkpoint_api_version, 2)

        with tempfile.TemporaryDirectory() as tmpdir:
            prov.initialize("sub-sess-9", hermes_home=tmpdir, agent_context="subagent")

            # sync_turn is skipped for subagents per Hermes contract
            prov.sync_turn("u", "a", session_id="sub-sess-9")
            self.assertEqual(len(pool.events), 0)

            # on_pre_compress MUST still commit for subagent forks
            marker = prov.on_pre_compress(
                [{"role": "user", "content": "fact 1"}, {"role": "assistant", "content": "ack"}],
                require_checkpoint=True,
            )
            self.assertTrue(marker.startswith("alloydb_checkpoint:"))
            self.assertEqual(len(pool.checkpoints), 1)

            # Fail-closed: raise when DB fails
            pool.fail_on_checkpoint = True
            with self.assertRaises(RuntimeError):
                prov.on_pre_compress([{"role": "user", "content": "fact 2"}], require_checkpoint=True)

    def test_zero_gcs_agent_files_sync_and_hydrate_roundtrip(self) -> None:
        pool = FakePool()
        prov = self._make_provider(pool)

        with tempfile.TemporaryDirectory() as src_dir, tempfile.TemporaryDirectory() as dst_dir:
            src = Path(src_dir)
            (src / "SOUL.md").write_text("Be direct and sharp.", encoding="utf-8")
            (src / ".env").write_text("SECRET_KEY=never_sync_me", encoding="utf-8")
            (src / "memories").mkdir()
            (src / "memories" / "MEMORY.md").write_text("Server runs PG 18.", encoding="utf-8")
            (src / "skills" / "deploy").mkdir(parents=True)
            (src / "skills" / "deploy" / "SKILL.md").write_text("# Deploy skill", encoding="utf-8")
            # Oversized (>64 KB) file must be skipped
            (src / "skills" / "huge.md").write_text("X" * 70_000, encoding="utf-8")

            prov.initialize("s-files", hermes_home=src_dir)
            synced = prov._ledger.sync_agent_files_to_db(src)  # type: ignore[union-attr]
            self.assertEqual(synced, 3)
            self.assertNotIn(".env", pool.files)
            self.assertNotIn("skills/huge.md", pool.files)

            # Inject a malicious traversal path into DB to confirm hydrate blocks it
            pool.files["../escaped.txt"] = "pwned"

            hydrated = prov._ledger.hydrate_agent_files_from_db(dst_dir)  # type: ignore[union-attr]
            self.assertEqual(hydrated, 3)
            dst = Path(dst_dir)
            self.assertEqual((dst / "SOUL.md").read_text(encoding="utf-8"), "Be direct and sharp.")
            self.assertEqual((dst / "memories" / "MEMORY.md").read_text(encoding="utf-8"), "Server runs PG 18.")
            self.assertEqual((dst / "skills" / "deploy" / "SKILL.md").read_text(encoding="utf-8"), "# Deploy skill")
            self.assertFalse((dst.parent / "escaped.txt").exists())

    def test_live_smoke_runner_and_admin_migrate(self) -> None:
        from hermes_memory_alloydb.bootstrap_home import run_admin_migrate
        from hermes_memory_alloydb.config import AlloyDBConfig
        from hermes_memory_alloydb.db import AlloyDBPool
        from hermes_memory_alloydb.ledger import AlloyDBLedger
        from hermes_memory_alloydb.smoke_test import run_live_smoke

        pool = FakePool()
        dsn = "postgresql://admin@127.0.0.1:5432/postgres?connect_timeout=35"
        res = run_live_smoke(
            pool_override=pool,
            secret_lookup=lambda k: dsn if k == "HERMES_ALLOYDB_DSN" else None,
        )
        self.assertEqual(res["status"], "PASSED")
        self.assertTrue(res["checkpoint_marker"].startswith("alloydb_checkpoint:"))

        admin_pool = FakePool()
        db_pool = AlloyDBPool(AlloyDBConfig(dsn=dsn), pool_override=admin_pool)
        run_admin_migrate(
            db_pool,
            AlloyDBLedger(db_pool),
            runtime_role="sa-hermes-runtime@my-proj.iam",
            reset_schema=True,
        )
        sqls = [s for s, _ in admin_pool.executed]
        self.assertTrue(any("DROP TABLE IF EXISTS public.hermes_events CASCADE" in s for s in sqls))
        self.assertTrue(any('ALTER ROLE "sa-hermes-runtime@my-proj.iam" CONNECTION LIMIT 120' in s for s in sqls))
        self.assertTrue(any('GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.hermes_events TO "sa-hermes-runtime@my-proj.iam"' in s for s in sqls))
        # Reject unsafe role strings
        with self.assertRaises(ValueError):
            run_admin_migrate(db_pool, AlloyDBLedger(db_pool), runtime_role="bad; DROP TABLE x")

    def test_hydrate_sqlite_cache_rebuilds_sessions_idempotently(self) -> None:
        from dataclasses import dataclass
        from hermes_memory_alloydb.bootstrap_home import hydrate_sqlite_cache_from_db
        from hermes_memory_alloydb.config import AlloyDBConfig
        from hermes_memory_alloydb.db import AlloyDBPool
        from hermes_memory_alloydb.ledger import AlloyDBLedger

        @dataclass
        class FakeNewSession:
            session_id: str
            source: str
            model: str | None = None
            cwd: str | None = None
            parent_session_id: str | None = None
            session_key: str | None = None
            user_id: str | None = None
            display_name: str | None = None

        @dataclass
        class FakeNewMessage:
            role: str
            content: str
            timestamp: float | None = None
            tool_calls: tuple[Any, ...] = ()
            tool_name: str | None = None
            tool_call_id: str | None = None

        class FakeSessionsRepo:
            def __init__(self) -> None:
                self.rows: dict[str, dict[str, Any]] = {}

            def get(self, sid: str) -> Any:
                r = self.rows.get(sid)
                if r is None:
                    return None
                return type("Rec", (), {"message_count": r["message_count"]})()

            def create(self, spec: FakeNewSession) -> str:
                self.rows.setdefault(spec.session_id, {"spec": spec, "title": None, "message_count": 0})
                return spec.session_id

            def set_title(self, sid: str, title: str) -> bool:
                self.rows[sid]["title"] = title
                return True

        class FakeMessagesRepo:
            def __init__(self, sessions: FakeSessionsRepo) -> None:
                self._sessions = sessions
                self.batches: dict[str, list[FakeNewMessage]] = {}

            def append_batch(self, sid: str, msgs: list[FakeNewMessage]) -> None:
                self.batches.setdefault(sid, []).extend(msgs)
                self._sessions.rows[sid]["message_count"] += len(msgs)

        class FakeStore:
            def __init__(self) -> None:
                self.sessions = FakeSessionsRepo()
                self.messages = FakeMessagesRepo(self.sessions)
                self.closed = False

            def close(self) -> None:
                self.closed = True

        class ExportCursor(FakeCursor):
            def execute(self, sql: str, params: Any = None) -> None:
                self._pool.executed.append((sql.strip(), params))
                norm = " ".join(sql.split()).upper()
                if "FROM ( SELECT SESSION_ID, USER_ID" in norm:
                    self.description = [
                        ("session_id",), ("user_id",), ("user_name",), ("platform",),
                        ("gateway_session_key",), ("parent_session_id",),
                        ("title",), ("model",), ("cwd",), ("started_at",), ("last_active_at",),
                    ]
                    self._rows = [
                        ("sess-1", "u1", "Admin", "desktop", None, None, "First Chat", "google/gemini-4-neon", "/tmp", "2026-12-07T21:00:00+00:00", "2026-12-07T21:05:00+00:00"),
                    ]
                    return
                if "WHERE SESSION_ID = ANY(%S)" in norm:
                    self.description = [
                        ("session_id",), ("seq_no",), ("role",), ("tool_name",),
                        ("tool_call_id",), ("content",), ("tool_calls",), ("created_at",),
                    ]
                    self._rows = [
                        ("sess-1", 1, "user", None, None, "what can you do?", None, "2026-12-07T21:03:08+00:00"),
                        ("sess-1", 2, "assistant", None, None, "I can help!", [{"id": "tc1"}], "2026-12-07T21:03:09+00:00"),
                        ("sess-1", 3, "checkpoint", None, None, "internal marker", None, "2026-12-07T21:03:10+00:00"),
                    ]
                    return
                super().execute(sql, params)

        class ExportConn(FakeConn):
            def cursor(self) -> FakeCursor:
                return ExportCursor(self._pool)

        class ExportPool(FakePool):
            @contextmanager
            def connection(self) -> Iterator[FakeConn]:
                yield ExportConn(self)

        pool = ExportPool()
        dsn = "postgresql://sa@127.0.0.1:5432/postgres?connect_timeout=35"
        ledger = AlloyDBLedger(AlloyDBPool(AlloyDBConfig(dsn=dsn), pool_override=pool))
        fake_store = FakeStore()

        with tempfile.TemporaryDirectory() as tmpdir:
            s1, m1 = hydrate_sqlite_cache_from_db(
                ledger,
                tmpdir,
                store_opener=lambda _: (fake_store, FakeNewSession, FakeNewMessage),
            )
            self.assertEqual((s1, m1), (1, 2))  # skips 'checkpoint' row
            self.assertTrue(fake_store.closed)
            self.assertEqual(fake_store.sessions.rows["sess-1"]["title"], "First Chat")
            self.assertEqual(len(fake_store.messages.batches["sess-1"]), 2)
            self.assertEqual(fake_store.messages.batches["sess-1"][1].tool_calls, ({"id": "tc1"},))

            # Second run must be idempotent (0 duplicate messages)
            fake_store.closed = False
            s2, m2 = hydrate_sqlite_cache_from_db(
                ledger,
                tmpdir,
                store_opener=lambda _: (fake_store, FakeNewSession, FakeNewMessage),
            )
            self.assertEqual((s2, m2), (0, 0))
            self.assertEqual(len(fake_store.messages.batches["sess-1"]), 2)

    def test_hybrid_search_degradation_preserves_semantic_and_emits_telemetry(self) -> None:
        from hermes_memory_alloydb.config import AlloyDBConfig
        from hermes_memory_alloydb.db import AlloyDBPool
        from hermes_memory_alloydb.ledger import AlloyDBLedger

        class NoBM25Cursor(FakeCursor):
            def execute(self, sql: str, params: Any = None) -> None:
                self._pool.executed.append((sql.strip(), params))
                if "<@>" in sql:
                    raise RuntimeError("operator does not exist: text <@> unknown")
                if "FROM union_ids u" in sql:
                    self.description = [
                        ("event_id",),
                        ("session_id",),
                        ("seq_no",),
                        ("role",),
                        ("tool_name",),
                        ("created_at",),
                        ("snippet",),
                        ("rrf_score",),
                        ("fts_rank",),
                        ("trgm_rank",),
                        ("bm25_rank",),
                        ("semantic_rank",),
                        ("semantic_distance",),
                    ]
                    # Zero keyword/trigram overlap -> matched exclusively via semantic channel!
                    self._rows = [
                        ("ev-sem-1", "sess-9", 4, "user", None, "2026-12-07T00:05:00Z", "I love oat milk cortados", 0.0164, None, None, None, 1, 0.1823)
                    ]
                    return
                super().execute(sql, params)

        class NoBM25Conn(FakeConn):
            def cursor(self) -> FakeCursor:
                return NoBM25Cursor(self._pool)

        class NoBM25Pool(FakePool):
            @contextmanager
            def connection(self) -> Iterator[FakeConn]:
                yield NoBM25Conn(self)

        AlloyDBLedger.clear_bm25_cache()
        pool = NoBM25Pool()
        dsn = "postgresql://sa@127.0.0.1:5432/postgres?connect_timeout=35"
        prov = self._make_provider(pool, dsn=dsn)
        with tempfile.TemporaryDirectory() as tmpdir:
            Path(tmpdir, "alloydb.json").write_text(json.dumps({"enable_embeddings": True}), encoding="utf-8")
            prov.initialize("sess-9", hermes_home=tmpdir)

            with self.assertLogs("hermes_memory_alloydb.provider", level="INFO") as logs:
                out = json.loads(prov.handle_tool_call("alloydb_search_events", {"query": "beverage preference"}))

            self.assertEqual(out["channels_requested"], ["fts", "trgm", "bm25", "semantic"])
            self.assertEqual(out["channels_used"], ["fts", "trgm", "semantic"])
            self.assertEqual(len(out["fallback_reasons"]), 1)
            self.assertIn("fts+trgm+bm25+semantic", out["fallback_reasons"][0])
            self.assertEqual(out["count"], 1)
            self.assertEqual(out["hits"][0]["matched_channels"], ["semantic"])
            self.assertEqual(out["hits"][0]["semantic_rank"], 1)
            self.assertAlmostEqual(out["hits"][0]["semantic_distance"], 0.1823)
            self.assertGreaterEqual(out["elapsed_ms"], 0.0)
            self.assertTrue(
                any(
                    "[alloydb-tool] alloydb_search_events" in line
                    and "channels=fts,trgm,semantic" in line
                    and "semantic_hits=1" in line
                    for line in logs.output
                )
            )
            # Semantic search gets >=25s timeout without READ ONLY so cold google_ml gRPC never stalls
            sem_preambles = [sql for sql, _ in pool.executed if "SET LOCAL statement_timeout = 25000" in sql]
            self.assertGreaterEqual(len(sem_preambles), 1)
            self.assertFalse(any("READ ONLY" in sql for sql in sem_preambles))

            # Second search must skip the doomed BM25 probe via TTL cache (zero extra <@> attempts!)
            bm25_attempts_before = sum(1 for sql, _ in pool.executed if "<@>" in sql)
            out2 = json.loads(prov.handle_tool_call("alloydb_search_events", {"query": "morning drink"}))
            bm25_attempts_after = sum(1 for sql, _ in pool.executed if "<@>" in sql)
            self.assertEqual(bm25_attempts_after, bm25_attempts_before)
            self.assertEqual(out2["channels_used"], ["fts", "trgm", "semantic"])
            self.assertTrue(any("cached unavailable" in r for r in out2["fallback_reasons"]))

        # A brand-new AlloyDBLedger on the SAME DSN (new chat session) shares the BM25 TTL cache!
        cfg = AlloyDBConfig.resolve(
            env={"HERMES_ALLOYDB_DSN": dsn, "HERMES_ALLOYDB_EMBEDDING_MODEL": "gemini-embedding-001", "HERMES_ALLOYDB_ENABLE_EMBEDDINGS": "true"}
        )
        self.assertIsNotNone(cfg)
        self.assertEqual(cfg.embedding_dim, 3072)  # type: ignore[union-attr]
        pool2 = NoBM25Pool()
        ledger = AlloyDBLedger(AlloyDBPool(cfg, pool_override=pool2))  # type: ignore[arg-type]
        detailed = ledger.search_events_detailed("coffee")
        self.assertEqual(detailed["channels_used"], ["fts", "trgm", "semantic"])
        self.assertEqual(sum(1 for sql, _ in pool2.executed if "<@>" in sql), 0)

        # If BOTH BM25 and semantic fail, BM25 must NOT be retried a second time in the same call
        class NoBM25NoSemCursor(FakeCursor):
            def execute(self, sql: str, params: Any = None) -> None:
                self._pool.executed.append((sql.strip(), params))
                if "<@>" in sql:
                    raise RuntimeError("operator does not exist: text <@> text")
                if "public.embedding(" in sql:
                    raise RuntimeError("canceling statement due to statement timeout")
                super().execute(sql, params)

        class NoBM25NoSemConn(FakeConn):
            def cursor(self) -> FakeCursor:
                return NoBM25NoSemCursor(self._pool)

        class NoBM25NoSemPool(FakePool):
            @contextmanager
            def connection(self) -> Iterator[FakeConn]:
                yield NoBM25NoSemConn(self)

        AlloyDBLedger.clear_bm25_cache()
        pool3 = NoBM25NoSemPool()
        ledger3 = AlloyDBLedger(AlloyDBPool(cfg, pool_override=pool3))  # type: ignore[arg-type]
        with self.assertLogs("hermes_memory_alloydb.ledger", level="WARNING") as warn_logs:
            res3 = ledger3.search_events_detailed("coffee")
        self.assertEqual(res3["channels_used"], ["fts", "trgm"])
        self.assertEqual(sum(1 for sql, _ in pool3.executed if "<@>" in sql), 1)
        self.assertTrue(any("[alloydb-search]" in line for line in warn_logs.output))

        # Shared pool registry reuses the same pool per config key and cleans up via close_shared_pools
        from hermes_memory_alloydb.db import close_shared_pools

        close_shared_pools()
        sp1 = AlloyDBPool.get_shared(cfg)  # type: ignore[arg-type]
        sp2 = AlloyDBPool.get_shared(cfg)  # type: ignore[arg-type]
        self.assertIs(sp1, sp2)
        close_shared_pools()

    def test_in_db_embedding_batch_write_and_nonfatal_failure(self) -> None:
        class EmbedCursor(FakeCursor):
            def execute(self, sql: str, params: Any = None) -> None:
                if "UPDATE HERMES_EVENTS" in " ".join(sql.split()).upper() and "PUBLIC.EMBEDDING" in " ".join(sql.split()).upper():
                    self._pool.executed.append((sql.strip(), params))
                    if getattr(self._pool, "fail_embed", False):
                        raise RuntimeError("vertex quota exceeded")
                    self.description = [("event_id",)]
                    self._rows = [(eid,) for eid in (params[1] or [])]
                    return
                super().execute(sql, params)

        class EmbedConn(FakeConn):
            def cursor(self) -> FakeCursor:
                return EmbedCursor(self._pool)

        class EmbedPool(FakePool):
            def __init__(self, *, fail_embed: bool = False) -> None:
                super().__init__()
                self.fail_embed = fail_embed

            @contextmanager
            def connection(self) -> Iterator[FakeConn]:
                yield EmbedConn(self)

        # 1. Happy path: raw events commit first, then 1 batched public.embedding UPDATE runs
        ok_pool = EmbedPool(fail_embed=False)
        prov_ok = self._make_provider(ok_pool)
        with tempfile.TemporaryDirectory() as tmpdir:
            Path(tmpdir, "alloydb.json").write_text(json.dumps({"enable_embeddings": True}), encoding="utf-8")
            prov_ok.initialize("sess-emb", hermes_home=tmpdir)
            with self.assertLogs("hermes_memory_alloydb.ledger", level="INFO") as sync_logs:
                prov_ok.sync_turn("I drink oat milk cortados", "Noted!", session_id="sess-emb")

        embed_calls_ok = [s for s, _ in ok_pool.executed if "public.embedding(%s, left(content, 8000))::vector" in s]
        self.assertEqual(len(ok_pool.events), 2)
        self.assertEqual(len(embed_calls_ok), 1)  # Single batched UPDATE, not N serial calls!
        self.assertTrue(any("[alloydb-sync]" in line and "embedded=2" in line and "dim=768" in line for line in sync_logs.output))

        # 2. Failure path: raw events stay committed and WARNING is emitted
        fail_pool = EmbedPool(fail_embed=True)
        prov_fail = self._make_provider(fail_pool)
        with tempfile.TemporaryDirectory() as tmpdir:
            Path(tmpdir, "alloydb.json").write_text(json.dumps({"enable_embeddings": True}), encoding="utf-8")
            prov_fail.initialize("sess-emb-fail", hermes_home=tmpdir)
            with self.assertLogs("hermes_memory_alloydb.ledger", level="WARNING") as warn_logs:
                prov_fail.sync_turn("Raw event survives", "Ack", session_id="sess-emb-fail")

        self.assertEqual(len(fail_pool.events), 2)
        self.assertTrue(any("[alloydb-embed]" in line for line in warn_logs.output))

    def test_iceberg_auto_discovery_and_admin_registration(self) -> None:
        from unittest.mock import patch

        from hermes_memory_alloydb.bootstrap_home import run_admin_migrate
        from hermes_memory_alloydb.config import AlloyDBConfig
        from hermes_memory_alloydb.db import AlloyDBPool
        from hermes_memory_alloydb.ledger import AlloyDBLedger

        class IcebergCatalogCursor(FakeCursor):
            def execute(self, sql: str, params: Any = None) -> None:
                if "AM.AMNAME = 'ICEBERG'" in " ".join(sql.split()).upper():
                    self._pool.executed.append((sql.strip(), params))
                    self.description = [
                        ("table_schema",),
                        ("table_name",),
                        ("description",),
                        ("column_name",),
                        ("data_type",),
                    ]
                    self._rows = [
                        ("public", "iceberg_loop_traces", "Governed team loop traces; partitioned by dt_day.", "trace_id", "text"),
                        ("public", "iceberg_loop_traces", "Governed team loop traces; partitioned by dt_day.", "dt_day", "date"),
                        ("public", "iceberg_loop_traces", "Governed team loop traces; partitioned by dt_day.", "project_name", "text"),
                        ("public", "iceberg_loop_traces", "Governed team loop traces; partitioned by dt_day.", "outcome", "text"),
                        ("public", "iceberg_loop_traces", "Governed team loop traces; partitioned by dt_day.", "fix_summary", "text"),
                    ]
                    return
                super().execute(sql, params)

        class IcebergCatalogConn(FakeConn):
            def cursor(self) -> FakeCursor:
                return IcebergCatalogCursor(self._pool)

        class IcebergCatalogPool(FakePool):
            @contextmanager
            def connection(self) -> Iterator[FakeConn]:
                yield IcebergCatalogConn(self)

        AlloyDBLedger.clear_iceberg_cache()
        pool = IcebergCatalogPool()
        dsn = "postgresql://sa@127.0.0.1:5432/postgres?connect_timeout=35"
        prov = self._make_provider(pool, dsn=dsn)
        prov.initialize("sess-iceberg", platform="desktop")

        prompt = prov.system_prompt_block()
        self.assertIn("[Governed Institutional Memory — Shared Apache Iceberg Lakehouse]", prompt)
        self.assertIn("`public.iceberg_loop_traces`", prompt)
        self.assertIn("Governed team loop traces; partitioned by dt_day.", prompt)
        self.assertIn("dt_day (date)", prompt)
        self.assertIn("fix_summary (text)", prompt)

        # Second call hits class-level TTL cache (zero extra catalog queries)
        cat_queries_before = sum(1 for sql, _ in pool.executed if "am.amname = 'iceberg'" in sql)
        _ = prov.system_prompt_block()
        cat_queries_after = sum(1 for sql, _ in pool.executed if "am.amname = 'iceberg'" in sql)
        self.assertEqual(cat_queries_before, 1)
        self.assertEqual(cat_queries_after, 1)

        # Verify run_admin_migrate registers Iceberg table & rejects invalid URIs
        admin_pool = FakePool()
        db_pool = AlloyDBPool(AlloyDBConfig(dsn=dsn), pool_override=admin_pool)
        with patch.dict(
            "os.environ",
            {"HERMES_ALLOYDB_ICEBERG_TRACES_URI": "gs://team-bucket/iceberg/autonomous_loop_traces"},
        ):
            run_admin_migrate(db_pool, AlloyDBLedger(db_pool), runtime_role="sa-hermes-runtime@my-proj.iam")
        sqls = [s for s, _ in admin_pool.executed]
        self.assertTrue(any("USING iceberg WITH" in s and "gs://team-bucket/iceberg/autonomous_loop_traces" in s for s in sqls))
        self.assertTrue(any("COMMENT ON TABLE public.iceberg_loop_traces" in s for s in sqls))
        self.assertTrue(any('GRANT SELECT ON TABLE public.iceberg_loop_traces TO "sa-hermes-runtime@my-proj.iam"' in s for s in sqls))

        with patch.dict("os.environ", {"HERMES_ALLOYDB_ICEBERG_TRACES_URI": "gs://bad'quote"}):
            with self.assertRaises(ValueError):
                run_admin_migrate(db_pool, AlloyDBLedger(db_pool), runtime_role="sa-hermes-runtime@my-proj.iam")
        AlloyDBLedger.clear_iceberg_cache()

    def test_hydrate_normalizes_local_sessions_for_authority_and_delete_propagation(self) -> None:
        from unittest.mock import patch

        from hermes_memory_alloydb import _on_session_delete, register
        from hermes_memory_alloydb.bootstrap_home import _normalize_hydrated_session_fields
        from hermes_memory_alloydb.config import AlloyDBConfig
        from hermes_memory_alloydb.db import AlloyDBPool
        from hermes_memory_alloydb.ledger import AlloyDBLedger

        # Local/webapp sessions must hydrate as unrouted gui history owned by uid:<n>
        src, skey, uid = _normalize_hydrated_session_fields(
            {
                "session_id": "local-bb2acdd4b17ac999",
                "platform": "local",
                "gateway_session_key": "agent:main:local:bb2acdd4",
                "user_id": None,
            },
            owner_subject="uid:1000",
        )
        self.assertEqual((src, skey, uid), ("gui", None, "uid:1000"))

        # Desktop sessions with stale gateway_session_key also normalize cleanly
        src2, skey2, uid2 = _normalize_hydrated_session_fields(
            {
                "session_id": "local-8811e0bf",
                "platform": "desktop",
                "gateway_session_key": "agent:main:desktop:8811",
                "user_id": "auth:v1:[\"session-token\",\"\",\"owner\"]",
            },
            owner_subject="uid:1000",
        )
        self.assertEqual((src2, skey2, uid2), ("gui", None, "uid:1000"))

        # Messaging platforms keep their platform, session_key, and user_id intact
        src3, skey3, uid3 = _normalize_hydrated_session_fields(
            {
                "session_id": "tg-123",
                "platform": "telegram",
                "gateway_session_key": "agent:main:telegram:dm:42",
                "user_id": "telegram:42",
            },
            owner_subject="uid:1000",
        )
        self.assertEqual((src3, skey3, uid3), ("telegram", "agent:main:telegram:dm:42", "telegram:42"))

        # Ledger delete_sessions executes DELETE FROM hermes_sessions WHERE session_id = ANY(%s)
        pool = FakePool()
        dsn = "postgresql://sa@127.0.0.1:5432/postgres?connect_timeout=35"
        ledger = AlloyDBLedger(AlloyDBPool(AlloyDBConfig(dsn=dsn), pool_override=pool))
        deleted = ledger.delete_sessions(["local-a", "local-b", "local-a", ""])
        self.assertGreaterEqual(deleted, 0)
        self.assertTrue(
            any(
                "DELETE FROM hermes_sessions WHERE session_id = ANY(%s)" in sql
                and params == (["local-a", "local-b"],)
                for sql, params in pool.executed
            )
        )

        # Plugin register(ctx) registers the on_session_delete hook
        hooks: dict[str, Any] = {}

        class HookCtx:
            def __init__(self) -> None:
                self.providers: list[Any] = []

            def register_memory_provider(self, prov: Any) -> None:
                self.providers.append(prov)

            def register_hook(self, name: str, fn: Any) -> None:
                hooks[name] = fn

        ctx = HookCtx()
        register(ctx)
        self.assertEqual(len(ctx.providers), 1)
        self.assertIn("on_session_delete", hooks)

        # Archive events must NOT delete from AlloyDB; delete events DO delete
        with patch("hermes_memory_alloydb.AlloyDBLedger.delete_sessions") as mock_del, patch(
            "hermes_memory_alloydb.AlloyDBConfig.resolve",
            return_value=AlloyDBConfig(dsn=dsn),
        ), patch("hermes_memory_alloydb.AlloyDBPool.get_shared", return_value=AlloyDBPool(AlloyDBConfig(dsn=dsn), pool_override=pool)):
            _on_session_delete(session_id="local-keep", reason="archive")
            mock_del.assert_not_called()

            _on_session_delete(session_id="local-del", deleted_ids=["local-child"], reason="delete")
            mock_del.assert_called_once_with(["local-child", "local-del"])


if __name__ == "__main__":
    unittest.main()


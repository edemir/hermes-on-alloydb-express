"""End-to-end provider lifecycle, API v2 checkpoint, RLS, and zero-GCS file sync tests."""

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
            sid = params[1]
            self.description = [("max",)]
            self._rows = [(self._pool.max_seq.get(sid, 0),)]
            return

        if "INSERT INTO HERMES_EVENTS" in norm:
            sid, seq_no = params[1], params[2]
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
            tenant, rel_path, content = params[0], params[1], params[2]
            self._pool.files[(tenant, rel_path)] = content
            self.description = []
            self._rows = []
            return

        if "SELECT REL_PATH, CONTENT FROM HERMES_AGENT_FILES" in norm:
            tenant = params[0]
            self.description = [("rel_path",), ("content",)]
            self._rows = [
                (rp, content)
                for (t, rp), content in sorted(self._pool.files.items())
                if t == tenant
            ]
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
            ]
            self._rows = [
                ("ev-1", "sess-1", 2, "assistant", None, "2026-12-07T00:05:00Z", "Blue Bottle latte", 0.032)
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
        self.files: dict[tuple[str, str], str] = {}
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
        self.assertGreaterEqual(len(skills), 1)

    def test_is_available_does_no_network_io(self) -> None:
        pool = FakePool()
        no_dsn = AlloyDBMemoryProvider(pool_override=pool, secret_lookup=lambda _: None)
        self.assertFalse(no_dsn.is_available())
        self.assertEqual(pool.executed, [])

        with_dsn = self._make_provider(pool)
        self.assertTrue(with_dsn.is_available())
        self.assertEqual(pool.executed, [])

    def test_sync_turn_and_four_read_only_tools_enforce_rls(self) -> None:
        pool = FakePool()
        prov = self._make_provider(pool)
        with tempfile.TemporaryDirectory() as tmpdir:
            prov.initialize(
                "sess-1",
                hermes_home=tmpdir,
                platform="telegram",
                agent_identity="work-bot",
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

            # Verify RLS set_config was executed with tenant_profile='work-bot'
            rls_calls = [p for sql, p in pool.executed if "set_config('app.tenant_profile'" in sql]
            self.assertTrue(any(p == ("work-bot",) for p in rls_calls))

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
            prov.initialize("sub-sess-9", hermes_home=tmpdir, agent_context="subagent", agent_identity="coder")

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

            prov.initialize("s-files", hermes_home=src_dir, agent_identity="alpha")
            synced = prov._ledger.sync_agent_files_to_db(src)  # type: ignore[union-attr]
            self.assertEqual(synced, 3)
            self.assertNotIn(("alpha", ".env"), pool.files)
            self.assertNotIn(("alpha", "skills/huge.md"), pool.files)

            # Inject a malicious traversal path into DB to confirm hydrate blocks it
            pool.files[("alpha", "../escaped.txt")] = "pwned"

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
        run_admin_migrate(db_pool, AlloyDBLedger(db_pool), runtime_role="sa-hermes-runtime@my-proj.iam")
        sqls = [s for s, _ in admin_pool.executed]
        self.assertTrue(any('ALTER ROLE "sa-hermes-runtime@my-proj.iam" CONNECTION LIMIT 120' in s for s in sqls))
        self.assertTrue(any('GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.hermes_events TO "sa-hermes-runtime@my-proj.iam"' in s for s in sqls))
        # Reject unsafe role strings
        with self.assertRaises(ValueError):
            run_admin_migrate(db_pool, AlloyDBLedger(db_pool), runtime_role="bad; DROP TABLE x")


if __name__ == "__main__":
    unittest.main()

"""Security tests for the strict read-only SQL validator."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from hermes_memory_alloydb.sql_guard import ReadOnlySQLViolation, validate_read_only_sql


class TestReadOnlySQLGuard(unittest.TestCase):
    def test_allows_basic_select_and_wraps_limit(self) -> None:
        wrapped = validate_read_only_sql("SELECT session_id, title FROM hermes_sessions;", max_rows=50)
        self.assertTrue(wrapped.startswith("SELECT * FROM (SELECT session_id, title FROM hermes_sessions) AS _hermes_ro_q LIMIT 50"))

    def test_allows_cte_with_keywords_inside_strings_and_comments(self) -> None:
        sql = """
        -- This comment mentions DROP TABLE and DELETE safely
        WITH recent AS (
            SELECT session_id, content
              FROM hermes_events
             WHERE content LIKE '%DELETE FROM users%'
        )
        SELECT * FROM recent /* UPDATE hermes_events */
        """
        wrapped = validate_read_only_sql(sql, max_rows=25)
        self.assertIn("LIMIT 25", wrapped)

    def test_clamps_max_rows_ceiling(self) -> None:
        wrapped = validate_read_only_sql("SELECT 1", max_rows=99999)
        self.assertTrue(wrapped.endswith("LIMIT 500"))

    def test_rejects_dml_and_ddl(self) -> None:
        bad_queries = [
            "DELETE FROM hermes_events",
            "UPDATE hermes_sessions SET title = 'x'",
            "INSERT INTO hermes_sessions (session_id, tenant_profile) VALUES ('a', 'b')",
            "DROP TABLE hermes_events",
            "ALTER TABLE hermes_events ADD COLUMN x TEXT",
            "TRUNCATE hermes_events",
            "CREATE TABLE evil (id INT)",
            "COPY hermes_events TO '/tmp/out'",
            "DO $$ BEGIN PERFORM 1; END $$",
            "WITH d AS (DELETE FROM hermes_events RETURNING *) SELECT * FROM d",
        ]
        for q in bad_queries:
            with self.subTest(query=q):
                with self.assertRaises(ReadOnlySQLViolation):
                    validate_read_only_sql(q)

    def test_rejects_stacked_statements(self) -> None:
        with self.assertRaises(ReadOnlySQLViolation):
            validate_read_only_sql("SELECT 1; SELECT 2")

    def test_rejects_rls_bypass_and_dangerous_functions(self) -> None:
        dangerous = [
            "SELECT set_config('app.tenant_profile', 'other_user', true)",
            "SELECT pg_read_file('/etc/passwd')",
            "SELECT pg_sleep(60)",
            "SELECT lo_import('/etc/passwd')",
            "SELECT dblink('host=evil', 'SELECT 1')",
        ]
        for q in dangerous:
            with self.subTest(query=q):
                with self.assertRaises(ReadOnlySQLViolation):
                    validate_read_only_sql(q)

    def test_rejects_select_into_and_row_locks(self) -> None:
        with self.assertRaises(ReadOnlySQLViolation):
            validate_read_only_sql("SELECT * INTO tmp_copy FROM hermes_events")
        with self.assertRaises(ReadOnlySQLViolation):
            validate_read_only_sql("SELECT * FROM hermes_events FOR UPDATE")
        with self.assertRaises(ReadOnlySQLViolation):
            validate_read_only_sql("SELECT * FROM hermes_events FOR SHARE")

    def test_rejects_unterminated_quotes_and_comments(self) -> None:
        with self.assertRaises(ReadOnlySQLViolation):
            validate_read_only_sql("SELECT 'unterminated")
        with self.assertRaises(ReadOnlySQLViolation):
            validate_read_only_sql("SELECT /* unterminated")
        with self.assertRaises(ReadOnlySQLViolation):
            validate_read_only_sql("SELECT $$unterminated")


if __name__ == "__main__":
    unittest.main()

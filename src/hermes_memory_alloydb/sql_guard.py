"""Strict read-only SQL validator for the agent's `alloydb_sql_query` tool.

Defense-in-depth layer paired with PostgreSQL's `SET LOCAL TRANSACTION READ ONLY`,
`SET LOCAL statement_timeout`, and `FORCE ROW LEVEL SECURITY`.
"""

from __future__ import annotations

import re

ALLOWED_LEADING_KEYWORDS = frozenset({"SELECT", "WITH", "VALUES", "TABLE"})

FORBIDDEN_KEYWORDS = frozenset(
    {
        "INSERT",
        "UPDATE",
        "DELETE",
        "MERGE",
        "DROP",
        "ALTER",
        "CREATE",
        "TRUNCATE",
        "GRANT",
        "REVOKE",
        "COPY",
        "DO",
        "CALL",
        "EXECUTE",
        "PREPARE",
        "DEALLOCATE",
        "SET",
        "RESET",
        "BEGIN",
        "COMMIT",
        "ROLLBACK",
        "SAVEPOINT",
        "LOCK",
        "VACUUM",
        "ANALYZE",
        "CLUSTER",
        "REINDEX",
        "LISTEN",
        "NOTIFY",
        "UNLISTEN",
        "DISCARD",
        "SECURITY",
        "COMMENT",
        "IMPORT",
        "REFRESH",
    }
)

FORBIDDEN_FUNCTIONS = frozenset(
    {
        "set_config",
        "pg_read_file",
        "pg_read_binary_file",
        "pg_ls_dir",
        "pg_stat_file",
        "pg_terminate_backend",
        "pg_cancel_backend",
        "pg_reload_conf",
        "pg_rotate_logfile",
        "pg_sleep",
        "lo_import",
        "lo_export",
        "lo_unlink",
        "dblink",
        "dblink_exec",
        "dblink_connect",
    }
)

_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_FUNC_CALL_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(")


class ReadOnlySQLViolation(ValueError):
    """Raised when an agent-authored SQL query violates read-only policy."""


def _strip_comments_and_literals(sql: str) -> str:
    """Replace SQL comments and string/dollar-quoted literals with spaces.

    This prevents both false positives (keywords inside strings) and bypasses
    (semicolons or forbidden statements hidden after comments or weird quoting).
    """
    out: list[str] = []
    n = len(sql)
    i = 0
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""

        # Line comment: -- ... \n
        if ch == "-" and nxt == "-":
            i += 2
            while i < n and sql[i] != "\n":
                i += 1
            out.append(" ")
            continue

        # Block comment: /* ... */ (supports nesting as in PostgreSQL)
        if ch == "/" and nxt == "*":
            depth = 1
            i += 2
            while i < n and depth > 0:
                if i + 1 < n and sql[i] == "/" and sql[i + 1] == "*":
                    depth += 1
                    i += 2
                elif i + 1 < n and sql[i] == "*" and sql[i + 1] == "/":
                    depth -= 1
                    i += 2
                else:
                    i += 1
            if depth != 0:
                raise ReadOnlySQLViolation("Unterminated block comment in SQL query.")
            out.append(" ")
            continue

        # Single-quoted string literal ('...''...')
        if ch == "'":
            i += 1
            closed = False
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                raise ReadOnlySQLViolation("Unterminated string literal in SQL query.")
            out.append("''")
            continue

        # Dollar-quoted string literal ($tag$...$tag$)
        if ch == "$":
            m = re.match(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$", sql[i:])
            if m:
                tag = m.group(0)
                end_idx = sql.find(tag, i + len(tag))
                if end_idx == -1:
                    raise ReadOnlySQLViolation("Unterminated dollar-quoted literal in SQL query.")
                i = end_idx + len(tag)
                out.append("''")
                continue

        # Double-quoted identifier ("...")
        if ch == '"':
            i += 1
            closed = False
            while i < n:
                if sql[i] == '"':
                    if i + 1 < n and sql[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                raise ReadOnlySQLViolation("Unterminated quoted identifier in SQL query.")
            out.append(" IDENT ")
            continue

        out.append(ch)
        i += 1

    return "".join(out)


def validate_read_only_sql(sql: str, *, max_rows: int = 100) -> str:
    """Validate and wrap a single read-only PostgreSQL query.

    Returns a cleaned query wrapped in a row-capped outer `SELECT * FROM (...)`
    so even queries without `LIMIT` cannot stream unbounded result sets.
    """
    if not isinstance(sql, str) or not sql.strip():
        raise ReadOnlySQLViolation("SQL query must be a non-empty string.")

    cleaned = sql.strip()
    stripped = _strip_comments_and_literals(cleaned).strip()

    # Allow at most a single trailing semicolon; forbid stacked statements.
    if stripped.endswith(";"):
        stripped = stripped[:-1].rstrip()
        cleaned = cleaned.rstrip()
        if cleaned.endswith(";"):
            cleaned = cleaned[:-1].rstrip()

    if ";" in stripped:
        raise ReadOnlySQLViolation("Multiple SQL statements are not allowed.")

    tokens = _TOKEN_RE.findall(stripped)
    if not tokens:
        raise ReadOnlySQLViolation("SQL query contains no executable tokens.")

    first = tokens[0].upper()
    if first not in ALLOWED_LEADING_KEYWORDS:
        raise ReadOnlySQLViolation(
            f"Only read-only SELECT/WITH/VALUES/TABLE queries are allowed (got {first!r})."
        )

    upper_tokens = {t.upper() for t in tokens}
    forbidden_hit = upper_tokens & FORBIDDEN_KEYWORDS
    if forbidden_hit:
        raise ReadOnlySQLViolation(
            f"Forbidden SQL keyword(s) in read-only query: {', '.join(sorted(forbidden_hit))}."
        )

    # Disallow SELECT ... INTO (creates a table) and locking clauses (FOR UPDATE / FOR SHARE).
    if re.search(r"\bINTO\b", stripped, flags=re.IGNORECASE):
        raise ReadOnlySQLViolation("SELECT INTO is not allowed in read-only queries.")
    if re.search(r"\bFOR\s+(?:NO\s+KEY\s+)?(?:UPDATE|SHARE)\b", stripped, flags=re.IGNORECASE):
        raise ReadOnlySQLViolation("Row-locking clauses (FOR UPDATE/SHARE) are not allowed.")

    # Disallow dangerous admin/file/session-override functions (including set_config!).
    for fn_match in _FUNC_CALL_RE.finditer(stripped):
        fn_name = fn_match.group(1).lower()
        if fn_name in FORBIDDEN_FUNCTIONS:
            raise ReadOnlySQLViolation(
                f"Function {fn_name!r} is forbidden in read-only agent SQL queries."
            )

    clamped_rows = max(1, min(int(max_rows), 500))
    return f"SELECT * FROM ({cleaned}) AS _hermes_ro_q LIMIT {clamped_rows}"

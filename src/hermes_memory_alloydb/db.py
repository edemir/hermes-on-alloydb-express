"""Scale-to-zero-safe PostgreSQL 18 / AlloyDB Express connection pool & RLS helper."""

from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
from typing import Any, Iterator

from .config import AlloyDBConfig

logger = logging.getLogger(__name__)


class AlloyDBPool:
    """Lazy, bounded connection pool designed for AlloyDB Express physics.

    Invariants:
      - `min_size = 0`: idle pods hold zero connections so AlloyDB Express can
        auto-pause after 15 minutes of inactivity ($0 idle compute).
      - `max_size <= 10`: respects AlloyDB Express's 200 max_connections cap.
      - `connect_timeout >= 35`: rides out ~20s cold wakes cleanly without failing.
      - Lazy initialization: constructing the pool never touches the network.
      - Transaction-local RLS: every `transaction()` call sets
        `set_config('app.tenant_profile', tenant_profile, true)` before running
        any user or agent SQL.
    """

    def __init__(self, config: AlloyDBConfig, *, pool_override: Any = None) -> None:
        self._config = config
        self._pool = pool_override
        self._lock = threading.Lock()
        self._closed = False

    @property
    def config(self) -> AlloyDBConfig:
        return self._config

    def _ensure_pool(self) -> Any:
        if self._pool is not None:
            return self._pool
        with self._lock:
            if self._pool is not None:
                return self._pool
            if self._closed:
                raise RuntimeError("AlloyDBPool has been closed.")
            try:
                from psycopg_pool import ConnectionPool  # type: ignore[import-not-found]
            except ImportError as exc:
                raise RuntimeError(
                    "psycopg_pool is required to connect to AlloyDB Express. "
                    "Install with: pip install 'psycopg[binary]' psycopg-pool"
                ) from exc

            self._pool = ConnectionPool(
                conninfo=self._config.dsn,
                min_size=0,  # Hard-enforced scale-to-zero invariant
                max_size=self._config.pool_max,
                max_idle=self._config.pool_max_idle_sec,
                timeout=float(self._config.connect_timeout),
                kwargs={
                    "connect_timeout": self._config.connect_timeout,
                    "autocommit": False,
                },
                open=True,
            )
            return self._pool

    @contextmanager
    def transaction(
        self,
        tenant_profile: str | None = None,
        *,
        read_only: bool = False,
        statement_timeout_ms: int | None = None,
    ) -> Iterator[Any]:
        """Yield a cursor inside an RLS-scoped transaction."""
        profile = (tenant_profile or self._config.tenant_profile or "default").strip()
        pool = self._ensure_pool()

        with pool.connection() as conn:
            try:
                with conn.cursor() as cur:
                    if read_only:
                        cur.execute("SET LOCAL TRANSACTION READ ONLY")
                    if statement_timeout_ms is not None:
                        # PostgreSQL SET LOCAL does not accept bind parameters for timeouts;
                        # validate strictly as a positive integer.
                        timeout_int = max(100, min(int(statement_timeout_ms), 120_000))
                        cur.execute(f"SET LOCAL statement_timeout = {timeout_int}")
                    cur.execute(
                        "SELECT set_config('app.tenant_profile', %s, true)",
                        (profile,),
                    )
                    yield cur
                conn.commit()
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
                raise

    def close(self) -> None:
        with self._lock:
            self._closed = True
            if self._pool is not None:
                try:
                    self._pool.close()
                except Exception as exc:
                    logger.debug("Ignoring pool close error: %s", exc)
                self._pool = None

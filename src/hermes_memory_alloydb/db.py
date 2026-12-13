"""Scale-to-zero-safe PostgreSQL 18 / AlloyDB Express connection pool."""

from __future__ import annotations

import atexit
import logging
import threading
from contextlib import contextmanager
from typing import Any, Iterator

from .config import AlloyDBConfig

logger = logging.getLogger(__name__)

_SHARED_POOLS_LOCK = threading.Lock()
_SHARED_POOLS: dict[tuple[str, int, int, int], "AlloyDBPool"] = {}


def close_shared_pools() -> None:
    """Close all process-shared AlloyDB pools cleanly on interpreter shutdown."""
    with _SHARED_POOLS_LOCK:
        pools = list(_SHARED_POOLS.values())
        _SHARED_POOLS.clear()
    for pool in pools:
        try:
            pool.close()
        except Exception:
            pass


atexit.register(close_shared_pools)


class AlloyDBPool:
    """Lazy, bounded connection pool designed for AlloyDB Express physics.

    Invariants:
      - `min_size = 0`: idle pods hold zero connections so AlloyDB Express can
        auto-pause after 15 minutes of inactivity ($0 idle compute).
      - `max_size <= 10`: respects AlloyDB Express's 200 max_connections cap.
      - `connect_timeout >= 35`: rides out ~20s cold wakes cleanly without failing.
      - Lazy initialization: constructing the pool never touches the network.
    """

    def __init__(self, config: AlloyDBConfig, *, pool_override: Any = None) -> None:
        self._config = config
        self._pool = pool_override
        self._lock = threading.Lock()
        self._closed = False

    @classmethod
    def get_shared(cls, config: AlloyDBConfig) -> "AlloyDBPool":
        """Return a process-shared scale-to-zero pool for `config` so chats reuse warm PG backends."""
        key = (
            config.dsn,
            config.pool_max,
            config.pool_max_idle_sec,
            config.connect_timeout,
        )
        with _SHARED_POOLS_LOCK:
            existing = _SHARED_POOLS.get(key)
            if existing is not None and not existing._closed:
                return existing
            pool = cls(config)
            _SHARED_POOLS[key] = pool
            return pool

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
        *,
        read_only: bool = False,
        statement_timeout_ms: int | None = None,
    ) -> Iterator[Any]:
        """Yield a cursor inside a managed PostgreSQL transaction."""
        pool = self._ensure_pool()

        with pool.connection() as conn:
            try:
                with conn.cursor() as cur:
                    preamble: list[str] = []
                    if read_only:
                        preamble.append("SET LOCAL TRANSACTION READ ONLY")
                    if statement_timeout_ms is not None:
                        # PostgreSQL SET LOCAL does not accept bind parameters for timeouts;
                        # validate strictly as a positive integer.
                        timeout_int = max(100, min(int(statement_timeout_ms), 120_000))
                        preamble.append(f"SET LOCAL statement_timeout = {timeout_int}")
                    if preamble:
                        cur.execute("; ".join(preamble))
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

"""Hermes Agent Memory Provider plugin backed by AlloyDB Express (PostgreSQL 18)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .config import AlloyDBConfig
from .db import AlloyDBPool
from .ledger import AlloyDBLedger
from .provider import AlloyDBMemoryProvider

__all__ = [
    "AlloyDBConfig",
    "AlloyDBLedger",
    "AlloyDBMemoryProvider",
    "AlloyDBPool",
    "register",
]

SKILLS_DIR = Path(__file__).parent / "skills"


import logging
import os

logger = logging.getLogger(__name__)


def _on_session_delete(
    session_id: str | None = None,
    deleted_ids: list[str] | tuple[str, ...] | None = None,
    reason: str = "delete",
    **_kwargs: Any,
) -> None:
    """Propagate Hermes session deletions to AlloyDB Express (skipping archive-only hides)."""
    if str(reason or "").strip().lower() == "archive":
        return
    ids = [str(sid).strip() for sid in (deleted_ids or ()) if str(sid or "").strip()]
    if session_id and str(session_id).strip():
        ids.append(str(session_id).strip())
    if not ids:
        return
    try:
        hermes_home = os.environ.get("HERMES_HOME")
        cfg = AlloyDBConfig.resolve(hermes_home=hermes_home)
        if cfg is None:
            return
        pool = AlloyDBPool.get_shared(cfg)
        AlloyDBLedger(pool).delete_sessions(ids)
    except Exception as exc:
        logger.warning("Failed to propagate on_session_delete (%s) to AlloyDB Express: %s", ids, exc)


def register(ctx: Any) -> None:
    """Hermes plugin entry point.

    Always constructs a fresh `AlloyDBMemoryProvider()` per load (never a
    module-level singleton) so multiplexed gateways can isolate profiles safely.
    """
    ctx.register_memory_provider(AlloyDBMemoryProvider())
    register_hook = getattr(ctx, "register_hook", None)
    if callable(register_hook):
        try:
            register_hook("on_session_delete", _on_session_delete)
        except Exception as exc:
            logger.debug("Skipping on_session_delete hook registration: %s", exc)


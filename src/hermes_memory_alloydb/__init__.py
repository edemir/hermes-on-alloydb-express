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


def register(ctx: Any) -> None:
    """Hermes plugin entry point.

    Always constructs a fresh `AlloyDBMemoryProvider()` per load (never a
    module-level singleton) so multiplexed gateways can isolate profiles safely.
    """
    ctx.register_memory_provider(AlloyDBMemoryProvider())
    skill_path = SKILLS_DIR / "maintenance" / "SKILL.md"
    if skill_path.is_file() and hasattr(ctx, "register_skill"):
        ctx.register_skill(
            "ledger-query",
            skill_path,
            "Query and maintain the AlloyDB Express raw event ledger with PG 18 hybrid search & SQL",
        )

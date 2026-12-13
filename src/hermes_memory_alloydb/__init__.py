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

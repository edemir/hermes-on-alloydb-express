"""Configuration resolution for the Hermes AlloyDB Express memory provider."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

DEFAULT_CONNECT_TIMEOUT = 35
DEFAULT_POOL_MIN = 0
DEFAULT_POOL_MAX = 10
DEFAULT_POOL_MAX_IDLE_SEC = 300.0
DEFAULT_SQL_TIMEOUT_MS = 10_000
DEFAULT_SQL_MAX_ROWS = 100
DEFAULT_MAX_INLINE_MEDIA_BYTES = 65_536


def _default_secret_lookup(key: str) -> str | None:
    try:
        from agent.secret_scope import get_secret  # type: ignore[import-not-found]

        return get_secret(key)
    except Exception:
        return os.environ.get(key)


def _read_json_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _parse_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
    return bool(value)


def _parse_int(value: Any, default: int, *, minimum: int | None = None, maximum: int | None = None) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    if minimum is not None:
        parsed = max(minimum, parsed)
    if maximum is not None:
        parsed = min(maximum, parsed)
    return parsed


def default_embedding_dim_for_model(model: str) -> int:
    """Return the native vector dimensionality for built-in AlloyDB embedding models."""
    lowered = (model or "").strip().lower()
    if "gemini-embedding" in lowered:
        return 3072
    if "multimodalembedding" in lowered:
        return 1408
    return 768


@dataclass(frozen=True)
class AlloyDBConfig:
    """Resolved, profile-scoped configuration for AlloyDB Express persistence.

    Invariants enforced for AlloyDB Express scale-to-zero safety:
      - `pool_min` is always 0 (idle pods hold zero connections so DB auto-pauses after 15m).
      - `pool_max` is capped at 10 (keeps total connections well below the 120 role / 200 Express cap).
      - `connect_timeout` defaults to 35s (>= 35s recommended to ride out ~20s cold wakes).
      - `gcs_bucket` is None by default (zero-GCS mode); set to enable >64 KB media offload.
    """

    dsn: str
    pool_min: int = DEFAULT_POOL_MIN
    pool_max: int = DEFAULT_POOL_MAX
    pool_max_idle_sec: float = DEFAULT_POOL_MAX_IDLE_SEC
    connect_timeout: int = DEFAULT_CONNECT_TIMEOUT
    enable_embeddings: bool = False
    embedding_model: str = "text-embedding-005"
    embedding_dim: int = 768
    enable_bm25: bool = True
    enable_rum: bool = True
    sql_query_timeout_ms: int = DEFAULT_SQL_TIMEOUT_MS
    sql_query_max_rows: int = DEFAULT_SQL_MAX_ROWS
    mirror_builtin_memory: bool = True
    hydrate_l0_into_prompt: bool = False
    gcs_bucket: str | None = None
    gcs_prefix: str = "hermes-media"
    max_inline_media_bytes: int = DEFAULT_MAX_INLINE_MEDIA_BYTES
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def resolve(
        cls,
        *,
        hermes_home: str | Path | None = None,
        secret_lookup: Callable[[str], str | None] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> "AlloyDBConfig | None":
        """Resolve config without performing any network I/O."""
        lookup = secret_lookup or _default_secret_lookup
        environ = env if env is not None else os.environ

        file_cfg: dict[str, Any] = {}
        if hermes_home:
            file_cfg = _read_json_file(Path(hermes_home) / "alloydb.json")

        dsn = (
            lookup("HERMES_ALLOYDB_DSN")
            or lookup("DATABASE_URL")
            or environ.get("HERMES_ALLOYDB_DSN")
            or environ.get("DATABASE_URL")
            or file_cfg.get("dsn")
            or ""
        ).strip()

        if not dsn:
            return None

        gcs_bucket_raw = (
            environ.get("HERMES_ALLOYDB_GCS_BUCKET")
            or file_cfg.get("gcs_bucket")
            or ""
        ).strip()
        gcs_bucket = gcs_bucket_raw or None

        gcs_prefix = (
            environ.get("HERMES_ALLOYDB_GCS_PREFIX")
            or file_cfg.get("gcs_prefix")
            or "hermes-media"
        ).strip().strip("/")

        embedding_model = (
            environ.get("HERMES_ALLOYDB_EMBEDDING_MODEL")
            or file_cfg.get("embedding_model")
            or "text-embedding-005"
        ).strip()
        default_dim = default_embedding_dim_for_model(embedding_model)
        embedding_dim = _parse_int(
            environ.get("HERMES_ALLOYDB_EMBEDDING_DIM") or file_cfg.get("embedding_dim"),
            default_dim,
            minimum=64,
            maximum=4096,
        )

        return cls(
            dsn=dsn,
            # Hard-enforce min_size=0 for scale-to-zero safety.
            pool_min=0,
            pool_max=_parse_int(
                environ.get("VIBE_DB_POOL_MAX") or environ.get("HERMES_ALLOYDB_POOL_MAX") or file_cfg.get("pool_max"),
                DEFAULT_POOL_MAX,
                minimum=1,
                maximum=10,
            ),
            pool_max_idle_sec=float(
                environ.get("HERMES_ALLOYDB_POOL_MAX_IDLE_SEC")
                or file_cfg.get("pool_max_idle_sec")
                or DEFAULT_POOL_MAX_IDLE_SEC
            ),
            connect_timeout=_parse_int(
                environ.get("HERMES_ALLOYDB_CONNECT_TIMEOUT") or file_cfg.get("connect_timeout"),
                DEFAULT_CONNECT_TIMEOUT,
                minimum=5,
                maximum=120,
            ),
            enable_embeddings=_parse_bool(
                environ.get("HERMES_ALLOYDB_ENABLE_EMBEDDINGS", file_cfg.get("enable_embeddings")),
                False,
            ),
            embedding_model=embedding_model,
            embedding_dim=embedding_dim,
            enable_bm25=_parse_bool(
                environ.get("HERMES_ALLOYDB_ENABLE_BM25", file_cfg.get("enable_bm25")),
                True,
            ),
            enable_rum=_parse_bool(
                environ.get("HERMES_ALLOYDB_ENABLE_RUM", file_cfg.get("enable_rum")),
                True,
            ),
            sql_query_timeout_ms=_parse_int(
                environ.get("HERMES_ALLOYDB_SQL_TIMEOUT_MS") or file_cfg.get("sql_query_timeout_ms"),
                DEFAULT_SQL_TIMEOUT_MS,
                minimum=500,
                maximum=60_000,
            ),
            sql_query_max_rows=_parse_int(
                environ.get("HERMES_ALLOYDB_SQL_MAX_ROWS") or file_cfg.get("sql_query_max_rows"),
                DEFAULT_SQL_MAX_ROWS,
                minimum=1,
                maximum=500,
            ),
            mirror_builtin_memory=_parse_bool(
                environ.get("HERMES_ALLOYDB_MIRROR_MEMORY", file_cfg.get("mirror_builtin_memory")),
                True,
            ),
            hydrate_l0_into_prompt=_parse_bool(
                environ.get("HERMES_ALLOYDB_HYDRATE_L0", file_cfg.get("hydrate_l0_into_prompt")),
                False,
            ),
            gcs_bucket=gcs_bucket,
            gcs_prefix=gcs_prefix or "hermes-media",
            max_inline_media_bytes=_parse_int(
                environ.get("HERMES_ALLOYDB_MAX_INLINE_BYTES") or file_cfg.get("max_inline_media_bytes"),
                DEFAULT_MAX_INLINE_MEDIA_BYTES,
                minimum=1024,
                maximum=DEFAULT_MAX_INLINE_MEDIA_BYTES,
            ),
        )


def is_dsn_configured(
    *,
    hermes_home: str | Path | None = None,
    secret_lookup: Callable[[str], str | None] | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Zero-network availability check for Hermes `MemoryProvider.is_available()`."""
    return AlloyDBConfig.resolve(
        hermes_home=hermes_home,
        secret_lookup=secret_lookup,
        env=env,
    ) is not None

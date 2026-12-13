#!/usr/bin/env bash
set -euo pipefail

# Zero-GCS Hermes Agent entrypoint for Cloud Run Gen2 + AlloyDB Express + IAP SSO.
# Modes:
#   gateway (default) — Hydrates $HERMES_HOME once on boot, mints an ephemeral
#                       in-memory HERMES_DASHBOARD_SESSION_TOKEN, runs `hermes gateway run`
#                       strictly on loopback 127.0.0.1:9120, and runs the IAP JWT-verifying
#                       SSO proxy on 0.0.0.0:$PORT (8080). Flushes text files to AlloyDB on
#                       SIGTERM. ZERO background DB pollers so AlloyDB Express pauses after 15m.
#   migrate           — Cloud Run Job mode (admin SA): applies 001_schema.sql + runtime role
#                       CONNECTION LIMIT 120 + least-privilege DML GRANTs.
#   smoke             — Cloud Run Job mode (runtime SA): runs live AlloyDB Express PG 18
#                       integration tests (BM25/FTS/trgm RRF, v2 checkpoints, SQL guard, media gate).

export HERMES_HOME="${HERMES_HOME:-/tmp/hermes}"
mkdir -p "${HERMES_HOME}/memories" "${HERMES_HOME}/skills"

PY_BIN="$(command -v python3 || echo /usr/local/bin/python3)"
if [[ -x "/opt/hermes/.venv/bin/python3" ]]; then
  PY_BIN="/opt/hermes/.venv/bin/python3"
fi

MODE="${1:-gateway}"
shift || true

if [[ "${MODE}" == "migrate" ]]; then
  echo "[entrypoint] Running AlloyDB Express admin migration job..."
  exec hermes-alloydb-bootstrap migrate-admin \
    --hermes-home "${HERMES_HOME}" \
    --runtime-role "${DB_RUNTIME_ROLE:?Set DB_RUNTIME_ROLE}" "$@"
fi

if [[ "${MODE}" == "smoke" ]]; then
  echo "[entrypoint] Running live AlloyDB Express PG 18 smoke test job..."
  exec "${PY_BIN}" -m hermes_memory_alloydb.smoke_test "$@"
fi

if [[ -n "${HERMES_ALLOYDB_DSN:-${DATABASE_URL:-}}" ]]; then
  HYDRATE_ARGS=(--hermes-home "${HERMES_HOME}")
  if [[ "${HERMES_ALLOYDB_APPLY_SCHEMA:-false}" == "true" ]]; then
    HYDRATE_ARGS+=(--apply-schema)
  fi
  echo "[entrypoint] Hydrating ${HERMES_HOME} from AlloyDB Express..."
  hermes-alloydb-bootstrap hydrate "${HYDRATE_ARGS[@]}" || {
    echo "[entrypoint] Warning: initial AlloyDB hydration failed; continuing with defaults." >&2
  }
fi

# Seed default config.yaml on brand-new deployments if none was hydrated.
if [[ ! -f "${HERMES_HOME}/config.yaml" && -f "/opt/hermes-alloydb/default-config.yaml" ]]; then
  cp /opt/hermes-alloydb/default-config.yaml "${HERMES_HOME}/config.yaml"
fi

# Install bundled alloydb-ledger-query skill natively into $HERMES_HOME/skills so skill_view resolves it cleanly.
if [[ -f "/opt/hermes-alloydb/src/hermes_memory_alloydb/skills/maintenance/SKILL.md" ]]; then
  mkdir -p "${HERMES_HOME}/skills/alloydb-ledger-query"
  cp /opt/hermes-alloydb/src/hermes_memory_alloydb/skills/maintenance/SKILL.md "${HERMES_HOME}/skills/alloydb-ledger-query/SKILL.md"
fi

GATEWAY_PID=""
PROXY_PID=""

flush_and_exit() {
  echo "[entrypoint] Caught shutdown signal; stopping proxy + Hermes and flushing text files to AlloyDB Express..."
  if [[ -n "${PROXY_PID}" ]]; then
    kill -TERM "${PROXY_PID}" 2>/dev/null || true
    wait "${PROXY_PID}" 2>/dev/null || true
  fi
  if [[ -n "${GATEWAY_PID}" ]]; then
    kill -TERM "${GATEWAY_PID}" 2>/dev/null || true
    wait "${GATEWAY_PID}" 2>/dev/null || true
  fi
  if [[ -n "${HERMES_ALLOYDB_DSN:-${DATABASE_URL:-}}" ]]; then
    hermes-alloydb-bootstrap flush --hermes-home "${HERMES_HOME}" || true
  fi
  exit 0
}

trap flush_and_exit SIGTERM SIGINT

case "${MODE}" in
  gateway)
    export HERMES_INTERNAL_HOST="${HERMES_INTERNAL_HOST:-127.0.0.1}"
    export HERMES_INTERNAL_PORT="${HERMES_INTERNAL_PORT:-9120}"
    if [[ -z "${HERMES_DASHBOARD_SESSION_TOKEN:-}" ]]; then
      HERMES_DASHBOARD_SESSION_TOKEN="$("${PY_BIN}" -c "import secrets; print(secrets.token_urlsafe(32))")"
      export HERMES_DASHBOARD_SESSION_TOKEN
    fi

    # Persist the exact 43-char per-boot token into $HERMES_HOME/webapp/session-token (mode 0600)
    # so Hermes's loopback Webapp (`gateway.webapp_listener.browser_session_token`) honors it.
    mkdir -p "${HERMES_HOME}/webapp"
    chmod 700 "${HERMES_HOME}/webapp"
    ( umask 077 && printf '%s\n' "${HERMES_DASHBOARD_SESSION_TOKEN}" > "${HERMES_HOME}/webapp/session-token" )
    chmod 600 "${HERMES_HOME}/webapp/session-token"

    echo "[entrypoint] Starting Hermes gateway on ${HERMES_INTERNAL_HOST}:${HERMES_INTERNAL_PORT}..."
    hermes gateway run "$@" &
    GATEWAY_PID=$!

    echo "[entrypoint] Starting IAP JWT-verifying SSO proxy on 0.0.0.0:${PORT:-8080}..."
    "${PY_BIN}" -m hermes_memory_alloydb.iap_proxy &
    PROXY_PID=$!

    # Wait until either child exits; if one dies unexpectedly, shut down cleanly.
    wait -n "${GATEWAY_PID}" "${PROXY_PID}"
    EXIT_CODE=$?
    echo "[entrypoint] Child process exited (code=${EXIT_CODE}); tearing down..." >&2
    flush_and_exit
    ;;
  dashboard)
    hermes dashboard --host 0.0.0.0 --port "${PORT:-8080}" "$@" &
    GATEWAY_PID=$!
    wait "${GATEWAY_PID}"
    ;;
  *)
    exec "${MODE}" "$@"
    ;;
esac

#!/usr/bin/env bash
set -euo pipefail

# Zero-GCS Hermes Agent entrypoint for Cloud Run Gen2 + AlloyDB Express.
# Modes:
#   gateway (default) — Hydrates $HERMES_HOME once on boot, starts `hermes gateway run`
#                       serving the prebuilt Webapp on 0.0.0.0:$PORT behind Cloud Run IAP,
#                       and flushes text files back to AlloyDB Express on SIGTERM.
#                       Runs ZERO background DB pollers so AlloyDB Express pauses after 15m idle.
#   migrate           — Cloud Run Job mode (admin SA): applies 001_schema.sql + runtime role
#                       CONNECTION LIMIT 120 + least-privilege DML GRANTs.
#   smoke             — Cloud Run Job mode (runtime SA): runs live AlloyDB Express PG 18
#                       integration tests (RLS, BM25/FTS/trgm RRF, v2 checkpoints, SQL guard).

export HERMES_HOME="${HERMES_HOME:-/tmp/hermes}"
mkdir -p "${HERMES_HOME}/memories" "${HERMES_HOME}/skills"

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
  exec python3 -m hermes_memory_alloydb.smoke_test "$@"
fi

if [[ -n "${HERMES_ALLOYDB_DSN:-${DATABASE_URL:-}}" ]]; then
  echo "[entrypoint] Hydrating ${HERMES_HOME} from AlloyDB Express..."
  hermes-alloydb-bootstrap hydrate --hermes-home "${HERMES_HOME}" || {
    echo "[entrypoint] Warning: initial AlloyDB hydration failed; continuing with defaults." >&2
  }
fi

# Seed default config.yaml on brand-new deployments if none was hydrated.
if [[ ! -f "${HERMES_HOME}/config.yaml" && -f "/opt/hermes-alloydb/default-config.yaml" ]]; then
  cp /opt/hermes-alloydb/default-config.yaml "${HERMES_HOME}/config.yaml"
fi

CHILD_PID=""

flush_and_exit() {
  echo "[entrypoint] Caught shutdown signal; stopping Hermes and flushing text files to AlloyDB Express..."
  if [[ -n "${CHILD_PID}" ]]; then
    kill -TERM "${CHILD_PID}" 2>/dev/null || true
    wait "${CHILD_PID}" 2>/dev/null || true
  fi
  if [[ -n "${HERMES_ALLOYDB_DSN:-${DATABASE_URL:-}}" ]]; then
    hermes-alloydb-bootstrap flush --hermes-home "${HERMES_HOME}" || true
  fi
  exit 0
}

trap flush_and_exit SIGTERM SIGINT

case "${MODE}" in
  gateway)
    hermes gateway run "$@" &
    ;;
  dashboard)
    hermes dashboard --host 0.0.0.0 --port "${PORT:-8080}" "$@" &
    ;;
  *)
    exec "${MODE}" "$@"
    ;;
esac

CHILD_PID=$!
wait "${CHILD_PID}"

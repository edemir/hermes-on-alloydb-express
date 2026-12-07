#!/usr/bin/env bash
set -euo pipefail

# Zero-GCS Hermes Agent entrypoint for Cloud Run + AlloyDB Express.
# - Hydrates small text config/memory/skills from AlloyDB Express into $HERMES_HOME once at boot.
# - Runs ZERO background DB pollers so AlloyDB Express auto-pauses cleanly after 15m idle.
# - Flushes updated text files back to AlloyDB Express on SIGTERM/SIGINT.

export HERMES_HOME="${HERMES_HOME:-/tmp/hermes}"
mkdir -p "${HERMES_HOME}/memories" "${HERMES_HOME}/skills"

APPLY_SCHEMA_FLAG=""
if [[ "${HERMES_ALLOYDB_APPLY_SCHEMA_ON_BOOT:-false}" == "true" ]]; then
  APPLY_SCHEMA_FLAG="--apply-schema"
fi

if [[ -n "${HERMES_ALLOYDB_DSN:-${DATABASE_URL:-}}" ]]; then
  echo "[entrypoint] Hydrating ${HERMES_HOME} from AlloyDB Express..."
  # shellcheck disable=SC2086
  hermes-alloydb-bootstrap hydrate --hermes-home "${HERMES_HOME}" ${APPLY_SCHEMA_FLAG} || {
    echo "[entrypoint] Warning: initial AlloyDB hydration failed; continuing with local defaults." >&2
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

MODE="${1:-dashboard}"
shift || true

case "${MODE}" in
  dashboard)
    hermes dashboard --host 0.0.0.0 --port "${PORT:-8080}" "$@" &
    ;;
  gateway)
    hermes gateway start "$@" &
    ;;
  *)
    exec "${MODE}" "$@"
    ;;
esac

CHILD_PID=$!
wait "${CHILD_PID}"

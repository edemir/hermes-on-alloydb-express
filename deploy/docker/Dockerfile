# Zero-GCS Hermes Agent + AlloyDB Express Memory Provider image
# Layers on the official Nous Research Hermes Agent image so the prebuilt
# Webapp frontend and managed runtime are included out of the box.
ARG HERMES_BASE_IMAGE="nousresearch/hermes-agent:latest"
FROM ${HERMES_BASE_IMAGE}

ARG INSTALL_GCS_EXTRA="false"

USER root

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HERMES_HOME=/tmp/hermes \
    PORT=8080

WORKDIR /opt/hermes-alloydb

# Copy plugin source, SQL migrations, default config, and entrypoint
COPY pyproject.toml plugin.yaml README.md ./
COPY sql ./sql
COPY src ./src
COPY deploy/cloud-run/config.example.yaml /opt/hermes-alloydb/default-config.yaml
COPY deploy/docker/entrypoint.sh /usr/local/bin/hermes-entrypoint.sh
RUN chmod +x /usr/local/bin/hermes-entrypoint.sh

# Install hermes-memory-alloydb + google-auth (Vertex AI ADC) + PyJWT[crypto]
# (ES256 IAP JWT verification) into Hermes's active Python environment (/opt/hermes/.venv uses uv).
RUN set -eu \
    && PY_BIN="$(command -v python3 || echo /usr/local/bin/python3)" \
    && if [ -x /opt/hermes/.venv/bin/python3 ]; then PY_BIN="/opt/hermes/.venv/bin/python3"; fi \
    && PKG_SPEC="." \
    && if [ "$INSTALL_GCS_EXTRA" = "true" ]; then PKG_SPEC=".[gcs]"; fi \
    && if command -v uv >/dev/null 2>&1; then \
         uv pip install --python "$PY_BIN" --no-cache "$PKG_SPEC" "google-auth>=2.35.0" "PyJWT[crypto]>=2.9.0"; \
       elif "$PY_BIN" -m pip --version >/dev/null 2>&1; then \
         "$PY_BIN" -m pip install --no-cache-dir "$PKG_SPEC" "google-auth>=2.35.0" "PyJWT[crypto]>=2.9.0"; \
       else \
         "$PY_BIN" -m ensurepip --upgrade \
         && "$PY_BIN" -m pip install --no-cache-dir "$PKG_SPEC" "google-auth>=2.35.0" "PyJWT[crypto]>=2.9.0"; \
       fi \
    && "$PY_BIN" -c "import hermes_memory_alloydb, hermes_memory_alloydb.iap_proxy, psycopg, psycopg_pool, google.auth, jwt, cryptography; print('Imports OK:', hermes_memory_alloydb.__file__)" \
    && mkdir -p /tmp/hermes \
    && chown -R 10000:10000 /tmp/hermes /opt/hermes-alloydb

USER 10000
EXPOSE 8080

ENTRYPOINT ["/usr/local/bin/hermes-entrypoint.sh"]
CMD ["gateway"]

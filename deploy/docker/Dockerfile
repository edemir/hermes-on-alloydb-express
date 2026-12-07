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

# Install hermes-memory-alloydb + google-auth (required for Vertex AI ADC with
# allow_lazy_installs: false) into Hermes's active Python environment.
RUN PY_BIN="$(command -v python3 || echo /usr/local/bin/python3)" \
    && if [ -x /opt/hermes/venv/bin/python ]; then PY_BIN="/opt/hermes/venv/bin/python"; fi \
    && if [ -x /opt/hermes/hermes-agent/venv/bin/python ]; then PY_BIN="/opt/hermes/hermes-agent/venv/bin/python"; fi \
    && if [ "$INSTALL_GCS_EXTRA" = "true" ]; then \
         "$PY_BIN" -m pip install --no-cache-dir ".[gcs]" "google-auth>=2.35.0"; \
       else \
         "$PY_BIN" -m pip install --no-cache-dir "." "google-auth>=2.35.0"; \
       fi \
    && mkdir -p /tmp/hermes \
    && chown -R 10000:10000 /tmp/hermes /opt/hermes-alloydb 2>/dev/null || chmod -R 777 /tmp/hermes

USER 10000
EXPOSE 8080

ENTRYPOINT ["/usr/local/bin/hermes-entrypoint.sh"]
CMD ["gateway"]

# Zero-GCS Hermes Agent + AlloyDB Express Memory Provider image
FROM python:3.12-slim

ARG HERMES_AGENT_REF="main"
ARG INSTALL_GCS_EXTRA="false"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HERMES_HOME=/tmp/hermes \
    PORT=8080

RUN apt-get update \
    && apt-get install -y --no-install-recommends git curl ca-certificates tini \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/hermes-alloydb

# Copy plugin source + SQL migrations + default config
COPY pyproject.toml plugin.yaml README.md ./
COPY sql ./sql
COPY src ./src
COPY deploy/cloud-run/config.example.yaml /opt/hermes-alloydb/default-config.yaml
COPY deploy/docker/entrypoint.sh /usr/local/bin/hermes-entrypoint.sh
RUN chmod +x /usr/local/bin/hermes-entrypoint.sh

# Install Hermes Agent + hermes-memory-alloydb plugin (zero-GCS by default)
RUN pip install --no-cache-dir --upgrade pip \
    && if [ "$INSTALL_GCS_EXTRA" = "true" ]; then \
         pip install --no-cache-dir ".[gcs]"; \
       else \
         pip install --no-cache-dir "."; \
       fi \
    && pip install --no-cache-dir "git+https://github.com/NousResearch/hermes-agent.git@${HERMES_AGENT_REF}" || true

# Non-root runtime user
RUN useradd -m -u 10001 hermes \
    && mkdir -p /tmp/hermes \
    && chown -R hermes:hermes /tmp/hermes /opt/hermes-alloydb

USER hermes
EXPOSE 8080

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/hermes-entrypoint.sh"]
CMD ["dashboard"]

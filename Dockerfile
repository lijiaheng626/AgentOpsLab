FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    AGENTOPS_HOST=0.0.0.0 \
    AGENTOPS_PORT=8765 \
    AGENTOPS_DB_PATH=/var/lib/agentops/data/agentops.db \
    AGENTOPS_ARTIFACT_DIR=/var/lib/agentops/artifacts \
    AGENTOPS_KNOWLEDGE_DIR=/app/knowledge \
    AGENTOPS_TELEMETRY_DIR=/app/telemetry

WORKDIR /app

COPY requirements.txt requirements-prod.txt ./
RUN pip install --no-cache-dir -r requirements-prod.txt \
    && useradd --system --uid 10001 --create-home agentops \
    && mkdir -p /var/lib/agentops/data /var/lib/agentops/artifacts \
    && chown -R agentops:agentops /var/lib/agentops

COPY app ./app
COPY --chown=agentops:agentops knowledge ./knowledge
COPY telemetry ./telemetry

USER agentops
EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/health', timeout=2)" || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8765"]

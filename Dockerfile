FROM nousresearch/hermes-agent@sha256:4f7d7eda82decf9a11bf018a0924f91e2b795ff14aba07285980204c897be085

USER root
WORKDIR /opt/marinara-hermes-media-bridge
RUN usermod --uid 1000 hermes
RUN uv pip install --python /opt/hermes/.venv/bin/python \
    anyio==4.12.1 \
    fal-client==0.13.1 \
    fastapi==0.141.1 \
    httpx==0.28.1 \
    pillow==12.3.0 \
    python-multipart==0.0.32 \
    starlette==1.3.1 \
    uvicorn==0.41.0
COPY --chown=hermes:hermes app/ ./app/
COPY --chmod=0755 docker-entrypoint.sh /usr/local/bin/marinara-hermes-media-bridge-entrypoint

ENV PYTHONPATH=/opt/marinara-hermes-media-bridge:/opt/hermes \
    HERMES_HOME=/config/hermes \
    BRIDGE_DATA_DIR=/config/bridge \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

EXPOSE 8650

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["/opt/hermes/.venv/bin/python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8650/healthz', timeout=3).read()"]

ENTRYPOINT ["/usr/local/bin/marinara-hermes-media-bridge-entrypoint"]
CMD ["/opt/hermes/.venv/bin/uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8650", "--no-access-log", "--proxy-headers", "--forwarded-allow-ips", ""]

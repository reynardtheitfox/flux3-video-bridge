FROM nousresearch/hermes-agent@sha256:4f7d7eda82decf9a11bf018a0924f91e2b795ff14aba07285980204c897be085

USER root
WORKDIR /opt/flux3-video-bridge
RUN usermod --uid 1000 hermes
COPY --chown=hermes:hermes app/ ./app/
COPY --chmod=0755 docker-entrypoint.sh /usr/local/bin/flux3-video-bridge-entrypoint

ENV PYTHONPATH=/opt/flux3-video-bridge:/opt/hermes \
    HERMES_HOME=/config/hermes \
    BRIDGE_DATA_DIR=/config/bridge \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

EXPOSE 8650

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["/opt/hermes/.venv/bin/python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8650/healthz', timeout=3).read()"]

ENTRYPOINT ["/usr/local/bin/flux3-video-bridge-entrypoint"]
CMD ["/opt/hermes/.venv/bin/uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8650", "--no-access-log", "--proxy-headers", "--forwarded-allow-ips", ""]

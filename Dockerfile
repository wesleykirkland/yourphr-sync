# yourphr-sync: YourPHR -> Health Assistant. See README.md.
FROM ghcr.io/astral-sh/uv:0.14.0 AS uv

FROM python:3.14-slim AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
# Dependencies first (cached across source changes), exactly as uv.lock pins them.
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.14-slim
LABEL org.opencontainers.image.title="yourphr-sync" \
      org.opencontainers.image.description="Carries health records from YourPHR into Health Assistant" \
      org.opencontainers.image.source="https://github.com/wesleykirkland/yourphr-sync" \
      org.opencontainers.image.licenses="GPL-3.0-only"
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin phrsync \
    && mkdir -p /state && chown 10001:10001 /state
COPY --from=build /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PHR_SYNC_STATE_DIR=/state
USER 10001
VOLUME ["/state"]
EXPOSE 9108
HEALTHCHECK --interval=30s --timeout=10s --start-period=15s --retries=3 \
  CMD ["python", "-c", "import os,sys,urllib.request as u; sys.exit(0 if u.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('PHR_SYNC_METRICS_PORT', '9108'), timeout=5).status == 200 else 1)"]
ENTRYPOINT ["python", "-m", "phr_sync"]
CMD ["serve"]

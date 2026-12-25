# yourphr-sync: YourPHR -> Health Assistant. See README.md.
# Build with `mise run image`: it passes mise.toml's Python and uv versions and
# VERSION, which a release sets from its tag. A plain `docker build` uses these defaults
# (a test keeps uv's equal to mise.toml; any Python the project supports will do).
ARG PYTHON_VERSION=3.15.3
ARG UV_VERSION=0.14.0

FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uv

FROM python:${PYTHON_VERSION}-slim AS build
ARG VERSION=0.0.0.dev0
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    SETUPTOOLS_SCM_PRETEND_VERSION=${VERSION}
WORKDIR /app
# Dependencies first (cached across source changes), exactly as uv.lock pins them.
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

FROM python:${PYTHON_VERSION}-slim
ARG VERSION=0.0.0.dev0
LABEL org.opencontainers.image.title="yourphr-sync" \
      org.opencontainers.image.description="Carries health records from YourPHR into Health Assistant" \
      org.opencontainers.image.source="https://github.com/wesleykirkland/yourphr-sync" \
      org.opencontainers.image.licenses="GPL-3.0-only" \
      org.opencontainers.image.version="${VERSION}"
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

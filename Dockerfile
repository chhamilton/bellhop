# syntax=docker/dockerfile:1

# -----------------------------------------------------------------------------
# Stage 1: Compile strictly typed TypeScript frontend -> static/*.js
# -----------------------------------------------------------------------------
FROM node:22-alpine AS frontend-builder

WORKDIR /build
COPY package.json package-lock.json tsconfig.json ./
COPY src/bellhop/web/frontend ./src/bellhop/web/frontend
RUN umask 022 \
  && npm ci --no-audit --no-fund \
  && npx tsc --noEmit \
  && npx tsc

# -----------------------------------------------------------------------------
# Stage 2: Build deterministic pinned `iptv-org` dataset bundle
# -----------------------------------------------------------------------------
FROM python:3.13-alpine AS iptv-org-builder

WORKDIR /build
RUN apk add --no-cache ca-certificates
COPY third_party/iptv_org ./third_party/iptv_org
RUN umask 022 \
  && python3 third_party/iptv_org/build.py --output-dir /build/out

# -----------------------------------------------------------------------------
# Stage 3: Minimal Alpine Linux Python runtime for `bellhop`
# -----------------------------------------------------------------------------
FROM python:3.13-alpine AS runtime

ARG INSTALL_FFMPEG=1
ARG BELLHOP_VERSION=unknown
ARG BELLHOP_REVISION=unknown
ARG BELLHOP_BUILD_DATE=unknown
ARG BELLHOP_SOURCE=""

LABEL org.opencontainers.image.title="Bellhop" \
      org.opencontainers.image.description="Self-hosted live TV curator, EPG server, and browser TV guide" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.version="${BELLHOP_VERSION}" \
      org.opencontainers.image.revision="${BELLHOP_REVISION}" \
      org.opencontainers.image.created="${BELLHOP_BUILD_DATE}" \
      org.opencontainers.image.source="${BELLHOP_SOURCE}"

# Install timezone database (for TZ), privilege drop helper (PUID/PGID),
# CA certificates, SVG rasterizer (`rsvg-convert`), and optional ffmpeg/ffprobe
# (`--build-arg INSTALL_FFMPEG=0` skips ffmpeg).
RUN apk add --no-cache \
      ca-certificates \
      rsvg-convert \
      su-exec \
      tzdata \
  && if [ "${INSTALL_FFMPEG}" = "1" ]; then apk add --no-cache ffmpeg; fi

WORKDIR /app

COPY VERSION pyproject.toml requirements.lock README.md LICENSE NOTICE ./
COPY src ./src
COPY docker ./docker
COPY --from=frontend-builder /build/src/bellhop/web/static/*.js ./src/bellhop/web/static/
COPY --from=iptv-org-builder /build/out/ ./src/bellhop/data/iptv_org/

RUN umask 022 \
  && pip install --no-cache-dir -r requirements.lock \
  && pip install --no-cache-dir --no-deps . \
  && mkdir -p /usr/local/libexec /config /data/state /data/cache /data/output/xtream /data/logs \
  && mv /usr/local/bin/bellhop /usr/local/libexec/bellhop \
  && cp /app/docker/bellhop-shim.sh /usr/local/bin/bellhop \
  && chmod -R go-w /app \
  && chmod 0755 /app/docker/entrypoint.sh /app/docker/bellhop-shim.sh /usr/local/bin/bellhop

ENV TZ=UTC \
    PUID=1000 \
    PGID=1000 \
    BELLHOP_CONFIG_DIR=/config \
    BELLHOP_STATE_DIR=/data/state \
    BELLHOP_CACHE_DIR=/data/cache \
    BELLHOP_OUTPUT_DIR=/data/output \
    BELLHOP_LOG_DIR=/data/logs \
    BELLHOP_CONFIG=/config/config.yaml \
    BELLHOP_DEFAULT_CONFIG=/app/docker/config.docker.yaml \
    BELLHOP_DEFAULT_CREDENTIALS=/app/docker/credentials.docker.yaml \
    BELLHOP_BUILD_REVISION="${BELLHOP_REVISION}" \
    PYTHONUNBUFFERED=1

EXPOSE 8080

VOLUME ["/config", "/data/state", "/data/cache", "/data/output", "/data/logs"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python3 -c "import os, urllib.request; from bellhop.config import load_config; cp = os.environ.get('BELLHOP_CONFIG', '/config/config.yaml'); c = load_config(cp, persist_credential_updates=False) if os.path.isfile(cp) else None; p = (c.serve.web_port if c.serve.web.enabled else c.serve.xtream_port) if c else int(os.environ.get('BELLHOP_PORT', '8080') or '8080'); urllib.request.urlopen(f'http://127.0.0.1:{p}/health', timeout=3)" || exit 1

ENTRYPOINT ["/app/docker/entrypoint.sh"]
CMD ["bellhop", "serve"]

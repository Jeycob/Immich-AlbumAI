FROM mcr.microsoft.com/powershell:7.4-debian-12

ARG BUILD_VERSION="0.2.0"
ARG BUILD_ARCH="amd64"

LABEL \
  io.hass.version="${BUILD_VERSION}" \
  io.hass.type="app" \
  io.hass.arch="${BUILD_ARCH}" \
  io.hass.name="Immich AlbumAI" \
  io.hass.description="Low-impact automatic trip and family album planning for Immich" \
  io.hass.url="https://github.com/Jeycob/Immich-AlbumAI" \
  org.opencontainers.image.source="https://github.com/Jeycob/Immich-AlbumAI" \
  org.opencontainers.image.version="${BUILD_VERSION}"

USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates python3 tini util-linux \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 albumai \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin albumai

WORKDIR /app
COPY scripts/Find-ImmichTrips.ps1 /app/scripts/Find-ImmichTrips.ps1
COPY scripts/New-ImmichAlbumPlan.ps1 /app/scripts/New-ImmichAlbumPlan.ps1
COPY src/albumai_service /app/src/albumai_service
COPY config/event-engine.example.json /app/defaults/event-engine.json

RUN mkdir -p /data/albumai /run/albumai \
    && chmod -R a-w /app \
    && chown 10001:10001 /data/albumai /run/albumai

ENV PYTHONPATH=/app/src \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    ALBUMAI_INGRESS_ONLY=1 \
    POWERSHELL_TELEMETRY_OPTOUT=1 \
    POWERSHELL_UPDATECHECK=Off \
    DOTNET_CLI_TELEMETRY_OPTOUT=1 \
    DOTNET_NOLOGO=true

EXPOSE 8090
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python3", "-m", "albumai_service.addon_entrypoint"]

HEALTHCHECK --interval=60s --timeout=10s --start-period=30s --retries=3 \
  CMD ["python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8090/healthz', timeout=5).read()"]

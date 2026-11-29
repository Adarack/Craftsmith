FROM python:3.13-alpine
LABEL org.opencontainers.image.source="https://github.com/Adarack/Craftsmith" \
      org.opencontainers.image.description="Minecraft server and plugin version manager for Crafty Controller" \
      org.opencontainers.image.title="Craftsmith" \
      org.opencontainers.image.licenses="MIT"
ARG APP_VERSION=dev
LABEL org.opencontainers.image.version="${APP_VERSION}"
RUN apk add --no-cache tzdata
WORKDIR /app
COPY app/ /app/
RUN python3 -m py_compile /app/*.py && rm -rf /app/__pycache__
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PORT=8585 DATA_DIR=/data APP_VERSION=${APP_VERSION}
EXPOSE 8585
VOLUME /data
HEALTHCHECK --interval=60s --timeout=5s CMD wget -qO- http://127.0.0.1:8585/healthz >/dev/null || exit 1
CMD ["python3", "/app/server.py"]

FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    CACHE_DB=/data/cache.sqlite3 \
    PORT=2322

WORKDIR /app

COPY geocoder-proxy.py /app/geocoder-proxy.py

RUN mkdir -p /data /config \
    && useradd --system --uid 1000 --no-create-home --shell /usr/sbin/nologin appuser \
    && chown -R appuser:appuser /app /data

USER appuser

EXPOSE 2322

VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD ["python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:2322/health', timeout=3)"]

CMD ["python3", "/app/geocoder-proxy.py"]

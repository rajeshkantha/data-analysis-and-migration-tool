FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /srv

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app ./app

RUN useradd --uid 10001 --create-home appuser \
    && mkdir -p /data \
    && chown appuser /data
USER appuser

# Inside the container the app must listen on all interfaces; docker-compose
# publishes it on 127.0.0.1 only, so it is still reachable from this machine only.
ENV HOST=0.0.0.0 \
    PORT=8000 \
    DATA_DIR=/data

EXPOSE 8000
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4)"

CMD ["python", "-m", "app"]

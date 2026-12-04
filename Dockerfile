FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    CHECK_MENTOR_WORKSPACE=/app/workspace \
    HOST=0.0.0.0

WORKDIR /app

# Non-root runtime user
RUN addgroup --system --gid 10001 app \
    && adduser --system --uid 10001 --ingroup app app

COPY requirements.txt requirements-server.txt ./
RUN pip install --no-cache-dir -r requirements-server.txt

COPY --chown=app:app . .

RUN mkdir -p /app/workspace /app/output /app/log /app/cache \
    && chown -R app:app /app/workspace /app/output /app/log /app/cache

USER app

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4)"

# A single worker is required by the in-process job queue. For horizontal
# scaling, replace the executor with an external queue (Celery/RQ) or run
# multiple independent instances behind a queue-aware router.
#
# server.py enables proxy headers only for FORWARDED_ALLOW_IPS (default:
# 127.0.0.1). Set it to your reverse proxy's address; never use "*" on a
# publicly reachable socket.
CMD ["python", "server.py"]

FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Install dependencies first for better layer caching.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Application code and the deterministic sample image.
COPY app ./app
COPY sample-images ./sample-images

# Run as a non-root user; the image directory is additionally mounted
# read-only in docker-compose.yml.  /data/state is the writable verify
# progress directory (backed by a named volume in compose); creating it
# here makes Docker initialize the named volume with appuser ownership.
RUN useradd --system --uid 10001 appuser \
    && mkdir -p /data/state \
    && chown -R appuser:appuser /app /data/state
USER appuser

EXPOSE 8000

HEALTHCHECK --interval=5s --timeout=5s --start-period=2s --retries=12 \
    CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3); sys.exit(0 if r.status == 200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]

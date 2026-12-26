# ── Base ──────────────────────────────────────────────────────
FROM python:3.12-slim AS base
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
# Upgrade OS packages to pick up latest security patches
# tesseract-ocr reads text in photos for the ID document check
RUN apt-get update && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends tesseract-ocr \
    && rm -rf /var/lib/apt/lists/*

# ── Development ───────────────────────────────────────────────
FROM base AS development
COPY requirements.txt requirements-dev.txt ./
RUN pip install --no-cache-dir -r requirements.txt -r requirements-dev.txt
COPY . .
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--reload"]

# ── Production ────────────────────────────────────────────────
FROM base AS production

# Install GDAL/spatial deps for Shapefile export (spec §16) and
# postgresql-client for pg_isready in entrypoint.sh
RUN apt-get update && apt-get install -y --no-install-recommends \
        libgdal-dev \
        gdal-bin \
        python3-gdal \
        libgeos-dev \
        libproj-dev \
        postgresql-client \
        curl \
        g++ \
    && pip install --no-cache-dir "GDAL==$(gdal-config --version)" \
    && apt-get purge -y --auto-remove g++ \
    && rm -rf /var/lib/apt/lists/*

# Layer-cache optimisation: install deps before copying application code
# so that code changes don't invalidate the pip layer.
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
    && pip install --no-cache-dir gunicorn

COPY . .
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

EXPOSE 8000

# Gunicorn reads WEB_CONCURRENCY itself as its worker-count default whenever
# --workers isn't passed on the CLI, so it must NOT be hardcoded in CMD below
# or this env var becomes a no-op. Default of 4 preserves prior behaviour;
# override via docker-compose's WEB_CONCURRENCY env var to tune per-host.
ENV WEB_CONCURRENCY=4

ENTRYPOINT ["/entrypoint.sh"]
CMD ["gunicorn", "app.main:app", \
     "--worker-class", "uvicorn.workers.UvicornWorker", \
     "--bind", "0.0.0.0:8000", \
     "--forwarded-allow-ips", "*", \
     "--proxy-protocol"]
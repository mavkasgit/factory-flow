FROM python:3.15-slim-bookworm

# Ревизия для `npm run prod:status`: её передаёт `scripts/prod-up.mjs`
# через `build.args` (OCI-метка, канон provenance).
ARG GIT_REVISION=unknown
LABEL org.opencontainers.image.revision=$GIT_REVISION

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libpq-dev \
    postgresql-client \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Clean stale Python cache (old migration .pyc files)
RUN find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true

# Create storage directories
RUN mkdir -p /app/storage/products /app/storage/imports && chmod -R 755 /app/storage

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]

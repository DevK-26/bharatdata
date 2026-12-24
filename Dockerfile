# One image for both Python services: `api` (uvicorn) and `ingest` (celery).
# docker-compose.yml picks the command per service. On a host that supplies no command (Render), the default
# CMD below runs the API on $PORT, or on 8000 when PORT is unset.
FROM python:3.12-slim
WORKDIR /app

# Install dependencies first so code edits don't bust the pip layer.
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir .

# The registry is read at runtime (BHARATDATA_REGISTRY_DIR, default ./registry).
COPY registry ./registry

# Where the data lives. The code reads these two variables (BHARATDATA_RAW_DIR / BHARATDATA_CLEAN_DIR); their
# built-in defaults are relative paths under /app, which the non-root user below cannot create, so the image
# points them at the data directories instead. docker-compose.yml mounts a named volume on each path.
ENV BHARATDATA_RAW_DIR=/data/raw \
    BHARATDATA_CLEAN_DIR=/data/clean

# Never run as root inside the container. The directories are created and chowned HERE because Docker copies a
# mount point's owner into a brand-new named volume on first use: that is what lets the non-root user write to
# /data/raw (immutable fetches), /data/clean (Parquet snapshots) and /data/beat (scheduler state).
RUN useradd --create-home --uid 1000 bharat \
    && mkdir -p /data/raw /data/clean /data/beat \
    && chown bharat /data/raw /data/clean /data/beat
USER bharat

EXPOSE 8000
# bharatdata.serve = uvicorn bharatdata.api.main:app on 0.0.0.0:${PORT:-8000}, plus the optional boot-time
# sample-file restore (BHARATDATA_SEED_ON_START, off unless set). docker-compose.yml overrides this command.
CMD ["python", "-m", "bharatdata.serve"]

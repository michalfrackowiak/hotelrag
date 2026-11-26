# Backend image. Build from the repository root so the pinned lock file and
# the Alembic configuration/migrations are available in the build context.
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app:/app/backend

WORKDIR /app

# Install the pinned dependency set first so this layer is cached independently
# of application code changes. No .env file or secret is copied into the image.
COPY requirements.lock.txt /app/requirements.lock.txt
RUN pip install --no-cache-dir -r /app/requirements.lock.txt

# The backend uses flat imports (e.g. `from config import settings`), so it must
# run from /app/backend. Alembic is also launchable from that directory via
# `docker compose exec backend alembic upgrade head`.
COPY backend/ /app/backend/
COPY alembic.ini /app/backend/alembic.ini
COPY migrations/ /app/backend/migrations/

WORKDIR /app/backend

RUN useradd --create-home --uid 10001 appuser \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]

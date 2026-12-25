FROM python:3.12-slim

WORKDIR /app

# Install uv for fast reproducible installs
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

COPY backend/pyproject.toml backend/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY backend/app ./app
COPY backend/data ./data
COPY backend/alembic.ini ./alembic.ini
COPY dataset /dataset

ENV PYTHONUNBUFFERED=1
ENV DATASET_DIR=/dataset
EXPOSE 8000

CMD ["sh", "-c", "uv run --no-sync alembic upgrade head && uv run --no-sync python -m data.seed && uv run --no-sync uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]

# Application image for the API and the migration job. Runs as a non-root user.
FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN useradd --create-home --uid 10001 app \
    && mkdir /data \
    && chown app:app /data

WORKDIR /app
COPY pyproject.toml alembic.ini ./
COPY src ./src
COPY migrations ./migrations
RUN pip install .

USER app
EXPOSE 8000
CMD ["uvicorn", "--factory", "repo_agent.api.app:create_app", "--host", "0.0.0.0", "--port", "8000"]

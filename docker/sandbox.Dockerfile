# Image for running untrusted repository tests. It has no application code and
# no secrets: only Python and pytest. Run without network by the sandbox adapter.
# Build once:  docker build -f docker/sandbox.Dockerfile -t repo-agent-sandbox:1 .
FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN pip install pytest==9.1.1 \
    && useradd --create-home --uid 10001 sandbox

USER 10001
WORKDIR /work

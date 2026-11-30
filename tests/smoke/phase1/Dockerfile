# Phase 1 smoke Job image (issue #12, ADR-0006). Built inside minikube by
# `make smoke-phase1` (minikube image build), tagged with a content hash of
# the files below, run with imagePullPolicy: Never. Nothing is installed at
# Job run time.
#
# Pins: python 3.12.13-slim-bookworm and uv 0.11.6 (the repo's uv), both by
# multi-arch index digest. Python packages come only from uv.lock in this
# directory (`uv sync --frozen`).

FROM ghcr.io/astral-sh/uv:0.11.6@sha256:b1e699368d24c57cda93c338a57a8c5a119009ba809305cc8e86986d4a006754 AS uv

FROM docker.io/library/python:3.12.13-slim-bookworm@sha256:4766d8b510c428e595d74b9cc5bbb2fae8e26316fffb4adc89908d79aacd58a2 AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /src
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

FROM docker.io/library/python:3.12.13-slim-bookworm@sha256:4766d8b510c428e595d74b9cc5bbb2fae8e26316fffb4adc89908d79aacd58a2
COPY --from=build /opt/venv /opt/venv
WORKDIR /app
COPY phase1_roundtrip.py phase1_smoke.py ./
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp
# Numeric non-root user, so runAsNonRoot can verify it.
USER 65532:65532
ENTRYPOINT ["python", "/app/phase1_smoke.py"]

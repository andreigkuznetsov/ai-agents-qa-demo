FROM ghcr.io/astral-sh/uv:0.13.9@sha256:d3b601f0c7b118bc1753febf7c41cc80981df678445e0254284eecf84db79a7d AS uv
FROM python:3.13.18-slim-bookworm@sha256:a5a7017efc5969e00ae2b91c8eb0631049a569652aa4ffc4501769049ae45c72 AS base
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PATH=/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin
FROM base AS deps
COPY --from=uv /uv /usr/local/bin/uv
COPY backend/pyproject.toml backend/uv.lock ./
RUN UV_PYTHON_DOWNLOADS=never uv sync --locked --no-dev --no-cache
FROM base AS isolated
COPY --from=deps /app/.venv .venv/
COPY backend/app/__init__.py backend/app/cloudru_diagnostic.py backend/app/cloudru_diagnostic_live.py backend/app/logistics_agent_budget.py backend/app/logistics_agent_cloudru.py backend/app/logistics_agent_model.py backend/app/logistics_agent_storage_posix.py backend/app/logistics_agent_tools.py backend/app/logistics_agent_transport.py app/
COPY scripts/kt4_slot2/worker.py worker.py
RUN --network=none chmod -R a+rX .venv app && chmod 0644 worker.py
USER 10004:10004
RUN --network=none .venv/bin/python -B -c "import worker"
LABEL org.opencontainers.image.revision=5c5e5e50113d4e49051a7d311807394c6a677924 io.kt4.purpose=diagnostic-slot2
ENTRYPOINT ["/usr/bin/sleep"]
CMD ["infinity"]

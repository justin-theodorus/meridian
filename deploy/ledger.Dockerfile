FROM ghcr.io/astral-sh/uv:python3.13-trixie AS build
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON=/usr/local/bin/python3
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-default-groups --group ledger --no-install-project
COPY . .
RUN uv sync --locked --no-default-groups --group ledger --no-editable

FROM python:3.13-slim-trixie
RUN useradd --system --no-create-home meridian
COPY --from=build /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1
USER meridian
CMD ["meridian-ledger", "consume"]

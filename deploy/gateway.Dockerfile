FROM node:26-slim AS dashboard
WORKDIR /dashboard
COPY dashboard/package.json dashboard/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY dashboard .
RUN npm run build

FROM ghcr.io/astral-sh/uv:python3.13-trixie AS build
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON=/usr/local/bin/python3
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-default-groups --group gateway --no-install-project
# Not everything, so that a change to the dashboard does not build the native module again.
COPY CMakeLists.txt LICENSE ./
COPY cpp cpp
COPY src src
RUN uv sync --locked --no-default-groups --group gateway --no-editable

FROM python:3.13-slim-trixie
RUN useradd --system --no-create-home meridian
COPY --from=build /app/.venv /app/.venv
COPY --from=dashboard /dashboard/dist /app/dashboard
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 MERIDIAN_GATEWAY_DASHBOARD_DIR=/app/dashboard
USER meridian
EXPOSE 8000
CMD ["uvicorn", "--factory", "meridian.gateway:create_app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]

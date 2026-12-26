# The live Simulator. Build from the repository root and keep its Tape on a volume of its own:
#
#   docker build -f deploy/simulator.Dockerfile -t meridian-simulator .
#   docker run -d --name simulator --restart unless-stopped -v simulator:/data meridian-simulator
#
# It serves the Venue interface on port 8100 without authentication, so only the gateway may reach
# it: never publish the port. The Tape holds every order it ever took. Without it the Simulator has
# no orders and would give fill IDs out again that the gateway already has.
#
# MERIDIAN_SYMBOLS, MERIDIAN_STREAM_URL and MERIDIAN_REST_URL override what it follows and where.
# MERIDIAN_SIMULATOR_QUEUE_MODEL is proportional (the default) or pessimistic. It is fixed when the
# Tape is new: later starts take the Tape's, and refuse to run when the variable names another.

FROM python:3.13-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.11.21 /uv /bin/
RUN apt-get update \
    && apt-get install -y --no-install-recommends g++ zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*
ENV UV_PYTHON_DOWNLOADS=0 UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-default-groups --group simulator --no-install-project
COPY . .
RUN uv sync --locked --no-default-groups --group simulator --no-editable

FROM python:3.13-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends libstdc++6 zlib1g \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --uid 10001 simulator \
    && install -d -o simulator /data
COPY --from=build /app/.venv /app/.venv
ENV MERIDIAN_TAPE_DIR=/data/tape MERIDIAN_SIMULATOR_HOST=0.0.0.0
USER simulator
VOLUME /data
EXPOSE 8100
HEALTHCHECK --interval=5s --start-period=60s --start-interval=1s \
    CMD ["/app/.venv/bin/python", "-c", "import urllib.request as r; r.urlopen('http://127.0.0.1:8100/healthz')"]
CMD ["/app/.venv/bin/python", "-m", "meridian.simulator"]

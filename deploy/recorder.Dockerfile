# The live recorder. Build from the repository root and keep the Tape on a volume:
#
#   docker build -f deploy/recorder.Dockerfile -t meridian-recorder .
#   docker run -d --name recorder --restart unless-stopped -v tape:/data meridian-recorder
#
# MERIDIAN_SYMBOLS, MERIDIAN_STREAM_URL and MERIDIAN_REST_URL override what it records and from where.
#
# With MERIDIAN_METRICS_PORT set it serves Prometheus metrics there, without authentication. Publish
# that port on a private address only, such as `-e MERIDIAN_METRICS_PORT=9464 -p 10.0.0.5:9464:9464`,
# and give the address to the stack's Prometheus (deploy/prometheus/targets/README.md).
#
# A Tape's coverage report: docker exec recorder /app/.venv/bin/python -m meridian.coverage /data/tape

FROM python:3.13-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.11.21 /uv /bin/
RUN apt-get update \
    && apt-get install -y --no-install-recommends g++ zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*
ENV UV_PYTHON_DOWNLOADS=0 UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-default-groups --group recorder --no-install-project
COPY . .
RUN uv sync --locked --no-default-groups --group recorder --no-editable

FROM python:3.13-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends libstdc++6 zlib1g \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --uid 10001 recorder \
    && install -d -o recorder /data
COPY --from=build /app/.venv /app/.venv
ENV MERIDIAN_TAPE_DIR=/data/tape
USER recorder
VOLUME /data
CMD ["/app/.venv/bin/python", "-m", "meridian.recorder"]

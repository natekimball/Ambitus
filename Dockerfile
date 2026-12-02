# Rollout platform image: web + worker in one container. Rollouts run on Daytona, so no Docker-in-Docker is needed.
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates curl openssh-client procps \
    && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv
WORKDIR /srv
COPY platform/pyproject.toml platform/uv.lock ./
RUN uv sync --frozen --no-install-project --no-dev
ENV PATH=/srv/.venv/bin:$PATH \
    DATA_DIR=/data \
    TASKS_SOURCE_DIR=/srv/tasks \
    PYTHONUNBUFFERED=1
# Task bundles ship in the image and are imported (content-addressed) into /data/tasks at startup.
COPY starter/tasks /srv/tasks
COPY platform/app /srv/app
COPY platform/start.sh /srv/start.sh
EXPOSE 8080

CMD ["/srv/start.sh"]

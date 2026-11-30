# Two images from one file:
#   base    python + git: telegram, worker and backup (no Claude Code at all)
#   runner  python + Claude Code: the only image that can run claude
#
#   docker compose build      (compose picks the target per service)

FROM python:3.12-slim AS base

# git: the worker commits data/memory hourly. tzdata: cron schedules are local time (TZ).
RUN apt-get update \
 && apt-get install -y --no-install-recommends git tzdata \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --create-home --uid 1000 jothe \
 # Mounted folders belong to your Mac user, not to `jothe`: let git use them anyway.
 && git config --system --add safe.directory '*' \
 # Who the hourly memory/history commits are by (a repo's own user.name still wins).
 && git config --system user.name Jothe && git config --system user.email jothe@localhost \
 # Mount points created here, owned by jothe, so new named volumes inherit that owner.
 && mkdir -p /app/data /state /run/jothe \
 && chown jothe:jothe /app/data /state /run/jothe

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    JOTHE_STATE_DIR=/state \
    JOTHE_RUNNER_SOCKET=/run/jothe/runner.sock
COPY --chown=jothe:jothe *.py ./
USER jothe


FROM python:3.12-slim AS runner

RUN apt-get update \
 && apt-get install -y --no-install-recommends curl ca-certificates tzdata \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --create-home --uid 1000 jothe \
 && mkdir -p /app/data /run/jothe \
 && chown jothe:jothe /app/data /run/jothe

USER jothe
# Native installer -> /home/jothe/.local/bin/claude. Pinned by the image: rebuild to update
# (the auto-updater would write into the agent's HOME instead).
RUN curl -fsSL https://claude.ai/install.sh | bash
ENV PATH=/home/jothe/.local/bin:$PATH \
    DISABLE_AUTOUPDATER=1 \
    PYTHONUNBUFFERED=1 \
    JOTHE_RUNNER_SOCKET=/run/jothe/runner.sock

WORKDIR /app
# Only what runner.py needs. No db.py, no telegram.py: not even the code is here.
COPY --chown=jothe:jothe runner.py jothe_core.py memory.py ./
CMD ["python3", "runner.py"]

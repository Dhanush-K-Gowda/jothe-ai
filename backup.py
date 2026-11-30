#!/usr/bin/env python3
"""
Off-machine backup: push data/memory and data/history to two private GitHub repos.

    jothe-memory    data/memory/    (the worker commits it hourly, agent-written messages)
    jothe-history   data/history/   (the worker commits it hourly too)

Runs in its own `backup` container. It's the only one with the GitHub credential: a
fine-grained token that can read/write the contents of just those two repos. The worker
(which commits) has no internet; the runner (which talks to Claude) never sees the token.
Both folders are mounted read-only here: this only pushes, it can't change anything.

Every minute it checks each repo's HEAD and pushes when it moved, so a commit is on
GitHub about a minute later. No token -> it does nothing.

    ./setup                              step 4 sets GITHUB_BACKUP_TOKEN (+ _OWNER)
    docker compose logs backup           what it pushed
    Restore: README, "Backups".
"""

from __future__ import annotations

import base64
import os
import subprocess
import time
from datetime import datetime

REPOS = {"jothe-memory": "/backup/memory", "jothe-history": "/backup/history"}
CHECK_EVERY = 60                 # seconds
TOKEN = os.environ.get("GITHUB_BACKUP_TOKEN", "")
OWNER = os.environ.get("GITHUB_BACKUP_OWNER", "")


def log(msg: str) -> None:
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] backup: {msg}", flush=True)


def git_env() -> dict[str, str]:
    """
    The token goes in an HTTP header set through the environment: not in the URL (git
    prints URLs in errors), not on the command line (visible in `ps`), not on disk.
    """
    basic = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    return dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_CONFIG_COUNT="1",
                GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
                GIT_CONFIG_VALUE_0=f"Authorization: Basic {basic}")


def git(repo: str, *args: str) -> str:
    r = subprocess.run(["git", "-C", repo, *args], env=git_env(),
                       capture_output=True, text=True, timeout=300)
    if r.returncode:
        raise RuntimeError((r.stderr or r.stdout).replace(TOKEN, "***").strip()[-300:])
    return r.stdout.strip()


def head_of(path: str) -> str | None:
    """HEAD's sha, or None if there's no repo or no commit yet (the worker creates, then commits)."""
    if not os.path.isdir(os.path.join(path, ".git")):
        return None
    r = subprocess.run(["git", "-C", path, "rev-parse", "-q", "--verify", "HEAD"],
                       capture_output=True, text=True)
    return r.stdout.strip() or None


def push(name: str, path: str) -> str | None:
    """Push HEAD to the repo's main branch. Returns the sha pushed, None if nothing to push."""
    head = head_of(path)
    if not head:
        return None
    # Plain URL push: doesn't write remote-tracking refs, so a read-only repo is fine.
    git(path, "push", "-q", f"https://github.com/{OWNER}/{name}.git", "HEAD:refs/heads/main")
    return head


def main() -> None:
    if not (TOKEN and OWNER):
        log("Off: no GITHUB_BACKUP_TOKEN / GITHUB_BACKUP_OWNER (./setup, step 4).")
        while True:
            time.sleep(86400)                         # stay up quietly; restart re-reads env
    log(f"Pushing {', '.join(REPOS)} to github.com/{OWNER} when they change.")
    pushed: dict[str, str] = {}
    while True:
        for name, path in REPOS.items():
            try:
                head = head_of(path)
                if head and pushed.get(name) != head:
                    pushed[name] = push(name, path)
                    log(f"{name}: pushed {head[:7]}")
            except Exception as e:
                log(f"{name}: push failed: {e}")
        time.sleep(CHECK_EVERY)


if __name__ == "__main__":
    main()

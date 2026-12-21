#!/usr/bin/env python3
"""
Version history: every hour, commit data/memory/ and data/history/ (each its own git
repo) if they changed. Memory gets an agent-written message; history a plain one.

    hourly     worker creates a system schedule '/commit' at COMMIT_CRON
    by hand    python3 commit.py       (queues a commit; the worker runs it)

A fresh agent reviews the diff and writes the commit message; the harness runs git
itself, so the agent never needs git (or Bash) permissions and can't rewrite history.
The worker has no internet: backup.py (its own container) pushes the commits.

See / undo changes:
    git -C data/memory log -p
    git -C data/memory revert <sha>
    git -C data/history log --stat
"""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime

import db
import memory
from jothe_core import log, run_task

COMMIT_CRON = "0 * * * *"        # hourly, on the hour
COMMIT_MODEL = "sonnet"          # writing a commit message is easy
MAX_DIFF_CHARS = 20000           # don't send a novel; the stat at the top covers the rest

PROMPT = """Time to commit. Below is the diff of your memory folder since the last commit.
Review it and write the git commit message for it. Don't change any files.

Format: one summary line under 72 characters (what changed about what you know, e.g.
"Note move to Mysore; add reply-language order"), a blank line, then 1-5 short bullets.
Reply with ONLY the commit message, no preamble, no code fences.

{diff}"""


def ensure_schedule(conn) -> None:
    tid = db.ensure_system_schedule(conn, "/commit", COMMIT_CRON, model=COMMIT_MODEL)
    if tid:
        log(f"Created hourly memory commit schedule #{tid} ({COMMIT_CRON})")


def _message(diff: str, batch_id: str | None, model: str) -> tuple[str, dict | None]:
    if len(diff) > MAX_DIFF_CHARS:
        diff = diff[:MAX_DIFF_CHARS] + "\n…[diff trimmed]"
    try:
        res = run_task(PROMPT.format(diff=diff), model=model, batch_id=batch_id)
    except Exception as e:
        res = {"ok": False, "error": str(e)}
    text = res.get("reply", "").strip().strip("`").strip() if res["ok"] else ""
    if not text:  # the commit matters more than a pretty message
        log(f"Commit message failed ({res.get('error', 'empty')[:120]}), using a plain one")
        files = memory.git("diff", "--cached", "--name-only").split()
        text = f"Update memory ({len(files)} file{'s' * (len(files) != 1)})\n\n" + \
               "\n".join(f"- {f}" for f in files)
    return text, res.get("usage")


def commit(batch_id: str | None = None, model: str = COMMIT_MODEL) -> tuple[str, dict | None]:
    """Commit pending memory changes. Returns (one-line result, run usage or
    None when no claude run happened)."""
    memory.ensure()
    diff = memory.pending_diff()          # stages everything
    if not diff.strip():
        return "Nothing to commit.", None
    msg, usage = _message(diff, batch_id, model)
    subprocess.run(["git", "-C", memory.MEMORY_DIR, "commit", "-q", "-F", "-"],
                   input=msg, text=True, check=True)
    sha = memory.git("rev-parse", "--short", "HEAD").strip()
    return f"Committed {sha}: {msg.splitlines()[0]}", usage


def commit_history() -> str:
    """Commit new lines in the day logs. Created as a repo the first time."""
    os.makedirs(memory.HISTORY_DIR, exist_ok=True)
    git = lambda *a: memory.git(*a, repo=memory.HISTORY_DIR)  # noqa: E731
    if not os.path.isdir(os.path.join(memory.HISTORY_DIR, ".git")):
        git("init", "-q", "-b", "main")
        log(f"History: created git repo in {memory.HISTORY_DIR}")
    git("add", "-A")
    if not git("status", "--porcelain").strip():
        return "History: nothing to commit."
    git("commit", "-q", "-m", f"History up to {datetime.now():%Y-%m-%d %H:%M}")
    return f"History: committed {git('rev-parse', '--short', 'HEAD').strip()}"


def run(conn, event) -> None:
    """Worker calls this for an event with kind='commit'."""
    try:
        text, usage = commit(event["batch_id"], event["model"] or COMMIT_MODEL)
        result = text + " " + commit_history()
    except Exception as e:
        status = db.fail(conn, event["id"], f"{type(e).__name__}: {e}")
        log(f"Memory commit failed -> {status}: {e}")
        return
    if usage is not None:  # a claude run happened; record what it cost
        try:
            db.record_run(conn, batch_id=event["batch_id"], source="commit",
                          model=event["model"] or COMMIT_MODEL, outcome="ok",
                          usage=usage)
        except Exception as e:
            log(f"Commit: recording usage failed: {type(e).__name__}: {e}")
    db.complete_run(conn, [event["id"]], event["batch_id"], result, None)
    log(f"Memory: {result}")


if __name__ == "__main__":
    conn = db.connect()
    event_id = conn.execute("INSERT INTO events (source, message, kind, model) "
                            "VALUES ('cli', '/commit', 'commit', ?)", (COMMIT_MODEL,)).lastrowid
    print(f"Queued memory commit as event #{event_id}; the worker runs it.", file=sys.stderr)

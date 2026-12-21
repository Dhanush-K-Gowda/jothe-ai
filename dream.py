#!/usr/bin/env python3
"""
Dreaming: a separate run that reviews everything Jothe handled since the last dream
and updates data/memory/ to match. The strategy lives in the dreaming skill
(data/agent-home/.claude/skills/dreaming/SKILL.md); this file only starts the run.

    nightly        worker creates a system schedule '/dream' at DREAM_CRON (local time)
    by hand        python3 dream.py           (queues a dream; the worker runs it)
    from Telegram  send /dream                (summary comes back to Telegram)

A dream is its own session: no chat context, and it doesn't touch the global
conversation (session.json / history.jsonl). It reads what happened through the
handled_since MCP tool, which queries events + outbox.
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timezone

import db
import memory
from jothe_core import DATA_DIR, add_usage, log, run_task

DREAM_CRON = "0 3 * * *"          # every night at 03:00 local; missed (asleep) -> runs on wake
DREAM_MODEL = "opus"              # deciding what's worth remembering is the careful part
LAST_DREAM = os.path.join(DATA_DIR, "last-dream")   # UTC start time of the last good dream
EPOCH = "1970-01-01 00:00:00"


def last_dream() -> str:
    try:
        with open(LAST_DREAM) as f:
            return f.read().strip() or EPOCH
    except FileNotFoundError:
        return EPOCH


def ensure_schedule(conn) -> None:
    tid = db.ensure_system_schedule(conn, "/dream", DREAM_CRON, model=DREAM_MODEL)
    if tid:
        log(f"Created nightly dream schedule #{tid} ({DREAM_CRON})")


def run(conn, event, should_cancel=None) -> None:
    """Worker calls this for an event with kind='dream'."""
    since = last_dream()
    started = datetime.now(timezone.utc).strftime(db.TIME_FMT)
    batch_id = event["batch_id"]
    log(f"Dream {batch_id}: reviewing everything handled since {since} UTC")

    prompt = (f"Time to dream. Use the dreaming skill to review everything handled since "
              f"{since} UTC and update your memory to match.")
    try:
        result = run_task(prompt, model=event["model"] or DREAM_MODEL, batch_id=batch_id,
                          should_cancel=should_cancel)
    except Exception as e:
        result = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    memory.check()  # the index rule holds even if the dream forgot a line
    # Recorded after any cleanup run below merges its usage in (ok path);
    # error/timeout/cancel record here, before the branches return via fail.
    def _record(res):
        try:
            db.record_run(conn, batch_id=batch_id, source="dream",
                          model=event["model"] or DREAM_MODEL, started_at=started,
                          outcome=("ok" if res["ok"] else
                                   res.get("failure_kind") if res.get("failure_kind")
                                   in ("timeout", "cancelled") else "error"),
                          failure_kind=res.get("failure_kind"),
                          session_id=res.get("session_id"), usage=res.get("usage"))
        except Exception as e:
            log(f"Dream {batch_id}: recording usage failed: {type(e).__name__}: {e}")

    if result["ok"]:
        result = _cleanup_if_oversized(result, batch_id, event["model"] or DREAM_MODEL,
                                       should_cancel=should_cancel)
        # Only after a dream that finished: a failed dream retries the same window.
        # The START time, so anything handled during the dream is reviewed next time.
        _record(result)
        with open(LAST_DREAM, "w") as f:
            f.write(started)
        db.complete_run(conn, [event["id"]], batch_id, result["reply"], result["session_id"])
        log(f"Dream {batch_id} done: {result['reply'][:200]!r}")
    elif result.get("failure_kind") in ("timeout", "cancelled"):
        _record(result)
        # Stopped on purpose: no immediate retries (each is an opus run), and
        # last-dream is untouched, so the next dream reviews the same window.
        db.finish_failed(conn, [event["id"]], result["error"])
        if event["source"] != "none":  # a person asked for this dream: tell them
            note = ("Dreaming took too long, so I stopped it. "
                    "The next dream will review the same window."
                    if result["failure_kind"] == "timeout"
                    else "Cancelled that dream. The next dream will review the same window.")
            db.add_outbox(conn, event["source"], note, batch_id)
        log(f"Dream {batch_id} {result['failure_kind']}: {result['error'][:200]}")
    else:
        _record(result)
        # db.fail backs off before a retry, and fails a permanent error (bad
        # auth...) at once instead of burning opus runs on it. Either way the
        # window is untouched: the next dream reviews the same span.
        status = db.fail(conn, event["id"], result["error"])
        log(f"Dream {batch_id} failed -> {status}: {result['error'][:200]}")
        if status == "failed" and event["source"] != "none":
            # A person asked for this dream: tell them now, not never. The
            # nightly dream (source 'none') has nobody to tell; the log has it.
            note = ("Dreaming failed, and retrying won't help: it looks like a "
                    "setup problem (login, billing or model). The next dream "
                    "will review the same window."
                    if db.is_permanent_error(result["error"]) else
                    "Dreaming failed after retries. The next dream will "
                    "review the same window.")
            db.add_outbox(conn, event["source"], note, batch_id)


def _cleanup_if_oversized(result: dict, batch_id: str, model: str,
                          should_cancel=None) -> dict:
    """
    The harness checks the dream's work: if the always-loaded files grew past their
    limits, resume the SAME dream session (it knows what it just did) and ask for a trim.
    """
    problems = memory.oversized()
    if not problems:
        return result
    log(f"Dream {batch_id}: {'; '.join(problems)} -> asking for a cleanup")
    cleanup = run_task(
        "[System check] " + "; ".join(problems) + ". These files are loaded into every "
        "session, so get them under the limit with small edits: move detailed or rarely "
        "needed orders out of instructions.md into a node (with a line in index.md), merge "
        "nodes on related topics into one, and shorten index lines. Don't lose information, "
        "move it. Finish with a short summary of what you changed.",
        model=model, batch_id=batch_id, resume_id=result["session_id"],
        should_cancel=should_cancel)
    memory.check()
    # The cleanup is part of this dream's cost, ok or not.
    if result.get("usage") is not None:
        add_usage(result["usage"], cleanup.get("usage"))
    if cleanup["ok"]:
        result["reply"] += "\n\nCleanup: " + cleanup["reply"]
    still = memory.oversized()
    if still:
        result["reply"] += "\n\n(Still over the limit: " + "; ".join(still) + ")"
    return result


def enqueue_dream(conn, source: str = "none",
                  telegram_update_id: int | None = None) -> int | None:
    """
    Queue a dream now. source = where the summary goes ('none' = store only).
    With telegram_update_id the dedupe row is written in the same transaction
    (see db.enqueue), so a redelivered /dream queues one dream, not two.
    Returns None for a redelivery.
    """
    if telegram_update_id is None:
        return conn.execute("INSERT INTO events (source, message, kind, model) "
                            "VALUES (?, '/dream', 'dream', ?)", (source, DREAM_MODEL)).lastrowid
    conn.execute("BEGIN IMMEDIATE")
    try:
        if not db.record_telegram_update(conn, telegram_update_id):
            conn.execute("ROLLBACK")
            return None
        event_id = conn.execute("INSERT INTO events (source, message, kind, model) "
                                "VALUES (?, '/dream', 'dream', ?)",
                                (source, DREAM_MODEL)).lastrowid
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return event_id


if __name__ == "__main__":
    conn = db.connect()
    event_id = enqueue_dream(conn, source="cli")
    print(f"Queued dream as event #{event_id} (last dream: {last_dream()} UTC). "
          f"The worker runs it; the summary shows up in console.py.", file=sys.stderr)

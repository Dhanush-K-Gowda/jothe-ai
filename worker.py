#!/usr/bin/env python3
"""
Jothe worker: loops forever, picks pending events from data/jothe.db, runs them
through Claude, and writes the reply back.

    batch:     [msg1, msg2, msg3] -> start claude -> reply
    steering:  msg1 -> start claude -> working... <- msg2 -> adjusts -> reply

- Batch: chat messages already pending when a run starts are joined into one prompt.
- Steering: chat messages that arrive while Claude is working are written into the
  running process (stream-json stdin), so it can change direction mid-task.
- Every event in a run gets the same reply and the same batch_id.
- Messages arriving after the run's first result wait for the next run.
- Timers (set by Claude through mcp_server.py) are checked every tick; due ones
  become events with kind='timer' and run alone. A bad timer row is quarantined
  (cancelled, error recorded) instead of crashing the loop.
- A failed run retries after exponential backoff with jitter (db.next_attempt_at),
  not immediately; a permanent error (bad auth, no credit) fails at once and
  the person is told then, not after three identical failures.
- A run has a deadline (JOTHE_RUN_TIMEOUT_SECS) and /cancel on Telegram stops
  it via a flag in the DB (db.controls) that is polled while it runs. A run
  stopped either way is finished for good, not retried, and the person is told.
- Dreams (kind='dream', nightly or /dream) run in their own session: see dream.py.
- Memory commits (kind='commit', hourly) version data/memory: see commit.py.
- Every chat/timer run is appended to data/history/YYYY-MM-DD.md (history.py).

Usage:
    source .envrc
    python3 worker.py

Stop with Ctrl-C. An event interrupted mid-run is reset to 'pending' on next start.
Only run ONE worker for now (see db.reset_stuck).
"""

import signal
import time
from datetime import datetime, timezone

import commit
import db
import dream
import history
import mcp_server
import memory
from jothe_core import (DEFAULT_MODEL, MCP_BIND, MCP_TOKEN, ensure_claude, log,
                         run_turn, use_runner)

IDLE_POLL_SECS = 1   # how long to sleep when the queue is empty
# What the person gets when a run gives up. No error text: the outbox goes straight to
# their chat, and an upstream error can carry a token, a path or worse. The log has it.
FAILED_NOTE = (f"I couldn't finish that one after {db.MAX_ATTEMPTS} tries. "
               "Send it again if you want another go.")
# Permanent failure (auth/billing/model): no retries were burned, and sending
# it again won't help until the setup is fixed. Say that, still with no error text.
PERMANENT_NOTE = ("I couldn't finish that one, and retrying won't help: it looks "
                  "like a setup problem (login, billing or model). "
                  "Fix that, then send it again.")
# Stopped on purpose (deadline, or the person said /cancel): say so plainly,
# and do not retry — a retry would hang again or ignore the /cancel.
STOPPED_NOTES = {
    "timeout": "That run took too long, so I stopped it. "
               "Send it again if you want another go.",
    "cancelled": "Cancelled that run. Send it again if you still want it done.",
}


def run(conn, events) -> None:
    batch_id = events[0]["batch_id"]

    def should_cancel() -> bool:
        # Polled about once a second while claude runs (see jothe_core).
        return db.cancel_requested(conn, batch_id)

    try:
        if events[0]["kind"] == "dream":   # non-chat events are always claimed alone
            dream.run(conn, events[0], should_cancel=should_cancel)
            return
        if events[0]["kind"] == "commit":
            commit.run(conn, events[0])
            return
        model = events[0]["model"] or DEFAULT_MODEL   # first event's model wins
        ids = [e["id"] for e in events]
        log(f"Run {batch_id}: events {ids}" + (" (batched)" if len(ids) > 1 else ""))

        claimed_steering: list[int] = []

        def more_messages() -> list[tuple[int, str]]:
            # Called by run_turn about once a second while Claude is working.
            if should_cancel():
                return []  # leave new messages queued for the next run
            new = db.claim_more(conn, batch_id)
            # Claimed is not the same as seen: only join the run's ids once
            # run_turn confirms the steering write landed (steered_ids).
            claimed_steering.extend(e["id"] for e in new)
            return [(e["id"], e["message"]) for e in new]

        started = time.monotonic()
        started_at = datetime.now(timezone.utc).strftime(db.TIME_FMT)
        try:
            result = run_turn([e["message"] for e in events], more_messages, model=model,
                              batch_id=batch_id, should_cancel=should_cancel)
        except Exception as e:  # never let one bad run kill the loop
            # steered_ids is unknown here, so every claimed steering event is
            # released below: nothing is lost, though one that did land may be
            # processed again when the batch retries.
            result = {"ok": False, "error": f"{type(e).__name__}: {e}"}

        # Observability: one runs row per run, whatever the outcome. Guarded:
        # recording must never break the run it describes.
        try:
            db.record_run(
                conn, batch_id=batch_id, source=events[0]["kind"], model=model,
                started_at=started_at,
                outcome=("ok" if result["ok"] else
                         result.get("failure_kind") if result.get("failure_kind")
                         in ("timeout", "cancelled") else "error"),
                failure_kind=result.get("failure_kind"),
                session_id=result.get("session_id"),
                steered=len(result.get("steered_ids") or []),
                usage=result.get("usage"))
        except Exception as e:
            log(f"Run {batch_id}: recording usage failed: {type(e).__name__}: {e}")

        steered_ids = set(result.get("steered_ids") or [])
        unwritten = [i for i in claimed_steering if i not in steered_ids]
        if unwritten:
            # Their write into claude failed (e.g. it had already replied and
            # exited): claude never saw them, so back to the queue untouched
            # instead of done/failed with the rest of the run.
            db.release_events(conn, unwritten)
            log(f"Run {batch_id}: steering write failed, released events {unwritten} "
                f"back to pending")
        ids.extend(i for i in claimed_steering if i in steered_ids)

        memory.check()  # every node listed in index.md, even if Claude forgot

        if result["ok"]:
            out_ids = db.complete_run(conn, ids, batch_id, result["reply"],
                                      result["session_id"])
            # Recall log (data/history/), with everything that came in during the run.
            texts = [r["message"] for r in db.events_for_batch(conn, batch_id)]
            history.log(texts, result["reply"], events[-1]["source"], batch_id,
                        events[0]["kind"])
            log(f"Run {batch_id} done: events {ids} in {time.monotonic() - started:.1f}s "
                f"-> outbox {out_ids}")
        elif result.get("failure_kind") in STOPPED_NOTES:
            # Timeout or /cancel: finished for good, no retries burned, and the
            # person is told instead of being left with "typing..." then silence.
            note = STOPPED_NOTES[result["failure_kind"]]
            db.finish_failed(conn, ids, result["error"])
            sources = []
            for i in ids:
                source = db.get(conn, i)["source"]
                if source not in sources:
                    sources.append(source)
            for source in sources:
                out_id = db.add_outbox(conn, source, note, batch_id)
                log(f"Run {batch_id} {result['failure_kind']}: events {ids} "
                    f"-> outbox {out_id} ({source})")
        else:
            # The events shared one run, so they're retried together (next claim merges them again).
            failed: dict[str, int] = {}   # source -> the event that used up its attempts
            for i in ids:
                status = db.fail(conn, i, result["error"])
                log(f"Event #{i} error -> {status}: {result['error'][:200]}")
                if status == "failed":
                    failed.setdefault(db.get(conn, i)["source"], i)
            # Nobody answers a failed run, so nothing would reach the person: on Telegram they
            # see the 👀 reaction, then "typing...", then silence, which reads as a long think.
            # One outbox row per channel the run came from, delivered by that channel's sender.
            # A permanent error lands here on the first attempt, so this is also
            # the "notify at once instead of retrying" path.
            note = PERMANENT_NOTE if db.is_permanent_error(result["error"]) else FAILED_NOTE
            for source, i in failed.items():
                out_id = db.add_outbox(conn, source, note, batch_id)
                log(f"Run {batch_id} failed: event #{i} gave up -> outbox {out_id} ({source})")
    finally:
        db.clear_cancel(conn, batch_id)  # spent, however the run ended

def _on_sigterm(signum, frame):
    # launchd/systemd/`kill` stop services with SIGTERM; treat it like Ctrl-C.
    raise KeyboardInterrupt


def main() -> None:
    signal.signal(signal.SIGTERM, _on_sigterm)
    if use_runner():
        log("Claude runs in the runner (JOTHE_RUNNER_SOCKET); not starting it here")
        # ...so our tools can't be a child of claude anymore: serve them over HTTP.
        host, _, port = MCP_BIND.rpartition(":")
        mcp_server.serve_http(host, int(port), MCP_TOKEN)
    else:
        ensure_claude()  # install/check once at startup, not per event
    conn = db.connect()
    memory.ensure()
    dream.ensure_schedule(conn)
    commit.ensure_schedule(conn)

    n = db.reset_stuck(conn)
    if n:
        log(f"Reset {n} interrupted event(s) back to pending")

    log(f"Worker started, watching {db.DB_PATH}")
    try:
        while True:
            # Due timers become ordinary events (kind='timer'), so they queue and run
            # like messages. While a run is going, timers wait until it ends.
            # Bad timer rows are quarantined inside fire_due_timers; this guard
            # is for anything else (a locked DB): log and tick again, don't die.
            try:
                for timer_id, event_id in db.fire_due_timers(conn):
                    log(f"Timer #{timer_id} fired -> event #{event_id}")
            except Exception as e:
                log(f"Timer check failed, will retry next tick: {type(e).__name__}: {e}")
                time.sleep(IDLE_POLL_SECS)
                continue
            events = db.claim_run(conn)
            if not events:
                time.sleep(IDLE_POLL_SECS)
                continue
            run(conn, events)
    except KeyboardInterrupt:
        log("Worker stopped")


if __name__ == "__main__":
    main()

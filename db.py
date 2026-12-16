"""
SQLite inbox/outbox for Jothe.

    events (inbox)  --worker-->  claude  --worker-->  outbox  --sender-->  channel

events lifecycle:
    pending -> processing -> done
                          -> pending (retry, attempts < MAX_ATTEMPTS)
                          -> failed  (attempts used up)

outbox lifecycle:
    pending -> sent | failed

Replies live only in the outbox. One run = one final reply = one outbox row per channel,
linked to its events by batch_id (plus any send_message updates sent mid-run).

timers lifecycle:
    active -> done (once, after firing) | cancelled
    active -> active (cron, next_fire_at moves forward)

controls: one row per harness command aimed at a running batch (today: /cancel
from Telegram). Telegram and the worker are separate processes, so the flag
lives here and the worker polls it while a run is going.
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from datetime import datetime, timezone

from cron import Cron
from jothe_core import DATA_DIR, STATE_DIR

DB_PATH = os.path.join(STATE_DIR, "jothe.db")
OLD_DB_PATH = os.path.join(DATA_DIR, "kova.db")   # the project's earlier name
MAX_ATTEMPTS = 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    source      TEXT    NOT NULL DEFAULT 'cli',   -- cli for now; slack, webhook... later
    message     TEXT    NOT NULL,                 -- the prompt
    status      TEXT    NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'processing', 'done', 'failed')),
    error       TEXT,                             -- last error message
    attempts    INTEGER NOT NULL DEFAULT 0,
    model       TEXT,                             -- NULL = default model
    session_id  TEXT,                             -- Claude session that handled it
    batch_id    TEXT,                             -- run id: events answered by the same run
    kind        TEXT    NOT NULL DEFAULT 'chat',  -- chat (merged/steered); later: timer, memory...
    meta        TEXT,                             -- JSON, source-specific (telegram chat/message id)
    created_at  TEXT    NOT NULL DEFAULT (datetime('now')),   -- UTC
    started_at  TEXT,
    finished_at TEXT
);

-- The worker always asks "oldest pending event", so index exactly that.
CREATE INDEX IF NOT EXISTS idx_events_status_id ON events (status, id);

CREATE TABLE IF NOT EXISTS outbox (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    channel     TEXT    NOT NULL,                 -- where to deliver: cli; later telegram, none, agent...
    text        TEXT    NOT NULL,                 -- the reply
    status      TEXT    NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'sent', 'failed')),
    batch_id    TEXT,                             -- the run that produced it -> events.batch_id
    approval_id INTEGER,                          -- set: send with [Approve] [Deny] buttons
    error       TEXT,                             -- delivery error
    created_at  TEXT    NOT NULL DEFAULT (datetime('now')),   -- UTC
    sent_at     TEXT
);

-- Senders ask "pending rows for my channel"; --wait asks "reply for this batch".
CREATE INDEX IF NOT EXISTS idx_outbox_channel_status ON outbox (channel, status, id);
CREATE INDEX IF NOT EXISTS idx_outbox_batch ON outbox (batch_id);

CREATE TABLE IF NOT EXISTS timers (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    kind          TEXT    NOT NULL CHECK (kind IN ('once', 'cron')),  -- followup | schedule
    cron          TEXT,                             -- 5-field cron, local time (kind='cron')
    prompt        TEXT    NOT NULL,                 -- what Jothe should do when it fires
    channel       TEXT    NOT NULL,                 -- where the reply goes (who set it)
    model         TEXT,                             -- which model runs it; NULL = worker default
    next_fire_at  TEXT    NOT NULL,                 -- UTC
    status        TEXT    NOT NULL DEFAULT 'active'
                  CHECK (status IN ('active', 'done', 'cancelled')),
    fire_count    INTEGER NOT NULL DEFAULT 0,
    last_fired_at TEXT,
    created_at    TEXT    NOT NULL DEFAULT (datetime('now'))   -- UTC
);

-- The worker asks "active timers due now" every tick.
CREATE INDEX IF NOT EXISTS idx_timers_status_fire ON timers (status, next_fire_at);

-- A tool call waiting for the person's yes/no (Telegram buttons). See mcp_server.approve.
CREATE TABLE IF NOT EXISTS approvals (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id    TEXT,                             -- the run that wants to use the tool
    tool        TEXT    NOT NULL,                 -- e.g. mcp__jothe__cancel_timer, WebFetch
    input       TEXT    NOT NULL,                 -- JSON of the tool's arguments
    status      TEXT    NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'allowed', 'denied', 'expired')),
    created_at  TEXT    NOT NULL DEFAULT (datetime('now')),   -- UTC
    decided_at  TEXT
);

-- Harness commands for a running batch (/cancel). The worker polls for an
-- unconsumed row for its batch_id about once a second and stops the run.
CREATE TABLE IF NOT EXISTS controls (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    action      TEXT    NOT NULL CHECK (action IN ('cancel')),
    batch_id    TEXT    NOT NULL,                 -- the run it is aimed at
    created_at  TEXT    NOT NULL DEFAULT (datetime('now')),   -- UTC
    consumed_at TEXT                              -- set when the run has ended
);
CREATE INDEX IF NOT EXISTS idx_controls_batch ON controls (batch_id, consumed_at);
"""


def _rename_old_db() -> None:
    """One-time move kova.db -> jothe.db (with its WAL/SHM files), keeping all history."""
    if os.path.exists(OLD_DB_PATH) and not os.path.exists(DB_PATH):
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(OLD_DB_PATH + suffix):
                os.rename(OLD_DB_PATH + suffix, DB_PATH + suffix)


def connect() -> sqlite3.Connection:
    os.makedirs(STATE_DIR, exist_ok=True)
    _rename_old_db()
    # isolation_level=None: we manage transactions explicitly with BEGIN/COMMIT.
    conn = sqlite3.connect(DB_PATH, isolation_level=None, timeout=10)
    conn.row_factory = sqlite3.Row          # rows behave like dicts: row["message"]
    conn.execute("PRAGMA journal_mode=WAL")  # readers don't block the writer
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """
    CREATE TABLE IF NOT EXISTS doesn't touch an existing table, so columns added
    to SCHEMA later must be added to old DBs by hand.
    """
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(events)")}
    if "batch_id" not in cols:
        conn.execute("ALTER TABLE events ADD COLUMN batch_id TEXT")
    if "kind" not in cols:
        conn.execute("ALTER TABLE events ADD COLUMN kind TEXT NOT NULL DEFAULT 'chat'")
    if "meta" not in cols:
        conn.execute("ALTER TABLE events ADD COLUMN meta TEXT")
    if "approval_id" not in {row["name"] for row in conn.execute("PRAGMA table_info(outbox)")}:
        conn.execute("ALTER TABLE outbox ADD COLUMN approval_id INTEGER")
    if "response" in cols:
        # Replies moved to the outbox. Copy old ones over (one per run) before dropping,
        # so no history is lost. They were already shown, so mark them 'sent'.
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "INSERT INTO outbox (channel, text, status, batch_id, created_at, sent_at) "
                "SELECT source, response, 'sent', batch_id, COALESCE(finished_at, created_at), "
                "       COALESCE(finished_at, created_at) "
                "FROM events WHERE response IS NOT NULL "
                "GROUP BY COALESCE(batch_id, 'event-' || id) ORDER BY MIN(id)"
            )
            conn.execute("ALTER TABLE events DROP COLUMN response")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise


def enqueue(conn: sqlite3.Connection, message: str, source: str = "cli",
            model: str | None = None, meta: dict | None = None) -> int:
    cur = conn.execute(
        "INSERT INTO events (source, message, model, meta) VALUES (?, ?, ?, ?)",
        (source, message, model, json.dumps(meta) if meta else None),
    )
    return cur.lastrowid


def processing_events(conn: sqlite3.Connection, source: str) -> list[sqlite3.Row]:
    """Messages from this source Jothe is working on right now (for 👀 ack and 'typing...')."""
    return conn.execute(
        "SELECT * FROM events WHERE status = 'processing' AND source = ? ORDER BY id", (source,)
    ).fetchall()


def _claim(conn: sqlite3.Connection, where: str, params: tuple, batch_id: str) -> list[sqlite3.Row]:
    """
    Atomically move matching pending rows to 'processing' and tag them with batch_id.

    BEGIN IMMEDIATE takes the write lock *before* the SELECT, so nobody else can
    claim the same rows between our SELECT and UPDATE (matters once there are
    multiple workers, or an integration writing while we claim).
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        ids = [r["id"] for r in conn.execute(
            f"SELECT id FROM events WHERE status = 'pending' AND {where} ORDER BY id", params)]
        if ids:
            marks = ",".join("?" * len(ids))
            conn.execute(
                f"UPDATE events SET status = 'processing', attempts = attempts + 1, "
                f"started_at = datetime('now'), batch_id = ? WHERE id IN ({marks})",
                (batch_id, *ids),
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    if not ids:
        return []
    return conn.execute(
        f"SELECT * FROM events WHERE id IN ({','.join('?' * len(ids))}) ORDER BY id", ids
    ).fetchall()


def claim_run(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """
    Start a run. Batch: if the oldest pending event is a chat message, claim EVERY
    pending chat message (they're all from you, so a burst is one thought).
    A non-chat event (timers, memory jobs - later) is claimed alone.
    Never waits for more events. Returns [] if the queue is empty.
    """
    first = conn.execute(
        "SELECT id, kind FROM events WHERE status = 'pending' ORDER BY id LIMIT 1"
    ).fetchone()
    if first is None:
        return []
    batch_id = uuid.uuid4().hex[:8]  # groups everything answered by this run
    if first["kind"] == "chat":
        return _claim(conn, "kind = 'chat'", (), batch_id)
    return _claim(conn, "id = ?", (first["id"],), batch_id)


def claim_more(conn: sqlite3.Connection, batch_id: str) -> list[sqlite3.Row]:
    """Steering: claim chat messages that arrived while the run is going, into the same batch."""
    return _claim(conn, "kind = 'chat'", (), batch_id)


def release_events(conn: sqlite3.Connection, ids: list[int]) -> None:
    """
    Put claimed events back in the queue untouched.

    For steering messages claimed mid-run whose write into claude failed:
    claude never saw them, so they must not be marked done or failed, and the
    attempt the claim counted was never actually made. Clearing batch_id also
    keeps them out of the run's history (events_for_batch).
    """
    if not ids:
        return
    marks = ",".join("?" * len(ids))
    conn.execute(
        f"UPDATE events SET status = 'pending', attempts = MAX(attempts - 1, 0), "
        f"batch_id = NULL, started_at = NULL, error = NULL, finished_at = NULL "
        f"WHERE id IN ({marks}) AND status = 'processing'", ids)


def complete_run(conn: sqlite3.Connection, ids: list[int], batch_id: str, reply: str,
                 session_id: str | None) -> list[int]:
    """
    Finish a run in ONE transaction: mark its events done and put the reply in the
    outbox, once per distinct channel (source) in the run - not once per event.
    Both happen or neither does, so a crash can't leave 'done' events with no reply.
    Returns the new outbox ids.
    """
    marks = ",".join("?" * len(ids))
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            f"UPDATE events SET status = 'done', session_id = ?, error = NULL, "
            f"finished_at = datetime('now') WHERE id IN ({marks})",
            (session_id, *ids),
        )
        channels = [r["source"] for r in conn.execute(
            f"SELECT source FROM events WHERE id IN ({marks}) GROUP BY source ORDER BY MIN(id)", ids)]
        out_ids = [
            conn.execute("INSERT INTO outbox (channel, text, batch_id) VALUES (?, ?, ?)",
                         (ch, reply, batch_id)).lastrowid
            for ch in channels
        ]
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return out_ids


# ---------- outbox ----------

def add_outbox(conn: sqlite3.Connection, channel: str, text: str, batch_id: str | None) -> int:
    """A message sent mid-run (send_message tool), before the run's final reply."""
    return conn.execute("INSERT INTO outbox (channel, text, batch_id) VALUES (?, ?, ?)",
                        (channel, text, batch_id)).lastrowid


def ask_approval(conn: sqlite3.Connection, channel: str, text: str, batch_id: str | None,
                 tool: str, tool_input: dict) -> int:
    """New pending approval + the outbox message that carries its buttons. Returns its id."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        approval_id = conn.execute(
            "INSERT INTO approvals (batch_id, tool, input) VALUES (?, ?, ?)",
            (batch_id, tool, json.dumps(tool_input))).lastrowid
        conn.execute("INSERT INTO outbox (channel, text, batch_id, approval_id) VALUES (?, ?, ?, ?)",
                     (channel, text, batch_id, approval_id))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return approval_id


def decide(conn: sqlite3.Connection, approval_id: int, status: str) -> bool:
    """allowed / denied / expired. Only a pending one can change: the first answer wins."""
    return conn.execute(
        "UPDATE approvals SET status = ?, decided_at = datetime('now') "
        "WHERE id = ? AND status = 'pending'", (status, approval_id)).rowcount == 1


def approval_status(conn: sqlite3.Connection, approval_id: int) -> str | None:
    row = conn.execute("SELECT status FROM approvals WHERE id = ?", (approval_id,)).fetchone()
    return row["status"] if row else None


def outbox_for_batch(conn: sqlite3.Connection, batch_id: str, channel: str) -> list[sqlite3.Row]:
    """Everything a run sent to a channel: send_message updates first, final reply last."""
    return conn.execute(
        "SELECT * FROM outbox WHERE batch_id = ? AND channel = ? ORDER BY id",
        (batch_id, channel),
    ).fetchall()


def pending_outbox(conn: sqlite3.Connection, channel: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM outbox WHERE channel = ? AND status = 'pending' ORDER BY id", (channel,)
    ).fetchall()


def events_for_batch(conn: sqlite3.Connection, batch_id: str) -> list[sqlite3.Row]:
    """The messages a run answered (batched + steered), oldest first."""
    return conn.execute(
        "SELECT * FROM events WHERE batch_id = ? ORDER BY id", (batch_id,)
    ).fetchall()


def mark_sent(conn: sqlite3.Connection, outbox_id: int) -> None:
    conn.execute(
        "UPDATE outbox SET status = 'sent', sent_at = datetime('now'), error = NULL "
        "WHERE id = ? AND status = 'pending'",
        (outbox_id,),
    )


def mark_outbox_failed(conn: sqlite3.Connection, outbox_id: int, error: str) -> None:
    conn.execute(
        "UPDATE outbox SET status = 'failed', error = ? WHERE id = ? AND status = 'pending'",
        (error, outbox_id),
    )


def fail(conn: sqlite3.Connection, event_id: int, error: str) -> str:
    """Record a failure. Back to 'pending' if attempts remain, else 'failed'. Returns new status."""
    row = conn.execute("SELECT attempts FROM events WHERE id = ?", (event_id,)).fetchone()
    status = "pending" if row["attempts"] < MAX_ATTEMPTS else "failed"
    conn.execute(
        "UPDATE events SET status = ?, error = ?, "
        "finished_at = CASE WHEN ? = 'failed' THEN datetime('now') END WHERE id = ?",
        (status, error, status, event_id),
    )
    return status


def finish_failed(conn: sqlite3.Connection, ids: list[int], error: str) -> None:
    """
    Mark a run's events 'failed' for good, whatever attempts remain. For runs
    stopped on purpose (timeout, /cancel): retrying them would hang again or
    ignore the person, and would burn the remaining attempts doing it.
    """
    if not ids:
        return
    marks = ",".join("?" * len(ids))
    conn.execute(
        f"UPDATE events SET status = 'failed', error = ?, finished_at = datetime('now') "
        f"WHERE id IN ({marks})", (error, *ids))


def reset_stuck(conn: sqlite3.Connection) -> int:
    """
    With a single worker, anything still 'processing' at startup was interrupted
    (crash, Ctrl-C). Put it back in the queue. Returns how many were reset.
    """
    cur = conn.execute("UPDATE events SET status = 'pending' WHERE status = 'processing'")
    # Nobody waits for approvals from before the restart: tapping them later does nothing.
    conn.execute("UPDATE approvals SET status = 'expired', decided_at = datetime('now') "
                 "WHERE status = 'pending'")
    # A /cancel aimed at a run from before the restart must not kill its retry.
    conn.execute("UPDATE controls SET consumed_at = datetime('now') "
                 "WHERE consumed_at IS NULL")
    return cur.rowcount


# ---------- controls (/cancel) and status ----------

def request_cancel(conn: sqlite3.Connection, batch_id: str) -> bool:
    """
    Ask the worker to stop the run with this batch_id. Returns False when a
    cancel for it is already waiting, so /cancel twice says so instead of
    queueing two.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        waiting = conn.execute(
            "SELECT 1 FROM controls WHERE action = 'cancel' AND batch_id = ? "
            "AND consumed_at IS NULL", (batch_id,)).fetchone()
        if not waiting:
            conn.execute("INSERT INTO controls (action, batch_id) VALUES ('cancel', ?)",
                         (batch_id,))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return waiting is None


def cancel_requested(conn: sqlite3.Connection, batch_id: str | None) -> bool:
    """Polled by the worker while a run is going: has /cancel been asked for it?"""
    if not batch_id:
        return False
    return conn.execute(
        "SELECT 1 FROM controls WHERE action = 'cancel' AND batch_id = ? "
        "AND consumed_at IS NULL", (batch_id,)).fetchone() is not None


def clear_cancel(conn: sqlite3.Connection, batch_id: str | None) -> None:
    """The run has ended (however it ended): its /cancel, if any, is spent."""
    if batch_id:
        conn.execute("UPDATE controls SET consumed_at = datetime('now') "
                     "WHERE action = 'cancel' AND batch_id = ? AND consumed_at IS NULL",
                     (batch_id,))


def current_batches(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Runs in flight right now: one row per batch, oldest first."""
    return conn.execute(
        "SELECT batch_id, kind, source, COUNT(*) AS events, MIN(started_at) AS started_at "
        "FROM events WHERE status = 'processing' AND batch_id IS NOT NULL "
        "GROUP BY batch_id ORDER BY MIN(id)").fetchall()


def status_snapshot(conn: sqlite3.Connection) -> dict:
    """Everything /status reports, read in one go. No message text: counts only."""
    def count(sql: str) -> int:
        return conn.execute(sql).fetchone()[0]

    return {
        "running": current_batches(conn),
        "queued": count("SELECT COUNT(*) FROM events WHERE status = 'pending'"),
        "outbox_waiting": count("SELECT COUNT(*) FROM outbox WHERE status = 'pending'"),
        "approvals_waiting": count(
            "SELECT COUNT(*) FROM approvals WHERE status = 'pending'"),
        # The person's next timer, not Jothe's own: system timers ('/dream',
        # '/commit', see is_system) are excluded, or the hourly /commit would
        # almost always be what /status reports instead of their reminder.
        "next_timer": conn.execute(
            "SELECT * FROM timers WHERE status = 'active' "
            "AND substr(prompt, 1, 1) <> '/' "
            "ORDER BY next_fire_at, id LIMIT 1").fetchone(),
    }


# ---------- timers ----------

TIME_FMT = "%Y-%m-%d %H:%M:%S"  # same shape as sqlite's datetime('now')


def to_utc(local: datetime) -> str:
    """Naive local datetime -> UTC string for the DB."""
    return local.astimezone(timezone.utc).strftime(TIME_FMT)


def to_local(utc: str) -> datetime:
    """UTC string from the DB -> aware local datetime (for display)."""
    return datetime.strptime(utc, TIME_FMT).replace(tzinfo=timezone.utc).astimezone()


def channel_of_batch(conn: sqlite3.Connection, batch_id: str | None) -> str | None:
    """The channel a run is talking to: the source of its latest event."""
    row = conn.execute("SELECT source FROM events WHERE batch_id = ? ORDER BY id DESC LIMIT 1",
                       (batch_id,)).fetchone()
    return row["source"] if row else None


def add_timer(conn: sqlite3.Connection, kind: str, prompt: str, channel: str,
              fire_at: datetime, cron: str | None = None, model: str | None = None) -> int:
    return conn.execute(
        "INSERT INTO timers (kind, cron, prompt, channel, model, next_fire_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (kind, cron, prompt, channel, model, to_utc(fire_at)),
    ).lastrowid


def active_timers(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM timers WHERE status = 'active' ORDER BY next_fire_at, id").fetchall()


def cancel_timer(conn: sqlite3.Connection, timer_id: int) -> bool:
    cur = conn.execute("UPDATE timers SET status = 'cancelled' WHERE id = ? AND status = 'active'",
                       (timer_id,))
    return cur.rowcount == 1


def _timer_message(t: sqlite3.Row) -> str:
    if t["kind"] == "once":
        head = f"[Timer #{t['id']} fired: a follow-up you set earlier. Act on it now.]"
    else:
        head = f"[Scheduled job #{t['id']} ({t['cron']}) fired. Do it now.]"
    return f"{head}\n{t['prompt']}\n(Your reply is sent to the user on {t['channel']}.)"


def fire_due_timers(conn: sqlite3.Connection) -> list[tuple[int, int]]:
    """
    Turn every due timer into an event (kind='timer'), in one transaction.
    once -> done. cron -> next time AFTER NOW, so if the worker was down for a while,
    missed runs collapse into a single catch-up run instead of a burst.
    Returns [(timer_id, event_id)].
    """
    fired = []
    conn.execute("BEGIN IMMEDIATE")
    try:
        due = conn.execute("SELECT * FROM timers WHERE status = 'active' "
                           "AND next_fire_at <= datetime('now') ORDER BY next_fire_at, id").fetchall()
        for t in due:
            if is_system(t["prompt"]):
                # Harness command (e.g. /dream): handled by the worker, goes in as is.
                kind, message = t["prompt"][1:], t["prompt"]
            else:
                kind, message = "timer", _timer_message(t)
            event_id = conn.execute(
                "INSERT INTO events (source, message, kind, model, meta) VALUES (?, ?, ?, ?, ?)",
                (t["channel"], message, kind, t["model"], json.dumps({"timer_id": t["id"]})),
            ).lastrowid
            if t["kind"] == "once":
                status, nxt = "done", t["next_fire_at"]
            else:
                status, nxt = "active", to_utc(Cron(t["cron"]).next_after(datetime.now()))
            conn.execute(
                "UPDATE timers SET status = ?, next_fire_at = ?, fire_count = fire_count + 1, "
                "last_fired_at = datetime('now') WHERE id = ?", (status, nxt, t["id"]))
            fired.append((t["id"], event_id))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return fired


def is_system(prompt: str) -> bool:
    """Timers whose prompt is a harness command ('/dream') belong to Jothe, not the agent."""
    return prompt.startswith("/")


def ensure_system_schedule(conn: sqlite3.Connection, command: str, cron: str,
                           model: str | None = None, channel: str = "none") -> int | None:
    """
    Make sure the harness's own schedule exists (once). Returns the new timer id,
    or None if it was already there. channel 'none' = store the reply, deliver nowhere.
    """
    if conn.execute("SELECT 1 FROM timers WHERE prompt = ? AND status = 'active'",
                    (command,)).fetchone():
        return None
    return add_timer(conn, "cron", command, channel, Cron(cron).next_after(datetime.now()),
                     cron=cron, model=model)


def handled_since(conn: sqlite3.Connection, since: str, limit: int = 40) -> list[dict]:
    """
    Runs finished after `since` (UTC), oldest first, for dreaming:
    [{batch_id, finished_at, source, kind, messages: [(event_id, text)], reply}]
    Dream runs themselves are left out. `reply` is everything the run sent on its channel.
    """
    rows = conn.execute(
        "SELECT * FROM events WHERE status = 'done' AND kind NOT IN ('dream', 'commit') "
        "AND finished_at > ? "
        "ORDER BY finished_at, id", (since,)).fetchall()
    runs: dict[str, dict] = {}
    for e in rows:
        key = e["batch_id"] or f"event-{e['id']}"
        run = runs.setdefault(key, {"batch_id": e["batch_id"], "finished_at": e["finished_at"],
                                    "source": e["source"], "kind": e["kind"], "messages": []})
        run["messages"].append((e["id"], e["message"]))
        run["finished_at"] = e["finished_at"]
    out = list(runs.values())[:limit]
    for run in out:
        replies = conn.execute("SELECT text FROM outbox WHERE batch_id = ? AND channel = ? "
                               "ORDER BY id", (run["batch_id"], run["source"])).fetchall()
        run["reply"] = "\n".join(r["text"] for r in replies)
    return out


def get(conn: sqlite3.Connection, event_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()

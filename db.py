"""
SQLite inbox/outbox for Kova.

    events (inbox)  --worker-->  claude  --worker-->  outbox  --sender-->  channel

events lifecycle:
    pending -> processing -> done
                          -> pending (retry, attempts < MAX_ATTEMPTS)
                          -> failed  (attempts used up)

outbox lifecycle:
    pending -> sent | failed

Replies live only in the outbox. One run = one reply = one outbox row per channel,
linked to its events by batch_id.
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid

from kova_core import DATA_DIR

DB_PATH = os.path.join(DATA_DIR, "kova.db")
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
    error       TEXT,                             -- delivery error
    created_at  TEXT    NOT NULL DEFAULT (datetime('now')),   -- UTC
    sent_at     TEXT
);

-- Senders ask "pending rows for my channel"; --wait asks "reply for this batch".
CREATE INDEX IF NOT EXISTS idx_outbox_channel_status ON outbox (channel, status, id);
CREATE INDEX IF NOT EXISTS idx_outbox_batch ON outbox (batch_id);
"""


def connect() -> sqlite3.Connection:
    os.makedirs(DATA_DIR, exist_ok=True)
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


def has_processing(conn: sqlite3.Connection, source: str) -> bool:
    """Is Kova currently working on a message from this source? (for 'typing...')"""
    return conn.execute(
        "SELECT 1 FROM events WHERE status = 'processing' AND source = ? LIMIT 1", (source,)
    ).fetchone() is not None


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

def outbox_for_batch(conn: sqlite3.Connection, batch_id: str, channel: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM outbox WHERE batch_id = ? AND channel = ? ORDER BY id LIMIT 1",
        (batch_id, channel),
    ).fetchone()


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


def reset_stuck(conn: sqlite3.Connection) -> int:
    """
    With a single worker, anything still 'processing' at startup was interrupted
    (crash, Ctrl-C). Put it back in the queue. Returns how many were reset.
    """
    cur = conn.execute("UPDATE events SET status = 'pending' WHERE status = 'processing'")
    return cur.rowcount


def get(conn: sqlite3.Connection, event_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()

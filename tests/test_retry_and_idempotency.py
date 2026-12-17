"""Regression tests: retry backoff, permanent errors, Telegram idempotency.

Before this, a failed run retried immediately, so an auth failure or outage
burned all attempts (an opus dream included) within minutes; a bad cron row
crashed the worker loop every tick; a Telegram update redelivered after a
crash was queued twice; and a multi-chunk reply failing part-way resent the
chunks that had already arrived, every second, with no backoff and no
respect for Telegram's 429 retry_after.

    python3 -m unittest discover -s tests
"""

import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db
import dream
import jothe_core
import telegram
import worker

TRANSIENT = "RuntimeError: connection reset by peer"
PERMANENT = "API Error: 401 Invalid API key · Please run /login"


def _delay_secs(row, column="next_attempt_at"):
    """Seconds from now until the row's next_attempt_at (UTC string)."""
    when = datetime.strptime(row[column], db.TIME_FMT).replace(tzinfo=timezone.utc)
    return (when - datetime.now(timezone.utc)).total_seconds()


class _DbTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._db_path, self._old_db_path = db.DB_PATH, db.OLD_DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, "jothe.db")
        db.OLD_DB_PATH = os.path.join(self.tmp.name, "kova.db")
        self.conn = db.connect()

    def tearDown(self):
        self.conn.close()
        db.DB_PATH, db.OLD_DB_PATH = self._db_path, self._old_db_path
        self.tmp.cleanup()

    def _due_now(self):
        """Fast-forward every retry backoff, as if the delay had elapsed."""
        self.conn.execute("UPDATE events SET next_attempt_at = NULL")
        self.conn.execute("UPDATE outbox SET next_attempt_at = NULL")


class BackoffTests(_DbTest):
    def test_failed_run_backs_off_and_is_not_claimable_until_due(self):
        event_id = db.enqueue(self.conn, "hi", source="telegram")
        self.assertEqual([e["id"] for e in db.claim_run(self.conn)], [event_id])

        self.assertEqual(db.fail(self.conn, event_id, TRANSIENT), "pending")
        row = db.get(self.conn, event_id)
        # First retry waits roughly RETRY_BASE_SECS (plus up to 50% jitter).
        self.assertTrue(db.RETRY_BASE_SECS - 5 <= _delay_secs(row)
                        <= db.RETRY_BASE_SECS * 1.5 + 5, _delay_secs(row))
        self.assertEqual(db.claim_run(self.conn), [], "still backing off")
        self.assertEqual(db.claim_more(self.conn, "batch"), [],
                         "steering must not pull a backing-off retry in early")

        self._due_now()
        self.assertEqual([e["id"] for e in db.claim_run(self.conn)], [event_id])

    def test_backoff_grows_between_attempts(self):
        event_id = db.enqueue(self.conn, "hi")
        delays = []
        for _ in range(db.MAX_ATTEMPTS - 1):
            db.claim_run(self.conn)
            self.assertEqual(db.fail(self.conn, event_id, TRANSIENT), "pending")
            delays.append(_delay_secs(db.get(self.conn, event_id)))
            self._due_now()
        self.assertLess(delays[0], delays[1],
                        "second retry must wait longer than the first")

    def test_attempts_exhausted_fails_for_good(self):
        event_id = db.enqueue(self.conn, "hi")
        for _ in range(db.MAX_ATTEMPTS):
            db.claim_run(self.conn)
            status = db.fail(self.conn, event_id, TRANSIENT)
            self._due_now()
        self.assertEqual(status, "failed")
        row = db.get(self.conn, event_id)
        self.assertEqual(row["status"], "failed")
        self.assertIsNone(row["next_attempt_at"])
        self.assertEqual(db.claim_run(self.conn), [])

    def test_newer_chat_waits_behind_backing_off_chat_but_timer_runs(self):
        first = db.enqueue(self.conn, "first", source="telegram")
        db.claim_run(self.conn)
        db.fail(self.conn, first, TRANSIENT)
        second = db.enqueue(self.conn, "second", source="telegram")
        timer = db.enqueue(self.conn, "timer job", source="telegram")
        self.conn.execute("UPDATE events SET kind = 'timer' WHERE id = ?", (timer,))

        claimed = db.claim_run(self.conn)
        self.assertEqual([e["id"] for e in claimed], [timer],
                         "timer runs; newer chat must not jump the retry queue")
        self.assertEqual(db.claim_run(self.conn), [])

        self._due_now()
        claimed = db.claim_run(self.conn)
        self.assertEqual([e["id"] for e in claimed], [first, second],
                         "the retry and the queued message batch together")


class PermanentErrorTests(_DbTest):
    def test_classifier(self):
        self.assertTrue(jothe_core.is_permanent_error(PERMANENT))
        self.assertTrue(jothe_core.is_permanent_error("Your credit balance is too low"))
        self.assertFalse(jothe_core.is_permanent_error(TRANSIENT))
        self.assertFalse(jothe_core.is_permanent_error("API Error: 429 rate limit"))
        self.assertFalse(jothe_core.is_permanent_error(None))

    def test_permanent_error_fails_at_once_and_notifies(self):
        event_id = db.enqueue(self.conn, "hi", source="telegram")
        with mock.patch.object(worker.memory, "check", lambda: []), \
                mock.patch.object(worker, "run_turn",
                                  lambda *a, **k: {"ok": False, "error": PERMANENT}), \
                contextlib.redirect_stderr(io.StringIO()):
            worker.run(self.conn, db.claim_run(self.conn))

        row = db.get(self.conn, event_id)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["attempts"], 1, "no retries burned on a permanent error")
        self.assertEqual(db.claim_run(self.conn), [])
        outbox = self.conn.execute("SELECT * FROM outbox").fetchall()
        self.assertEqual(len(outbox), 1, "the person is told at once")
        self.assertEqual(outbox[0]["text"], worker.PERMANENT_NOTE)
        self.assertNotIn("401", outbox[0]["text"], "still no error text in the chat")

    def test_permanent_dream_notifies_the_asker_once(self):
        event_id = dream.enqueue_dream(self.conn, source="telegram")
        claimed = db.claim_run(self.conn)
        with mock.patch.object(dream, "run_task",
                               lambda *a, **k: {"ok": False, "error": PERMANENT}), \
                mock.patch.object(dream.memory, "check", lambda: []), \
                contextlib.redirect_stderr(io.StringIO()):
            dream.run(self.conn, claimed[0])

        self.assertEqual(db.get(self.conn, event_id)["status"], "failed")
        outbox = self.conn.execute("SELECT * FROM outbox").fetchall()
        self.assertEqual(len(outbox), 1)
        self.assertIn("retrying won't help", outbox[0]["text"])


class TimerQuarantineTests(_DbTest):
    def test_bad_timer_rows_are_quarantined_and_good_ones_still_fire(self):
        past = "2000-01-01 00:00:00"
        bad_cron = self.conn.execute(
            "INSERT INTO timers (kind, cron, prompt, channel, next_fire_at) "
            "VALUES ('cron', '99 * * * *', 'bad', 'telegram', ?)", (past,)).lastrowid
        never = self.conn.execute(
            "INSERT INTO timers (kind, cron, prompt, channel, next_fire_at) "
            "VALUES ('cron', '0 0 30 2 *', 'feb 30', 'telegram', ?)", (past,)).lastrowid
        good = self.conn.execute(
            "INSERT INTO timers (kind, prompt, channel, next_fire_at) "
            "VALUES ('once', 'water the plants', 'telegram', ?)", (past,)).lastrowid

        with contextlib.redirect_stderr(io.StringIO()):
            fired = db.fire_due_timers(self.conn)
            again = db.fire_due_timers(self.conn)  # must not crash or refire

        self.assertEqual([timer_id for timer_id, _ in fired], [good])
        self.assertEqual(again, [])
        for timer_id in (bad_cron, never):
            row = self.conn.execute("SELECT * FROM timers WHERE id = ?",
                                    (timer_id,)).fetchone()
            self.assertEqual(row["status"], "cancelled")
            self.assertTrue(row["error"], "quarantine reason is recorded")
        events = self.conn.execute("SELECT * FROM events").fetchall()
        self.assertEqual(len(events), 1, "only the good timer queued an event")


class TelegramIncomingTests(_DbTest):
    def test_same_update_id_enqueues_once(self):
        first = db.enqueue(self.conn, "hi", source="telegram", telegram_update_id=42)
        second = db.enqueue(self.conn, "hi", source="telegram", telegram_update_id=42)
        self.assertIsNotNone(first)
        self.assertIsNone(second, "redelivery is recognised, not re-queued")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 1)
        self.assertTrue(db.telegram_update_seen(self.conn, 42))

    def test_redelivered_message_and_dream_queue_once(self):
        msg = {"chat": {"id": 7}, "message_id": 1, "text": "hello",
               "from": {"username": "dhanush"}}
        dream_msg = {"chat": {"id": 7}, "message_id": 2, "text": "/dream",
                     "from": {"username": "dhanush"}}
        with mock.patch.object(telegram, "ALLOWED_CHAT", "7"), \
                mock.patch.object(telegram, "api", lambda *a, **k: {}), \
                contextlib.redirect_stderr(io.StringIO()):
            telegram.handle_message(self.conn, msg, update_id=100)
            telegram.handle_message(self.conn, msg, update_id=100)  # crash + replay
            telegram.handle_message(self.conn, dream_msg, update_id=101)
            telegram.handle_message(self.conn, dream_msg, update_id=101)

        kinds = [r["kind"] for r in
                 self.conn.execute("SELECT kind FROM events ORDER BY id")]
        self.assertEqual(kinds, ["chat", "dream"])


class TelegramOutgoingTests(_DbTest):
    def _outbox_row(self, text):
        out_id = db.add_outbox(self.conn, "telegram", text, "batch1")
        return self.conn.execute("SELECT * FROM outbox WHERE id = ?",
                                 (out_id,)).fetchone()

    def test_multi_chunk_reply_resumes_after_delivered_chunks(self):
        text = "\n\n".join(ch * 4000 for ch in "abc")
        row = self._outbox_row(text)
        self.assertEqual(len(telegram.split_text(text)), 3)

        sent = []

        def flaky_api(method, **params):
            sent.append(params["text"])
            if len(sent) == 2:
                raise telegram.TelegramError("sendMessage: boom", permanent=False)
            return {}

        with mock.patch.object(telegram, "api", flaky_api):
            with self.assertRaises(telegram.TelegramError):
                telegram.send_reply(self.conn, row)
        row = self.conn.execute("SELECT * FROM outbox WHERE id = ?",
                                (row["id"],)).fetchone()
        self.assertEqual(row["chunks_sent"], 1, "first chunk's arrival is recorded")

        sent.clear()
        with mock.patch.object(telegram, "api",
                               lambda method, **p: sent.append(p["text"]) or {}):
            telegram.send_reply(self.conn, row)
        self.assertEqual(sent, telegram.split_text(text)[1:],
                         "retry sends only the chunks that never arrived")

    def test_outbox_backoff_honours_retry_after_and_keeps_order(self):
        first = db.add_outbox(self.conn, "telegram", "one", "b1")
        second = db.add_outbox(self.conn, "telegram", "two", "b1")

        status = db.fail_outbox(self.conn, first, "429", retry_after=3600)
        self.assertEqual(status, "pending")
        row = self.conn.execute("SELECT * FROM outbox WHERE id = ?",
                                (first,)).fetchone()
        self.assertGreater(_delay_secs(row), 3500,
                           "Telegram's retry_after beats our shorter backoff")
        self.assertEqual(db.pending_outbox(self.conn, "telegram"), [],
                         "the newer reply must not jump ahead of the backed-off one")

        self._due_now()
        self.assertEqual([r["id"] for r in db.pending_outbox(self.conn, "telegram")],
                         [first, second])

    def test_outbox_permanent_and_attempt_cap_give_up(self):
        out_id = db.add_outbox(self.conn, "telegram", "hi", "b1")
        self.assertEqual(db.fail_outbox(self.conn, out_id, "403 blocked",
                                        permanent=True), "failed")

        out_id = db.add_outbox(self.conn, "telegram", "hi again", "b1")
        self.conn.execute("UPDATE outbox SET attempts = ? WHERE id = ?",
                          (db.OUTBOX_MAX_ATTEMPTS - 1, out_id))
        self.assertEqual(db.fail_outbox(self.conn, out_id, "boom"), "failed")
        self.assertEqual(db.pending_outbox(self.conn, "telegram"), [])

    def test_api_parses_429_retry_after(self):
        body = json.dumps({"ok": False, "error_code": 429,
                           "description": "Too Many Requests",
                           "parameters": {"retry_after": 42}}).encode()
        error = urllib.error.HTTPError("https://api.telegram.org/x", 429,
                                       "Too Many Requests", {}, io.BytesIO(body))
        with mock.patch.object(telegram.urllib.request, "urlopen",
                               side_effect=error):
            with self.assertRaises(telegram.TelegramError) as caught:
                telegram.api("sendMessage", chat_id="7", text="hi")
        self.assertFalse(caught.exception.permanent)
        self.assertEqual(caught.exception.retry_after, 42)


class MigrationTests(_DbTest):
    def test_old_database_gains_the_new_columns_and_table(self):
        self.conn.close()
        os.remove(db.DB_PATH)
        old = sqlite3.connect(db.DB_PATH)
        old.executescript(
            "CREATE TABLE events (id INTEGER PRIMARY KEY, source TEXT, message TEXT,"
            " status TEXT DEFAULT 'pending', error TEXT, attempts INTEGER DEFAULT 0,"
            " model TEXT, session_id TEXT, batch_id TEXT, kind TEXT DEFAULT 'chat',"
            " meta TEXT, created_at TEXT, started_at TEXT, finished_at TEXT);"
            "CREATE TABLE outbox (id INTEGER PRIMARY KEY, channel TEXT, text TEXT,"
            " status TEXT DEFAULT 'pending', batch_id TEXT, error TEXT,"
            " created_at TEXT, sent_at TEXT);"
            "CREATE TABLE timers (id INTEGER PRIMARY KEY, kind TEXT, cron TEXT,"
            " prompt TEXT, channel TEXT, model TEXT, next_fire_at TEXT,"
            " status TEXT DEFAULT 'active', fire_count INTEGER DEFAULT 0,"
            " last_fired_at TEXT, created_at TEXT);")
        old.commit()
        old.close()

        self.conn = db.connect()
        event_id = db.enqueue(self.conn, "hi", source="telegram",
                              telegram_update_id=9)
        self.assertIsNotNone(event_id)
        self.assertIsNone(db.enqueue(self.conn, "hi", source="telegram",
                                     telegram_update_id=9))
        out_id = db.add_outbox(self.conn, "telegram", "reply", "b1")
        db.record_outbox_chunk(self.conn, out_id, 1)
        row = self.conn.execute("SELECT chunks_sent FROM outbox WHERE id = ?",
                                (out_id,)).fetchone()
        self.assertEqual(row["chunks_sent"], 1)


if __name__ == "__main__":
    unittest.main()

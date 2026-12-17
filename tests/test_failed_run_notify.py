"""Regression tests: a run that fails for good leaves a plain reply in the outbox.

Before this, the third failed attempt set the event to 'failed' and nothing else
happened: the person saw a reaction, then "typing...", then silence forever.

The notice carries no error text on purpose - the outbox goes straight to the
person's chat, and an upstream error can carry a token or a private path.

    python3 -m unittest discover -s tests
"""

import contextlib
import io
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db
import worker

# Stands in for the kind of thing an upstream error can leak into the chat.
# Transient on purpose: a permanent error (bad auth) now fails on the first
# attempt with its own notice; that path is in test_retry_and_idempotency.py.
MARKER = "sk-ant-MARKER-9f3c2"
ERROR = f"RuntimeError: connection reset {MARKER} (/Users/dhanush/.claude/creds.json)"


class FailedRunNotifyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        db.DB_PATH = os.path.join(self.tmp.name, "jothe.db")
        db.OLD_DB_PATH = os.path.join(self.tmp.name, "kova.db")
        self.conn = db.connect()
        # Not what these tests are about, and both would reach outside the temp dir.
        self._check, self._run_turn = worker.memory.check, worker.run_turn
        worker.memory.check = lambda: []
        worker.run_turn = lambda *a, **k: {"ok": False, "error": ERROR}

    def tearDown(self):
        worker.memory.check, worker.run_turn = self._check, self._run_turn
        self.conn.close()
        self.tmp.cleanup()

    def _fail_a_run(self):
        """Claim and run the queue until it is empty, as the worker loop would,
        fast-forwarding the retry backoff instead of sleeping through it."""
        runs = 0
        while True:
            events = db.claim_run(self.conn)
            if not events:
                return runs
            with contextlib.redirect_stderr(io.StringIO()):  # keep the log out of test output
                worker.run(self.conn, events)
            self.conn.execute("UPDATE events SET next_attempt_at = NULL")
            runs += 1

    def _outbox(self):
        return self.conn.execute("SELECT * FROM outbox ORDER BY id").fetchall()

    def test_failed_run_leaves_one_plain_notice_for_its_source(self):
        event_id = db.enqueue(self.conn, "book me a cab", source="telegram")
        self._fail_a_run()

        self.assertEqual(db.get(self.conn, event_id)["status"], "failed")
        rows = self._outbox()
        self.assertEqual(len(rows), 1, "one reply for the source, not one per attempt")
        self.assertEqual(rows[0]["channel"], "telegram")
        self.assertEqual(rows[0]["status"], "pending")
        self.assertEqual(rows[0]["text"], worker.FAILED_NOTE)

    def test_notice_carries_no_error_text(self):
        db.enqueue(self.conn, "book me a cab", source="telegram")
        self._fail_a_run()

        text = self._outbox()[0]["text"]
        self.assertNotIn(MARKER, text)
        self.assertNotIn("RuntimeError", text)
        self.assertNotIn("creds.json", text)

    def test_one_notice_per_distinct_source_in_a_run(self):
        db.enqueue(self.conn, "from the phone", source="telegram")
        db.enqueue(self.conn, "from the terminal", source="cli")
        self.assertEqual(self._fail_a_run(), db.MAX_ATTEMPTS)

        rows = self._outbox()
        self.assertEqual(sorted(r["channel"] for r in rows), ["cli", "telegram"])
        self.assertEqual({r["text"] for r in rows}, {worker.FAILED_NOTE})

    def test_error_still_reaches_the_log(self):
        db.enqueue(self.conn, "anything", source="telegram")
        log = io.StringIO()
        for _ in range(db.MAX_ATTEMPTS):
            with contextlib.redirect_stderr(log):
                worker.run(self.conn, db.claim_run(self.conn))
            self.conn.execute("UPDATE events SET next_attempt_at = NULL")

        self.assertIn(MARKER, log.getvalue(), "the error is still logged for debugging")


if __name__ == "__main__":
    unittest.main()

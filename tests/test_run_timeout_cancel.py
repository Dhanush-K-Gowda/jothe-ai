"""Regression tests: a hung run is stopped, and /cancel + /status work.

Before this, _stream_once read claude's output with no deadline and
RemoteClaude had no terminate, so one stuck run blocked the single worker
(chat, timers, dreams) forever, and there was no way to stop it from Telegram.

    python3 -m unittest discover -s tests
"""

import contextlib
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db
import jothe_core
import runner
import telegram
import worker


class _BlockingLines:
    """stdout that yields the given lines, then hangs until terminate()."""

    def __init__(self, lines=()):
        self.lines = list(lines)
        self.released = threading.Event()

    def __iter__(self):
        return self

    def __next__(self):
        if self.lines:
            return self.lines.pop(0)
        # A hang, unless the harness stops us. Bounded at 3s (10x the test
        # deadlines) so a broken deadline fails in seconds, not half a minute.
        self.released.wait(3)
        raise StopIteration


class _FakeStdin:
    def __init__(self, fail_after=None):
        self.written = []
        self.closed = False
        self.fail_after = fail_after  # writes after this many raise BrokenPipe

    def write(self, text):
        if self.fail_after is not None and len(self.written) >= self.fail_after:
            raise BrokenPipeError("claude already exited")
        self.written.append(text)

    def flush(self):
        pass

    def close(self):
        self.closed = True


class _DelayedLines:
    """stdout that answers after a delay, then exits."""

    def __init__(self, lines, delay=0.25):
        self.lines = list(lines)
        self.delay = delay
    def __iter__(self):
        return self

    def __next__(self):
        if self.lines:
            time.sleep(self.delay)  # still working: steering can land first
            return self.lines.pop(0)
        raise StopIteration  # answered, then exited


class _FakeProc:
    """The Popen/RemoteClaude shape _stream_once uses, hanging by default."""

    def __init__(self, lines=(), stdin=None, stdout=None):
        self.stdin = stdin or _FakeStdin()
        self.stdout = stdout or _BlockingLines(lines)
        self.stderr = iter(())
        self.terminated = False
        self.killed = False

    def terminate(self):
        self.terminated = True
        self.stdout.released.set()

    def kill(self):
        self.killed = True
        self.stdout.released.set()

    def wait(self, timeout=None):
        if self.terminated or self.killed:
            return -15
        raise subprocess.TimeoutExpired("claude", timeout)


def _result_line(text="hello"):
    return json.dumps({"type": "result", "result": text, "session_id": "s1"}) + "\n"


class StreamTimeoutTests(unittest.TestCase):
    def setUp(self):
        self._poll = jothe_core.POLL_SECS
        jothe_core.POLL_SECS = 0.05
        self._system = jothe_core.memory.system_prompt
        jothe_core.memory.system_prompt = lambda: "memory"
        self._spawn = jothe_core.spawn

    def tearDown(self):
        jothe_core.POLL_SECS = self._poll
        jothe_core.memory.system_prompt = self._system
        jothe_core.spawn = self._spawn

    def _run(self, proc, more_messages=lambda: [], steered=None,
             steered_ids=None, **kwargs):
        jothe_core.spawn = lambda cmd, env: proc
        with contextlib.redirect_stderr(io.StringIO()):
            return jothe_core._stream_once(
                "claude", "hi", "sonnet", {}, None, more_messages,
                steered if steered is not None else [], [],
                seed_context=False, steered_ids=steered_ids, **kwargs)

    def test_hanging_run_times_out_and_is_terminated(self):
        proc = _FakeProc()
        started = time.monotonic()
        result = self._run(proc, timeout_secs=0.3)
        # Well under the fake's 3s hang: returning only when claude gives up
        # on its own (deadline broken) must fail here, not pass as a timeout.
        self.assertLess(time.monotonic() - started, 2)
        self.assertFalse(result["ok"])
        self.assertEqual(result["failure_kind"], "timeout")
        self.assertTrue(proc.terminated)

    def test_cancel_stops_the_run(self):
        proc = _FakeProc()
        deadline = time.monotonic() + 0.2
        started = time.monotonic()
        result = self._run(proc, timeout_secs=60,
                           should_cancel=lambda: time.monotonic() >= deadline)
        self.assertLess(time.monotonic() - started, 2,
                        "cancel must stop the run promptly, not at the deadline")
        self.assertFalse(result["ok"])
        self.assertEqual(result["failure_kind"], "cancelled")
        self.assertTrue(proc.terminated)

    def test_reply_produced_before_the_hang_is_still_delivered(self):
        # Claude answered, then hung instead of exiting: deliver the reply
        # rather than retrying (and repeating) its tool calls.
        proc = _FakeProc(lines=[_result_line("done")])
        result = self._run(proc, timeout_secs=0.3)
        self.assertTrue(result["ok"])
        self.assertEqual(result["reply"], "done")
        self.assertTrue(proc.terminated)

    def test_steering_id_recorded_only_when_the_write_lands(self):
        # The worker requeues claimed steering ids missing from steered_ids,
        # so recording one whose write failed would silently lose a message,
        # and not recording one that landed would answer it twice.
        for fail_after, expected_ids in ((None, [42]), (1, [])):
            # fail_after=1: the prompt write lands, the steering write breaks.
            proc = _FakeProc(stdin=_FakeStdin(fail_after=fail_after),
                             stdout=_DelayedLines([_result_line("done")]))
            steered, steered_ids = [], []
            sent = iter([[(42, "actually, also this")]])
            result = self._run(proc, more_messages=lambda: next(sent, []),
                               steered=steered, steered_ids=steered_ids,
                               timeout_secs=10)
            self.assertTrue(result["ok"])
            self.assertEqual(result["reply"], "done")
            self.assertEqual(steered_ids, expected_ids)
            self.assertEqual(steered,
                             ["actually, also this"] if expected_ids else [])
            if expected_ids:
                self.assertIn("actually, also this", proc.stdin.written[-1])

    def test_real_hanging_process_is_killed_at_the_deadline(self):
        # No fakes: a real child process that never answers must be dead
        # when _stream_once returns, or the worker is blocked behind it.
        with tempfile.TemporaryDirectory() as tmp:
            pid_file = os.path.join(tmp, "pid")
            script = os.path.join(tmp, "fake-claude")
            with open(script, "w") as f:
                f.write("#!/bin/sh\n"
                        f"echo $$ > {pid_file}\n"
                        "exec /bin/sleep 3\n")  # bounded: a broken deadline
            os.chmod(script, 0o755)          # fails this test in 3s, not 60
            jothe_core.spawn = self._spawn  # the real Popen spawn
            started = time.monotonic()
            with contextlib.redirect_stderr(io.StringIO()):
                result = jothe_core._stream_once(
                    script, "hi", "sonnet", {}, None, lambda: [], [], [],
                    seed_context=False, timeout_secs=0.5)
            self.assertLess(time.monotonic() - started, 2.5)
            self.assertFalse(result["ok"])
            self.assertEqual(result["failure_kind"], "timeout")
            with open(pid_file) as f:
                pid = int(f.read())
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    def test_timeout_env_parsing(self):
        with mock.patch.dict(os.environ, {"JOTHE_RUN_TIMEOUT_SECS": "90"}):
            self.assertEqual(jothe_core.run_timeout_secs(), 90)
        with mock.patch.dict(os.environ, {"JOTHE_TASK_TIMEOUT_SECS": "123"}):
            self.assertEqual(jothe_core.task_timeout_secs(), 123)
        with mock.patch.dict(os.environ, {"JOTHE_TASK_TIMEOUT_SECS": "soon"}):
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(jothe_core.task_timeout_secs(),
                                 jothe_core.DEFAULT_TASK_TIMEOUT_SECS)
        for bad in ("", "soon", "0", "-5"):
            with mock.patch.dict(os.environ, {"JOTHE_RUN_TIMEOUT_SECS": bad}):
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(jothe_core.run_timeout_secs(),
                                     jothe_core.DEFAULT_RUN_TIMEOUT_SECS)
        # Defaults stay past the 10-minute approval wait.
        self.assertGreater(jothe_core.DEFAULT_RUN_TIMEOUT_SECS, 10 * 60)
        self.assertGreater(jothe_core.DEFAULT_TASK_TIMEOUT_SECS,
                           jothe_core.DEFAULT_RUN_TIMEOUT_SECS)


class RunTurnRetryTests(unittest.TestCase):
    """A stopped run must not be retried as a fresh resumed session."""

    def _run_turn(self, first_result):
        calls = []

        def fake_stream(*args, **kwargs):
            calls.append(kwargs)
            return dict(first_result)

        with mock.patch.object(jothe_core, "_stream_once", fake_stream), \
                mock.patch.object(jothe_core, "claude_bin", lambda: "claude"), \
                mock.patch.object(jothe_core, "pick_session",
                                  lambda *a, **k: "old-session"), \
                mock.patch.object(jothe_core, "mcp_args", lambda batch_id: []), \
                contextlib.redirect_stderr(io.StringIO()):
            result = jothe_core.run_turn(["hi"], batch_id="b1")
        return result, calls

    def test_no_resume_retry_after_timeout_or_cancel(self):
        for kind in ("timeout", "cancelled"):
            result, calls = self._run_turn(
                {"ok": False, "reply": "", "session_id": None,
                 "failure_kind": kind, "error": kind})
            self.assertEqual(len(calls), 1, kind)
            self.assertEqual(result["failure_kind"], kind)

    def test_ordinary_resume_failure_still_retries_fresh(self):
        result, calls = self._run_turn(
            {"ok": False, "reply": "", "session_id": None, "error": "no session"})
        self.assertEqual(len(calls), 2)


class DbControlTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._paths = db.DB_PATH, db.OLD_DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, "jothe.db")
        db.OLD_DB_PATH = os.path.join(self.tmp.name, "kova.db")
        self.conn = db.connect()

    def tearDown(self):
        self.conn.close()
        db.DB_PATH, db.OLD_DB_PATH = self._paths
        self.tmp.cleanup()

    def test_cancel_flag_lifecycle(self):
        self.assertFalse(db.cancel_requested(self.conn, "b1"))
        self.assertTrue(db.request_cancel(self.conn, "b1"))
        self.assertTrue(db.cancel_requested(self.conn, "b1"))
        self.assertFalse(db.request_cancel(self.conn, "b1"))  # already waiting
        db.clear_cancel(self.conn, "b1")
        self.assertFalse(db.cancel_requested(self.conn, "b1"))
        self.assertTrue(db.request_cancel(self.conn, "b1"))  # a new run may ask again

    def test_reset_stuck_expires_cancel_requests(self):
        db.request_cancel(self.conn, "b1")
        db.reset_stuck(self.conn)
        self.assertFalse(db.cancel_requested(self.conn, "b1"))

    def test_finish_failed_is_terminal(self):
        event_id = db.enqueue(self.conn, "hi", source="telegram")
        db.claim_run(self.conn)
        db.finish_failed(self.conn, [event_id], "cancelled")
        row = db.get(self.conn, event_id)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["attempts"], 1)
        self.assertEqual(db.claim_run(self.conn), [])

    def test_status_snapshot(self):
        # claim_run batches chat, so claim first, then queue the second.
        running_id = db.enqueue(self.conn, "running one", source="telegram")
        claimed = db.claim_run(self.conn)
        db.enqueue(self.conn, "queued one", source="telegram")
        db.add_timer(self.conn, "once", "Remind the user to stretch", "telegram",
                     datetime.now() + timedelta(hours=1))
        snap = db.status_snapshot(self.conn)
        self.assertEqual([r["batch_id"] for r in snap["running"]],
                         [claimed[0]["batch_id"]])
        self.assertEqual(snap["running"][0]["events"], 1)
        self.assertEqual(snap["queued"], 1)
        self.assertEqual(snap["next_timer"]["prompt"], "Remind the user to stretch")
        self.assertEqual(db.get(self.conn, running_id)["status"], "processing")

    def test_status_snapshot_next_timer_skips_system_timers(self):
        # /commit (hourly) and /dream (nightly) are Jothe's own schedules;
        # /status must report the person's next reminder, not those.
        db.add_timer(self.conn, "cron", "/commit", "none",
                     datetime.now() + timedelta(minutes=5), cron="0 * * * *")
        db.add_timer(self.conn, "cron", "/dream", "none",
                     datetime.now() + timedelta(minutes=10), cron="0 3 * * *")
        self.assertIsNone(db.status_snapshot(self.conn)["next_timer"],
                          "only system timers: /status should say none")
        db.add_timer(self.conn, "once", "Remind the user to stretch", "telegram",
                     datetime.now() + timedelta(hours=1))
        snap = db.status_snapshot(self.conn)
        self.assertEqual(snap["next_timer"]["prompt"],
                         "Remind the user to stretch")


class WorkerStoppedRunTests(unittest.TestCase):
    """Timeout/cancel: one attempt, terminal, and the person is told."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._paths = db.DB_PATH, db.OLD_DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, "jothe.db")
        db.OLD_DB_PATH = os.path.join(self.tmp.name, "kova.db")
        self.conn = db.connect()
        self._check, self._run_turn = worker.memory.check, worker.run_turn
        worker.memory.check = lambda: []

    def tearDown(self):
        worker.memory.check, worker.run_turn = self._check, self._run_turn
        self.conn.close()
        db.DB_PATH, db.OLD_DB_PATH = self._paths
        self.tmp.cleanup()

    def _stopped(self, kind):
        worker.run_turn = lambda *a, **k: {
            "ok": False, "failure_kind": kind, "error": f"stopped: {kind}"}
        event_id = db.enqueue(self.conn, "do a long thing", source="telegram")
        with contextlib.redirect_stderr(io.StringIO()):
            worker.run(self.conn, db.claim_run(self.conn))
        row = db.get(self.conn, event_id)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["attempts"], 1, "must not burn the retry attempts")
        self.assertEqual(db.claim_run(self.conn), [], "must not be retried")
        outbox = self.conn.execute("SELECT * FROM outbox").fetchall()
        self.assertEqual(len(outbox), 1)
        self.assertEqual(outbox[0]["text"], worker.STOPPED_NOTES[kind])

    def test_cancelled_run(self):
        self._stopped("cancelled")

    def test_timed_out_run(self):
        self._stopped("timeout")

    def test_worker_wires_the_db_cancel_flag_into_the_run(self):
        # Telegram flags the batch in the DB; the worker must hand run_turn a
        # should_cancel that actually reads that flag, and must not claim new
        # steering messages into a run that is being cancelled.
        first_id = db.enqueue(self.conn, "long thing", source="telegram")
        claimed = db.claim_run(self.conn)
        second_id = db.enqueue(self.conn, "queued behind it", source="telegram")
        db.request_cancel(self.conn, claimed[0]["batch_id"])
        seen = {}

        def fake_run_turn(messages, more_messages, **kwargs):
            seen["cancel"] = kwargs["should_cancel"]()
            seen["steering"] = more_messages()
            return {"ok": False, "failure_kind": "cancelled",
                    "error": "cancelled", "steered_ids": []}

        worker.run_turn = fake_run_turn
        with contextlib.redirect_stderr(io.StringIO()):
            worker.run(self.conn, claimed)
        self.assertTrue(seen["cancel"],
                        "worker never told run_turn about the /cancel flag")
        self.assertEqual(seen["steering"], [],
                         "new messages must stay queued for the next run")
        self.assertEqual(db.get(self.conn, first_id)["status"], "failed")
        row = db.get(self.conn, second_id)
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["attempts"], 0)


class WorkerSteeringWriteTests(unittest.TestCase):
    """A steering message whose write fails must go back to the queue.

    Regression: more_messages claimed the event into the run before the write
    was attempted, so a failed write (claude had already replied and exited)
    left the id in the run and it was marked done — a message claude never
    saw, silently lost.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._paths = db.DB_PATH, db.OLD_DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, "jothe.db")
        db.OLD_DB_PATH = os.path.join(self.tmp.name, "kova.db")
        self.conn = db.connect()
        self._check, self._run_turn = worker.memory.check, worker.run_turn
        self._history_log = worker.history.log
        worker.memory.check = lambda: []
        worker.history.log = lambda *a, **k: None

    def tearDown(self):
        worker.memory.check, worker.run_turn = self._check, self._run_turn
        worker.history.log = self._history_log
        self.conn.close()
        db.DB_PATH, db.OLD_DB_PATH = self._paths
        self.tmp.cleanup()

    def _run_with_mid_run_message(self, steered):
        """First message runs; a second arrives mid-run and is claimed for
        steering. `steered` says whether its write into claude landed."""
        first_id = db.enqueue(self.conn, "first thing", source="telegram")
        claimed = db.claim_run(self.conn)
        second_id = db.enqueue(self.conn, "actually, also this", source="telegram")

        def fake_run_turn(messages, more_messages, **kwargs):
            items = more_messages()  # claims the second message for steering
            self.assertEqual(items, [(second_id, "actually, also this")])
            return {"ok": True, "reply": "done", "session_id": "s1",
                    "error": None, "steered": ["actually, also this"] if steered else [],
                    "steered_ids": [second_id] if steered else []}

        worker.run_turn = fake_run_turn
        with contextlib.redirect_stderr(io.StringIO()):
            worker.run(self.conn, claimed)
        return first_id, second_id

    def test_failed_steering_write_requeues_the_message(self):
        first_id, second_id = self._run_with_mid_run_message(steered=False)

        self.assertEqual(db.get(self.conn, first_id)["status"], "done")
        row = db.get(self.conn, second_id)
        self.assertEqual(row["status"], "pending",
                         "claude never saw it: must not be marked done")
        self.assertEqual(row["attempts"], 0, "the claim must not burn an attempt")
        self.assertIsNone(row["batch_id"])
        outbox = self.conn.execute("SELECT * FROM outbox").fetchall()
        self.assertEqual(len(outbox), 1)
        self.assertEqual(outbox[0]["text"], "done")
        # And it is claimable again as its own run.
        self.assertEqual([e["id"] for e in db.claim_run(self.conn)], [second_id])

    def test_successful_steering_write_completes_both(self):
        first_id, second_id = self._run_with_mid_run_message(steered=True)

        self.assertEqual(db.get(self.conn, first_id)["status"], "done")
        self.assertEqual(db.get(self.conn, second_id)["status"], "done")
        outbox = self.conn.execute("SELECT * FROM outbox").fetchall()
        self.assertEqual(len(outbox), 1, "one reply for the whole run")


class TelegramControlTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._paths = db.DB_PATH, db.OLD_DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, "jothe.db")
        db.OLD_DB_PATH = os.path.join(self.tmp.name, "kova.db")
        self.conn = db.connect()
        self.sent = []
        self._api, self._chat = telegram.api, telegram.ALLOWED_CHAT
        telegram.api = lambda method, **params: self.sent.append((method, params))
        telegram.ALLOWED_CHAT = "123"

    def tearDown(self):
        telegram.api, telegram.ALLOWED_CHAT = self._api, self._chat
        self.conn.close()
        db.DB_PATH, db.OLD_DB_PATH = self._paths
        self.tmp.cleanup()

    def _say(self, text):
        telegram.handle_message(self.conn, {
            "chat": {"id": 123}, "from": {"first_name": "Dhanush"},
            "message_id": 7, "text": text})

    def _queued(self):
        return self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]

    def test_status_is_answered_by_the_harness_not_queued(self):
        self._say("/status")
        self.assertEqual(self._queued(), 0)
        text = self.sent[-1][1]["text"]
        self.assertIn("Running: nothing", text)
        self.assertIn("Queued: 0", text)
        self.assertIn("Next timer: none", text)

    def test_cancel_with_nothing_running(self):
        self._say("/cancel")
        self.assertEqual(self._queued(), 0)
        self.assertIn("Nothing is running", self.sent[-1][1]["text"])

    def test_cancel_flags_the_running_batch(self):
        db.enqueue(self.conn, "long task", source="telegram")
        claimed = db.claim_run(self.conn)
        batch_id = claimed[0]["batch_id"]
        self._say("/cancel")
        self.assertTrue(db.cancel_requested(self.conn, batch_id))
        self.assertIn("Cancelling", self.sent[-1][1]["text"])
        self._say("/cancel@jothe_bot")
        self.assertIn("Already cancelling", self.sent[-1][1]["text"])
        # /status names the run and how to stop it.
        self._say("/status")
        self.assertIn(batch_id, self.sent[-1][1]["text"])
        self.assertIn("/cancel", self.sent[-1][1]["text"])


class RunnerTests(unittest.TestCase):
    def test_remote_claude_terminate_hangs_up_the_socket(self):
        # Observable behaviour, not mock calls: terminate() must hang up so
        # the runner sees the disconnect (its heartbeat send then fails and
        # it kills claude). The peer end seeing EOF is that hang-up.
        remote = object.__new__(runner.RemoteClaude)
        remote.sock, peer = socket.socketpair()
        remote.returncode = None
        remote._done = threading.Event()
        remote._terminating = False
        try:
            self.assertIsNone(remote.poll())
            with self.assertRaises(subprocess.TimeoutExpired):
                remote.wait(timeout=0.01)
            remote.terminate()
            peer.settimeout(2)
            self.assertEqual(peer.recv(1), b"", "runner never saw a hang-up")
            remote.terminate()  # idempotent, like Popen.terminate()
            remote.returncode = -1
            remote._done.set()
            self.assertEqual(remote.wait(timeout=1), -1)
            self.assertEqual(remote.poll(), -1)
        finally:
            peer.close()

    def test_runner_kills_silent_claude_when_worker_disconnects(self):
        with tempfile.TemporaryDirectory() as tmp:
            pid_file = os.path.join(tmp, "pid")
            script = os.path.join(tmp, "fake-claude")
            with open(script, "w") as f:
                f.write("#!/bin/sh\n"
                        f"echo $$ > {pid_file}\n"
                        "sleep 60\n")  # silent: no output to fail forwarding
            os.chmod(script, 0o755)
            server_sock, client_sock = socket.socketpair()
            old_ping = runner.PING_SECS
            runner.PING_SECS = 0.1
            handler = threading.Thread(
                target=runner._handle,
                args=(server_sock, script, {}, lambda msg: None), daemon=True)
            try:
                handler.start()
                client_sock.sendall(b'{"args": []}\n')
                for _ in range(100):
                    if os.path.exists(pid_file):
                        break
                    time.sleep(0.05)
                with open(pid_file) as f:
                    pid = int(f.read())
                client_sock.close()  # the worker hangs up (timeout / /cancel)
                handler.join(timeout=5)
                self.assertFalse(handler.is_alive(),
                                 "runner kept a silent claude after disconnect")
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)
            finally:
                runner.PING_SECS = old_ping
                client_sock.close()


if __name__ == "__main__":
    unittest.main()

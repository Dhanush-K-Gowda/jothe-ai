"""Observability v1: every run's tokens/cost/latency land in db.runs, and
/status + /cost report them.

Claude Code's result events already carried usage/total_cost_usd; jothe
discarded them. These tests feed fake stream-json / json payloads through
the real paths and assert the stored row and the Telegram replies.

    python3 -m unittest discover -s tests
"""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db
import jothe_core
import telegram
import worker


def _result(text="done", cost=0.05, inp=100, out=20, cache_read=900,
            cache_write=50, duration=4000, turns=3):
    return {"type": "result", "result": text, "session_id": "s1",
            "total_cost_usd": cost, "duration_ms": duration, "num_turns": turns,
            "usage": {"input_tokens": inp, "output_tokens": out,
                      "cache_read_input_tokens": cache_read,
                      "cache_creation_input_tokens": cache_write}}


class _FakeStdin:
    def write(self, text):
        pass

    def flush(self):
        pass

    def close(self):
        pass


class _FakeProc:
    def __init__(self, lines):
        self.stdin = _FakeStdin()
        self.stdout = iter(lines)
        self.stderr = iter(())

    def wait(self, timeout=None):
        return 0


class _HangingProc(_FakeProc):
    def __init__(self):
        self.stdin = _FakeStdin()
        self.released = threading.Event()
        self.stderr = iter(())
        self.terminated = False

        def lines():
            self.released.wait(3)
            return
            yield

        self.stdout = lines()

    def terminate(self):
        self.terminated = True
        self.released.set()

    def kill(self):
        self.released.set()

    def wait(self, timeout=None):
        return -15


class StreamUsageTests(unittest.TestCase):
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

    def _run(self, proc, **kwargs):
        jothe_core.spawn = lambda cmd, env: proc
        with contextlib.redirect_stderr(io.StringIO()):
            return jothe_core._stream_once(
                "claude", "hi", "sonnet", {}, None, lambda: [], [], [],
                seed_context=False, **kwargs)

    def test_usage_and_tool_names_captured_steering_results_summed(self):
        assistant = {"type": "assistant", "session_id": "s1", "message": {
            "content": [{"type": "text", "text": "working"},
                        {"type": "tool_use", "name": "Read",
                         "input": {"file_path": "/secret/path"}},
                        {"type": "tool_use", "name": "mcp__jothe__set_timer",
                         "input": {"prompt": "x"}}]}}
        lines = [json.dumps(assistant) + "\n",
                 json.dumps(_result("first")) + "\n",
                 json.dumps(_result("second", cost=0.03, inp=10, out=5,
                                    cache_read=100, cache_write=0,
                                    duration=1000, turns=1)) + "\n"]
        result = self._run(_FakeProc(lines), timeout_secs=10)
        self.assertTrue(result["ok"])
        usage = result["usage"]
        # Two result events (steering): numbers sum, cache stays separate.
        self.assertEqual(usage["input_tokens"], 110)
        self.assertEqual(usage["output_tokens"], 25)
        self.assertEqual(usage["cache_read_tokens"], 1000)
        self.assertEqual(usage["cache_creation_tokens"], 50)
        self.assertAlmostEqual(usage["cost_usd"], 0.08)
        self.assertEqual(usage["duration_ms"], 5000)
        self.assertEqual(usage["num_turns"], 4)
        # Names only: the tool arguments must not be stored anywhere.
        self.assertEqual(usage["tool_calls"], ["Read", "mcp__jothe__set_timer"])
        self.assertNotIn("secret", json.dumps(usage))

    def test_timeout_run_still_reports_usage_with_wall_duration(self):
        result = self._run(_HangingProc(), timeout_secs=0.3)
        self.assertEqual(result["failure_kind"], "timeout")
        self.assertGreaterEqual(result["usage"]["duration_ms"], 250)
        self.assertEqual(result["usage"]["cost_usd"], 0.0)  # unknown, not free

    def test_model_usage_fallback_when_usage_missing(self):
        event = {"type": "result", "result": "x", "modelUsage": {
            "claude-sonnet": {"inputTokens": 7, "outputTokens": 3,
                              "cacheReadInputTokens": 11,
                              "cacheCreationInputTokens": 2, "costUSD": 0.01}}}
        usage = jothe_core.usage_of(event)
        self.assertEqual((usage["input_tokens"], usage["output_tokens"],
                          usage["cache_read_tokens"]), (7, 3, 11))
        self.assertAlmostEqual(usage["cost_usd"], 0.01)


class AskUsageTests(unittest.TestCase):
    def test_ask_sums_resume_retry_and_ok_paths(self):
        payloads = [
            {"is_error": True, "result": "no session", "session_id": "s0",
             "total_cost_usd": 0.01, "duration_ms": 500, "num_turns": 1,
             "usage": {"input_tokens": 10, "output_tokens": 1}},
            {**_result("hi"), "session_id": "s2"},
        ]
        calls = []

        def fake_run(cmd, **kwargs):
            payload = payloads[len(calls)]
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload))

        with mock.patch.object(jothe_core, "ensure_claude", lambda: "claude"), \
                mock.patch.object(jothe_core, "pick_session", lambda *a: "old"), \
                mock.patch.object(jothe_core, "save_state", lambda *a: None), \
                mock.patch.object(jothe_core.subprocess, "run", fake_run), \
                contextlib.redirect_stderr(io.StringIO()):
            result = jothe_core.ask("hi", record_history=False)
        self.assertTrue(result["ok"])
        # Failed resume attempt + fresh retry: cost is the sum of both.
        self.assertEqual(result["usage"]["input_tokens"], 110)
        self.assertAlmostEqual(result["usage"]["cost_usd"], 0.06)


class _DbTest(unittest.TestCase):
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

    def _record(self, source="chat", cost=0.05, outcome="ok", days_ago=0,
                duration=4000, model="sonnet"):
        finished = (datetime.now(timezone.utc) - timedelta(days=days_ago)) \
            .strftime(db.TIME_FMT)
        return db.record_run(
            self.conn, batch_id="b1", source=source, model=model,
            outcome=outcome, started_at=finished, finished_at=finished,
            session_id="s1", steered=1,
            usage={"input_tokens": 100, "output_tokens": 20,
                   "cache_read_tokens": 900, "cache_creation_tokens": 50,
                   "cost_usd": cost, "duration_ms": duration, "num_turns": 3,
                   "tool_calls": ["Read"]})


class RunsTableTests(_DbTest):
    def test_record_and_cost_summary_by_source(self):
        self._record(source="chat", cost=0.05)
        self._record(source="dream", cost=0.40, model="opus", duration=60000)
        self._record(source="chat", cost=0.0, outcome="timeout")
        self._record(source="chat", cost=9.99, days_ago=3)  # not today

        today = db.cost_summary(self.conn, "day")
        self.assertEqual(today["runs"], 3)
        self.assertEqual(today["failures"], 1)
        self.assertAlmostEqual(today["cost_usd"], 0.45)
        self.assertEqual(today["cache_read_tokens"], 2700)  # kept separate
        self.assertEqual(today["input_tokens"], 300)
        self.assertEqual(today["by_source"]["dream"]["runs"], 1)
        self.assertAlmostEqual(today["by_source"]["dream"]["cost_usd"], 0.40)
        self.assertEqual(today["top"][0]["source"], "dream")
        self.assertEqual(today["median_duration_ms"], 4000)

        week = db.cost_summary(self.conn, "week")
        self.assertEqual(week["runs"], 4)  # the 3-days-ago run joins

        row = self.conn.execute("SELECT * FROM runs ORDER BY id LIMIT 1").fetchone()
        self.assertEqual(json.loads(row["tool_calls"]), ["Read"])
        self.assertEqual(row["steered"], 1)

    def test_status_snapshot_includes_today(self):
        self._record()
        snap = db.status_snapshot(self.conn)
        self.assertEqual(snap["today"]["runs"], 1)
        self.assertAlmostEqual(snap["today"]["cost_usd"], 0.05)


class WorkerRecordsRunTests(_DbTest):
    def setUp(self):
        super().setUp()
        self._check, self._run_turn = worker.memory.check, worker.run_turn
        self._history = worker.history.log
        worker.memory.check = lambda: []
        worker.history.log = lambda *a, **k: None

    def tearDown(self):
        worker.memory.check, worker.run_turn = self._check, self._run_turn
        worker.history.log = self._history
        super().tearDown()

    def test_worker_records_ok_and_timeout_runs(self):
        usage = {"input_tokens": 100, "output_tokens": 20,
                 "cache_read_tokens": 900, "cache_creation_tokens": 50,
                 "cost_usd": 0.05, "duration_ms": 4000, "num_turns": 3,
                 "tool_calls": ["Read"]}
        worker.run_turn = lambda *a, **k: {
            "ok": True, "reply": "done", "session_id": "s1", "error": None,
            "steered_ids": [], "usage": usage}
        db.enqueue(self.conn, "hi", source="telegram")
        with contextlib.redirect_stderr(io.StringIO()):
            worker.run(self.conn, db.claim_run(self.conn))

        worker.run_turn = lambda *a, **k: {
            "ok": False, "failure_kind": "timeout", "error": "too slow",
            "session_id": None, "steered_ids": [],
            "usage": {**usage, "cost_usd": 0.0, "duration_ms": 1800000}}
        db.enqueue(self.conn, "long thing", source="telegram")
        with contextlib.redirect_stderr(io.StringIO()):
            worker.run(self.conn, db.claim_run(self.conn))

        rows = self.conn.execute("SELECT * FROM runs ORDER BY id").fetchall()
        self.assertEqual([r["outcome"] for r in rows], ["ok", "timeout"])
        self.assertEqual(rows[0]["source"], "chat")
        self.assertAlmostEqual(rows[0]["cost_usd"], 0.05)
        self.assertEqual(rows[1]["failure_kind"], "timeout")


class TelegramCostTests(_DbTest):
    def setUp(self):
        super().setUp()
        self.sent = []
        self._api, self._chat = telegram.api, telegram.ALLOWED_CHAT
        telegram.api = lambda method, **params: self.sent.append((method, params))
        telegram.ALLOWED_CHAT = "123"

    def tearDown(self):
        telegram.api, telegram.ALLOWED_CHAT = self._api, self._chat
        super().tearDown()

    def _say(self, text):
        telegram.handle_message(self.conn, {
            "chat": {"id": 123}, "from": {"first_name": "Dhanush"},
            "message_id": 7, "text": text})

    def test_cost_command_and_status_today_line(self):
        self._record(source="chat", cost=0.05)
        self._record(source="dream", cost=0.40, model="opus")
        self._record(source="chat", cost=0.0, outcome="cancelled")
        self._say("/cost")
        text = self.sent[-1][1]["text"]
        lines = text.splitlines()
        # Header: total, runs, and cancelled shown apart from failed.
        self.assertEqual(lines[0], "Today · ~$0.45 · 3 runs · 1 cancelled")
        self.assertNotIn("failed", text)
        # Two sources -> one by-source line, priciest first.
        self.assertEqual(lines[1], "dream 1 · $0.40 | chat 2 · $0.05")
        # Fresh tokens (3 x 120) and cache (3 x 950 -> 2k) kept apart.
        self.assertEqual(lines[2], "Tokens 360 · cache 2k")
        # Top: the two priciest runs, $0 runs left out.
        self.assertTrue(lines[3].startswith("Top: "))
        self.assertIn("dream $0.40", lines[3])
        self.assertIn("chat $0.05", lines[3])
        self.assertEqual(len(lines), 4)
        # Answered by the harness: nothing queued for Claude.
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM events").fetchone()[0], 0)

        self._say("/cost week")
        self.assertTrue(self.sent[-1][1]["text"].startswith("7 days · ~$0.45"))

        self._say("/status")
        self.assertIn("Today: 3 runs · ~$0.45", self.sent[-1][1]["text"])

    def test_cost_single_source_and_failed(self):
        self._record(source="chat", cost=0.05)
        self._record(source="chat", cost=0.0, outcome="timeout")
        self._say("/cost")
        lines = self.sent[-1][1]["text"].splitlines()
        self.assertEqual(lines[0], "Today · ~$0.05 · 2 runs · 1 failed")
        # One source: no by-source line.
        self.assertTrue(lines[1].startswith("Tokens "))

    def test_short_numbers(self):
        self.assertEqual([telegram._short(n) for n in (0, 999, 1000, 81609, 1_234_567)],
                         ["0", "999", "1k", "81k", "1.2M"])

    def test_cost_with_no_runs(self):
        self._say("/cost")
        self.assertIn("no runs recorded yet", self.sent[-1][1]["text"])


if __name__ == "__main__":
    unittest.main()

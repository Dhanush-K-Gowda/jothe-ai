#!/usr/bin/env python3
"""
Jothe MCP server: gives Claude Code extra tools that talk to Jothe's database.

    claude code ──stdin──▶ {"jsonrpc":"2.0","id":3,"method":"tools/call",
                             "params":{"name":"set_followup","arguments":{"in_minutes":20,...}}}
    claude code ◀─stdout── {"jsonrpc":"2.0","id":3,"result":{"content":[{"type":"text",
                             "text":"timer #4 set for Thu 26 Nov 20:56"}]}}

MCP over stdio is just JSON-RPC 2.0, one JSON object per line. A server needs to handle:
    initialize                -> say which protocol version + that we have tools
    notifications/initialized -> (notification: no id, no reply)
    tools/list                -> name, description, JSON schema of each tool
    tools/call                -> run one tool, return text content
stdout is the protocol channel: NEVER print anything else there (logs go to stderr).

Claude Code starts this process itself (worker passes --mcp-config), one per run.
JOTHE_BATCH_ID in the env tells us which run we belong to, so we know the channel
(telegram/cli) replies and timers should go to.

Tools: send_message, set_followup, create_schedule, list_timers, cancel_timer.
"""

from __future__ import annotations

import json
import os
import sys
import traceback
from datetime import datetime, timedelta

import db
from cron import Cron, CronError
from jothe_core import DEFAULT_MODEL, log

SERVER_INFO = {"name": "jothe", "version": "0.1.0"}
DEFAULT_PROTOCOL = "2025-06-18"
BATCH_ID = os.environ.get("JOTHE_BATCH_ID") or None
SHOW_FMT = "%a %d %b %H:%M"   # Thu 26 Nov 20:56
MODELS = ["haiku", "sonnet", "opus"]
MODEL_PROP = {"type": "string", "enum": MODELS,
              "description": "Model that runs it when it fires (default sonnet). "
                             "opus for hard work, haiku for trivial reminders."}


class ToolError(Exception):
    """A mistake in the tool call (bad args...): reported back to Claude, not a crash."""


def conn():
    global _conn
    if _conn is None:
        _conn = db.connect()
    return _conn


_conn = None


def current_channel() -> str:
    return db.channel_of_batch(conn(), BATCH_ID) or os.environ.get("JOTHE_CHANNEL", "cli")


def show(local: datetime) -> str:
    return local.strftime(SHOW_FMT)


# ---------- tools ----------

def send_message(text: str) -> str:
    text = text.strip()
    if not text:
        raise ToolError("text is empty")
    ch = current_channel()
    out_id = db.add_outbox(conn(), ch, text, BATCH_ID)
    return f"sent to {ch} (outbox #{out_id}). The user sees it now; your final reply still follows."


def check_model(model: str | None) -> str | None:
    if model is not None and model not in MODELS:
        raise ToolError(f"model must be one of {', '.join(MODELS)}")
    return model


def set_followup(note: str, in_minutes: float | None = None, at: str | None = None,
                 model: str | None = None) -> str:
    check_model(model)
    if (in_minutes is None) == (at is None):
        raise ToolError("give exactly one of in_minutes or at")
    now = datetime.now()
    if in_minutes is not None:
        if in_minutes <= 0:
            raise ToolError("in_minutes must be > 0")
        when = now + timedelta(minutes=in_minutes)
    else:
        try:
            when = datetime.strptime(at.strip(), "%Y-%m-%d %H:%M")
        except ValueError:
            raise ToolError("at must look like 2026-11-29 21:30 (local time)")
        if when <= now:
            raise ToolError(f"{at} is in the past (now is {show(now)})")
    ch = current_channel()
    tid = db.add_timer(conn(), "once", note, ch, when, model=model)
    return f"timer #{tid} set for {show(when)} (replies on {ch})"


def create_schedule(cron: str, prompt: str, model: str | None = None) -> str:
    check_model(model)
    try:
        c = Cron(cron)
        first = c.next_after(datetime.now())
    except CronError as e:
        raise ToolError(str(e))
    ch = current_channel()
    tid = db.add_timer(conn(), "cron", prompt, ch, first, cron=cron, model=model)
    return f"schedule #{tid} '{cron}' created, first run {show(first)} (replies on {ch})"


def list_timers() -> str:
    rows = db.active_timers(conn())
    if not rows:
        return "no active timers"
    lines = []
    for t in rows:
        what = "followup" if t["kind"] == "once" else f"schedule '{t['cron']}'"
        if db.is_system(t["prompt"]):
            what = f"system {what}"
        lines.append(f"#{t['id']} {what} · next {show(db.to_local(t['next_fire_at']))} "
                     f"· {t['channel']} · {t['model'] or DEFAULT_MODEL} · {t['prompt'][:100]}")
    return "\n".join(lines)


def cancel_timer(timer_id: int) -> str:
    row = conn().execute("SELECT prompt FROM timers WHERE id = ?", (int(timer_id),)).fetchone()
    if row and db.is_system(row["prompt"]):
        raise ToolError(f"timer #{timer_id} is Jothe's own schedule ({row['prompt']}); "
                        "only the person can change it")
    if not db.cancel_timer(conn(), int(timer_id)):
        raise ToolError(f"no active timer #{timer_id} (see list_timers)")
    return f"timer #{timer_id} cancelled"


REPLY_LIMIT = 800   # chars of each reply shown: enough for context, not a transcript


def handled_since(since: str, limit: int = 40) -> str:
    try:
        datetime.strptime(since, db.TIME_FMT)
    except ValueError:
        raise ToolError("since must be UTC 'YYYY-MM-DD HH:MM:SS'")
    runs = db.handled_since(conn(), since, int(limit))
    if not runs:
        return f"Nothing was handled since {since} UTC."
    out = []
    for r in runs:
        who = "the person" if r["kind"] == "chat" else f"{r['kind']} (NOT the person: a timer you set)"
        out.append(f"── run {r['batch_id']} · finished {r['finished_at']} UTC · {r['source']} · {who}")
        for event_id, text in r["messages"]:
            out.append(f"  #{event_id} {'person' if r['kind'] == 'chat' else r['kind']}: "
                       + text.replace("\n", "\n    "))
        reply = r["reply"]
        if len(reply) > REPLY_LIMIT:
            reply = reply[:REPLY_LIMIT] + " …[trimmed]"
        out.append("  jothe: " + (reply.replace("\n", "\n    ") or "(no reply stored)"))
    if len(runs) == int(limit):
        out.append(f"(limit reached: call again with since='{runs[-1]['finished_at']}')")
    return "\n".join(out)


def tool_specs() -> list[dict]:
    # Built per tools/list call so descriptions carry the current local time:
    # Claude knows today's date but not the clock, and needs it for "at 9pm".
    now = datetime.now().astimezone()
    clock = f"Current local time: {now.strftime('%A %Y-%m-%d %H:%M')} ({now.tzname()})."
    return [
        {"name": "send_message",
         "description": "Send the user a message right now, before your final reply "
                        "(e.g. 'on it, this takes a few minutes'). Your final reply is "
                        "delivered anyway, so don't repeat it here.",
         "inputSchema": {"type": "object", "properties": {
             "text": {"type": "string", "description": "Message text"}},
             "required": ["text"]}},
        {"name": "set_followup",
         "description": "One-shot timer: when it fires, you get `note` as a new message and "
                        "your reply goes to the user. Use for reminders and 'check back later'. "
                        f"Give in_minutes OR at. {clock}",
         "inputSchema": {"type": "object", "properties": {
             "note": {"type": "string", "description": "Instructions for your future self, "
                      "with enough context to act alone (e.g. 'Remind the user to call mom')"},
             "in_minutes": {"type": "number", "description": "Fire this many minutes from now"},
             "at": {"type": "string", "description": "Local time 'YYYY-MM-DD HH:MM'"},
             "model": MODEL_PROP},
             "required": ["note"]}},
        {"name": "create_schedule",
         "description": "Repeating job on a 5-field cron schedule in local time "
                        "(minute hour day-of-month month day-of-week; e.g. '0 9 * * 1-5' = "
                        "weekdays 09:00). Each time it fires you get `prompt` and your reply "
                        f"goes to the user. No names like MON/JAN. {clock}",
         "inputSchema": {"type": "object", "properties": {
             "cron": {"type": "string"},
             "prompt": {"type": "string", "description": "What to do each time, self-contained"},
             "model": MODEL_PROP},
             "required": ["cron", "prompt"]}},
        {"name": "list_timers",
         "description": "List active follow-ups and schedules with their ids and next run.",
         "inputSchema": {"type": "object", "properties": {}}},
        {"name": "handled_since",
         "description": "For dreaming: every run Jothe finished after `since` (UTC), oldest "
                        "first: what the person said (or which timer fired) and Jothe's reply. "
                        "Pages by `limit` runs.",
         "inputSchema": {"type": "object", "properties": {
             "since": {"type": "string", "description": "UTC 'YYYY-MM-DD HH:MM:SS'"},
             "limit": {"type": "integer", "description": "Max runs (default 40)"}},
             "required": ["since"]}},
        {"name": "cancel_timer",
         "description": "Cancel a follow-up or schedule by id (from list_timers).",
         "inputSchema": {"type": "object", "properties": {
             "timer_id": {"type": "integer"}}, "required": ["timer_id"]}},
    ]


TOOLS = {f.__name__: f for f in (send_message, set_followup, create_schedule,
                                 list_timers, cancel_timer, handled_since)}


# ---------- JSON-RPC plumbing ----------

def handle(req: dict) -> dict | None:
    """Return the `result` for a request, or None for notifications."""
    method = req.get("method")
    params = req.get("params") or {}

    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion", DEFAULT_PROTOCOL),
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": tool_specs()}
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        if name not in TOOLS:
            raise LookupError(f"unknown tool {name}")
        try:
            text, is_error = TOOLS[name](**args), False
        except (ToolError, TypeError) as e:   # TypeError: wrong/missing arguments
            text, is_error = f"Error: {e}", True
        log(f"mcp {name}({json.dumps(args)[:120]}) -> {text[:120]}")
        # Tool failures are results with isError, so Claude reads them and can fix the call.
        return {"content": [{"type": "text", "text": text}], "isError": is_error}
    if method and method.startswith("notifications/"):
        return None
    raise LookupError(f"method not found: {method}")


def send(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def main() -> None:
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
            continue
        rid = req.get("id")
        try:
            result = handle(req)
        except LookupError as e:
            if rid is not None:
                send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": str(e)}})
            continue
        except Exception as e:
            traceback.print_exc(file=sys.stderr)
            if rid is not None:
                send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32603, "message": str(e)}})
            continue
        if rid is not None and result is not None:   # notifications get no reply
            send({"jsonrpc": "2.0", "id": rid, "result": result})


if __name__ == "__main__":
    main()

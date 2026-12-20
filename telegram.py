#!/usr/bin/env python3
"""
Jothe Telegram bridge: the telegram source AND the telegram sender, in one process.

    Telegram ──getUpdates──▶ receiver thread ──▶ events (source='telegram')
                                                     │ worker.py
    Telegram ◀──sendMessage── sender loop ◀── outbox (channel='telegram')

- Receiver: long-polls getUpdates and enqueues messages from YOUR chat only. Photos and
  documents are downloaded to data/uploads/<date>/ and the message carries their path.
  Taps on [Approve]/[Deny] (callback_query) decide the matching approvals row.
- /status, /cost and /cancel are answered here, by the harness, never by Claude: they
  must work exactly when Claude is stuck. /cancel writes a flag in the DB
  (db.controls) that the worker polls while a run is going.
- Sender: every second, sends pending telegram outbox rows (as a reply to your last
  message in that run) and marks them sent; approval rows get the two buttons. Reacts 👀 to a message once the worker
  picks it up, and shows "typing..." while Jothe works.
- Delivery is at-least-once both ways, so both sides dedupe: incoming updates
  are recorded by update_id in the DB (in the same transaction as the queued
  event), and a multi-chunk reply records chunks_sent after each chunk, so a
  retry resumes mid-reply instead of resending what already arrived. Send
  failures back off (db.fail_outbox), honouring Telegram's 429 retry_after.

Setup (see README): put TELEGRAM_BOT_TOKEN and TELEGRAM_ALLOWED_CHAT_ID in .envrc.

Usage:
    python3 telegram.py
"""

from __future__ import annotations

import json
import os
import re
import signal
import sys
import threading
import time
import urllib.error
import urllib.request

import db
import dream
from jothe_core import STATE_DIR, log
from memory import UPLOADS_DIR

SOURCE = "telegram"
OFFSET_FILE = os.path.join(STATE_DIR, "telegram_offset")
LONG_POLL_SECS = 25         # getUpdates waits up to this long for new messages
SEND_POLL_SECS = 1          # how often the sender checks the outbox
TYPING_EVERY_SECS = 4       # Telegram's "typing..." lasts ~5s, so refresh before it fades
MAX_MESSAGE_CHARS = 4096    # Telegram's limit per message
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024   # Bot API getFile limit
# Types Claude's Read tool opens itself. Anything else is stored, and Jothe is told it can't open it.
READABLE = ("application/pdf", "image/", "text/", "application/json")
ACK_EMOJI = "👀"            # reaction when the worker picks a message up (must be in Telegram's allowed list)

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
ALLOWED_CHAT = os.environ.get("TELEGRAM_ALLOWED_CHAT_ID", "")


class TelegramError(Exception):
    def __init__(self, msg: str, permanent: bool, retry_after: float | None = None):
        super().__init__(msg)
        self.permanent = permanent  # 4xx: retrying won't help
        self.retry_after = retry_after  # 429: Telegram says wait this many seconds


def api(method: str, http_timeout: float = 30, **params) -> dict | list:
    """
    Call a Bot API method with a JSON body. Never logs the URL (it contains the token).
    http_timeout is our socket timeout; `timeout` in params is Telegram's long-poll wait.
    """
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{TOKEN}/{method}",
        data=json.dumps(params).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=http_timeout) as resp:
            body = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read())
        except Exception:
            payload = {}
        # 429 carries parameters.retry_after: honour it instead of guessing.
        retry_after = (payload.get("parameters") or {}).get("retry_after")
        raise TelegramError(f"{method}: HTTP {e.code} {payload.get('description', '')}",
                            permanent=400 <= e.code < 500 and e.code != 429,
                            retry_after=retry_after if e.code == 429 else None)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise TelegramError(f"{method}: {e}", permanent=False)
    if not body.get("ok"):
        code = body.get("error_code")
        retry_after = (body.get("parameters") or {}).get("retry_after")
        raise TelegramError(f"{method}: {body.get('description')}",
                            permanent=code != 429,
                            retry_after=retry_after if code == 429 else None)
    return body["result"]


# ---------- uploads ----------

def _human(n: int) -> str:
    return f"{n / 1024 / 1024:.1f} MB" if n >= 1024 * 1024 else f"{max(1, n // 1024)} KB"


def _safe_name(name: str) -> str:
    """'My report (final).pdf' -> 'My-report-final.pdf': no path tricks, no spaces, no leading dot."""
    base = os.path.basename(name)
    # Replace only what's risky (whitespace, slashes, control and shell-ish chars) and
    # keep everything else, so ಜೊತೆ.pdf survives (its vowel signs aren't \w).
    base = re.sub(r'[\s/\\\x00-\x1f:*?"<>|()\[\]{}$`\'&;]+', "-", base)
    base = re.sub(r"-+\.", ".", base).strip("-.")
    return base[:80] or "file"


def attachment(msg: dict) -> tuple[str, str, str, int] | None:
    """(file_id, filename, mime, size) of a photo/document in the message, or None."""
    if msg.get("photo"):
        p = msg["photo"][-1]                     # sizes are smallest -> largest
        return p["file_id"], f"photo-{msg['message_id']}.jpg", "image/jpeg", p.get("file_size", 0)
    if msg.get("document"):
        d = msg["document"]
        return (d["file_id"], d.get("file_name") or f"file-{msg['message_id']}",
                d.get("mime_type") or "application/octet-stream", d.get("file_size", 0))
    return None


def download(file_id: str, filename: str) -> str:
    """Fetch a file from Telegram into data/uploads/YYYY-MM-DD/. Returns its path."""
    info = api("getFile", file_id=file_id)
    url = f"https://api.telegram.org/file/bot{TOKEN}/{info['file_path']}"   # never log: has token
    day = time.strftime("%Y-%m-%d")
    folder = os.path.join(UPLOADS_DIR, day)
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"{time.strftime('%H%M%S')}-{_safe_name(filename)}")
    try:
        with urllib.request.urlopen(url, timeout=120) as resp, open(path, "wb") as f:
            while chunk := resp.read(1 << 16):
                f.write(chunk)
    except (urllib.error.URLError, OSError) as e:
        raise TelegramError(f"download failed: {type(e).__name__}", permanent=False)
    return path


def describe(path: str, mime: str, size: int) -> str:
    """The line Jothe sees for an attachment."""
    note = "" if mime.startswith(READABLE) else " · you can't open this type yet, say so"
    return f"[Attached: {path} · {mime} · {_human(size)}{note}]"


# ---------- receiver ----------

def load_offset() -> int:
    try:
        with open(OFFSET_FILE) as f:
            return int(f.read().strip())
    except (FileNotFoundError, ValueError):
        return 0


def save_offset(offset: int) -> None:
    with open(OFFSET_FILE, "w") as f:
        f.write(str(offset))


def format_status(conn) -> str:
    """The /status reply: current run, queue and next timer, from the DB only."""
    snap = db.status_snapshot(conn)
    lines = ["Jothe status"]
    if snap["running"]:
        for run in snap["running"]:
            started = (db.to_local(run["started_at"]).strftime("%H:%M")
                       if run["started_at"] else "?")
            lines.append(f"Running: {run['kind']} run {run['batch_id']} · "
                         f"{run['events']} message(s) · started {started} · "
                         f"send /cancel to stop it")
    else:
        lines.append("Running: nothing")
    lines.append(f"Queued: {snap['queued']} message(s)")
    timer = snap["next_timer"]
    if timer:
        when = db.to_local(timer["next_fire_at"]).strftime("%a %d %b %H:%M")
        prompt = " ".join(timer["prompt"].split())[:80]
        lines.append(f"Next timer: #{timer['id']} · {when} · {prompt}")
    else:
        lines.append("Next timer: none")
    today = snap["today"]
    if today["runs"]:
        lines.append(
            f"Today: {today['runs']} run(s) · "
            f"{today['input_tokens'] + today['output_tokens']:,} tokens "
            f"(+{today['cache_read_tokens']:,} cache read) · "
            f"~${today['cost_usd']:.2f} est. · "
            f"median {today['median_duration_ms'] / 1000:.0f}s · "
            f"{today['failures']} failed")
    if snap["outbox_waiting"]:
        lines.append(f"Replies waiting to send: {snap['outbox_waiting']}")
    if snap["approvals_waiting"]:
        lines.append(f"Approvals waiting for your tap: {snap['approvals_waiting']}")
    return "\n".join(lines)


def format_cost(conn, period: str = "day") -> str:
    """The /cost reply: totals by source + priciest runs. Cost is Claude
    Code's estimate (total_cost_usd), not billing truth; cache tokens are
    reported apart from fresh input, or the numbers mislead."""
    summary = db.cost_summary(conn, period)
    label = "Today" if period == "day" else "Last 7 days"
    if not summary["runs"]:
        return f"{label}: no runs recorded yet."
    lines = [f"{label}: {summary['runs']} run(s) · ~${summary['cost_usd']:.2f} est. · "
             f"{summary['failures']} failed",
             f"Tokens: {summary['input_tokens']:,} in · "
             f"{summary['output_tokens']:,} out · "
             f"{summary['cache_read_tokens']:,} cache read · "
             f"{summary['cache_creation_tokens']:,} cache write",
             f"Median run: {summary['median_duration_ms'] / 1000:.0f}s"]
    for source, sub in sorted(summary["by_source"].items(),
                              key=lambda kv: -kv[1]["cost_usd"]):
        lines.append(f"  {source}: {sub['runs']} run(s) · ~${sub['cost_usd']:.2f}")
    lines.append("Most expensive:")
    for run in summary["top"]:
        when = db.to_local(run["finished_at"]).strftime("%a %H:%M")
        lines.append(f"  {when} · {run['source']} · {run['model'] or '?'} · "
                     f"~${run['cost_usd']:.2f} · {run['duration_ms'] / 1000:.0f}s · "
                     f"{run['outcome']}")
    lines.append("(Cost is Claude Code's estimate, not your bill.)")
    return "\n".join(lines)


def handle_cancel(conn, chat_id: str) -> None:
    """ /cancel: flag every run in flight; the worker polls and stops it."""
    batches = db.current_batches(conn)
    if not batches:
        api("sendMessage", chat_id=chat_id, text="Nothing is running right now.")
        return
    fresh = [db.request_cancel(conn, b["batch_id"]) for b in batches]
    text = ("Cancelling the current run…" if any(fresh)
            else "Already cancelling the current run…")
    api("sendMessage", chat_id=chat_id, text=text)


def handle_message(conn, msg: dict, update_id: int | None = None) -> None:
    chat_id = str(msg["chat"]["id"])
    who = msg.get("from", {}).get("username") or msg.get("from", {}).get("first_name", "?")

    if chat_id != ALLOWED_CHAT:
        # Anyone can find a bot by username - never let strangers drive the agent.
        log(f"Ignored message from unauthorized chat {chat_id} ({who}). "
            f"If this is you, set TELEGRAM_ALLOWED_CHAT_ID={chat_id} in .envrc and restart.")
        return

    text = msg.get("text") or msg.get("caption") or ""
    att = attachment(msg)
    if att:
        file_id, filename, mime, size = att
        if size > MAX_DOWNLOAD_BYTES:
            api("sendMessage", chat_id=chat_id, reply_parameters={"message_id": msg["message_id"]},
                text=f"That file is {_human(size)}; Telegram only lets bots download up to 20 MB.")
            return
        try:
            path = download(file_id, filename)
        except TelegramError as e:
            log(f"Upload failed: {e}")
            api("sendMessage", chat_id=chat_id, reply_parameters={"message_id": msg["message_id"]},
                text="I couldn't download that file. Please send it again.")
            return
        size = size or os.path.getsize(path)
        log(f"Saved upload {os.path.relpath(path, UPLOADS_DIR)} ({mime}, {_human(size)})")
        text = (text or "(sent a file without a message)") + "\n\n" + describe(path, mime, size)
    if not text:
        api("sendMessage", chat_id=chat_id, text="I can read text, photos and files for now.")
        return
    # Harness commands: answered here, never queued for Claude. "/cancel@bot"
    # is how Telegram writes a command tapped in a group; accept both forms.
    command = text.strip().split(maxsplit=1)[0].split("@")[0].lower() \
        if text.strip().startswith("/") else ""
    if command == "/start":
        api("sendMessage", chat_id=chat_id,
            text="Jothe is here. Send me anything. "
                 "(/status shows what's running, /cost what it cost, "
                 "/cancel stops it.)")
        return
    if command == "/status":
        api("sendMessage", chat_id=chat_id, text=format_status(conn))
        return
    if command == "/cost":
        period = "week" if text.strip().lower().endswith("week") else "day"
        api("sendMessage", chat_id=chat_id, text=format_cost(conn, period))
        return
    if command == "/cancel":
        handle_cancel(conn, chat_id)
        return
    if command == "/dream":
        event_id = dream.enqueue_dream(conn, source=SOURCE,  # summary comes back here
                                       telegram_update_id=update_id)
        if event_id is None:
            log(f"Ignored redelivered update {update_id} (/dream already queued)")
            return
        api("sendMessage", chat_id=chat_id, text=f"Dreaming queued (event #{event_id}).")
        return

    event_id = db.enqueue(conn, text, source=SOURCE,
                          meta={"chat_id": chat_id, "message_id": msg["message_id"]},
                          telegram_update_id=update_id)
    if event_id is None:
        # Crash after enqueue but before the offset was saved: Telegram sent
        # this update again, and it is already queued. Do not queue it twice.
        log(f"Ignored redelivered update {update_id} (already queued)")
        return
    log(f"Received from {who}: {text[:60]!r} -> event #{event_id}")


def receiver(stop: threading.Event) -> None:
    conn = db.connect()  # own connection: sqlite connections can't be shared across threads
    offset = load_offset()
    while not stop.is_set():
        try:
            # Long poll: Telegram holds the request open until a message arrives
            # (or LONG_POLL_SECS pass), so this is near-instant without hammering the API.
            updates = api("getUpdates", http_timeout=LONG_POLL_SECS + 10, offset=offset,
                          timeout=LONG_POLL_SECS, allowed_updates=["message", "callback_query"])
        except TelegramError as e:
            log(f"Receive error: {e}")
            if e.permanent and "Unauthorized" in str(e):
                log("Bot token rejected. Check TELEGRAM_BOT_TOKEN.")
                stop.set()
                return
            stop.wait(5)
            continue

        for upd in updates:
            if db.telegram_update_seen(conn, upd["update_id"]):
                # Already handled before a crash that lost the offset: the
                # event (if any) is queued, so handling it again would
                # duplicate the message / dream / button tap.
                log(f"Ignored redelivered update {upd['update_id']}")
            else:
                try:
                    if "message" in upd:
                        handle_message(conn, upd["message"], upd["update_id"])
                    elif "callback_query" in upd:
                        handle_button(conn, upd["callback_query"])
                except Exception as e:
                    log(f"Failed to handle update {upd['update_id']}: {e}")
                # Queued messages recorded themselves transactionally; this
                # covers commands/buttons (and a poison update we gave up on,
                # matching the offset advancing past it below).
                db.record_telegram_update(conn, upd["update_id"])
            # Confirm the update (Telegram won't resend it) only after it's in the DB.
            offset = upd["update_id"] + 1
            save_offset(offset)


# ---------- sender ----------

def split_text(text: str, limit: int = MAX_MESSAGE_CHARS) -> list[str]:
    """Split on paragraph/line boundaries where possible, hard-cut otherwise."""
    chunks = []
    while len(text) > limit:
        cut = text.rfind("\n\n", 0, limit)
        if cut <= 0:
            cut = text.rfind("\n", 0, limit)
        if cut <= 0:
            cut = limit
        chunks.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    if text:
        chunks.append(text)
    return chunks


def reply_target(conn, batch_id: str | None) -> tuple[str, int | None]:
    """Reply to the last telegram message in the run; fall back to the allowed chat."""
    if batch_id:
        for e in reversed(db.events_for_batch(conn, batch_id)):
            meta = json.loads(e["meta"]) if e["meta"] else {}
            if e["source"] == SOURCE and "chat_id" in meta:   # timer events have no chat_id
                return meta["chat_id"], meta.get("message_id")
    return ALLOWED_CHAT, None


def send_reply(conn, row) -> None:
    chat_id, reply_to = reply_target(conn, row["batch_id"])
    chunks = split_text(row["text"])
    # Resume after the chunks that already arrived on an earlier attempt:
    # resending them would duplicate half the reply in the person's chat.
    # split_text is deterministic, so chunk i is the same chunk every time.
    for i, chunk in enumerate(chunks):
        if i < row["chunks_sent"]:
            continue
        params = {"chat_id": chat_id, "text": chunk}
        if reply_to and i == 0:
            params["reply_parameters"] = {"message_id": reply_to,
                                          "allow_sending_without_reply": True}
        if row["approval_id"] and i == len(chunks) - 1:
            params["reply_markup"] = buttons(row["approval_id"])
        api("sendMessage", **params)
        # Record progress before the next chunk: a failure or crash from
        # here on resumes at i + 1, never back at the start.
        db.record_outbox_chunk(conn, row["id"], i + 1)


# ---------- approvals ----------

def buttons(approval_id: int) -> dict:
    """callback_data comes back to us when tapped: "approve:<id>" / "deny:<id>"."""
    return {"inline_keyboard": [[
        {"text": "✅ Approve", "callback_data": f"approve:{approval_id}"},
        {"text": "❌ Deny", "callback_data": f"deny:{approval_id}"}]]}


def handle_button(conn, cq: dict) -> None:
    """A tap on [Approve]/[Deny]. Only from YOUR chat; the first answer wins."""
    msg = cq.get("message") or {}
    chat_id = str(msg.get("chat", {}).get("id", ""))
    action, _, raw_id = (cq.get("data") or "").partition(":")
    if chat_id != ALLOWED_CHAT or action not in ("approve", "deny") or not raw_id.isdigit():
        api("answerCallbackQuery", callback_query_id=cq["id"], text="Not allowed.")
        log(f"Ignored button from chat {chat_id}")
        return
    approval_id = int(raw_id)
    if db.decide(conn, approval_id, "allowed" if action == "approve" else "denied"):
        result = "✅ Approved" if action == "approve" else "❌ Denied"
        log(f"Approval #{approval_id}: {result}")
    else:
        result = f"Already {db.approval_status(conn, approval_id) or 'gone'}"
    api("answerCallbackQuery", callback_query_id=cq["id"], text=result)
    try:  # swap the buttons for the outcome, so old prompts can't be tapped again
        api("editMessageText", chat_id=chat_id, message_id=msg["message_id"],
            text=f"{msg.get('text', '')}\n\n{result}")
    except TelegramError as e:
        log(f"Could not update approval message: {e}")


def ack(busy: list, acked: set[int]) -> None:
    """
    React 👀 to each message the worker has picked up (batched or steered).
    `acked` remembers which we've done; it only holds ids still processing, so it stays small.
    After a restart we may react again to a still-running message - harmless, same reaction.
    """
    for e in busy:
        meta = json.loads(e["meta"]) if e["meta"] else {}
        if e["id"] in acked or "message_id" not in meta:  # timer events: nothing to react to
            continue
        try:
            api("setMessageReaction", chat_id=meta["chat_id"], message_id=meta["message_id"],
                reaction=[{"type": "emoji", "emoji": ACK_EMOJI}])
        except TelegramError as err:
            if not err.permanent:
                continue  # network hiccup: try again next tick
            log(f"Could not react to event #{e['id']}: {err}")  # e.g. message deleted: give up
        acked.add(e["id"])
    acked.intersection_update(e["id"] for e in busy)


def sender(stop: threading.Event) -> None:
    conn = db.connect()
    last_typing = 0.0
    acked: set[int] = set()
    while not stop.is_set():
        busy = db.processing_events(conn, SOURCE)
        ack(busy, acked)

        for row in db.pending_outbox(conn, SOURCE):
            try:
                send_reply(conn, row)
                db.mark_sent(conn, row["id"])
                log(f"Sent outbox #{row['id']} (run {row['batch_id']})")
            except TelegramError as e:
                # Back off instead of hammering every second; a 429's
                # retry_after wins when Telegram asks for longer. Permanent
                # errors (and the attempt cap) give up for good.
                status = db.fail_outbox(conn, row["id"], str(e), permanent=e.permanent,
                                        retry_after=e.retry_after)
                log(f"Outbox #{row['id']} send error -> {status}: {e}")
                break  # keep order: don't send newer replies before this one

        # "typing..." while the worker is busy with one of our messages.
        if busy and time.monotonic() - last_typing > TYPING_EVERY_SECS:
            try:
                api("sendChatAction", chat_id=ALLOWED_CHAT, action="typing")
            except TelegramError:
                pass
            last_typing = time.monotonic()

        stop.wait(SEND_POLL_SECS)


# ---------- main ----------

def main() -> int:
    if not TOKEN:
        sys.exit("TELEGRAM_BOT_TOKEN is not set (add it to .envrc). See README: Telegram.")
    if not ALLOWED_CHAT:
        log("TELEGRAM_ALLOWED_CHAT_ID is not set: every message will be ignored. "
            "Send your bot a message; its chat id will be printed here.")

    me = api("getMe")
    log(f"Connected as @{me['username']}")
    db.connect()  # create tables / run migrations once up front

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    rx = threading.Thread(target=receiver, args=(stop,), daemon=True)
    rx.start()
    try:
        sender(stop)  # sender runs in the main thread
    except KeyboardInterrupt:
        stop.set()
    log("Telegram bridge stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())

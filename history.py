"""
Conversation log: data/history/YYYY-MM-DD.md (local date), one section per run.

This is recall, not memory: the agent can Grep it ("like I said last week...") but
can't edit it (see memory.disallowed_tools). Only messages are logged, no tool calls.
Secret values are replaced with *** before anything is written.

    ## 14:10 · telegram · run 1d29ca96
    **person:** I moved to Mysore last week
    **jothe:** Congrats on the move!
"""

from __future__ import annotations

import os
import re
from datetime import datetime

from memory import HISTORY_DIR

SECRET_ENV = re.compile(r"TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|_KEY$", re.I)
SECRET_PATTERNS = [
    re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}"),                   # Anthropic keys / OAuth tokens
    re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{30,}\b"),             # Telegram bot tokens
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"),              # GitHub tokens
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),               # AWS access key ids
    re.compile(r"(?i)\b(password|passwd|pwd|otp|pin)\s*[:=]\s*\S+"),   # password: hunter2
]


def mask(text: str) -> str:
    # Our own secrets from the environment (.envrc), wherever they show up.
    for key, value in os.environ.items():
        if SECRET_ENV.search(key) and len(value) >= 8:
            text = text.replace(value, "***")
    for pat in SECRET_PATTERNS:
        text = pat.sub(lambda m: (m.group(1) + ": ***") if m.lastindex else "***", text)
    return text


def log(messages: list[str], reply: str, source: str, batch_id: str | None,
        kind: str = "chat") -> str:
    """Append one run to today's file. Returns the file path."""
    os.makedirs(HISTORY_DIR, exist_ok=True)
    now = datetime.now()
    path = os.path.join(HISTORY_DIR, now.strftime("%Y-%m-%d") + ".md")
    who = "person" if kind == "chat" else kind      # timers are not the person
    lines = [f"## {now.strftime('%H:%M')} · {source} · run {batch_id or '-'}"]
    lines += [f"**{who}:** {mask(m)}" for m in messages]
    lines.append(f"**jothe:** {mask(reply)}")
    new_file = not os.path.exists(path)
    with open(path, "a") as f:
        if new_file:
            f.write(f"# {now.strftime('%A %d %B %Y')}\n\n")
        f.write("\n".join(lines) + "\n\n")
    return path

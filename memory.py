"""
Jothe's long-term memory: plain markdown files Claude Code reads and edits with its
normal tools. The harness never stores, embeds or retrieves anything itself. Its jobs:
create the files, load them, check their size, enforce the index, and version them.

    always in context        ┌─ data/memory/instructions.md   standing orders (≤ 2000 chars)
    (every run)              └─ data/memory/index.md          1 line per node (≤ 3000 chars)
                                     │ points to
    read only when needed    ── data/memory/nodes/<slug>.md   the details

    searched with grep       ── data/history/YYYY-MM-DD.md    every exchange (read-only)

    short-term               ── Claude session resumed if idle < 60 min (jothe_core)
                             ── last N exchanges as text in a new session

How to keep memory (what to save, formats, the index rule) is in the agent's
CLAUDE.md (data/agent-home/.claude/CLAUDE.md), which Claude Code loads itself.

data/memory/ is its own git repo: commit.py commits it hourly with an agent-written
message, so every memory change can be seen and undone. data/history/ is one too
(plain hourly commits), so backup.py can push both.

Stdlib only, and no jothe_core import (jothe_core imports this).
"""

from __future__ import annotations

import os
import re
import subprocess
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MEMORY_DIR = os.path.join(BASE_DIR, "data", "memory")
NODES_DIR = os.path.join(MEMORY_DIR, "nodes")
INSTRUCTIONS = os.path.join(MEMORY_DIR, "instructions.md")
INDEX = os.path.join(MEMORY_DIR, "index.md")
HISTORY_DIR = os.path.join(BASE_DIR, "data", "history")
UPLOADS_DIR = os.path.join(BASE_DIR, "data", "uploads")     # files sent on Telegram (read-only)
AGENT_CLAUDE_MD = os.path.join(BASE_DIR, "data", "agent-home", ".claude", "CLAUDE.md")
AGENT_SETTINGS = os.path.join(BASE_DIR, "data", "agent-home", ".claude", "settings.json")  # allow/ask/deny

# Both files are loaded into every run, so every character costs on every run.
LIMITS = {"instructions.md": 2000, "index.md": 3000}   # characters (~4 per token)

INSTRUCTIONS_HEADER = "# Standing orders\n\n"
INDEX_HEADER = "# Memory index\n\n"
LINK_RE = re.compile(r"\(nodes/([^)/]+)\.md\)")   # any name os.listdir can return, not just [A-Za-z0-9_-]


def _log(msg: str) -> None:
    print(f"[jothe] {msg}", file=sys.stderr, flush=True)


def _read(path: str) -> str:
    try:
        with open(path) as f:
            return f.read()
    except FileNotFoundError:
        return ""


def ensure() -> None:
    """Create the layout the first time: folders, the two files with a heading, a git repo."""
    os.makedirs(NODES_DIR, exist_ok=True)
    os.makedirs(HISTORY_DIR, exist_ok=True)
    for path, header in ((INSTRUCTIONS, INSTRUCTIONS_HEADER), (INDEX, INDEX_HEADER)):
        if not os.path.exists(path):
            with open(path, "w") as f:
                f.write(header)
    if not os.path.isdir(os.path.join(MEMORY_DIR, ".git")):
        git("init", "-q")
        git("add", "-A")
        git("commit", "-q", "-m", "Start memory")
        _log(f"Memory: created git repo in {MEMORY_DIR}")


# ---------- loading ----------

def system_prompt() -> str:
    """Appended to every run's system prompt: the two always-loaded files."""
    ensure()
    return (f"# Your memory\n\n"
            f"Memory folder: {MEMORY_DIR}\n"
            f"History folder (read-only): {HISTORY_DIR}\n"
            f"Uploads folder (read-only, files the person sent): {UPLOADS_DIR}\n\n"
            f"## instructions.md (standing orders)\n\n{_read(INSTRUCTIONS).strip()}\n\n"
            f"## index.md\n\n{_read(INDEX).strip()}\n")


def allowed_tools() -> list[str]:
    """
    Permission rules for -p mode (it can't ask). `//` = absolute path.
    Memory: read + write. History and uploads: read only.
    """
    mem, hist, up = ("/" + d + "/**" for d in (MEMORY_DIR, HISTORY_DIR, UPLOADS_DIR))
    return [f"Read({mem})", f"Edit({mem})", f"Write({mem})", f"Read({hist})", f"Read({up})"]


def disallowed_tools() -> list[str]:
    """Deny always wins over allow: history, uploads and the agent's own rules are not editable."""
    paths = ["/" + HISTORY_DIR + "/**", "/" + UPLOADS_DIR + "/**", "/" + AGENT_CLAUDE_MD,
             "/" + AGENT_SETTINGS]
    return [f"{tool}({p})" for p in paths for tool in ("Edit", "Write")]


# ---------- checks ----------

def oversized() -> list[str]:
    """['index.md is 4210 characters, the limit is 3000', ...]"""
    problems = []
    for name, limit in LIMITS.items():
        size = len(_read(os.path.join(MEMORY_DIR, name)))
        if size > limit:
            problems.append(f"{name} is {size} characters, the limit is {limit}")
    return problems


def _description(slug: str) -> str:
    """The node's frontmatter `description:`, used when we have to list it ourselves."""
    m = re.search(r"^description:\s*(.+)$", _read(os.path.join(NODES_DIR, slug + ".md")), re.M)
    return m.group(1).strip() if m else "(no description: fix this node's frontmatter)"


def check() -> tuple[list[str], list[str]]:
    """
    Enforce "every node is in index.md":
      - node file not in the index -> append its line (using its description)
      - index line pointing at a missing file -> report only (deleting lines is too eager)
    Returns (added, dangling).
    """
    ensure()
    nodes = {f[:-3] for f in os.listdir(NODES_DIR) if f.endswith(".md")}
    index = _read(INDEX)
    listed = set(LINK_RE.findall(index))

    added = sorted(nodes - listed)
    if added:
        with open(INDEX, "a") as f:
            if not index.endswith("\n"):
                f.write("\n")
            for slug in added:
                f.write(f"- [{slug}](nodes/{slug}.md) — {_description(slug)}\n")
        _log(f"Memory: added unlisted node(s) to index.md: {', '.join(added)}")

    dangling = sorted(listed - nodes)
    if dangling:
        _log(f"Memory: index.md lists missing node(s): {', '.join(dangling)}")
    for p in oversized():
        _log(f"Memory: {p}")
    return added, dangling


# ---------- version history ----------

def git(*args: str, repo: str = MEMORY_DIR) -> str:
    r = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr.strip()}")
    return r.stdout


def pending_diff() -> str:
    """Everything changed since the last commit (new files included), or '' if nothing."""
    git("add", "-A")
    return git("diff", "--cached", "--stat", "--patch")


if __name__ == "__main__":
    # python3 memory.py  -> check the rules and show what's loaded every run
    added, dangling = check()
    print(system_prompt())
    sys.exit(1 if dangling or oversized() else 0)

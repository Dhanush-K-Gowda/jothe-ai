"""
Jothe core: install Claude Code if missing and run prompts as an isolated agent
with one global, auto-resuming conversation.

Used by run_claude.py (direct CLI) and worker.py (queue worker).

Session rules:
    - Same model AND same folder AND last message < 60 min ago  -> resume that session.
    - Otherwise -> new session, seeded with the last N prompt/reply pairs
      (text only, no tool calls) as lightweight context.
"""

from __future__ import annotations  # allows `str | None` on Python 3.7+

import json
import os
import platform
import queue
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

import memory
from runner import RemoteClaude

INSTALL_URL = "https://claude.ai/install.sh"
# The native installer puts the binary here; it may not be on PATH yet
# in the current process right after installing.
FALLBACK_PATHS = [
    os.path.expanduser("~/.local/bin/claude"),
    os.path.expanduser("~/.claude/local/claude"),
]

# Everything lives next to this file, no matter where it's run from.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
AGENT_HOME = os.path.join(DATA_DIR, "agent-home")
# Files shared by several processes (SQLite DB, telegram offset). Docker puts them on a
# named volume instead of a Mac folder: SQLite's WAL locking needs a real local disk.
STATE_DIR = os.environ.get("JOTHE_STATE_DIR") or DATA_DIR
STATE_FILE = os.path.join(DATA_DIR, "session.json")    # current session pointer
HISTORY_FILE = os.path.join(DATA_DIR, "history.jsonl")  # text-only chat log

ENV_FILE = os.path.join(BASE_DIR, ".envrc")


def load_env_file(path: str = ENV_FILE) -> None:
    """
    Load `export KEY=value` lines from .envrc into os.environ, so the worker works
    even in a terminal where nobody ran `source .envrc`. Variables already set in
    the environment win (explicit beats file).
    """
    try:
        with open(path) as f:
            lines = f.readlines()
    except FileNotFoundError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        key, sep, value = line.partition("=")
        if not sep:
            continue
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key.strip(), value)


load_env_file()

DEFAULT_MODEL = "sonnet"
RESUME_WINDOW_SECS = 60 * 60   # resume if last message was within this window
CONTEXT_PAIRS = 10             # prompt/reply pairs carried into a new session
MAX_REPLY_CHARS = 1500         # trim long replies in carried context

# A run must not be able to block the one worker forever. Both limits are well
# past the 10-minute approval wait, so waiting for a tap is never a "hang".
# Override in .envrc: JOTHE_RUN_TIMEOUT_SECS / JOTHE_TASK_TIMEOUT_SECS.
DEFAULT_RUN_TIMEOUT_SECS = 30 * 60    # chat and timer turns
DEFAULT_TASK_TIMEOUT_SECS = 60 * 60   # one-off jobs: dreaming, commit messages


def _env_seconds(name: str, default: float) -> float:
    """A positive number of seconds from the environment, or the default."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        value = 0
    if value <= 0:
        log(f"Ignoring {name}={raw!r}: want a positive number of seconds")
        return default
    return value


def run_timeout_secs() -> float:
    return _env_seconds("JOTHE_RUN_TIMEOUT_SECS", DEFAULT_RUN_TIMEOUT_SECS)


def task_timeout_secs() -> float:
    return _env_seconds("JOTHE_TASK_TIMEOUT_SECS", DEFAULT_TASK_TIMEOUT_SECS)


def agent_env(home: str) -> dict:
    """
    Environment for every claude run: the isolated HOME, and Claude Code's own
    auto-memory OFF, so data/memory is the only memory system (no second one
    quietly growing under agent-home/.claude/projects/*/memory).
    """
    # MCP_TOOL_TIMEOUT (ms): the approve tool waits up to 10 min for a tap, so give it 15.
    return {**os.environ, "HOME": home, "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
            "MCP_TOOL_TIMEOUT": str(15 * 60 * 1000)}


def log(msg: str) -> None:
    # Log to stderr so stdout stays clean for Claude's answer.
    print(f"[jothe] {msg}", file=sys.stderr, flush=True)


# ---------- install ----------

def check_platform() -> None:
    system = platform.system()
    if system not in ("Darwin", "Linux"):
        sys.exit(f"Unsupported OS: {system}. Only macOS and Linux are supported.")


def find_claude() -> str | None:
    path = shutil.which("claude")
    if path:
        return path
    for candidate in FALLBACK_PATHS:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def install_claude() -> None:
    log(f"Claude Code not found. Downloading installer from {INSTALL_URL} ...")
    with tempfile.TemporaryDirectory() as tmp:
        script_path = os.path.join(tmp, "install.sh")
        try:
            with urllib.request.urlopen(INSTALL_URL, timeout=60) as resp:
                data = resp.read()
        except Exception as e:
            sys.exit(f"Failed to download installer: {e}")
        with open(script_path, "wb") as f:
            f.write(data)

        log("Running installer ...")
        result = subprocess.run(["bash", script_path])
        if result.returncode != 0:
            sys.exit(f"Installer failed with exit code {result.returncode}")


_claude_path: str | None = None


def ensure_claude() -> str:
    """Find (or install) claude once per process."""
    global _claude_path
    if _claude_path:
        return _claude_path

    check_platform()
    path = find_claude()
    if path:
        log(f"Found Claude Code at {path}")
    else:
        install_claude()
        path = find_claude()
        if not path:
            sys.exit(
                "Install finished but 'claude' was not found. "
                "Add ~/.local/bin to your PATH and try again."
            )
        log(f"Installed Claude Code at {path}")

    if not (os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or os.environ.get("ANTHROPIC_API_KEY")):
        log("Warning: neither CLAUDE_CODE_OAUTH_TOKEN nor ANTHROPIC_API_KEY is set. "
            "With a fresh HOME the agent can't see your normal login. "
            "Run `claude setup-token` and export CLAUDE_CODE_OAUTH_TOKEN.")

    _claude_path = path
    return path


# ---------- session state ----------

def load_state() -> dict | None:
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def save_state(session_id: str, model: str, cwd: str) -> None:
    with open(STATE_FILE, "w") as f:
        json.dump({"session_id": session_id, "model": model, "cwd": cwd,
                   "last_used": time.time()}, f, indent=2)


def append_history(session_id: str, model: str, prompt: str, reply: str) -> None:
    with open(HISTORY_FILE, "a") as f:
        f.write(json.dumps({"ts": time.time(), "session_id": session_id, "model": model,
                            "prompt": prompt, "reply": reply}) + "\n")


def recent_history(n: int) -> list[dict]:
    try:
        with open(HISTORY_FILE) as f:
            lines = f.readlines()
    except FileNotFoundError:
        return []
    out = []
    for line in lines[-n:]:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def build_context() -> str | None:
    """Lightweight context for a new session: prompts + replies only, no tool calls."""
    pairs = recent_history(CONTEXT_PAIRS)
    if not pairs:
        return None
    parts = ["Earlier conversation with this user (text only, for context). "
             "Continue naturally; don't mention this note unless asked.\n"]
    for p in pairs:
        reply = p["reply"]
        if len(reply) > MAX_REPLY_CHARS:
            reply = reply[:MAX_REPLY_CHARS] + " …[trimmed]"
        parts.append(f"User: {p['prompt']}\nAssistant: {reply}\n")
    return "\n".join(parts)


def pick_session(model: str, cwd: str, force_new: bool) -> str | None:
    """Return a session_id to resume, or None to start a new session."""
    if force_new:
        log("New session (--new)")
        return None
    state = load_state()
    if not state:
        log("New session (no previous session)")
        return None
    age = time.time() - state.get("last_used", 0)
    if state.get("model") != model:
        log(f"New session (model changed: {state.get('model')} -> {model})")
        return None
    if state.get("cwd") != cwd:
        # Claude stores sessions per folder, so --resume can't find it from here.
        log("New session (different folder than last session)")
        return None
    if age > RESUME_WINDOW_SECS:
        log(f"New session (last message {int(age // 60)} min ago)")
        return None
    log(f"Resuming session {state['session_id']} (last message {int(age // 60)} min ago)")
    return state["session_id"]



# ---------- observability: what a run cost ----------
# Claude Code's result events already carry usage, total_cost_usd,
# duration_ms and num_turns; until now jothe kept only the reply text and
# threw the rest away. Every run path now returns a "usage" dict (summed
# across steering results and resume retries) and the caller stores it in
# db.runs. cost_usd is Claude Code's own estimate, not billing truth.

def _empty_usage() -> dict:
    return {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0,
            "cache_creation_tokens": 0, "cost_usd": 0.0, "duration_ms": 0,
            "num_turns": 0, "tool_calls": []}


def _int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _float(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def usage_of(result_event: dict | None) -> dict:
    """Token/cost numbers from one Claude Code result event (json or stream)."""
    usage = _empty_usage()
    if not isinstance(result_event, dict):
        return usage
    raw = result_event.get("usage") or {}
    usage["input_tokens"] = _int(raw.get("input_tokens"))
    usage["output_tokens"] = _int(raw.get("output_tokens"))
    usage["cache_read_tokens"] = _int(raw.get("cache_read_input_tokens"))
    usage["cache_creation_tokens"] = _int(raw.get("cache_creation_input_tokens"))
    usage["cost_usd"] = _float(result_event.get("total_cost_usd"))
    if not raw and isinstance(result_event.get("modelUsage"), dict):
        # Older/partial payloads: per-model numbers are all there is.
        for model_usage in result_event["modelUsage"].values():
            if not isinstance(model_usage, dict):
                continue
            usage["input_tokens"] += _int(model_usage.get("inputTokens"))
            usage["output_tokens"] += _int(model_usage.get("outputTokens"))
            usage["cache_read_tokens"] += _int(model_usage.get("cacheReadInputTokens"))
            usage["cache_creation_tokens"] += _int(model_usage.get("cacheCreationInputTokens"))
            usage["cost_usd"] += _float(model_usage.get("costUSD"))
    usage["duration_ms"] = _int(result_event.get("duration_ms"))
    usage["num_turns"] = _int(result_event.get("num_turns"))
    return usage


def add_usage(total: dict, extra: dict | None) -> dict:
    """Sum one usage dict into another (steering results, resume retries)."""
    if not extra:
        return total
    for key in ("input_tokens", "output_tokens", "cache_read_tokens",
                "cache_creation_tokens", "duration_ms", "num_turns"):
        total[key] += _int(extra.get(key))
    total["cost_usd"] += _float(extra.get("cost_usd"))
    total["tool_calls"].extend(extra.get("tool_calls") or [])
    return total


# ---------- run ----------

def _run_once(claude: str, prompt: str, model: str, extra: list[str], env: dict,
              resume_id: str | None) -> tuple[int, dict | None, str]:
    cmd = [claude, "-p", prompt, "--model", model, "--output-format", "json"]
    if resume_id:
        cmd += ["--resume", resume_id]
    else:
        context = build_context()
        if context:
            log(f"Seeding new session with last {len(recent_history(CONTEXT_PAIRS))} exchanges")
            cmd += ["--append-system-prompt", context]
    cmd += extra

    # List form (no shell=True) so the prompt is never interpreted by a shell.
    # stdin=DEVNULL: otherwise claude waits ~3s for piped stdin that never comes.
    # timeout: subprocess.run kills claude and raises TimeoutExpired (ask handles it).
    proc = subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, text=True,
                          timeout=run_timeout_secs())
    try:
        return proc.returncode, json.loads(proc.stdout), proc.stdout
    except json.JSONDecodeError:
        return proc.returncode, None, proc.stdout


def ask(prompt: str, model: str = DEFAULT_MODEL, extra: list[str] | None = None,
        force_new: bool = False, home: str = AGENT_HOME,
        json_schema: dict | None = None, record_history: bool = True) -> dict:
    """
    Send one prompt to the agent. Returns:
        {"ok": bool, "reply": str, "session_id": str | None, "error": str | None,
         "structured": dict | None}   # structured is set when json_schema is given

    record_history=False lets the caller write history itself (batching writes
    one entry per event instead of one for the combined prompt).
    """
    claude = ensure_claude()
    extra = list(extra or [])
    if json_schema:
        extra += ["--json-schema", json.dumps(json_schema)]

    os.makedirs(DATA_DIR, exist_ok=True)
    home = os.path.abspath(home)
    os.makedirs(home, exist_ok=True)

    # Same as: HOME=<agent-home> claude -p "..."
    # Claude reads ~/.claude from $HOME, so the agent gets its own isolated user config.
    # cwd is left alone, so it still works on the directory you ran it from.
    env = agent_env(home)
    cwd = os.getcwd()

    resume_id = pick_session(model, cwd, force_new)
    usage = _empty_usage()
    started = time.monotonic()
    try:
        code, result, raw = _run_once(claude, prompt, model, extra, env, resume_id)
        add_usage(usage, usage_of(result))

        failed_text = raw if not result else (result.get("result") or "")
        if (resume_id and (code != 0 or not result or result.get("is_error"))
                and not is_permanent_error(failed_text)):
            # e.g. session file was deleted; fall back to a fresh, context-seeded session.
            # Not for auth/billing: a fresh session fails identically, just slower.
            log("Resume failed, starting a new session instead")
            code, result, raw = _run_once(claude, prompt, model, extra, env, None)
            add_usage(usage, usage_of(result))
    except subprocess.TimeoutExpired:
        # Stopped on purpose: do not retry as a fresh session and hang again.
        usage["duration_ms"] = usage["duration_ms"] or int((time.monotonic() - started) * 1000)
        return {"ok": False, "reply": "", "session_id": None, "structured": None,
                "failure_kind": "timeout", "usage": usage,
                "error": f"claude run timed out after {run_timeout_secs():g}s and was stopped"}
    if not usage["duration_ms"]:
        usage["duration_ms"] = int((time.monotonic() - started) * 1000)

    if not result:
        # Not JSON (auth error etc.) - pass on whatever claude printed.
        return {"ok": False, "reply": "", "session_id": None, "structured": None,
                "usage": usage,
                "error": raw.strip() or f"claude exited with code {code}"}

    reply = result.get("result", "")
    if code != 0 or result.get("is_error"):
        return {"ok": False, "reply": reply, "session_id": result.get("session_id"),
                "structured": None, "usage": usage,
                "error": reply or f"claude exited with code {code}"}

    session_id = result.get("session_id")
    if session_id:
        save_state(session_id, model, cwd)
        if record_history:
            append_history(session_id, model, prompt, reply)
    return {"ok": True, "reply": reply, "session_id": session_id, "error": None,
            "usage": usage, "structured": result.get("structured_output")}


# Errors retrying cannot fix: bad/expired auth, no credit, a model that does
# not exist. Retrying those just burns attempts (an opus dream included) and
# delays telling the person, so callers fail the run at once and notify.
# Deliberately phrases, not bare status codes: a 403 from a proxy and a 429
# rate limit are transient, and backoff (db.fail) handles those.
_PERMANENT_ERRORS = (
    "invalid api key", "authentication_error", "authentication failed",
    "oauth token has expired", "please run /login", "not logged in",
    "credit balance is too low", "billing", "usage limit reached",
    "invalid model", "model not found", "unknown model",
    "permission_error",
)


def is_permanent_error(error: str | None) -> bool:
    """True when the same run would fail the same way however often it retries."""
    text = (error or "").lower()
    return any(phrase in text for phrase in _PERMANENT_ERRORS)


# ---------- streaming turn: batch + steering ----------

POLL_SECS = 1.0  # how often to check for new messages while a turn is running
MCP_SERVER = os.path.join(BASE_DIR, "mcp_server.py")


# Runner mode: the worker serves MCP over HTTP (mcp_server.serve_http) and claude, in the
# runner, connects to it. In Docker: bind 0.0.0.0:8765, URL http://worker:8765/mcp.
MCP_BIND = os.environ.get("JOTHE_MCP_BIND", "127.0.0.1:8765")
MCP_URL = os.environ.get("JOTHE_MCP_URL", "http://127.0.0.1:8765/mcp")
MCP_TOKEN = secrets.token_urlsafe(32)   # new each worker start; only sent inside --mcp-config


def mcp_args(batch_id: str | None) -> list[str]:
    """
    Give claude Jothe's own tools (timers, send_message, ...).
      local:  claude starts mcp_server.py itself (stdio); JOTHE_BATCH_ID says which run.
      runner: claude calls the worker's HTTP server; the batch id rides in a header.
    --allowedTools pre-approves every tool of that server, plus reading/writing
    data/memory/. Everything else follows agent-home/.claude/settings.json:
        allow -> runs     deny -> refused     ask, or on no list -> the approve tool
        asks the person on Telegram ([Approve] [Deny]) and claude waits for the answer.
    approve itself is hidden from the model (disallowed), so only Claude Code calls it.
    """
    if use_runner():
        server = {"type": "http", "url": MCP_URL,
                  "headers": {"Authorization": f"Bearer {MCP_TOKEN}",
                              "X-Jothe-Batch": batch_id or ""}}
    else:
        server = {"command": sys.executable, "args": [MCP_SERVER],
                  "env": {"JOTHE_BATCH_ID": batch_id or ""}}
    return ["--mcp-config", json.dumps({"mcpServers": {"jothe": server}}),
            "--permission-prompt-tool", "mcp__jothe__approve",
            "--allowedTools", "mcp__jothe", *memory.allowed_tools(),
            "--disallowedTools", "mcp__jothe__approve", *memory.disallowed_tools()]


def build_prompt(messages: list[str]) -> str:
    """Batch: several messages that piled up before the run become ONE request."""
    if len(messages) == 1:
        return messages[0]
    lines = "\n".join(f"- {m}" for m in messages)
    return f"The user sent several messages. Answer them together:\n{lines}"


def _user_msg(text: str) -> str:
    """One line of stream-json input = one user message."""
    return json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n"


def use_runner() -> bool:
    """JOTHE_RUNNER_SOCKET set -> claude runs in the runner (runner.py), not here."""
    return bool(os.environ.get("JOTHE_RUNNER_SOCKET"))


def claude_bin() -> str:
    """claude's path here, or a placeholder when the runner runs it (it picks the binary)."""
    return "claude" if use_runner() else ensure_claude()


def spawn(cmd: list[str], env: dict):
    """
    Start claude here (Popen) or in the runner (RemoteClaude): same interface either way.
    With the runner, `env` is ignored: the runner sets HOME and the login itself.
    """
    if use_runner():
        return RemoteClaude(cmd[1:])
    # Its own session, so _stop_proc can signal claude and anything it spawned.
    return subprocess.Popen(cmd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, bufsize=1,
                            start_new_session=True)


def _pump(stream, q: queue.Queue) -> None:
    """Reader thread: push each stdout line onto a queue, then None at EOF."""
    for line in stream:
        q.put(line)
    q.put(None)


STOP_GRACE_SECS = 5.0  # terminate, wait this long, then kill; never wait forever


def _stop_proc(proc) -> int | None:
    """
    Stop a claude process (local Popen or RemoteClaude) and reap it, bounded.
    Returns its exit code, or None if it still would not die: the worker must
    move on either way, or one stuck run blocks chat, timers and dreams.
    """
    try:
        proc.stdin.close()
    except Exception:
        pass
    for name, sig in (("terminate", signal.SIGTERM), ("kill", signal.SIGKILL)):
        stop = getattr(proc, name, None)
        if stop is None:
            continue
        try:
            if isinstance(proc, subprocess.Popen):
                os.killpg(proc.pid, sig)  # claude plus anything it spawned
            else:
                stop()  # RemoteClaude: hang up, the runner kills its side
        except (ProcessLookupError, PermissionError, OSError):
            try:
                stop()
            except Exception:
                pass
        except Exception:
            pass
        try:
            return proc.wait(timeout=STOP_GRACE_SECS)
        except subprocess.TimeoutExpired:
            continue  # escalate terminate -> kill
        except TypeError:  # a wait() that takes no timeout: it has already returned
            return proc.wait()
    log("claude would not stop even after kill; leaving it and moving on")
    return None


def _stream_once(claude: str, prompt: str, model: str, env: dict, resume_id: str | None,
                 more_messages, steered: list[str], extra: list[str],
                 seed_context: bool = True, timeout_secs: float | None = None,
                 should_cancel=None, steered_ids: list | None = None) -> dict:
    """
    One claude process for one turn.

        batch:     [msg1, msg2, msg3] -> start claude -> reply
        steering:  msg1 -> start claude -> working... <- msg2 -> adjusts -> reply

    stdin stays open while claude works; every POLL_SECS we ask more_messages()
    for new messages and write them in. Claude Code picks them up at its next step.
    On the first `result` we close stdin (steering ends); anything already written
    may still produce extra results, so we read until EOF and join all results.

    A deadline (timeout_secs) and should_cancel() bound the whole run: on either,
    claude is terminated (then killed) and the result carries
    failure_kind="timeout" / "cancelled", so callers can tell a stopped run from
    an ordinary error and not retry it blindly. A reply already produced before
    the stop is still returned: retrying would repeat its tool calls.
    """
    cmd = [claude, "-p", "--input-format", "stream-json", "--output-format", "stream-json",
           "--verbose", "--model", model]
    # Memory (instructions + current index) on EVERY run, resumed or not, so the
    # index Claude sees is always fresh. Chat context only when starting a new session.
    system = [memory.system_prompt()]
    if resume_id:
        cmd += ["--resume", resume_id]
    elif seed_context:
        context = build_context()
        if context:
            log(f"Seeding new session with last {len(recent_history(CONTEXT_PAIRS))} exchanges")
            system.append(context)
    cmd += ["--append-system-prompt", "\n\n".join(system)]
    cmd += extra

    if timeout_secs is None:
        timeout_secs = run_timeout_secs()
    deadline = time.monotonic() + timeout_secs if timeout_secs else None

    proc = spawn(cmd, env)
    out_q: queue.Queue = queue.Queue()
    threading.Thread(target=_pump, args=(proc.stdout, out_q), daemon=True).start()
    err_lines: list[str] = []
    threading.Thread(target=lambda: err_lines.extend(proc.stderr), daemon=True).start()

    results: list[str] = []
    session_id = None
    error = None
    stop_reason = None  # "timeout" | "cancelled"
    stdin_open = True
    usage = _empty_usage()
    started = time.monotonic()

    def write_stdin(text: str) -> bool:
        """False when claude has already gone: stop steering, read its error."""
        nonlocal stdin_open
        if not stdin_open:
            return False
        try:
            proc.stdin.write(text)
            proc.stdin.flush()
            return True
        except (BrokenPipeError, OSError, ValueError):
            stdin_open = False
            return False

    try:
        write_stdin(_user_msg(prompt))
        last_poll = time.monotonic()
        while True:
            if should_cancel is not None and should_cancel():
                stop_reason = "cancelled"
                break
            if deadline is not None and time.monotonic() >= deadline:
                stop_reason = "timeout"
                break

            # Steering: while the turn runs, feed in anything new.
            if stdin_open and time.monotonic() - last_poll >= POLL_SECS:
                last_poll = time.monotonic()
                for item in more_messages():
                    # Items are (event_id, text) from the worker, or plain text.
                    # The id is only recorded once the write lands: a claimed
                    # message whose write fails was never seen by claude, and
                    # the caller must put it back in the queue, not mark it done.
                    event_id, text = item if isinstance(item, tuple) else (None, item)
                    log(f"Steering: {text[:80]!r}")
                    if write_stdin(_user_msg(text)):
                        steered.append(text)
                        if steered_ids is not None and event_id is not None:
                            steered_ids.append(event_id)

            wait = POLL_SECS
            if deadline is not None:
                wait = max(0.05, min(wait, deadline - time.monotonic()))
            try:
                line = out_q.get(timeout=wait)
            except queue.Empty:
                continue
            if line is None:  # EOF: claude exited
                break
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue

            session_id = ev.get("session_id") or session_id
            if ev.get("type") == "assistant":
                # Tool names only, never arguments: enough to see what a run
                # did, without storing prompts/paths/secrets a second time.
                content = (ev.get("message") or {}).get("content") or []
                for block in content if isinstance(content, list) else []:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        usage["tool_calls"].append(str(block.get("name") or "?"))
            if ev.get("type") == "result":
                add_usage(usage, usage_of(ev))
                if ev.get("is_error"):
                    error = ev.get("result") or ev.get("subtype") or "claude reported an error"
                elif ev.get("result"):
                    results.append(ev["result"])
                if stdin_open:
                    try:
                        proc.stdin.close()  # turn finished: stop steering
                    except Exception:
                        pass
                    stdin_open = False
    except BaseException:
        _stop_proc(proc)  # never leave claude running behind a dead worker
        raise

    if stop_reason:
        log(f"Stopping claude run: {stop_reason}")
        code = _stop_proc(proc)
    else:
        if stdin_open:
            try:
                proc.stdin.close()
            except Exception:
                pass
        try:
            # stdout hit EOF, so claude should already be gone; bound it anyway.
            code = proc.wait(timeout=STOP_GRACE_SECS)
        except subprocess.TimeoutExpired:
            log("claude closed its output but would not exit; stopping it")
            code = _stop_proc(proc)
            stop_reason = stop_reason or "timeout"

    if not usage["duration_ms"]:
        # Stopped/errored runs may never emit a result event; wall time is
        # still worth recording (tokens/cost stay 0 = unknown, not free).
        usage["duration_ms"] = int((time.monotonic() - started) * 1000)
    if results and not error:
        # A reply was already produced (even if we then had to stop the process
        # hanging on after it): deliver it rather than retrying its tool calls.
        return {"ok": True, "reply": "\n\n".join(results), "session_id": session_id,
                "error": None, "usage": usage}
    if stop_reason == "timeout":
        return {"ok": False, "reply": "", "session_id": session_id,
                "failure_kind": "timeout", "usage": usage,
                "error": f"claude run timed out after {timeout_secs:g}s and was stopped"}
    if stop_reason == "cancelled":
        return {"ok": False, "reply": "", "session_id": session_id, "usage": usage,
                "failure_kind": "cancelled", "error": "claude run cancelled by the user"}
    if error or not results:
        error = error or "".join(err_lines).strip() or f"claude exited with code {code}"
        return {"ok": False, "reply": "", "session_id": session_id, "error": error,
                "usage": usage}
    return {"ok": True, "reply": "\n\n".join(results), "session_id": session_id,
            "error": None, "usage": usage}


def run_turn(messages: list[str], more_messages=lambda: [], model: str = DEFAULT_MODEL,
             home: str = AGENT_HOME, batch_id: str | None = None,
             timeout_secs: float | None = None, should_cancel=None) -> dict:
    """
    Run one turn for a batch of messages, accepting steering messages mid-run.

    messages:       messages already pending when the run starts (batch)
    more_messages:  callable returning NEW messages that arrived meanwhile (steering),
                    as (event_id, text) pairs (plain text also works)
    batch_id:       the run id, handed to the Jothe MCP server (timers, send_message)
    timeout_secs:   deadline for the whole run (default JOTHE_RUN_TIMEOUT_SECS)
    should_cancel:  callable polled while running; True stops the run (/cancel)

    Returns {"ok", "reply", "session_id", "error", "steered": [texts injected mid-run],
    "steered_ids": [event ids whose steering write actually landed]}, plus
    "failure_kind": "timeout" | "cancelled" when the run was stopped. A claimed
    steering id missing from steered_ids was never seen by claude (its write
    failed); the caller must requeue it rather than mark it done.
    """
    claude = claude_bin()
    os.makedirs(DATA_DIR, exist_ok=True)
    home = os.path.abspath(home)
    os.makedirs(home, exist_ok=True)
    env = agent_env(home)
    cwd = os.getcwd()

    prompt = build_prompt(messages)
    steered: list[str] = []
    steered_ids: list = []
    resume_id = pick_session(model, cwd, force_new=False)
    extra = mcp_args(batch_id)
    if timeout_secs is None:
        timeout_secs = run_timeout_secs()
    res = _stream_once(claude, prompt, model, env, resume_id, more_messages, steered, extra,
                       timeout_secs=timeout_secs, should_cancel=should_cancel,
                       steered_ids=steered_ids)

    if (not res["ok"] and resume_id and not steered
            and res.get("failure_kind") not in ("timeout", "cancelled")
            and not is_permanent_error(res.get("error"))):
        # e.g. session file was deleted; retry once as a fresh, context-seeded session.
        # (Not if we already steered: those messages were consumed by the failed run.
        # Never after a timeout/cancel: the run was stopped on purpose, and a blind
        # retry would just hang or ignore the person again. And never for a
        # permanent error like bad auth: a fresh session fails identically.)
        first_usage = res.get("usage")
        log(f"Resume failed ({res['error'][:120]}), starting a new session instead")
        # Same steered_ids list across both attempts: a write that failed in the
        # first attempt and a success in the retry are tracked by id, exactly.
        res = _stream_once(claude, prompt, model, env, None, more_messages, steered, extra,
                           timeout_secs=timeout_secs, should_cancel=should_cancel,
                           steered_ids=steered_ids)
        # Both attempts burned tokens; the run's cost is their sum.
        retry_usage = res.get("usage")
        res["usage"] = add_usage(add_usage(_empty_usage(), first_usage), retry_usage)

    res["steered"] = steered
    res["steered_ids"] = steered_ids
    if res["ok"] and res["session_id"]:
        save_state(res["session_id"], model, cwd)
        # One history entry per run: everything the user said, and the reply.
        append_history(res["session_id"], model, "\n".join(messages + steered), res["reply"])
    return res


def run_task(prompt: str, model: str = DEFAULT_MODEL, batch_id: str | None = None,
             home: str = AGENT_HOME, resume_id: str | None = None,
             timeout_secs: float | None = None, should_cancel=None) -> dict:
    """
    A one-off job OUTSIDE the global conversation (e.g. dreaming): fresh session,
    no chat context, no steering, and session.json / history.jsonl are not touched.
    Memory + Jothe's tools are still available. Returns like run_turn.
    resume_id: continue that task's own session (e.g. a dream's size cleanup).
    Tasks get the longer JOTHE_TASK_TIMEOUT_SECS deadline: a dream legitimately
    runs longer than a chat turn, but it still may not run forever.
    """
    claude = claude_bin()
    home = os.path.abspath(home)
    os.makedirs(home, exist_ok=True)
    env = agent_env(home)
    if timeout_secs is None:
        timeout_secs = task_timeout_secs()
    return _stream_once(claude, prompt, model, env, resume_id, lambda: [], [],
                        mcp_args(batch_id), seed_context=False,
                        timeout_secs=timeout_secs, should_cancel=should_cancel)

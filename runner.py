#!/usr/bin/env python3
"""
Jothe runner: the only process that runs Claude Code. It holds the Claude login and
nothing else: no database, no Telegram token. The worker asks it to run claude over a
Unix socket and gets claude's output back.

    worker container                          runner container
    ────────────────                          ────────────────
    RemoteClaude  ──── header {"args":[…]} ──▶ serve()
                  ──── stdin bytes ─────────▶   └─ claude <args>   (HOME, login: ours)
                  ◀─── {"stdout": line} ─────
                  ◀─── {"stderr": line} ─────
                  ◀─── {"exit": 0} ──────────

Protocol, one connection per claude process:
    worker → runner   line 1: {"args": [...]}  (claude's arguments, no binary)
                      then:   raw bytes for claude's stdin; half-close = stdin EOF
    runner → worker   one JSON object per line: {"stdout": s} | {"stderr": s} |
                      {"exit": n} | {"ping": true} (heartbeat, ignored by the client)
The way back is framed because one socket carries two streams plus the exit code.

The worker can't send env vars or a binary path: the runner decides HOME, the login,
and which claude runs. Flags that would turn off permission checks are refused.
If the worker disconnects mid-run, claude is killed. The heartbeat is what makes
that true even when claude is silent: a failed ping means nobody is listening.
RemoteClaude.terminate() is that disconnect, on purpose (timeout / /cancel).

Usage:
    python3 runner.py                        # listens on data/runner/runner.sock
    JOTHE_RUNNER_SOCKET=/path python3 runner.py

The worker uses the runner when JOTHE_RUNNER_SOCKET is set; otherwise it runs claude
itself (the old way).

Stdlib only. The client half (RemoteClaude) must not import jothe_core (it imports us).
"""

from __future__ import annotations

import json
import os
import queue
import signal
import socket
import subprocess
import sys
import threading

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_SOCKET = os.path.join(BASE_DIR, "data", "runner", "runner.sock")

# Anyone who can open the socket can run claude, so at least don't let them run it
# with permission checks off. (The real guard is who can reach the socket at all.)
# Anything that could switch off or replace the rules in agent-home/.claude/settings.json.
FORBIDDEN_ARGS = {"--dangerously-skip-permissions", "--allow-dangerously-skip-permissions",
                  "bypassPermissions", "--permission-mode", "--settings", "--setting-sources"}

PING_SECS = 5.0  # runner -> worker heartbeat; a failed ping kills a silent claude


def socket_path() -> str:
    return os.environ.get("JOTHE_RUNNER_SOCKET") or DEFAULT_SOCKET


# ---------- client: used by the worker (jothe_core) ----------

class _Lines:
    """An iterable of lines fed from another thread; None ends it. Like a pipe."""

    def __init__(self) -> None:
        self.q: queue.Queue = queue.Queue()

    def __iter__(self):
        while (line := self.q.get()) is not None:
            yield line


class _SocketStdin:
    """Looks like proc.stdin: write/flush/close. close() = half-close = claude sees EOF."""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock

    def write(self, text: str) -> None:
        self.sock.sendall(text.encode())

    def flush(self) -> None:
        pass   # sendall already sent it

    def close(self) -> None:
        try:
            self.sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass


class RemoteClaude:
    """
    A claude process running in the runner, with the same shape as subprocess.Popen
    (text mode): .stdin.write/flush/close, iterate .stdout and .stderr, .wait(),
    .poll(), .terminate() / .kill(). So jothe_core's streaming code doesn't care
    where claude runs.
    """

    def __init__(self, args: list[str], path: str | None = None) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self.sock.connect(path or socket_path())
        except OSError as e:
            raise RuntimeError(f"runner not reachable at {path or socket_path()}: {e}") from e
        self.sock.sendall((json.dumps({"args": args}) + "\n").encode())
        self.stdin = _SocketStdin(self.sock)
        self.stdout, self.stderr = _Lines(), _Lines()
        self.returncode: int | None = None
        self._done = threading.Event()
        self._terminating = False  # we hung up on purpose: not a lost connection
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        try:
            for raw in self.sock.makefile("r", encoding="utf-8"):
                frame = json.loads(raw)
                if "stdout" in frame:
                    self.stdout.q.put(frame["stdout"])
                elif "stderr" in frame:
                    self.stderr.q.put(frame["stderr"])
                elif "exit" in frame:
                    self.returncode = frame["exit"]
                # {"ping": true} heartbeats need no answer; reading them is enough
                # for the runner to know we are still here (its send would fail).
        except (OSError, ValueError) as e:
            if not self._terminating:
                self.stderr.q.put(f"lost connection to runner: {e}\n")
        finally:
            if self.returncode is None:
                if not self._terminating:
                    self.stderr.q.put("runner closed the connection without an exit code\n")
                self.returncode = -1
            self.stdout.q.put(None)
            self.stderr.q.put(None)
            self.sock.close()
            self._done.set()

    def poll(self) -> int | None:
        return self.returncode if self._done.is_set() else None

    def terminate(self) -> None:
        """
        Stop the runner-side claude: hang up. The runner's next heartbeat (or
        output frame) fails to send and it kills claude, even if claude has
        been silent. Idempotent, like Popen.terminate() on a dead process.
        """
        if self._done.is_set():
            return
        self._terminating = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()

    # There is no gentler signal to send over the socket, so kill is the same
    # hang-up; it exists so callers can escalate terminate -> kill uniformly.
    kill = terminate

    def wait(self, timeout: float | None = None) -> int:
        if not self._done.wait(timeout):
            raise subprocess.TimeoutExpired("claude (in runner)", timeout)
        return self.returncode


# ---------- server: the runner itself ----------

def _check(header: dict) -> list[str]:
    args = header.get("args")
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        raise ValueError("args must be a list of strings")
    # "--settings=x" is the same flag as "--settings x"
    bad = FORBIDDEN_ARGS.intersection(a.split("=", 1)[0] for a in args)
    if bad:
        raise ValueError(f"refused: {', '.join(sorted(bad))}")
    return args


def _kill_proc(proc: subprocess.Popen) -> None:
    """Kill claude and anything it spawned (they hold its stdout/stderr pipes)."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)  # proc leads its own session, below
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass


def _handle(conn: socket.socket, claude: str, env: dict, log) -> None:
    send_lock = threading.Lock()
    proc: subprocess.Popen | None = None

    def send(frame: dict) -> None:
        # stdout and stderr threads both send: one frame at a time.
        try:
            with send_lock:
                conn.sendall((json.dumps(frame) + "\n").encode())
        except OSError:
            if proc and proc.poll() is None:   # worker went away: don't leave claude running
                log("Worker disconnected, killing claude")
                _kill_proc(proc)

    reader = conn.makefile("rb")
    try:
        try:
            args = _check(json.loads(reader.readline()))
        except ValueError as e:
            send({"stderr": f"runner: {e}\n"})
            send({"exit": 2})
            return

        # Its own session, so _kill_proc can take the whole tree down with it.
        proc = subprocess.Popen([claude, *args], env=env, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True)
        log(f"claude started (pid {proc.pid})")

        def forward(stream, key: str) -> None:
            for line in stream:
                send({key: line.decode("utf-8", "replace")})

        outs = [threading.Thread(target=forward, args=(proc.stdout, "stdout"), daemon=True),
                threading.Thread(target=forward, args=(proc.stderr, "stderr"), daemon=True)]
        for t in outs:
            t.start()

        # Heartbeat: without it, a silent claude would never notice the worker
        # hanging up (timeout / /cancel / crash), because send() only fails when
        # there is output to forward. A failed ping kills claude via send().
        finished = threading.Event()

        def heartbeat() -> None:
            while not finished.wait(PING_SECS):
                if proc.poll() is not None:
                    return
                send({"ping": True})

        threading.Thread(target=heartbeat, daemon=True).start()

        # socket -> claude stdin, until the worker half-closes (or disconnects).
        try:
            while chunk := reader.read1(65536):
                proc.stdin.write(chunk)
                proc.stdin.flush()
        except (OSError, ValueError):
            pass
        try:
            proc.stdin.close()
        except OSError:
            pass

        for t in outs:
            t.join()
        code = proc.wait()
        finished.set()  # no pings after the exit frame
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                stream.close()
            except Exception:
                pass
        send({"exit": code})
        log(f"claude exited {code} (pid {proc.pid})")
    finally:
        reader.close()
        conn.close()


def serve(path: str | None = None) -> None:
    from jothe_core import AGENT_HOME, agent_env, ensure_claude, log

    path = path or socket_path()
    claude = ensure_claude()
    os.makedirs(AGENT_HOME, exist_ok=True)
    env = agent_env(AGENT_HOME)

    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        os.unlink(path)   # left over from a previous run
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    os.chmod(path, 0o660)  # owner + group only
    server.listen()
    log(f"Runner listening on {path}")
    try:
        while True:
            conn, _ = server.accept()
            # One thread per claude: a dream and a chat can run side by side.
            threading.Thread(target=_handle, args=(conn, claude, env, log), daemon=True).start()
    except KeyboardInterrupt:
        log("Runner stopped")
    finally:
        server.close()
        os.unlink(path)


if __name__ == "__main__":
    import signal

    def _stop(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _stop)   # `docker stop` sends SIGTERM
    serve(sys.argv[1] if len(sys.argv) > 1 else None)

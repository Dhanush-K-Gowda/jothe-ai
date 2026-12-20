#!/usr/bin/env python3
"""
Run one prompt through the Jothe agent directly (no queue).

Usage:
    python3 run_claude.py "explain this repo"
    echo "summarize this" | python3 run_claude.py
    python3 run_claude.py "hard question" --model opus
    python3 run_claude.py "start over" --new
    python3 run_claude.py "list files" -- --allowedTools Read   # extra args go to claude
"""

import argparse
import sys

from jothe_core import AGENT_HOME, DEFAULT_MODEL, ask


def get_prompt(args: argparse.Namespace) -> str:
    if args.prompt:
        return args.prompt
    if not sys.stdin.isatty():
        piped = sys.stdin.read().strip()
        if piped:
            return piped
    sys.exit("No prompt given. Pass it as an argument or pipe it via stdin.")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Ensure Claude Code is installed and run a prompt.",
        epilog="Anything after a bare -- is passed straight to claude.",
    )
    parser.add_argument("prompt", nargs="?", help="Prompt to send to Claude")
    parser.add_argument("--home", default=AGENT_HOME,
                        help="Fake HOME for the agent (default: <script dir>/data/agent-home)")
    parser.add_argument("--model", default=DEFAULT_MODEL,
                        help=f"Model alias or full ID (default: {DEFAULT_MODEL})")
    parser.add_argument("--new", action="store_true", help="Force a new session")

    # Split on "--" ourselves: argparse.REMAINDER would swallow our own flags
    # (e.g. `"prompt" --model opus`) into the claude args.
    argv = sys.argv[1:]
    extra: list[str] = []
    if "--" in argv:
        i = argv.index("--")
        argv, extra = argv[:i], argv[i + 1:]
    args = parser.parse_args(argv)

    result = ask(get_prompt(args), model=args.model, extra=extra,
                 force_new=args.new, home=args.home)
    try:  # observability: CLI runs count toward /cost too; never fatal
        import db
        conn = db.connect()
        db.record_run(conn, source="cli", model=args.model,
                      outcome=("ok" if result["ok"] else
                               result.get("failure_kind") if result.get("failure_kind")
                               in ("timeout", "cancelled") else "error"),
                      failure_kind=result.get("failure_kind"),
                      session_id=result.get("session_id"),
                      usage=result.get("usage"))
        conn.close()
    except Exception:
        pass
    if result["ok"]:
        print(result["reply"])
        return 0
    print(result["error"], file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""
Jothe console: the cli channel's "sender". Keeps watching the outbox and prints
replies as they arrive, together with the message(s) that produced them.

Integrations (telegram, slack...) will each have a sender like this that picks up
pending rows for their channel, delivers them, and marks them sent.

Usage:
    python3 console.py            # watch forever (Ctrl-C to stop)
    python3 console.py --once     # print what's pending now and exit
    python3 console.py --peek     # with --once: don't mark replies as sent
"""

import argparse
import sys
import time

import db

POLL_SECS = 1

# ANSI colors, only when printing to a real terminal.
TTY = sys.stdout.isatty()
DIM, BOLD, CYAN, GREEN, RESET = (
    ("\033[2m", "\033[1m", "\033[36m", "\033[32m", "\033[0m") if TTY else ("",) * 5
)


_shown_batches: set[str] = set()  # runs whose "you" lines we already printed


def render(conn, row) -> None:
    # A run can send several rows (send_message updates + final reply): show the
    # user's messages only above the first one.
    batch = row["batch_id"]
    events = db.events_for_batch(conn, batch) if batch and batch not in _shown_batches else []
    if batch:
        _shown_batches.add(batch)
    local = conn.execute("SELECT time(?, 'localtime')", (row["created_at"],)).fetchone()[0]
    print(f"{DIM}── {local} · run {row['batch_id'] or '-'} · outbox #{row['id']} ──{RESET}")
    for e in events:
        print(f"{CYAN}{BOLD}you{RESET}{DIM} #{e['id']}{RESET}  {e['message']}")
    print(f"{GREEN}{BOLD}jothe{RESET}  {row['text']}")
    print(flush=True)


def drain(conn, channel: str, peek: bool) -> int:
    rows = db.pending_outbox(conn, channel)
    for r in rows:
        render(conn, r)
        if not peek:
            db.mark_sent(conn, r["id"])
    return len(rows)


def main() -> int:
    parser = argparse.ArgumentParser(description="Watch the Jothe outbox and print replies.")
    parser.add_argument("--channel", default="cli", help="Channel to read (default: cli)")
    parser.add_argument("--once", action="store_true", help="Print pending replies and exit")
    parser.add_argument("--peek", action="store_true", help="With --once: don't mark as sent")
    args = parser.parse_args()
    if args.peek and not args.once:
        parser.error("--peek only works with --once (watching would reprint forever)")

    conn = db.connect()
    if args.once:
        if drain(conn, args.channel, args.peek) == 0:
            print(f"No pending replies for channel '{args.channel}'", file=sys.stderr)
        return 0

    print(f"{DIM}Jothe console · watching outbox for '{args.channel}' · Ctrl-C to stop{RESET}\n",
          flush=True)
    try:
        while True:
            drain(conn, args.channel, peek=False)
            time.sleep(POLL_SECS)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""
Add an event to Jothe's queue. The worker picks it up.

Usage:
    python3 enqueue.py "summarize today's logs"
    python3 enqueue.py "hard question" --model opus
    python3 enqueue.py "what's 2+2" --wait       # block until the worker answers
"""

import argparse
import sys
import time

import db


def main() -> int:
    parser = argparse.ArgumentParser(description="Add an event to the Jothe queue.")
    parser.add_argument("message", help="Prompt for the agent")
    parser.add_argument("--source", default="cli", help="Event source (default: cli)")
    parser.add_argument("--model", default=None, help="Model override (default: worker's default)")
    parser.add_argument("--wait", action="store_true", help="Wait for the worker and print the response")
    args = parser.parse_args()

    conn = db.connect()
    event_id = db.enqueue(conn, args.message, source=args.source, model=args.model)
    print(f"Queued event #{event_id}", file=sys.stderr)

    if not args.wait:
        return 0

    while True:
        row = db.get(conn, event_id)
        if row["status"] == "done":
            # The reply lives in the outbox, linked by the run's batch_id.
            # (send_message updates first, if Claude sent any, then the final reply)
            rows = db.outbox_for_batch(conn, row["batch_id"], args.source)
            if not rows:
                print(f"Event #{event_id} done but no outbox reply found", file=sys.stderr)
                return 1
            for out in rows:
                print(out["text"])
                db.mark_sent(conn, out["id"])  # we just delivered it to the terminal
            return 0
        if row["status"] == "failed":
            print(f"Event #{event_id} failed: {row['error']}", file=sys.stderr)
            return 1
        time.sleep(1)


if __name__ == "__main__":
    sys.exit(main())

<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/banner-dark.svg">
  <img alt="jothe: an always-on assistant that remembers you" src="assets/banner-light.svg" width="100%">
</picture>

<br><br>

**An always-on personal assistant built on Claude Code.**
It lives on your machine, talks to you over Telegram, remembers what matters, and tidies its memory while you sleep.

*Jothe* (ಜೊತೆ) is Kannada for "with you".

![Python](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)
![Dependencies](https://img.shields.io/badge/dependencies-none-2ea44f)
![Runs on](https://img.shields.io/badge/runs%20on-Claude%20Code-D97757)

</div>

```
you   ▸ remind me in 20 min to call Asha
jothe ▸ Done. I'll ping you at 21:40.
        …
jothe ▸ Time to call Asha.

you   ▸ from now on keep replies short
jothe ▸ Got it.                         ← saved as a standing order, quietly
```

## Why

Chat assistants forget you between tabs. Jothe is one long conversation with one person:
it runs headless Claude Code (`claude -p`) as an isolated agent with its own config, a
queue in front of it, and plain-markdown memory it maintains itself. No vector DB, no
framework, no pip install: just the Python standard library and SQLite.

## Features

- **Telegram and terminal**: message it from your phone, or from the CLI. Same conversation either way.
- **Batching and steering**: a burst of messages becomes one request; a message sent mid-task is
  fed into the running agent so it can change course.
- **Timers and schedules**: "remind me at 9", "every weekday at 8 send me a plan". Exposed to
  Claude as MCP tools from a tiny hand-rolled server.
- **Long-term memory**: markdown notes with an index, loaded into every run, edited by the agent
  during the conversation.
- **Dreaming**: every night a fresh session reviews the day and consolidates memory: adds what
  was missed, fixes what changed, merges duplicates.
- **Recall log**: every exchange in a daily markdown file the agent can grep but not edit,
  with secrets masked.
- **Versioned memory**: hourly commits with agent-written messages, so every change can be seen and undone.
- **Isolated**: its own `HOME`, skills and settings; your personal `~/.claude` is untouched.

## How it fits together

```
 Telegram ─┐                                                        ┌─▶ Telegram
           ├─▶ events (inbox) ─▶ worker ─▶ claude -p ─▶ outbox ─────┤
 CLI ──────┘        ▲              │          │  ▲                  └─▶ console
                    │              │          │  └── mcp_server.py   (timers, send_message)
          due timers, /dream,      │          └───── data/memory     (read + write)
          /commit (system cron)    │                 data/history    (read-only)
                                   └──▶ history log, memory index check
```

One worker, one global conversation, one SQLite file (`data/jothe.db`). Every message is a
row in `events`; every reply is a row in `outbox`; each channel has a sender that delivers
its rows.

## Quick start

Requires macOS or Linux and Python 3.10+. Claude Code is installed automatically if missing.

**1. Create a long-lived token.** The agent runs under its own `HOME`, so it can't see your
normal login:

```bash
claude setup-token
printf 'export CLAUDE_CODE_OAUTH_TOKEN=%s\n' "$(pbpaste | tr -d '[:space:]')" > .envrc
```

(`ANTHROPIC_API_KEY` works too. `.envrc` is git-ignored and loaded automatically.)

**2. Start the worker** and leave it running:

```bash
python3 worker.py
```

**3. Talk to it from the terminal:**

```bash
python3 console.py                     # another terminal: shows replies as they arrive
python3 enqueue.py "what's on my mind?"
python3 enqueue.py "what's 2+2" --wait # or wait for the reply right here
```

**4. Connect Telegram** (optional, recommended):

1. In Telegram, open **@BotFather** → `/newbot` → copy the token.
2. `printf 'export TELEGRAM_BOT_TOKEN=%s\n' "$(pbpaste | tr -d '[:space:]')" >> .envrc`
3. `python3 telegram.py`, then message your bot. The log prints
   `Ignored message from unauthorized chat 123456789`.
4. `echo 'export TELEGRAM_ALLOWED_CHAT_ID=123456789' >> .envrc` and restart `telegram.py`.

Only that chat is ever served: anyone can find a bot by username, and Jothe can act on your machine.

**5. Say hi.** You'll get 👀 when it picks your message up, "typing…" while it works, and
the reply threaded under your message.

## Commands

| | |
|---|---|
| `python3 worker.py` | The agent loop. Run exactly one. |
| `python3 telegram.py` | Telegram in and out. |
| `python3 console.py` | Terminal channel: prints replies (`--once`, `--once --peek`). |
| `python3 enqueue.py "msg"` | Send a message (`--wait`, `--model opus`). |
| `python3 run_claude.py "msg"` | One-off prompt, no queue, no memory. |
| `python3 dream.py` | Dream now (or send `/dream` on Telegram). |
| `python3 commit.py` | Commit memory now. |
| `python3 memory.py` | Check memory rules and print what's loaded every run. |

## How it works

<details>
<summary><b>Inbox, worker, outbox</b></summary>

<br>

```
events:  pending ─▶ processing ─▶ done
                              ├─▶ pending   (error, attempts < 3: retried)
                              └─▶ failed    (3 attempts used up)
outbox:  pending ─▶ sent | failed
```

- The worker claims events inside `BEGIN IMMEDIATE`, so nothing is picked twice.
- On startup, anything still `processing` was interrupted and goes back to `pending`.
  That's only safe with one worker.
- Marking events `done` and writing the reply happen in one transaction: a crash can't
  leave finished events without a reply.
- One run gives one reply per channel, linked to its events by `batch_id`.
- `kind` separates chat from harness jobs: `chat`, `timer`, `dream`, `commit`. Non-chat
  events always run alone.

```bash
sqlite3 -box data/jothe.db "select id, source, kind, status, batch_id, substr(message,1,40) msg from events order by id desc limit 20"
sqlite3 -box data/jothe.db "select id, channel, status, batch_id, substr(text,1,40) text from outbox order by id desc limit 20"
```

</details>

<details>
<summary><b>Batching and steering</b></summary>

<br>

```
batch:     [msg1, msg2, msg3] ──▶ start claude ──▶ reply
steering:  msg1 ──▶ start claude ──▶ working… ◀── msg2 ──▶ adjusts ──▶ reply
```

It's one person's assistant, so a burst of messages is one thought.

- **Batch**: chat messages already pending when a run starts are joined into one prompt.
- **Steering**: runs use `--input-format stream-json` with stdin open. About once a second
  the worker claims new messages and writes them into the running process; Claude picks
  them up at its next step.
- On the first `result`, stdin closes. Later messages wait for the next run.
- A failed run retries all its events together.

</details>

<details>
<summary><b>Sessions and short-term context</b></summary>

<br>

- **Resume** the current Claude session if the model and folder match and the last message
  was under 60 minutes ago.
- **Otherwise start fresh**, seeded with the last 10 text-only exchanges from
  `data/history.jsonl` (replies trimmed to 1500 chars). No tool calls are carried over.
- A failed resume is retried once as a fresh, seeded session.

Tunables at the top of `jothe_core.py`: `RESUME_WINDOW_SECS`, `CONTEXT_PAIRS`, `MAX_REPLY_CHARS`.
To reset short-term context only: `rm data/session.json data/history.jsonl`.

</details>

<details>
<summary><b>Tools: timers, schedules, mid-task messages (MCP)</b></summary>

<br>

Each run starts `claude` with `--mcp-config` pointing at `mcp_server.py`, a ~300-line
stdlib JSON-RPC server (`initialize`, `tools/list`, `tools/call`). Claude launches it;
`JOTHE_BATCH_ID` tells it which run, and so which channel, it serves.

| Tool | What it does |
|---|---|
| `send_message(text)` | Message you right now, before the final reply ("on it…") |
| `set_followup(note, in_minutes \| at, model?)` | One-shot timer; `at` is local `YYYY-MM-DD HH:MM` |
| `create_schedule(cron, prompt, model?)` | Repeating job, 5-field cron in local time |
| `list_timers()` / `cancel_timer(id)` | See and stop them |
| `handled_since(since)` | Everything handled since a time (used by dreaming) |

- A due timer becomes an event with `kind='timer'` and replies on the channel that set it.
- Times are stored in UTC; cron is evaluated in local time by `cron.py`.
- Timers fire between runs and only while the worker runs. A missed schedule runs once on
  wake, not once per missed slot.
- Tool errors come back as `isError: true`, so Claude can fix its call.

</details>

<details>
<summary><b>Memory</b></summary>

<br>

Plain markdown that Claude reads and edits with its normal tools. The harness never stores,
embeds or retrieves anything: it creates the files, loads them, checks their size,
enforces the index, and versions them.

```
always in context      ┌─ data/memory/instructions.md   standing orders  (≤ 2000 chars)
(every run)            └─ data/memory/index.md          1 line per note  (≤ 3000 chars)
                                 │ points to
read when relevant     ── data/memory/nodes/<slug>.md   the details

searched with grep     ── data/history/YYYY-MM-DD.md    every exchange, read-only

rules                  ── data/agent-home/.claude/CLAUDE.md   how to keep memory
```

- **Loaded every run**: `instructions.md` and `index.md` are appended to the system prompt,
  resumed sessions included. Notes are opened only when the index points to them.
- **Written during the turn**: standing orders as a line in `instructions.md`, everything
  else as a note plus its index line.
- **Permissions**: read/write `data/memory/`, read-only `data/history/`, and it can't edit
  its own `CLAUDE.md`.
- **Index rule**: after every run, any note missing from `index.md` is added from its
  `description:`.
- Claude Code's own auto-memory is turned off (`CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`), so
  there's exactly one memory system.

`data/memory/` and `data/history/` are personal and never part of this repo.

</details>

<details>
<summary><b>Dreaming</b></summary>

<br>

Catches what wasn't saved during the day, and keeps memory small and current. The idea comes
from Anthropic's [The components of agent memory](https://www.anthropic.com/research/components-of-agent-memory):
like the brain consolidating experiences during sleep, the agent goes back over its logs
offline to fix mistakes and write better notes.

1. A system schedule queues `/dream` at 03:00 local (asleep? it runs once on wake). Jothe
   can see it but not cancel it.
2. A fresh opus session, outside the main conversation, runs the `dreaming` skill over
   everything handled since `data/last-dream`.
3. It reads runs through `handled_since`, which marks what you said versus what a timer
   triggered. Jothe's own replies are context, never facts about you.
4. Small edits only: keep, edit a line, remove a line, add to a note, or a new note plus its
   index line. Newer beats older.
5. If `instructions.md` or `index.md` end up over their limit, the harness resumes the same
   session with a `[System check]` to move, merge and shorten.
6. `last-dream` is written only after success, so a failed dream retries the same window.

Send `/dream` on Telegram to run one now; the summary comes back to you. Nightly summaries
are stored on outbox channel `none`.

</details>

<details>
<summary><b>History and version control</b></summary>

<br>

**History.** Every chat and timer run is appended to `data/history/YYYY-MM-DD.md`: messages
only, no tool calls. Values of `*TOKEN*` / `*KEY*` / `*SECRET*` / `*PASSWORD*` env vars and
common token patterns become `***`.

**Versions.** `data/memory/` is its own git repo. Every hour, if it changed, a fresh sonnet
session reads the diff and writes the commit message; the harness runs git. Jothe has no
git or shell access, so it can't rewrite history.

```bash
git -C data/memory log -p          # every memory change
git -C data/memory revert <sha>    # undo one

# optional backup: a separate PRIVATE repo, pushed after every commit
gh repo create jothe-memory --private
git -C data/memory remote add origin git@github.com:<you>/jothe-memory.git
```

</details>

## Project layout

```
jothe_core.py      install Claude, sessions, run_turn (batch + steering), run_task
worker.py          the loop: timers → claim → run → outbox → history
db.py              SQLite: events, outbox, timers
telegram.py        Telegram receiver + sender
console.py         terminal sender
enqueue.py         send a message from the CLI
run_claude.py      one-off prompt, no queue
mcp_server.py      Jothe's tools for Claude (stdlib JSON-RPC over stdio)
cron.py            5-field cron parser
memory.py          memory loading, limits, index rule, git
history.py         daily conversation log with masking
dream.py           nightly memory consolidation
commit.py          hourly memory commits

data/
├── agent-home/.claude/
│   ├── CLAUDE.md               who Jothe is, how it keeps memory      (in git)
│   └── skills/dreaming/        the dreaming skill                      (in git)
├── memory/                     long-term memory, its own git repo      (personal)
├── history/                    daily logs                              (personal)
└── jothe.db                    queue, outbox, timers                   (personal)
```

## Configuring the agent

`data/agent-home/.claude/` is the agent's user-level Claude Code config: add skills,
subagents, slash commands, or a `settings.json`. In `-p` mode nothing can ask for
permission, so Jothe gets exactly the access it's granted up front: its MCP tools, its
memory folder, and read access to history. To give it more:

```json
{ "permissions": { "allow": ["Bash(git status)", "WebSearch"] } }
```

## Troubleshooting

| Symptom | Fix |
|---|---|
| `Not logged in · Please run /login` | `CLAUDE_CODE_OAUTH_TOKEN` missing from `.envrc`. |
| `.envrc:2: command not found` | The token wrapped onto two lines. Rewrite it with the `printf … pbpaste` command. |
| `CERTIFICATE_VERIFY_FAILED` (python.org Python on macOS) | Run *Install Certificates.command*, or `pip install --user certifi` and `export SSL_CERT_FILE=$(python3 -m certifi)` in `.envrc`. |
| Telegram message ignored | Your chat id isn't `TELEGRAM_ALLOWED_CHAT_ID`; the log prints the right one. |
| `'claude' was not found` after install | Add `~/.local/bin` to `PATH`. |

## Limits

- No semantic search: an index plus grep works while memory is small, and the size limits keep it small.
- One worker, one person. Timers and dreams wait for the current run to finish.
- Memory saved during the day can be untidy until that night's dream.
- Text only on Telegram for now.

## Credits

- Dreaming is inspired by Anthropic's
  [The components of agent memory](https://www.anthropic.com/research/components-of-agent-memory).
- The *Build Self-Improving Always-On Agents* talk, and
  [neural-agent](https://github.com/avbiswas/neural-agent), whose dreaming skill and memory
  layout Jothe adapts.

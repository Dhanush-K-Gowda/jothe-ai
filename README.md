<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/banner-dark.svg">
  <img alt="jothe: an always-on assistant that remembers you" src="assets/banner-light.svg" width="100%">
</picture>

<br><br>

**An always-on personal assistant built on Claude Code.**
It lives on your machine, talks to you over Telegram, remembers what matters, and tidies its memory while you sleep.

*Jothe* (ಜೊತೆ) is Kannada for "with you".

**[jothe.dhanushk.online](https://jothe.dhanushk.online)**

![Python](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)
![Dependencies](https://img.shields.io/badge/dependencies-none-2ea44f)
![Runs on](https://img.shields.io/badge/runs%20on-Claude%20Code-D97757)
![tests](https://github.com/Dhanush-K-Gowda/jothe-ai/actions/workflows/tests.yml/badge.svg)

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
- **Never stuck**: every run has a deadline (30 minutes for chat, an hour for dreaming), and
  `/cancel` on Telegram stops the current run. `/status` shows what's running, what's queued
  and the next timer. Both are answered by the harness, not Claude, so they work when Claude
  is the thing that's stuck.
- **Timers and schedules**: "remind me at 9", "every weekday at 8 send me a plan". Exposed to
  Claude as MCP tools from a tiny hand-rolled server.
- **Long-term memory**: markdown notes with an index, loaded into every run, edited by the agent
  during the conversation.
- **Dreaming**: every night a fresh session reviews the day and consolidates memory: adds what
  was missed, fixes what changed, merges duplicates.
- **Recall log**: every exchange in a daily markdown file the agent can grep but not edit,
  with secrets masked.
- **Files**: send a photo, PDF or text file on Telegram (add a caption to say what you want).
  It's saved to `data/uploads/` and Jothe reads it.
- **Asks before risky actions**: tools on an "ask" list send you **[Approve] [Deny]** buttons on
  Telegram and wait for your tap. A "deny" list blocks tools outright (there's no shell).
- **Versioned memory**: hourly commits with agent-written messages, so every change can be seen and undone.
- **GitHub backup** (optional): memory and history pushed to two private repos, by a container
  that holds only a token for those two repos.
- **Sandboxed**: separate Docker containers. Only the runner has the Claude login, and it has no
  database or Telegram token; the worker has no internet. Your personal `~/.claude` is untouched.

## How it fits together

```
           ┌─────────────┐  jothe.db  ┌──────────────┐  socket   ┌───────────────┐
Telegram ◀─▶  telegram   ├───────────▶│    worker    ├──────────▶│    runner     │
           │  bot token  │  (volume)  │ no internet  │           │ Claude login  │
           └─────────────┘            │  mcp_server  │◀──────────┤    claude     │
                                      └──────▲───────┘  HTTP     └───────────────┘
                                             │        tool calls
                                timers, /dream, /commit
```

One worker, one global conversation, one SQLite file. Every message is a row in `events`;
every reply is a row in `outbox`; each channel has a sender that delivers its rows. Claude
runs in its own container: the worker hands it a run over a Unix socket and gets the output
back, and Claude calls Jothe's tools over HTTP. No container holds more than it needs.

## Quick start

Needs Docker ([OrbStack](https://orbstack.dev) on a Mac: `brew install --cask orbstack`) and a
Telegram account. New to all this? **[ONBOARDING.md](ONBOARDING.md)** walks through it step
by step, on your computer or on a server.

```bash
git clone https://github.com/Dhanush-K-Gowda/jothe-ai.git && cd jothe-ai
./setup            # or ./setup --web for the same steps as a page
```

`./setup` checks Docker is running, then asks three things, checking each before saving:

1. **Claude login**: a long-lived token (`./setup token` gets one without Claude Code
   installed; `claude setup-token` if you have it) or an `ANTHROPIC_API_KEY`.
2. **Telegram**: your bot token from @BotFather (checked with `getMe`), then you message
   the bot and setup finds your chat id. Jothe answers only that chat.
3. **Timezone**: guessed, checked with `zoneinfo`.
4. **GitHub backup** (optional): a fine-grained token for two private repos (see *Backups*).

It writes `export KEY=value` lines to `.envrc` (mode 600), links `.env` → `.envrc` for
docker compose, and runs `docker compose up -d --build`. Run it again to change anything:
what's set is kept unless you replace it, and other lines in `.envrc` are left alone.
Then say hi: you'll get 👀 when it picks your message up, "typing…" while it works, and
the reply threaded under your message.

<details>
<summary><b>Setting it up by hand</b></summary>

<br>

**1. Create a long-lived Claude token.** The agent has its own `HOME`, so it can't see your
normal login:

```bash
claude setup-token
printf 'export CLAUDE_CODE_OAUTH_TOKEN=%s\n' "$(pbpaste | tr -d '[:space:]')" > .envrc
```

(`ANTHROPIC_API_KEY` works too.)

**2. Create a Telegram bot.** In Telegram, open **@BotFather** → `/newbot` → copy the token:

```bash
printf 'export TELEGRAM_BOT_TOKEN=%s\n' "$(pbpaste | tr -d '[:space:]')" >> .envrc
ln -s .envrc .env      # docker compose reads .env to fill in ${…} in compose.yaml
```

`.envrc` and `.env` are git-ignored and never copied into an image. Each token goes only to
the container that names it in `compose.yaml`.

**3. Start it:**

```bash
docker compose up -d --build
docker compose logs -f
```

**4. Lock it to you.** Message your bot. The log prints
`Ignored message from unauthorized chat 123456789`. Then:

```bash
echo 'export TELEGRAM_ALLOWED_CHAT_ID=123456789' >> .envrc
docker compose up -d       # recreates telegram with the new value
```

Only that chat is ever served: anyone can find a bot by username.

**5. Say hi.** You'll get 👀 when it picks your message up, "typing…" while it works, and
the reply threaded under your message.

</details>

<details>
<summary><b>Without Docker</b></summary>

<br>

Python 3.10+ on macOS or Linux; Claude Code is installed automatically if missing. Same
`.envrc` (loaded automatically), then in separate terminals:

```bash
python3 worker.py        # runs claude itself, tools over stdio
python3 telegram.py
python3 console.py       # optional: terminal channel
python3 enqueue.py "what's on my mind?" --wait
```

Or keep the runner split on one machine: `python3 runner.py`, then start the worker with
`JOTHE_RUNNER_SOCKET=$PWD/data/runner/runner.sock`.

Everything works the same, minus the walls between the parts.

</details>

## Commands

| | |
|---|---|
| `./setup` (`--web`) | Set up or change tokens, chat id, timezone and backup, then start. |
| `./setup token` | Get a Claude token without installing Claude Code. |
| `docker compose up -d --build` | Build and start (or restart after a code change). |
| `docker compose logs -f [service]` | Follow logs: `runner`, `worker`, `telegram`, `backup`. |
| `docker compose down` | Stop everything. Data stays in `data/` and the `jothe_state` volume. |
| `docker compose exec worker python3 enqueue.py "msg" --wait` | Send a message from the terminal. |
| `docker compose exec worker python3 dream.py` | Dream now (or send `/dream` on Telegram). |
| `docker compose exec worker python3 commit.py` | Commit memory and history now (backup pushes within a minute). |
| `docker compose exec worker python3 memory.py` | Check memory rules and print what's loaded every run. |

On Telegram: `/status` (what's running, queued, next timer, today's runs/cost),
`/cost` / `/cost week` (tokens and estimated cost by chat/timer/dream/commit/cli,
most expensive runs), `/cancel` (stop the current run), `/dream` (dream now).
These are handled by the harness, not Claude.

Every run (ok, error, timeout, cancelled) is recorded in the `runs` table with
the tokens, duration, turns and tool names Claude Code reported. Cost is Claude
Code's `total_cost_usd` estimate, not billing truth; cache tokens are reported
separately from fresh input.

Without Docker, run the same scripts with `python3` directly.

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
# Docker keeps the DB in the jothe_state volume; copy it out to look around
docker compose cp worker:/state/jothe.db /tmp/jothe.db
sqlite3 -box /tmp/jothe.db "select id, source, kind, status, batch_id, substr(message,1,40) msg from events order by id desc limit 20"
sqlite3 -box /tmp/jothe.db "select id, channel, status, batch_id, substr(text,1,40) text from outbox order by id desc limit 20"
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
- **Deadline and /cancel**: a run that outlives its deadline (`JOTHE_RUN_TIMEOUT_SECS`,
  default 1800; dreaming and other one-off jobs get `JOTHE_TASK_TIMEOUT_SECS`, default
  3600 — both past the 10-minute approval wait) is terminated, then killed, process
  tree and all. `/cancel` does the same on request: Telegram writes a flag in the DB
  (`controls`) and the worker, which polls it about once a second, stops the run.
  Either way the run is finished for good — no retries burned, no blind fresh-session
  retry — and you get a plain note saying it was stopped. In Docker the worker hangs
  up on the runner, whose heartbeat then kills the silent claude on its side.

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

`mcp_server.py` is a ~400-line stdlib JSON-RPC server (`initialize`, `tools/list`,
`tools/call`) with two transports:

- **HTTP** (Docker): the worker serves `POST /mcp`; Claude in the runner calls it. The run's
  batch id, and so the channel, rides in an `X-Jothe-Batch` header. A random token, new on
  every worker start and passed only inside `--mcp-config`, keeps other containers out.
- **stdio** (without Docker): Claude launches it per run; `JOTHE_BATCH_ID` says which run.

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
<summary><b>Containers: telegram, worker, runner, backup</b></summary>

<br>

|  | Claude login | Telegram token | GitHub token | jothe.db | internet | memory/ | history/ |
|---|---|---|---|---|---|---|---|
| **telegram** | – | ✓ | – | ✓ | ✓ | – | – |
| **worker** | – | – | – | ✓ | **–** | rw | rw |
| **runner** | ✓ | – | – | – | ✓ | rw | **read-only** |
| **backup** | – | – | ✓ | – | ✓ | read-only | read-only |

**Runner.** The only image with Claude Code, and it holds only `runner.py`, `jothe_core.py`
and `memory.py`. It listens on a Unix socket in a volume that only the worker also mounts:

```
worker → runner   {"args": [...]}\n, then raw stdin   (half-close = stdin EOF)
runner → worker   {"stdout": "..."}\n  {"stderr": "..."}\n  {"exit": 0}\n
```

The worker sends arguments only: the runner picks `HOME`, the login and the binary, and
refuses `--dangerously-skip-permissions`. If the worker disconnects, claude is killed.

**Enforced by Docker, not by prompts:**
- `history/`, `CLAUDE.md` and `skills/` are mounted read-only in the runner, so the agent can't
  rewrite its record or its own rules even if a permission rule were wrong.
- The worker's network is `internal`: no route to the internet.
- `jothe.db` is on a named volume, not a Mac folder: SQLite's WAL locking needs a real local
  disk, and telegram and worker share it.
- Claude Code is pinned by the image (auto-update off). `docker compose build --no-cache runner`
  updates it.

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
git or shell access, so it can't rewrite history. `data/history/` is a git repo too, with
plain hourly commits ("History up to 2026-11-30 14:00").

```bash
git -C data/memory log -p          # every memory change
git -C data/memory revert <sha>    # undo one
git -C data/history log --stat     # when the logs grew
```

</details>

<details>
<summary><b>Backups</b></summary>

<br>

Optional. The `backup` container pushes `data/memory` and `data/history` to two **private**
GitHub repos, about a minute after each hourly commit:

```
worker (no internet)          backup (internet, GitHub token)          GitHub (private)
  hourly: git commit  ──▶  data/memory  (ro)  ── push ──▶  <you>/jothe-memory
                      ──▶  data/history (ro)  ── push ──▶  <you>/jothe-history
```

- It's the only container with the token. The worker can't push (no internet), and the
  runner, where Claude runs, never sees it.
- It mounts both folders read-only: it can push, not change anything.
- The token is fine-grained: **Contents: Read and write** on those two repos and nothing else.
  It's sent as an HTTP header from the environment, never in a URL, a command line or a file.
- No token: the container idles and logs "Off".

**Turn it on.** Create two empty private repos, `jothe-memory` and `jothe-history`. Then
create a [fine-grained token](https://github.com/settings/personal-access-tokens/new?name=Jothe+backup&contents=write)
with *Only select repositories* → those two, and *Contents: Read and write*. Run `./setup`
and paste it at step 4. Setup checks that both repos exist, are private, and that the token
can push to them, then saves `GITHUB_BACKUP_TOKEN` and `GITHUB_BACKUP_OWNER` in `.envrc`.

**Check it.** `docker compose logs backup` shows each push.

**Restore** (new machine, or lost data). Before the first start, so nothing new gets committed:

```bash
git clone https://github.com/Dhanush-K-Gowda/jothe-ai.git && cd jothe-ai
mkdir -p data
git clone https://github.com/<you>/jothe-memory.git  data/memory
git clone https://github.com/<you>/jothe-history.git data/history
./setup                       # tokens, chat id, timezone; backup token again at step 4
```

On a Linux server run `./setup` as root, or `sudo chown -R 1000:1000 data` afterwards.
The token expires on the date you chose; when it does, pushes fail in the log. Make a new
one and paste it at step 4.

To roll back one bad change instead, use `git -C data/memory revert <sha>` (see above).

</details>

<details>
<summary><b>Files you send</b></summary>

<br>

```
photo / PDF / text ──▶ telegram: getFile + download ──▶ data/uploads/2026-11-30/080832-photo.jpg
                                                         │
event: "<your caption>\n\n[Attached: <path> · image/jpeg · 120 KB]"   ──▶ Jothe opens it with Read
```

- Telegram lets bots download up to 20 MB; bigger files get a reply saying so.
- File names are cleaned up (no slashes, quotes or shell characters) but other scripts like
  Kannada are kept.
- Uploads are read-only for Jothe (a `deny` rule, and a `:ro` mount in Docker). It saves
  what matters to memory instead, plus the path.
- `data/uploads/` is git-ignored: your files never go in the repo.

</details>

<details>
<summary><b>Permissions and approvals</b></summary>

<br>

Every tool call is checked against `data/agent-home/.claude/settings.json`:

```json
{
  "permissions": {
    "allow": [],
    "ask":  ["mcp__jothe__cancel_timer", "WebFetch", "WebSearch"],
    "deny": ["Bash", "NotebookEdit"]
  }
}
```

| Rule | What happens |
|---|---|
| `allow` (plus memory read/write and Jothe's own tools, given by the worker) | runs |
| `deny` | refused; you're never asked |
| `ask`, or on no list at all | you get the buttons; Jothe waits |

`ask` beats `allow`, and `deny` beats both. How the buttons work:

```
claude ── wants cancel_timer ──▶ Claude Code sees "ask" ──▶ calls mcp__jothe__approve (--permission-prompt-tool)
                                                               │  worker: approvals row + outbox row
Telegram ◀── "🔐 Jothe wants to use cancel_timer" [✅ Approve] [❌ Deny]
   tap ──▶ telegram: callback_query ──▶ approvals.status = allowed | denied
                                                               │  approve() sees it (polls every 1s)
claude ◀── {"behavior":"allow"} / {"behavior":"deny"} ─────────┘
```

- No tap within 10 minutes counts as Deny. Approvals left over from before a restart expire.
- Only taps from your chat count, and the first tap wins.
- The model can't call `approve` itself (it's on its deny list), so it can't flood you.
- `settings.json` is mounted read-only in the runner and Jothe can't edit it. The runner also
  refuses `--settings`, `--setting-sources`, `--permission-mode` and `--dangerously-skip-permissions`,
  so the worker can't swap the rules.
- Change the lists, then `docker compose restart runner`. Tool names: `Bash(git push:*)`,
  `WebFetch(domain:example.com)`, `mcp__jothe__<tool>`.

</details>

## Project layout

```
jothe_core.py      install Claude, sessions, run_turn (batch + steering), run_task
runner.py          runs claude for the worker over a Unix socket (runner container)
worker.py          the loop: timers → claim → run → outbox → history
db.py              SQLite: events, outbox, timers, approvals
telegram.py        Telegram receiver + sender, file downloads, approval buttons
console.py         terminal sender
enqueue.py         send a message from the CLI
run_claude.py      one-off prompt, no queue
mcp_server.py      Jothe's tools for Claude (JSON-RPC over HTTP or stdio)
cron.py            5-field cron parser
memory.py          memory loading, limits, index rule, git
history.py         daily conversation log with masking
dream.py           nightly memory consolidation
commit.py          hourly commits of memory and history
backup.py          pushes them to your private GitHub repos (backup container)
setup              guided setup: checks Docker, asks, writes .envrc, starts everything
onboarding/        the setup wizard: terminal + --web page (wizard.py, wizard.html)
ONBOARDING.md      step-by-step guide for non-coders
Dockerfile         two images: base (telegram, worker, backup) and runner (+ Claude Code)
compose.yaml       the four containers, their volumes, networks and tokens

data/
├── agent-home/.claude/
│   ├── CLAUDE.md               who Jothe is, how it keeps memory      (in git)
│   ├── settings.json           allow / ask / deny rules for tools      (in git)
│   └── skills/dreaming/        the dreaming skill                      (in git)
├── memory/                     long-term memory, its own git repo      (personal)
├── history/                    daily logs, its own git repo            (personal)
├── uploads/                    files you sent on Telegram              (personal)
└── jothe.db                    queue, outbox, timers  (personal; Docker: jothe_state volume)
```

## Configuring the agent

`data/agent-home/.claude/` is the agent's user-level Claude Code config: `CLAUDE.md`,
skills, subagents, slash commands, and `settings.json`. The worker grants its MCP tools,
its memory folder, and read access to history and uploads; `settings.json` decides
everything else (see *Permissions and approvals*). To stop being asked about web searches:

```json
{ "permissions": { "allow": ["WebSearch"], "ask": ["mcp__jothe__cancel_timer", "WebFetch"], "deny": ["Bash", "NotebookEdit"] } }
```

## Troubleshooting

| Symptom | Fix |
|---|---|
| `required variable … is missing a value` | `.env` → `.envrc` symlink missing, or the token isn't in `.envrc`. Run `./setup`. |
| Setup says something else is reading the bot's messages | Another copy of setup, or a Jothe telegram container outside this folder, is polling the same bot. Stop it and run `./setup` again. |
| `runner not reachable at /run/jothe/runner.sock` | The runner container is down: `docker compose ps`, `docker compose logs runner`. |
| Claude says the `jothe` MCP server failed (401) | Something other than the worker's main process started the run (e.g. `docker compose exec worker python3 -c "…run_task…"`): the token is per worker process. Go through the queue (`enqueue.py`). |
| `Not logged in · Please run /login` | `CLAUDE_CODE_OAUTH_TOKEN` missing from `.envrc`. |
| `.envrc:2: command not found` | The token wrapped onto two lines. Rewrite it with the `printf … pbpaste` command. |
| `CERTIFICATE_VERIFY_FAILED` (python.org Python on macOS) | Run *Install Certificates.command*, or `pip install --user certifi` and `export SSL_CERT_FILE=$(python3 -m certifi)` in `.envrc`. |
| No approval buttons, Jothe waits 10 min then gives up | The telegram container is down, or the run came from the terminal: buttons only go to Telegram. |
| `backup: … push failed` in the logs | Token expired or lost access, or a repo was renamed. Make a new token and run `./setup`. "rejected (fetch first)": the GitHub repo has commits your copy doesn't (e.g. made on github.com); don't edit the backup repos by hand. |
| Telegram message ignored | Your chat id isn't `TELEGRAM_ALLOWED_CHAT_ID`; the log prints the right one. |
| `'claude' was not found` after install (no Docker) | Add `~/.local/bin` to `PATH`. |

## Design choices

- **SQLite + single worker (`BEGIN IMMEDIATE`) instead of Redis/Celery:** one user, one conversation, zero external broker dependencies; events are marked `done` and the `outbox` reply is written in one transaction so crashes cannot drop or duplicate replies.
- **Plain markdown + grep instead of a vector DB:** memory stays readable, diffable, and version-controlled in git with hourly commits; nightly dreaming consolidates and prunes notes so index + grep remains fast and deterministic.
- **Isolated containers over a Unix socket instead of one process:** `runner` holds only the Claude login (no DB, no Telegram token), `worker` has no internet access (`internal: true`), `telegram` holds only the bot token, and `backup` holds only a token scoped to the two backup repos.
- **Harness-owned control plane (`/cancel`, `/status`, `/cost`, deadlines):** run deadlines, retry backoff, and idempotent outbox delivery live outside Claude so the assistant stays controllable even when a run hangs.

## Limits

- No semantic search: an index plus grep works while memory is small, and the size limits keep it small.
- One worker, one person. Timers and dreams wait for the current run to finish
  (but a run is deadline-bounded, and `/cancel` stops it).
- Memory saved during the day can be untidy until that night's dream.
- Telegram: text, photos, PDFs and text files. No voice notes yet.
- Approvals only work on Telegram. A run started from the terminal waits 10 minutes, then gets a no.

## Credits

- Dreaming is inspired by Anthropic's
  [The components of agent memory](https://www.anthropic.com/research/components-of-agent-memory).
- The *Build Self-Improving Always-On Agents* talk, and
  [neural-agent](https://github.com/avbiswas/neural-agent), whose dreaming skill, memory
  layout and guided setup (`./setup`, terminal or web, checked as you go) Jothe adapts.

## License

[MIT](LICENSE)

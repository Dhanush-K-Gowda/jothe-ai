# Kova (temp name)

A small Python wrapper that runs Claude Code headless (`claude -p`) as an isolated agent
with its own config, skills, and plugins, separate from your personal `~/.claude`.

It is equivalent to:

```bash
HOME=$PWD/data/agent-home claude -p "your prompt"
```

## Files

| File | Role |
|---|---|
| `kova_core.py` | Shared logic: install Claude, sessions, `ask()`, `run_turn()` (batch + steering) |
| `run_claude.py` | Run one prompt directly, no queue |
| `db.py` | SQLite inbox (`events`) and `outbox` in `data/kova.db` |
| `enqueue.py` | Add a message to the inbox |
| `worker.py` | Loop forever: claim pending events, run Claude, put the reply in the outbox |
| `console.py` | The cli channel's sender: watch the outbox and print replies |
| `telegram.py` | Telegram source + sender: bot messages in, outbox replies out |
| `mcp_server.py` | MCP server giving Claude Kova's own tools: timers, schedules, `send_message` |
| `cron.py` | Small 5-field cron parser (stdlib) for schedules |

## Inbox, worker, outbox

```
enqueue.py ─▶ events (inbox) ─▶ worker.py ─▶ claude ─▶ outbox ─▶ console.py
```

```bash
source .envrc
python3 worker.py                              # terminal 1, keep running
python3 console.py                             # terminal 2, shows replies as they arrive

python3 enqueue.py "summarize the logs"        # terminal 3
python3 enqueue.py "what's 2+2" --wait         # or block and print the reply right here
python3 enqueue.py "hard one" --model opus
```

### `events` (inbox)

`id, source, message, status, error, attempts, model, session_id, batch_id, kind,
created_at, started_at, finished_at` (times are UTC). No replies here.

```
pending -> processing -> done
                      -> pending   (error, attempts < 3: retried)
                      -> failed    (3 attempts used up)
```

- The worker claims events (`pending` -> `processing`) inside a `BEGIN IMMEDIATE`
  transaction, so an event can't be picked twice.
- On startup, anything still `processing` was interrupted (crash, Ctrl-C) and is reset to
  `pending`. That's only safe with **one worker**.
- Ctrl-C or SIGTERM stops the worker cleanly.
- `source` is free text (only `cli` for now). Integrations add rows with their own source.
- Everything shares one global conversation: it's a personal assistant (see Sessions).

### `outbox`

`id, channel, text, status, batch_id, error, created_at, sent_at`

```
pending -> sent | failed
```

- One run gives **one** outbox row per channel, not one per event. A burst of 3 cli
  messages gives 1 reply.
- Marking events `done` and inserting the outbox row happen in one transaction, so a
  crash can't leave finished events without a reply.
- `batch_id` links a reply to the events it answered.
- Each channel has a sender that delivers its pending rows and marks them `sent`.
  For `cli` that's `console.py` (or `enqueue.py --wait`). Telegram etc. get their own later.
- `python3 console.py --once` prints what's pending and exits; `--once --peek` doesn't mark
  rows as sent.

### Batching and steering

```
batch:     [msg1, msg2, msg3] ──▶ start claude ──▶ reply
steering:  msg1 ──▶ start claude ──▶ working... ◀── msg2 ──▶ adjusts ──▶ reply
```

Kova is a personal assistant, so all chat messages are yours and a burst is one thought.

- **Batch**: chat messages already pending when a run starts are joined into one prompt
  ("The user sent several messages. Answer them together: ...").
- **Steering**: the run uses `--input-format stream-json` with stdin kept open. About once a
  second the worker claims new chat messages and writes them into the running claude
  process. Claude picks them up at its next step and can change direction.
- On the first `result`, stdin closes. Later messages wait for the next run.
- **One reply per run**: all the run's events share a `batch_id` and one outbox reply.
- A failed run retries all its events together.
- `kind` column: `chat` events merge and steer. Future non-chat events (timers, memory jobs)
  will run alone.

Inspect the queue:

```bash
sqlite3 -box data/kova.db \
  "select id, source, status, batch_id, substr(message,1,40) msg from events order by id desc limit 20"
sqlite3 -box data/kova.db \
  "select id, channel, status, batch_id, substr(text,1,40) text from outbox order by id desc limit 20"
```

## Telegram

`telegram.py` is both the telegram **source** (messages go into `events`) and the
telegram **sender** (replies come from `outbox`), in one process:

```
Telegram ──getUpdates──▶ receiver thread ──▶ events (source='telegram')
                                                 │ worker.py
Telegram ◀──sendMessage── sender loop ◀── outbox (channel='telegram')
```

### Connect it

1. **Create a bot**: in Telegram, open **@BotFather**, send `/newbot`, pick a name and a
   username ending in `bot`. BotFather replies with a token like `123456:ABC-...`.
2. **Save the token** (copy it first; this avoids line-wrap problems):
   ```bash
   printf 'export TELEGRAM_BOT_TOKEN=%s\n' "$(pbpaste | tr -d '[:space:]')" >> .envrc
   ```
3. **Find your chat id**: run `python3 telegram.py`, then send your bot any message.
   The log prints `Ignored message from unauthorized chat 123456789 ...`.
4. **Allow only you**:
   ```bash
   echo 'export TELEGRAM_ALLOWED_CHAT_ID=123456789' >> .envrc
   ```
5. **Run it** (restart telegram.py so it picks up the new values):
   ```bash
   python3 worker.py      # terminal 1
   python3 telegram.py    # terminal 2
   ```
   Then message your bot. You'll see "typing...", then the reply threaded under your message.

### Behaviour

- Only `TELEGRAM_ALLOWED_CHAT_ID` is served. Anyone can find a bot by its username, and
  Kova has tool access to your machine.
- Long polling: `getUpdates` waits up to 25s for new messages, so replies are near-instant
  without spamming the API. The last update id is saved in `data/telegram_offset`, so a
  restart doesn't re-enqueue messages.
- Telegram and cli messages share the global conversation and can batch or steer each other.
  A run that answered both gets one outbox row per channel.
- Replies are sent as plain text, split at Telegram's 4096-char limit.
- Send errors: network or 5xx errors are retried; 4xx errors mark the outbox row `failed`.
- Text only for now. `/start` gets a greeting.
- 👀 reaction on your message once the worker picks it up (batched or steered).

## Tools: timers and schedules (MCP)

```
claude ──stdio JSON-RPC──▶ mcp_server.py ──▶ timers table / outbox
worker, every tick: due timers ──▶ events (kind='timer') ──▶ normal run ──▶ outbox
```

Every run, the worker starts claude with `--mcp-config` pointing at `mcp_server.py` and
`--allowedTools mcp__kova` (pre-approved, since `-p` can't ask). Claude launches the
server itself; `KOVA_BATCH_ID` in its env tells it which run (and so which channel) it serves.

| Tool | What it does |
|---|---|
| `send_message(text)` | Outbox row right now: progress updates mid-run ("on it…") |
| `set_followup(note, in_minutes \| at, model?)` | One-shot timer. `at` = local `YYYY-MM-DD HH:MM` |
| `create_schedule(cron, prompt, model?)` | Repeating job, 5-field cron in local time (`0 9 * * 1-5`) |
| `list_timers()` | Active timers with ids and next run |
| `cancel_timer(timer_id)` | Stop one |

Just ask in chat: "remind me in 20 min to stretch", "every weekday at 9 send me a plan for the day".

- When a timer fires, the worker turns it into an event with `kind='timer'` and
  `source` = the channel that set it, so the reply goes back there, and `model` = the
  timer's model (NULL = default sonnet).
- `once` timers become `done`; `cron` ones move `next_fire_at` forward. Times are stored in UTC.
- Timers only fire between runs (a long run delays them) and only while the worker runs.
  If the worker was down, a missed schedule runs once on restart, not once per missed slot.
- The server is hand-rolled JSON-RPC: `initialize`, `tools/list`, `tools/call`. Tool
  mistakes come back as `isError: true` results so Claude can fix the call.

```bash
sqlite3 -header -column data/kova.db \
  "SELECT id, kind, cron, model, status, datetime(next_fire_at,'localtime') AS next, channel, prompt FROM timers"
```

## What `run_claude.py` does

1. Checks the OS (macOS or Linux only).
2. Looks for `claude` on `PATH`, then in `~/.local/bin/claude`.
3. If it's missing, downloads and runs the official installer (`https://claude.ai/install.sh`).
4. Runs `claude -p "<prompt>" --model sonnet` with `HOME` set to `data/agent-home`, so Claude loads
   the agent's own `.claude/` config instead of yours.
5. Exits with Claude's exit code. Script logs go to stderr, Claude's answer to stdout.

## Setup

### 1. Create an auth token

With a fake `HOME`, the agent can't see your normal login (Keychain / `~/.claude.json`),
so it needs a long-lived token:

```bash
claude setup-token
```

### 2. Save it to `.envrc`

Copy the token, then write it in a way that can't wrap across lines:

```bash
printf 'export CLAUDE_CODE_OAUTH_TOKEN=%s\n' "$(pbpaste | tr -d '[:space:]')" > .envrc
```

Check it:

```bash
wc -l .envrc   # must be 1
source .envrc
echo "${CLAUDE_CODE_OAUTH_TOKEN:0:14}... (${#CLAUDE_CODE_OAUTH_TOKEN} chars)"
```

`ANTHROPIC_API_KEY` works instead of the OAuth token too.

### 3. Keep secrets out of git

`.gitignore`:

```
.envrc
data/agent-home/.claude.json
```

## Usage

The agent home and session data are always in `data/` next to the script, wherever you run it from:

```bash
source .envrc
python3 run_claude.py "what is the capital of France?"

# prompt from stdin
echo "summarize this" | python3 run_claude.py

# extra flags for claude go after --
python3 run_claude.py "list files" -- --output-format json
python3 run_claude.py "show git status" -- --allowedTools "Bash(git *)"

# model defaults to sonnet; override with --model
python3 run_claude.py "hard question" --model opus

# use a different agent home
python3 run_claude.py "hi" --home /path/to/other-agent-home

# answer only, no script logs
python3 run_claude.py "hi" 2>/dev/null
```

## Sessions

There is one global conversation, stored in `data/`:

| File | Contents |
|---|---|
| `data/session.json` | current `session_id`, `model`, `cwd`, `last_used` |
| `data/history.jsonl` | text-only log: one `{prompt, reply}` per message, no tool calls |

On each message:

- **Resume** (`--resume <session_id>`) if the model and folder are the same as last time
  and the last message was less than 60 minutes ago.
- **Otherwise start a new session**, seeded through `--append-system-prompt` with the last 10
  prompt/reply pairs (replies trimmed to 1500 chars). This happens when the model
  changes, the folder changes (Claude stores sessions per folder, so `--resume` can't find
  them from elsewhere), more than 60 minutes have passed, or you pass `--new`.
- If a resume fails, the script retries once as a new, seeded session.

Tunables at the top of `run_claude.py`: `RESUME_WINDOW_SECS`, `CONTEXT_PAIRS`, `MAX_REPLY_CHARS`.

Wipe all memory: `rm data/session.json data/history.jsonl`.

Replies come back via `--output-format json`, so output appears when the run finishes,
not streamed.

## Configuring the agent

Everything under `data/agent-home/.claude/` is the agent's user-level config:

```
data/agent-home/
├── .claude.json               # account/state (created by Claude, don't commit)
└── .claude/
    ├── CLAUDE.md              # agent instructions / persona
    ├── settings.json          # permissions, hooks, enabledPlugins
    ├── skills/<name>/SKILL.md # skills
    ├── agents/                # subagents
    └── commands/              # slash commands
```

The working directory isn't changed, so the agent operates on whatever folder you run the
script from, and that folder's project-level `.claude/` / `CLAUDE.md` / `.mcp.json` load too.

### Permissions

`-p` mode is non-interactive, so tools that need approval won't run. Allow them up front in
`data/agent-home/.claude/settings.json`:

```json
{
  "permissions": {
    "allow": ["Read", "Bash(git *)"]
  }
}
```

or per run with `-- --allowedTools ...`.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `Not logged in · Please run /login` | Token not set. `source .envrc` in this terminal. |
| `.envrc:2: command not found: ...` | Token was split across two lines. Rewrite `.envrc` with the `pbpaste` command above. |
| `Install finished but 'claude' was not found` | Add `~/.local/bin` to `PATH`. |
| Agent ignores your skills | Check they're under `data/agent-home/.claude/`, and that you ran the script from the project folder. |

To compare against a normal run:

```bash
HOME=$PWD/data/agent-home claude -p "hi" --debug 2>&1 | grep -iE "auth|config" | head
```

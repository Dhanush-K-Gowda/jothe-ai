# Set up your own Jothe

You'll end up with a personal assistant you message on Telegram. It runs all the time
on your computer or on a small server, remembers what you tell it, reminds you of things,
reads the photos and PDFs you send, and asks before doing anything risky. Only you can
talk to it.

It takes about 15 minutes. You don't need to know how to code: you'll copy a few
commands and paste two keys.

## Before you start

| | What for | Cost |
|---|---|---|
| **Claude** (Pro or Max) | the brain | your subscription; Jothe uses its limits |
| **Telegram** on your phone | how you talk to it | free |
| **A server** (only if it should run when your computer is off) | see Option B | a few dollars a month |

## Option A: run it on your computer

Works on macOS and Linux. (Windows through WSL should work too, but hasn't been tested.)

1. **Install Docker.**
   - Mac: [OrbStack](https://orbstack.dev) (small and fast) or
     [Docker Desktop](https://www.docker.com/products/docker-desktop/). Open it once and
     wait until it says it's running.
   - Linux: `curl -fsSL https://get.docker.com | sh`, then
     `sudo usermod -aG docker $USER`, then log out and back in.
2. **Open a terminal.** On a Mac it's the Terminal app.
3. **Download Jothe.** Paste:

       git clone https://github.com/Dhanush-K-Gowda/jothe-ai.git
       cd jothe-ai

   (If the Mac asks to install `git`, click Install, then paste the lines again.)
4. **Run setup:**

       ./setup

   Prefer clicking to typing? Run `./setup --web` and open the link it prints. Same steps.

Jothe runs while your computer is awake and Docker is running. Reminders that come due
while it's asleep are sent when it wakes up.

## Option B: run it on a server (always on)

1. **Rent a server.** Any provider that offers Linux servers (often called a VPS) works.
   Pick **Ubuntu 24.04**, at least **2 GB of RAM**, and a location near you. Note its IP
   address and how to log in as `root`.
2. **Log in** from your laptop's terminal. The `-L` part makes setup's page open in your
   laptop's browser:

       ssh -L 8090:localhost:8090 root@<SERVER-IP>

3. **Install Docker and download Jothe:**

       curl -fsSL https://get.docker.com | sh
       git clone https://github.com/Dhanush-K-Gowda/jothe-ai.git
       cd jothe-ai

4. **Run setup:**

       ./setup

   (or `./setup --web`, and open the link it prints on your laptop).

## What setup asks you

Each answer is checked right away, so a typo can't slip through. Your keys are saved in
`.envrc` in the jothe-ai folder, readable only by you, and never printed on screen.

1. **Claude login.** Jothe needs its own long-lived Claude token. Open a second
   terminal in the same folder and run:

       ./setup token

   It shows a link: open it, log in to Claude, and paste the code back. It then prints a
   token starting with `sk-ant-oat`. Paste that into setup.
   (Already have Claude Code? `claude setup-token` does the same. An API key starting
   with `sk-ant-api` works too.)
2. **Telegram.** On Telegram, open **@BotFather**, send `/newbot`, and choose a name and
   a username ending in `bot`. Paste the token it gives you. Then send your new bot a
   message ("hi"). Setup spots it and replies "✅ Found you". From then on Jothe answers
   only you: anyone can find a bot by its username, but strangers get no reply.
3. **Timezone.** Already guessed; just confirm it (e.g. `Asia/Kolkata`). Reminders like
   "at 6pm" use it.
4. **GitHub backup (optional).** Copies Jothe's memory and chat history to two private
   GitHub repos every hour, so losing the computer doesn't lose them. You need a free GitHub
   account; setup shows what to create (two private repos and a token that can only reach
   them). Press Enter to skip; you can add it later by running `./setup` again.

Then setup starts Jothe. The first start builds everything and takes a few minutes:

    ✓ Jothe is running. Say hi to your bot on Telegram.

## First things to try

- Say **hi** to your bot. You'll see 👀 when it picks your message up, then the answer.
- "Remind me to call mom in 10 minutes."
- "Every weekday at 8, send me a short plan for the day."
- "Remember that I'm vegetarian." Later: "What do you remember about me?"
- "From now on, keep your replies short." (A standing order: it keeps to it.)
- Send it a photo or a PDF, with a question in the caption.
- "Cancel that reminder." You get **✅ Approve** and **❌ Deny** buttons first: Jothe asks
  before anything on its "ask" list.

## Good to know

- **It tidies its memory at night.** At 03:00 it reviews the day and cleans up its notes.
  Send `/dream` to do it now.
- **Its memory is plain text** in `data/memory/` on your machine. You can read and edit
  it. Every hour, any changes are committed to that folder's own git history, so you can
  see what changed and undo it.
- **Not private from the services it uses:** your messages go through Telegram, and
  Claude (Anthropic) processes them.
- **What needs your OK** is listed in `data/agent-home/.claude/settings.json`. After
  changing it, run `docker compose restart runner`. There's no shell: it can't run
  commands on your machine.
- **Change a setting:** run `./setup` again. It keeps what's set unless you replace it.
- **Stop / start:** `docker compose down` / `docker compose up -d` (in the jothe-ai folder).
- **Something's off:** `docker compose logs -f worker` shows what Jothe is doing;
  `docker compose logs telegram` shows the chat side.
- **"Not logged in" in the logs:** the Claude token expired or was revoked. Run
  `./setup token`, then `./setup` and paste the new one.
- **Update Jothe:** `git pull`, then `docker compose up -d --build`.
- **Moving to a new machine with backup on:** see "Backups" in the README; you clone your
  two backup repos into `data/` before running `./setup`.

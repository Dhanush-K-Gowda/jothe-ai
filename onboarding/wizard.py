#!/usr/bin/env python3
"""
Set up Jothe: three questions (and an optional fourth), each checked before anything is
saved, then .envrc is written.

    ./setup            the questions, here in the terminal
    ./setup --web      the same as a page on http://127.0.0.1:8090 (./setup prints the link)

Steps:
    1. Claude login     a long-lived token (sk-ant-oat...) or an API key (sk-ant-api...)
    2. Telegram         the bot token (checked with getMe), then your chat id: you message
                        the bot and we spot it with getUpdates
    3. Timezone         for "remind me at 6pm" (checked with zoneinfo)
    4. GitHub backup    optional: a fine-grained token that can push to two private repos,
                        jothe-memory and jothe-history (checked against GitHub's API)

Writes `export KEY=value` lines to .envrc (mode 600) and links .env -> .envrc, which is
what docker compose reads. Running it again keeps what's set unless you replace it, and
keeps any other lines in .envrc as they are. Secrets are never printed.

Stdlib only. ./setup runs it with your Python if it's 3.9+, otherwise inside Jothe's
base image. It stops the telegram container first: two programs reading one bot's
updates get "409 Conflict".
"""

from __future__ import annotations

import base64
import getpass
import http.server
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

PROJECT = Path(os.environ.get("JOTHE_PROJECT_DIR") or Path(__file__).resolve().parent.parent)
ENVRC = PROJECT / ".envrc"
DOTENV = PROJECT / ".env"
HOST = os.environ.get("SETUP_HOST", "127.0.0.1")   # 0.0.0.0 inside Docker (published on 127.0.0.1 only)
PORT = int(os.environ.get("SETUP_PORT", "8090"))

CLAUDE_KEYS = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY")
CLAUDE_RE = re.compile(r"^sk-ant-(oat|api)\d{2}-[A-Za-z0-9_-]{20,}$")
TELEGRAM_RE = re.compile(r"^\d{5,12}:[A-Za-z0-9_-]{30,}$")
GITHUB_KEYS = ("GITHUB_BACKUP_TOKEN", "GITHUB_BACKUP_OWNER")
GITHUB_RE = re.compile(r"^github_pat_[A-Za-z0-9_]{40,}$")
BACKUP_REPOS = ("jothe-memory", "jothe-history")
TOKEN_URL = ("https://github.com/settings/personal-access-tokens/new?name=Jothe+backup"
             "&description=Push+Jothe%27s+memory+and+history&contents=write")
LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$")


# ---------- .envrc ----------

def read_env() -> dict[str, str]:
    values = {}
    if ENVRC.exists():
        for line in ENVRC.read_text().splitlines():
            m = LINE_RE.match(line)
            if m and not line.lstrip().startswith("#"):
                values[m[1]] = m[2].strip().strip("'\"")
    return values


def write_env(updates: dict[str, str | None]) -> str | None:
    """
    Set (value) or remove (None) keys; every other line stays as it was.
    Written to a temp file created as 600 and renamed, so the tokens are never readable
    by others, not even for a moment. Returns a warning about .env, if any.
    """
    lines = ENVRC.read_text().splitlines() if ENVRC.exists() else [
        "# Jothe's settings, written by ./setup (run it again to change them).",
        "# Secrets: never commit or share this file."]
    out, done = [], set()
    for line in lines:
        m = LINE_RE.match(line)
        key = m[1] if m and not line.lstrip().startswith("#") else None
        if key in updates:
            if updates[key] is not None and key not in done:
                out.append(f"export {key}={updates[key]}")
            done.add(key)
        else:
            out.append(line)
    out += [f"export {k}={v}" for k, v in updates.items() if v is not None and k not in done]

    tmp = ENVRC.with_name(".envrc.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(out) + "\n")
    os.replace(tmp, ENVRC)
    os.chmod(ENVRC, 0o600)
    return link_dotenv()


def link_dotenv() -> str | None:
    """docker compose reads .env; make it point at .envrc."""
    if DOTENV.is_symlink():
        if os.readlink(DOTENV) == ".envrc":
            return None
        return ".env points somewhere else, so docker compose won't see these settings."
    if DOTENV.exists():
        return (".env is a separate file, so docker compose reads it instead of .envrc. "
                "Move it away and run ./setup again.")
    os.symlink(".envrc", DOTENV)
    return None


# ---------- checks ----------

def claude_key(value: str) -> str | None:
    """Which variable this credential belongs in, or None if it doesn't look like one."""
    if not CLAUDE_RE.match(value):
        return None
    return "CLAUDE_CODE_OAUTH_TOKEN" if value.startswith("sk-ant-oat") else "ANTHROPIC_API_KEY"


def claude_updates(value: str) -> dict[str, str | None]:
    """Store it, and drop the other kind so it's clear which one Jothe uses."""
    key = claude_key(value)
    return {k: (value if k == key else None) for k in CLAUDE_KEYS}


class TelegramError(Exception):
    def __init__(self, msg: str, code: int = 0):
        super().__init__(msg)
        self.code = code


def telegram(token: str, method: str, http_timeout: float = 30, **params):
    """
    One Bot API call. Errors never include the URL: it contains the token.
    http_timeout is how long we wait; a `timeout` in params is Telegram's long-poll wait.
    """
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}",
                                 data=json.dumps(params).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=http_timeout) as resp:
            return json.load(resp)["result"]
    except urllib.error.HTTPError as e:
        raise TelegramError(f"Telegram said {e.code}", e.code) from None
    except (urllib.error.URLError, OSError) as e:
        raise TelegramError(f"couldn't reach Telegram ({getattr(e, 'reason', e)})") from None


def check_telegram(token: str) -> str | None:
    """The bot's username if the token works."""
    if not TELEGRAM_RE.match(token):
        return None
    try:
        return telegram(token, "getMe")["username"]
    except TelegramError:
        return None


CONFLICT = ("Something else is reading this bot's messages (Jothe's telegram container, or "
            "another copy of setup). Stop it and try again.")


def skip_old_updates(token: str) -> int:
    """
    Start listening from now: a 'hi' someone sent before isn't proof it's you.
    Returns the offset to pass to find_chat.
    """
    try:
        last = telegram(token, "getUpdates", offset=-1, timeout=0)
    except TelegramError as e:
        raise TelegramError(CONFLICT if e.code == 409 else str(e), e.code) from None
    return last[-1]["update_id"] + 1 if last else 0


def find_chat(token: str, offset: int, seconds: float) -> tuple[str, str] | None:
    """Wait for a private message to the bot. Returns (chat id, their name) or None."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        wait = int(max(1, min(20, deadline - time.monotonic())))
        try:
            updates = telegram(token, "getUpdates", http_timeout=wait + 10, offset=offset,
                               timeout=wait, allowed_updates=["message"])
        except TelegramError as e:
            raise TelegramError(CONFLICT if e.code == 409 else str(e), e.code) from None
        for upd in updates:
            offset = upd["update_id"] + 1
            chat = (upd.get("message") or {}).get("chat", {})
            if chat.get("type") == "private":
                telegram(token, "getUpdates", offset=offset, timeout=0)   # mark it read
                telegram(token, "sendMessage", chat_id=chat["id"],
                         text="✅ Found you. Jothe will only ever answer this chat.")
                return str(chat["id"]), chat.get("first_name") or chat.get("username") or "you"
    return None


def github(token: str, url: str) -> tuple[int, dict]:
    """GET from GitHub with the token. Returns (status, json or {}). Never raises for HTTP."""
    req = urllib.request.Request(url, headers={
        "Authorization": "Basic " + base64.b64encode(f"x-access-token:{token}".encode()).decode(),
        "Accept": "application/vnd.github+json", "User-Agent": "jothe-setup"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = resp.read()
            return resp.status, (json.loads(body) if url.startswith("https://api.") else {})
    except urllib.error.HTTPError as e:
        return e.code, {}
    except (urllib.error.URLError, OSError):
        return 0, {}


def check_github(token: str) -> tuple[str | None, list[str]]:
    """
    (your GitHub username, problems). OK only with no problems: the token works, both
    repos exist, are private, and the token can push to them.
    """
    if not GITHUB_RE.match(token):
        return None, ["That isn't a fine-grained token (they start with github_pat_). A classic "
                      "token can reach every repo you have; make a fine-grained one."]
    code, me = github(token, "https://api.github.com/user")
    if code != 200:
        return None, ["GitHub doesn't accept that token." if code else "Couldn't reach GitHub."]
    login, problems = me["login"], []
    for name in BACKUP_REPOS:
        code, repo = github(token, f"https://api.github.com/repos/{login}/{name}")
        if code != 200:
            problems.append(f"{name}: not found, or the token can't see it. Create it as a private "
                            f"repo (github.com/new) and add it to the token's repositories.")
        elif not repo.get("private"):
            problems.append(f"{name} is public. Make it private first: it holds your memory and chats.")
        # Asking for push access answers 200 only if this token may write to the repo.
        elif github(token, f"https://github.com/{login}/{name}.git/info/refs?service=git-receive-pack")[0] != 200:
            problems.append(f"{name}: the token can read it but not write. Give it "
                            "Contents: Read and write.")
    return login, problems


def guess_tz() -> str:
    for name in (read_env().get("TZ"), os.environ.get("HOST_TZ"), os.environ.get("TZ")):
        if name and check_tz(name):
            return name
    try:   # /etc/localtime -> .../zoneinfo/Asia/Kolkata
        link = os.readlink("/etc/localtime")
        if "zoneinfo/" in link and check_tz(link.split("zoneinfo/", 1)[1]):
            return link.split("zoneinfo/", 1)[1]
    except OSError:
        pass
    return "UTC"


def check_tz(name: str) -> bool:
    if not name or not re.fullmatch(r"[A-Za-z0-9_+\-/]+", name):
        return False
    try:
        ZoneInfo(name)
        return True
    except (ZoneInfoNotFoundError, ValueError):
        return False


def complete(env: dict[str, str]) -> bool:
    return bool((env.get("CLAUDE_CODE_OAUTH_TOKEN") or env.get("ANTHROPIC_API_KEY"))
                and env.get("TELEGRAM_BOT_TOKEN") and env.get("TELEGRAM_ALLOWED_CHAT_ID")
                and env.get("TZ"))


# ---------- terminal ----------

def ask(question: str, default: str = "") -> str:
    answer = input(f"{question}{f' [{default}]' if default else ''}: ").strip()
    return answer or default


def ask_secret(question: str) -> str:
    return getpass.getpass(f"{question} (hidden as you paste): ").strip()


def yes(question: str, default: bool = True) -> bool:
    return ask(f"{question} ({'Y/n' if default else 'y/N'})", "y" if default else "n").lower().startswith("y")


def step(n: int, title: str) -> None:
    print(f"\n── {n}/4  {title} " + "─" * (44 - len(title)))


CLAUDE_HELP = """Jothe needs its own Claude login: a long-lived token from your Pro or Max plan.
  • In a second terminal, in this folder, run:   ./setup token
    (or `claude setup-token` if you already have Claude Code)
  • Open the link it shows, log in, and paste the code back there.
  • It prints a token starting with sk-ant-oat. Copy it.
An API key (sk-ant-api...) works too."""

GITHUB_HELP = f"""Back up Jothe's memory and chat history to two PRIVATE GitHub repos, pushed
about a minute after each hourly commit. Only Jothe's backup container gets the token.
  1. Create two private repos (github.com/new), empty:  {"  and  ".join(BACKUP_REPOS)}
  2. Create a fine-grained token:
       {TOKEN_URL}
     Repository access: Only select repositories -> pick those two.
     Permissions: Contents -> Read and write (the link sets it). Nothing else.
  3. Paste it here. (Enter with nothing skips this step.)"""


def cli() -> bool:
    env, new = read_env(), {}
    print("\njothe · setup\nThree steps and an optional backup. Each answer is checked before anything is saved.")

    step(1, "Claude login")
    if not ((env.get("CLAUDE_CODE_OAUTH_TOKEN") or env.get("ANTHROPIC_API_KEY"))
            and yes("A Claude login is already set. Keep it?")):
        print(CLAUDE_HELP)
        while True:
            value = ask_secret("\nPaste the token")
            if claude_key(value):
                new.update(claude_updates(value))
                print("✓ That's a Claude " + ("token." if value.startswith("sk-ant-oat") else "API key."))
                break
            print("✗ That doesn't look right. Copy the whole line starting with sk-ant-oat (or sk-ant-api).")

    step(2, "Telegram")
    token, bot = env.get("TELEGRAM_BOT_TOKEN"), None
    if token:
        bot = check_telegram(token)
        if not bot:
            print("The bot token in .envrc doesn't work any more (or Telegram can't be reached).")
            token = None
        elif not yes(f"Your bot is @{bot}. Keep it?"):
            token = None
    if not token:
        print("On Telegram, open @BotFather, send /newbot, and pick a name and a username\n"
              "ending in 'bot'. It replies with a token like 123456789:ABC...")
        while True:
            token = ask_secret("Paste the bot token")
            bot = check_telegram(token)
            if bot:
                print(f"✓ Your bot is @{bot}.")
                new["TELEGRAM_BOT_TOKEN"] = token
                break
            print("✗ Telegram doesn't know that token. Copy it again from BotFather.")
    if "TELEGRAM_BOT_TOKEN" in new or not env.get("TELEGRAM_ALLOWED_CHAT_ID"):
        try:
            offset = skip_old_updates(token)
            while True:
                print(f"\nNow open https://t.me/{bot} and send it any message, like \"hi\".\n"
                      "Waiting up to 3 minutes...")
                found = find_chat(token, offset, 180)
                if not found:
                    print("✗ No message came. Run ./setup again when you're ready.")
                    return False
                chat_id, name = found
                if yes(f"Got a message from {name}. Is that you?"):
                    new["TELEGRAM_ALLOWED_CHAT_ID"] = chat_id
                    print("✓ Only you can talk to Jothe.")
                    break
        except TelegramError as e:
            print(f"✗ {e}")
            return False

    step(3, "Your timezone")
    zone = ask("For reminders like \"at 6pm\"", guess_tz())
    while not check_tz(zone):
        zone = ask("✗ Unknown timezone. Use a name like Asia/Kolkata or America/New_York")
    new["TZ"] = zone

    step(4, "GitHub backup (optional)")
    owner = env.get("GITHUB_BACKUP_OWNER")
    keep = bool(env.get("GITHUB_BACKUP_TOKEN") and owner) and \
        yes(f"Backup to github.com/{owner} is on. Keep it?")
    if not keep and (yes("Set it up with a new token? (No turns backup off)") if owner else
                     yes("Back up memory and history to private GitHub repos?", default=False)):
        print(GITHUB_HELP)
        while True:
            token = ask_secret("Paste the token")
            if not token:
                break
            login, problems = check_github(token)
            if login and not problems:
                new.update(GITHUB_BACKUP_TOKEN=token, GITHUB_BACKUP_OWNER=login)
                print(f"✓ Backing up to github.com/{login}/{{{','.join(BACKUP_REPOS)}}}.")
                break
            print("✗ " + "\n✗ ".join(problems))
    elif not keep and owner:
        new.update(dict.fromkeys(GITHUB_KEYS))
        print("Backup off.")

    warning = write_env(new)
    print("\n✓ Saved to .envrc (only you can read it).")
    if warning:
        print(f"! {warning}")
        return False
    return True


# ---------- web ----------
# The same steps as a page. Each check is a small JSON call; Finish writes .envrc.
# Only the link printed in the terminal works (it carries KEY), and every POST must send
# KEY in a header, so another website open in your browser can't post to this page.

KEY = secrets.token_urlsafe(16)
PAGE = (Path(__file__).parent / "wizard.html").read_text()


class Wizard(http.server.BaseHTTPRequestHandler):
    pending: dict[str, str | None] = {}   # checked values, written on Finish
    offset = 0                            # getUpdates offset for the chat step

    def _send(self, code: int, body: str, ctype: str = "application/json") -> None:
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", f"{ctype}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _host_ok(self) -> bool:   # blocks DNS rebinding: only our own address
        return self.headers.get("Host") in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")

    def do_GET(self) -> None:
        if not self._host_ok() or self.path != f"/?k={KEY}":
            return self._send(403, "Open the link printed in the terminal.", "text/plain")
        env = read_env()
        state = {"key": KEY,
                 "claude": bool(env.get("CLAUDE_CODE_OAUTH_TOKEN") or env.get("ANTHROPIC_API_KEY")),
                 "telegram": bool(env.get("TELEGRAM_BOT_TOKEN") and env.get("TELEGRAM_ALLOWED_CHAT_ID")),
                 "tz": guess_tz(),
                 "github": env.get("GITHUB_BACKUP_OWNER", "") if env.get("GITHUB_BACKUP_TOKEN") else "",
                 "repos": BACKUP_REPOS, "token_url": TOKEN_URL}
        page = PAGE.replace("/*STATE*/null", json.dumps(state).replace("</", "<\\/"))
        self._send(200, page, "text/html")

    def do_POST(self) -> None:
        if not self._host_ok() or not secrets.compare_digest(self.headers.get("X-Setup-Key", ""), KEY):
            return self._send(403, json.dumps({"ok": False}))
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        except ValueError:
            return self._send(400, json.dumps({"ok": False}))
        value = str(body.get("value", "")).strip()
        cls, answer = type(self), {"ok": False}

        if self.path == "/check/claude":
            if claude_key(value):
                cls.pending.update(claude_updates(value))
                answer = {"ok": True, "kind": "token" if value.startswith("sk-ant-oat") else "API key"}
        elif self.path == "/check/telegram":
            bot = check_telegram(value)
            if bot:
                try:
                    cls.offset = skip_old_updates(value)
                    cls.pending["TELEGRAM_BOT_TOKEN"] = value
                    cls.pending["TELEGRAM_ALLOWED_CHAT_ID"] = None   # new bot: find the chat again
                    answer = {"ok": True, "bot": bot}
                except TelegramError as e:
                    answer = {"ok": False, "error": str(e)}
        elif self.path == "/check/chat":
            token = cls.pending.get("TELEGRAM_BOT_TOKEN")
            try:
                found = find_chat(token, cls.offset, 60) if token else None
            except TelegramError as e:
                found, answer = None, {"ok": False, "error": str(e)}
            if found:
                cls.pending["TELEGRAM_ALLOWED_CHAT_ID"] = found[0]
                answer = {"ok": True, "name": found[1]}
        elif self.path == "/check/tz":
            if check_tz(value):
                cls.pending["TZ"] = value
                answer = {"ok": True}
        elif self.path == "/check/github":
            if body.get("off"):
                cls.pending.update(dict.fromkeys(GITHUB_KEYS))
                answer = {"ok": True}
            else:
                login, problems = check_github(value)
                if login and not problems:
                    cls.pending.update(GITHUB_BACKUP_TOKEN=value, GITHUB_BACKUP_OWNER=login)
                    answer = {"ok": True, "owner": login}
                else:
                    answer = {"ok": False, "error": " ".join(problems)}
        elif self.path == "/finish":
            merged = {**read_env(), **cls.pending}
            merged = {k: v for k, v in merged.items() if v is not None}
            if complete(merged):
                warning = write_env(cls.pending)
                answer = {"ok": not warning, "error": warning}
                if not warning:
                    threading.Thread(target=self.server.shutdown).start()
            else:
                answer = {"ok": False, "error": "Some steps aren't done yet."}
        else:
            return self._send(404, json.dumps({"ok": False}))
        self._send(200, json.dumps(answer))

    def log_message(self, *args) -> None:
        pass   # quiet: and request lines would include the key


def web() -> bool:
    server = http.server.ThreadingHTTPServer((HOST, PORT), Wizard)
    print(f"\nOpen this link in your browser:\n\n    http://127.0.0.1:{PORT}/?k={KEY}\n\n"
          f"(On a server: log in with  ssh -L {PORT}:localhost:{PORT} ...  so the link works "
          "on your laptop.)\nCtrl-C cancels; nothing is saved until you press Finish.")
    try:
        server.serve_forever()   # until Finish
    except KeyboardInterrupt:
        print("\nCancelled. Nothing was saved.")
        return False
    print("✓ Saved to .envrc (only you can read it).")
    return True


if __name__ == "__main__":
    try:
        ok = web() if "--web" in sys.argv else cli()
    except (KeyboardInterrupt, EOFError):
        print("\nCancelled. Nothing was saved.")
        ok = False
    sys.exit(0 if ok else 1)

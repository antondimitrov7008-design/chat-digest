#!/usr/bin/env python3
"""
Daily chat digest. Runs on your own computer (no server needed).
It talks to four services: Slack and GroupMe (to read yesterday's messages), the Claude API
(to write the summaries) and Gmail's SMTP server (to email you the result).
Everything is also saved locally in the ./digests folder.
"""
import datetime as dt
import html as html_lib
import json
import os
import re
import smtplib
import ssl
import sys
import time
import traceback
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from urllib.parse import quote

import requests

BASE = Path(__file__).parent
MODEL = "claude-sonnet-5-5"
MAX_CHARS = 300_000  # cap per chat sent to Claude (keeps the most recent messages)


def load_env():
    env_file = BASE / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def scrub(text):
    """Hide secret keys if they ever show up inside an error message."""
    text = str(text)
    for key in ("SLACK_TOKEN", "GROUPME_TOKEN", "ANTHROPIC_API_KEY", "GMAIL_APP_PASSWORD"):
        value = os.environ.get(key)
        if value:
            text = text.replace(value, "[hidden]").replace(value.replace(" ", ""), "[hidden]")
    return text


def log(message):
    """Print a message and also append it to digests/run-log.txt (useful for the 7 AM scheduled run)."""
    message = scrub(message)
    print(message)
    try:
        folder = BASE / "digests"
        folder.mkdir(exist_ok=True)
        with open(folder / "run-log.txt", "a", encoding="utf-8") as f:
            f.write(f"[{dt.datetime.now():%Y-%m-%d %H:%M:%S}] {message}\n")
    except OSError:
        pass


def wait_for_internet(max_wait=600):
    """After the laptop wakes from sleep, Wi-Fi can take a minute to reconnect."""
    start = time.time()
    while True:
        try:
            for url in ("https://slack.com", "https://api.groupme.com", "https://api.anthropic.com"):
                requests.get(url, timeout=5)
            if time.time() - start > 5:
                log(f"Internet came back after {int(time.time() - start)} seconds.")
            return
        except requests.RequestException:
            if time.time() - start > max_wait:
                log("No internet connection after waiting; continuing anyway.")
                return
            time.sleep(10)


# ---------------------------------------------------------------- Slack
def slack(method, **params):
    r = requests.get(
        f"https://slack.com/api/{method}",
        headers={"Authorization": f"Bearer {os.environ['SLACK_TOKEN']}"},
        params=params,
        timeout=30,
    )
    if r.status_code == 429:
        time.sleep(int(r.headers.get("Retry-After", 5)))
        return slack(method, **params)
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"Slack {method} failed: {data.get('error')}")
    return data


def slack_paginate(method, key, **params):
    cursor = None
    while True:
        extra = {"cursor": cursor} if cursor else {}
        data = slack(method, **params, **extra)
        yield from data.get(key, [])
        cursor = data.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            break


def fetch_slack(since, until):
    users = {}
    for u in slack_paginate("users.list", "members", limit=200):
        profile = u.get("profile", {})
        users[u["id"]] = profile.get("display_name") or u.get("real_name") or u["name"]

    def clean(text):
        return re.sub(r"<@(\w+)>", lambda m: "@" + users.get(m.group(1), "someone"), text)

    chats = {}
    for ch in slack_paginate(
        "users.conversations", "channels",
        types="public_channel,private_channel", exclude_archived="true", limit=200,
    ):
        msgs = []
        for m in slack_paginate(
            "conversations.history", "messages", channel=ch["id"], oldest=since, latest=until, limit=200
        ):
            if m.get("subtype") in {"channel_join", "channel_leave"}:
                continue
            text = clean(m.get("text", "")).strip()
            if text:
                who = users.get(m.get("user"), m.get("username", "someone"))
                msgs.append((float(m["ts"]), who, text))
        if msgs:
            chats[("slack", ch["name"])] = sorted(msgs)
    return chats


# -------------------------------------------------------------- GroupMe
def fetch_groupme(since, until):
    token = os.environ["GROUPME_TOKEN"]
    api = "https://api.groupme.com/v3"
    r = requests.get(f"{api}/groups", params={"token": token, "per_page": 100}, timeout=30)
    r.raise_for_status()
    chats = {}
    for group in r.json()["response"]:
        msgs, before, done = [], None, False
        while not done:
            params = {"token": token, "limit": 100}
            if before:
                params["before_id"] = before
            resp = requests.get(f"{api}/groups/{group['id']}/messages", params=params, timeout=30)
            if resp.status_code == 304 or not resp.content:
                break
            resp.raise_for_status()
            batch = resp.json()["response"]["messages"]
            if not batch:
                break
            for m in batch:  # newest first
                if m["created_at"] < since:
                    done = True
                    break
                if m["created_at"] >= until or m.get("system"):
                    continue
                text = (m.get("text") or "").strip()
                if not text and m.get("attachments"):
                    text = "[attachment]"
                if text:
                    msgs.append((float(m["created_at"]), m.get("name", "someone"), text))
            before = batch[-1]["id"]
        if msgs:
            chats[("groupme", group["name"])] = sorted(msgs)
    return chats


# --------------------------------------------------------------- Claude
DETAILED_PROMPT = (
    "You summarize one busy group chat for its member, who wants to catch up without reading it. "
    "Write a detailed but scannable summary in markdown: main discussion topics (with who said what "
    "when it matters), decisions made, action items or questions directed at the reader, deadlines "
    "and dates, and any links or resources shared. Do not invent anything not in the chat."
)
QUIET_PROMPT = (
    "You summarize several quiet group chats. For each chat, write 1-2 short bullets covering the "
    "only important updates. Use the chat name as a bold label. Do not invent anything."
)


def ask_claude(system, content):
    r = requests.post(
        "https://api.anthropic.com/v1/messages",
        headers={
            "x-api-key": os.environ["ANTHROPIC_API_KEY"],
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        json={
            "model": MODEL,
            "max_tokens": 4000,
            "system": system,
            "messages": [{"role": "user", "content": content}],
        },
        timeout=180,
    )
    r.raise_for_status()
    return "".join(b["text"] for b in r.json()["content"] if b["type"] == "text")


def transcript(msgs):
    lines = [
        f"[{dt.datetime.fromtimestamp(ts):%H:%M}] {who}: {text}" for ts, who, text in msgs
    ]
    text = "\n".join(lines)
    return text[-MAX_CHARS:]


# ---------------------------------------------------------------- Email
EMAIL_CSS = """
body { font-family: 'Segoe UI', Arial, sans-serif; color: #222; line-height: 1.55; max-width: 720px; margin: 0 auto; padding: 16px; }
h1 { font-size: 24px; border-bottom: 2px solid #1a3c6e; padding-bottom: 6px; color: #1a3c6e; }
h2 { font-size: 20px; color: #1a3c6e; margin-top: 28px; }
h3 { font-size: 17px; color: #333; margin-top: 22px; }
li { margin-bottom: 4px; }
blockquote { color: #8a1f1f; border-left: 3px solid #8a1f1f; margin-left: 0; padding-left: 10px; }
a { color: #1a5fb4; }
"""


CLAUDE_INTRO = (
    "I've attached the full transcript of my chats from {label}. Please read through the entire "
    "document carefully and tell me when you're ready, then I'll ask you about specific details{focus}."
)


def build_claude_link(label, busy_names):
    """A claude.ai link that opens a new chat with a short prompt pre-filled.
    (The transcript itself is attached to the email, since a link can't hold that much text.)"""
    focus = ""
    if busy_names:
        names = ", ".join(busy_names[:-1]) + (" and " if len(busy_names) > 1 else "") + busy_names[-1]
        focus = f", especially the {names} chats"
    prompt = CLAUDE_INTRO.format(label=label, focus=focus)
    return "https://claude.ai/new?q=" + quote(prompt, safe="")


def build_transcript(chats, busy_keys, label):
    """The complete, untrimmed transcript of every chat, busy chats first."""
    ordered = sorted(chats.items(), key=lambda kv: (kv[0] not in busy_keys, kv[0][1].lower()))
    out = [f"FULL CHAT TRANSCRIPT FOR {label.upper()}", "(times are local)", ""]
    for (service, name), msgs in ordered:
        header = f"CHAT: {name} ({service.capitalize()}), {len(msgs)} messages"
        out += ["=" * len(header), header, "=" * len(header)]
        out += [f"[{dt.datetime.fromtimestamp(ts):%H:%M}] {who}: {text}" for ts, who, text in msgs]
        out.append("")
    return "\n".join(out)


def build_html(markdown_text, claude_link=None):
    import markdown  # pip install markdown

    # Claude indents nested bullets by 2 spaces; this converter needs 4
    if re.search(r"^ {2}([-*]|\d+\.) ", markdown_text, re.M):
        markdown_text = re.sub(
            r"^( +)(?=([-*]|\d+\.) )", lambda m: " " * (len(m.group(1)) * 2), markdown_text, flags=re.M
        )
    body = markdown.markdown(markdown_text, extensions=["extra", "sane_lists", "nl2br"])
    button = ""
    if claude_link:
        button = (
            f'<p><a href="{html_lib.escape(claude_link, quote=True)}" '
            'style="display:inline-block;background:#1a3c6e;color:#ffffff;padding:10px 18px;'
            'border-radius:6px;text-decoration:none;font-weight:600">'
            "Open in Claude to dig into the details</a></p>"
            '<p style="color:#555;font-size:14px;margin-top:-6px">After the chat opens, add the attached '
            "transcript file to it (paperclip or + button) and press send.</p>"
        )
    return f"<html><head><style>{EMAIL_CSS}</style></head><body>{button}{body}</body></html>"


def send_email(subject, markdown_text, label, busy_names, transcript_text, transcript_name):
    """Emails the digest with the full transcript attached. Skipped if no sender details are in .env.
    The sender is a Gmail account (app password); EMAIL_TO is where it lands (e.g. your IU Outlook)."""
    user = os.environ.get("GMAIL_ADDRESS")
    password = os.environ.get("GMAIL_APP_PASSWORD")
    if not user or not password:
        log("Email skipped (no GMAIL_ADDRESS / GMAIL_APP_PASSWORD in .env).")
        return
    link = build_claude_link(label, busy_names)
    msg = MIMEMultipart("mixed")
    msg["Subject"] = subject
    msg["From"] = user
    msg["To"] = os.environ.get("EMAIL_TO", user)
    body = MIMEMultipart("alternative")
    body.attach(MIMEText(markdown_text, "plain", "utf-8"))
    body.attach(MIMEText(build_html(markdown_text, link), "html", "utf-8"))
    msg.attach(body)
    attachment = MIMEText(transcript_text, "plain", "utf-8")
    attachment.add_header("Content-Disposition", "attachment", filename=transcript_name)
    msg.attach(attachment)
    for attempt in range(1, 4):  # retry in case the connection is still waking up
        try:
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=60) as server:
                server.login(user, password.replace(" ", ""))
                server.send_message(msg)
            log(f"Emailed digest to {msg['To']}.")
            return
        except Exception as e:
            log(f"Email attempt {attempt} failed: {e}")
            if attempt == 3:
                raise
            time.sleep(30)


def send_alert(subject, text):
    """A short plain email for when the digest could not be built at all."""
    user = os.environ.get("GMAIL_ADDRESS")
    password = os.environ.get("GMAIL_APP_PASSWORD")
    if not user or not password:
        log("Alert email skipped (no Gmail details in .env).")
        return
    msg = MIMEText(scrub(text), "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = user
    msg["To"] = os.environ.get("EMAIL_TO", user)
    for attempt in range(1, 4):
        try:
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=60) as server:
                server.login(user, password.replace(" ", ""))
                server.send_message(msg)
            log(f"Sent failure alert to {msg['To']}.")
            return
        except Exception as e:
            log(f"Alert attempt {attempt} failed: {e}")
            time.sleep(30)


# ----------------------------------------------------------------- Main
def main():
    load_env()
    wait_for_internet()
    config = json.loads((BASE / "config.json").read_text())
    hours = config.get("hours_back", 24)
    today = dt.date.today()
    if config.get("yesterday", True):  # summarize the whole previous calendar day
        day = today - dt.timedelta(days=1)
        since = dt.datetime.combine(day, dt.time.min).timestamp()
        until = dt.datetime.combine(today, dt.time.min).timestamp()
        label = f"{day:%A %B %d, %Y}"
    else:  # or the last N hours, ending now
        day = today
        until = time.time()
        since = until - hours * 3600
        label = f"the last {hours} hours"
    detailed = {(c["service"].lower(), c["name"].lstrip("#").lower()) for c in config["detailed_chats"]}

    chats, warnings = {}, []
    for name, fetch in (("Slack", fetch_slack), ("GroupMe", fetch_groupme)):
        for attempt in range(1, 6):
            try:
                chats.update(fetch(since, until))
                break
            except Exception as e:  # keep going if one service fails
                if attempt < 5 and isinstance(e, (requests.ConnectionError, requests.Timeout)):
                    log(f"{name}: connection problem, waiting and retrying (attempt {attempt} of 5).")
                    time.sleep(60 * attempt)
                    wait_for_internet()
                    continue
                message = scrub(f"{name} could not be read: {e}")
                warnings.append(message)
                log(f"WARNING: {message}")
                break

    if warnings and not chats:
        # Nothing could be read. Don't claim there were no messages, and don't overwrite
        # a good saved digest with an empty one.
        send_alert(
            f"Chat digest FAILED: {label}",
            f"The digest for {label} could not be built because these services could not be reached:\n\n"
            + "\n".join(f"- {w}" for w in warnings)
            + "\n\nTo try again, run: python digest.py",
        )
        return 1

    busy = {k: v for k, v in chats.items() if (k[0], k[1].lstrip("#").lower()) in detailed}
    quiet = {k: v for k, v in chats.items() if k not in busy}

    out = [f"# Chat digest for {label}", ""]
    out += [f"> Warning: {w}" for w in warnings]

    if busy:
        out.append("## Busy chats")
        for (service, name), msgs in busy.items():
            out += [f"### {name} ({service.capitalize()}, {len(msgs)} messages)", ""]
            out += [ask_claude(DETAILED_PROMPT, f"Chat: {name}\n\n{transcript(msgs)}"), ""]

    if quiet:
        out.append("## Everything else")
        body = "\n\n".join(
            f"=== {name} ({service}) ===\n{transcript(msgs)}" for (service, name), msgs in quiet.items()
        )
        out += [ask_claude(QUIET_PROMPT, body), ""]

    if not busy and not quiet:
        out.append(f"No messages found for {label}.")

    digest = "\n".join(out)
    folder = BASE / "digests"
    folder.mkdir(exist_ok=True)
    path = folder / f"digest-{day.isoformat()}.md"
    path.write_text(digest, encoding="utf-8")
    print(digest)
    print(f"\nSaved to {path}")
    transcript_text = build_transcript(chats, set(busy), label)
    transcript_name = f"transcript-{day.isoformat()}.txt"
    (folder / transcript_name).write_text(transcript_text, encoding="utf-8")
    print(f"Saved full transcript to {folder / transcript_name}")
    try:
        busy_names = [name for (_, name) in busy]
        subject = f"Chat digest: {label}" + (" (some chats could not be read)" if warnings else "")
        send_email(subject, digest, label, busy_names, transcript_text, transcript_name)
    except Exception as e:  # the digest is already saved, so don't crash
        log(f"Could not send email: {e}")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        log("CRASH:\n" + traceback.format_exc())
        raise

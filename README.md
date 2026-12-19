# Chat Digest

A small agent that reads my Slack and GroupMe chats every morning and emails me what happened yesterday.

## Why I built it

I joined several finance clubs, each with its own group chat across several platforms. Reading every message wasn't time-efficient, I kept missing details, and some macro discussions were far beyond what I understood. This gives me a short summary each morning, and a way to dig into the details of the busy chats.

## What it does

1. Fetches yesterday's messages from Slack and GroupMe.
2. Chats listed in `config.json` ("busy chats") each get a detailed summary: main topics, who said what, decisions, action items, deadlines, links.
3. All other chats get one short roundup.
4. Emails me an HTML digest with the full transcript of every chat attached, plus a button that opens a new Claude chat with a pre-filled prompt asking Claude to read the transcript and wait for my questions. The transcript is an attachment because a link can't hold that much text.
5. Saves the digest and transcript in `digests/` and logs each run to `digests/run-log.txt`.

## How it was built

Claude wrote most of the code. I decided what it should do (the two-tier summaries, the transcript-plus-link design), set it up on my own computer, tested it on my real chats, and debugged it when it broke.

## Setup

1. Python 3.9+, then `pip install -r requirements.txt`.
2. Copy `.env.example` to `.env` and fill in:
   - `SLACK_TOKEN`: a Slack app with these **user** token scopes: `channels:read`, `groups:read`, `channels:history`, `groups:history`, `users:read`.
   - `GROUPME_TOKEN`: from dev.groupme.com.
   - `ANTHROPIC_API_KEY`: from the Anthropic Console (API usage is billed per token).
   - `GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD`, `EMAIL_TO`: mail is sent from a Gmail account using an app password and delivered to `EMAIL_TO`.
3. Copy `config.example.json` to `config.json` and list your busy chats by their exact names.
4. Run `python digest.py`.
5. To run it every morning on Windows, create a Task Scheduler task that runs `pythonw.exe digest.py` daily (start in this folder) with "run task as soon as possible after a scheduled start is missed" turned on.

## Known flaws

- **Only runs when the computer is awake and signed in.** The scheduler catches up after wake-up, but not while the machine is off.
- **It once failed silently.** After the laptop woke from sleep, network lookups failed and the email said "No messages found" next to the error text. The current version waits for the network, retries each service up to five times, and emails a "FAILED" alert if nothing could be read.
- **Cost.** Every chat is sent to the Claude API in full each day, and the busy and quiet chats use the same model. Quiet chats should use a cheaper one.
- **Setup is fragile.** Settings are spread across `.env`, `config.json`, the scheduler and the package list, so improving one thing often means editing several files.
- **Email workaround.** Sending through a Gmail app password works, but it is less secure than OAuth or a proper email service.
- **Secrets and permissions.** Tokens sit in a plain `.env` file, and the Slack user token can read every channel I'm in.
- **Summary quality isn't measured.** The prompt tells Claude not to invent anything, but nothing checks the summaries against the chats.
- **Privacy.** Chat content, including other members' messages, is sent to the Claude API.

## What I'd change

- Move it to a cloud server so it doesn't depend on my laptop, with failure alerts.
- Use a cheaper model for quiet chats.
- Put every setting in one file with a single setup command.
- Replace the Gmail app password with OAuth or a transactional email service.

# ScreenPulse

Monitor heavy cloud tasks, ML training runs, and live terminal logs from your Mac screen directly on **Telegram** — controlled from a **local web dashboard**, a **two-way Telegram bot**, and an **agent-friendly CLI** (Claude Code, Codex, pi, bash scripts).

## Features
- **Display, Window & Cropped Region capture** using native macOS `screencapture` + Quartz.
- **HD PNG Document mode (`--hd`)** so small terminal logs and metric dashboards stay razor-sharp on your phone (alongside fast JPEG photo previews).
- **Flexible scheduling**: intervals (`--every 15m`), cron expressions (`--cron "*/15 * * * *"`), auto-expiring runs (`--until 4h`), skip-if-unchanged diffing, and **stall alerts** (`--stall-after 3`).
- **Local Web Dashboard (`http://127.0.0.1:7842`)**: live controls, interactive Retina-aware drag-to-crop region picker, schedule CRUD, screenshot gallery with lightbox & resend, keep-awake toggle, and Telegram setup wizard.
- **Two-way Telegram Bot** (long-polling, strictly allowlisted to your `chat_id`): `/snap`, `/snap hd`, `/snap Ghostty`, `/windows`, `/status`, `/pause`, `/resume`, `/watch 15m`.
- **Ask-human round trip**: an agent asks you a question (`screenpulse ask-human "Roll back?" --choice Yes --choice No`), you tap a button or reply on Telegram, and your answer comes back to *that same agent* on stdout.
- **Message a running agent**: reply on Telegram to anything an agent sent you (or use `/to`) and the message reaches *that* agent mid-task through a Claude Code hook (`screenpulse hook install`). Other agents pick messages up with `screenpulse inbox`.
- **Agent-first CLI**: `--json` output and predictable exit codes, plus a ready-to-use `SKILL.md` for Claude Code / Codex / pi.

## Install (macOS)

```bash
cd ~/projects/screenpulse
uv tool install -e .
```

Verify installation:
```bash
screenpulse --help
```

## Quick Setup (2 Minutes)

1. Create a Telegram bot via `@BotFather` (`/newbot`) and copy the token.
2. Run the interactive setup wizard (or configure in the web dashboard):
   ```bash
   screenpulse init
   ```
3. Grant **Screen Recording** permission in **System Settings → Privacy & Security → Screen Recording** for your terminal app (and restart the terminal if macOS prompts you).
4. Start the local web dashboard & background scheduler:
   ```bash
   screenpulse serve
   ```
   Open **http://127.0.0.1:7842** in your browser.
5. *(Optional)* Install as a macOS LaunchAgent so it runs quietly on login:
   ```bash
   screenpulse service install
   screenpulse service status
   ```

## CLI Examples (Humans & AI Agents)

```bash
# Verify permissions & Telegram connectivity
screenpulse doctor --json

# List connected displays and visible windows
screenpulse displays --json
screenpulse windows --json

# Take an instant HD screenshot of a window and send to Telegram
screenpulse snap --window "Ghostty" --hd --caption "Step 5000 loss curve" --json

# Send a quick text alert from an agent or script
screenpulse notify "Cloud training run finished! Eval WER = 5.8%" --json

# Watch a log window every 15m for 4h with stall alerts
screenpulse schedule add \
  --name "cloud-run" \
  --every 15m \
  --window "Ghostty" \
  --hd \
  --until 4h \
  --stall-after 3 \
  --json

# Ask a question on Telegram and wait for the answer (exit 3 = not answered yet)
screenpulse ask-human "Loss diverged at step 4k. Roll back?" \
  --choice "Roll back" --choice "Keep going" --expires 2h --default "Keep going" --json
screenpulse human wait <id> --json   # keep waiting on the same question
screenpulse human list               # questions still waiting

# Keep Mac display awake for 4 hours while monitoring
screenpulse awake on --for 4h --json
```

## Messaging Running Agents (inbox + Claude Code hook)

```bash
screenpulse hook install      # adds a hook to ~/.claude/settings.json (keeps your other hooks)
screenpulse hook status
screenpulse agents            # agents seen in the last 24h and their queued messages
```

On Telegram, just type: if an agent is running, the bot asks which agent the message is for and remembers your pick. You can also reply to any message an agent sent you, or use `/to`. The
message is stored in the agent's inbox (SQLite). The hook hands it to the agent after its next
tool call. If the agent was about to finish, the hook keeps it going so it can respond. Agents
reply with `screenpulse notify --reply-to <id> "..."`. If the agent is idle at its prompt, tap **⚡ Answer now from a copy of this session**: a forked copy with the same history answers right away, and the live session is told what it did.

## Architecture

One local daemon (`screenpulse serve`) owns Telegram, the scheduler and the HTTP API, and keeps shared
state in SQLite. Your Telegram messages reach a running Claude Code session through its inbox and the
hook; agents reach you through the `screenpulse` CLI. Open [`docs/architecture.html`](docs/architecture.html)
in a browser for the system diagram.

## Installing the Agent Skill (Claude Code / pi / Codex)

Symlink `SKILL.md` into your agent skills directory, e.g.:
```bash
mkdir -p ~/.claude/skills/screenpulse
ln -sf ~/projects/screenpulse/SKILL.md ~/.claude/skills/screenpulse/SKILL.md
```

## Development & Tests

```bash
cd ~/projects/screenpulse
uv sync --extra dev
uv run pytest
```

# ScreenPulse — Complete Command & Usage Reference

Quick guide to running **ScreenPulse** via the **Web UI**, **CLI**, **macOS Background Service**, and **Telegram Bot**, with every command and option explained.

---

## 1. Running ScreenPulse

### Option A — Local Web Dashboard + Scheduler + Telegram Bot (Foreground)
Starts the local web UI, runs all active schedules, and listens for Telegram bot commands:

```bash
screenpulse serve
```
- Open **http://127.0.0.1:7842** in your browser.
- Press `Ctrl+C` in the terminal to stop.

Custom port or disable Telegram bot polling:
```bash
screenpulse serve --port 8080
screenpulse serve --no-bot
```

### Option B — Always-On Background Service (macOS `launchd`)
Runs ScreenPulse automatically in the background on login (no terminal window needed):

```bash
screenpulse service install      # Install & start background LaunchAgent
screenpulse service status       # Check if running + PID
screenpulse service logs         # View recent daemon logs
screenpulse service uninstall    # Stop & remove LaunchAgent
```

### Option C — Standalone CLI (No Server Required)
One-off commands like `snap`, `notify`, `displays`, `windows`, `doctor`, and `awake` work **even when `screenpulse serve` is not running**:

```bash
screenpulse snap --display 1
screenpulse notify "Training run finished!"
```
`ask-human` and `human wait` need the daemon, because it receives your answer from Telegram.

Schedule commands (`schedule add/pause/resume/delete`) write to `~/.screenpulse/screenpulse.db` and automatically notify the running server to reload immediately.

---

## 2. Web Dashboard (`http://127.0.0.1:7842`)

| Area / Tab | What It Does |
| --- | --- |
| **Top Bar** | Live status pills (Telegram, Bot Polling, Scheduler), global **Pause/Resume All**, and **Keep Awake** toggle with timeout (`1h`, `2h`, `4h`, `8h`). |
| **Monitor Desk** | Take an instant screenshot of any display, window, or region (`x,y,w,h`) with optional caption, **HD PNG** toggle, or local-only save. Also send quick text notes and view live activity logs. |
| **Targets & Loupe** | Preview any connected display or visible window, **drag a crop box** around your terminal/log pane, and snap it immediately, turn it into a schedule, or copy its `--region` CLI command. |
| **Schedules** | Create, enable/disable, run-now, or delete interval/cron schedules with optional auto-stop (`--until`), skip-unchanged diffing, and stall alerts. |
| **Contact Sheet** | Browse past screenshots filtered by source (`schedule`, `cli`, `dashboard`, `telegram`), zoom in the lightbox, **Resend as Photo**, **Resend as HD PNG**, or delete. |
| **Agent Bridge** | Live chat with your headless coding agent (`claude -p` / `pi -p`) synced with Telegram: switch project folder, pick provider & permission mode, start a fresh session, or cancel a running turn. |
| **Settings & Doctor** | Configure Telegram bot token & auto-detect `chat_id`, test Telegram connection, tune JPEG/retention/lock/agent bridge settings, run **Doctor** checks, and copy AI agent CLI commands. |

---

## 3. CLI Commands Reference

> **Tip:** Almost every command accepts `--json` for structured output (ideal for Claude Code, Codex, pi, and scripts).

### Setup & Diagnostics

#### `screenpulse init`
Interactive setup wizard: verifies your `@BotFather` token, auto-detects your Telegram `chat_id`, saves `~/.screenpulse/config.toml` (`chmod 600`), sends a test message, and checks macOS Screen Recording permission.
```bash
screenpulse init
screenpulse init --bot-token "123:ABC" --chat-id "987654" --hd --no-test
```
| Flag | Description |
| --- | --- |
| `--bot-token TEXT` | Telegram bot token (skips prompt) |
| `--chat-id TEXT` | Telegram chat ID (skips auto-detect) |
| `--hd` | Set HD PNG document mode as the default |
| `--no-test` | Skip sending the initial test Telegram message |

#### `screenpulse doctor`
Checks macOS Screen Recording permission, screen lock state, connected displays, Telegram bot auth, dashboard reachability, and LaunchAgent status.
```bash
screenpulse doctor
screenpulse doctor --json
```

#### `screenpulse version`
Prints the installed ScreenPulse version.
```bash
screenpulse version
```

---

### Discovering Capture Targets

#### `screenpulse displays`
Lists connected displays with their 1-based index (`1`, `2`, ...), logical points, Retina pixel dimensions, scale factor, and global origin `(x, y)`.
```bash
screenpulse displays
screenpulse displays --json
```

#### `screenpulse windows`
Lists visible on-screen windows with `#window_id`, application name, window title, and `(width x height @ x, y)`.
```bash
screenpulse windows
screenpulse windows --json
```

---

### Instant Capture & Notifications

#### `screenpulse snap`
Takes a screenshot immediately and sends it to Telegram (or saves locally only).
```bash
# Default target
screenpulse snap

# Capture Display 1, Display 2, or all displays stitched
screenpulse snap --display 1
screenpulse snap --display all

# Capture a specific window by app name, title substring, or window ID
screenpulse snap --window "Ghostty" --hd --caption "Step 5000 live logs"
screenpulse snap --window 105 --hd

# Capture an exact screen region (x,y,w,h in macOS points)
screenpulse snap --region "0,40,1200,760" --hd --caption "GPU pane"

# Save locally only without sending to Telegram
screenpulse snap --display 1 --save-only --json
```
| Flag | Description |
| --- | --- |
| `-d, --display TEXT` | Display index (`1`, `2`, ...) or `all` (stitches all monitors) |
| `-w, --window TEXT` | Window ID (e.g. `105`) or case-insensitive app/title match (e.g. `"Ghostty"`) |
| `-r, --region TEXT` | Crop rectangle `"x,y,w,h"` in macOS screen points |
| `-c, --caption TEXT` | Custom caption for the Telegram message |
| `--hd / --no-hd` | Send lossless PNG as a Telegram document (best for reading small terminal text) instead of compressed JPEG photo |
| `--save-only` / `--no-telegram` | Save screenshot locally under `~/.screenpulse/captures/` without sending to Telegram |
| `--silent` | Send Telegram message without notification sound |
| `--json` | Emit machine-readable JSON output |

#### `screenpulse notify`
Sends a text-only status update or alert to Telegram (great for agents or bash scripts reporting completion/errors).
```bash
screenpulse notify "Cloud training finished! Eval WER = 5.8%"
screenpulse notify "CUDA OOM on worker 2" --json
screenpulse notify "Checkpoint saved" --silent
```
| Flag | Description |
| --- | --- |
| `--reply-to INT` | Telegram message id to reply to (threads your answer under the user's message; inbox messages include it) |
| `-a, --agent TEXT` | Agent name tag (auto-detected, e.g. `Claude Code`) |
| `--no-tag` | Don't prefix the message with the agent tag |
| `--silent` | Deliver silently without notification sound |
| `--json` | Emit JSON output |

#### `screenpulse ask`
Sends a prompt to your headless coding agent (`claude -p` or `pi -p`) using the shared resumable session for a project.
```bash
screenpulse ask "Check git status and summarize recent changes" --project screenpulse
screenpulse ask "Summarize the latest training error" --provider claude --permission-mode plan --json
screenpulse ask "Start fresh" --new
```
| Flag | Description |
| --- | --- |
| `-p, --project` / `--cwd TEXT` | Project folder name under `~/projects` or full directory path |
| `--provider TEXT` | Agent provider: `claude` or `pi` |
| `--permission-mode TEXT` | `plan`, `acceptEdits`, `auto`, or `bypassPermissions` |
| `--new` | Start a brand-new conversation instead of resuming |
| `--json` | Emit JSON output |

---

### Agents: Questions, Inbox & Hook

#### `screenpulse ask-human`
Asks you a question on Telegram and waits for the answer, which is printed to stdout. You can tap a button
or reply with text. Needs the daemon (`screenpulse serve` or the LaunchAgent).
```bash
screenpulse ask-human "Loss diverged at step 4k. Roll back?" \
  --choice "Roll back" --choice "Keep going" --expires 2h --default "Keep going" --json
screenpulse ask-human "Which dataset split should I use?"        # free-text answer
screenpulse ask-human "Deploy now?" --choice Yes --choice No --timeout 0 --json   # send, return the id
```
| Flag | Description |
| --- | --- |
| `-c, --choice TEXT` | A button you can tap (repeatable, up to 8). Free-text replies still work |
| `-t, --timeout TEXT` | How long this call waits (default `9m`). `0` sends and returns the id right away |
| `--expires TEXT` | When the question itself expires (e.g. `2h`). Default: never |
| `--default TEXT` | Answer returned if the question expires unanswered (needs `--expires`) |
| `-a, --agent TEXT` | Agent name shown in the message |
| `--json` | Emit JSON output |

Exit codes: `0` answered (or expired with `--default`), `1` runtime or Telegram error, `2` config error or
daemon not running, `3` still pending after `--timeout`, `4` expired with no default or cancelled.

#### `screenpulse human`
Manages questions agents asked you.
```bash
screenpulse human wait hr_1a2b3c --timeout 9m --json   # keep waiting on an earlier question
screenpulse human list                                 # questions still waiting (--all for history)
screenpulse human answer hr_1a2b3c "Keep going"        # answer from the terminal instead of Telegram
screenpulse human cancel hr_1a2b3c                     # withdraw a question
```

#### `screenpulse inbox`
Picks up Telegram messages you sent to this agent. Use it for agents without the Claude Code hook (pi,
Codex, scripts). Each message includes the id to pass to `notify --reply-to`.
```bash
screenpulse inbox --json
screenpulse inbox --peek     # show without marking as read
```

#### `screenpulse agents`
Lists agents seen in the last 24 hours, whether each is working or idle, and how many messages are queued
for it. These are the agents you can message from Telegram with `/to`.
```bash
screenpulse agents
screenpulse agents --json
```

#### `screenpulse hook`
Manages the Claude Code hook that delivers your Telegram messages to a running session after its next
tool call. Installing keeps your other hooks and backs up the settings file once
(`settings.json.screenpulse-backup`).
```bash
screenpulse hook install                 # ~/.claude/settings.json
screenpulse hook install --project       # ./.claude/settings.json
screenpulse hook install --settings PATH # a specific settings file
screenpulse hook status
screenpulse hook uninstall
```

---

### Scheduled Monitoring (`screenpulse schedule`)

#### `screenpulse schedule add`
Creates a persistent scheduled screenshot job (executed by `screenpulse serve` or the LaunchAgent service).
```bash
# Watch Ghostty every 15 minutes for 4 hours, HD PNG, alert if frozen for 3 consecutive ticks
screenpulse schedule add \
  --name "qwen-finetune" \
  --every 15m \
  --window "Ghostty" \
  --hd \
  --until 4h \
  --stall-after 3

# Cron schedule (every hour at :00) skipping unchanged frames
screenpulse schedule add \
  --name "hourly-board" \
  --cron "0 * * * *" \
  --display 2 \
  --only-if-changed
```
| Flag | Description |
| --- | --- |
| `-n, --name TEXT` | **(Required)** Unique name for the schedule |
| `-e, --every TEXT` | Interval duration (`30s`, `5m`, `15m`, `1h`, `2h30m`, or seconds) — mutually exclusive with `--cron` |
| `--cron TEXT` | 5-field cron expression in local time (e.g. `"*/15 * * * *"`) |
| `-d, --display TEXT` | Target display (`1`, `2`, `all`) |
| `-w, --window TEXT` | Target window ID or app/title substring |
| `-r, --region TEXT` | Target region `"x,y,w,h"` |
| `--hd` | Deliver lossless PNG document instead of compressed photo |
| `-c, --caption TEXT` | Caption template (supports `{job_name}`, `{timestamp}`, `{time}`, `{date}`, `{target}`) |
| `--only-if-changed` | Skip sending when pixel diff vs. previous capture is below `--threshold` |
| `--threshold FLOAT` | Normalized pixel diff threshold (`0.0`–`1.0`, default `0.005`) |
| `--stall-after INT` | Send a Telegram stall warning after `N` consecutive unchanged captures |
| `--until TEXT` | Auto-disable schedule after duration (`4h`, `8h`) or ISO timestamp (`2026-12-10T23:00:00Z`) |
| `--paused` | Create schedule in paused/disabled state |
| `--json` | Emit JSON output |

#### `screenpulse schedule list`
Lists all configured schedules, status (`ON`/`OFF`), trigger, target, and options.
```bash
screenpulse schedule list
screenpulse schedule list --json
```

#### `screenpulse schedule pause <id|name|all>`
Pauses one schedule (by name or ID), or pauses the entire scheduler globally with `all`.
```bash
screenpulse schedule pause qwen-finetune
screenpulse schedule pause all
```

#### `screenpulse schedule resume <id|name|all>`
Resumes one schedule or resumes the global scheduler with `all`.
```bash
screenpulse schedule resume qwen-finetune
screenpulse schedule resume all
```

#### `screenpulse schedule run <id|name>`
Immediately runs a schedule once right now (without waiting for its next tick).
```bash
screenpulse schedule run qwen-finetune --json
```

#### `screenpulse schedule delete <id|name>`
Deletes a schedule permanently.
```bash
screenpulse schedule delete qwen-finetune
```

---

### Keep Display Awake (`screenpulse awake`)

Wraps macOS `caffeinate -d -i -t <seconds>` so your Mac stays capture-ready while you're away (you can safely dim screen brightness to 0%). Automatically turns off when the safety timer expires.

```bash
screenpulse awake on --for 4h    # Keep display awake for 4 hours (default 4h)
screenpulse awake status         # Check if active + remaining time
screenpulse awake off            # Release caffeinate immediately
```

---

### Server & Background Service

#### `screenpulse serve`
Starts the FastAPI local dashboard, scheduler, and Telegram bot listener.
```bash
screenpulse serve [--host 127.0.0.1] [--port 7842] [--no-bot]
```

#### `screenpulse service`
Manages the macOS LaunchAgent (`~/Library/LaunchAgents/com.screenpulse.agent.plist`).
```bash
screenpulse service install [--port 7842] [--no-bot] [--json]
screenpulse service status [--json]
screenpulse service logs [--lines 60]
screenpulse service uninstall [--json]
```

---

## 4. Telegram Bot Commands (Two-Way Remote Control)

Message your Telegram bot directly from your phone or desktop. Commands are **strictly allowlisted** to your configured `chat_id` — messages from any other user are ignored.

| Telegram Command | What It Does |
| --- | --- |
| `/menu` or `/start` | Control panel with quick buttons |
| `/help` | Show the list of bot commands |
| `/snap` | Capture default target and send as Photo |
| `/snap hd` | Capture default target and send as lossless HD PNG document |
| `/snap 1` or `/snap 2` | Capture Display 1 or Display 2 (numbers within your active display count) |
| `/snap all` | Capture all connected displays stitched side by side |
| `/snap 105` or `/snap #105` | Capture a specific window by its window ID from `/windows` |
| `/snap Ghostty` | Capture a window by app name or title substring |
| `/snap Ghostty hd` | Capture a window in lossless HD PNG mode |
| `/snap 0,40,1200,760 hd` | Capture a specific `x,y,w,h` screen region in HD |
| `/windows` | Tap-to-capture picker for displays and visible windows (with their `#id`) |
| `/status` | Live status card: scheduler state, schedules, Keep Awake timer, last capture, with pause and awake toggles |
| `/pause` | Pause all scheduled captures |
| `/resume` | Resume scheduled captures |
| `/watch 15m` | Start/update a quick scheduled watch (`telegram-watch`) every 15 minutes |
| `/watch 10m Ghostty hd` | Watch Ghostty every 10 minutes in HD PNG mode |
| `/watch 10m 105 hd` | Watch window `#105` every 10 minutes in HD PNG mode |
| `/watch off` | Stop and remove the `telegram-watch` schedule |
| *(Reply to an agent's message)* | Goes straight to that agent's inbox; a running Claude Code session sees it after its next tool call |
| `/to`, `/agents` | Pick which running agent your next messages go to (or switch back to the headless agent) |
| `/pending` | Questions your agents are waiting on |
| `/answer [id] <text>` | Answer a question without using Reply (the id is optional when only one is waiting) |
| *(Any plain text)* | Routed for you: if an agent is waiting on a question, the bot asks whether this answers it; if you picked an agent in the last 30 minutes, it goes there; if agents were active in the last 2 hours, the bot asks which one; otherwise it goes to the headless agent (toggleable in Settings) |
| `/ask <prompt>` | Explicitly send a prompt to your coding agent (works even if plain-text forwarding is off) |
| `/project` | Show active project folder, provider, and turn count |
| `/project <name\|#\|path>` | Switch working directory by name, partial name, list number, or path (e.g. `/project 42`, `/project qwen`, `/project ~/foo`) |
| `/projects [recent\|search]` | List **all** projects numbered `1..N`, or `/projects recent` (25 most recently modified), or `/projects tts` (filter) |
| `/new` | Reset conversation and start a fresh agent session (clears `--resume`) |
| `/agent` | Show agent provider, permission mode, and active session |
| `/agent <claude\|pi> [mode]` | Switch provider (`claude`, `pi`) and/or permission mode (`plan`, `acceptEdits`, `auto`, `bypassPermissions`) |
| `/cancel` | Immediately stop an in-progress agent turn |

*(Explicit prefixes also work in `/snap` and `/watch`: `display:1`, `window:105`, `region:0,40,1200,760`.)*

---

## 5. Using with AI Coding Agents (Claude Code, Codex, pi)

1. Install `screenpulse` on your `PATH` with `uv tool install -e .` from the repo folder (`which screenpulse` shows where).
2. Symlink the bundled skill so Claude Code discovers it automatically:
   ```bash
   mkdir -p ~/.claude/skills/screenpulse
   ln -sf "$PWD/SKILL.md" ~/.claude/skills/screenpulse/SKILL.md   # run from the repo folder
   ```
3. *(Claude Code)* Install the hook so you can message a running session from Telegram:
   ```bash
   screenpulse hook install
   ```
4. **Exit codes** for scripts & agents:
   - `0` — Success
   - `1` — Runtime / capture / Telegram delivery error
   - `2` — Invalid arguments, missing config, macOS Screen Recording permission issue, or (for `ask-human`) daemon not running
   - `3` — `ask-human` / `human wait`: still waiting after `--timeout`
   - `4` — `ask-human` / `human wait`: expired with no default, or cancelled

---

## 6. Recommended Workflow for Heavy Cloud Runs

```bash
# 1. Keep Mac display awake for 6 hours (you can dim screen brightness to 0%)
screenpulse awake on --for 6h

# 2. Schedule HD captures of your log terminal every 15m, auto-stop after 6h, alert if frozen
screenpulse schedule add \
  --name "cloud-train" \
  --every 15m \
  --window "Ghostty" \
  --hd \
  --until 6h \
  --stall-after 3

# 3. Check on demand anytime from your phone via Telegram:
#    /snap Ghostty hd
#    /status
```

---

## 7. Files & Data Locations

| Path | Purpose |
| --- | --- |
| Your clone of the repo | Source code, tests, `SKILL.md`, `COMMANDS.md` |
| `~/.screenpulse/config.toml` | Configuration & Telegram credentials (`chmod 600`) |
| `~/.screenpulse/screenpulse.db` | SQLite database (schedules, capture metadata, activity events, agent questions, inbox, known agents) |
| `~/.screenpulse/hook-errors.log` | Errors from the Claude Code hook (it never blocks your session) |
| `~/.claude/settings.json.screenpulse-backup` | One-time backup made by `screenpulse hook install` |
| `~/.screenpulse/captures/` | Locally stored PNG captures (auto-pruned by retention settings) |
| `~/.screenpulse/daemon.log` | Background LaunchAgent logs |
| `~/Library/LaunchAgents/com.screenpulse.agent.plist` | macOS auto-start LaunchAgent definition (when installed) |

# ScreenPulse — Project Plan

> **Monitor long-running cloud jobs and live logs from your Mac screen via Telegram — controlled from a local web dashboard, a two-way Telegram bot, and an agent-friendly CLI (Claude Code, Codex, pi, scripts).**

---

## 1. Goal & Core Use Case

When running heavy cloud jobs (ML training runs, evals, live terminal logs, GPU dashboards, W&B/TensorBoard charts) displayed on your Mac or external monitor, you want to:

1. **Schedule automatic screenshots** of your screen, a specific window, or a cropped log region and receive them on **Telegram** while away from your desk.
2. **Manage everything visually** through a lightweight **local web dashboard** (`http://127.0.0.1:7842`) — preview targets, crop a log panel, toggle schedules, browse capture history, and keep the display awake while a run is active.
3. **Trigger captures and schedules from AI coding agents or scripts** via a clean **CLI** (`screenpulse`) with `--json` output and predictable exit codes, so agents like Claude Code can attach a screenshot when a milestone finishes, an error appears, or a cloud run starts.
4. **Pull on-demand snapshots from your phone** by messaging `/snap` to your Telegram bot (no webhooks, port forwarding, or public server required).

---

## 2. Key Design Decisions

### Why Python + `uv` + FastAPI + SQLite + macOS `screencapture`?
- **Zero fragile capture dependencies**: Uses Apple's built-in `/usr/sbin/screencapture` CLI (supports displays, individual window IDs via `-l`, and exact screen regions via `-R`).
- **Accurate window & display discovery**: Uses `pyobjc-framework-Quartz` (native macOS arm64 wheel) to list connected monitors and open windows (`CGWindowListCopyWindowInfo`) with app name, title, window ID, and bounds.
- **Single lightweight process**: FastAPI serves the local REST API, static web dashboard (no heavy frontend build step), background scheduler, and Telegram long-polling bot together.
- **Standalone + Daemon CLI**: One-off commands (`snap`, `notify`, `displays`, `windows`) work directly even if the background server isn't running. Schedule mutations write to shared SQLite and notify the running daemon to reload immediately.
- **Global CLI for Agents**: Installed with `uv tool install -e ~/projects/screenpulse` so `screenpulse` is on `PATH` for Claude Code, pi, Codex, cron, and shell scripts.

### Tailored for Reading Live Logs on Mobile
- **HD / Document Mode (`--hd`)**: Telegram's `sendPhoto` compresses and resizes images (~1280px max), which often blurs small terminal text. ScreenPulse supports both fast compressed photo previews (`sendPhoto`) and full-resolution lossless PNG delivery (`sendDocument`) for crisp, zoomable terminal logs.
- **Window & Region Targeting**: Capture just the terminal window (e.g., Ghostty / iTerm2 / Chrome tab) or a custom `(x, y, w, h)` rectangle drawn in the dashboard, rather than shrinking an ultrawide monitor onto a phone screen.
- **Smart Change / Stall Detection (Optional per schedule)**:
  - *Skip unchanged*: Skip sending duplicate frames when pixels barely change (saves Telegram noise).
  - *Stall alert*: Alert on Telegram if the captured region hasn't changed for `N` consecutive ticks (useful for detecting hung training runs).
- **Auto-Expiring Watch Jobs (`--until 6h`)**: Start a schedule for a specific cloud run that automatically disables itself after the run window ends.
- **Keep-Awake Support**: Optional `caffeinate -d` wrapper with a safety timer so the display stays capture-ready during active runs without draining battery indefinitely.

---

## 3. Architecture Overview

```
                    ┌────────────────────────────────────────┐
                    │         Local Web Dashboard            │
                    │     http://127.0.0.1:7842 (HTML/JS)    │
                    └───────────────────┬────────────────────┘
                                        │ REST + SSE (live status)
┌──────────────────────┐                ▼                ┌──────────────────────┐
│  CLI (`screenpulse`) │──► ┌───────────────────────┐ ◄──│   Telegram Bot API   │
│  Humans & AI Agents  │    │   ScreenPulse Core    │    │  Outbound + Polling  │
│ (Claude Code, etc.)  │    │  FastAPI + Scheduler  │    │ (/snap, /pause, ...) │
└──────────────────────┘    └───┬───────────────┬───┘    └──────────────────────┘
                                │               │
                                ▼               ▼
                    ┌──────────────────┐ ┌──────────────────┐
                    │  macOS Capture   │ │  SQLite + Local  │
                    │  screencapture + │ │  Storage         │
                    │  Quartz + caff.  │ │  ~/.screenpulse/ │
                    └──────────────────┘ └──────────────────┘
```

### Runtime Data Directory (`~/.screenpulse/`)
- `config.toml` (`chmod 600`) — Telegram bot token, allowed `chat_id`, default capture settings, server port, retention policy.
- `screenpulse.db` — SQLite database for schedules, capture history, delivery logs, and app state.
- `captures/` — Saved screenshots organized by date (`YYYY-MM-DD/HHMMSS_<id>.png`), automatically pruned by retention policy (e.g., keep last 200 captures or 7 days).
- `daemon.log` — Rotating log file for `launchd` background execution.

---

## 4. Feature Breakdown

### A. Capture Engine (`capture.py`)
- **Targets**:
  - `display`: Main display (`1`), specific monitor index (`2`, ...), or `all`.
  - `window`: Match by `window_id` or fuzzy app/title selector (e.g., `--window "Ghostty"` or `--window "wandb"`).
  - `region`: Explicit rectangle `x,y,w,h` (drawn visually in dashboard or passed via CLI).
- **Image Pipeline**:
  - Silent capture (`screencapture -x`).
  - Optional downscale / JPEG encoding for fast photo delivery, or original PNG for `--hd`.
  - Perceptual hash / normalized pixel diff against previous capture of the same schedule.
- **Lock/Sleep Awareness**:
  - Detect locked screen / sleep state before capturing; log a skipped event instead of spamming blank frames, and optionally send a single "screen locked" notice.

### B. Telegram Integration (`telegram.py`)
- **Outbound**:
  - `sendPhoto` (fast inline preview) and `sendDocument` (uncompressed HD PNG).
  - `sendMessage` (Markdown/plain text alerts, stall notices, agent notifications).
  - Automatic retry with exponential backoff on transient network errors or Telegram rate limits (`429 Retry-After`).
  - Rich caption template support: e.g. `[{job_name}] {timestamp} • {target}`.
- **Two-Way Bot Commands (Long Polling, strictly restricted to configured `chat_id`)**:
  - `/snap` — Capture default target and send now.
  - `/snap hd` — Send lossless PNG document.
  - `/snap <display|window>` — Capture a named target.
  - `/status` — Show active schedules, last capture time, and keep-awake status.
  - `/pause` / `/resume` — Pause or resume all scheduled captures.
  - `/watch <interval>` — Quick-start or adjust a temporary watch schedule from your phone.

### C. CLI Interface (`cli.py`) — Built for Humans & Coding Agents
Every command supports `--json` for structured machine parsing and clear exit codes (`0` = ok, `1` = runtime/network error, `2` = config/permission issue).

| Command | Purpose |
| --- | --- |
| `screenpulse init` | Interactive setup: enter Telegram bot token, auto-detect `chat_id` by messaging the bot, test macOS Screen Recording permission. |
| `screenpulse doctor [--json]` | Check Screen Recording permission, Telegram auth, running daemon, and displays. |
| `screenpulse displays [--json]` | List available displays (ID, resolution, main flag). |
| `screenpulse windows [--json]` | List visible windows (window ID, app name, title, bounds). |
| `screenpulse snap [options]` | Capture & send immediately. Options: `--display`, `--window`, `--region x,y,w,h`, `--caption`, `--hd`, `--save-only`, `--no-telegram`, `--json`. |
| `screenpulse notify "<text>"` | Send a text update/alert to Telegram (great for agents reporting job completion/errors). Options: `--silent`, `--json`. |
| `screenpulse schedule add` | Create a schedule. Options: `--name`, `--every 15m` or `--cron "*/15 * * * *"`, `--display/--window/--region`, `--hd`, `--until 6h`, `--only-if-changed`, `--stall-after 3`, `--caption`, `--json`. |
| `screenpulse schedule list [--json]` | List all schedules and next run times. |
| `screenpulse schedule pause/resume/delete <id\|name>` | Control or remove a schedule. |
| `screenpulse awake on [--for 4h] \| off \| status` | Manage display keep-awake (`caffeinate -d`). |
| `screenpulse serve [--port 7842] [--no-bot]` | Start local web dashboard, scheduler, and Telegram bot listener. |
| `screenpulse service install\|uninstall\|status\|logs` | Manage macOS `launchd` LaunchAgent for auto-start on login. |

#### Example Agent Usage (Claude Code / pi / Codex)
```bash
# Agent takes a screenshot of the terminal running cloud training logs and sends HD copy
screenpulse snap --window "Ghostty" --hd --caption "Step 5000 loss curve looks healthy" --json

# Agent starts a 4-hour watch every 15 minutes during a cloud fine-tune
screenpulse schedule add --name "qwen-finetune" --every 15m --window "Ghostty" --hd --until 4h --stall-after 3 --json

# Agent sends a quick text alert if logs show an exception
screenpulse notify "Cloud training job exited with CUDA OOM at epoch 3" --json
```

We will also ship a ready-to-install **`SKILL.md`** in the repo so Claude Code / Codex / pi can discover and invoke `screenpulse` automatically without manual prompting.

### D. Local Web Dashboard (`web/`)
Served at `http://127.0.0.1:7842` (bound strictly to loopback for security):

1. **Top Action Bar**:
   - One-click **Snap & Send Now** (with target dropdown, caption input, and HD toggle).
   - Global **Pause / Resume All** toggle.
   - **Keep Awake** toggle with countdown timer (`1h / 2h / 4h / 8h`).
   - Live status badges (Telegram Connected, Bot Polling, Daemon Uptime).
2. **Target Picker & Visual Region Selector**:
   - Refreshable list of displays and open windows with live preview thumbnail.
   - Drag-to-draw crop box on the preview image to save a reusable `x,y,w,h` region for a schedule (e.g., just the log pane or GPU utilization chart).
3. **Schedules Tab**:
   - Table/cards of schedules with next-run countdown, last status, enable/disable switch, "Run Now" button, edit modal, and delete.
   - Supports interval presets (`1m`, `5m`, `15m`, `30m`, `1h`), custom cron, auto-expiry (`--until`), HD mode, skip-unchanged, and stall alert threshold.
4. **History & Gallery Tab**:
   - Grid of recent screenshots tagged by source (`schedule`, `cli/agent`, `telegram`, `dashboard`).
   - Full-size lightbox viewer, caption/metadata, one-click "Resend to Telegram", and delete.
5. **Settings & Agent Setup Tab**:
   - Telegram setup wizard (paste BotFather token → click **"Detect Chat ID"** after messaging the bot → click **"Send Test Message"**).
   - Screen Recording permission health check + instructions.
   - Storage retention settings (max captures / max days).
   - Copyable CLI & Claude Code skill installation snippets.

---

## 5. Data Model (SQLite)

### `schedules`
- `id` (TEXT PK, short slug/UUID)
- `name` (TEXT UNIQUE)
- `enabled` (INTEGER)
- `trigger_type` (`interval` | `cron`)
- `trigger_value` (TEXT — e.g. `"900"` seconds or `"*/15 * * * *"`)
- `target_type` (`display` | `window` | `region`)
- `target_value` (TEXT — display index, window query/ID, or `"x,y,w,h"`)
- `hd_mode` (INTEGER)
- `caption_template` (TEXT)
- `only_if_changed` (INTEGER)
- `change_threshold` (REAL, default `0.005`)
- `stall_after_ticks` (INTEGER, nullable)
- `unchanged_streak` (INTEGER, default `0`)
- `expires_at` (TEXT ISO8601, nullable)
- `last_run_at` (TEXT ISO8601, nullable)
- `last_status` (TEXT — `ok` | `skipped_unchanged` | `skipped_locked` | `error`)
- `created_at`, `updated_at`

### `captures`
- `id` (TEXT PK)
- `schedule_id` (TEXT FK, nullable)
- `source` (`schedule` | `cli` | `dashboard` | `telegram`)
- `target_type`, `target_value`
- `file_path` (TEXT)
- `width`, `height`, `file_size_bytes`
- `caption` (TEXT)
- `hd_mode` (INTEGER)
- `diff_score` (REAL, nullable)
- `delivery_status` (`sent` | `skipped` | `local_only` | `failed`)
- `telegram_message_id` (INTEGER, nullable)
- `error_message` (TEXT, nullable)
- `created_at` (TEXT ISO8601)

---

## 6. Project Structure

```text
~/projects/screenpulse/
├── PLAN.md
├── README.md
├── SKILL.md                       # Agent skill file for Claude Code / Codex / pi
├── pyproject.toml                 # uv-managed Python project + `screenpulse` entrypoint
├── src/
│   └── screenpulse/
│       ├── __init__.py
│       ├── config.py              # ~/.screenpulse/config.toml loader & saver
│       ├── db.py                  # SQLite schema & repository helpers
│       ├── capture.py             # macOS screencapture + Quartz display/window info + diffing
│       ├── awake.py               # caffeinate subprocess manager with auto-timeout
│       ├── telegram.py            # Async Telegram Bot API client + long-polling command handler
│       ├── scheduler.py           # Async scheduler (interval, cron, expiry, stall alerts)
│       ├── service.py             # macOS launchd plist generator & manager
│       ├── server.py              # FastAPI app (REST API + SSE + static dashboard)
│       ├── cli.py                 # Typer CLI with --json output
│       └── web/
│           ├── index.html         # Single-page local dashboard
│           ├── styles.css
│           └── app.js             # Region cropper, live controls, gallery, schedule UI
└── tests/
    ├── test_capture.py
    ├── test_db.py
    ├── test_scheduler.py
    ├── test_telegram.py
    └── test_cli.py
```

---

## 7. Security & Privacy Considerations

- **Local-only dashboard**: FastAPI binds to `127.0.0.1` by default (not exposed to LAN).
- **Strict Telegram allowlist**: Bot commands (`/snap`, `/pause`, etc.) ignore every sender whose `chat_id` does not match the configured owner `chat_id`.
- **Credential protection**: `~/.screenpulse/config.toml` is created with `0600` permissions and never committed to git; bot token is masked in UI responses and logs.
- **Auto-pruning**: Local screenshots are automatically cleaned up based on retention policy so disk usage stays bounded.

---

## 8. Implementation Phases

### Phase 1 — Core Foundation & CLI (MVP)
- Initialize `uv` project (`pyproject.toml`, package layout, SQLite schema, `config.toml`).
- Implement macOS capture engine (`display`, `window`, `region`) + Quartz enumeration + Screen Recording permission check.
- Implement Telegram client (`sendPhoto`, `sendDocument`, `sendMessage`, chat ID auto-detection).
- Build core CLI commands: `init`, `doctor`, `displays`, `windows`, `snap`, `notify`.
- Install globally via `uv tool install -e .` and verify end-to-end screenshot → Telegram delivery.

### Phase 2 — Scheduler, Change Detection & Keep-Awake
- Implement persistent scheduler supporting intervals, cron expressions, auto-expiry (`--until`), skip-unchanged diffing, and stall alerts.
- Add `screenpulse schedule add|list|pause|resume|delete` CLI commands.
- Add `caffeinate` keep-awake manager (`screenpulse awake`).
- Add Telegram long-polling command handler (`/snap`, `/snap hd`, `/status`, `/pause`, `/resume`, `/watch`).

### Phase 3 — Local Web Dashboard
- Build FastAPI REST API + SSE status stream.
- Build clean, responsive local dashboard:
  - Live controls + "Snap & Send Now"
  - Display/window preview + drag-to-select region cropper
  - Schedule CRUD UI
  - Screenshot gallery with lightbox & resend
  - Telegram setup wizard + doctor diagnostics

### Phase 4 — Background Service, Agent Skill & Polish
- Implement `screenpulse service install|uninstall|status|logs` (`launchd` LaunchAgent).
- Write `SKILL.md` and `README.md` with Claude Code / agent integration examples.
- Add unit tests for DB, scheduler, diffing, Telegram client (mocked), and CLI `--json` contracts.
- End-to-end QA on macOS (permissions, multi-display, HD log readability, agent invocation).

---

## 9. macOS Setup Notes (One-Time)

1. **Create a Telegram Bot**: Message `@BotFather` → `/newbot` → copy the bot token.
2. **Run `screenpulse init`**: Paste the token, send any message to your new bot, and ScreenPulse will automatically detect your `chat_id`.
3. **Grant Screen Recording Permission**: macOS requires **System Settings → Privacy & Security → Screen Recording** to be enabled for the terminal/Python binary running ScreenPulse (or the `launchd` runner). `screenpulse doctor` will verify this automatically.

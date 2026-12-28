# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users
ML/AI engineers and developers running long-lived cloud jobs (training runs, evaluations, live terminal logs, GPU/metrics dashboards) on a Mac who want periodic or on-demand visual check-ins on Telegram while away from their desk, plus remote coding-agent control. Currently built for solo daily use and planned for open-source release.

## Product Purpose
ScreenPulse turns a Mac into a privately controlled visual monitor and remote agent bridge over Telegram. Users can schedule or trigger crisp display, window, or cropped-region screenshots (standard JPEG photo or lossless HD PNG for tiny terminal text), keep the Mac display awake safely, browse and resend past captures, and chat with headless Claude Code or `pi` sessions across local projects with automatic session resume.

## Positioning
Unlike generic screenshot tools or cloud monitoring SaaS, ScreenPulse runs 100% locally on macOS with zero public servers or webhooks: native `screencapture` + Retina-accurate visual region cropping, lossless HD PNG delivery tuned for terminal logs, stall detection when logs freeze, an agent-first JSON CLI, and a strictly allowlisted two-way Telegram bot that both captures screens and drives headless coding-agent sessions.

## Operating Context
- **Primary web surface:** Desktop browser window at `http://127.0.0.1:7842` used when setting up runs, cropping log panes, checking history, or inspecting/continuing agent sessions at the desk.
- **Companion surfaces:** Two-way Telegram bot on mobile/desktop while away from the desk, and global `screenpulse` CLI invoked by humans, shell scripts, and AI coding agents (Claude Code, Codex, `pi`).
- **Physical scene:** Indoor/daylight workstation alongside terminals, code editors, and log windows.

## Capabilities and Constraints
- **Six core workflows (all preserved):**
  1. Quick Snap & Overview (instant display/window/region capture, HD PNG toggle, save-only mode, quick Telegram note, live stats, latest capture preview, activity log).
  2. Targets & Region Cropper (enumerated displays and visible windows, live preview capture, Retina-accurate drag-to-crop producing macOS `x,y,w,h` coordinates, snap/schedule/copy-CLI actions).
  3. Schedules (interval or 5-field cron jobs, auto-expiry `--until`, skip-if-unchanged diffing, stall alerts after N unchanged ticks, run-now, pause/resume, delete).
  4. Capture History (source filter, thumbnail gallery, full-resolution lightbox, resend as photo or HD PNG, delete).
  5. Agent Bridge (project switcher, `claude`/`pi` provider selector, permission mode selector, live synced chat transcript, prompt composer, new session, cancel in-progress run).
  6. Settings & Diagnostics (Telegram BotFather setup wizard with Chat ID auto-detect and test message, capture/retention/lock settings, Telegram-to-agent toggles, system Doctor checks, copyable agent CLI reference).
- **Global live controls:** Pause/Resume all schedules, Keep Awake (`caffeinate`) toggle with duration selector, real-time SSE updates.
- **Technical constraints:** Local-only FastAPI server (`127.0.0.1`), vanilla HTML/CSS/JS served directly from `src/screenpulse/web/` with zero frontend build step and zero external runtime CDN dependencies required for core operation (self-hosted fonts allowed if vendored under `web/`). All existing API endpoints (`/api/...`) and DOM/functional capabilities remain intact.

## Brand Commitments
- **Name:** ScreenPulse
- **Theme:** Light mode (explicitly requested by the creator).
- **Quality bar:** Open-source-ready, calm, authoritative developer tool quality—no personal clutter or toy chrome.

## Evidence on Hand
- Live FastAPI backend and REST/SSE API in `src/screenpulse/server.py`.
- Existing web implementation in `src/screenpulse/web/index.html`, `styles.css`, `app.js` (to be visually replaced).
- Full CLI, Telegram bot, scheduler, and test suite (`tests/`, 20 passing tests).

## Product Principles
1. **Monitor first, zero noise:** Live system state (Telegram link, scheduler, awake timer, active agent) is legible at a glance without clutter.
2. **Precision over decoration:** Every control maps directly to a concrete macOS/Telegram/agent action—especially Retina region cropping, HD log delivery, and safe remote agent control.
3. **Local-first & open-source ready:** Works offline on `127.0.0.1`, keeps secrets safe, and welcomes a new developer with clear diagnostics and zero-ambiguity empty states.
4. **Unified across surfaces:** Actions taken from Telegram, CLI, or the browser stay immediately visible via SSE.

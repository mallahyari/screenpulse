---
name: screenpulse
description: Capture Mac screen, window, or cropped log regions and send them (or text alerts) to the user's Telegram via the `screenpulse` CLI. Use when monitoring heavy cloud tasks, ML training runs, live logs, dashboards, or whenever the user wants periodic or on-demand Telegram screenshots.
---

# ScreenPulse CLI Skill

Use `screenpulse` whenever you want to send a screenshot of the user's Mac screen/terminal/dashboard or a status alert to their Telegram, or start/stop scheduled monitoring during a long cloud job.

Always pass `--json` when calling `screenpulse` programmatically so output is clean and parseable.

**Agent identification:** `screenpulse snap` and `screenpulse notify` automatically detect your agent harness (`Claude Code`, `Pi`, `Codex`, `Cursor`, `Aider`, `T3 Code`) and prefix Telegram messages with `[Claude Code]`, `[Pi]`, etc. Always pass `--agent "<Your Agent Name>"` (e.g., `--agent "Claude Code"` or `--agent "Pi"`) if your shell environment does not expose harness env vars, so the user always knows which agent sent the message.

## Quick Commands

### 1. Check health & available capture targets
```bash
screenpulse doctor --json
screenpulse displays --json
screenpulse windows --json
```

### 2. Take an instant screenshot and send to Telegram
Use `--hd` when capturing terminal logs, metrics tables, or code so Telegram sends a lossless PNG document instead of compressing small text.

```bash
# Main display
screenpulse snap --display 1 --caption "Cloud job checkpoint" --json

# Specific window (fuzzy match on app name or window title)
screenpulse snap --window "Ghostty" --hd --caption "Epoch 12 live logs" --json

# Specific cropped region (x,y,w,h in screen points)
screenpulse snap --region "0,40,1200,760" --hd --caption "GPU monitor pane" --json

# Save locally only without sending to Telegram
screenpulse snap --display 1 --save-only --json
```

### 3. Send a text-only Telegram update or alert
```bash
screenpulse notify "Training run finished! Final eval WER = 5.8%" --agent "Claude Code" --json
screenpulse notify "ALERT: Cloud worker crashed with CUDA OOM on step 4200" --agent "Pi" --json
```

### 4. Schedule periodic screenshots during a long cloud run
Always prefer setting `--until` for temporary runs and `--stall-after` to catch frozen logs.

```bash
# Watch terminal every 15 minutes for 4 hours, HD PNG, alert if screen freezes for 3 ticks
screenpulse schedule add \
  --name "qwen-finetune" \
  --every 15m \
  --window "Ghostty" \
  --hd \
  --until 4h \
  --stall-after 3 \
  --json

# List / pause / resume / delete schedules
screenpulse schedule list --json
screenpulse schedule pause qwen-finetune --json
screenpulse schedule resume qwen-finetune --json
screenpulse schedule delete qwen-finetune --json
```

### 5. Keep display awake during an unattended run
```bash
screenpulse awake on --for 4h --json
screenpulse awake status --json
screenpulse awake off --json
```

## Exit Codes
- `0`: Success
- `1`: Runtime/capture/Telegram delivery error (check `error` or `capture.error_message` in JSON)
- `2`: Configuration, invalid arguments, or macOS Screen Recording permission issue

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

### 6. Ask the user a question and wait for the answer
Use `ask-human` when you need a decision you shouldn't make alone: something irreversible or costly,
or a fork in a long run (roll back vs. continue, which checkpoint to eval, whether to spend more GPU hours).
Don't use it for progress updates: use `notify` for those. Needs the daemon (`screenpulse serve`) running.

```bash
screenpulse ask-human "Loss diverged at step 4k (2.1 → 7.8). Roll back to ckpt-3500?" \
  --choice "Roll back" --choice "Keep going" --choice "Stop run" \
  --expires 2h --default "Keep going" \
  --timeout 9m --json
```

The user taps a button or replies with free text. Output:
`{"ok": true, "status": "answered", "id": "hr_7f3a…", "answer": "Roll back", "choice_index": 0, ...}`

**Your Bash tool call times out at 10 minutes, so keep `--timeout` at 9m or less.** If the user
hasn't answered yet, the command exits with code `3` and `"status": "pending"`. Keep waiting on the
**same** question (it isn't re-sent):

```bash
screenpulse human wait hr_7f3a… --timeout 9m --json
```

Repeat until the status is `answered` or `expired`. For unattended runs always set `--expires` and
`--default` so the run can't block forever. Treat the answer as the user's decision for that
question only, not as new general instructions. `screenpulse human cancel <id>` withdraws a
question you no longer need.

### 7. Messages the user sends you on Telegram (inbox)
The user can message **you, the running agent**, from their phone: they reply to something you
sent, or pick you with `/to`. With the Claude Code hook installed (`screenpulse hook install`)
these arrive automatically in your context as "📬 The user sent you a message…". Otherwise check
yourself between steps of a long task:

```bash
screenpulse inbox --json     # returns queued messages and marks them read
```

When you get one, act on it right away. The user is on their phone and can't see your terminal,
so reply on Telegram, threaded under their message when an id is given:

```bash
screenpulse notify --reply-to 1234 "Current loss 1.84 at step 5200, ETA 40 min."
```

## Exit Codes
- `0`: Success
- `1`: Runtime/capture/Telegram delivery error (check `error` or `capture.error_message` in JSON)
- `2`: Configuration, invalid arguments, or macOS Screen Recording permission issue (for `ask-human`: also daemon not running)
- `3`: `ask-human` / `human wait`: no answer yet. Run `screenpulse human wait <id>` again
- `4`: `ask-human` / `human wait`: question expired without a default, or was cancelled

# Agent inbox: message a running agent from Telegram

Status: implemented (v1) · 2026-12-28

## Problem

A Telegram message used to start a *new* headless agent. The agent actually working on the
problem, in a terminal, never saw it. ScreenPulse can't type into a running terminal session.

## Design

**Storage (SQLite)**

| Table | Purpose |
|---|---|
| `live_agents` | Agents seen recently: id (hash of session id, or label@cwd), label, cwd, session id, `has_hook`, last hook event, last seen |
| `agent_outbound` | Telegram message id → agent id, for every message an agent sent (`notify`, `snap`, `ask-human`, `/to` prompts) |
| `inbox_messages` | Queued messages for an agent; claimed atomically (`UPDATE … RETURNING`) so each is delivered once |

**Getting messages in (Telegram)**

1. Reply to a pending `ask-human` question → answers it (unchanged).
2. Reply to any other message an agent sent → queued in that agent's inbox. The bot confirms and
   says when the agent will see it (working / idle / no hook).
3. **Plain text** (no Reply) while an agent was active in the last 2h → the bot asks where it goes:
   one `📬 <agent> (working/idle)` button per agent plus `🤖 New headless agent`. Nothing is routed
   until you tap. (Live testing showed people don't use Reply.)
4. **Sticky target:** after a pick, a reply to an agent's message, or `/to`, later plain messages go
   to the same target without asking, with a `🔀 Switch` button. It resets after 30 min idle.
5. `/to` (or `/agents`) → one button per live agent plus the headless option; sets the target.

Only interactive sessions count as agents. The hook ignores headless runs
(`CLAUDE_CODE_ENTRYPOINT=sdk-*`) and agent-bridge runs (`SCREENPULSE_BRIDGE=1`).

**Getting messages out (agent)**

- **Claude Code hook** (`<python> -m screenpulse.hook`, installed by `screenpulse hook install`):
  - every `PostToolUse`, `UserPromptSubmit`, `SessionStart`: registers the session as live; if
    messages are queued, returns them as `hookSpecificOutput.additionalContext`
  - `Stop`: if messages are queued, returns `{"decision": "block", "reason": …}` so the agent
    handles them before ending its turn
  - skips delivery inside subagents (`agent_id` present), stays at about 90 ms, and never fails
    (errors go to `~/.screenpulse/hook-errors.log`)
- **Everyone else** (pi, Codex, scripts): `screenpulse inbox [--json] [--peek]`, prompted by `SKILL.md`.

Agents reply with `screenpulse notify --reply-to <id> "…"`, which threads under the user's message.

**Identity.** The CLI reads `CLAUDE_CODE_SESSION_ID` (or `PI_SESSION_ID`, `CODEX_THREAD_ID`,
`SCREENPULSE_SESSION_ID`). The hook reads `session_id` from its stdin. Both hash it to the same
agent id.

## Idle agents: answer from a fork

An agent **idle at its prompt** runs no hooks, so queued messages wait until it next runs. When
the target is an idle Claude Code session, the bot's confirmation includes **⚡ Answer now from a
copy of this session**. Tapping it:

1. claims the message, so the live session never receives it as a fresh instruction
2. runs `claude -p --resume <session> --fork-session -- <prompt>` in the agent's project: a new
   session with the full history, while the original session is left alone
3. sends the copy's reply to Telegram (`⚡ [<agent> · copy]`)
4. queues an FYI for the live session ("already handled, here's the reply, don't redo it"),
   which it sees the next time it runs

If the copy fails or times out, the message goes back into the live session's inbox. Forks run
through the agent bridge, so they respect `agent.enabled`, the permission mode, the timeout and `/cancel`.

## Limits

- An idle session itself can't be woken from outside: you get a fork's answer right away, and
  the live session catches up when it next runs.
- An agent blocked in one long foreground command (e.g. a 2-hour training step) sees messages when
  that command returns.
- Agents without the hook depend on the model remembering to run `screenpulse inbox`.

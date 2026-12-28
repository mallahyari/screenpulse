# Design sketch: `ask-human` (agent → you → agent round trip)

Status: implemented (v1) · 2026-12-28. Dashboard card and `--snap` are still to do.

## Problem

Today the two directions are separate:

- **Agent → you:** `screenpulse notify` / `snap`. One-way; your reply has nowhere to go.
- **You → agent:** Telegram text spawns a *separate* headless `claude -p` / `pi -p` turn.

An agent that is babysitting a training run cannot ask *"loss diverged at step 4k, roll back to
ckpt-3500 or keep going?"* and act on your answer. `ask-human` closes that loop: the **calling agent**
blocks (or polls) until you answer on Telegram or in the dashboard, and gets the answer on stdout.

## User experience

**Agent side (Bash tool, script, cron):**

```bash
screenpulse ask-human "Loss diverged at step 4k (2.1 → 7.8). Roll back to ckpt-3500?" \
  --choice "Roll back" --choice "Keep going" --choice "Stop run" \
  --timeout 9m --json
```

```json
{"ok": true, "status": "answered", "id": "hr_7f3a", "answer": "Roll back",
 "choice_index": 0, "via": "telegram_button", "waited_seconds": 142}
```

**Your phone:**

```
❓ [Claude Code · qwen-finetune]
Loss diverged at step 4k (2.1 → 7.8). Roll back to ckpt-3500?

[ Roll back ] [ Keep going ] [ Stop run ]
↩️ Or reply to this message with free text.
```

Tap a button, or use Telegram's **Reply** on the message to send free text. The message is then
edited to `✅ Answered: Roll back` and the buttons are removed, so a stale question can't be
answered twice.

Optional: `--snap --window Ghostty --hd` attaches a screenshot to the question (reuses the
existing capture pipeline), so you see the loss curve as you decide.

## Constraint that shapes the design: agent tool timeouts

Claude Code's Bash tool caps a foreground command at **10 minutes**, and MCP tool calls have
similar limits. A single `--timeout 30m` call would get killed. So the waiting is **resumable**:

```bash
# Blocks up to 9m. If you haven't answered yet: exit code 3, status "pending", same id.
screenpulse ask-human "..." --timeout 9m --json
# The agent resumes waiting on the same question, so nothing is re-sent to Telegram:
screenpulse human wait hr_7f3a --timeout 9m --json
```

`SKILL.md` tells agents to loop on `wait` until they get `answered`/`expired`, and to set
`--expires 2h --default "Keep going"` for anything unattended. The question's lifetime
(`--expires`) is separate from how long one CLI call waits (`--timeout`).

## Architecture

Telegram allows only **one** `getUpdates` consumer per bot, and the daemon already holds it.
So the CLI must not poll Telegram itself; it talks to the daemon:

```
agent ──CLI──► POST /api/human/requests ──► daemon ──sendMessage + inline keyboard──► Telegram
agent ◄─CLI─── GET  /api/human/requests/{id}/wait?timeout=540  (HTTP long-poll, asyncio.Event)
                                   ▲
Telegram update (callback "hr:<id>:<i>" or message.reply_to_message.message_id) ─► resolve(id)
Dashboard "Pending questions" panel ────────────────────────────────────────────► resolve(id)
```

v1 **requires the daemon** (`screenpulse serve` or the LaunchAgent). If it isn't reachable,
`ask-human` exits with code 2 and says so. A daemon-less fallback that polls Telegram directly
is possible later, but it would race a daemon that starts mid-wait.

### Data model (new table)

```sql
CREATE TABLE IF NOT EXISTS human_requests (
  id TEXT PRIMARY KEY,              -- 'hr_' + short uuid
  agent TEXT,                       -- detect_caller_agent() label
  cwd TEXT,                         -- caller's working dir → project name in header
  question TEXT NOT NULL,
  choices_json TEXT,                -- ["Roll back", "Keep going"] or NULL (free text)
  default_answer TEXT,              -- returned on expiry if set
  telegram_message_id INTEGER,      -- for reply-to routing and edit-on-answer
  status TEXT NOT NULL,             -- pending | answered | expired | cancelled
  answer TEXT,
  choice_index INTEGER,
  answered_via TEXT,                -- telegram_button | telegram_reply | dashboard | cli
  created_at TEXT, expires_at TEXT, answered_at TEXT
);
```

Persisting the requests (not just keeping them in memory) means a daemon restart doesn't lose open
questions, and `wait` works across separate CLI processes.

### Routing incoming Telegram messages

Order of precedence in the poller:

1. `callback_query` data `hr:<id>:<i>` → resolve with `choices[i]`.
2. A message whose `reply_to_message.message_id` matches a pending request → resolve with its text.
   Questions without buttons are sent with `force_reply`, so Telegram opens the composer as a
   reply and typing is enough.
3. `/answer <text>` when **exactly one** request is pending → resolve it. With several pending, use
   `/answer <id> <text>`.
4. **Plain text while any question is pending** → the bot holds the message and asks where it goes:
   one `↩️ Answer <agent>: <question>` button per open question, plus `🤖 Send to agent instead`
   (shown only if the agent bridge accepts plain text). Nothing is routed until you tap. Held
   messages live in memory for 1 hour.
5. Plain text with no pending question → existing behavior (agent bridge).

Plain text is never *silently* taken as an answer, and never silently sent to the agent bridge
while a question is waiting. Step 4 makes you choose with one tap. (Found in live testing: a
normal message typed "in answer" went to a different agent session.)

`TelegramBotPoller` gained an `on_reply(reply_to_message_id, text)` hook for step 2.

### New surfaces

| Surface   | Addition |
|-----------|----------|
| CLI       | `ask-human "<q>" [--choice ...] [--timeout] [--expires] [--default] [--agent] [--json]`, `human wait <id>`, `human list`, `human answer <id> <text>`, `human cancel <id>` |
| HTTP      | `POST /api/human/requests`, `GET /api/human/requests?status=pending`, `GET /api/human/requests/{id}/wait` (≤120s per call; the CLI loops), `POST /api/human/requests/{id}/answer`, `POST /api/human/requests/{id}/cancel` |
| Telegram  | Inline buttons, reply-to routing, `/pending`, `/answer` |
| Dashboard | "Pending questions" card on Overview (SSE event `human_request_changed`), answer box |
| SKILL.md  | When to ask (irreversible/costly decisions), the wait loop, always set `--expires` + `--default` for unattended runs |

### Exit codes (consistent with the existing CLI)

- `0`: answered, or expired with `--default` (`status` says which)
- `1`: runtime / Telegram error
- `2`: config error, or daemon not running
- `3`: still pending after `--timeout`. Call `human wait <id>` again.
- `4`: expired with no default, or cancelled

## Security notes

- Answers are accepted only from the allowlisted chat (and, once the `from.id` check from the review
  lands, only from the owner's user id). A group member can't answer for you.
- Callback data carries only the request id plus an index, not the answer text, and it's checked
  against the stored choices.
- The answer goes back to the agent as data. `SKILL.md` should tell agents to treat it as the user's
  decision for *that question only*, not as general new instructions.
- The HTTP endpoints sit behind `LocalOriginGuard` (PR #1), so a web page can't answer for you.

## Later (not v1)

- **MCP server** (`screenpulse mcp`) exposing `notify`, `snap`, `ask_human` and `wait_human` as tools,
  for agents that prefer MCP to Bash. Same daemon API underneath.
- **Progress threads**: `notify --thread <run-id>` replies under one Telegram message per run, so a
  20-hour training run doesn't flood the chat.
- **Answer on behalf of a schedule**: stall alerts carrying `[Restart run] [Ignore]` buttons that
  call back into a user-defined command. That needs careful allowlisting.

## Rough implementation plan

1. `db.py`: table + CRUD (`create/get/list_pending/resolve/expire`), with tests.
2. `engine.py`: `HumanRequests` service: send the question, hold an `asyncio.Event` per id, resolve,
   edit the message, expire old ones on a scheduler tick.
3. `telegram.py`: pass the message dict to handlers; add the `hr:` callback and reply-to routing,
   plus `/pending` and `/answer`.
4. `server.py`: endpoints, with long-poll `wait` capped at 540s.
5. `cli.py`: `ask-human` commands, exit codes, `--snap` passthrough.
6. Dashboard card and SSE event.
7. `SKILL.md` and README section; end-to-end test with a mocked Telegram transport covering the
   button, reply-to, `/answer`, timeout→wait, and expiry→default cases.

Steps 1–5 alone give a working round trip from Telegram. The dashboard card can come after.

"""Claude Code hook: deliver ScreenPulse inbox messages into the running agent's context.

Registered by `screenpulse hook install` as `<python> -m screenpulse.hook` for PostToolUse,
Stop, UserPromptSubmit and SessionStart. Claude Code passes the event as JSON on stdin:

- every event: marks this session as a live agent (so `/to` on Telegram can find it)
- if the user queued messages for this session: hands them to the model
    PostToolUse / UserPromptSubmit / SessionStart -> hookSpecificOutput.additionalContext
    Stop -> {"decision": "block", "reason": ...} so the agent keeps going and handles them

It must never break the agent: any error exits 0 with no output.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any

CONTEXT_EVENTS = ("PostToolUse", "UserPromptSubmit", "SessionStart")
DELIVERY_EVENTS = (*CONTEXT_EVENTS, "Stop")
HOOK_LABEL = "Claude Code"


def is_messageable_session(env: Any) -> bool:
    """Only interactive sessions can receive messages. Headless runs (`claude -p`, the SDK, and
    the ScreenPulse agent bridge) exit after one answer, so they are not message targets."""
    if env.get("SCREENPULSE_BRIDGE"):
        return False
    return not str(env.get("CLAUDE_CODE_ENTRYPOINT", "")).startswith("sdk")


def handle_hook_event(
    data: dict[str, Any], db: Any = None, env: Any = None
) -> dict[str, Any] | None:
    from screenpulse.db import Database
    from screenpulse.inbox import compute_agent_id, format_inbox_context

    if not is_messageable_session(os.environ if env is None else env):
        return None

    event = str(data.get("hook_event_name") or "")
    session_id = str(data.get("session_id") or "").strip()
    cwd = data.get("cwd") or None
    if not event or not session_id:
        return None

    database = db or Database()
    agent_id = compute_agent_id(HOOK_LABEL, session_id, cwd)
    database.touch_live_agent(
        agent_id=agent_id,
        label=HOOK_LABEL,
        cwd=cwd,
        session_id=session_id,
        event=event,
        from_hook=True,
    )

    # Subagents share the parent's session id; leave messages for the main agent.
    if event not in DELIVERY_EVENTS or data.get("agent_id"):
        return None

    messages = database.claim_inbox(agent_id, via=event)
    if not messages:
        return None
    context = format_inbox_context(messages)
    if event == "Stop":
        return {"decision": "block", "reason": context}
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": context}}


def main() -> None:
    if os.environ.get("SCREENPULSE_HOOK_DISABLE"):
        return
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
        if isinstance(data, dict):
            out = handle_hook_event(data)
            if out:
                sys.stdout.write(json.dumps(out))
    except Exception as exc:  # never break the agent's session
        try:
            from screenpulse.config import get_home_dir

            with (get_home_dir() / "hook-errors.log").open("a", encoding="utf-8") as fh:
                fh.write(f"{type(exc).__name__}: {exc}\n")
        except Exception:
            pass


if __name__ == "__main__":
    main()
    sys.exit(0)

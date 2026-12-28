"""Agent inbox: messages you send on Telegram to a specific running agent.

Flow:
  1. An agent identifies itself whenever it calls `notify` / `snap` / `ask-human`, or on every
     tool call when the Claude Code hook is installed. That fills `live_agents`.
  2. Each Telegram message an agent sends is mapped to the agent (`agent_outbound`), so when
     you *reply* to it, the reply is queued in that agent's inbox (`inbox_messages`).
     `/to` in Telegram picks an agent explicitly.
  3. The agent picks queued messages up: automatically through the Claude Code hook
     (`screenpulse.hook`), or by running `screenpulse inbox` (pi, Codex, scripts).

This module stays light (no FastAPI/Quartz imports) because the hook imports it on every
tool call.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

from screenpulse.agent import detect_caller_agent, format_agent_label
from screenpulse.db import Database, InboxMessageRecord, LiveAgentRecord, parse_iso, utcnow

# Env vars that carry the calling agent's own session/thread id, in priority order.
SESSION_ENV_VARS = (
    "SCREENPULSE_SESSION_ID",
    "CLAUDE_CODE_SESSION_ID",
    "PI_SESSION_ID",
    "CODEX_THREAD_ID",
    "T3CODE_THREAD_ID",
)

WORKING_WINDOW = timedelta(minutes=10)


@dataclass
class CallerIdentity:
    id: str
    label: str
    session_id: str | None
    cwd: str | None

    @property
    def project(self) -> str:
        return Path(self.cwd).name if self.cwd else ""


def compute_agent_id(label: str, session_id: str | None, cwd: str | None) -> str:
    basis = f"session:{session_id}" if session_id else f"{label}@{cwd or ''}"
    return hashlib.sha1(basis.encode()).hexdigest()[:12]


def detect_caller_session(env: Mapping[str, str] | None = None) -> str | None:
    environ = os.environ if env is None else env
    for key in SESSION_ENV_VARS:
        value = environ.get(key, "").strip()
        if value:
            return value
    return None


def resolve_caller(
    agent: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
) -> CallerIdentity | None:
    """Identify the agent running this CLI command. None if it isn't an agent we can route to."""
    label = detect_caller_agent(agent, env)
    session_id = detect_caller_session(env)
    if not label and not session_id:
        return None
    label = label or "Agent"
    eff_cwd = cwd if cwd is not None else os.getcwd()
    return CallerIdentity(
        id=compute_agent_id(label, session_id, eff_cwd), label=label, session_id=session_id, cwd=eff_cwd
    )


def register_caller(db: Database, ident: CallerIdentity, *, event: str | None = None) -> None:
    db.touch_live_agent(
        agent_id=ident.id, label=ident.label, cwd=ident.cwd, session_id=ident.session_id, event=event
    )


def register_agent_message(db: Database, ident: CallerIdentity, telegram_message_id: Any) -> None:
    """Remember that this Telegram message came from `ident`, so replies to it reach its inbox."""
    register_caller(db, ident, event="telegram_message")
    if isinstance(telegram_message_id, int):
        db.record_outbound(telegram_message_id, ident.id)


def agent_display(agent: LiveAgentRecord) -> str:
    label = format_agent_label(agent.label)
    project = Path(agent.cwd).name if agent.cwd else ""
    return f"{label} · {project}" if project else label


def agent_state(agent: LiveAgentRecord) -> str:
    """'working' | 'idle' | 'no_hook' (can't be reached automatically)."""
    if not agent.has_hook:
        return "no_hook"
    seen = parse_iso(agent.last_seen_at)
    if agent.last_event in ("Stop", "SessionEnd") or not seen or utcnow() - seen > WORKING_WINDOW:
        return "idle"
    return "working"


def delivery_note(agent: LiveAgentRecord) -> str:
    state = agent_state(agent)
    if state == "working":
        return "It's working right now and will see it after its current step."
    if state == "idle":
        return "It's idle right now, so it will see it the next time the session runs."
    return (
        "This agent doesn't have the ScreenPulse hook, so it only sees messages "
        "when it runs `screenpulse inbox`."
    )


FORK_SUMMARY_SOURCE = "fork_summary"


def format_fork_summary(user_text: str, reply: str) -> str:
    clipped = reply if len(reply) <= 1500 else reply[:1500] + "…"
    return (
        f"While you were idle, the user sent: «{user_text}». A forked copy of this session (same "
        f"history) already handled it and replied on Telegram: «{clipped}». Any changes it made "
        "are already in the working tree. Don't redo it; just take it into account."
    )


def format_inbox_context(messages: list[InboxMessageRecord]) -> str:
    """Text handed to the agent (hook additionalContext / Stop reason / `inbox` output)."""
    fyi = [m for m in messages if m.source == FORK_SUMMARY_SOURCE]
    messages = [m for m in messages if m.source != FORK_SUMMARY_SOURCE]
    if not messages:
        return "📬 ScreenPulse inbox, for your information (no action needed):\n\n" + "\n\n".join(
            m.text for m in fyi
        )
    lines = [
        f"📬 The user sent you {'a message' if len(messages) == 1 else f'{len(messages)} messages'} "
        "on Telegram (ScreenPulse inbox) while you were working:",
        "",
    ]
    for m in messages:
        ts = parse_iso(m.created_at)
        when = ts.astimezone().strftime("%H:%M") if ts else ""
        lines.append(f"[{when}] {m.text}")
    reply_ids = [m.telegram_message_id for m in messages if m.telegram_message_id]
    reply_flag = f" --reply-to {reply_ids[-1]}" if reply_ids else ""
    lines += [
        "",
        "Act on it now. They are on their phone and cannot see your terminal output, so answer "
        "questions or status requests with "
        f'`screenpulse notify{reply_flag} "<your reply>"`. '
        "If it changes your instructions, follow it and confirm the same way.",
    ]
    if fyi:
        lines += ["", "For your information (already handled, no action needed):", *[m.text for m in fyi]]
    return "\n".join(lines)


# ---------- Claude Code hook installation ----------

HOOK_MARKER = "screenpulse.hook"
HOOK_EVENTS = ("PostToolUse", "Stop", "UserPromptSubmit", "SessionStart")
HOOK_TIMEOUT_SECONDS = 10


def default_claude_settings_path() -> Path:
    return Path.home() / ".claude" / "settings.json"


def hook_command(python: str | None = None) -> str:
    return f"{shlex.quote(python or sys.executable)} -m {HOOK_MARKER}"


def _is_ours(handler: Any) -> bool:
    return isinstance(handler, dict) and HOOK_MARKER in str(handler.get("command", ""))


def _load_settings(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return {}
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"{path} does not contain a JSON object.")
    return data


def _write_settings(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def install_hook(path: Path, *, python: str | None = None) -> dict[str, Any]:
    """Add the ScreenPulse hook to a Claude Code settings.json. Idempotent; keeps other hooks."""
    data = _load_settings(path)
    if path.exists():
        backup = path.with_name(path.name + ".screenpulse-backup")
        if not backup.exists():
            backup.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError(f"'hooks' in {path} is not an object.")
    cmd = hook_command(python)
    for event in HOOK_EVENTS:
        groups = hooks.setdefault(event, [])
        # Drop any previous ScreenPulse handler (e.g. an old python path), keep everything else.
        for group in groups:
            if isinstance(group, dict) and isinstance(group.get("hooks"), list):
                group["hooks"] = [h for h in group["hooks"] if not _is_ours(h)]
        groups[:] = [g for g in groups if not (isinstance(g, dict) and g.get("hooks") == [])]
        group: dict[str, Any] = {
            "hooks": [{"type": "command", "command": cmd, "timeout": HOOK_TIMEOUT_SECONDS}]
        }
        if event == "PostToolUse":
            group = {"matcher": "*", **group}
        groups.append(group)
    _write_settings(path, data)
    return {"path": str(path), "command": cmd, "events": list(HOOK_EVENTS)}


def uninstall_hook(path: Path) -> dict[str, Any]:
    data = _load_settings(path)
    hooks = data.get("hooks")
    removed = 0
    if isinstance(hooks, dict):
        for event in list(hooks):
            groups = hooks[event]
            if not isinstance(groups, list):
                continue
            for group in groups:
                if isinstance(group, dict) and isinstance(group.get("hooks"), list):
                    before = len(group["hooks"])
                    group["hooks"] = [h for h in group["hooks"] if not _is_ours(h)]
                    removed += before - len(group["hooks"])
            hooks[event] = [g for g in groups if not (isinstance(g, dict) and g.get("hooks") == [])]
            if not hooks[event]:
                del hooks[event]
        if not hooks:
            del data["hooks"]
        _write_settings(path, data)
    return {"path": str(path), "removed": removed}


def hook_status(path: Path) -> dict[str, Any]:
    try:
        data = _load_settings(path)
    except (ValueError, json.JSONDecodeError) as exc:
        return {"path": str(path), "installed_events": [], "error": str(exc)}
    hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
    installed = [
        event
        for event, groups in hooks.items()
        if isinstance(groups, list)
        and any(
            isinstance(g, dict) and any(_is_ours(h) for h in g.get("hooks", []) or [])
            for g in groups
        )
    ]
    return {
        "path": str(path),
        "installed_events": installed,
        "complete": all(e in installed for e in HOOK_EVENTS),
    }

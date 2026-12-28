"""Headless CLI coding agent bridge (Claude Code / pi) with session resume."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from screenpulse.config import AgentConfig, load_config
from screenpulse.db import AgentMessageRecord, AgentSessionRecord, Database

logger = logging.getLogger("screenpulse.agent")

VALID_PROVIDERS = ("claude", "pi")
VALID_PERMISSION_MODES = ("plan", "acceptEdits", "auto", "bypassPermissions", "dontAsk")

_AGENT_ALIASES: dict[str, str] = {
    "claude": "Claude Code",
    "claude-code": "Claude Code",
    "claudecode": "Claude Code",
    "claude code": "Claude Code",
    "pi": "Pi",
    "pi-agent": "Pi",
    "pi-coding-agent": "Pi",
    "codex": "Codex",
    "openai-codex": "Codex",
    "cursor": "Cursor",
    "aider": "Aider",
    "t3": "T3 Code",
    "t3-code": "T3 Code",
    "t3code": "T3 Code",
    "t3 code": "T3 Code",
}


def format_agent_label(name: str) -> str:
    """Normalize an agent identifier into a clean display label (e.g. 'claude' -> 'Claude Code')."""
    cleaned = name.strip()
    if not cleaned:
        return ""
    return _AGENT_ALIASES.get(cleaned.lower(), cleaned)


def detect_caller_agent(
    explicit: str | None = None, env: Mapping[str, str] | None = None
) -> str | None:
    """Identify which coding agent invoked ScreenPulse from explicit flag or environment."""
    if explicit is not None and explicit.strip():
        return format_agent_label(explicit)

    environ = os.environ if env is None else env
    if environ.get("SCREENPULSE_AGENT", "").strip():
        return format_agent_label(environ["SCREENPULSE_AGENT"])

    # Check Pi before Claude SDK env vars because Pi inside T3 Code may inherit CLAUDE_AGENT_SDK_VERSION
    if any(environ.get(k) for k in ("PI_CODING_AGENT", "PI_SESSION_ID", "PI_MODEL")):
        return "Pi"

    if any(environ.get(k) for k in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")):
        return "Claude Code"

    if any(environ.get(k) for k in ("CODEX_THREAD_ID", "CODEX_SANDBOX", "CODEX_CI")):
        return "Codex"

    if any(environ.get(k) for k in ("CURSOR_AGENT", "CURSOR_TRACE_ID")):
        return "Cursor"

    if any(environ.get(k) for k in ("AIDER_MODEL", "AIDER_CHAT_HISTORY_FILE")):
        return "Aider"

    if environ.get("T3CODE_THREAD_ID"):
        return "T3 Code"

    return None


def tag_message_with_agent(text: str, agent: str | None) -> str:
    """Prefix text with '[Agent Name] ' unless already prefixed or agent is empty."""
    if not agent or not agent.strip():
        return text
    label = format_agent_label(agent)
    if not label:
        return text
    if text.lstrip().lower().startswith(f"[{label.lower()}]"):
        return text
    return f"[{label}] {text}"


class AgentError(RuntimeError):
    """Raised when the agent bridge cannot start or complete a turn."""


@dataclass
class AgentTurnResult:
    ok: bool
    reply: str
    session_record: AgentSessionRecord
    message_record: AgentMessageRecord
    provider: str
    cwd: str
    session_id: str
    status: str  # 'ok' | 'error' | 'cancelled' | 'timeout'
    duration_ms: int
    cost_usd: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reply": self.reply,
            "provider": self.provider,
            "cwd": self.cwd,
            "session_id": self.session_id,
            "status": self.status,
            "duration_ms": self.duration_ms,
            "cost_usd": self.cost_usd,
            "session": self.session_record.to_dict(),
            "message": self.message_record.to_dict(),
        }


def resolve_agent_binary(provider: str, custom_binary: str = "") -> str | None:
    """Locate the CLI executable for `claude` or `pi`, even under minimal launchd PATH."""
    if custom_binary.strip():
        expanded = Path(custom_binary.strip()).expanduser()
        if expanded.exists() and os.access(expanded, os.X_OK):
            return str(expanded)
        found = shutil.which(custom_binary.strip())
        if found:
            return found

    direct = shutil.which(provider)
    if direct:
        return direct

    candidates: list[Path] = [
        Path("/opt/homebrew/bin") / provider,
        Path("/usr/local/bin") / provider,
        Path.home() / ".local" / "bin" / provider,
        Path.home() / ".claude" / "local" / provider,
    ]
    nvm_root = Path.home() / ".nvm" / "versions" / "node"
    if nvm_root.exists():
        for version_dir in sorted(nvm_root.iterdir(), reverse=True):
            candidates.append(version_dir / "bin" / provider)

    for cand in candidates:
        if cand.exists() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def list_project_dirs(
    projects_root: str = "~/projects", *, sort_by: str = "name"
) -> list[dict[str, Any]]:
    """List non-hidden project folders under projects_root with stable 1-based indexes."""
    root = Path(projects_root).expanduser()
    if not root.is_dir():
        return []
    dirs = [
        child
        for child in sorted(root.iterdir(), key=lambda p: p.name.lower())
        if child.is_dir() and not child.name.startswith(".")
    ]
    items: list[dict[str, Any]] = []
    for idx, child in enumerate(dirs, start=1):
        try:
            mtime = child.stat().st_mtime
        except OSError:
            mtime = 0.0
        items.append(
            {
                "index": idx,
                "name": child.name,
                "path": str(child.resolve()),
                "mtime": mtime,
            }
        )
    if sort_by == "recent":
        items.sort(key=lambda x: x["mtime"], reverse=True)
    return items


def resolve_project_dir(target: str, *, projects_root: str = "~/projects") -> Path:
    """Resolve a project number, name/substring (under projects_root), or path into an existing directory."""
    raw = target.strip()
    if not raw:
        root = Path(projects_root).expanduser().resolve()
        if root.is_dir():
            return root
        return Path.home().resolve()

    direct = Path(raw).expanduser()
    if direct.is_absolute() or raw.startswith("~") or raw.startswith(".") or "/" in raw:
        resolved = direct.resolve()
        if not resolved.is_dir():
            raise AgentError(f"Directory does not exist: {resolved}")
        return resolved

    root = Path(projects_root).expanduser()
    projects = list_project_dirs(projects_root)

    # 1. Exact or case-insensitive name match (canonical on-disk casing)
    low = raw.lower()
    for p in projects:
        if p["name"] == raw:
            return Path(p["path"])
    for p in projects:
        if p["name"].lower() == low:
            return Path(p["path"])

    # 2. Numeric index from `/projects` list (e.g. `/project 42`)
    if raw.isdigit():
        idx = int(raw)
        if 1 <= idx <= len(projects):
            return Path(projects[idx - 1]["path"])
        raise AgentError(f"Project #{idx} is out of range (1..{len(projects)}). Use /projects.")

    # 3. Unambiguous substring match (e.g. `/project qwen3`)
    matches = [p for p in projects if low in p["name"].lower()]
    if len(matches) == 1:
        return Path(matches[0]["path"])
    if len(matches) > 1:
        preview = "\n".join(f"  {m['index']}. {m['name']}" for m in matches[:15])
        raise AgentError(
            f"Multiple projects match {target!r}. Pick by number or exact name:\n{preview}"
        )

    under_root = (root / raw).resolve()
    if under_root.is_dir():
        return under_root

    raise AgentError(
        f"Project {target!r} not found under {root}. Use '/projects' or '/projects <search>'."
    )


def build_agent_command(
    *,
    provider: str,
    binary: str,
    prompt: str,
    session_id: str = "",
    continue_latest: bool = False,
    permission_mode: str = "auto",
    model: str = "",
) -> list[str]:
    """Construct the headless CLI invocation for Claude Code or pi."""
    prov = provider.strip().lower()
    if prov == "claude":
        mode = permission_mode if permission_mode in VALID_PERMISSION_MODES else "auto"
        cmd = [
            binary,
            "-p",
            "--output-format",
            "json",
            "--permission-mode",
            mode,
            "--permission-prompts",
            "none",
        ]
        if continue_latest:
            cmd.append("--continue")
        elif session_id:
            cmd.extend(["--resume", session_id])
        if model.strip():
            cmd.extend(["--model", model.strip()])
        # "--" ends option parsing so a prompt like "--help" or "- fix tests" is never read as a flag.
        cmd.extend(["--", prompt])
        return cmd

    if prov == "pi":
        cmd = [binary, "-p"]
        if continue_latest:
            cmd.append("--continue")
        elif session_id:
            cmd.extend(["--session-id", session_id])
        if permission_mode == "plan":
            cmd.extend(["--tools", "read"])
        if model.strip():
            cmd.extend(["--model", model.strip()])
        cmd.extend(["--", prompt])
        return cmd

    raise AgentError(f"Unsupported agent provider {provider!r}. Use 'claude' or 'pi'.")


def parse_claude_json_output(
    stdout: str, stderr: str, returncode: int
) -> tuple[str, str | None, float | None, bool]:
    """Parse `claude -p --output-format json` stdout -> (reply, session_id, cost_usd, is_error)."""
    text = stdout.strip()
    if text:
        # Handle either single JSON object or trailing JSON line
        candidates = [text]
        if "\n" in text:
            candidates.append(text.splitlines()[-1].strip())
        for cand in candidates:
            try:
                data = json.loads(cand)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict) and ("result" in data or "session_id" in data):
                reply = str(data.get("result") or "").strip()
                sid = str(data.get("session_id") or "").strip() or None
                cost = data.get("total_cost_usd")
                cost_f = float(cost) if isinstance(cost, (int, float)) else None
                is_err = bool(data.get("is_error")) or returncode != 0
                denials = data.get("permission_denials") or []
                if denials and not reply:
                    reply = (
                        f"Permission denied for {len(denials)} tool call(s) under current permission mode. "
                        "Use '/agent claude auto' or '/agent claude bypassPermissions' if you want tool execution."
                    )
                if not reply:
                    reply = stderr.strip() or "(empty response)"
                return reply, sid, cost_f, is_err

    combined = text or stderr.strip() or f"Claude exited with code {returncode}"
    return combined, None, None, returncode != 0


class AgentBridge:
    """Manages active sessions, subprocess execution, cancellation, and Telegram background turns."""

    def __init__(
        self,
        db: Database,
        *,
        on_event: Callable[[str, dict[str, Any] | None], None] | None = None,
    ) -> None:
        self.db = db
        self._on_event = on_event
        self._lock = asyncio.Lock()
        self._active_proc: asyncio.subprocess.Process | None = None
        self._active_task: asyncio.Task[None] | None = None
        self._running: bool = False
        self._running_prompt: str = ""
        self._running_started_at: float | None = None
        self._cancelled_flag: bool = False
        self._pending_new_sessions: set[str] = set()

    def _emit(self, event_type: str, payload: dict[str, Any] | None = None) -> None:
        if self._on_event:
            self._on_event(event_type, payload)

    @property
    def is_running(self) -> bool:
        return self._running

    def get_current_session(self, cfg: AgentConfig | None = None) -> AgentSessionRecord:
        cfg = cfg or load_config().agent
        active = self.db.get_active_agent_session()
        if active:
            return active
        try:
            cwd = str(resolve_project_dir(cfg.default_cwd, projects_root=cfg.projects_root))
        except AgentError:
            cwd = str(Path.home().resolve())
        return self.db.get_or_create_agent_session(provider=cfg.provider, cwd=cwd, activate=True)

    def switch_project(self, target: str) -> AgentSessionRecord:
        cfg = load_config().agent
        resolved = str(resolve_project_dir(target, projects_root=cfg.projects_root))
        active = self.db.get_active_agent_session()
        provider = active.provider if active else cfg.provider
        sess = self.db.get_or_create_agent_session(provider=provider, cwd=resolved, activate=True)
        self.db.log_event("info", "agent", f"Switched agent project to {resolved} ({provider}).")
        self._emit("agent_status", self.get_status())
        return sess

    def switch_provider(self, provider: str) -> AgentSessionRecord:
        prov = provider.strip().lower()
        if prov not in VALID_PROVIDERS:
            raise AgentError(f"Provider must be one of: {', '.join(VALID_PROVIDERS)}")
        current = self.get_current_session()
        sess = self.db.get_or_create_agent_session(provider=prov, cwd=current.cwd, activate=True)
        self.db.log_event("info", "agent", f"Switched agent provider to {prov} in {current.cwd}.")
        self._emit("agent_status", self.get_status())
        return sess

    def reset_session(self, *, cwd: str | None = None, provider: str | None = None) -> AgentSessionRecord:
        current = self.get_current_session()
        cfg = load_config().agent
        eff_cwd = (
            str(resolve_project_dir(cwd, projects_root=cfg.projects_root))
            if cwd
            else current.cwd
        )
        eff_prov = (provider or current.provider).strip().lower()
        sess = self.db.reset_agent_session(provider=eff_prov, cwd=eff_cwd)
        self._pending_new_sessions.add(sess.id)
        self.db.log_event("info", "agent", f"Started new {eff_prov} session in {eff_cwd}.")
        self._emit("agent_status", self.get_status())
        return sess

    def get_status(self) -> dict[str, Any]:
        cfg = load_config().agent
        sess = self.get_current_session(cfg)
        claude_bin = resolve_agent_binary("claude", cfg.binary if cfg.provider == "claude" else "")
        pi_bin = resolve_agent_binary("pi", cfg.binary if cfg.provider == "pi" else "")
        elapsed = (
            int(time.monotonic() - self._running_started_at)
            if self._running and self._running_started_at
            else 0
        )
        return {
            "enabled": cfg.enabled,
            "plain_text_to_agent": cfg.plain_text_to_agent,
            "continue_latest": cfg.continue_latest,
            "permission_mode": cfg.permission_mode,
            "model": cfg.model,
            "timeout_seconds": cfg.timeout_seconds,
            "projects_root": str(Path(cfg.projects_root).expanduser()),
            "running": self._running,
            "running_prompt": self._running_prompt if self._running else "",
            "running_elapsed_seconds": elapsed,
            "session": sess.to_dict(),
            "binaries": {
                "claude": claude_bin,
                "pi": pi_bin,
            },
        }

    async def cancel(self) -> bool:
        """Terminate an in-flight agent subprocess immediately."""
        if not self._running:
            return False
        self._cancelled_flag = True
        proc = self._active_proc
        if proc and proc.returncode is None:
            try:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except asyncio.TimeoutError:
                    proc.kill()
            except ProcessLookupError:
                pass
        self.db.log_event("warning", "agent", "Cancelled active agent turn.")
        self._emit("agent_status", self.get_status())
        return True

    async def run_turn(
        self,
        prompt: str,
        *,
        cwd: str | None = None,
        provider: str | None = None,
        permission_mode: str | None = None,
        model: str | None = None,
        new_session: bool = False,
        source: str = "telegram",
    ) -> AgentTurnResult:
        clean_prompt = prompt.strip()
        if not clean_prompt:
            raise AgentError("Prompt cannot be empty.")

        if self._lock.locked():
            raise AgentError("Agent is busy with another prompt. Wait or send /cancel.")

        async with self._lock:
            cfg = load_config().agent
            if not cfg.enabled and source == "telegram":
                raise AgentError("Agent bridge is disabled in settings.")

            if new_session:
                sess = self.reset_session(cwd=cwd, provider=provider)
            elif cwd or provider:
                current = self.get_current_session(cfg)
                eff_cwd = (
                    str(resolve_project_dir(cwd, projects_root=cfg.projects_root))
                    if cwd
                    else current.cwd
                )
                eff_prov = (provider or current.provider).strip().lower()
                sess = self.db.get_or_create_agent_session(
                    provider=eff_prov, cwd=eff_cwd, activate=True
                )
            else:
                sess = self.get_current_session(cfg)

            eff_provider = sess.provider
            eff_cwd = sess.cwd
            eff_perm = permission_mode or cfg.permission_mode
            eff_model = model if model is not None else cfg.model

            binary = resolve_agent_binary(
                eff_provider, cfg.binary if eff_provider == cfg.provider else ""
            )
            if not binary:
                raise AgentError(
                    f"Could not find '{eff_provider}' executable on PATH. "
                    "Install it or set agent.binary in ~/.screenpulse/config.toml."
                )

            # Decide whether to continue the latest terminal session in eff_cwd,
            # resume a dedicated ScreenPulse session_id, or start a fresh turn (/new).
            force_fresh = new_session or (sess.id in self._pending_new_sessions)
            use_continue = bool(cfg.continue_latest and not force_fresh)
            self._pending_new_sessions.discard(sess.id)

            session_id = "" if (use_continue or force_fresh) else sess.session_id
            if eff_provider == "pi" and not use_continue and not session_id:
                session_id = str(uuid.uuid4())

            cmd = build_agent_command(
                provider=eff_provider,
                binary=binary,
                prompt=clean_prompt,
                session_id=session_id,
                continue_latest=use_continue,
                permission_mode=eff_perm,
                model=eff_model,
            )

            self._running_prompt = clean_prompt
            t0 = time.monotonic()
            status, stdout_str, stderr_str, rc = await self._execute(
                cmd, cwd=eff_cwd, provider=eff_provider, binary=binary, timeout=cfg.timeout_seconds
            )
            reply = ""
            new_sid: str | None = session_id or None
            cost_usd: float | None = None
            if status == "timeout":
                reply = f"⏱ Agent timed out after {cfg.timeout_seconds}s."
            elif status == "cancelled":
                reply = "🛑 Cancelled."
            elif status == "error" and rc is None:
                reply = stderr_str
            elif eff_provider == "claude":
                reply, parsed_sid, cost_usd, is_err = parse_claude_json_output(stdout_str, stderr_str, rc or 0)
                if parsed_sid:
                    new_sid = parsed_sid
                status = "error" if is_err else "ok"
            else:
                reply = stdout_str.strip() or stderr_str.strip() or "(empty response)"
                status = "error" if (rc or 0) != 0 else "ok"

            duration_ms = int((time.monotonic() - t0) * 1000)

            updated_sess = self.db.update_agent_session(
                sess.id,
                session_id=new_sid or sess.session_id,
                turn_count=sess.turn_count + (1 if status == "ok" else 0),
                last_prompt=clean_prompt,
            )
            assert updated_sess is not None

            msg_rec = self.db.record_agent_message(
                session_record_id=updated_sess.id,
                source=source,
                provider=eff_provider,
                cwd=eff_cwd,
                prompt=clean_prompt,
                reply=reply,
                status=status,
                duration_ms=duration_ms,
                cost_usd=cost_usd,
            )
            self.db.log_event(
                "info" if status == "ok" else "warning",
                "agent",
                f"[{source}] {eff_provider} ({Path(eff_cwd).name}) -> {status} in {duration_ms/1000:.1f}s",
            )
            self._emit("agent_message", msg_rec.to_dict())
            self._emit("agent_status", self.get_status())

            return AgentTurnResult(
                ok=status == "ok",
                reply=reply,
                session_record=updated_sess,
                message_record=msg_rec,
                provider=eff_provider,
                cwd=eff_cwd,
                session_id=updated_sess.session_id,
                status=status,
                duration_ms=duration_ms,
                cost_usd=cost_usd,
            )

    @staticmethod
    def _child_env(binary: str, provider: str) -> dict[str, str]:
        # Rich PATH under launchd (Homebrew, nvm, ~/.local/bin for the screenpulse CLI).
        env = os.environ.copy()
        extra_paths = [
            str(Path.home() / ".local" / "bin"),
            "/opt/homebrew/bin",
            "/usr/local/bin",
            str(Path(binary).parent),
        ]
        current_path = env.get("PATH", "")
        env["PATH"] = ":".join(extra_paths + ([current_path] if current_path else []))
        env["SCREENPULSE_AGENT"] = format_agent_label(provider)
        env["SCREENPULSE_BRIDGE"] = "1"  # tells the ScreenPulse hook this is a one-shot run
        return env

    async def _execute(
        self, cmd: list[str], *, cwd: str, provider: str, binary: str, timeout: int
    ) -> tuple[str, str, str, int | None]:
        """Run one headless agent process. Returns (status, stdout, stderr, returncode).

        status is 'ok' (process finished; caller inspects output), 'timeout', 'cancelled' or
        'error' (could not start: returncode None, message in stderr). Callers hold self._lock.
        """
        self._running = True
        self._running_started_at = time.monotonic()
        self._cancelled_flag = False
        self._emit("agent_status", self.get_status())
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=cwd,
                env=self._child_env(binary, provider),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            self._active_proc = proc
            try:
                raw_out, raw_err = await asyncio.wait_for(
                    proc.communicate(), timeout=max(15, int(timeout))
                )
            except asyncio.TimeoutError:
                try:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except Exception:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                return "timeout", "", "", proc.returncode
            out = raw_out.decode("utf-8", errors="replace")
            err = raw_err.decode("utf-8", errors="replace")
            if self._cancelled_flag:
                return "cancelled", out, err, proc.returncode
            return "ok", out, err, proc.returncode or 0
        except Exception as exc:
            return "error", "", f"Failed to execute {provider}: {exc}", None
        finally:
            self._active_proc = None
            self._running = False
            self._running_prompt = ""
            self._running_started_at = None

    async def run_fork(self, *, session_id: str, cwd: str, prompt: str) -> tuple[str, str]:
        """Answer from a forked copy of an existing Claude Code session (full history, new id).

        The original session is not touched. Returns (status, reply).
        """
        if self._lock.locked():
            raise AgentError("The agent bridge is busy with another prompt. Try again in a moment.")
        async with self._lock:
            cfg = load_config().agent
            binary = resolve_agent_binary("claude", cfg.binary if cfg.provider == "claude" else "")
            if not binary:
                raise AgentError("Could not find the 'claude' executable on PATH.")
            if not Path(cwd).is_dir():
                raise AgentError(f"Project directory no longer exists: {cwd}")
            mode = cfg.permission_mode if cfg.permission_mode in VALID_PERMISSION_MODES else "auto"
            cmd = [
                binary, "-p", "--output-format", "json",
                "--permission-mode", mode, "--permission-prompts", "none",
                "--resume", session_id, "--fork-session",
            ]
            if cfg.model.strip():
                cmd.extend(["--model", cfg.model.strip()])
            cmd.extend(["--", prompt])
            self._running_prompt = prompt
            status, out, err, rc = await self._execute(
                cmd, cwd=cwd, provider="claude", binary=binary, timeout=cfg.timeout_seconds
            )
            if status == "timeout":
                return status, f"⏱ The forked copy timed out after {cfg.timeout_seconds}s."
            if status == "cancelled":
                return status, "🛑 Cancelled."
            if status == "error" and rc is None:
                return status, err
            reply, _sid, _cost, is_err = parse_claude_json_output(out, err, rc or 0)
            self.db.log_event(
                "info" if not is_err else "warning",
                "agent",
                f"[fork] claude ({Path(cwd).name}) from session {session_id[:8]} -> {'error' if is_err else 'ok'}",
            )
            return ("error" if is_err else "ok"), reply

    def start_background_turn(
        self,
        prompt: str,
        *,
        send_reply: Callable[[str], Awaitable[None]],
        send_typing: Callable[[], Awaitable[None]] | None = None,
        source: str = "telegram",
    ) -> str | None:
        """Start an agent turn without blocking Telegram polling; returns error/notice text if rejected."""
        if self._running or self._lock.locked():
            return "⏳ Agent is already working on your previous prompt. Send /cancel to stop it."

        cfg = load_config().agent
        if not cfg.enabled:
            return "Agent bridge is disabled. Enable it in Dashboard -> Settings."

        async def _runner() -> None:
            typing_stop = asyncio.Event()

            async def _typing_loop() -> None:
                if not send_typing:
                    return
                while not typing_stop.is_set():
                    await send_typing()
                    try:
                        await asyncio.wait_for(typing_stop.wait(), timeout=4.5)
                    except asyncio.TimeoutError:
                        pass

            typing_task = asyncio.create_task(_typing_loop())
            try:
                res = await self.run_turn(prompt, source=source)
                if res.status == "cancelled":
                    return  # /cancel already replied to user
                proj_name = Path(res.cwd).name or res.cwd
                secs = res.duration_ms / 1000.0
                agent_label = format_agent_label(res.provider)
                header = f"🤖 [{agent_label}] ({proj_name} • {secs:.1f}s)"
                if res.status != "ok":
                    header = f"⚠️ [{agent_label}] ({proj_name} • {res.status})"
                await send_reply(f"{header}\n\n{res.reply}")
            except Exception as exc:
                await send_reply(f"⚠️ Agent error: {exc}")
            finally:
                typing_stop.set()
                typing_task.cancel()
                try:
                    await typing_task
                except asyncio.CancelledError:
                    pass

        self._active_task = asyncio.create_task(_runner(), name="agent-background-turn")
        return None

"""FastAPI local server: REST API, SSE live events, scheduler, Telegram bot, and web UI."""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from screenpulse import __version__
from screenpulse.agent import (
    VALID_PERMISSION_MODES,
    VALID_PROVIDERS,
    AgentError,
    list_project_dirs,
)
from screenpulse.awake import get_awake_status, turn_off_awake, turn_on_awake
from screenpulse.capture import (
    CaptureError,
    capture_screenshot,
    check_screen_recording_permission,
    is_macos,
    is_screen_locked,
    list_displays,
    list_windows,
    parse_region,
)
from screenpulse.config import get_home_dir, load_config, save_config
from screenpulse.db import Database
from screenpulse.durations import parse_duration_seconds, parse_expiry, validate_cron
from screenpulse.engine import TELEGRAM_BOT_COMMANDS, EventBus, ScreenPulseEngine
from screenpulse.human import HumanRequestError
from screenpulse.inbox import CallerIdentity, compute_agent_id, register_agent_message
from screenpulse.scheduler import ScheduleRunner
from screenpulse.telegram import TelegramBotPoller, TelegramClient, TelegramError

WEB_DIR = Path(__file__).parent / "web"

LOOPBACK_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "::1"})
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _hostname(value: str) -> str:
    """Extract the lowercase hostname from a Host header or Origin URL (ports/brackets stripped)."""
    raw = value.strip().lower()
    if "://" in raw:
        raw = raw.split("://", 1)[1]
    raw = raw.split("/", 1)[0]
    if raw.startswith("["):  # IPv6 literal: [::1]:7842
        return raw[1:].split("]", 1)[0]
    return raw.rsplit(":", 1)[0] if raw.count(":") == 1 else raw


class LocalOriginGuard:
    """Reject DNS-rebinding and cross-site requests against the local dashboard/API.

    - Every request must carry a Host header naming a loopback address (or the configured
      bind host). A rebinding attack arrives with Host: attacker.example and is refused.
    - State-changing requests that carry an Origin header must come from an allowed host,
      so a page on another site cannot POST to /api/... (CSRF). CLI/httpx callers send no
      Origin and are unaffected.
    """

    def __init__(self, app: Any, *, extra_hosts: set[str] | None = None) -> None:
        self.app = app
        self.allowed = set(LOOPBACK_HOSTNAMES) | {h.lower() for h in (extra_hosts or set())}

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        reason = None
        if _hostname(headers.get("host", "")) not in self.allowed:
            reason = "Host not allowed"
        elif scope.get("method", "GET").upper() not in SAFE_METHODS:
            origin = headers.get("origin")
            if origin is not None and _hostname(origin) not in self.allowed:
                reason = "Cross-origin request refused"
            elif origin is None and headers.get("sec-fetch-site") == "cross-site":
                reason = "Cross-site request refused"
        if reason is None:
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        body = f'{{"detail":"{reason}"}}'.encode()
        await send(
            {
                "type": "http.response.start",
                "status": 403,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


# ---------- Request Models ----------


class PreviewRequest(BaseModel):
    target_type: str = "display"
    target_value: str = "1"


class SnapRequest(BaseModel):
    target_type: str | None = None
    target_value: str | None = None
    caption: str | None = None
    agent: str | None = None
    hd_mode: bool | None = None
    send_to_telegram: bool = True
    silent: bool = False


class NotifyRequest(BaseModel):
    text: str = Field(..., min_length=1)
    agent: str | None = None
    silent: bool = False


class ScheduleCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    trigger_type: str = "interval"  # 'interval' | 'cron'
    trigger_value: str = "15m"  # duration string/seconds or cron expr
    target_type: str = "display"  # 'display' | 'window' | 'region'
    target_value: str = "1"
    hd_mode: bool = False
    caption_template: str = "[{job_name}] {timestamp} • {target}"
    only_if_changed: bool = False
    change_threshold: float = 0.005
    stall_after_ticks: int | None = None
    until: str | None = None
    enabled: bool = True


class ScheduleUpdateRequest(BaseModel):
    name: str | None = None
    enabled: bool | None = None
    trigger_type: str | None = None
    trigger_value: str | None = None
    target_type: str | None = None
    target_value: str | None = None
    hd_mode: bool | None = None
    caption_template: str | None = None
    only_if_changed: bool | None = None
    change_threshold: float | None = None
    stall_after_ticks: int | None = None
    until: str | None = None
    clear_expiry: bool = False


class ResendRequest(BaseModel):
    hd_mode: bool | None = None


class AwakeRequest(BaseModel):
    enabled: bool
    duration: str = "4h"


class AgentAskRequest(BaseModel):
    prompt: str = Field(..., min_length=1)
    cwd: str | None = None
    provider: str | None = None
    permission_mode: str | None = None
    new_session: bool = False


class AgentProjectRequest(BaseModel):
    target: str = Field(..., min_length=1)
    provider: str | None = None


class AgentNewSessionRequest(BaseModel):
    cwd: str | None = None
    provider: str | None = None


class SettingsUpdateRequest(BaseModel):
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    telegram_bot_enabled: bool | None = None
    telegram_default_hd: bool | None = None
    default_target_type: str | None = None
    default_target_value: str | None = None
    jpeg_quality: int | None = None
    photo_max_width: int | None = None
    skip_when_locked: bool | None = None
    notify_on_lock: bool | None = None
    max_captures: int | None = None
    max_days: int | None = None
    agent_enabled: bool | None = None
    agent_provider: str | None = None
    agent_permission_mode: str | None = None
    agent_projects_root: str | None = None
    agent_default_cwd: str | None = None
    agent_model: str | None = None
    agent_timeout_seconds: int | None = None
    agent_plain_text_to_agent: bool | None = None
    agent_continue_latest: bool | None = None


class HumanAskRequest(BaseModel):
    question: str = Field(..., min_length=1)
    choices: list[str] = Field(default_factory=list)
    agent: str | None = None
    cwd: str | None = None
    session_id: str | None = None
    expires_in_seconds: int | None = Field(default=None, gt=0)
    default_answer: str | None = None


class HumanAnswerRequest(BaseModel):
    answer: str = Field(..., min_length=1)


class TelegramDetectRequest(BaseModel):
    bot_token: str | None = None


class TelegramTestRequest(BaseModel):
    bot_token: str | None = None
    chat_id: str | None = None


def create_app(
    *,
    db: Database | None = None,
    enable_background: bool = True,
    enable_bot: bool = True,
    telegram_factory: Any | None = None,
) -> FastAPI:
    database = db or Database()
    bus = EventBus()
    engine = ScreenPulseEngine(database, event_bus=bus, telegram_factory=telegram_factory)
    scheduler = ScheduleRunner(engine)
    started_at = time.monotonic()

    def _get_bot_creds() -> tuple[str, str, bool]:
        cfg = load_config()
        return (
            cfg.telegram.bot_token,
            cfg.telegram.chat_id,
            bool(enable_bot and cfg.telegram.bot_enabled),
        )

    bot_poller = TelegramBotPoller(
        get_credentials=_get_bot_creds,
        on_command=engine.handle_telegram_command,
        on_message=engine.handle_telegram_text,
        on_callback=engine.handle_telegram_callback,
        on_reply=engine.handle_telegram_reply,
        bot_commands=TELEGRAM_BOT_COMMANDS,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if enable_background:
            scheduler.start()
            engine.human.start()
            if enable_bot:
                bot_poller.start()
            database.log_event("info", "server", "ScreenPulse server started.")
        try:
            yield
        finally:
            if enable_background:
                await bot_poller.stop()
                await engine.human.stop()
                await scheduler.stop()

    app = FastAPI(title="ScreenPulse", version=__version__, lifespan=lifespan)
    bind_host = load_config().server.host.strip().lower()
    extra_hosts = {bind_host} if bind_host and bind_host not in ("0.0.0.0", "::") else set()
    app.add_middleware(LocalOriginGuard, extra_hosts=extra_hosts)
    app.state.engine = engine
    app.state.scheduler = scheduler
    app.state.bot_poller = bot_poller
    app.state.db = database

    if WEB_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(WEB_DIR / "index.html")

    # ---------- Status & Diagnostics ----------

    @app.get("/api/status")
    async def get_status() -> dict[str, Any]:
        cfg = load_config()
        schedules = database.list_schedules()
        active_count = sum(1 for s in schedules if s.enabled)
        latest = database.list_captures(limit=1)
        return {
            "version": __version__,
            "uptime_seconds": int(time.monotonic() - started_at),
            "scheduler_running": scheduler.running,
            "scheduler_paused": cfg.scheduler.paused,
            "bot_polling": bot_poller.running and cfg.telegram.bot_enabled and cfg.telegram.is_configured,
            "bot_last_error": bot_poller.last_error,
            "telegram_configured": cfg.telegram.is_configured,
            "schedules_total": len(schedules),
            "schedules_active": active_count,
            "captures_total": database.count_captures(),
            "last_capture": latest[0].to_dict() if latest else None,
            "awake": get_awake_status().to_dict(),
            "screen_locked": is_screen_locked(),
            "agent": engine.agent.get_status(),
        }

    @app.get("/api/doctor")
    async def get_doctor() -> dict[str, Any]:
        cfg = load_config()
        perm = check_screen_recording_permission()
        displays = await asyncio.to_thread(list_displays)
        tg_ok = False
        tg_bot_username = None
        tg_error = None

        if cfg.telegram.bot_token:
            try:
                client = engine.make_telegram_client(cfg)
                me = await client.get_me()
                tg_ok = True
                tg_bot_username = me.get("username")
            except Exception as exc:
                tg_error = str(exc)
        else:
            tg_error = "Bot token not configured."

        return {
            "platform": "macOS" if is_macos() else "other",
            "screen_recording_permission": perm,
            "screen_locked": is_screen_locked(),
            "displays_count": len(displays),
            "telegram_token_set": bool(cfg.telegram.bot_token),
            "telegram_chat_id_set": bool(cfg.telegram.chat_id),
            "telegram_auth_ok": tg_ok,
            "telegram_bot_username": tg_bot_username,
            "telegram_error": tg_error,
            "db_path": str(database.path),
            "agent_binaries": engine.agent.get_status()["binaries"],
        }

    # ---------- Targets & Preview ----------

    @app.get("/api/displays")
    async def api_displays() -> dict[str, Any]:
        displays = await asyncio.to_thread(list_displays)
        return {"displays": [d.to_dict() for d in displays]}

    @app.get("/api/windows")
    async def api_windows() -> dict[str, Any]:
        windows = await asyncio.to_thread(list_windows)
        return {"windows": [w.to_dict() for w in windows]}

    @app.post("/api/preview")
    async def api_preview(req: PreviewRequest) -> dict[str, Any]:
        preview_path = get_home_dir() / "preview.png"
        try:
            res = await asyncio.to_thread(
                capture_screenshot,
                target_type=req.target_type,
                target_value=req.target_value,
                output_path=preview_path,
            )
        except CaptureError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        display_meta = None
        if req.target_type == "display" and req.target_value.isdigit():
            idx = int(req.target_value)
            for d in list_displays():
                if d.index == idx:
                    display_meta = d.to_dict()
                    break

        return {
            "preview_url": f"/api/preview/image?t={int(time.time() * 1000)}",
            "width": res.width,
            "height": res.height,
            "target_type": req.target_type,
            "target_value": req.target_value,
            "resolved_target": res.resolved_target,
            "display": display_meta,
        }

    @app.get("/api/preview/image")
    async def api_preview_image() -> FileResponse:
        preview_path = get_home_dir() / "preview.png"
        if not preview_path.exists():
            raise HTTPException(status_code=404, detail="No preview image captured yet.")
        return FileResponse(
            preview_path,
            media_type="image/png",
            headers={"Cache-Control": "no-store"},
        )

    # ---------- Instant Capture & Notification ----------

    @app.post("/api/snap")
    async def api_snap(req: SnapRequest) -> dict[str, Any]:
        rec = await engine.capture_and_deliver(
            target_type=req.target_type,
            target_value=req.target_value,
            caption=req.caption,
            hd_mode=req.hd_mode,
            send_to_telegram=req.send_to_telegram,
            silent=req.silent,
            source="dashboard",
            agent=req.agent,
            check_lock=False,
        )
        return {"ok": rec.delivery_status in ("sent", "local_only"), "capture": rec.to_dict()}

    @app.post("/api/notify")
    async def api_notify(req: NotifyRequest) -> dict[str, Any]:
        try:
            return await engine.send_notification(req.text, silent=req.silent, agent=req.agent)
        except TelegramError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # ---------- Schedules ----------

    @app.get("/api/schedules")
    async def api_list_schedules() -> dict[str, Any]:
        schedules = database.list_schedules()
        return {"schedules": [s.to_dict() for s in schedules]}

    @app.post("/api/schedules")
    async def api_create_schedule(req: ScheduleCreateRequest) -> dict[str, Any]:
        ttype = req.trigger_type.strip().lower()
        if ttype == "interval":
            try:
                trig_val = str(parse_duration_seconds(req.trigger_value))
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        elif ttype == "cron":
            try:
                trig_val = validate_cron(req.trigger_value)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        else:
            raise HTTPException(
                status_code=400, detail="trigger_type must be 'interval' or 'cron'."
            )

        if req.target_type == "region":
            try:
                parse_region(req.target_value)
            except CaptureError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        expires_at = None
        if req.until:
            try:
                expires_at = parse_expiry(req.until).isoformat()
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        if database.get_schedule(req.name.strip()):
            raise HTTPException(
                status_code=409,
                detail=f"A schedule named {req.name!r} already exists.",
            )

        sched = database.create_schedule(
            name=req.name.strip(),
            trigger_type=ttype,
            trigger_value=trig_val,
            target_type=req.target_type.strip().lower(),
            target_value=req.target_value.strip(),
            hd_mode=req.hd_mode,
            caption_template=req.caption_template,
            only_if_changed=req.only_if_changed,
            change_threshold=req.change_threshold,
            stall_after_ticks=req.stall_after_ticks,
            expires_at=expires_at,
            enabled=req.enabled,
        )
        engine.notify_schedule_change()
        database.log_event("info", "scheduler", f"Created schedule '{sched.name}'.")
        return {"schedule": sched.to_dict()}

    @app.patch("/api/schedules/{schedule_id}")
    async def api_update_schedule(
        schedule_id: str, req: ScheduleUpdateRequest
    ) -> dict[str, Any]:
        existing = database.get_schedule(schedule_id)
        if not existing:
            raise HTTPException(status_code=404, detail="Schedule not found.")

        updates: dict[str, Any] = {}
        if req.name is not None:
            updates["name"] = req.name.strip()
        if req.enabled is not None:
            updates["enabled"] = req.enabled
        if req.trigger_type is not None or req.trigger_value is not None:
            ttype = (req.trigger_type or existing.trigger_type).strip().lower()
            raw_val = req.trigger_value if req.trigger_value is not None else existing.trigger_value
            if ttype == "interval":
                try:
                    updates["trigger_value"] = str(parse_duration_seconds(raw_val))
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
            elif ttype == "cron":
                try:
                    updates["trigger_value"] = validate_cron(raw_val)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
            else:
                raise HTTPException(status_code=400, detail="Invalid trigger_type.")
            updates["trigger_type"] = ttype

        if req.target_type is not None:
            updates["target_type"] = req.target_type.strip().lower()
        if req.target_value is not None:
            target_type_eff = updates.get("target_type", existing.target_type)
            if target_type_eff == "region":
                try:
                    parse_region(req.target_value)
                except CaptureError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
            updates["target_value"] = req.target_value.strip()

        if req.hd_mode is not None:
            updates["hd_mode"] = req.hd_mode
        if req.caption_template is not None:
            updates["caption_template"] = req.caption_template
        if req.only_if_changed is not None:
            updates["only_if_changed"] = req.only_if_changed
        if req.change_threshold is not None:
            updates["change_threshold"] = req.change_threshold
        if req.stall_after_ticks is not None:
            updates["stall_after_ticks"] = req.stall_after_ticks if req.stall_after_ticks > 0 else None
        if req.clear_expiry:
            updates["expires_at"] = None
        elif req.until:
            try:
                updates["expires_at"] = parse_expiry(req.until).isoformat()
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        updated = database.update_schedule(existing.id, **updates)
        engine.notify_schedule_change()
        assert updated is not None
        return {"schedule": updated.to_dict()}

    @app.delete("/api/schedules/{schedule_id}")
    async def api_delete_schedule(schedule_id: str) -> dict[str, Any]:
        ok = database.delete_schedule(schedule_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Schedule not found.")
        engine.notify_schedule_change()
        return {"ok": True}

    @app.post("/api/schedules/{schedule_id}/run")
    async def api_run_schedule(schedule_id: str) -> dict[str, Any]:
        sched = database.get_schedule(schedule_id)
        if not sched:
            raise HTTPException(status_code=404, detail="Schedule not found.")
        rec = await engine.capture_and_deliver(
            source="dashboard",
            schedule=sched,
            send_to_telegram=True,
            check_lock=False,
        )
        engine.notify_schedule_change()
        return {"capture": rec.to_dict()}

    @app.post("/api/scheduler/pause")
    async def api_pause_scheduler() -> dict[str, Any]:
        cfg = load_config()
        cfg.scheduler.paused = True
        save_config(cfg)
        engine.notify_schedule_change()
        return {"paused": True}

    @app.post("/api/scheduler/resume")
    async def api_resume_scheduler() -> dict[str, Any]:
        cfg = load_config()
        cfg.scheduler.paused = False
        save_config(cfg)
        engine.notify_schedule_change()
        return {"paused": False}

    @app.post("/api/scheduler/reload")
    async def api_reload_scheduler() -> dict[str, Any]:
        engine.notify_schedule_change()
        return {"ok": True}

    # ---------- Captures ----------

    @app.get("/api/captures")
    async def api_list_captures(
        limit: int = Query(default=48, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        source: str | None = None,
        schedule_id: str | None = None,
    ) -> dict[str, Any]:
        items = database.list_captures(
            limit=limit, offset=offset, source=source, schedule_id=schedule_id
        )
        return {
            "captures": [c.to_dict() for c in items],
            "total": database.count_captures(),
        }

    @app.get("/api/captures/{capture_id}/image")
    async def api_capture_image(capture_id: str) -> FileResponse:
        cap = database.get_capture(capture_id)
        if not cap or not cap.file_path:
            raise HTTPException(status_code=404, detail="Capture image not found.")
        path = Path(cap.file_path)
        if not path.exists():
            raise HTTPException(status_code=404, detail="Capture file missing on disk.")
        return FileResponse(path, media_type="image/png")

    @app.post("/api/captures/{capture_id}/resend")
    async def api_resend_capture(
        capture_id: str, req: ResendRequest | None = None
    ) -> dict[str, Any]:
        try:
            return await engine.resend_capture(
                capture_id, hd_mode=req.hd_mode if req else None
            )
        except (CaptureError, TelegramError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/captures/{capture_id}")
    async def api_delete_capture(capture_id: str) -> dict[str, Any]:
        ok = database.delete_capture(capture_id, delete_file=True)
        if not ok:
            raise HTTPException(status_code=404, detail="Capture not found.")
        bus.publish("capture_deleted", {"id": capture_id})
        return {"ok": True}

    # ---------- Awake ----------

    @app.get("/api/awake")
    async def api_get_awake() -> dict[str, Any]:
        return {"awake": get_awake_status().to_dict()}

    @app.post("/api/awake")
    async def api_set_awake(req: AwakeRequest) -> dict[str, Any]:
        try:
            if req.enabled:
                seconds = parse_duration_seconds(req.duration)
                status = turn_on_awake(seconds)
            else:
                status = turn_off_awake()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        bus.publish("awake_changed", status.to_dict())
        return {"awake": status.to_dict()}

    # ---------- Settings & Telegram Wizard ----------

    @app.get("/api/settings")
    async def api_get_settings() -> dict[str, Any]:
        cfg = load_config()
        return {"settings": cfg.to_dict(mask_secrets=True)}

    @app.put("/api/settings")
    async def api_update_settings(req: SettingsUpdateRequest) -> dict[str, Any]:
        cfg = load_config()
        if req.telegram_bot_token is not None and req.telegram_bot_token.strip():
            cfg.telegram.bot_token = req.telegram_bot_token.strip()
        if req.telegram_chat_id is not None:
            cfg.telegram.chat_id = req.telegram_chat_id.strip()
        if req.telegram_bot_enabled is not None:
            cfg.telegram.bot_enabled = req.telegram_bot_enabled
        if req.telegram_default_hd is not None:
            cfg.telegram.default_hd = req.telegram_default_hd
        if req.default_target_type is not None:
            cfg.capture.default_target_type = req.default_target_type
        if req.default_target_value is not None:
            cfg.capture.default_target_value = req.default_target_value
        if req.jpeg_quality is not None:
            cfg.capture.jpeg_quality = max(40, min(100, req.jpeg_quality))
        if req.photo_max_width is not None:
            cfg.capture.photo_max_width = max(640, min(4096, req.photo_max_width))
        if req.skip_when_locked is not None:
            cfg.capture.skip_when_locked = req.skip_when_locked
        if req.notify_on_lock is not None:
            cfg.capture.notify_on_lock = req.notify_on_lock
        if req.max_captures is not None:
            cfg.retention.max_captures = max(10, req.max_captures)
        if req.max_days is not None:
            cfg.retention.max_days = max(1, req.max_days)
        if req.agent_enabled is not None:
            cfg.agent.enabled = req.agent_enabled
        if req.agent_provider is not None and req.agent_provider.strip().lower() in VALID_PROVIDERS:
            cfg.agent.provider = req.agent_provider.strip().lower()
            engine.agent.switch_provider(cfg.agent.provider)
        if req.agent_permission_mode is not None and req.agent_permission_mode in VALID_PERMISSION_MODES:
            cfg.agent.permission_mode = req.agent_permission_mode
        if req.agent_projects_root is not None and req.agent_projects_root.strip():
            cfg.agent.projects_root = req.agent_projects_root.strip()
        if req.agent_default_cwd is not None and req.agent_default_cwd.strip():
            cfg.agent.default_cwd = req.agent_default_cwd.strip()
        if req.agent_model is not None:
            cfg.agent.model = req.agent_model.strip()
        if req.agent_timeout_seconds is not None:
            cfg.agent.timeout_seconds = max(30, min(1800, req.agent_timeout_seconds))
        if req.agent_plain_text_to_agent is not None:
            cfg.agent.plain_text_to_agent = req.agent_plain_text_to_agent
        if req.agent_continue_latest is not None:
            cfg.agent.continue_latest = req.agent_continue_latest

        save_config(cfg)
        bus.publish("settings_updated")
        bus.publish("agent_status", engine.agent.get_status())
        return {"settings": cfg.to_dict(mask_secrets=True)}

    # ---------- Agent Bridge ----------

    @app.get("/api/agent/status")
    async def api_agent_status() -> dict[str, Any]:
        return engine.agent.get_status()

    @app.get("/api/agent/projects")
    async def api_agent_projects() -> dict[str, Any]:
        cfg = load_config()
        return {
            "projects_root": cfg.agent.projects_root,
            "projects": list_project_dirs(cfg.agent.projects_root),
        }

    @app.get("/api/agent/history")
    async def api_agent_history(limit: int = Query(default=40, ge=1, le=200)) -> dict[str, Any]:
        return {
            "messages": [m.to_dict() for m in database.list_agent_messages(limit=limit)],
            "status": engine.agent.get_status(),
        }

    @app.post("/api/agent/project")
    async def api_agent_project(req: AgentProjectRequest) -> dict[str, Any]:
        try:
            sess = engine.agent.switch_project(req.target)
            if req.provider:
                sess = engine.agent.switch_provider(req.provider)
        except AgentError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "session": sess.to_dict(), "status": engine.agent.get_status()}

    @app.post("/api/agent/new")
    async def api_agent_new(req: AgentNewSessionRequest | None = None) -> dict[str, Any]:
        try:
            sess = engine.agent.reset_session(
                cwd=req.cwd if req else None,
                provider=req.provider if req else None,
            )
        except AgentError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "session": sess.to_dict(), "status": engine.agent.get_status()}

    @app.post("/api/agent/cancel")
    async def api_agent_cancel() -> dict[str, Any]:
        cancelled = await engine.agent.cancel()
        return {"ok": True, "cancelled": cancelled, "status": engine.agent.get_status()}

    @app.post("/api/agent/ask")
    async def api_agent_ask(req: AgentAskRequest) -> dict[str, Any]:
        try:
            res = await engine.agent.run_turn(
                req.prompt,
                cwd=req.cwd,
                provider=req.provider,
                permission_mode=req.permission_mode,
                new_session=req.new_session,
                source="dashboard",
            )
        except AgentError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return res.to_dict()

    # ---------- ask-human ----------

    HUMAN_WAIT_MAX_SECONDS = 120

    @app.post("/api/human/requests")
    async def api_human_create(req: HumanAskRequest) -> dict[str, Any]:
        if not load_config().telegram.is_configured:
            raise HTTPException(status_code=400, detail="Telegram is not configured. Run 'screenpulse init'.")
        try:
            rec = await engine.human.create(
                req.question,
                choices=req.choices,
                agent=req.agent,
                cwd=req.cwd,
                expires_in_seconds=req.expires_in_seconds,
                default_answer=req.default_answer,
            )
        except HumanRequestError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except TelegramError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        if req.agent or req.session_id:
            label = req.agent or "Agent"
            ident = CallerIdentity(
                id=compute_agent_id(label, req.session_id, req.cwd),
                label=label,
                session_id=req.session_id,
                cwd=req.cwd,
            )
            # Replies to the question after it's answered still reach this agent's inbox.
            register_agent_message(database, ident, rec.telegram_message_id)
        return {"ok": True, "request": rec.to_dict()}

    @app.get("/api/human/requests")
    async def api_human_list(
        status: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        return {"requests": [r.to_dict() for r in database.list_human_requests(status=status, limit=limit)]}

    @app.get("/api/human/requests/{req_id}")
    async def api_human_get(req_id: str) -> dict[str, Any]:
        try:
            return {"request": engine.human.get(req_id).to_dict()}
        except HumanRequestError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/human/requests/{req_id}/wait")
    async def api_human_wait(
        req_id: str, timeout: float = Query(default=60, ge=0, le=HUMAN_WAIT_MAX_SECONDS)
    ) -> dict[str, Any]:
        try:
            rec = await engine.human.wait(req_id, timeout=timeout)
        except HumanRequestError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"request": rec.to_dict()}

    @app.post("/api/human/requests/{req_id}/answer")
    async def api_human_answer(req_id: str, req: HumanAnswerRequest) -> dict[str, Any]:
        try:
            rec = await engine.human.resolve(req_id, req.answer, via="api")
        except HumanRequestError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if rec is None:
            raise HTTPException(status_code=409, detail="Request is no longer pending.")
        return {"ok": True, "request": rec.to_dict()}

    @app.post("/api/human/requests/{req_id}/cancel")
    async def api_human_cancel(req_id: str) -> dict[str, Any]:
        try:
            engine.human.get(req_id)
            rec = await engine.human.cancel(req_id)
        except HumanRequestError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if rec is None:
            raise HTTPException(status_code=409, detail="Request is no longer pending.")
        return {"ok": True, "request": rec.to_dict()}

    @app.post("/api/telegram/detect-chat")
    async def api_detect_chat(req: TelegramDetectRequest) -> dict[str, Any]:
        cfg = load_config()
        token = (req.bot_token or cfg.telegram.bot_token).strip()
        if not token:
            raise HTTPException(
                status_code=400, detail="Provide a Telegram bot token first."
            )
        client = TelegramClient(token)
        try:
            detected = await client.detect_chat_id()
        except TelegramError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not detected:
            raise HTTPException(
                status_code=404,
                detail="No recent message found. Open Telegram, send '/start' or 'hi' to your bot, then click Detect again.",
            )
        return {
            "chat_id": detected.chat_id,
            "username": detected.username,
            "first_name": detected.first_name,
            "chat_type": detected.chat_type,
            "last_message": detected.last_message,
        }

    @app.post("/api/telegram/test")
    async def api_test_telegram(req: TelegramTestRequest) -> dict[str, Any]:
        cfg = load_config()
        token = (req.bot_token or cfg.telegram.bot_token).strip()
        chat_id = (req.chat_id or cfg.telegram.chat_id).strip()
        if not token or not chat_id:
            raise HTTPException(
                status_code=400, detail="Both bot_token and chat_id are required."
            )
        client = TelegramClient(token, chat_id)
        try:
            me = await client.get_me()
            res = await client.send_message(
                f"✅ ScreenPulse connected! Bot @{me.get('username', 'bot')} is ready to send screen captures."
            )
        except TelegramError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "ok": True,
            "bot_username": me.get("username"),
            "telegram_message_id": res.get("message_id"),
        }

    # ---------- Logs & SSE Stream ----------

    @app.get("/api/events/log")
    async def api_event_log(limit: int = Query(default=40, ge=1, le=200)) -> dict[str, Any]:
        return {"events": [e.to_dict() for e in database.list_events(limit=limit)]}

    @app.get("/api/events")
    async def api_event_stream() -> StreamingResponse:
        async def _gen():
            q = bus.subscribe()
            try:
                yield "event: connected\ndata: {}\n\n"
                while True:
                    try:
                        msg = await asyncio.wait_for(q.get(), timeout=20.0)
                        yield bus.format_sse(msg)
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                bus.unsubscribe(q)

        return StreamingResponse(
            _gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    return app

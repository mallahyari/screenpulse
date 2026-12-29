"""Core capture, diffing, Telegram delivery, and live event orchestration."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from screenpulse.agent import (
    VALID_PERMISSION_MODES,
    VALID_PROVIDERS,
    AgentBridge,
    AgentError,
    format_agent_label,
    list_project_dirs,
    tag_message_with_agent,
)
from screenpulse.awake import get_awake_status, turn_off_awake, turn_on_awake
from screenpulse.capture import (
    CaptureError,
    capture_screenshot,
    compute_image_diff,
    is_screen_locked,
    list_displays,
    list_windows,
    prepare_photo_for_telegram,
)
from screenpulse.config import AppConfig, get_captures_dir, load_config, save_config
from screenpulse.db import CaptureRecord, Database, ScheduleRecord, utcnow_iso
from screenpulse.durations import format_duration, parse_duration_seconds
from screenpulse.human import HumanRequestError, HumanRequestService, parse_callback_data
from screenpulse.inbox import (
    FORK_SUMMARY_SOURCE,
    agent_display,
    agent_state,
    delivery_note,
    format_fork_summary,
)
from screenpulse.telegram import (
    BotReply,
    TelegramClient,
    TelegramError,
    inline_keyboard,
)

logger = logging.getLogger("screenpulse.engine")

TELEGRAM_BOT_COMMANDS: list[dict[str, str]] = [
    {"command": "menu", "description": "Interactive control panel"},
    {"command": "snap", "description": "Capture screen, window, or HD PNG"},
    {"command": "windows", "description": "Pick a display or window to capture"},
    {"command": "projects", "description": "Browse & switch active project"},
    {"command": "status", "description": "Live status, schedules & keep-awake"},
    {"command": "agent", "description": "Configure Claude Code / Pi & mode"},
    {"command": "new", "description": "Start a fresh agent conversation"},
    {"command": "cancel", "description": "Stop an in-progress agent turn"},
    {"command": "watch", "description": "Quick interval watch (e.g. /watch 15m)"},
    {"command": "pause", "description": "Pause all scheduled captures"},
    {"command": "resume", "description": "Resume scheduled captures"},
    {"command": "to", "description": "Message a running agent (it sees it mid-task)"},
    {"command": "pending", "description": "Questions your agents are waiting on"},
    {"command": "answer", "description": "Answer the waiting question (/answer <text>)"},
    {"command": "help", "description": "Command reference"},
]


class EventBus:
    """Simple async pub/sub bus for SSE updates to the local web dashboard."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(q)

    def publish(self, event_type: str, payload: dict[str, Any] | None = None) -> None:
        msg = {
            "type": event_type,
            "timestamp": utcnow_iso(),
            "payload": payload or {},
        }
        dead: list[asyncio.Queue[dict[str, Any]]] = []
        for q in self._subscribers:
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                dead.append(q)
        for q in dead:
            self._subscribers.discard(q)

    @staticmethod
    def format_sse(msg: dict[str, Any]) -> str:
        return f"event: {msg['type']}\ndata: {json.dumps(msg)}\n\n"


def format_caption(
    template: str,
    *,
    job_name: str = "manual",
    target: str = "display:1",
    now: datetime | None = None,
) -> str:
    local_now = (now or datetime.now(timezone.utc)).astimezone()
    ts = local_now.strftime("%Y-%m-%d %H:%M:%S")
    values = {
        "job_name": job_name,
        "name": job_name,
        "timestamp": ts,
        "time": local_now.strftime("%H:%M:%S"),
        "date": local_now.strftime("%Y-%m-%d"),
        "target": target,
    }
    try:
        return template.format(**values)
    except Exception:
        return f"[{job_name}] {ts} • {target}"



def _closed_question_toast(status: str) -> str:
    """Popup for a tap on a question that is no longer open, naming why."""
    return {
        "answered": "Already answered",
        "expired": "This question expired",
        "cancelled": "This question was cancelled",
    }.get(status, "This question is closed")


class ScreenPulseEngine:
    def __init__(
        self,
        db: Database | None = None,
        *,
        event_bus: EventBus | None = None,
        telegram_factory: Any | None = None,
    ) -> None:
        self.db = db or Database()
        self.events = event_bus or EventBus()
        self._telegram_factory = telegram_factory
        self._schedule_reload_callback: Any | None = None
        self.agent = AgentBridge(self.db, on_event=self.events.publish)
        self.human = HumanRequestService(
            self.db, make_client=self.make_telegram_client, publish=self.events.publish
        )
        # Plain-text messages held until the user picks where they go. token -> (monotonic time, text)
        self._held_messages: dict[str, tuple[float, str]] = {}
        # Where plain messages go without asking, after the user picked once:
        # (agent_id or BRIDGE_TARGET, monotonic time of last use)
        self._sticky_target: tuple[str, float] | None = None
        self._fork_task: asyncio.Task[None] | None = None

    def set_schedule_reload_callback(self, cb: Any) -> None:
        self._schedule_reload_callback = cb

    def notify_schedule_change(self) -> None:
        if self._schedule_reload_callback:
            self._schedule_reload_callback()
        self.events.publish("schedules_changed")

    def get_config(self) -> AppConfig:
        return load_config()

    def make_telegram_client(self, config: AppConfig | None = None) -> TelegramClient:
        cfg = config or self.get_config()
        if self._telegram_factory is not None:
            return self._telegram_factory(cfg)
        return TelegramClient(cfg.telegram.bot_token, cfg.telegram.chat_id)

    def _next_capture_path(self, capture_id: str) -> Path:
        local_now = datetime.now().astimezone()
        day_dir = get_captures_dir() / local_now.strftime("%Y-%m-%d")
        day_dir.mkdir(parents=True, exist_ok=True)
        fname = f"{local_now.strftime('%H%M%S')}_{capture_id}.png"
        return day_dir / fname

    async def capture_and_deliver(
        self,
        *,
        target_type: str | None = None,
        target_value: str | None = None,
        caption: str | None = None,
        hd_mode: bool | None = None,
        send_to_telegram: bool = True,
        silent: bool = False,
        source: str = "cli",
        agent: str | None = None,
        schedule: ScheduleRecord | None = None,
        check_lock: bool = True,
    ) -> CaptureRecord:
        cfg = self.get_config()
        ttype = (
            target_type
            or (schedule.target_type if schedule else cfg.capture.default_target_type)
        )
        tval = (
            target_value
            if target_value is not None
            else (schedule.target_value if schedule else cfg.capture.default_target_value)
        )
        use_hd = (
            hd_mode
            if hd_mode is not None
            else (schedule.hd_mode if schedule else cfg.telegram.default_hd)
        )

        # 1. Screen lock check
        if check_lock and cfg.capture.skip_when_locked and is_screen_locked():
            rec = self.db.create_capture(
                schedule_id=schedule.id if schedule else None,
                schedule_name=schedule.name if schedule else None,
                source=source,
                target_type=ttype,
                target_value=str(tval),
                file_path="",
                caption=caption or "",
                hd_mode=use_hd,
                delivery_status="skipped_locked",
                error_message="Screen is locked; capture skipped.",
            )
            if schedule:
                self.db.update_schedule(
                    schedule.id,
                    last_run_at=utcnow_iso(),
                    last_status="skipped_locked",
                )
            self.db.log_event("info", "capture", f"Skipped capture ({source}): screen is locked.")
            if send_to_telegram and cfg.capture.notify_on_lock and cfg.telegram.is_configured:
                try:
                    client = self.make_telegram_client(cfg)
                    await client.send_message(
                        f"ScreenPulse: skipped capture for {schedule.name if schedule else ttype} (screen is locked).",
                        silent=True,
                    )
                except Exception:
                    pass
            self.events.publish("capture_created", rec.to_dict())
            return rec

        # 2. Take screenshot
        capture_id = uuid.uuid4().hex[:12]
        out_path = self._next_capture_path(capture_id)
        try:
            cap_res = await asyncio.to_thread(
                capture_screenshot,
                target_type=ttype,
                target_value=str(tval),
                output_path=out_path,
            )
        except CaptureError as exc:
            rec = self.db.create_capture(
                capture_id=capture_id,
                schedule_id=schedule.id if schedule else None,
                schedule_name=schedule.name if schedule else None,
                source=source,
                target_type=ttype,
                target_value=str(tval),
                file_path="",
                caption=caption or "",
                hd_mode=use_hd,
                delivery_status="failed",
                error_message=str(exc),
            )
            if schedule:
                self.db.update_schedule(
                    schedule.id,
                    last_run_at=utcnow_iso(),
                    last_status="error",
                )
            self.db.log_event("error", "capture", f"Capture failed ({source}): {exc}")
            self.events.publish("capture_created", rec.to_dict())
            return rec

        # 3. Change & stall detection for schedules
        diff_score: float | None = None
        new_streak = schedule.unchanged_streak if schedule else 0
        new_stall_notified = schedule.stall_notified if schedule else False

        if schedule and (schedule.only_if_changed or schedule.stall_after_ticks):
            prev = self.db.get_last_capture_for_schedule(schedule.id)
            if prev and prev.file_path:
                diff_score = await asyncio.to_thread(
                    compute_image_diff, Path(prev.file_path), cap_res.file_path
                )
            if diff_score is not None and diff_score < schedule.change_threshold:
                new_streak += 1
                # Trigger stall alert once per stall streak
                if (
                    schedule.stall_after_ticks
                    and new_streak >= schedule.stall_after_ticks
                    and not new_stall_notified
                ):
                    new_stall_notified = True
                    alert_msg = (
                        f"⚠️ ScreenPulse Stall Alert: schedule '{schedule.name}' "
                        f"({cap_res.resolved_target}) has not changed for "
                        f"{new_streak} consecutive captures (diff={diff_score:.4f})."
                    )
                    self.db.log_event("warning", "stall", alert_msg)
                    if send_to_telegram and cfg.telegram.is_configured:
                        try:
                            client = self.make_telegram_client(cfg)
                            await client.send_message(alert_msg)
                        except Exception as exc:
                            logger.warning("Failed to send stall alert: %s", exc)

                if schedule.only_if_changed:
                    try:
                        cap_res.file_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    rec = self.db.create_capture(
                        capture_id=capture_id,
                        schedule_id=schedule.id,
                        schedule_name=schedule.name,
                        source=source,
                        target_type=ttype,
                        target_value=str(tval),
                        file_path="",
                        width=cap_res.width,
                        height=cap_res.height,
                        file_size_bytes=0,
                        caption="",
                        hd_mode=use_hd,
                        diff_score=diff_score,
                        delivery_status="skipped_unchanged",
                    )
                    self.db.update_schedule(
                        schedule.id,
                        last_run_at=utcnow_iso(),
                        last_status="skipped_unchanged",
                        unchanged_streak=new_streak,
                        stall_notified=new_stall_notified,
                    )
                    self.events.publish("capture_created", rec.to_dict())
                    return rec
            else:
                new_streak = 0
                new_stall_notified = False

        # 4. Build caption
        if caption is not None and caption.strip():
            final_caption = tag_message_with_agent(caption.strip(), agent)
        elif schedule:
            final_caption = format_caption(
                schedule.caption_template,
                job_name=schedule.name,
                target=cap_res.resolved_target,
            )
        else:
            job_label = format_agent_label(agent) if agent else source
            final_caption = format_caption(
                "[{job_name}] {timestamp} • {target}",
                job_name=job_label,
                target=cap_res.resolved_target,
            )

        # 5. Deliver to Telegram
        delivery_status = "local_only"
        tg_msg_id: int | None = None
        error_msg: str | None = None

        if send_to_telegram:
            if not cfg.telegram.is_configured:
                delivery_status = "failed"
                error_msg = "Telegram bot_token or chat_id is not configured. Run 'screenpulse init'."
            else:
                reply_markup = None
                if source == "telegram":
                    reply_markup = self._build_post_snap_keyboard(ttype, str(tval), use_hd)
                try:
                    client = self.make_telegram_client(cfg)
                    if use_hd:
                        raw_bytes = cap_res.file_path.read_bytes()
                        tg_res = await client.send_document(
                            raw_bytes,
                            cap_res.file_path.name,
                            caption=final_caption,
                            silent=silent,
                            reply_markup=reply_markup,
                        )
                    else:
                        photo_bytes, fname = await asyncio.to_thread(
                            prepare_photo_for_telegram,
                            cap_res.file_path,
                            max_width=cfg.capture.photo_max_width,
                            quality=cfg.capture.jpeg_quality,
                        )
                        tg_res = await client.send_photo(
                            photo_bytes,
                            fname,
                            caption=final_caption,
                            silent=silent,
                            reply_markup=reply_markup,
                        )
                    delivery_status = "sent"
                    if isinstance(tg_res, dict) and "message_id" in tg_res:
                        tg_msg_id = int(tg_res["message_id"])
                except TelegramError as exc:
                    delivery_status = "failed"
                    error_msg = str(exc)
                    self.db.log_event("error", "telegram", f"Delivery failed: {exc}")

        # 6. Persist record & prune old captures
        rec = self.db.create_capture(
            capture_id=capture_id,
            schedule_id=schedule.id if schedule else None,
            schedule_name=schedule.name if schedule else None,
            source=source,
            target_type=ttype,
            target_value=str(tval),
            file_path=str(cap_res.file_path),
            width=cap_res.width,
            height=cap_res.height,
            file_size_bytes=cap_res.file_size_bytes,
            caption=final_caption,
            hd_mode=use_hd,
            diff_score=diff_score,
            delivery_status=delivery_status,
            telegram_message_id=tg_msg_id,
            error_message=error_msg,
        )

        if schedule:
            self.db.update_schedule(
                schedule.id,
                last_run_at=utcnow_iso(),
                last_status="ok" if delivery_status in ("sent", "local_only") else "error",
                unchanged_streak=new_streak,
                stall_notified=new_stall_notified,
            )

        self.db.prune_captures(
            max_captures=cfg.retention.max_captures,
            max_days=cfg.retention.max_days,
        )
        self.events.publish("capture_created", rec.to_dict())
        return rec

    async def resend_capture(
        self, capture_id: str, *, hd_mode: bool | None = None
    ) -> dict[str, Any]:
        cap = self.db.get_capture(capture_id)
        if not cap or not cap.file_path:
            raise CaptureError(f"Capture {capture_id!r} not found or has no image file.")
        path = Path(cap.file_path)
        if not path.exists():
            raise CaptureError(f"Capture image file no longer exists on disk: {path}")

        cfg = self.get_config()
        if not cfg.telegram.is_configured:
            raise TelegramError("Telegram is not configured.")
        use_hd = cap.hd_mode if hd_mode is None else hd_mode
        client = self.make_telegram_client(cfg)
        caption = cap.caption or f"[resend] {cap.target_type}:{cap.target_value}"
        if use_hd:
            res = await client.send_document(path.read_bytes(), path.name, caption=caption)
        else:
            photo_bytes, fname = await asyncio.to_thread(
                prepare_photo_for_telegram,
                path,
                max_width=cfg.capture.photo_max_width,
                quality=cfg.capture.jpeg_quality,
            )
            res = await client.send_photo(photo_bytes, fname, caption=caption)
        self.db.log_event("info", "telegram", f"Resent capture {capture_id} (hd={use_hd}).")
        return {"ok": True, "capture_id": capture_id, "telegram_message_id": res.get("message_id")}

    async def send_notification(
        self,
        text: str,
        *,
        silent: bool = False,
        agent: str | None = None,
        reply_to: int | None = None,
    ) -> dict[str, Any]:
        cfg = self.get_config()
        if not cfg.telegram.is_configured:
            raise TelegramError("Telegram is not configured. Run 'screenpulse init'.")
        final_text = tag_message_with_agent(text, agent)
        client = self.make_telegram_client(cfg)
        res = await client.send_message(final_text, silent=silent, reply_to_message_id=reply_to)
        self.db.log_event("info", "notify", f"Sent notification: {final_text[:120]}")
        self.events.publish("notification_sent", {"text": final_text, "agent": agent})
        return {
            "ok": True,
            "telegram_message_id": res.get("message_id"),
            "agent": format_agent_label(agent) if agent else None,
            "text": final_text,
        }

    # ---------- Two-Way Telegram Bot Command Router ----------

    @staticmethod
    def _resolve_telegram_target(target_arg: str) -> tuple[str, str]:
        arg = target_arg.strip()
        lower = arg.lower()
        if lower.startswith("display:"):
            return "display", arg.split(":", 1)[1].strip()
        if lower.startswith("window:"):
            return "window", arg.split(":", 1)[1].strip().lstrip("#")
        if lower.startswith("region:"):
            return "region", arg.split(":", 1)[1].strip()
        if lower == "all":
            return "display", "all"
        if arg.startswith("#") and arg[1:].isdigit():
            return "window", arg[1:]
        if arg.count(",") == 3:
            return "region", arg
        if arg.isdigit():
            num = int(arg)
            displays = list_displays()
            max_display = max(1, len(displays))
            if 1 <= num <= max_display:
                return "display", arg
            return "window", arg
        return "window", arg

    @staticmethod
    def _build_post_snap_keyboard(
        target_type: str, target_value: str, used_hd: bool
    ) -> dict[str, Any]:
        hd_flag = "1" if used_hd else "0"
        alt_flag = "0" if used_hd else "1"
        alt_label = "📸 Send Photo" if used_hd else "🔍 Send HD PNG"

        if target_type == "display":
            again_cb = f"snap:d:{target_value}:{hd_flag}"
            alt_cb = f"snap:d:{target_value}:{alt_flag}"
        elif target_type == "window" and target_value.isdigit():
            again_cb = f"snap:w:{target_value}:{hd_flag}"
            alt_cb = f"snap:w:{target_value}:{alt_flag}"
        else:
            again_cb = f"snap:def:{hd_flag}"
            alt_cb = f"snap:def:{alt_flag}"

        return inline_keyboard(
            [
                [("🔄 Snap Again", again_cb), (alt_label, alt_cb)],
                [("🪟 Windows", f"win:list:{hd_flag}"), ("🏠 Menu", "menu")],
            ]
        )

    @staticmethod
    def _build_post_agent_keyboard() -> dict[str, Any]:
        return inline_keyboard(
            [
                [("✨ New Chat", "ag:new"), ("📁 Projects", "proj:list:recent:0")],
                [("📸 Snap", "snap:def:0"), ("🏠 Menu", "menu")],
            ]
        )

    def _build_menu_reply(self, *, edit: bool = False, toast: str | None = None) -> BotReply:
        cfg = self.get_config()
        sess = self.agent.get_current_session()
        awake = get_awake_status()
        scheds = self.db.list_schedules()
        active_scheds = sum(1 for s in scheds if s.enabled)
        proj_name = Path(sess.cwd).name or sess.cwd
        sched_label = "▶️ Resume Schedules" if cfg.scheduler.paused else "⏸ Pause Schedules"
        awake_label = (
            f"☕ Awake: {format_duration(awake.remaining_seconds)}"
            if awake.active
            else "☕ Awake 4h"
        )
        mode_note = "continue terminal" if cfg.agent.continue_latest else "isolated session"

        text = (
            "🎛 ScreenPulse Control Panel\n\n"
            f"📁 Project: {proj_name}\n"
            f"🤖 Agent: {format_agent_label(sess.provider)} ({cfg.agent.permission_mode} · {mode_note})\n"
            f"⏰ Schedules: {active_scheds}/{len(scheds)} {'(PAUSED)' if cfg.scheduler.paused else 'active'}\n"
            f"☕ Keep Awake: {format_duration(awake.remaining_seconds) + ' left' if awake.active else 'Off'}\n\n"
            "Send any plain text to chat with your agent, or pick an action below:"
        )
        rows: list[list[tuple[str, str]]] = [
            [("📸 Snap", "snap:def:0"), ("🔍 Snap HD", "snap:def:1"), ("🪟 Windows", "win:list:0")],
            [("📁 Projects", "proj:list:all:0"), ("⏱ Recent", "proj:list:recent:0"), ("📊 Status", "st:refresh")],
            [("🤖 Agent Mode", "ag:panel"), ("✨ New Chat", "ag:new"), (awake_label, "aw:toggle")],
            [(sched_label, "sch:toggle")],
        ]
        if self.agent.is_running:
            rows.append([("🛑 Cancel Running Agent", "ag:cancel")])
        return BotReply(text=text, reply_markup=inline_keyboard(rows), edit=edit, toast=toast)

    def _build_projects_reply(
        self,
        *,
        mode: str = "all",
        page: int = 0,
        query: str = "",
        edit: bool = False,
        toast: str | None = None,
    ) -> BotReply:
        cfg = self.get_config()
        sess = self.agent.get_current_session()
        sort_by = "recent" if mode == "recent" else "name"
        projects = list_project_dirs(cfg.agent.projects_root, sort_by=sort_by)
        if query:
            qlow = query.lower()
            projects = [p for p in projects if qlow in p["name"].lower()]

        if not projects:
            msg = (
                f"No projects matching '{query}' under {cfg.agent.projects_root}."
                if query
                else f"No project folders found under {cfg.agent.projects_root}."
            )
            return BotReply(
                text=msg,
                reply_markup=inline_keyboard([[("📁 All Projects", "proj:list:all:0"), ("🏠 Menu", "menu")]]),
                edit=edit,
                toast=toast,
            )

        page_size = 10
        total = len(projects)
        total_pages = max(1, (total + page_size - 1) // page_size)
        page = max(0, min(page, total_pages - 1))
        chunk = projects[page * page_size : (page + 1) * page_size]

        if query:
            header = f"🔎 Projects matching '{query}' ({total} found)"
        elif mode == "recent":
            header = f"⏱ Recent Projects ({total} total · Page {page + 1}/{total_pages})"
        else:
            header = f"📁 All Projects ({total} total · Page {page + 1}/{total_pages})"

        active_name = Path(sess.cwd).name or sess.cwd
        text = f"{header}\nActive: {active_name}\n\nTap a project to switch:"

        rows: list[list[tuple[str, str]]] = []
        for p in chunk:
            is_cur = p["path"] == sess.cwd
            prefix = "✓ " if is_cur else "📁 "
            name = p["name"]
            if len(name) > 48:
                name = name[:47] + "…"
            rows.append([(f"{prefix}{name}", f"proj:pick:{p['index']}")])

        if total_pages > 1 and not query:
            nav_row: list[tuple[str, str]] = []
            if page > 0:
                nav_row.append(("◀ Prev", f"proj:list:{mode}:{page - 1}"))
            nav_row.append((f"{page + 1}/{total_pages}", "noop"))
            if page < total_pages - 1:
                nav_row.append(("Next ▶", f"proj:list:{mode}:{page + 1}"))
            rows.append(nav_row)

        switch_mode_btn = (
            ("🔤 Sort A–Z", "proj:list:all:0")
            if mode == "recent"
            else ("⏱ Recent First", "proj:list:recent:0")
        )
        rows.append([switch_mode_btn, ("🏠 Menu", "menu")])
        return BotReply(text=text, reply_markup=inline_keyboard(rows), edit=edit, toast=toast)

    async def _build_windows_reply(
        self, *, hd: bool = False, edit: bool = False, toast: str | None = None
    ) -> BotReply:
        displays, wins = await asyncio.gather(
            asyncio.to_thread(list_displays),
            asyncio.to_thread(list_windows),
        )
        hd_flag = "1" if hd else "0"
        alt_flag = "0" if hd else "1"
        mode_text = "HD PNG (lossless)" if hd else "Photo (fast)"

        rows: list[list[tuple[str, str]]] = []
        # Display row
        disp_row: list[tuple[str, str]] = []
        for d in displays[:3]:
            disp_row.append((f"🖥 Display {d.index}", f"snap:d:{d.index}:{hd_flag}"))
        if len(displays) > 1:
            disp_row.append(("🖥 All", f"snap:d:all:{hd_flag}"))
        if disp_row:
            rows.append(disp_row)

        # Mode toggle & refresh
        mode_btn_label = "🔍 Mode: HD PNG ▸ Photo" if hd else "📸 Mode: Photo ▸ HD PNG"
        rows.append([(mode_btn_label, f"win:list:{alt_flag}"), ("🔄 Refresh", f"win:list:{hd_flag}")])

        for w in wins[:12]:
            title = f" — {w.title[:24]}" if w.title else ""
            label = f"🪟 {w.owner_name}{title}"
            if len(label) > 42:
                label = label[:41] + "…"
            rows.append([(label, f"snap:w:{w.window_id}:{hd_flag}")])

        rows.append([("🏠 Menu", "menu")])
        text = (
            f"🪟 Capture Target Picker\n"
            f"Delivery: {mode_text}\n"
            f"Displays: {len(displays)} · Visible windows: {len(wins)}\n\n"
            "Tap any display or window to capture now:"
        )
        return BotReply(text=text, reply_markup=inline_keyboard(rows), edit=edit, toast=toast)

    async def _build_status_reply(
        self, *, edit: bool = False, toast: str | None = None
    ) -> BotReply:
        cfg = self.get_config()
        schedules = self.db.list_schedules()
        active_scheds = [s for s in schedules if s.enabled]
        awake = get_awake_status()
        captures = self.db.list_captures(limit=1)
        displays = await asyncio.to_thread(list_displays)
        ag_sess = self.agent.get_current_session()

        lines = [
            "📊 ScreenPulse Status",
            f"• Scheduler: {'⏸ PAUSED' if cfg.scheduler.paused else '▶️ ACTIVE'}",
            f"• Schedules: {len(active_scheds)} active / {len(schedules)} total",
            f"• Keep Awake: {'☕ ON (' + format_duration(awake.remaining_seconds) + ' left)' if awake.active else 'Off'}",
            f"• Displays: {len(displays)}",
            f"• Agent: {format_agent_label(ag_sess.provider)} ({cfg.agent.permission_mode}) in {Path(ag_sess.cwd).name}"
            + (" [RUNNING]" if self.agent.is_running else f" · {'continue terminal' if cfg.agent.continue_latest else 'isolated'}"),
        ]
        if active_scheds:
            lines.append("\nActive Schedules:")
            for s in active_scheds[:8]:
                trig = (
                    f"every {format_duration(int(s.trigger_value))}"
                    if s.trigger_type == "interval"
                    else f"cron '{s.trigger_value}'"
                )
                lines.append(
                    f"  • {s.name}: {trig} ({s.target_type}:{s.target_value}{' HD' if s.hd_mode else ''})"
                )
        if captures:
            c = captures[0]
            lines.append(f"\nLast capture: {c.delivery_status} ({c.source}) · {c.created_at[:19]}Z")

        sched_btn = ("▶️ Resume", "sch:toggle") if cfg.scheduler.paused else ("⏸ Pause", "sch:toggle")
        awake_btn = ("☕ Awake Off", "aw:toggle") if awake.active else ("☕ Awake 4h", "aw:toggle")
        rows: list[list[tuple[str, str]]] = [
            [("🔄 Refresh", "st:refresh"), sched_btn, awake_btn],
            [("📸 Snap", "snap:def:0"), ("🔍 Snap HD", "snap:def:1"), ("🪟 Windows", "win:list:0")],
            [("📁 Projects", "proj:list:recent:0"), ("🤖 Agent", "ag:panel"), ("🏠 Menu", "menu")],
        ]
        return BotReply(text="\n".join(lines), reply_markup=inline_keyboard(rows), edit=edit, toast=toast)

    def _build_agent_reply(self, *, edit: bool = False, toast: str | None = None) -> BotReply:
        cfg = self.get_config()
        sess = self.agent.get_current_session()
        prov = sess.provider
        perm = cfg.agent.permission_mode
        proj_name = Path(sess.cwd).name or sess.cwd

        text = (
            "🤖 Coding Agent Settings\n\n"
            f"• Provider: {format_agent_label(prov)}\n"
            f"• Permission mode: {perm}\n"
            f"• Project: {proj_name} ({sess.cwd})\n"
            f"• Session: {'continue latest terminal (--continue)' if cfg.agent.continue_latest else 'isolated Telegram session'}\n"
            f"• Plain text forwarded: {'ON' if cfg.agent.plain_text_to_agent else 'OFF'}\n\n"
            "Tap any option below to update live:"
        )
        rows: list[list[tuple[str, str]]] = [
            [
                (("✓ " if prov == "claude" else "") + "Claude Code", "ag:prov:claude"),
                (("✓ " if prov == "pi" else "") + "Pi", "ag:prov:pi"),
            ],
            [
                (("✓ " if perm == "auto" else "") + "auto", "ag:perm:auto"),
                (("✓ " if perm == "plan" else "") + "plan (read-only)", "ag:perm:plan"),
            ],
            [
                (("✓ " if perm == "acceptEdits" else "") + "acceptEdits", "ag:perm:acceptEdits"),
                (("✓ " if perm == "bypassPermissions" else "") + "bypass", "ag:perm:bypassPermissions"),
            ],
            [
                (f"🔗 Continue Terminal: {'ON' if cfg.agent.continue_latest else 'OFF'}", "ag:cont"),
                (f"💬 Plain Text: {'ON' if cfg.agent.plain_text_to_agent else 'OFF'}", "ag:plain"),
            ],
            [
                ("📁 Switch Project", "proj:list:recent:0"),
                ("✨ New Chat", "ag:new"),
                ("🏠 Menu", "menu"),
            ],
        ]
        if self.agent.is_running:
            rows.append([("🛑 Cancel Running Agent", "ag:cancel")])
        return BotReply(text=text, reply_markup=inline_keyboard(rows), edit=edit, toast=toast)

    async def _dispatch_telegram_agent(self, prompt: str) -> BotReply | str | None:
        cfg = self.get_config()
        client = self.make_telegram_client(cfg)

        async def _send_reply(text: str) -> None:
            await client.send_long_message(
                text, reply_markup=self._build_post_agent_keyboard()
            )

        async def _send_typing() -> None:
            await client.send_chat_action("typing")

        err = self.agent.start_background_turn(
            prompt,
            send_reply=_send_reply,
            send_typing=_send_typing,
            source="telegram",
        )
        if err:
            return BotReply(
                text=err,
                reply_markup=inline_keyboard([[("🛑 Cancel Running Agent", "ag:cancel")]]),
            )
        return None

    HELD_MESSAGE_TTL_SECONDS = 3600
    HELD_MESSAGE_MAX = 50
    STICKY_TTL_SECONDS = 30 * 60
    RECENT_AGENT_WINDOW = timedelta(hours=2)
    BRIDGE_TARGET = "__bridge__"

    def _get_sticky(self) -> str | None:
        if self._sticky_target is None:
            return None
        target, ts = self._sticky_target
        if time.monotonic() - ts > self.STICKY_TTL_SECONDS:
            self._sticky_target = None
            return None
        if target != self.BRIDGE_TARGET and self.db.get_live_agent(target) is None:
            self._sticky_target = None
            return None
        return target

    def _set_sticky(self, target: str | None) -> None:
        self._sticky_target = (target, time.monotonic()) if target else None

    def _recent_agents(self) -> list[Any]:
        return self.db.list_live_agents(since=datetime.now(timezone.utc) - self.RECENT_AGENT_WINDOW)

    def _bridge_label(self) -> str:
        try:
            project = Path(self.agent.get_current_session().cwd).name
        except Exception:
            project = ""
        return f"🤖 New headless agent ({project})" if project else "🤖 New headless agent"

    @staticmethod
    def _switch_keyboard() -> dict[str, Any]:
        return inline_keyboard([[("🔀 Switch", "to:switch")]])

    def _hold_message(self, text: str) -> str:
        now = time.monotonic()
        for tok, (ts, _) in list(self._held_messages.items()):
            if now - ts > self.HELD_MESSAGE_TTL_SECONDS:
                del self._held_messages[tok]
        while len(self._held_messages) >= self.HELD_MESSAGE_MAX:
            del self._held_messages[next(iter(self._held_messages))]
        token = secrets.token_hex(4)
        self._held_messages[token] = (now, text)
        return token

    def _take_held_message(self, token: str) -> str | None:
        entry = self._held_messages.pop(token, None)
        if entry is None or time.monotonic() - entry[0] > self.HELD_MESSAGE_TTL_SECONDS:
            return None
        return entry[1]

    def _build_route_choice_reply(
        self, text: str, pending: list[Any], agents: list[Any], *, agent_allowed: bool
    ) -> BotReply:
        """Ask where a plain message should go: answer a question, a running agent, or the bridge."""
        token = self._hold_message(text)
        rows: list[list[tuple[str, str]]] = []
        for req in pending[:5]:
            label = format_agent_label(req.agent) if req.agent else "Agent"
            snippet = req.question if len(req.question) <= 28 else req.question[:27] + "…"
            rows.append([(f"↩️ Answer {label}: {snippet}", f"hra:{token}:{req.id}")])
        state_label = {"working": "working", "idle": "idle", "no_hook": "no hook"}
        for agent in agents[:5]:
            rows.append(
                [(f"📬 {agent_display(agent)} ({state_label[agent_state(agent)]})"[:60], f"hri:{token}:{agent.id}")]
            )
        if agent_allowed:
            rows.append([(self._bridge_label(), f"hrs:{token}")])
        if pending and len(pending) == 1:
            label = format_agent_label(pending[0].agent) if pending[0].agent else "An agent"
            intro = f"{label} is waiting on your answer. Is this message the answer?"
        elif pending:
            intro = f"{len(pending)} agents are waiting on answers. Where should this message go?"
        else:
            intro = "Which agent is this message for?"
        if agents:
            intro += "\nI'll remember your pick for the next messages."
        return BotReply(text=intro, reply_markup=inline_keyboard(rows))

    def _can_fork(self, agent: Any) -> bool:
        """An idle Claude Code session can answer right away from a forked copy."""
        return bool(
            agent
            and agent.session_id
            and agent.label == "Claude Code"
            and agent_state(agent) == "idle"
            and self.get_config().agent.enabled
        )

    def _queue_to_agent_id(self, agent_id: str, text: str, *, source: str) -> BotReply:
        """Queue a message in an agent's inbox; returns the confirmation (with Switch / fork buttons)."""
        agent = self.db.get_live_agent(agent_id)
        msg = self.db.enqueue_inbox(agent_id=agent_id, text=text, source=source)
        name = agent_display(agent) if agent else "the agent"
        self.db.log_event("info", "inbox", f"Queued message #{msg.id} for {name}: {text[:100]}")
        self.events.publish("inbox_changed", msg.to_dict())
        note = delivery_note(agent) if agent else ""
        rows: list[list[tuple[str, str]]] = []
        if self._can_fork(agent):
            rows.append([("⚡ Answer now from a copy of this session", f"fork:{msg.id}")])
        rows.append([("🔀 Switch", "to:switch")])
        return BotReply(text=f"📬 Sent to {name}. {note}".strip(), reply_markup=inline_keyboard(rows))

    async def _fork_answer(self, msg_id: int) -> BotReply:
        msg = self.db.get_inbox_message(msg_id)
        if msg is None:
            return BotReply(toast="Message not found")
        if msg.status != "queued":
            return BotReply(toast="The live session already picked it up")
        agent = self.db.get_live_agent(msg.agent_id)
        if not self._can_fork(agent):
            return BotReply(toast="The session is active again; it will answer itself")
        if self.agent.is_running:
            return BotReply(toast="The headless agent is busy. Try again in a moment.")
        # Claim it now so the live session never receives it as a fresh instruction.
        if self.db.claim_inbox_message(msg_id, via="fork") is None:
            return BotReply(toast="The live session already picked it up")

        name = agent_display(agent)
        client = self.make_telegram_client()
        prompt = (
            "The user sent you this on Telegram while this session was idle:\n\n"
            f"{msg.text}\n\n"
            "You are a forked copy of the session, answering on its behalf; the original session "
            "will be told what you did. Handle it (do the work if asked). Your final reply is sent "
            "to the user on Telegram automatically, so write it as that message and do not run "
            "`screenpulse notify` yourself."
        )

        async def _runner() -> None:
            stop = asyncio.Event()

            async def _typing() -> None:
                while not stop.is_set():
                    await client.send_chat_action("typing")
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=4.5)
                    except asyncio.TimeoutError:
                        pass

            typing_task = asyncio.create_task(_typing())
            t0 = time.monotonic()
            try:
                try:
                    status, reply = await self.agent.run_fork(
                        session_id=agent.session_id, cwd=agent.cwd or str(Path.home()), prompt=prompt
                    )
                except AgentError as exc:
                    status, reply = "error", str(exc)
                secs = time.monotonic() - t0
                if status == "ok":
                    await client.send_long_message(f"⚡ [{name} · copy] ({secs:.0f}s)\n\n{reply}")
                    self.db.enqueue_inbox(
                        agent_id=msg.agent_id,
                        text=format_fork_summary(msg.text, reply),
                        source=FORK_SUMMARY_SOURCE,
                    )
                else:
                    # Give the message back to the live session so it isn't lost.
                    self.db.enqueue_inbox(agent_id=msg.agent_id, text=msg.text, source=msg.source)
                    await client.send_long_message(
                        f"⚠️ The copy of {name} couldn't answer ({status}): {reply}\n"
                        "Your message is back in the live session's inbox."
                    )
            except Exception as exc:
                logger.exception("Fork answer failed")
                self.db.enqueue_inbox(agent_id=msg.agent_id, text=msg.text, source=msg.source)
                await client.send_message(f"⚠️ Fork failed: {exc}. Your message is back in the inbox.")
            finally:
                stop.set()
                typing_task.cancel()

        self._fork_task = asyncio.create_task(_runner(), name="inbox-fork-answer")
        self.db.log_event("info", "inbox", f"Answering message #{msg.id} from a fork of {name}")
        return BotReply(
            text=f"⚡ A copy of {name} (same history) is answering now. The live session will be told.",
            edit=True,
            toast="Answering from a copy",
        )

    async def _route_held_message(self, data: str) -> BotReply:
        if data.startswith("hri:"):
            try:
                token, agent_id = data[4:].split(":", 1)
            except ValueError:
                return BotReply(toast="Invalid button")
            text = self._take_held_message(token)
            if text is None:
                return BotReply(text="That message expired. Please send it again.", edit=True)
            if self.db.get_live_agent(agent_id) is None:
                return BotReply(text="That agent is no longer known. Use /to to pick another.", edit=True)
            ack = self._queue_to_agent_id(agent_id, text, source="telegram_text")
            self._set_sticky(agent_id)
            ack.text += "\n💬 Your next messages go here too (until you switch, or 30 min idle)."
            ack.edit = True
            ack.toast = "Sent"
            return ack

        if data.startswith("hra:"):
            try:
                token, req_id = data[4:].split(":", 1)
            except ValueError:
                return BotReply(toast="Invalid button")
            text = self._take_held_message(token)
            if text is None:
                return BotReply(text="That message expired. Please send it again.", edit=True)
            try:
                done = await self.human.resolve(req_id, text, via="telegram_text")
            except HumanRequestError as exc:
                return BotReply(text=str(exc), edit=True)
            if done is None:
                return BotReply(
                    text="That question was already answered, so your message wasn't used.", edit=True
                )
            label = format_agent_label(done.agent) if done.agent else "the agent"
            return BotReply(text=f"✅ Sent to {label} as the answer.", edit=True, toast="Answer sent")

        token = data[4:]
        text = self._take_held_message(token)
        if text is None:
            return BotReply(text="That message expired. Please send it again.", edit=True)
        err = await self._dispatch_telegram_agent(text)
        if isinstance(err, BotReply):
            err.edit = True
            return err
        if self._recent_agents():
            self._set_sticky(self.BRIDGE_TARGET)
        return BotReply(
            text="🤖 Sent to a new headless agent.\n💬 Your next messages go there too (until you switch, or 30 min idle).",
            edit=True,
            reply_markup=self._switch_keyboard(),
            toast="Sent to agent",
        )

    async def handle_telegram_text(self, text: str) -> BotReply | str | None:
        """Handle non-command plain text messages from the owner's Telegram chat."""
        cfg = self.get_config()
        agent_allowed = cfg.agent.enabled and cfg.agent.plain_text_to_agent
        pending = self.human.list_pending()
        agents = self._recent_agents()
        if pending:
            return self._build_route_choice_reply(text, pending, agents, agent_allowed=agent_allowed)

        sticky = self._get_sticky()
        if sticky and sticky != self.BRIDGE_TARGET:
            self._set_sticky(sticky)
            return self._queue_to_agent_id(sticky, text, source="telegram_text")
        if sticky == self.BRIDGE_TARGET and agent_allowed:
            self._set_sticky(sticky)
            return await self._dispatch_telegram_agent(text)

        if agents:
            # A running agent may be the one you mean: ask instead of starting a new headless one.
            return self._build_route_choice_reply(text, [], agents, agent_allowed=agent_allowed)
        if not cfg.agent.enabled:
            return None
        if not cfg.agent.plain_text_to_agent:
            return BotReply(
                text="Tip: Use /ask <prompt> to talk to your agent, or enable plain-text forwarding below.",
                reply_markup=inline_keyboard([[("🤖 Agent Settings", "ag:panel"), ("🏠 Menu", "menu")]]),
            )
        return await self._dispatch_telegram_agent(text)

    async def handle_telegram_reply(self, reply_to_message_id: int, text: str) -> BotReply | str | None:
        """Route a Telegram reply to the ask-human question it replies to (None = not one)."""
        req = self.db.get_pending_human_request_by_message(reply_to_message_id)
        if req is None:
            return self._queue_for_agent(reply_to_message_id, text)
        done = await self.human.resolve(req.id, text, via="telegram_reply")
        if done is None:
            return "That question was already answered."
        label = format_agent_label(done.agent) if done.agent else "the agent"
        return f"✅ Sent to {label}."

    def _queue_for_agent(self, reply_to_message_id: int, text: str) -> BotReply | None:
        """A reply to a message an agent sent goes to that agent's inbox (None = not an agent message)."""
        agent_id = self.db.get_outbound_agent_id(reply_to_message_id)
        if agent_id is None:
            return None
        ack = self._queue_to_agent_id(agent_id, text, source="telegram_reply")
        self._set_sticky(agent_id)
        return ack

    def _build_agents_reply(self, *, edit: bool = False) -> BotReply:
        agents = self.db.list_live_agents()
        cfg = self.get_config()
        icon = {"working": "🟢", "idle": "⚪️", "no_hook": "🟡"}
        sticky = self._get_sticky()
        rows = [
            [(f"{'✅ ' if a.id == sticky else ''}{icon[agent_state(a)]} {agent_display(a)}"[:60], f"to:{a.id}")]
            for a in agents[:10]
        ]
        if cfg.agent.enabled:
            mark = "✅ " if sticky == self.BRIDGE_TARGET else ""
            rows.append([(f"{mark}{self._bridge_label()}", "to:bridge")])
        if not rows:
            return BotReply(
                text=(
                    "No running agents seen in the last 24h.\n"
                    "Agents show up here once they send you something, or on their first tool "
                    "call if the ScreenPulse hook is installed (`screenpulse hook install`)."
                ),
                edit=edit,
            )
        return BotReply(
            text=(
                "Who should your messages go to?\n"
                "🟢 working · ⚪️ idle · 🟡 no hook (sees messages only when it checks)"
            ),
            reply_markup=inline_keyboard(rows),
            edit=edit,
        )

    async def _start_message_to_agent(self, target: str) -> BotReply:
        if target == "switch":
            return self._build_agents_reply(edit=True)
        if target == "bridge":
            self._set_sticky(self.BRIDGE_TARGET)
            return BotReply(
                text="💬 Your messages now start a new headless agent (until you switch, or 30 min idle).",
                edit=True,
                reply_markup=self._switch_keyboard(),
                toast="Headless agent",
            )
        agent = self.db.get_live_agent(target)
        if agent is None:
            return BotReply(toast="That agent is no longer known")
        self._set_sticky(target)
        return BotReply(
            text=(
                f"💬 Now talking to {agent_display(agent)}. Just type: your messages go to it "
                f"(until you switch, or 30 min idle).\n{delivery_note(agent)}"
            ),
            edit=True,
            reply_markup=self._switch_keyboard(),
            toast=f"Talking to {agent_display(agent)}"[:200],
        )

    def _build_pending_reply(self) -> BotReply:
        pending = self.human.list_pending()
        if not pending:
            return BotReply(text="No agent is waiting on you right now.")
        lines = ["Agents waiting on you (reply to the question message, or use /answer):", ""]
        for req in pending[:10]:
            label = format_agent_label(req.agent) if req.agent else "Agent"
            lines.append(f"• {req.id} [{label}] {req.question[:120]}")
        return BotReply(text="\n".join(lines))

    async def _answer_command(self, args: list[str]) -> BotReply | str:
        text = " ".join(args).strip()
        pending = self.human.list_pending()
        if args and args[0].startswith("hr_"):
            target_id, text = args[0], " ".join(args[1:]).strip()
            if not text:
                return "Usage: /answer <id> <text>"
        elif len(pending) == 1:
            target_id = pending[0].id
        elif not pending:
            return "No agent is waiting on you right now."
        else:
            return BotReply(
                text=(
                    f"{len(pending)} questions are waiting. Reply to the one you mean, "
                    "or use /answer <id> <text>. See /pending."
                )
            )
        if not text:
            return "Usage: /answer <text>"
        try:
            done = await self.human.resolve(target_id, text, via="telegram_command")
        except HumanRequestError as exc:
            return str(exc)
        if done is None:
            return "That question was already answered."
        label = format_agent_label(done.agent) if done.agent else "the agent"
        return f"✅ Sent to {label}."

    async def handle_telegram_callback(self, data: str) -> BotReply | str | None:
        """Handle inline keyboard button taps from the owner's Telegram chat."""
        if data.startswith(("hra:", "hrs:", "hri:")):
            return await self._route_held_message(data)

        if data.startswith("to:"):
            return await self._start_message_to_agent(data[3:])

        if data.startswith("fork:"):
            try:
                return await self._fork_answer(int(data[5:]))
            except ValueError:
                return BotReply(toast="Invalid button")

        hr = parse_callback_data(data)
        if hr is not None:
            try:
                done = await self.human.resolve_choice(*hr)
            except HumanRequestError as exc:
                return BotReply(toast=str(exc))
            if done:
                return BotReply(toast="✅ Answer sent")
            return BotReply(toast=_closed_question_toast(self.human.get(hr[0]).status))

        if data == "noop":
            return BotReply(toast="")

        if data == "menu":
            return self._build_menu_reply(edit=True)

        if data == "st:refresh":
            return await self._build_status_reply(edit=True, toast="Status refreshed")

        if data == "sch:toggle":
            cfg = self.get_config()
            cfg.scheduler.paused = not cfg.scheduler.paused
            save_config(cfg)
            self.notify_schedule_change()
            state_lbl = "Schedules paused" if cfg.scheduler.paused else "Schedules resumed"
            self.db.log_event("info", "telegram", f"{state_lbl} via Telegram button")
            return await self._build_status_reply(edit=True, toast=state_lbl)

        if data == "aw:toggle":
            awake = get_awake_status()
            if awake.active:
                turn_off_awake()
                toast = "Keep Awake turned OFF"
            else:
                turn_on_awake(4 * 3600)
                toast = "Keep Awake ON for 4h"
            self.events.publish("awake_changed", get_awake_status().to_dict())
            return await self._build_status_reply(edit=True, toast=toast)

        if data.startswith("proj:list:"):
            parts = data.split(":")
            mode = parts[2] if len(parts) > 2 else "all"
            page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
            return self._build_projects_reply(mode=mode, page=page, edit=True)

        if data.startswith("proj:pick:"):
            idx_str = data.split(":", 2)[2]
            try:
                sess = self.agent.switch_project(idx_str)
            except AgentError as exc:
                return BotReply(text=f"❌ {exc}", edit=False, toast="Switch failed")
            cfg = self.get_config()
            proj_name = Path(sess.cwd).name or sess.cwd
            mode_str = (
                "continuing latest terminal session"
                if cfg.agent.continue_latest
                else "isolated Telegram session"
            )
            return BotReply(
                text=(
                    f"📁 Switched project to {proj_name}\n"
                    f"Path: {sess.cwd}\n"
                    f"Agent: {format_agent_label(sess.provider)} ({cfg.agent.permission_mode} · {mode_str})\n\n"
                    "Send any message now to talk to your agent in this project."
                ),
                reply_markup=inline_keyboard(
                    [
                        [("✨ New Chat", "ag:new"), ("🤖 Agent Mode", "ag:panel")],
                        [("📁 All Projects", "proj:list:all:0"), ("🏠 Menu", "menu")],
                    ]
                ),
                edit=True,
                toast=f"Switched to {proj_name}",
            )

        if data.startswith("win:list:"):
            hd = data.endswith(":1")
            return await self._build_windows_reply(
                hd=hd, edit=True, toast="HD PNG mode" if hd else "Photo mode"
            )

        if data.startswith("snap:"):
            parts = data.split(":")
            kind = parts[1] if len(parts) > 1 else "def"
            hd = parts[-1] == "1"
            target_type: str | None = None
            target_value: str | None = None
            if kind == "d" and len(parts) >= 4:
                target_type, target_value = "display", parts[2]
            elif kind == "w" and len(parts) >= 4:
                target_type, target_value = "window", parts[2]

            rec = await self.capture_and_deliver(
                target_type=target_type,
                target_value=target_value,
                hd_mode=hd,
                source="telegram",
                send_to_telegram=True,
                check_lock=False,
            )
            if rec.delivery_status == "sent":
                return BotReply(toast="Captured & sent!")
            return BotReply(
                text=f"Capture failed: {rec.error_message or rec.delivery_status}",
                toast="Capture failed",
            )

        if data == "ag:panel":
            return self._build_agent_reply(edit=True)

        if data.startswith("ag:prov:"):
            prov = data.split(":", 2)[2]
            cfg = self.get_config()
            if prov in VALID_PROVIDERS:
                cfg.agent.provider = prov
                save_config(cfg)
                self.agent.switch_provider(prov)
                return self._build_agent_reply(
                    edit=True, toast=f"Provider: {format_agent_label(prov)}"
                )
            return BotReply(toast="Invalid provider")

        if data.startswith("ag:perm:"):
            perm = data.split(":", 2)[2]
            cfg = self.get_config()
            if perm in VALID_PERMISSION_MODES:
                cfg.agent.permission_mode = perm
                save_config(cfg)
                self.events.publish("agent_status", self.agent.get_status())
                return self._build_agent_reply(edit=True, toast=f"Mode: {perm}")
            return BotReply(toast="Invalid mode")

        if data == "ag:cont":
            cfg = self.get_config()
            cfg.agent.continue_latest = not cfg.agent.continue_latest
            save_config(cfg)
            self.events.publish("agent_status", self.agent.get_status())
            lbl = "Continue terminal ON" if cfg.agent.continue_latest else "Isolated session mode"
            return self._build_agent_reply(edit=True, toast=lbl)

        if data == "ag:plain":
            cfg = self.get_config()
            cfg.agent.plain_text_to_agent = not cfg.agent.plain_text_to_agent
            save_config(cfg)
            self.events.publish("agent_status", self.agent.get_status())
            lbl = "Plain text forwarding ON" if cfg.agent.plain_text_to_agent else "Plain text forwarding OFF"
            return self._build_agent_reply(edit=True, toast=lbl)

        if data == "ag:new":
            sess = self.agent.reset_session()
            proj_name = Path(sess.cwd).name or sess.cwd
            return BotReply(
                text=f"✨ Ready for a fresh {format_agent_label(sess.provider)} conversation in {proj_name}. Send your next message!",
                reply_markup=inline_keyboard([[("📁 Switch Project", "proj:list:recent:0"), ("🏠 Menu", "menu")]]),
                edit=False,
                toast="Started fresh conversation",
            )

        if data == "ag:cancel":
            cancelled = await self.agent.cancel()
            return BotReply(
                text="🛑 Cancelled active agent turn." if cancelled else "No agent task is currently running.",
                toast="Cancelled" if cancelled else "Nothing running",
            )

        return BotReply(toast="Unknown action")

    async def handle_telegram_command(self, cmd: str, args: list[str]) -> BotReply | str | None:
        if cmd in ("/start", "/menu"):
            return self._build_menu_reply(edit=False)

        if cmd == "/help":
            return BotReply(
                text=(
                    "ScreenPulse Bot Commands:\n"
                    "\n🎛 Interactive Panels:\n"
                    "/menu — Control panel with quick buttons\n"
                    "/projects [recent|search] — Clickable project picker\n"
                    "/windows — Clickable display & window capture picker\n"
                    "/status — Live status card with pause & awake toggles\n"
                    "/agent — Interactive provider & permission switcher\n"
                    "\n📸 Quick Shortcuts:\n"
                    "/snap [display|window|id] [hd] — Instant capture\n"
                    "/watch <interval> [target] — e.g. /watch 15m Ghostty hd (/watch off)\n"
                    "/pause | /resume — Pause or resume schedules\n"
                    "\n🤖 Coding Agent:\n"
                    "Send any plain text OR /ask <prompt> — Chat in active project\n"
                    "/project <name|#|path> — Switch project directly\n"
                    "/new — Start a fresh conversation\n"
                    "/cancel — Stop a running agent turn"
                    "\n\n❓ Agent Questions:\n"
                    "Tap a button, reply to the question, or just type: the bot asks where it goes\n"
                    "/pending — Questions your agents are waiting on\n"
                    "/answer [id] <text> — Answer without replying"
                    "\n\n📬 Message a Running Agent:\n"
                    "Reply to anything an agent sent you, or use /to to pick one\n"
                    "(it sees your message mid-task via the ScreenPulse hook)"
                ),
                reply_markup=inline_keyboard([[("🎛 Open Control Panel", "menu")]]),
            )

        if cmd == "/ask":
            prompt = " ".join(args).strip()
            if not prompt:
                return "Usage: /ask <your message for the coding agent>"
            return await self._dispatch_telegram_agent(prompt)

        if cmd == "/pending":
            return self._build_pending_reply()

        if cmd in ("/to", "/agents"):
            return self._build_agents_reply()

        if cmd == "/answer":
            return await self._answer_command(args)

        if cmd == "/cancel":
            cancelled = await self.agent.cancel()
            return "🛑 Cancelled active agent turn." if cancelled else "No agent task is currently running."

        if cmd == "/new":
            sess = self.agent.reset_session()
            return BotReply(
                text=f"✨ Next message will start a fresh {format_agent_label(sess.provider)} conversation in {sess.cwd}",
                reply_markup=inline_keyboard([[("📁 Switch Project", "proj:list:recent:0"), ("🏠 Menu", "menu")]]),
            )

        if cmd == "/projects":
            query = " ".join(args).strip()
            if query.lower() == "recent":
                return self._build_projects_reply(mode="recent", page=0, edit=False)
            return self._build_projects_reply(mode="all", page=0, query=query, edit=False)

        if cmd == "/project":
            cfg = self.get_config()
            if not args:
                return self._build_projects_reply(mode="recent", page=0, edit=False)
            try:
                sess = self.agent.switch_project(" ".join(args))
                mode_str = (
                    "continuing latest terminal session"
                    if cfg.agent.continue_latest
                    else (f"resuming ({sess.turn_count} prior turns)" if sess.session_id else "new session")
                )
                return BotReply(
                    text=f"📁 Switched project to {sess.cwd}\nAgent: {format_agent_label(sess.provider)} ({mode_str})",
                    reply_markup=inline_keyboard(
                        [
                            [("✨ New Chat", "ag:new"), ("🤖 Agent Mode", "ag:panel")],
                            [("📁 All Projects", "proj:list:all:0"), ("🏠 Menu", "menu")],
                        ]
                    ),
                )
            except AgentError as exc:
                return f"❌ {exc}"

        if cmd == "/agent":
            cfg = self.get_config()
            if not args:
                return self._build_agent_reply(edit=False)
            changed: list[str] = []
            for tok in args:
                low = tok.lower()
                if low in VALID_PROVIDERS:
                    cfg.agent.provider = low
                    self.agent.switch_provider(low)
                    changed.append(f"provider={low}")
                elif tok in VALID_PERMISSION_MODES:
                    cfg.agent.permission_mode = tok
                    changed.append(f"permission_mode={tok}")
                elif low in ("plan", "auto"):
                    cfg.agent.permission_mode = low
                    changed.append(f"permission_mode={low}")
                elif low == "acceptedits":
                    cfg.agent.permission_mode = "acceptEdits"
                    changed.append("permission_mode=acceptEdits")
                elif low == "bypasspermissions":
                    cfg.agent.permission_mode = "bypassPermissions"
                    changed.append("permission_mode=bypassPermissions")
                elif low in ("on", "enable"):
                    cfg.agent.enabled = True
                    changed.append("enabled=true")
                elif low in ("off", "disable"):
                    cfg.agent.enabled = False
                    changed.append("enabled=false")
                else:
                    return (
                        f"Unknown option {tok!r}. Use provider (claude|pi) or permission mode "
                        "(plan|acceptEdits|auto|bypassPermissions)."
                    )
            save_config(cfg)
            self.events.publish("agent_status", self.agent.get_status())
            return self._build_agent_reply(edit=False, toast=f"Updated: {', '.join(changed)}")

        if cmd == "/windows":
            hd = any(a.lower() in ("hd", "--hd", "png") for a in args)
            return await self._build_windows_reply(hd=hd, edit=False)

        if cmd == "/snap":
            hd = False
            filtered: list[str] = []
            for a in args:
                if a.lower() in ("hd", "--hd", "raw", "png"):
                    hd = True
                else:
                    filtered.append(a)

            target_type: str | None = None
            target_value: str | None = None
            if filtered:
                target_type, target_value = await asyncio.to_thread(
                    self._resolve_telegram_target, " ".join(filtered)
                )

            rec = await self.capture_and_deliver(
                target_type=target_type,
                target_value=target_value,
                hd_mode=hd if hd else None,
                source="telegram",
                send_to_telegram=True,
                check_lock=False,
            )
            if rec.delivery_status == "sent":
                return None  # Photo/document already delivered with inline buttons
            return f"Capture failed: {rec.error_message or rec.delivery_status}"

        if cmd == "/status":
            return await self._build_status_reply(edit=False)

        if cmd == "/pause":
            cfg = self.get_config()
            cfg.scheduler.paused = True
            save_config(cfg)
            self.notify_schedule_change()
            self.db.log_event("info", "telegram", "Paused scheduler via Telegram /pause")
            return BotReply(
                text="⏸ All scheduled captures are now PAUSED.",
                reply_markup=inline_keyboard([[("▶️ Resume Schedules", "sch:toggle"), ("📊 Status", "st:refresh")]]),
            )

        if cmd == "/resume":
            cfg = self.get_config()
            cfg.scheduler.paused = False
            save_config(cfg)
            self.notify_schedule_change()
            self.db.log_event("info", "telegram", "Resumed scheduler via Telegram /resume")
            return BotReply(
                text="▶️ Scheduled captures RESUMED.",
                reply_markup=inline_keyboard([[("⏸ Pause Schedules", "sch:toggle"), ("📊 Status", "st:refresh")]]),
            )

        if cmd == "/watch":
            if not args:
                return "Usage: /watch 15m [display|window] or /watch off"
            if args[0].lower() in ("off", "stop", "cancel"):
                deleted = self.db.delete_schedule("telegram-watch")
                self.notify_schedule_change()
                return (
                    "Stopped 'telegram-watch' schedule."
                    if deleted
                    else "No active 'telegram-watch' schedule."
                )
            try:
                seconds = parse_duration_seconds(args[0])
            except ValueError as exc:
                return str(exc)

            cfg = self.get_config()
            ttype = cfg.capture.default_target_type
            tval = cfg.capture.default_target_value
            hd = cfg.telegram.default_hd
            rest = [a for a in args[1:] if a.lower() != "hd"]
            if any(a.lower() == "hd" for a in args[1:]):
                hd = True
            if rest:
                ttype, tval = await asyncio.to_thread(
                    self._resolve_telegram_target, " ".join(rest)
                )

            existing = self.db.get_schedule("telegram-watch")
            if existing:
                self.db.update_schedule(
                    existing.id,
                    enabled=True,
                    trigger_type="interval",
                    trigger_value=str(seconds),
                    target_type=ttype,
                    target_value=tval,
                    hd_mode=hd,
                )
            else:
                self.db.create_schedule(
                    name="telegram-watch",
                    trigger_type="interval",
                    trigger_value=str(seconds),
                    target_type=ttype,
                    target_value=tval,
                    hd_mode=hd,
                )
            self.notify_schedule_change()
            return BotReply(
                text=(
                    f"👁 Watching {ttype}:{tval} every {format_duration(seconds)}"
                    f"{' (HD)' if hd else ''}. Send /watch off to stop."
                ),
                reply_markup=inline_keyboard([[("📊 Status", "st:refresh"), ("⏸ Pause All", "sch:toggle")]]),
            )

        return BotReply(
            text=f"Unknown command {cmd}. Tap below to open the control panel or send /help.",
            reply_markup=inline_keyboard([[("🎛 Open Control Panel", "menu")]]),
        )

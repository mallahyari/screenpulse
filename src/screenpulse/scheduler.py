"""Persistent asyncio scheduler for ScreenPulse interval, cron, and expiring jobs."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from screenpulse.db import ScheduleRecord, parse_iso, utcnow
from screenpulse.engine import ScreenPulseEngine

logger = logging.getLogger("screenpulse.scheduler")


class ScheduleRunner:
    def __init__(self, engine: ScreenPulseEngine, *, poll_interval: float = 2.0) -> None:
        self.engine = engine
        self.poll_interval = poll_interval
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._inflight: set[str] = set()
        self.running: bool = False
        self.engine.set_schedule_reload_callback(self.reload)

    def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop(), name="screenpulse-scheduler")

    async def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        self.running = False

    def reload(self) -> None:
        self._wake_event.set()

    async def tick(self, *, now: datetime | None = None) -> list[str]:
        """Evaluate all schedules once; return IDs of schedules executed in this tick."""
        now = now or utcnow()
        cfg = self.engine.get_config()
        schedules = self.engine.db.list_schedules()
        executed: list[str] = []

        for sched in schedules:
            if not sched.enabled:
                continue

            # Auto-expire schedules past their --until timestamp
            exp = parse_iso(sched.expires_at)
            if exp and now >= exp:
                self.engine.db.update_schedule(
                    sched.id, enabled=False, last_status="expired"
                )
                msg = f"Schedule '{sched.name}' reached its expiry time and was automatically stopped."
                self.engine.db.log_event("info", "scheduler", msg)
                self.engine.events.publish("schedules_changed")
                if cfg.telegram.is_configured:
                    try:
                        await self.engine.send_notification(f"⏱ ScreenPulse: {msg}", silent=True)
                    except Exception:
                        pass
                continue

            if cfg.scheduler.paused:
                continue

            if sched.id in self._inflight:
                continue

            nxt = sched.compute_next_run_at(now=now)
            if nxt is not None and now >= nxt:
                executed.append(sched.id)
                await self._execute_schedule(sched)

        return executed

    async def _execute_schedule(self, sched: ScheduleRecord) -> None:
        self._inflight.add(sched.id)
        try:
            await self.engine.capture_and_deliver(
                source="schedule",
                schedule=sched,
                send_to_telegram=True,
                check_lock=True,
            )
            self.engine.events.publish("schedules_changed")
        except Exception as exc:
            logger.exception("Unhandled error running schedule %s: %s", sched.name, exc)
            self.engine.db.log_event(
                "error", "scheduler", f"Schedule '{sched.name}' crashed: {exc}"
            )
        finally:
            self._inflight.discard(sched.id)

    async def _loop(self) -> None:
        self.running = True
        while not self._stop_event.is_set():
            try:
                await self.tick()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.exception("Scheduler loop error: %s", exc)

            self._wake_event.clear()
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=self.poll_interval)
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                break
        self.running = False

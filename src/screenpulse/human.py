"""ask-human: an agent asks you a question on Telegram and waits for your answer.

The daemon owns Telegram polling, so the whole round trip lives here, inside the server
process: send the question, route the button tap or reply back to the request, and wake
whoever is waiting on it (the HTTP long-poll the CLI uses).
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable

from screenpulse.agent import format_agent_label
from screenpulse.db import Database, HumanRequestRecord, parse_iso, utcnow
from screenpulse.telegram import TelegramClient, TelegramError

logger = logging.getLogger("screenpulse.human")

MAX_CHOICES = 8
MAX_CHOICE_LEN = 60
MAX_QUESTION_LEN = 3000
CALLBACK_PREFIX = "hr:"
SWEEP_INTERVAL_SECONDS = 10.0


class HumanRequestError(ValueError):
    """Raised for invalid ask-human input or unknown request ids."""


def build_callback_data(req_id: str, index: int) -> str:
    return f"{CALLBACK_PREFIX}{req_id}:{index}"


def parse_callback_data(data: str) -> tuple[str, int] | None:
    if not data.startswith(CALLBACK_PREFIX):
        return None
    try:
        req_id, idx = data[len(CALLBACK_PREFIX) :].rsplit(":", 1)
        return req_id, int(idx)
    except ValueError:
        return None


def _header(req: HumanRequestRecord) -> str:
    label = format_agent_label(req.agent) if req.agent else "Agent"
    project = Path(req.cwd).name if req.cwd else ""
    return f"❓ [{label} · {project}]" if project else f"❓ [{label}]"


def format_question_text(req: HumanRequestRecord) -> str:
    lines = [_header(req), "", req.question, ""]
    if req.choices:
        lines.append("Tap a button, or reply to this message with free text.")
    else:
        lines.append("↩️ Reply to this message to answer.")
    exp = parse_iso(req.expires_at)
    if exp:
        when = exp.astimezone().strftime("%H:%M")
        suffix = f" (then: {req.default_answer})" if req.default_answer else ""
        lines.append(f"⏳ Expires {when}{suffix}")
    lines.append(f"id: {req.id}")
    return "\n".join(lines)


def format_final_text(req: HumanRequestRecord) -> str:
    base = [_header(req), "", req.question, ""]
    if req.status == "answered":
        base.append(f"✅ Answered: {req.answer}")
    elif req.status == "expired":
        base.append(
            f"⌛ Expired, default used: {req.answer}" if req.answer is not None else "⌛ Expired, no answer"
        )
    elif req.status == "cancelled":
        base.append("🚫 Cancelled by the agent")
    return "\n".join(base)


def question_keyboard(req: HumanRequestRecord) -> dict[str, Any]:
    if not req.choices:
        # No buttons: open the user's Telegram composer as a reply to this message,
        # so whatever they type next is routed to this question.
        return {"force_reply": True, "input_field_placeholder": "Type your answer…"}
    buttons = [
        {"text": choice, "callback_data": build_callback_data(req.id, i)}
        for i, choice in enumerate(req.choices)
    ]
    # Short labels share a row (up to 3); long ones get their own row so they stay readable.
    per_row = 3 if all(len(c) <= 14 for c in req.choices) else 1
    rows = [buttons[i : i + per_row] for i in range(0, len(buttons), per_row)]
    return {"inline_keyboard": rows}


class HumanRequestService:
    def __init__(
        self,
        db: Database,
        *,
        make_client: Callable[[], TelegramClient],
        publish: Callable[[str, dict[str, Any] | None], None] | None = None,
    ) -> None:
        self.db = db
        self._make_client = make_client
        self._publish = publish
        self._events: dict[str, asyncio.Event] = {}
        self._sweeper: asyncio.Task[None] | None = None

    # ---------- lifecycle ----------

    def start(self) -> None:
        if self._sweeper and not self._sweeper.done():
            return
        self._sweeper = asyncio.create_task(self._sweep_loop(), name="human-request-sweeper")

    async def stop(self) -> None:
        if self._sweeper:
            self._sweeper.cancel()
            try:
                await self._sweeper
            except asyncio.CancelledError:
                pass
            self._sweeper = None

    async def _sweep_loop(self) -> None:
        while True:
            try:
                await self.expire_due()
            except Exception:
                logger.exception("ask-human expiry sweep failed")
            await asyncio.sleep(SWEEP_INTERVAL_SECONDS)

    # ---------- helpers ----------

    def _event(self, req_id: str) -> asyncio.Event:
        ev = self._events.get(req_id)
        if ev is None:
            ev = self._events[req_id] = asyncio.Event()
        return ev

    def _changed(self, req: HumanRequestRecord) -> None:
        if not req.is_pending:
            self._event(req.id).set()
        if self._publish:
            self._publish("human_request_changed", req.to_dict())

    async def _edit_final(self, req: HumanRequestRecord) -> None:
        if req.telegram_message_id is None:
            return
        try:
            await self._make_client().edit_message_text(
                format_final_text(req),
                message_id=req.telegram_message_id,
                # Only inline keyboards can be cleared on edit; force_reply questions have none.
                reply_markup={"inline_keyboard": []} if req.choices else None,
            )
        except Exception as exc:  # best effort: the answer already reached the agent
            logger.warning("Could not edit ask-human message %s: %s", req.id, exc)

    def get(self, req_id: str) -> HumanRequestRecord:
        req = self.db.get_human_request(req_id)
        if req is None:
            raise HumanRequestError(f"Unknown request id {req_id!r}")
        return req

    # ---------- operations ----------

    async def create(
        self,
        question: str,
        *,
        choices: list[str] | None = None,
        agent: str | None = None,
        cwd: str | None = None,
        expires_in_seconds: int | None = None,
        default_answer: str | None = None,
    ) -> HumanRequestRecord:
        q = question.strip()
        if not q:
            raise HumanRequestError("Question cannot be empty.")
        if len(q) > MAX_QUESTION_LEN:
            raise HumanRequestError(f"Question is longer than {MAX_QUESTION_LEN} characters.")
        clean_choices = [c.strip() for c in (choices or []) if c.strip()]
        if len(clean_choices) > MAX_CHOICES:
            raise HumanRequestError(f"At most {MAX_CHOICES} choices are supported.")
        if any(len(c) > MAX_CHOICE_LEN for c in clean_choices):
            raise HumanRequestError(f"Each choice must be at most {MAX_CHOICE_LEN} characters.")
        if len(set(clean_choices)) != len(clean_choices):
            raise HumanRequestError("Choices must be unique.")
        if expires_in_seconds is not None and expires_in_seconds <= 0:
            raise HumanRequestError("Expiry must be positive.")

        expires_at = (
            (utcnow() + timedelta(seconds=expires_in_seconds)).isoformat()
            if expires_in_seconds
            else None
        )
        req = self.db.create_human_request(
            question=q,
            choices=clean_choices,
            agent=agent,
            cwd=cwd,
            default_answer=(default_answer or None),
            expires_at=expires_at,
        )
        try:
            sent = await self._make_client().send_message(
                format_question_text(req), reply_markup=question_keyboard(req)
            )
        except TelegramError:
            # Never leave an unanswerable request behind.
            self.db.finish_human_request(req.id, status="cancelled", answered_via="send_failed")
            raise
        self.db.set_human_request_message_id(req.id, sent.get("message_id"))
        req = self.get(req.id)
        self.db.log_event("info", "human", f"{_header(req)} asked: {q[:100]}")
        self._changed(req)
        return req

    async def resolve(
        self,
        req_id: str,
        answer: str,
        *,
        via: str,
        choice_index: int | None = None,
    ) -> HumanRequestRecord | None:
        """Record an answer. Returns None if the request was already finished."""
        text = answer.strip()
        if not text:
            raise HumanRequestError("Answer cannot be empty.")
        current = self.get(req_id)
        if choice_index is None and current.choices and text in current.choices:
            choice_index = current.choices.index(text)
        done = self.db.finish_human_request(
            req_id, status="answered", answer=text, choice_index=choice_index, answered_via=via
        )
        if done is None:
            return None
        self.db.log_event("info", "human", f"Answered {req_id} via {via}: {text[:100]}")
        self._changed(done)
        await self._edit_final(done)
        return done

    async def resolve_choice(self, req_id: str, index: int) -> HumanRequestRecord | None:
        req = self.get(req_id)
        if not 0 <= index < len(req.choices):
            raise HumanRequestError("That choice is no longer valid.")
        return await self.resolve(req_id, req.choices[index], via="telegram_button", choice_index=index)

    async def cancel(self, req_id: str) -> HumanRequestRecord | None:
        done = self.db.finish_human_request(req_id, status="cancelled", answered_via="api")
        if done is None:
            return None
        self._changed(done)
        await self._edit_final(done)
        return done

    async def expire_due(self) -> list[HumanRequestRecord]:
        finished: list[HumanRequestRecord] = []
        for req in self.db.list_expired_human_requests():
            done = self.db.finish_human_request(
                req.id,
                status="expired",
                answer=req.default_answer,
                choice_index=(
                    req.choices.index(req.default_answer)
                    if req.default_answer in req.choices
                    else None
                ),
                answered_via="default" if req.default_answer else None,
            )
            if done:
                self._changed(done)
                await self._edit_final(done)
                finished.append(done)
        return finished

    async def wait(self, req_id: str, *, timeout: float) -> HumanRequestRecord:
        """Block until the request is finished or `timeout` seconds pass; returns its state."""
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            req = self.get(req_id)
            if not req.is_pending:
                self._events.pop(req_id, None)
                return req
            exp = parse_iso(req.expires_at)
            if exp and utcnow() >= exp:
                await self.expire_due()
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return req
            step = remaining
            if exp:
                step = min(step, max(0.05, (exp - utcnow()).total_seconds()))
            # Re-check the DB periodically too, in case another process finished it.
            step = min(step, 5.0)
            try:
                await asyncio.wait_for(self._event(req_id).wait(), timeout=step)
            except asyncio.TimeoutError:
                pass

    def list_pending(self) -> list[HumanRequestRecord]:
        return self.db.list_human_requests(status="pending")

"""Async Telegram Bot API client and allowlisted long-polling command listener."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import httpx

logger = logging.getLogger("screenpulse.telegram")

TELEGRAM_API_BASE = "https://api.telegram.org"


class TelegramError(RuntimeError):
    """Raised when a Telegram Bot API call fails."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass
class DetectedChat:
    chat_id: str
    chat_type: str
    username: str
    first_name: str
    last_message: str


@dataclass
class BotReply:
    """Rich bot response supporting inline keyboards, in-place edits, and callback toasts."""

    text: str = ""
    reply_markup: dict[str, Any] | None = None
    edit: bool = False
    toast: str | None = None


def inline_keyboard(rows: list[list[tuple[str, str]]]) -> dict[str, Any]:
    """Build a Telegram InlineKeyboardMarkup from rows of (label, callback_data) tuples."""
    return {
        "inline_keyboard": [
            [{"text": label, "callback_data": data[:64]} for label, data in row]
            for row in rows
            if row
        ]
    }


class TelegramClient:
    """Thin async Telegram Bot API wrapper with retry/backoff."""

    def __init__(
        self,
        bot_token: str,
        default_chat_id: str = "",
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 35.0,
    ) -> None:
        self.bot_token = bot_token.strip()
        self.default_chat_id = str(default_chat_id).strip()
        self._transport = transport
        self._timeout = timeout

    @property
    def base_url(self) -> str:
        return f"{TELEGRAM_API_BASE}/bot{self.bot_token}"

    def _resolve_chat_id(self, chat_id: str | None) -> str:
        cid = str(chat_id or self.default_chat_id).strip()
        if not cid:
            raise TelegramError("Telegram chat_id is not configured.")
        return cid

    async def _request(
        self,
        method: str,
        *,
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
        retries: int = 3,
    ) -> Any:
        if not self.bot_token:
            raise TelegramError("Telegram bot_token is not configured.")

        url = f"{self.base_url}/{method}"
        last_err: Exception | None = None

        for attempt in range(1, max(1, retries) + 1):
            try:
                async with httpx.AsyncClient(
                    transport=self._transport,
                    timeout=timeout or self._timeout,
                ) as client:
                    if files:
                        resp = await client.post(url, data=data, files=files)
                    elif data is not None:
                        resp = await client.post(url, data=data)
                    else:
                        resp = await client.get(url, params=params)

                if resp.status_code == 429:
                    retry_after = 2.0
                    try:
                        payload = resp.json()
                        retry_after = float(
                            payload.get("parameters", {}).get("retry_after", 2.0)
                        )
                    except Exception:
                        pass
                    if attempt < retries:
                        await asyncio.sleep(min(retry_after, 30.0))
                        continue
                    raise TelegramError(
                        f"Telegram rate limited (429), retry after {retry_after}s",
                        status_code=429,
                    )

                try:
                    payload = resp.json()
                except Exception as exc:
                    raise TelegramError(
                        f"Non-JSON response from Telegram ({resp.status_code}): {resp.text[:200]}",
                        status_code=resp.status_code,
                    ) from exc

                if not resp.is_success or not payload.get("ok"):
                    desc = payload.get("description") or f"HTTP {resp.status_code}"
                    # Do not retry 4xx client errors (bad token, bad chat_id)
                    if 400 <= resp.status_code < 500:
                        raise TelegramError(f"Telegram API error: {desc}", status_code=resp.status_code)
                    last_err = TelegramError(
                        f"Telegram API error: {desc}", status_code=resp.status_code
                    )
                else:
                    return payload.get("result")
            except TelegramError:
                raise
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_err = TelegramError(f"Network error calling Telegram {method}: {exc}")

            if attempt < retries:
                await asyncio.sleep(min(1.5 * attempt, 5.0))

        assert last_err is not None
        raise last_err

    async def get_me(self) -> dict[str, Any]:
        return await self._request("getMe", retries=2)

    async def get_updates(
        self, *, offset: int | None = None, timeout: int = 25
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "timeout": timeout,
            "allowed_updates": '["message","callback_query"]',
        }
        if offset is not None:
            params["offset"] = offset
        result = await self._request(
            "getUpdates",
            params=params,
            timeout=float(timeout + 10),
            retries=1,
        )
        return list(result or [])

    async def set_my_commands(self, commands: list[dict[str, str]]) -> None:
        try:
            await self._request(
                "setMyCommands",
                data={"commands": json.dumps(commands)},
                timeout=15.0,
                retries=1,
            )
        except Exception as exc:
            logger.debug("setMyCommands failed: %s", exc)

    async def detect_chat_id(self) -> DetectedChat | None:
        """Inspect recent bot updates to discover the user's chat_id."""
        updates = await self.get_updates(timeout=1)
        for upd in reversed(updates):
            msg = upd.get("message") or upd.get("edited_message")
            if not msg:
                continue
            chat = msg.get("chat") or {}
            cid = chat.get("id")
            if cid is None:
                continue
            return DetectedChat(
                chat_id=str(cid),
                chat_type=str(chat.get("type", "private")),
                username=str(chat.get("username", "") or ""),
                first_name=str(chat.get("first_name", "") or ""),
                last_message=str(msg.get("text", "") or ""),
            )
        return None

    async def send_message(
        self,
        text: str,
        *,
        chat_id: str | None = None,
        silent: bool = False,
        parse_mode: str | None = None,
        reply_markup: dict[str, Any] | None = None,
        reply_to_message_id: int | None = None,
    ) -> dict[str, Any]:
        cid = self._resolve_chat_id(chat_id)
        data: dict[str, Any] = {
            "chat_id": cid,
            "text": text[:4096],
            "disable_notification": "true" if silent else "false",
        }
        if parse_mode:
            data["parse_mode"] = parse_mode
        if reply_markup:
            data["reply_markup"] = json.dumps(reply_markup)
        if reply_to_message_id is not None:
            data["reply_parameters"] = json.dumps(
                {"message_id": int(reply_to_message_id), "allow_sending_without_reply": True}
            )
        return await self._request("sendMessage", data=data)

    async def edit_message_text(
        self,
        text: str,
        *,
        message_id: int,
        chat_id: str | None = None,
        parse_mode: str | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        cid = self._resolve_chat_id(chat_id)
        data: dict[str, Any] = {
            "chat_id": cid,
            "message_id": str(message_id),
            "text": text[:4096],
        }
        if parse_mode:
            data["parse_mode"] = parse_mode
        if reply_markup is not None:
            data["reply_markup"] = json.dumps(reply_markup)
        try:
            return await self._request("editMessageText", data=data, retries=1)
        except TelegramError as exc:
            if "message is not modified" in str(exc).lower():
                return {"ok": True, "unchanged": True}
            raise

    async def answer_callback_query(
        self,
        callback_query_id: str,
        *,
        text: str | None = None,
        show_alert: bool = False,
    ) -> None:
        data: dict[str, Any] = {
            "callback_query_id": callback_query_id,
            "show_alert": "true" if show_alert else "false",
        }
        if text:
            data["text"] = text[:200]
        try:
            await self._request("answerCallbackQuery", data=data, timeout=10.0, retries=1)
        except Exception:
            pass

    async def send_long_message(
        self,
        text: str,
        *,
        chat_id: str | None = None,
        silent: bool = False,
        max_len: int = 3900,
        reply_markup: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Send text split cleanly into <=4096-char Telegram messages."""
        chunks = split_telegram_message(text, max_len=max_len)
        results: list[dict[str, Any]] = []
        last_idx = len(chunks) - 1
        for idx, chunk in enumerate(chunks):
            res = await self.send_message(
                chunk,
                chat_id=chat_id,
                silent=silent or (idx > 0),
                reply_markup=reply_markup if idx == last_idx else None,
            )
            results.append(res)
        return results

    async def send_chat_action(
        self,
        action: str = "typing",
        *,
        chat_id: str | None = None,
    ) -> None:
        cid = self._resolve_chat_id(chat_id)
        try:
            await self._request(
                "sendChatAction",
                data={"chat_id": cid, "action": action},
                timeout=10.0,
                retries=1,
            )
        except Exception:
            pass

    async def send_photo(
        self,
        image_bytes: bytes,
        filename: str,
        *,
        caption: str = "",
        chat_id: str | None = None,
        silent: bool = False,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        cid = self._resolve_chat_id(chat_id)
        data: dict[str, Any] = {
            "chat_id": cid,
            "disable_notification": "true" if silent else "false",
        }
        if caption:
            data["caption"] = caption[:1024]
        if reply_markup:
            data["reply_markup"] = json.dumps(reply_markup)
        files = {"photo": (filename, image_bytes, "image/jpeg")}
        return await self._request("sendPhoto", data=data, files=files, timeout=60.0)

    async def send_document(
        self,
        file_bytes: bytes,
        filename: str,
        *,
        caption: str = "",
        chat_id: str | None = None,
        silent: bool = False,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        cid = self._resolve_chat_id(chat_id)
        data: dict[str, Any] = {
            "chat_id": cid,
            "disable_notification": "true" if silent else "false",
        }
        if caption:
            data["caption"] = caption[:1024]
        if reply_markup:
            data["reply_markup"] = json.dumps(reply_markup)
        files = {"document": (filename, file_bytes, "image/png")}
        return await self._request("sendDocument", data=data, files=files, timeout=90.0)


def split_telegram_message(text: str, max_len: int = 3900) -> list[str]:
    """Split a long reply on paragraph/line boundaries so every chunk fits Telegram limits."""
    clean = (text or "").strip()
    if not clean:
        return ["(empty response)"]
    if len(clean) <= max_len:
        return [clean]

    chunks: list[str] = []
    remaining = clean
    while len(remaining) > max_len:
        window = remaining[:max_len]
        split_at = window.rfind("\n\n")
        if split_at < max_len // 3:
            split_at = window.rfind("\n")
        if split_at < max_len // 3:
            split_at = window.rfind(" ")
        if split_at <= 0:
            split_at = max_len
        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


HandlerResult = str | BotReply | None
CommandHandler = Callable[[str, list[str]], Awaitable[HandlerResult]]
MessageHandler = Callable[[str], Awaitable[HandlerResult]]
CallbackHandler = Callable[[str], Awaitable[HandlerResult]]
# (replied_to_message_id, text) -> reply, or None to fall through to normal handling
ReplyHandler = Callable[[int, str], Awaitable[HandlerResult]]


class TelegramBotPoller:
    """Background long-polling listener restricted strictly to the owner chat_id."""

    def __init__(
        self,
        *,
        get_credentials: Callable[[], tuple[str, str, bool]],
        on_command: CommandHandler,
        on_message: MessageHandler | None = None,
        on_callback: CallbackHandler | None = None,
        on_reply: ReplyHandler | None = None,
        bot_commands: list[dict[str, str]] | None = None,
    ) -> None:
        self._get_credentials = get_credentials
        self._on_command = on_command
        self._on_message = on_message
        self._on_callback = on_callback
        self._on_reply = on_reply
        self._bot_commands = bot_commands or []
        self._commands_registered_token: str = ""
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._offset: int | None = None
        self.running: bool = False
        self.last_error: str | None = None

    def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop(), name="telegram-bot-poller")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        self.running = False

    async def _deliver_reply(
        self,
        reply: HandlerResult,
        *,
        chat_id: str,
        client: TelegramClient,
        edit_message_id: int | None = None,
    ) -> None:
        if reply is None:
            return
        if isinstance(reply, str):
            if reply:
                await client.send_long_message(reply, chat_id=chat_id)
            return
        if reply.edit and edit_message_id is not None and reply.text:
            await client.edit_message_text(
                reply.text,
                message_id=edit_message_id,
                chat_id=chat_id,
                reply_markup=reply.reply_markup,
            )
            return
        if reply.text:
            await client.send_long_message(
                reply.text,
                chat_id=chat_id,
                reply_markup=reply.reply_markup,
            )

    async def handle_update(
        self, update: dict[str, Any], *, allowed_chat_id: str, client: TelegramClient
    ) -> bool:
        """Process one Telegram update (message or callback_query) if it belongs to allowed_chat_id."""
        cb = update.get("callback_query")
        if cb:
            cb_id = str(cb.get("id", ""))
            msg = cb.get("message") or {}
            chat_id = str((msg.get("chat") or {}).get("id", "")).strip()
            if not chat_id or chat_id != str(allowed_chat_id).strip():
                logger.warning("Ignoring unauthorized Telegram callback chat_id=%s", chat_id)
                if cb_id:
                    await client.answer_callback_query(cb_id)
                return False
            data = str(cb.get("data") or "").strip()
            msg_id = msg.get("message_id")
            if not data or self._on_callback is None:
                if cb_id:
                    await client.answer_callback_query(cb_id)
                return False
            try:
                reply = await self._on_callback(data)
            except Exception as exc:
                logger.exception("Error handling Telegram callback %s", data)
                reply = BotReply(text=f"Error: {exc}", toast="Action failed")
            toast_text = reply.toast if isinstance(reply, BotReply) else None
            if cb_id:
                await client.answer_callback_query(cb_id, text=toast_text)
            await self._deliver_reply(
                reply,
                chat_id=chat_id,
                client=client,
                edit_message_id=int(msg_id) if isinstance(msg_id, int) else None,
            )
            return True

        msg = update.get("message")
        if not msg:
            return False
        chat_id = str((msg.get("chat") or {}).get("id", "")).strip()
        if not chat_id or chat_id != str(allowed_chat_id).strip():
            logger.warning("Ignoring unauthorized Telegram chat_id=%s", chat_id)
            return False

        text = str(msg.get("text") or "").strip()
        if not text:
            return False

        reply_to = (msg.get("reply_to_message") or {}).get("message_id")
        if not text.startswith("/") and isinstance(reply_to, int) and self._on_reply is not None:
            try:
                reply = await self._on_reply(reply_to, text)
            except Exception as exc:
                logger.exception("Error handling Telegram reply")
                reply = f"Error: {exc}"
            if reply is not None:
                await self._deliver_reply(reply, chat_id=chat_id, client=client)
                return True

        if not text.startswith("/"):
            if self._on_message is None:
                return False
            try:
                reply = await self._on_message(text)
            except Exception as exc:
                logger.exception("Error handling Telegram text message")
                reply = f"Error: {exc}"
            await self._deliver_reply(reply, chat_id=chat_id, client=client)
            return True

        parts = text.split()
        raw_cmd = parts[0].split("@")[0].lower()
        args = parts[1:]

        try:
            reply = await self._on_command(raw_cmd, args)
        except Exception as exc:
            logger.exception("Error handling Telegram command %s", raw_cmd)
            reply = f"Error running {raw_cmd}: {exc}"

        await self._deliver_reply(reply, chat_id=chat_id, client=client)
        return True

    async def _loop(self) -> None:
        self.running = True
        self.last_error = None
        while not self._stop_event.is_set():
            token, chat_id, enabled = self._get_credentials()
            if not enabled or not token or not chat_id:
                self.last_error = None
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=3.0)
                except asyncio.TimeoutError:
                    pass
                continue

            client = TelegramClient(token, chat_id)
            if self._bot_commands and self._commands_registered_token != token:
                await client.set_my_commands(self._bot_commands)
                self._commands_registered_token = token

            try:
                updates = await client.get_updates(offset=self._offset, timeout=20)
                self.last_error = None
                for upd in updates:
                    uid = upd.get("update_id")
                    if isinstance(uid, int):
                        self._offset = uid + 1
                    await self.handle_update(upd, allowed_chat_id=chat_id, client=client)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self.last_error = str(exc)
                logger.warning("Telegram polling error: %s", exc)
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    pass

        self.running = False

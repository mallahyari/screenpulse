from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
from PIL import Image

from screenpulse.capture import CaptureResult
from screenpulse.config import AppConfig, save_config
from screenpulse.db import Database
from screenpulse.engine import ScreenPulseEngine
from screenpulse.telegram import TelegramBotPoller, TelegramClient


def _make_mock_transport(calls: list[tuple[str, str]]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        method = request.url.path.split("/")[-1]
        calls.append((request.method, method))
        if method == "getMe":
            return httpx.Response(
                200, json={"ok": True, "result": {"id": 1, "username": "screenpulse_test_bot"}}
            )
        if method == "getUpdates":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {
                            "update_id": 100,
                            "message": {
                                "chat": {"id": 777888, "type": "private", "username": "mehdi", "first_name": "Mehdi"},
                                "text": "/start",
                            },
                        }
                    ],
                },
            )
        if method in (
            "sendMessage",
            "sendPhoto",
            "sendDocument",
            "editMessageText",
            "answerCallbackQuery",
            "setMyCommands",
        ):
            return httpx.Response(
                200, json={"ok": True, "result": {"message_id": 42 + len(calls)}}
            )
        return httpx.Response(404, json={"ok": False, "description": "Unknown method"})

    return httpx.MockTransport(handler)


async def test_telegram_client_methods():
    calls: list[tuple[str, str]] = []
    client = TelegramClient(
        "123:ABC", "777888", transport=_make_mock_transport(calls)
    )

    me = await client.get_me()
    assert me["username"] == "screenpulse_test_bot"

    detected = await client.detect_chat_id()
    assert detected is not None
    assert detected.chat_id == "777888"

    msg_res = await client.send_message("hello")
    assert msg_res["message_id"] > 42

    photo_res = await client.send_photo(b"jpg", "test.jpg", caption="hi")
    assert photo_res["message_id"] > 42

    doc_res = await client.send_document(b"png", "test.png", caption="hd")
    assert doc_res["message_id"] > 42

    methods = [m for _, m in calls]
    assert methods == ["getMe", "getUpdates", "sendMessage", "sendPhoto", "sendDocument"]


async def test_bot_poller_strict_allowlist_and_commands(tmp_path, monkeypatch):
    monkeypatch.setenv("SCREENPULSE_HOME", str(tmp_path))
    cfg = AppConfig()
    cfg.telegram.bot_token = "123:ABC"
    cfg.telegram.chat_id = "777888"
    save_config(cfg)

    calls: list[tuple[str, str]] = []
    transport = _make_mock_transport(calls)
    db = Database(tmp_path / "test.db")
    engine = ScreenPulseEngine(
        db,
        telegram_factory=lambda c: TelegramClient(
            c.telegram.bot_token, c.telegram.chat_id, transport=transport
        ),
    )

    poller = TelegramBotPoller(
        get_credentials=lambda: ("123:ABC", "777888", True),
        on_command=engine.handle_telegram_command,
    )
    client = TelegramClient("123:ABC", "777888", transport=transport)

    # Unauthorized chat_id must be ignored
    ignored = await poller.handle_update(
        {"message": {"chat": {"id": 999999}, "text": "/pause"}},
        allowed_chat_id="777888",
        client=client,
    )
    assert ignored is False
    assert engine.get_config().scheduler.paused is False

    # Authorized /pause works
    handled = await poller.handle_update(
        {"message": {"chat": {"id": 777888}, "text": "/pause"}},
        allowed_chat_id="777888",
        client=client,
    )
    assert handled is True
    assert engine.get_config().scheduler.paused is True

    # Authorized /watch 10m Ghostty creates telegram-watch schedule
    await poller.handle_update(
        {"message": {"chat": {"id": 777888}, "text": "/watch 10m Ghostty hd"}},
        allowed_chat_id="777888",
        client=client,
    )
    watch = db.get_schedule("telegram-watch")
    assert watch is not None
    assert watch.trigger_value == "600"
    assert watch.target_type == "window"
    assert watch.target_value == "Ghostty"
    assert watch.hd_mode is True

    # Smart target resolution: display index vs window ID
    monkeypatch.setattr("screenpulse.engine.list_displays", lambda: [object(), object()])
    assert ScreenPulseEngine._resolve_telegram_target("1") == ("display", "1")
    assert ScreenPulseEngine._resolve_telegram_target("2") == ("display", "2")
    assert ScreenPulseEngine._resolve_telegram_target("all") == ("display", "all")
    assert ScreenPulseEngine._resolve_telegram_target("105") == ("window", "105")
    assert ScreenPulseEngine._resolve_telegram_target("#105") == ("window", "105")
    assert ScreenPulseEngine._resolve_telegram_target("T3 Code") == ("window", "T3 Code")
    assert ScreenPulseEngine._resolve_telegram_target("0,0,800,600") == ("region", "0,0,800,600")


async def test_engine_only_if_changed_and_stall_alert(tmp_path, monkeypatch):
    monkeypatch.setenv("SCREENPULSE_HOME", str(tmp_path))
    cfg = AppConfig()
    cfg.telegram.bot_token = "123:ABC"
    cfg.telegram.chat_id = "777888"
    save_config(cfg)

    sent_methods: list[tuple[str, str]] = []
    transport = _make_mock_transport(sent_methods)

    def fake_capture(*, target_type: str, target_value: str, output_path: Path) -> CaptureResult:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (320, 180), (12, 34, 56)).save(output_path, format="PNG")
        return CaptureResult(
            file_path=output_path,
            width=320,
            height=180,
            file_size_bytes=output_path.stat().st_size,
            resolved_target=f"{target_type}:{target_value}",
        )

    monkeypatch.setattr("screenpulse.engine.capture_screenshot", fake_capture)
    monkeypatch.setattr("screenpulse.engine.is_screen_locked", lambda: False)

    db = Database(tmp_path / "test.db")
    sched = db.create_schedule(
        name="logs-watch",
        trigger_type="interval",
        trigger_value="60",
        only_if_changed=True,
        stall_after_ticks=2,
        hd_mode=True,
    )
    engine = ScreenPulseEngine(
        db,
        telegram_factory=lambda c: TelegramClient(
            c.telegram.bot_token, c.telegram.chat_id, transport=transport
        ),
    )

    # First run: no prior capture -> sends HD PNG document
    r1 = await engine.capture_and_deliver(source="schedule", schedule=sched)
    assert r1.delivery_status == "sent"
    assert sent_methods[-1][1] == "sendDocument"

    # Second run: identical image -> skipped_unchanged, streak=1
    sched = db.get_schedule(sched.id)
    assert sched is not None
    r2 = await engine.capture_and_deliver(source="schedule", schedule=sched)
    assert r2.delivery_status == "skipped_unchanged"
    sched = db.get_schedule(sched.id)
    assert sched is not None and sched.unchanged_streak == 1 and sched.stall_notified is False

    # Third run: identical image -> streak=2 >= stall_after_ticks -> sends stall alert message!
    r3 = await engine.capture_and_deliver(source="schedule", schedule=sched)
    assert r3.delivery_status == "skipped_unchanged"
    sched = db.get_schedule(sched.id)
    assert sched is not None and sched.unchanged_streak == 2 and sched.stall_notified is True
    assert any(m == "sendMessage" for _, m in sent_methods)


async def test_telegram_interactive_keyboards_and_callbacks(tmp_path, monkeypatch):
    monkeypatch.setenv("SCREENPULSE_HOME", str(tmp_path))
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir()
    for i in range(15):
        (projects_dir / f"proj-{i:02d}").mkdir()

    cfg = AppConfig()
    cfg.telegram.bot_token = "123:ABC"
    cfg.telegram.chat_id = "777888"
    cfg.agent.projects_root = str(projects_dir)
    cfg.agent.default_cwd = str(projects_dir)
    save_config(cfg)

    calls: list[tuple[str, str]] = []
    transport = _make_mock_transport(calls)
    db = Database(tmp_path / "interactive.db")
    engine = ScreenPulseEngine(
        db,
        telegram_factory=lambda c: TelegramClient(
            c.telegram.bot_token, c.telegram.chat_id, transport=transport
        ),
    )
    poller = TelegramBotPoller(
        get_credentials=lambda: ("123:ABC", "777888", True),
        on_command=engine.handle_telegram_command,
        on_message=engine.handle_telegram_text,
        on_callback=engine.handle_telegram_callback,
    )
    client = TelegramClient("123:ABC", "777888", transport=transport)

    # /projects returns paginated inline keyboard (15 projects -> 2 pages)
    proj_reply = await engine.handle_telegram_command("/projects", [])
    assert proj_reply is not None and not isinstance(proj_reply, str)
    assert proj_reply.reply_markup is not None
    kb_rows = proj_reply.reply_markup["inline_keyboard"]
    all_callbacks = [btn["callback_data"] for row in kb_rows for btn in row]
    assert "proj:list:all:1" in all_callbacks
    assert "proj:pick:1" in all_callbacks
    assert all(len(cb.encode("utf-8")) <= 64 for cb in all_callbacks)

    # Unauthorized callback_query must be rejected
    unauth = await poller.handle_update(
        {
            "callback_query": {
                "id": "cb-bad",
                "data": "proj:pick:2",
                "message": {"message_id": 10, "chat": {"id": 999999}},
            }
        },
        allowed_chat_id="777888",
        client=client,
    )
    assert unauth is False

    # Authorized project button tap switches project and edits message in place
    ok = await poller.handle_update(
        {
            "callback_query": {
                "id": "cb-1",
                "data": "proj:pick:2",
                "message": {"message_id": 10, "chat": {"id": 777888}},
            }
        },
        allowed_chat_id="777888",
        client=client,
    )
    assert ok is True
    assert engine.agent.get_current_session().cwd == str((projects_dir / "proj-01").resolve())
    methods = [m for _, m in calls]
    assert "answerCallbackQuery" in methods
    assert "editMessageText" in methods

    # Authorized agent mode callbacks switch provider, permission, and continue_latest
    await poller.handle_update(
        {
            "callback_query": {
                "id": "cb-2",
                "data": "ag:prov:pi",
                "message": {"message_id": 11, "chat": {"id": 777888}},
            }
        },
        allowed_chat_id="777888",
        client=client,
    )
    assert engine.get_config().agent.provider == "pi"

    await poller.handle_update(
        {
            "callback_query": {
                "id": "cb-3",
                "data": "ag:perm:plan",
                "message": {"message_id": 11, "chat": {"id": 777888}},
            }
        },
        allowed_chat_id="777888",
        client=client,
    )
    assert engine.get_config().agent.permission_mode == "plan"

    await poller.handle_update(
        {
            "callback_query": {
                "id": "cb-4",
                "data": "ag:cont",
                "message": {"message_id": 11, "chat": {"id": 777888}},
            }
        },
        allowed_chat_id="777888",
        client=client,
    )
    assert engine.get_config().agent.continue_latest is True  # toggled from the new default (off)

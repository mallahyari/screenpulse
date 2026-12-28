from __future__ import annotations

import asyncio
import json
from urllib.parse import parse_qs

import httpx
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from screenpulse.cli import app as cli_app
from screenpulse.config import AppConfig, save_config
from screenpulse.db import Database
from screenpulse.engine import ScreenPulseEngine
from screenpulse.human import build_callback_data, parse_callback_data
from screenpulse.server import create_app
from screenpulse.telegram import TelegramBotPoller, TelegramClient

CHAT = "777"


class FakeTelegram:
    """Records Bot API calls; every sendMessage gets a fresh message_id."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, str]]] = []
        self._next_id = 500

    def handler(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        body = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        self.calls.append((method, body))
        if method == "sendMessage":
            self._next_id += 1
            return httpx.Response(200, json={"ok": True, "result": {"message_id": self._next_id}})
        return httpx.Response(200, json={"ok": True, "result": True})

    def client(self, *_: object) -> TelegramClient:
        return TelegramClient("123:TOKEN", CHAT, transport=httpx.MockTransport(self.handler))

    def sent(self, method: str) -> list[dict[str, str]]:
        return [b for m, b in self.calls if m == method]


def _setup(tmp_path, monkeypatch, *, agent_enabled: bool = False):
    monkeypatch.setenv("SCREENPULSE_HOME", str(tmp_path))
    cfg = AppConfig()
    cfg.telegram.bot_token = "123:TOKEN"
    cfg.telegram.chat_id = CHAT
    cfg.agent.enabled = agent_enabled
    save_config(cfg)
    tg = FakeTelegram()
    engine = ScreenPulseEngine(Database(tmp_path / "h.db"), telegram_factory=tg.client)
    poller = TelegramBotPoller(
        get_credentials=lambda: ("123:TOKEN", CHAT, True),
        on_command=engine.handle_telegram_command,
        on_message=engine.handle_telegram_text,
        on_callback=engine.handle_telegram_callback,
        on_reply=engine.handle_telegram_reply,
    )
    return engine, poller, tg


def _msg(text: str, *, reply_to: int | None = None, chat: str = CHAT) -> dict:
    m: dict = {"chat": {"id": int(chat)}, "text": text}
    if reply_to is not None:
        m["reply_to_message"] = {"message_id": reply_to}
    return {"message": m}


def _tap(data: str, *, chat: str = CHAT) -> dict:
    return {"callback_query": {"id": "cb1", "data": data, "message": {"message_id": 1, "chat": {"id": int(chat)}}}}


def test_callback_data_roundtrip_fits_telegram_limit():
    data = build_callback_data("hr_1234abcd", 7)
    assert len(data.encode()) <= 64
    assert parse_callback_data(data) == ("hr_1234abcd", 7)
    assert parse_callback_data("menu") is None
    assert parse_callback_data("hr:broken") is None


async def test_button_tap_answers_and_wakes_waiter(tmp_path, monkeypatch):
    engine, poller, tg = _setup(tmp_path, monkeypatch)
    client = tg.client()
    req = await engine.human.create(
        "Loss diverged. Roll back?", choices=["Roll back", "Keep going"], agent="claude", cwd="/x/qwen-run"
    )
    sent = tg.sent("sendMessage")[0]
    assert "[Claude Code · qwen-run]" in sent["text"]
    assert "Loss diverged. Roll back?" in sent["text"]
    keyboard = json.loads(sent["reply_markup"])["inline_keyboard"]
    assert [b["text"] for row in keyboard for b in row] == ["Roll back", "Keep going"]

    waiter = asyncio.create_task(engine.human.wait(req.id, timeout=5))
    await asyncio.sleep(0.05)
    assert not waiter.done()

    # A tap from another chat is ignored.
    assert await poller.handle_update(_tap(build_callback_data(req.id, 0), chat="999"), allowed_chat_id=CHAT, client=client) is False
    assert engine.human.get(req.id).is_pending

    assert await poller.handle_update(_tap(build_callback_data(req.id, 0)), allowed_chat_id=CHAT, client=client)
    done = await asyncio.wait_for(waiter, 2)
    assert (done.status, done.answer, done.choice_index, done.answered_via) == ("answered", "Roll back", 0, "telegram_button")

    edit = tg.sent("editMessageText")[-1]
    assert "✅ Answered: Roll back" in edit["text"]
    assert json.loads(edit["reply_markup"]) == {"inline_keyboard": []}

    # Tapping again is harmless: first answer wins.
    await poller.handle_update(_tap(build_callback_data(req.id, 1)), allowed_chat_id=CHAT, client=client)
    assert engine.human.get(req.id).answer == "Roll back"


async def test_reply_to_question_answers_it_and_plain_text_does_not(tmp_path, monkeypatch):
    engine, poller, tg = _setup(tmp_path, monkeypatch)
    client = tg.client()
    req = await engine.human.create("Which checkpoint should I eval?", agent="pi")
    qid = req.telegram_message_id
    assert qid is not None

    # Plain text that isn't a reply must not be taken as the answer.
    await poller.handle_update(_msg("ckpt-3500"), allowed_chat_id=CHAT, client=client)
    assert engine.human.get(req.id).is_pending

    # A reply to some other message falls through too.
    await poller.handle_update(_msg("ckpt-3500", reply_to=qid + 100), allowed_chat_id=CHAT, client=client)
    assert engine.human.get(req.id).is_pending

    await poller.handle_update(_msg("ckpt-3500", reply_to=qid), allowed_chat_id=CHAT, client=client)
    done = engine.human.get(req.id)
    assert (done.status, done.answer, done.answered_via) == ("answered", "ckpt-3500", "telegram_reply")
    assert any("Sent to Pi" in b["text"] for b in tg.sent("sendMessage"))


async def test_answer_command_and_pending(tmp_path, monkeypatch):
    engine, _poller, _tg = _setup(tmp_path, monkeypatch)
    assert "No agent is waiting" in (await engine.handle_telegram_command("/pending", [])).text

    a = await engine.human.create("Question A?")
    reply = await engine.handle_telegram_command("/answer", ["yes", "please"])
    assert "Sent to" in reply
    assert engine.human.get(a.id).answer == "yes please"

    b = await engine.human.create("Question B?")
    c = await engine.human.create("Question C?")
    pending = await engine.handle_telegram_command("/pending", [])
    assert b.id in pending.text and c.id in pending.text

    ambiguous = await engine.handle_telegram_command("/answer", ["no"])
    assert "2 questions are waiting" in ambiguous.text
    assert engine.human.get(b.id).is_pending

    await engine.handle_telegram_command("/answer", [c.id, "no"])
    assert engine.human.get(c.id).answer == "no"
    assert engine.human.get(b.id).is_pending


async def test_expiry_returns_default_and_edits_message(tmp_path, monkeypatch):
    engine, _poller, tg = _setup(tmp_path, monkeypatch)
    req = await engine.human.create(
        "Keep going?", choices=["Yes", "No"], expires_in_seconds=1, default_answer="Yes"
    )
    assert "Expires" in tg.sent("sendMessage")[0]["text"]
    done = await asyncio.wait_for(engine.human.wait(req.id, timeout=10), 5)
    assert (done.status, done.answer, done.choice_index, done.answered_via) == ("expired", "Yes", 0, "default")
    assert "Expired, default used: Yes" in tg.sent("editMessageText")[-1]["text"]


async def test_wait_times_out_while_pending(tmp_path, monkeypatch):
    engine, _poller, _tg = _setup(tmp_path, monkeypatch)
    req = await engine.human.create("Anyone there?")
    res = await engine.human.wait(req.id, timeout=0.2)
    assert res.status == "pending"


async def test_invalid_input_is_rejected(tmp_path, monkeypatch):
    engine, _poller, tg = _setup(tmp_path, monkeypatch)
    import pytest

    from screenpulse.human import HumanRequestError

    for kwargs in (
        {"choices": [str(i) for i in range(9)]},
        {"choices": ["same", "same"]},
        {"choices": ["x" * 61]},
        {"expires_in_seconds": 0},
    ):
        with pytest.raises(HumanRequestError):
            await engine.human.create("q?", **kwargs)
    with pytest.raises(HumanRequestError):
        await engine.human.create("   ")
    assert tg.sent("sendMessage") == []


def _api(tmp_path, monkeypatch):
    engine, _poller, tg = _setup(tmp_path, monkeypatch)
    app = create_app(db=engine.db, enable_background=False, enable_bot=False, telegram_factory=tg.client)
    return TestClient(app, base_url="http://127.0.0.1:7842"), tg


def test_http_api_roundtrip(tmp_path, monkeypatch):
    client, _tg = _api(tmp_path, monkeypatch)
    with client:
        r = client.post("/api/human/requests", json={"question": "Ship it?", "choices": ["Yes", "No"]})
        assert r.status_code == 200
        rid = r.json()["request"]["id"]

        w = client.get(f"/api/human/requests/{rid}/wait", params={"timeout": 0.1})
        assert w.json()["request"]["status"] == "pending"

        assert client.get("/api/human/requests", params={"status": "pending"}).json()["requests"][0]["id"] == rid

        a = client.post(f"/api/human/requests/{rid}/answer", json={"answer": "Yes"})
        assert a.json()["request"]["choice_index"] == 0
        assert client.post(f"/api/human/requests/{rid}/answer", json={"answer": "No"}).status_code == 409
        assert client.get(f"/api/human/requests/{rid}/wait", params={"timeout": 5}).json()["request"]["answer"] == "Yes"

        assert client.get("/api/human/requests/hr_nope").status_code == 404
        assert client.post("/api/human/requests", json={"question": "x", "choices": ["a", "a"]}).status_code == 400


def _route_cli_to(client: TestClient, monkeypatch, *, on_create=None):
    """Point the CLI's httpx.request at the in-process app instead of a real daemon."""

    def fake_request(method, url, **kwargs):
        kwargs.pop("timeout", None)
        path = url.split("7842", 1)[1]
        resp = client.request(method, path, **kwargs)
        if on_create and method == "POST" and path == "/api/human/requests":
            on_create(resp.json()["request"]["id"])
        return resp

    monkeypatch.setattr("screenpulse.cli.httpx.request", fake_request)


def test_cli_ask_human_gets_answer(tmp_path, monkeypatch):
    client, tg = _api(tmp_path, monkeypatch)
    with client:
        # Simulate the user tapping "Roll back" right after the question arrives.
        _route_cli_to(
            client,
            monkeypatch,
            on_create=lambda rid: client.post(f"/api/human/requests/{rid}/answer", json={"answer": "Roll back"}),
        )
        res = CliRunner().invoke(
            cli_app,
            ["ask-human", "Roll back?", "-c", "Roll back", "-c", "Keep going", "--agent", "Claude Code", "--json"],
        )
    assert res.exit_code == 0, res.output
    out = json.loads(res.output)
    assert (out["ok"], out["status"], out["answer"], out["choice_index"]) == (True, "answered", "Roll back", 0)
    assert "[Claude Code" in tg.sent("sendMessage")[0]["text"]


def test_cli_pending_then_wait(tmp_path, monkeypatch):
    client, _tg = _api(tmp_path, monkeypatch)
    with client:
        _route_cli_to(client, monkeypatch)
        runner = CliRunner()
        first = runner.invoke(cli_app, ["ask-human", "Still there?", "--timeout", "0", "--json"])
        assert first.exit_code == 3, first.output
        pending = json.loads(first.output)
        assert pending["status"] == "pending"

        client.post(f"/api/human/requests/{pending['id']}/answer", json={"answer": "yes"})
        second = runner.invoke(cli_app, ["human", "wait", pending["id"], "--timeout", "5s"])
        assert second.exit_code == 0, second.output
        assert second.output.strip() == "yes"


def test_cli_reports_daemon_down(tmp_path, monkeypatch):
    monkeypatch.setenv("SCREENPULSE_HOME", str(tmp_path))
    cfg = AppConfig()
    cfg.server.port = 1  # nothing listens here
    save_config(cfg)
    res = CliRunner().invoke(cli_app, ["ask-human", "hello?", "--json"])
    assert res.exit_code == 2
    assert "daemon is not running" in json.loads(res.output)["error"]

from __future__ import annotations

import json
import subprocess
import sys
from urllib.parse import parse_qs

import httpx
import pytest
from typer.testing import CliRunner

from screenpulse.cli import app as cli_app
from screenpulse.config import AppConfig, save_config
from screenpulse.db import Database
from screenpulse.engine import ScreenPulseEngine
from screenpulse.hook import handle_hook_event
from screenpulse.inbox import (
    compute_agent_id,
    hook_status,
    install_hook,
    register_agent_message,
    resolve_caller,
    uninstall_hook,
)
from screenpulse.telegram import TelegramBotPoller, TelegramClient

CHAT = "777"
SID = "11111111-2222-3333-4444-555555555555"
AGENT_ENV = ("SCREENPULSE_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "PI_SESSION_ID", "CODEX_THREAD_ID",
             "T3CODE_THREAD_ID", "SCREENPULSE_AGENT", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT",
             "PI_CODING_AGENT", "CODEX_SANDBOX", "CODEX_CI", "CURSOR_AGENT", "AIDER_MODEL")


class FakeTelegram:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, str]]] = []
        self._next_id = 900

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

    def sent(self) -> list[dict[str, str]]:
        return [b for m, b in self.calls if m == "sendMessage"]


@pytest.fixture
def env(tmp_path, monkeypatch):
    for key in AGENT_ENV:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SCREENPULSE_HOME", str(tmp_path))
    cfg = AppConfig()
    cfg.telegram.bot_token = "123:TOKEN"
    cfg.telegram.chat_id = CHAT
    cfg.agent.enabled = False
    save_config(cfg)
    tg = FakeTelegram()
    db = Database(tmp_path / "screenpulse.db")
    engine = ScreenPulseEngine(db, telegram_factory=tg.client)
    poller = TelegramBotPoller(
        get_credentials=lambda: ("123:TOKEN", CHAT, True),
        on_command=engine.handle_telegram_command,
        on_message=engine.handle_telegram_text,
        on_callback=engine.handle_telegram_callback,
        on_reply=engine.handle_telegram_reply,
    )
    return engine, poller, tg, db, monkeypatch, tmp_path


def _reply(text: str, to: int) -> dict:
    return {"message": {"chat": {"id": int(CHAT)}, "text": text, "reply_to_message": {"message_id": to}}}


def _claude_ident(cwd: str = "/work/qwen-run"):
    return resolve_caller(env={"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": SID}, cwd=cwd)


# ---------- identity ----------

def test_identity_matches_between_cli_and_hook():
    ident = _claude_ident()
    assert ident is not None and ident.label == "Claude Code" and ident.session_id == SID
    # The hook only knows session_id + cwd; it must compute the same id as the CLI.
    assert ident.id == compute_agent_id("Claude Code", SID, "/somewhere/else")
    assert resolve_caller(env={}, cwd="/x") is None
    pi = resolve_caller(env={"PI_CODING_AGENT": "1"}, cwd="/x")
    assert pi.label == "Pi" and pi.session_id is None and pi.id == compute_agent_id("Pi", None, "/x")


# ---------- hook ----------

def test_hook_registers_and_delivers_per_event(env):
    _engine, _poller, _tg, db, *_ = env
    ev = {"session_id": SID, "cwd": "/work/qwen-run"}
    assert handle_hook_event({**ev, "hook_event_name": "PostToolUse"}, db=db, env={}) is None
    agent_id = compute_agent_id("Claude Code", SID, None)
    agent = db.get_live_agent(agent_id)
    assert agent.has_hook and agent.last_event == "PostToolUse" and agent.cwd == "/work/qwen-run"

    db.enqueue_inbox(agent_id=agent_id, text="what's the current loss?", source="telegram_reply")
    out = handle_hook_event({**ev, "hook_event_name": "PostToolUse"}, db=db, env={})
    ctx = out["hookSpecificOutput"]
    assert ctx["hookEventName"] == "PostToolUse"
    assert "what's the current loss?" in ctx["additionalContext"]
    assert "screenpulse notify" in ctx["additionalContext"]
    assert handle_hook_event({**ev, "hook_event_name": "PostToolUse"}, db=db, env={}) is None  # consumed

    db.enqueue_inbox(agent_id=agent_id, text="also check GPU 2", source="telegram_reply")
    # Subagents don't consume the main agent's messages.
    assert handle_hook_event({**ev, "hook_event_name": "PostToolUse", "agent_id": "sub1"}, db=db, env={}) is None
    stop = handle_hook_event({**ev, "hook_event_name": "Stop", "stop_hook_active": False}, db=db, env={})
    assert stop["decision"] == "block" and "also check GPU 2" in stop["reason"]
    assert db.list_inbox(agent_id=agent_id, status="queued") == []

    db.enqueue_inbox(agent_id=agent_id, text="hi", source="cli")
    start = handle_hook_event({**ev, "hook_event_name": "SessionStart", "source": "resume"}, db=db, env={})
    assert start["hookSpecificOutput"]["hookEventName"] == "SessionStart"


def test_hook_process_end_to_end_and_never_fails(env, tmp_path):
    *_, db, _mp, home = env
    agent_id = compute_agent_id("Claude Code", SID, None)
    db.enqueue_inbox(agent_id=agent_id, text="status please", source="telegram_reply")
    run_env = {"SCREENPULSE_HOME": str(home), "PATH": "/usr/bin:/bin"}
    payload = json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": SID, "cwd": "/w", "prompt": "x"})
    res = subprocess.run([sys.executable, "-m", "screenpulse.hook"], input=payload, capture_output=True,
                         text=True, env=run_env, timeout=30)
    assert res.returncode == 0
    assert "status please" in json.loads(res.stdout)["hookSpecificOutput"]["additionalContext"]

    bad = subprocess.run([sys.executable, "-m", "screenpulse.hook"], input="not json", capture_output=True,
                         text=True, env=run_env, timeout=30)
    assert bad.returncode == 0 and bad.stdout == ""


# ---------- Telegram routing ----------

async def test_reply_to_agent_message_queues_in_its_inbox(env):
    engine, poller, tg, db, *_ = env
    ident = _claude_ident()
    res = await engine.send_notification("Epoch 3 done, loss 1.92", agent="Claude Code")
    register_agent_message(db, ident, res["telegram_message_id"])

    client = tg.client()
    assert await poller.handle_update(_reply("what LR are you using?", res["telegram_message_id"]),
                                      allowed_chat_id=CHAT, client=client)
    queued = db.list_inbox(agent_id=ident.id, status="queued")
    assert [m.text for m in queued] == ["what LR are you using?"]
    ack = tg.sent()[-1]["text"]
    assert "Sent to Claude Code · qwen-run" in ack
    assert "doesn't have the ScreenPulse hook" in ack  # never reported from a hook yet

    # Once the hook has reported, the ack says it will see it after its current step.
    handle_hook_event({"hook_event_name": "PostToolUse", "session_id": SID, "cwd": "/work/qwen-run"}, db=db, env={})
    await poller.handle_update(_reply("and batch size?", res["telegram_message_id"]),
                               allowed_chat_id=CHAT, client=client)
    assert "after its current step" in tg.sent()[-1]["text"]


async def test_reply_to_unknown_message_falls_through(env):
    engine, poller, tg, db, *_ = env
    assert await engine.handle_telegram_reply(424242, "hello") is None


async def test_ask_human_reply_answers_then_later_replies_go_to_inbox(env):
    engine, poller, tg, db, *_ = env
    ident = _claude_ident()
    req = await engine.human.create("Roll back?", agent="Claude Code", cwd=ident.cwd)
    register_agent_message(db, ident, req.telegram_message_id)
    client = tg.client()

    await poller.handle_update(_reply("yes", req.telegram_message_id), allowed_chat_id=CHAT, client=client)
    assert engine.human.get(req.id).answer == "yes"
    assert db.list_inbox(agent_id=ident.id) == []

    await poller.handle_update(_reply("actually, keep ckpt-3000 too", req.telegram_message_id),
                               allowed_chat_id=CHAT, client=client)
    assert [m.text for m in db.list_inbox(agent_id=ident.id)] == ["actually, keep ckpt-3000 too"]


def _hooked_agent(db, sid=SID, cwd="/work/qwen-run"):
    handle_hook_event({"hook_event_name": "PostToolUse", "session_id": sid, "cwd": cwd}, db=db, env={})
    return compute_agent_id("Claude Code", sid, None)


def _plain(text: str) -> dict:
    return {"message": {"chat": {"id": int(CHAT)}, "text": text}}


def _cb(data: str) -> dict:
    return {"callback_query": {"id": "c", "data": data, "message": {"message_id": 1, "chat": {"id": int(CHAT)}}}}


def _kb(body: dict) -> list[tuple[str, str]]:
    return [(b["text"], b["callback_data"]) for row in json.loads(body["reply_markup"])["inline_keyboard"] for b in row]


async def test_to_command_sets_sticky_target(env):
    engine, poller, tg, db, *_ = env
    agent_id = _hooked_agent(db)

    picker = await engine.handle_telegram_command("/to", [])
    buttons = [b for row in picker.reply_markup["inline_keyboard"] for b in row]
    assert buttons[0]["text"] == "🟢 Claude Code · qwen-run"
    assert buttons[0]["callback_data"] == f"to:{agent_id}"

    client = tg.client()
    await poller.handle_update(_cb(f"to:{agent_id}"), allowed_chat_id=CHAT, client=client)
    assert "Now talking to Claude Code · qwen-run" in tg.calls[-1][1]["text"]

    # No Reply needed: plain messages now go straight to that agent.
    await poller.handle_update(_plain("pause after this epoch"), allowed_chat_id=CHAT, client=client)
    assert [m.text for m in db.list_inbox(agent_id=agent_id, status="queued")] == ["pause after this epoch"]
    ack = tg.sent()[-1]
    assert "Sent to Claude Code · qwen-run" in ack["text"]
    assert _kb(ack) == [("🔀 Switch", "to:switch")]


async def test_plain_text_with_running_agent_asks_then_remembers(env):
    engine, poller, tg, db, monkeypatch, _home = env
    agent_id = _hooked_agent(db)
    client = tg.client()

    await poller.handle_update(_plain("hey my friend"), allowed_chat_id=CHAT, client=client)
    prompt = tg.sent()[-1]
    assert "Which agent is this message for?" in prompt["text"]
    buttons = _kb(prompt)
    assert buttons[0][0] == "📬 Claude Code · qwen-run (working)"
    assert db.list_inbox(agent_id=agent_id) == []  # nothing routed before the pick

    await poller.handle_update(_cb(buttons[0][1]), allowed_chat_id=CHAT, client=client)
    assert [m.text for m in db.list_inbox(agent_id=agent_id)] == ["hey my friend"]
    assert "Your next messages go here too" in tg.calls[-1][1]["text"]

    await poller.handle_update(_plain("what are you working on?"), allowed_chat_id=CHAT, client=client)
    assert [m.text for m in db.list_inbox(agent_id=agent_id)][0] == "what are you working on?"

    # After 30 minutes of silence it asks again.
    target, _ts = engine._sticky_target
    engine._sticky_target = (target, _ts - engine.STICKY_TTL_SECONDS - 1)
    await poller.handle_update(_plain("still there?"), allowed_chat_id=CHAT, client=client)
    assert "Which agent is this message for?" in tg.sent()[-1]["text"]


async def test_choosing_headless_agent_is_sticky_and_switch_shows_picker(env):
    engine, poller, tg, db, monkeypatch, _home = env
    cfg = engine.get_config()
    cfg.agent.enabled = True
    save_config(cfg)
    forwarded: list[str] = []
    monkeypatch.setattr(engine.agent, "start_background_turn", lambda p, **k: forwarded.append(p))
    agent_id = _hooked_agent(db)
    client = tg.client()

    await poller.handle_update(_plain("summarize the README"), allowed_chat_id=CHAT, client=client)
    bridge_btn = _kb(tg.sent()[-1])[-1]
    assert bridge_btn[0].startswith("🤖 New headless agent")
    await poller.handle_update(_cb(bridge_btn[1]), allowed_chat_id=CHAT, client=client)
    await poller.handle_update(_plain("and the tests"), allowed_chat_id=CHAT, client=client)
    assert forwarded == ["summarize the README", "and the tests"]
    assert db.list_inbox(agent_id=agent_id) == []

    await poller.handle_update(_cb("to:switch"), allowed_chat_id=CHAT, client=client)
    picker = _kb(tg.calls[-1][1])
    assert picker[0] == ("🟢 Claude Code · qwen-run", f"to:{agent_id}")
    assert picker[-1][0].startswith("✅ 🤖 New headless agent")


async def test_reply_to_agent_message_makes_it_sticky(env):
    engine, poller, tg, db, *_ = env
    ident = _claude_ident()
    res = await engine.send_notification("done", agent="Claude Code")
    register_agent_message(db, ident, res["telegram_message_id"])
    client = tg.client()
    await poller.handle_update(_reply("nice", res["telegram_message_id"]), allowed_chat_id=CHAT, client=client)
    await poller.handle_update(_plain("next: run eval"), allowed_chat_id=CHAT, client=client)
    assert [m.text for m in db.list_inbox(agent_id=ident.id)] == ["next: run eval", "nice"]


def test_hook_ignores_headless_and_bridge_sessions(env):
    *_, db, _mp, _home = env
    ev = {"hook_event_name": "PostToolUse", "session_id": "headless-1", "cwd": "/p"}
    assert handle_hook_event(ev, db=db, env={"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}) is None
    assert handle_hook_event(ev, db=db, env={"CLAUDE_CODE_ENTRYPOINT": "cli", "SCREENPULSE_BRIDGE": "1"}) is None
    assert db.list_live_agents() == []
    handle_hook_event(ev, db=db, env={"CLAUDE_CODE_ENTRYPOINT": "cli"})
    assert len(db.list_live_agents()) == 1


async def test_to_with_no_agents(env):
    engine, *_ = env
    assert "No running agents" in (await engine.handle_telegram_command("/agents", [])).text


# ---------- CLI ----------

def test_cli_inbox_claims_and_peek(env):
    _engine, _poller, _tg, db, monkeypatch, _home = env
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SID)
    agent_id = compute_agent_id("Claude Code", SID, None)
    db.enqueue_inbox(agent_id=agent_id, text="how far along?", source="telegram_reply")
    runner = CliRunner()

    peek = json.loads(runner.invoke(cli_app, ["inbox", "--peek", "--json"]).output)
    assert [m["text"] for m in peek["messages"]] == ["how far along?"]

    got = runner.invoke(cli_app, ["inbox"])
    assert got.exit_code == 0 and "how far along?" in got.output
    assert runner.invoke(cli_app, ["inbox"]).output.strip() == "No new messages."

    agents = json.loads(runner.invoke(cli_app, ["agents", "--json"]).output)["agents"]
    assert agents[0]["id"] == agent_id and agents[0]["queued"] == 0


def test_cli_inbox_without_identity(env):
    res = CliRunner().invoke(cli_app, ["inbox", "--json"])
    assert res.exit_code == 2


def test_cli_notify_registers_and_threads_reply(env):
    _engine, _poller, tg, db, monkeypatch, _home = env
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SID)
    monkeypatch.setattr("screenpulse.engine.TelegramClient", lambda token, chat: tg.client())
    res = CliRunner().invoke(cli_app, ["notify", "LR is 2e-5", "--reply-to", "555", "--json"])
    assert res.exit_code == 0, res.output
    body = tg.sent()[-1]
    assert body["text"].startswith("[Claude Code] LR is 2e-5")
    assert json.loads(body["reply_parameters"])["message_id"] == 555
    msg_id = json.loads(res.output)["telegram_message_id"]
    assert db.get_outbound_agent_id(msg_id) == compute_agent_id("Claude Code", SID, None)


# ---------- hook install ----------

def test_hook_install_is_idempotent_and_keeps_other_hooks(tmp_path):
    path = tmp_path / "settings.json"
    other = {"type": "command", "command": "memsearch hook"}
    path.write_text(json.dumps({
        "model": "opus",
        "hooks": {"PostToolUse": [{"matcher": "Write", "hooks": [other]}], "Stop": [{"hooks": [other]}]},
    }))
    install_hook(path, python="/venv/bin/python")
    install_hook(path, python="/new/venv/bin/python")  # re-install replaces, doesn't duplicate
    data = json.loads(path.read_text())
    assert data["model"] == "opus"
    post = data["hooks"]["PostToolUse"]
    assert post[0] == {"matcher": "Write", "hooks": [other]}
    ours = [h for g in post for h in g["hooks"] if "screenpulse.hook" in h["command"]]
    assert len(ours) == 1 and ours[0]["command"] == "/new/venv/bin/python -m screenpulse.hook"
    assert {"matcher": "*"}.items() <= post[-1].items()
    assert hook_status(path)["complete"] is True
    assert (tmp_path / "settings.json.screenpulse-backup").exists()

    removed = uninstall_hook(path)
    assert removed["removed"] == 4
    data = json.loads(path.read_text())
    assert data["hooks"] == {"PostToolUse": [{"matcher": "Write", "hooks": [other]}], "Stop": [{"hooks": [other]}]}
    assert hook_status(path)["installed_events"] == []


def test_hook_install_creates_missing_settings(tmp_path):
    path = tmp_path / "new" / "settings.json"
    install_hook(path, python="/py")
    assert hook_status(path)["complete"] is True


# ---------- answering idle agents from a fork ----------

def _idle_agent(db, sid=SID):
    handle_hook_event({"hook_event_name": "Stop", "session_id": sid, "cwd": "/work/qwen-run"}, db=db, env={})
    return compute_agent_id("Claude Code", sid, None)


def _enable_bridge(engine):
    cfg = engine.get_config()
    cfg.agent.enabled = True
    save_config(cfg)


async def test_fork_button_only_for_idle_claude_sessions(env):
    engine, *_rest = env
    db = engine.db
    _enable_bridge(engine)
    working = _hooked_agent(db, sid="working-1")
    idle = _idle_agent(db)

    ack = engine._queue_to_agent_id(idle, "merge it", source="telegram_text")
    assert "idle right now" in ack.text
    assert ack.reply_markup["inline_keyboard"][0][0]["callback_data"].startswith("fork:")

    ack = engine._queue_to_agent_id(working, "hi", source="telegram_text")
    assert [b["text"] for row in ack.reply_markup["inline_keyboard"] for b in row] == ["🔀 Switch"]

    cfg = engine.get_config()
    cfg.agent.enabled = False  # forks run through the agent bridge, so they respect its switch
    save_config(cfg)
    ack = engine._queue_to_agent_id(idle, "x", source="telegram_text")
    assert all(not b["callback_data"].startswith("fork:") for row in ack.reply_markup["inline_keyboard"] for b in row)


async def test_fork_answers_and_tells_live_session(env):
    engine, poller, tg, db, monkeypatch, _home = env
    _enable_bridge(engine)
    agent_id = _idle_agent(db)
    calls = []

    async def fake_fork(*, session_id, cwd, prompt):
        calls.append((session_id, cwd, prompt))
        return "ok", "Merged PR #3 into main."

    monkeypatch.setattr(engine.agent, "run_fork", fake_fork)
    client = tg.client()
    engine._set_sticky(agent_id)
    await poller.handle_update(_plain("yes merge and push"), allowed_chat_id=CHAT, client=client)
    fork_cb = _kb(tg.sent()[-1])[0][1]

    await poller.handle_update(_cb(fork_cb), allowed_chat_id=CHAT, client=client)
    await engine._fork_task

    assert calls[0][0] == SID and calls[0][1] == "/work/qwen-run"
    assert "yes merge and push" in calls[0][2] and "forked copy" in calls[0][2]
    assert "⚡ [Claude Code · qwen-run · copy]" in tg.sent()[-1]["text"]
    assert "Merged PR #3 into main." in tg.sent()[-1]["text"]

    # The live session must not get the instruction again, only an FYI.
    out = handle_hook_event({"hook_event_name": "UserPromptSubmit", "session_id": SID, "cwd": "/work/qwen-run"}, db=db, env={})
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert "no action needed" in ctx and "Don't redo it" in ctx
    assert "Act on it now" not in ctx

    # Tapping the button again does nothing.
    reply = await engine.handle_telegram_callback(fork_cb)
    assert reply.toast == "The live session already picked it up"


async def test_fork_failure_puts_message_back(env):
    engine, poller, tg, db, monkeypatch, _home = env
    _enable_bridge(engine)
    agent_id = _idle_agent(db)

    async def failing_fork(**_kwargs):
        return "timeout", "⏱ timed out"

    monkeypatch.setattr(engine.agent, "run_fork", failing_fork)
    ack = engine._queue_to_agent_id(agent_id, "run the eval", source="telegram_text")
    await engine.handle_telegram_callback(ack.reply_markup["inline_keyboard"][0][0]["callback_data"])
    await engine._fork_task
    assert [m.text for m in db.list_inbox(agent_id=agent_id, status="queued")] == ["run the eval"]
    assert "couldn't answer (timeout)" in tg.sent()[-1]["text"]


async def test_fork_refused_once_live_session_has_it(env):
    engine, _poller, _tg, db, *_ = env
    _enable_bridge(engine)
    agent_id = _idle_agent(db)
    ack = engine._queue_to_agent_id(agent_id, "status?", source="telegram_text")
    fork_cb = ack.reply_markup["inline_keyboard"][0][0]["callback_data"]
    handle_hook_event({"hook_event_name": "UserPromptSubmit", "session_id": SID, "cwd": "/w"}, db=db, env={})
    reply = await engine.handle_telegram_callback(fork_cb)
    assert reply.toast == "The live session already picked it up"
    assert engine._fork_task is None


async def test_run_fork_builds_resume_fork_command(env, tmp_path):
    engine, _poller, _tg, _db, monkeypatch, _home = env
    seen = {}

    async def fake_execute(cmd, *, cwd, provider, binary, timeout):
        seen.update(cmd=cmd, cwd=cwd)
        return "ok", json.dumps({"result": "Loss is 1.84", "session_id": "new-fork-id"}), "", 0

    monkeypatch.setattr("screenpulse.agent.resolve_agent_binary", lambda *a: "/bin/claude")
    monkeypatch.setattr(engine.agent, "_execute", fake_execute)
    status, reply = await engine.agent.run_fork(session_id=SID, cwd=str(tmp_path), prompt="-- status?")
    assert (status, reply) == ("ok", "Loss is 1.84")
    cmd = seen["cmd"]
    assert cmd[cmd.index("--resume") + 1] == SID and "--fork-session" in cmd
    assert cmd[-2:] == ["--", "-- status?"]
    assert seen["cwd"] == str(tmp_path)

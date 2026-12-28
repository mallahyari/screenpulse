from __future__ import annotations

import asyncio
import json
import stat
import sys
from pathlib import Path

import httpx
import pytest

from screenpulse.agent import (
    AgentBridge,
    AgentError,
    build_agent_command,
    detect_caller_agent,
    format_agent_label,
    parse_claude_json_output,
    resolve_project_dir,
    tag_message_with_agent,
)
from screenpulse.config import AppConfig, save_config
from screenpulse.db import Database
from screenpulse.engine import ScreenPulseEngine
from screenpulse.server import create_app
from screenpulse.telegram import TelegramBotPoller, TelegramClient, split_telegram_message


def test_build_agent_command_claude_and_pi():
    c1 = build_agent_command(
        provider="claude",
        binary="/opt/homebrew/bin/claude",
        prompt="check logs",
        session_id="",
        permission_mode="auto",
        model="sonnet",
    )
    assert c1[:4] == ["/opt/homebrew/bin/claude", "-p", "--output-format", "json"]
    assert "--permission-mode" in c1 and "auto" in c1
    assert "--permission-prompts" in c1 and "none" in c1
    assert "--model" in c1 and "sonnet" in c1
    assert "--resume" not in c1
    assert c1[-2:] == ["--", "check logs"]

    c2 = build_agent_command(
        provider="claude",
        binary="/opt/homebrew/bin/claude",
        prompt="follow up",
        session_id="sess-uuid-123",
        permission_mode="plan",
    )
    assert "--resume" in c2 and "sess-uuid-123" in c2

    c3 = build_agent_command(
        provider="claude",
        binary="/opt/homebrew/bin/claude",
        prompt="continue terminal",
        continue_latest=True,
        permission_mode="auto",
    )
    assert "--continue" in c3 and "--resume" not in c3

    p1 = build_agent_command(
        provider="pi",
        binary="/usr/local/bin/pi",
        prompt="read readme",
        session_id="pi-sess-1",
        permission_mode="plan",
    )
    assert p1[:4] == ["/usr/local/bin/pi", "-p", "--session-id", "pi-sess-1"]
    assert "--tools" in p1 and "read" in p1
    assert p1[-2:] == ["--", "read readme"]

    p2 = build_agent_command(
        provider="pi",
        binary="/usr/local/bin/pi",
        prompt="continue pi",
        continue_latest=True,
    )
    assert "--continue" in p2 and "--session-id" not in p2


def test_parse_claude_json_output_and_chunking():
    raw = json.dumps(
        {
            "result": "All GPUs healthy.",
            "session_id": "abc-123",
            "total_cost_usd": 0.042,
            "is_error": False,
        }
    )
    reply, sid, cost, is_err = parse_claude_json_output(raw, "", 0)
    assert reply == "All GPUs healthy."
    assert sid == "abc-123"
    assert cost == pytest.approx(0.042)
    assert is_err is False

    # Plain-text fallback
    r2, s2, c2, e2 = parse_claude_json_output("plain output", "", 1)
    assert r2 == "plain output"
    assert s2 is None and c2 is None and e2 is True

    # Telegram message chunking
    long_text = ("Line of log output\n" * 400).strip()
    chunks = split_telegram_message(long_text, max_len=1000)
    assert len(chunks) > 4
    assert all(len(ch) <= 1000 for ch in chunks)


def test_resolve_project_dir(tmp_path):
    proj_a = tmp_path / "Qwen3-TTS"
    proj_b = tmp_path / "screenpulse"
    proj_c = tmp_path / "persian-asr"
    proj_a.mkdir()
    proj_b.mkdir()
    proj_c.mkdir()

    assert resolve_project_dir("Qwen3-TTS", projects_root=str(tmp_path)) == proj_a.resolve()
    assert resolve_project_dir("qwen3-tts", projects_root=str(tmp_path)) == proj_a.resolve()
    assert resolve_project_dir(str(proj_a), projects_root=str(tmp_path)) == proj_a.resolve()
    # Numeric index (sorted: 1=persian-asr, 2=Qwen3-TTS, 3=screenpulse)
    assert resolve_project_dir("2", projects_root=str(tmp_path)) == proj_a.resolve()
    assert resolve_project_dir("3", projects_root=str(tmp_path)) == proj_b.resolve()
    # Unambiguous substring match
    assert resolve_project_dir("pulse", projects_root=str(tmp_path)) == proj_b.resolve()
    # Ambiguous substring match lists candidates
    with pytest.raises(AgentError, match="Multiple projects match"):
        resolve_project_dir("s", projects_root=str(tmp_path))
    with pytest.raises(AgentError):
        resolve_project_dir("does-not-exist", projects_root=str(tmp_path))


def _write_fake_claude(path: Path) -> Path:
    script = f"""#!{sys.executable}
import json, sys, time

args = sys.argv[1:]
resume_id = None
if "--resume" in args:
    resume_id = args[args.index("--resume") + 1]
cont = "--continue" in args
prompt = args[-1]

if prompt == "SLEEP_FOREVER":
    time.sleep(30)

sid = resume_id or "fake-session-uuid-999"
reply = f"echo:{{prompt}}|cont={{cont}}|resumed={{bool(resume_id)}}"
print(json.dumps({{"result": reply, "session_id": sid, "total_cost_usd": 0.01, "is_error": False}}))
"""
    path.write_text(script, encoding="utf-8")
    path.chmod(stat.S_IRWXU)
    return path


async def test_agent_bridge_session_resume_reset_and_cancel(tmp_path, monkeypatch):
    monkeypatch.setenv("SCREENPULSE_HOME", str(tmp_path))
    proj_dir = tmp_path / "projects" / "demo-app"
    proj_dir.mkdir(parents=True)
    fake_bin = _write_fake_claude(tmp_path / "fake_claude.py")

    cfg = AppConfig()
    cfg.agent.enabled = True
    cfg.agent.provider = "claude"
    cfg.agent.binary = str(fake_bin)
    cfg.agent.projects_root = str(tmp_path / "projects")
    cfg.agent.default_cwd = str(proj_dir)
    cfg.agent.continue_latest = True
    save_config(cfg)

    db = Database(tmp_path / "agent.db")
    bridge = AgentBridge(db)

    # Default mode: continues latest terminal session via --continue
    r1 = await bridge.run_turn("hello terminal", source="telegram")
    assert r1.ok is True
    assert r1.reply == "echo:hello terminal|cont=True|resumed=False"
    assert r1.session_id == "fake-session-uuid-999"
    assert r1.session_record.turn_count == 1

    # /new reset -> next turn starts fresh WITHOUT --continue
    bridge.reset_session()
    r2 = await bridge.run_turn("brand new", source="dashboard")
    assert r2.reply == "echo:brand new|cont=False|resumed=False"

    # Subsequent turn resumes continuing latest via --continue
    r3 = await bridge.run_turn("follow up", source="telegram")
    assert r3.reply == "echo:follow up|cont=True|resumed=False"

    # Isolated mode (continue_latest=False) uses --resume <session_id>
    cfg.agent.continue_latest = False
    save_config(cfg)
    r4 = await bridge.run_turn("isolated follow up", source="telegram")
    assert r4.reply == "echo:isolated follow up|cont=False|resumed=True"

    # Cancel a slow turn cleanly
    slow_task = asyncio.create_task(bridge.run_turn("SLEEP_FOREVER", source="telegram"))
    await asyncio.sleep(0.25)
    assert bridge.is_running is True
    assert await bridge.cancel() is True
    res_cancelled = await slow_task
    assert res_cancelled.status == "cancelled"
    assert bridge.is_running is False


async def test_telegram_plain_text_and_agent_api(tmp_path, monkeypatch):
    monkeypatch.setenv("SCREENPULSE_HOME", str(tmp_path))
    proj_dir = tmp_path / "projects" / "cloud-job"
    proj_dir.mkdir(parents=True)
    fake_bin = _write_fake_claude(tmp_path / "fake_claude.py")

    cfg = AppConfig()
    cfg.telegram.bot_token = "123:TOKEN"
    cfg.telegram.chat_id = "777"
    cfg.agent.enabled = True
    cfg.agent.plain_text_to_agent = True
    cfg.agent.binary = str(fake_bin)
    cfg.agent.projects_root = str(tmp_path / "projects")
    cfg.agent.default_cwd = str(tmp_path / "projects")
    save_config(cfg)

    sent_texts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        method = request.url.path.split("/")[-1]
        if method == "sendMessage":
            body = request.content.decode("utf-8", errors="ignore")
            sent_texts.append(body)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 55}})

    transport = httpx.MockTransport(handler)
    db = Database(tmp_path / "tg_agent.db")
    engine = ScreenPulseEngine(
        db,
        telegram_factory=lambda c: TelegramClient(
            c.telegram.bot_token, c.telegram.chat_id, transport=transport
        ),
    )
    poller = TelegramBotPoller(
        get_credentials=lambda: ("123:TOKEN", "777", True),
        on_command=engine.handle_telegram_command,
        on_message=engine.handle_telegram_text,
    )
    client = TelegramClient("123:TOKEN", "777", transport=transport)

    # Unauthorized plain text must be ignored
    assert (
        await poller.handle_update(
            {"message": {"chat": {"id": 999}, "text": "delete everything"}},
            allowed_chat_id="777",
            client=client,
        )
        is False
    )

    # Authorized /project cloud-job switches directory
    await poller.handle_update(
        {"message": {"chat": {"id": 777}, "text": "/project cloud-job"}},
        allowed_chat_id="777",
        client=client,
    )
    assert engine.agent.get_current_session().cwd == str(proj_dir.resolve())

    # Authorized plain text triggers background agent turn and replies via Telegram
    await poller.handle_update(
        {"message": {"chat": {"id": 777}, "text": "check status"}},
        allowed_chat_id="777",
        client=client,
    )
    if engine.agent._active_task:
        await engine.agent._active_task

    msgs = db.list_agent_messages()
    assert len(msgs) == 1
    assert msgs[0].prompt == "check status"
    assert msgs[0].reply == "echo:check status|cont=False|resumed=False"  # continue_latest is off by default
    assert any("check+status" in t or "check%20status" in t for t in sent_texts)

    # FastAPI agent endpoints
    fastapi_app = create_app(db=db, enable_background=False, enable_bot=False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fastapi_app), base_url="http://127.0.0.1:7842"
    ) as http:
        st = await http.get("/api/agent/status")
        assert st.status_code == 200
        assert st.json()["session"]["cwd"] == str(proj_dir.resolve())

        projs = await http.get("/api/agent/projects")
        assert projs.status_code == 200
        assert any(p["name"] == "cloud-job" for p in projs.json()["projects"])

        hist = await http.get("/api/agent/history")
        assert hist.status_code == 200
        assert len(hist.json()["messages"]) == 1


def test_agent_detection_and_message_tagging():
    assert format_agent_label("claude") == "Claude Code"
    assert format_agent_label("claude-code") == "Claude Code"
    assert format_agent_label("pi") == "Pi"
    assert format_agent_label("codex") == "Codex"
    assert format_agent_label("MyBot") == "MyBot"

    assert detect_caller_agent(explicit="claude", env={}) == "Claude Code"
    assert detect_caller_agent(env={"SCREENPULSE_AGENT": "codex"}) == "Codex"
    # Pi takes precedence over inherited CLAUDE_AGENT_SDK_VERSION
    assert (
        detect_caller_agent(
            env={"PI_CODING_AGENT": "1", "CLAUDE_AGENT_SDK_VERSION": "0.1"}
        )
        == "Pi"
    )
    assert detect_caller_agent(env={"CLAUDECODE": "1"}) == "Claude Code"
    assert detect_caller_agent(env={"CODEX_THREAD_ID": "t-1"}) == "Codex"
    assert detect_caller_agent(env={"CURSOR_AGENT": "1"}) == "Cursor"
    assert detect_caller_agent(env={"T3CODE_THREAD_ID": "th-1"}) == "T3 Code"
    assert detect_caller_agent(env={}) is None

    assert tag_message_with_agent("Epoch 5 done", "claude") == "[Claude Code] Epoch 5 done"
    assert tag_message_with_agent("[Claude Code] Epoch 5 done", "claude") == "[Claude Code] Epoch 5 done"
    assert tag_message_with_agent("Epoch 5 done", None) == "Epoch 5 done"

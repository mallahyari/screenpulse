from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from PIL import Image
from typer.testing import CliRunner

from screenpulse.capture import CaptureResult
from screenpulse.cli import app as cli_app
from screenpulse.config import AppConfig, save_config
from screenpulse.db import Database
from screenpulse.engine import ScreenPulseEngine
from screenpulse.scheduler import ScheduleRunner
from screenpulse.server import create_app
from screenpulse.telegram import TelegramClient


def _mock_transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        method = request.url.path.split("/")[-1]
        if method == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {"username": "testbot"}})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 101}})

    return httpx.MockTransport(handler)


def _fake_capture(*, target_type: str, target_value: str, output_path: Path) -> CaptureResult:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (400, 200), (40, 80, 120)).save(output_path, format="PNG")
    return CaptureResult(
        file_path=output_path,
        width=400,
        height=200,
        file_size_bytes=output_path.stat().st_size,
        resolved_target=f"{target_type}:{target_value}",
    )


async def test_scheduler_due_pause_and_expiry(tmp_path, monkeypatch):
    monkeypatch.setenv("SCREENPULSE_HOME", str(tmp_path))
    monkeypatch.setattr("screenpulse.engine.capture_screenshot", _fake_capture)
    monkeypatch.setattr("screenpulse.engine.is_screen_locked", lambda: False)

    cfg = AppConfig()
    cfg.telegram.bot_token = "123:ABC"
    cfg.telegram.chat_id = "777"
    save_config(cfg)

    db = Database(tmp_path / "sched.db")
    engine = ScreenPulseEngine(
        db,
        telegram_factory=lambda c: TelegramClient(
            c.telegram.bot_token, c.telegram.chat_id, transport=_mock_transport()
        ),
    )
    runner = ScheduleRunner(engine)

    sched = db.create_schedule(
        name="run-1",
        trigger_type="interval",
        trigger_value="60",
    )

    # Not due immediately at creation
    now = datetime.now(timezone.utc)
    assert await runner.tick(now=now) == []

    # Due 65 seconds later
    executed = await runner.tick(now=now + timedelta(seconds=65))
    assert executed == [sched.id]

    # Auto-expiry disables schedule
    exp_sched = db.create_schedule(
        name="expiring-run",
        trigger_type="interval",
        trigger_value="60",
        expires_at=(now + timedelta(seconds=30)).isoformat(),
    )
    await runner.tick(now=now + timedelta(seconds=120))
    reloaded = db.get_schedule(exp_sched.id)
    assert reloaded is not None
    assert reloaded.enabled is False
    assert reloaded.last_status == "expired"


async def test_fastapi_dashboard_and_rest_api(tmp_path, monkeypatch):
    monkeypatch.setenv("SCREENPULSE_HOME", str(tmp_path))
    monkeypatch.setattr("screenpulse.engine.capture_screenshot", _fake_capture)
    monkeypatch.setattr("screenpulse.engine.is_screen_locked", lambda: False)

    db = Database(tmp_path / "api.db")
    fastapi_app = create_app(
        db=db,
        enable_background=False,
        enable_bot=False,
        telegram_factory=lambda c: TelegramClient(
            c.telegram.bot_token, c.telegram.chat_id, transport=_mock_transport()
        ),
    )

    transport = httpx.ASGITransport(app=fastapi_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:7842") as client:
        # Dashboard HTML served
        home = await client.get("/")
        assert home.status_code == 200
        assert "ScreenPulse" in home.text

        # Status endpoint
        st = await client.get("/api/status")
        assert st.status_code == 200
        assert st.json()["schedules_total"] == 0

        # Update settings
        put_set = await client.put(
            "/api/settings",
            json={"telegram_bot_token": "111:SECRET", "telegram_chat_id": "555"},
        )
        assert put_set.status_code == 200
        assert put_set.json()["settings"]["telegram"]["has_bot_token"] is True
        assert put_set.json()["settings"]["telegram"]["bot_token"] == ""

        # Create schedule
        created = await client.post(
            "/api/schedules",
            json={
                "name": "train-logs",
                "trigger_type": "interval",
                "trigger_value": "15m",
                "target_type": "display",
                "target_value": "1",
                "hd_mode": True,
                "until": "4h",
            },
        )
        assert created.status_code == 200
        sched_id = created.json()["schedule"]["id"]

        # Snap endpoint
        snap = await client.post(
            "/api/snap",
            json={"target_type": "display", "target_value": "1", "hd_mode": True, "caption": "Check"},
        )
        assert snap.status_code == 200
        assert snap.json()["ok"] is True
        cap_id = snap.json()["capture"]["id"]

        # Fetch capture image
        img_resp = await client.get(f"/api/captures/{cap_id}/image")
        assert img_resp.status_code == 200
        assert img_resp.headers["content-type"] == "image/png"

        # Delete schedule
        deleted = await client.delete(f"/api/schedules/{sched_id}")
        assert deleted.status_code == 200


def test_cli_json_contracts(tmp_path, monkeypatch):
    monkeypatch.setenv("SCREENPULSE_HOME", str(tmp_path))
    monkeypatch.setattr("screenpulse.engine.capture_screenshot", _fake_capture)
    monkeypatch.setattr("screenpulse.engine.is_screen_locked", lambda: False)

    runner = CliRunner()

    # Add schedule via CLI
    r_add = runner.invoke(
        cli_app,
        [
            "schedule",
            "add",
            "--name",
            "agent-watch",
            "--every",
            "10m",
            "--region",
            "0,0,800,600",
            "--hd",
            "--until",
            "2h",
            "--json",
        ],
    )
    assert r_add.exit_code == 0, r_add.stdout
    data = json.loads(r_add.stdout)
    assert data["ok"] is True
    assert data["schedule"]["name"] == "agent-watch"
    assert data["schedule"]["trigger_value"] == "600"

    # List schedules via CLI
    r_list = runner.invoke(cli_app, ["schedule", "list", "--json"])
    assert r_list.exit_code == 0
    assert len(json.loads(r_list.stdout)["schedules"]) == 1

    # Pause & resume
    r_pause = runner.invoke(cli_app, ["schedule", "pause", "agent-watch", "--json"])
    assert r_pause.exit_code == 0
    assert json.loads(r_pause.stdout)["schedule"]["enabled"] is False

    # Snap locally via CLI
    r_snap = runner.invoke(
        cli_app,
        ["snap", "--display", "1", "--save-only", "--caption", "Agent test", "--json"],
    )
    assert r_snap.exit_code == 0, r_snap.stdout
    snap_data = json.loads(r_snap.stdout)
    assert snap_data["ok"] is True
    assert snap_data["capture"]["delivery_status"] == "local_only"

    # Delete schedule
    r_del = runner.invoke(cli_app, ["schedule", "delete", "agent-watch", "--json"])
    assert r_del.exit_code == 0
    assert json.loads(r_del.stdout)["ok"] is True


async def test_local_origin_guard_blocks_rebinding_and_csrf(tmp_path, monkeypatch):
    monkeypatch.setenv("SCREENPULSE_HOME", str(tmp_path))
    fastapi_app = create_app(db=Database(tmp_path / "g.db"), enable_background=False, enable_bot=False)
    transport = httpx.ASGITransport(app=fastapi_app)

    # DNS rebinding: request reaches 127.0.0.1 but the browser sends the attacker's Host.
    async with httpx.AsyncClient(transport=transport, base_url="http://evil.example:7842") as client:
        assert (await client.get("/api/status")).status_code == 403
        r = await client.post("/api/agent/ask", json={"prompt": "hello"})
        assert r.status_code == 403

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:7842") as client:
        # Cross-site POST from another page (CSRF) is refused, even without a body.
        r = await client.post("/api/scheduler/pause", headers={"Origin": "https://evil.example"})
        assert r.status_code == 403
        r = await client.post("/api/agent/cancel", headers={"Sec-Fetch-Site": "cross-site"})
        assert r.status_code == 403
        r = await client.post("/api/agent/cancel", headers={"Origin": "null"})
        assert r.status_code == 403

        # Same-origin dashboard and Origin-less CLI callers still work.
        r = await client.post("/api/agent/cancel", headers={"Origin": "http://localhost:7842"})
        assert r.status_code == 200
        assert (await client.post("/api/scheduler/reload")).status_code == 200
        assert (await client.get("/api/status")).status_code == 200

    async with httpx.AsyncClient(transport=transport, base_url="http://[::1]:7842") as client:
        assert (await client.get("/api/status")).status_code == 200

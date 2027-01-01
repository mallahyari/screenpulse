"""`screenpulse init` never shows the bot token."""

from __future__ import annotations

from typer.testing import CliRunner

from screenpulse.cli import app as cli_app
from screenpulse.config import load_config

TOKEN = "123456:SECRET-TOKEN-abc"


def _fake_telegram(monkeypatch):
    async def get_me(self):
        return {"username": "testbot", "first_name": "Test"}

    async def send_message(self, *args, **kwargs):
        return {"message_id": 1}

    monkeypatch.setattr("screenpulse.cli.TelegramClient.get_me", get_me)
    monkeypatch.setattr("screenpulse.cli.TelegramClient.send_message", send_message)
    monkeypatch.setattr("screenpulse.cli.check_screen_recording_permission", lambda: True)


def test_init_hides_the_token_as_it_is_typed(tmp_path, monkeypatch):
    monkeypatch.setenv("SCREENPULSE_HOME", str(tmp_path))
    _fake_telegram(monkeypatch)

    res = CliRunner().invoke(cli_app, ["init"], input=f"{TOKEN}\n555\n")

    assert res.exit_code == 0, res.output
    assert "input hidden" in res.output
    assert "SECRET" not in res.output
    cfg = load_config()
    assert cfg.telegram.bot_token == TOKEN
    assert cfg.telegram.chat_id == "555"


def test_init_keeps_the_saved_token_on_enter(tmp_path, monkeypatch):
    monkeypatch.setenv("SCREENPULSE_HOME", str(tmp_path))
    _fake_telegram(monkeypatch)
    CliRunner().invoke(cli_app, ["init"], input=f"{TOKEN}\n555\n")

    res = CliRunner().invoke(cli_app, ["init"], input="\n555\n")

    assert res.exit_code == 0, res.output
    assert "keep existing" in res.output
    assert "SECRET" not in res.output
    assert load_config().telegram.bot_token == TOKEN

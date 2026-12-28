from __future__ import annotations

import os
import stat
from datetime import datetime, timezone

import pytest

from screenpulse.config import AppConfig, get_config_path, load_config, mask_token, save_config
from screenpulse.durations import (
    format_duration,
    parse_duration_seconds,
    parse_expiry,
    validate_cron,
)


def test_parse_duration_seconds():
    assert parse_duration_seconds("30s") == 30
    assert parse_duration_seconds("15m") == 900
    assert parse_duration_seconds("2h") == 7200
    assert parse_duration_seconds("1h30m") == 5400
    assert parse_duration_seconds("1d 2h") == 93600
    assert parse_duration_seconds("120") == 120
    assert parse_duration_seconds(45) == 45

    with pytest.raises(ValueError):
        parse_duration_seconds("")
    with pytest.raises(ValueError):
        parse_duration_seconds("0m")
    with pytest.raises(ValueError):
        parse_duration_seconds("abc")


def test_format_duration():
    assert format_duration(0) == "0s"
    assert format_duration(45) == "45s"
    assert format_duration(900) == "15m"
    assert format_duration(5400) == "1h 30m"


def test_validate_cron_and_expiry():
    assert validate_cron("*/15 * * * *") == "*/15 * * * *"
    with pytest.raises(ValueError):
        validate_cron("not a cron")

    now = datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)
    exp = parse_expiry("2h", now=now)
    assert exp == datetime(2026, 5, 1, 14, 0, 0, tzinfo=timezone.utc)

    iso_exp = parse_expiry("2026-05-02T00:00:00Z", now=now)
    assert iso_exp == datetime(2026, 5, 2, 0, 0, 0, tzinfo=timezone.utc)


def test_config_roundtrip_and_permissions(tmp_path, monkeypatch):
    monkeypatch.setenv("SCREENPULSE_HOME", str(tmp_path))
    cfg = AppConfig()
    cfg.telegram.bot_token = "123456:ABCDEF-secret-token"
    cfg.telegram.chat_id = "987654321"
    cfg.telegram.default_hd = True
    cfg.capture.jpeg_quality = 92

    saved = save_config(cfg)
    assert saved == get_config_path()
    mode = stat.S_IMODE(os.stat(saved).st_mode)
    assert mode == 0o600

    reloaded = load_config()
    assert reloaded.telegram.bot_token == "123456:ABCDEF-secret-token"
    assert reloaded.telegram.chat_id == "987654321"
    assert reloaded.telegram.default_hd is True
    assert reloaded.capture.jpeg_quality == 92

    masked = reloaded.to_dict(mask_secrets=True)
    assert masked["telegram"]["bot_token"] == ""
    assert masked["telegram"]["has_bot_token"] is True
    assert masked["telegram"]["bot_token_masked"] == mask_token("123456:ABCDEF-secret-token")

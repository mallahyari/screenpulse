"""Configuration management for ScreenPulse (~/.screenpulse/config.toml)."""

from __future__ import annotations

import os
import stat
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import tomli_w


def get_home_dir() -> Path:
    """Return the ScreenPulse runtime directory (~/.screenpulse or SCREENPULSE_HOME)."""
    override = os.environ.get("SCREENPULSE_HOME")
    base = Path(override).expanduser() if override else Path.home() / ".screenpulse"
    base.mkdir(parents=True, exist_ok=True)
    return base


def get_config_path() -> Path:
    return get_home_dir() / "config.toml"


def get_db_path() -> Path:
    return get_home_dir() / "screenpulse.db"


def get_captures_dir() -> Path:
    path = get_home_dir() / "captures"
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_log_path() -> Path:
    return get_home_dir() / "daemon.log"


def get_awake_state_path() -> Path:
    return get_home_dir() / "awake.json"


def mask_token(token: str) -> str:
    if not token:
        return ""
    if len(token) <= 10:
        return "***"
    return f"{token[:6]}...{token[-4:]}"


@dataclass
class TelegramConfig:
    bot_token: str = ""
    chat_id: str = ""
    bot_enabled: bool = True
    default_hd: bool = False

    @property
    def is_configured(self) -> bool:
        return bool(self.bot_token.strip() and self.chat_id.strip())


@dataclass
class CaptureConfig:
    default_target_type: str = "display"
    default_target_value: str = "1"
    jpeg_quality: int = 88
    photo_max_width: int = 1920
    skip_when_locked: bool = True
    notify_on_lock: bool = False


@dataclass
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 7842


@dataclass
class RetentionConfig:
    max_captures: int = 200
    max_days: int = 7


@dataclass
class SchedulerConfig:
    paused: bool = False


@dataclass
class AgentConfig:
    enabled: bool = True
    provider: str = "claude"  # 'claude' | 'pi'
    binary: str = ""  # optional explicit path
    default_cwd: str = "~/projects"
    projects_root: str = "~/projects"
    permission_mode: str = "auto"  # 'plan' | 'acceptEdits' | 'auto' | 'bypassPermissions'
    model: str = ""
    timeout_seconds: int = 300
    plain_text_to_agent: bool = True
    # When true, Telegram/dashboard prompts continue the most recent CLI session in the
    # project directory, which may be one you have open in a terminal. Off by default.
    continue_latest: bool = False


@dataclass
class AppConfig:
    telegram: TelegramConfig = field(default_factory=TelegramConfig)
    capture: CaptureConfig = field(default_factory=CaptureConfig)
    server: ServerConfig = field(default_factory=ServerConfig)
    retention: RetentionConfig = field(default_factory=RetentionConfig)
    scheduler: SchedulerConfig = field(default_factory=SchedulerConfig)
    agent: AgentConfig = field(default_factory=AgentConfig)

    def to_dict(self, *, mask_secrets: bool = False) -> dict[str, Any]:
        data = asdict(self)
        if mask_secrets:
            token = data["telegram"]["bot_token"]
            data["telegram"]["bot_token_masked"] = mask_token(token)
            data["telegram"]["has_bot_token"] = bool(token)
            data["telegram"]["bot_token"] = ""
            data["telegram"]["is_configured"] = self.telegram.is_configured
        return data

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> AppConfig:
        tg = raw.get("telegram", {})
        cap = raw.get("capture", {})
        srv = raw.get("server", {})
        ret = raw.get("retention", {})
        sch = raw.get("scheduler", {})
        ag = raw.get("agent", {})

        return cls(
            telegram=TelegramConfig(
                bot_token=str(tg.get("bot_token", "") or ""),
                chat_id=str(tg.get("chat_id", "") or ""),
                bot_enabled=bool(tg.get("bot_enabled", True)),
                default_hd=bool(tg.get("default_hd", False)),
            ),
            capture=CaptureConfig(
                default_target_type=str(cap.get("default_target_type", "display")),
                default_target_value=str(cap.get("default_target_value", "1")),
                jpeg_quality=int(cap.get("jpeg_quality", 88)),
                photo_max_width=int(cap.get("photo_max_width", 1920)),
                skip_when_locked=bool(cap.get("skip_when_locked", True)),
                notify_on_lock=bool(cap.get("notify_on_lock", False)),
            ),
            server=ServerConfig(
                host=str(srv.get("host", "127.0.0.1")),
                port=int(srv.get("port", 7842)),
            ),
            retention=RetentionConfig(
                max_captures=int(ret.get("max_captures", 200)),
                max_days=int(ret.get("max_days", 7)),
            ),
            scheduler=SchedulerConfig(
                paused=bool(sch.get("paused", False)),
            ),
            agent=AgentConfig(
                enabled=bool(ag.get("enabled", True)),
                provider=str(ag.get("provider", "claude") or "claude"),
                binary=str(ag.get("binary", "") or ""),
                default_cwd=str(ag.get("default_cwd", "~/projects") or "~/projects"),
                projects_root=str(ag.get("projects_root", "~/projects") or "~/projects"),
                permission_mode=str(ag.get("permission_mode", "auto") or "auto"),
                model=str(ag.get("model", "") or ""),
                timeout_seconds=int(ag.get("timeout_seconds", 300)),
                plain_text_to_agent=bool(ag.get("plain_text_to_agent", True)),
                continue_latest=bool(ag.get("continue_latest", False)),
            ),
        )


def load_config() -> AppConfig:
    """Load config from ~/.screenpulse/config.toml (creating defaults if missing)."""
    path = get_config_path()
    if not path.exists():
        cfg = AppConfig()
        return cfg

    with path.open("rb") as fh:
        raw = tomllib.load(fh)
    return AppConfig.from_dict(raw)


def save_config(config: AppConfig) -> Path:
    """Persist config to ~/.screenpulse/config.toml with 0600 permissions."""
    path = get_config_path()
    tmp_path = path.with_suffix(".toml.tmp")
    content = tomli_w.dumps(config.to_dict(mask_secrets=False))
    tmp_path.write_text(content, encoding="utf-8")
    os.chmod(tmp_path, stat.S_IRUSR | stat.S_IWUSR)
    tmp_path.replace(path)
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    return path

"""Keep-awake manager wrapping macOS `caffeinate -d -t <seconds>`."""

from __future__ import annotations

import json
import os
import signal
import subprocess
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from screenpulse.capture import is_macos
from screenpulse.config import get_awake_state_path


@dataclass
class AwakeStatus:
    active: bool
    pid: int | None = None
    started_at: str | None = None
    expires_at: str | None = None
    remaining_seconds: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _read_state() -> dict[str, Any] | None:
    path = get_awake_state_path()
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _clear_state() -> None:
    path = get_awake_state_path()
    if path.exists():
        try:
            path.unlink()
        except OSError:
            pass


def get_awake_status() -> AwakeStatus:
    state = _read_state()
    if not state:
        return AwakeStatus(active=False)

    pid = int(state.get("pid", 0) or 0)
    expires_str = state.get("expires_at")
    started_str = state.get("started_at")

    if not pid or not _pid_alive(pid):
        _clear_state()
        return AwakeStatus(active=False)

    remaining = 0
    if expires_str:
        try:
            exp = datetime.fromisoformat(expires_str.replace("Z", "+00:00"))
            now = datetime.now(timezone.utc)
            remaining = max(0, int((exp - now).total_seconds()))
            if remaining == 0:
                turn_off_awake()
                return AwakeStatus(active=False)
        except ValueError:
            pass

    return AwakeStatus(
        active=True,
        pid=pid,
        started_at=started_str,
        expires_at=expires_str,
        remaining_seconds=remaining,
    )


def turn_off_awake() -> AwakeStatus:
    state = _read_state()
    if state:
        pid = int(state.get("pid", 0) or 0)
        if pid and _pid_alive(pid):
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
    _clear_state()
    return AwakeStatus(active=False)


def turn_on_awake(duration_seconds: int = 4 * 3600) -> AwakeStatus:
    """Keep display awake using macOS caffeinate with an explicit safety timeout."""
    if not is_macos():
        raise RuntimeError("Keep-awake (caffeinate) is only supported on macOS.")
    duration_seconds = max(60, min(int(duration_seconds), 48 * 3600))
    turn_off_awake()

    proc = subprocess.Popen(
        ["/usr/bin/caffeinate", "-d", "-i", "-t", str(duration_seconds)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    now = datetime.now(timezone.utc)
    expires = now + timedelta(seconds=duration_seconds)
    payload = {
        "pid": proc.pid,
        "started_at": now.isoformat(),
        "expires_at": expires.isoformat(),
        "duration_seconds": duration_seconds,
    }
    get_awake_state_path().write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return AwakeStatus(
        active=True,
        pid=proc.pid,
        started_at=payload["started_at"],
        expires_at=payload["expires_at"],
        remaining_seconds=duration_seconds,
    )

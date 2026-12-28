"""macOS launchd LaunchAgent installer and manager for ScreenPulse."""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from screenpulse.capture import is_macos
from screenpulse.config import get_log_path, load_config

SERVICE_LABEL = "com.screenpulse.agent"


def get_plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{SERVICE_LABEL}.plist"


def _resolve_program_args(port: int, no_bot: bool = False) -> list[str]:
    exe = shutil.which("screenpulse")
    if exe:
        args = [exe, "serve", "--port", str(port)]
    else:
        args = [sys.executable, "-m", "screenpulse", "serve", "--port", str(port)]
    if no_bot:
        args.append("--no-bot")
    return args


def build_plist_dict(*, port: int | None = None, no_bot: bool = False) -> dict[str, Any]:
    cfg = load_config()
    resolved_port = port or cfg.server.port
    log_path = str(get_log_path())
    env = {
        "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        "PYTHONUNBUFFERED": "1",
    }
    if os.environ.get("SCREENPULSE_HOME"):
        env["SCREENPULSE_HOME"] = os.environ["SCREENPULSE_HOME"]

    return {
        "Label": SERVICE_LABEL,
        "ProgramArguments": _resolve_program_args(resolved_port, no_bot=no_bot),
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": log_path,
        "StandardErrorPath": log_path,
        "EnvironmentVariables": env,
    }


def install_service(*, port: int | None = None, no_bot: bool = False) -> dict[str, Any]:
    if not is_macos():
        raise RuntimeError("LaunchAgent installation is only supported on macOS.")

    plist_path = get_plist_path()
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    log_path = get_log_path()
    log_path.parent.mkdir(parents=True, exist_ok=True)

    # Unload existing if present
    uninstall_service(remove_plist=False)

    data = build_plist_dict(port=port, no_bot=no_bot)
    with plist_path.open("wb") as fh:
        plistlib.dump(data, fh)

    uid = os.getuid()
    domain = f"gui/{uid}"
    proc = subprocess.run(
        ["launchctl", "bootstrap", domain, str(plist_path)],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        # Fallback for older macOS syntax
        fallback = subprocess.run(
            ["launchctl", "load", "-w", str(plist_path)],
            capture_output=True,
            text=True,
        )
        if fallback.returncode != 0:
            raise RuntimeError(
                f"launchctl failed: {(proc.stderr or fallback.stderr or '').strip()}"
            )

    return {
        "ok": True,
        "label": SERVICE_LABEL,
        "plist_path": str(plist_path),
        "log_path": str(log_path),
        "program_arguments": data["ProgramArguments"],
    }


def uninstall_service(*, remove_plist: bool = True) -> dict[str, Any]:
    if not is_macos():
        raise RuntimeError("LaunchAgent management is only supported on macOS.")
    plist_path = get_plist_path()
    uid = os.getuid()
    domain_target = f"gui/{uid}/{SERVICE_LABEL}"

    subprocess.run(
        ["launchctl", "bootout", domain_target],
        capture_output=True,
        text=True,
    )
    if plist_path.exists():
        subprocess.run(
            ["launchctl", "unload", "-w", str(plist_path)],
            capture_output=True,
            text=True,
        )
        if remove_plist:
            plist_path.unlink(missing_ok=True)

    return {
        "ok": True,
        "label": SERVICE_LABEL,
        "plist_removed": remove_plist,
    }


def service_status() -> dict[str, Any]:
    plist_path = get_plist_path()
    installed = plist_path.exists()
    running = False
    pid: int | None = None
    detail = ""

    if is_macos():
        uid = os.getuid()
        proc = subprocess.run(
            ["launchctl", "print", f"gui/{uid}/{SERVICE_LABEL}"],
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0:
            detail = proc.stdout
            for line in proc.stdout.splitlines():
                stripped = line.strip()
                if stripped.startswith("state = "):
                    running = "running" in stripped
                if stripped.startswith("pid = "):
                    try:
                        pid = int(stripped.split("=", 1)[1].strip())
                    except ValueError:
                        pass

    return {
        "label": SERVICE_LABEL,
        "installed": installed,
        "running": running,
        "pid": pid,
        "plist_path": str(plist_path),
        "log_path": str(get_log_path()),
    }

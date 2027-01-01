"""ScreenPulse CLI — built for humans and AI coding agents (Claude Code, Codex, pi)."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import typer
import uvicorn

from screenpulse import __version__
from screenpulse.agent import AgentError, detect_caller_agent, resolve_agent_binary
from screenpulse.awake import get_awake_status, turn_off_awake, turn_on_awake
from screenpulse.capture import (
    CaptureError,
    check_screen_recording_permission,
    is_macos,
    is_screen_locked,
    list_displays,
    list_windows,
    parse_region,
)
from screenpulse.config import get_config_path, get_log_path, load_config, save_config
from screenpulse.db import Database
from screenpulse.durations import (
    format_duration,
    parse_duration_seconds,
    parse_expiry,
    validate_cron,
)
from screenpulse.engine import ScreenPulseEngine
from screenpulse.inbox import (
    agent_display,
    agent_state,
    default_claude_settings_path,
    format_inbox_context,
    hook_status,
    install_hook,
    register_agent_message,
    register_caller,
    resolve_caller,
    uninstall_hook,
)
from screenpulse.server import create_app
from screenpulse.service import (
    install_service,
    service_status,
    uninstall_service,
)
from screenpulse.telegram import TelegramClient, TelegramError

app = typer.Typer(
    name="screenpulse",
    help="Schedule and trigger Mac screen/window/region screenshots to Telegram.",
    no_args_is_help=True,
    add_completion=False,
)

schedule_app = typer.Typer(help="Create and manage scheduled screen captures.", no_args_is_help=True)
awake_app = typer.Typer(help="Keep Mac display awake during long cloud runs.", no_args_is_help=True)
service_app = typer.Typer(help="Manage macOS LaunchAgent background daemon.", no_args_is_help=True)
hook_app = typer.Typer(
    help="Claude Code hook that delivers your Telegram messages to running agents.",
    no_args_is_help=True,
)
human_app = typer.Typer(
    help="Questions agents asked you on Telegram (see 'ask-human').", no_args_is_help=True
)

app.add_typer(schedule_app, name="schedule")
app.add_typer(awake_app, name="awake")
app.add_typer(service_app, name="service")
app.add_typer(human_app, name="human")
app.add_typer(hook_app, name="hook")


def _print_json(data: Any) -> None:
    typer.echo(json.dumps(data, indent=2, default=str))


def _notify_daemon_reload() -> None:
    cfg = load_config()
    url = f"http://{cfg.server.host}:{cfg.server.port}/api/scheduler/reload"
    try:
        httpx.post(url, timeout=0.6)
    except Exception:
        pass


def _resolve_target_flags(
    display: str | None, window: str | None, region: str | None
) -> tuple[str | None, str | None]:
    chosen = [x for x in (display, window, region) if x is not None]
    if len(chosen) > 1:
        raise typer.BadParameter("Specify only one of --display, --window, or --region.")
    if display is not None:
        return "display", display.strip()
    if window is not None:
        return "window", window.strip()
    if region is not None:
        parse_region(region)
        return "region", region.strip()
    return None, None


@app.command()
def version() -> None:
    """Print ScreenPulse version."""
    typer.echo(f"screenpulse {__version__}")


@app.command()
def init(
    bot_token: str | None = typer.Option(
        None,
        "--bot-token",
        help="Telegram BotFather token. Leave it out to be asked without echoing it; "
        "a token passed here is kept in your shell history.",
    ),
    chat_id: str | None = typer.Option(None, "--chat-id", help="Telegram chat ID."),
    default_hd: bool = typer.Option(False, "--hd", help="Default to HD PNG document mode."),
    no_test: bool = typer.Option(False, "--no-test", help="Skip sending a test message."),
) -> None:
    """Interactive setup wizard for Telegram credentials and macOS permissions."""
    cfg = load_config()
    typer.echo("ScreenPulse Setup\n" + "-" * 40)

    token = bot_token or cfg.telegram.bot_token
    if not bot_token:
        prompt_label = "Telegram Bot Token (from @BotFather, input hidden)"
        if token:
            prompt_label += " [press Enter to keep existing]"
        # Hidden like a password prompt, so the token never stays on screen or in scrollback.
        entered = typer.prompt(prompt_label, default="", show_default=False, hide_input=True).strip()
        if entered:
            token = entered

    if not token:
        typer.echo("No bot token provided. You can configure it later via 'screenpulse init' or the web dashboard.")
        raise typer.Exit(code=2)

    client = TelegramClient(token)
    try:
        me = asyncio.run(client.get_me())
        typer.echo(f"Verified bot: @{me.get('username')} ({me.get('first_name')})")
    except TelegramError as exc:
        typer.echo(f"Failed to verify bot token: {exc}", err=True)
        raise typer.Exit(code=2)

    cid = chat_id or cfg.telegram.chat_id
    if not chat_id:
        typer.echo(
            f"\nOpen Telegram, send any message (e.g. /start) to @{me.get('username')}, "
            "then press Enter to auto-detect your chat ID (or type a chat ID manually)."
        )
        manual = typer.prompt("Chat ID [Enter to auto-detect]", default="", show_default=False).strip()
        if manual:
            cid = manual
        else:
            detected = asyncio.run(client.detect_chat_id())
            if detected:
                cid = detected.chat_id
                typer.echo(
                    f"Detected chat_id={cid} ({detected.first_name or detected.username or detected.chat_type})"
                )
            else:
                typer.echo(
                    "Could not auto-detect chat ID yet. Send a message to your bot and run 'screenpulse init' again.",
                    err=True,
                )
                raise typer.Exit(code=2)

    cfg.telegram.bot_token = token
    cfg.telegram.chat_id = str(cid)
    cfg.telegram.default_hd = default_hd
    path = save_config(cfg)
    typer.echo(f"Saved config to {path} (mode 0600).")

    if not no_test:
        try:
            asyncio.run(
                TelegramClient(token, str(cid)).send_message(
                    f"✅ ScreenPulse initialized on your Mac! Bot @{me.get('username')} is ready."
                )
            )
            typer.echo("Sent test message to Telegram!")
        except TelegramError as exc:
            typer.echo(f"Warning: test message failed: {exc}", err=True)

    perm = check_screen_recording_permission()
    if perm is False:
        typer.echo(
            "\n⚠️  macOS Screen Recording permission is NOT granted yet.\n"
            "Go to: System Settings -> Privacy & Security -> Screen Recording\n"
            "Enable permission for your terminal app (e.g. Ghostty / iTerm / Terminal) or Python, then restart it."
        )
    elif perm is True:
        typer.echo("✅ macOS Screen Recording permission looks good.")


@app.command()
def doctor(
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Check macOS permissions, Telegram credentials, displays, and daemon status."""
    cfg = load_config()
    perm = check_screen_recording_permission()
    displays = list_displays()
    daemon_reachable = False
    try:
        r = httpx.get(f"http://{cfg.server.host}:{cfg.server.port}/api/status", timeout=0.8)
        daemon_reachable = r.is_success
    except Exception:
        pass

    tg_ok = False
    tg_bot = None
    tg_err = None
    if cfg.telegram.bot_token:
        try:
            me = asyncio.run(TelegramClient(cfg.telegram.bot_token, cfg.telegram.chat_id).get_me())
            tg_ok = True
            tg_bot = me.get("username")
        except Exception as exc:
            tg_err = str(exc)
    else:
        tg_err = "Bot token not configured"

    result = {
        "ok": bool(tg_ok and cfg.telegram.chat_id and (perm is not False)),
        "platform": "macOS" if is_macos() else sys.platform,
        "config_path": str(get_config_path()),
        "screen_recording_permission": perm,
        "screen_locked": is_screen_locked(),
        "displays_count": len(displays),
        "telegram_configured": cfg.telegram.is_configured,
        "telegram_auth_ok": tg_ok,
        "telegram_bot_username": tg_bot,
        "telegram_error": tg_err,
        "dashboard_url": f"http://{cfg.server.host}:{cfg.server.port}",
        "daemon_reachable": daemon_reachable,
        "launchd_service": service_status(),
        "agent_binaries": {
            "claude": resolve_agent_binary("claude"),
            "pi": resolve_agent_binary("pi"),
        },
    }

    if json_out:
        _print_json(result)
    else:
        typer.echo("ScreenPulse Doctor")
        typer.echo("-" * 40)
        typer.echo(f"Config:            {result['config_path']}")
        typer.echo(f"Screen permission: {perm}")
        typer.echo(f"Displays detected: {len(displays)}")
        typer.echo(f"Telegram bot:      {'@' + tg_bot if tg_ok else f'ERROR ({tg_err})'}")
        typer.echo(f"Telegram chat ID:  {'set' if cfg.telegram.chat_id else 'MISSING'}")
        typer.echo(
            f"Dashboard daemon:  {'ONLINE at ' + result['dashboard_url'] if daemon_reachable else 'offline'}"
        )
        typer.echo(
            f"LaunchAgent:       {'running' if result['launchd_service']['running'] else ('installed (stopped)' if result['launchd_service']['installed'] else 'not installed')}"
        )

    if not result["ok"]:
        raise typer.Exit(code=2)


@app.command()
def displays(
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """List connected displays."""
    items = list_displays()
    if json_out:
        _print_json({"displays": [d.to_dict() for d in items]})
        return
    if not items:
        typer.echo("No displays detected.")
        return
    for d in items:
        typer.echo(
            f"[{d.index}] {d.name}: {d.width}x{d.height}pt ({d.pixel_width}x{d.pixel_height}px, "
            f"scale {d.scale}x, origin {d.x},{d.y})"
        )


@app.command()
def windows(
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """List visible windows that can be targeted with --window."""
    items = list_windows()
    if json_out:
        _print_json({"windows": [w.to_dict() for w in items]})
        return
    if not items:
        typer.echo("No visible windows detected.")
        return
    for w in items:
        title = f" — {w.title}" if w.title else ""
        typer.echo(f"#{w.window_id:<6} {w.owner_name}{title} ({w.width}x{w.height} @ {w.x},{w.y})")


@app.command()
def snap(
    display: str | None = typer.Option(None, "--display", "-d", help="Display index ('1', '2', 'all')."),
    window: str | None = typer.Option(None, "--window", "-w", help="Window ID or app/title substring."),
    region: str | None = typer.Option(None, "--region", "-r", help="Crop region 'x,y,w,h' in screen points."),
    caption: str | None = typer.Option(None, "--caption", "-c", help="Telegram caption text."),
    agent: str | None = typer.Option(None, "--agent", "-a", help="Agent name tag (auto-detected if omitted, e.g. 'Claude Code', 'Pi')."),
    no_tag: bool = typer.Option(False, "--no-tag", help="Do not prepend caller agent tag to the caption."),
    hd: bool | None = typer.Option(None, "--hd/--no-hd", help="Send lossless PNG document (best for terminal logs)."),
    save_only: bool = typer.Option(False, "--save-only", "--no-telegram", help="Save locally without sending to Telegram."),
    silent: bool = typer.Option(False, "--silent", help="Send Telegram notification silently."),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Take a screenshot now and send it to Telegram (or save locally)."""
    try:
        ttype, tval = _resolve_target_flags(display, window, region)
    except (typer.BadParameter, CaptureError) as exc:
        if json_out:
            _print_json({"ok": False, "error": str(exc)})
        else:
            typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2)

    caller_agent = None if no_tag else detect_caller_agent(agent)
    engine = ScreenPulseEngine(Database())
    rec = asyncio.run(
        engine.capture_and_deliver(
            target_type=ttype,
            target_value=tval,
            caption=caption,
            hd_mode=hd,
            send_to_telegram=not save_only,
            silent=silent,
            source="cli",
            agent=caller_agent,
            check_lock=False,
        )
    )
    ok = rec.delivery_status in ("sent", "local_only")
    ident = resolve_caller(agent)
    if ident and rec.telegram_message_id:
        register_agent_message(engine.db, ident, rec.telegram_message_id)
    payload = {"ok": ok, "agent": caller_agent, "capture": rec.to_dict()}
    if json_out:
        _print_json(payload)
    else:
        if ok:
            mode = "HD PNG" if rec.hd_mode else "Photo"
            status_desc = (
                f"sent to Telegram ({mode}, msg_id={rec.telegram_message_id})"
                if rec.delivery_status == "sent"
                else "saved locally"
            )
            typer.echo(
                f"✅ Captured {rec.target_type}:{rec.target_value} ({rec.width}x{rec.height}) -> {status_desc}\n"
                f"   File: {rec.file_path}"
            )
        else:
            typer.echo(
                f"❌ Capture status={rec.delivery_status}: {rec.error_message}",
                err=True,
            )

    if not ok:
        raise typer.Exit(code=1)


@app.command()
def notify(
    message: str = typer.Argument(..., help="Text message to send to Telegram."),
    agent: str | None = typer.Option(None, "--agent", "-a", help="Agent name tag (auto-detected if omitted, e.g. 'Claude Code', 'Pi')."),
    no_tag: bool = typer.Option(False, "--no-tag", help="Do not prepend caller agent tag to the message."),
    silent: bool = typer.Option(False, "--silent", help="Send without sound notification."),
    reply_to: int | None = typer.Option(
        None, "--reply-to", help="Telegram message id to reply to (threads your answer under the user's message)."
    ),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Send a text-only update or alert to Telegram (ideal for coding agents & scripts)."""
    caller_agent = None if no_tag else detect_caller_agent(agent)
    db = Database()
    engine = ScreenPulseEngine(db)
    try:
        res = asyncio.run(
            engine.send_notification(message, silent=silent, agent=caller_agent, reply_to=reply_to)
        )
    except TelegramError as exc:
        if json_out:
            _print_json({"ok": False, "error": str(exc)})
        else:
            typer.echo(f"❌ {exc}", err=True)
        raise typer.Exit(code=1)

    ident = resolve_caller(agent)
    if ident:
        # Replies to this message on Telegram will land in this agent's inbox.
        register_agent_message(db, ident, res.get("telegram_message_id"))

    if json_out:
        _print_json(res)
    else:
        typer.echo(f"✅ Sent Telegram notification (msg_id={res.get('telegram_message_id')}).")


@app.command()
def ask(
    prompt: str = typer.Argument(..., help="Prompt to send to the headless coding agent."),
    cwd: str | None = typer.Option(None, "--cwd", "--project", "-p", help="Project name (in ~/projects) or directory path."),
    provider: str | None = typer.Option(None, "--provider", help="Agent CLI provider: 'claude' or 'pi'."),
    permission_mode: str | None = typer.Option(None, "--permission-mode", help="Permission mode: plan, acceptEdits, auto, bypassPermissions."),
    new_session: bool = typer.Option(False, "--new", help="Start a fresh conversation instead of resuming."),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Send a prompt to your headless coding agent (Claude Code / pi) with session resume."""
    engine = ScreenPulseEngine(Database())
    try:
        res = asyncio.run(
            engine.agent.run_turn(
                prompt,
                cwd=cwd,
                provider=provider,
                permission_mode=permission_mode,
                new_session=new_session,
                source="cli",
            )
        )
    except AgentError as exc:
        if json_out:
            _print_json({"ok": False, "error": str(exc)})
        else:
            typer.echo(f"❌ {exc}", err=True)
        raise typer.Exit(code=2)

    if json_out:
        _print_json(res.to_dict())
    else:
        typer.echo(res.reply)
    if not res.ok:
        raise typer.Exit(code=1)


# ---------- ask-human ----------

# Exit codes: 0 answered (or expired with a default), 1 runtime error, 2 config / daemon down,
# 3 still pending after --timeout (call 'human wait <id>'), 4 expired without default or cancelled.
EXIT_PENDING = 3
EXIT_NO_ANSWER = 4
_HUMAN_CHUNK_SECONDS = 110  # server caps one long-poll at 120s


def _daemon_url(path: str) -> str:
    cfg = load_config()
    host = cfg.server.host if cfg.server.host not in ("0.0.0.0", "::", "") else "127.0.0.1"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{cfg.server.port}{path}"


def _human_fail(message: str, code: int, json_out: bool) -> None:
    if json_out:
        _print_json({"ok": False, "error": message})
    else:
        typer.echo(f"❌ {message}", err=True)
    raise typer.Exit(code=code)


def _human_call(method: str, path: str, json_out: bool, **kwargs: Any) -> dict[str, Any]:
    try:
        resp = httpx.request(method, _daemon_url(path), **kwargs)
    except httpx.TransportError:
        _human_fail(
            "The ScreenPulse daemon is not running. Start it with 'screenpulse serve' "
            "or 'screenpulse service install'.",
            2,
            json_out,
        )
    if not resp.is_success:
        try:
            detail = resp.json().get("detail", resp.text)
        except ValueError:
            detail = resp.text
        _human_fail(str(detail), 2 if resp.status_code in (400, 404) else 1, json_out)
    return resp.json()


def _parse_wait_timeout(value: str, json_out: bool) -> int:
    if value.strip() in ("0", "0s"):
        return 0
    try:
        return parse_duration_seconds(value)
    except ValueError as exc:
        _human_fail(f"Invalid --timeout: {exc}", 2, json_out)
        raise  # unreachable


def _wait_and_report(req_id: str, timeout_s: int, json_out: bool) -> None:
    started = time.monotonic()
    deadline = started + timeout_s
    while True:
        chunk = max(0.0, min(_HUMAN_CHUNK_SECONDS, deadline - time.monotonic()))
        data = _human_call(
            "GET",
            f"/api/human/requests/{req_id}/wait",
            json_out,
            params={"timeout": round(chunk, 1)},
            timeout=chunk + 15,
        )
        req = data["request"]
        if req["status"] != "pending" or time.monotonic() >= deadline:
            break

    status = req["status"]
    has_answer = req["answer"] is not None
    ok = status == "answered" or (status == "expired" and has_answer)
    result = {
        "ok": ok,
        "status": status,
        "id": req["id"],
        "answer": req["answer"],
        "choice_index": req["choice_index"],
        "via": req["answered_via"],
        "waited_seconds": int(time.monotonic() - started),
    }
    if json_out:
        _print_json(result)
    elif status == "answered":
        typer.echo(req["answer"])
    elif status == "expired" and has_answer:
        typer.echo(req["answer"])
        typer.echo(f"(expired; default answer used for {req['id']})", err=True)
    elif status == "pending":
        typer.echo(f"⏳ No answer yet. Keep waiting with: screenpulse human wait {req['id']}", err=True)
    else:
        typer.echo(f"No answer: request {req['id']} is {status}.", err=True)

    if ok:
        return
    raise typer.Exit(code=EXIT_PENDING if status == "pending" else EXIT_NO_ANSWER)


@app.command("ask-human")
def ask_human(
    question: str = typer.Argument(..., help="The question to send to your Telegram."),
    choice: list[str] = typer.Option(
        [], "--choice", "-c", help="A button the user can tap (repeatable, up to 8). Free-text replies still work."
    ),
    timeout: str = typer.Option(
        "9m", "--timeout", "-t", help="How long this call waits (e.g. 9m). 0 = send and return the id."
    ),
    expires: str | None = typer.Option(
        None, "--expires", help="When the question itself expires (e.g. 2h). Default: never."
    ),
    default: str | None = typer.Option(
        None, "--default", help="Answer returned if the question expires unanswered (needs --expires)."
    ),
    agent: str | None = typer.Option(None, "--agent", "-a", help="Agent name shown in the message (auto-detected)."),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Ask the user a question on Telegram and wait for their answer (printed to stdout)."""
    wait_s = _parse_wait_timeout(timeout, json_out)
    expires_s = None
    if expires:
        try:
            expires_s = parse_duration_seconds(expires)
        except ValueError as exc:
            _human_fail(f"Invalid --expires: {exc}", 2, json_out)
    if default and not expires_s:
        _human_fail("--default only applies with --expires.", 2, json_out)

    data = _human_call(
        "POST",
        "/api/human/requests",
        json_out,
        json={
            "question": question,
            "choices": choice,
            "agent": detect_caller_agent(agent),
            "cwd": os.getcwd(),
            "session_id": (ident.session_id if (ident := resolve_caller(agent)) else None),
            "expires_in_seconds": expires_s,
            "default_answer": default,
        },
        timeout=30,
    )
    _wait_and_report(data["request"]["id"], wait_s, json_out)


@human_app.command("wait")
def human_wait(
    request_id: str = typer.Argument(..., help="Request id returned by ask-human (hr_...)."),
    timeout: str = typer.Option("9m", "--timeout", "-t", help="How long to wait (e.g. 9m)."),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Keep waiting for the answer to an earlier ask-human question."""
    _wait_and_report(request_id, _parse_wait_timeout(timeout, json_out), json_out)


@human_app.command("list")
def human_list(
    all_: bool = typer.Option(False, "--all", help="Include answered/expired requests."),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """List questions waiting for an answer."""
    params = {} if all_ else {"status": "pending"}
    data = _human_call("GET", "/api/human/requests", json_out, params=params, timeout=10)
    if json_out:
        _print_json(data)
        return
    if not data["requests"]:
        typer.echo("No questions." if all_ else "No questions waiting.")
    for r in data["requests"]:
        answer = f" → {r['answer']}" if r["answer"] else ""
        typer.echo(f"{r['id']}  {r['status']:<9} {r['question'][:80]}{answer}")


@human_app.command("answer")
def human_answer(
    request_id: str = typer.Argument(..., help="Request id (hr_...)."),
    answer: str = typer.Argument(..., help="The answer to send back to the waiting agent."),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Answer a waiting question from the terminal instead of Telegram."""
    data = _human_call(
        "POST", f"/api/human/requests/{request_id}/answer", json_out, json={"answer": answer}, timeout=15
    )
    if json_out:
        _print_json(data)
    else:
        typer.echo(f"✅ Answered {request_id}.")


@human_app.command("cancel")
def human_cancel(
    request_id: str = typer.Argument(..., help="Request id (hr_...)."),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Withdraw a question (e.g. the agent no longer needs the answer)."""
    data = _human_call("POST", f"/api/human/requests/{request_id}/cancel", json_out, timeout=15)
    if json_out:
        _print_json(data)
    else:
        typer.echo(f"🚫 Cancelled {request_id}.")


# ---------- Agent inbox & Claude Code hook ----------


@app.command()
def inbox(
    agent: str | None = typer.Option(None, "--agent", "-a", help="Your agent name (auto-detected)."),
    peek: bool = typer.Option(False, "--peek", help="Show queued messages without marking them delivered."),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Pick up messages the user sent you on Telegram (for agents without the Claude Code hook)."""
    ident = resolve_caller(agent)
    if ident is None:
        msg = "Can't tell which agent you are. Pass --agent, or set SCREENPULSE_SESSION_ID."
        if json_out:
            _print_json({"ok": False, "error": msg})
        else:
            typer.echo(f"❌ {msg}", err=True)
        raise typer.Exit(code=2)
    db = Database()
    register_caller(db, ident, event="inbox_check")
    messages = (
        list(reversed(db.list_inbox(agent_id=ident.id, status="queued")))
        if peek
        else db.claim_inbox(ident.id, via="inbox_cli")
    )
    if json_out:
        _print_json(
            {
                "ok": True,
                "agent_id": ident.id,
                "messages": [m.to_dict() for m in messages],
                "instructions": format_inbox_context(messages) if messages else None,
            }
        )
    elif messages:
        typer.echo(format_inbox_context(messages))
    else:
        typer.echo("No new messages.")


@app.command("agents")
def agents_cmd(json_out: bool = typer.Option(False, "--json", help="Emit JSON output.")) -> None:
    """List agents seen in the last 24h (the ones you can message from Telegram with /to)."""
    db = Database()
    rows = db.list_live_agents()
    if json_out:
        _print_json(
            {
                "agents": [
                    {
                        **a.to_dict(),
                        "state": agent_state(a),
                        "queued": len(db.list_inbox(agent_id=a.id, status="queued")),
                    }
                    for a in rows
                ]
            }
        )
        return
    if not rows:
        typer.echo("No agents seen in the last 24h.")
    for a in rows:
        queued = len(db.list_inbox(agent_id=a.id, status="queued"))
        typer.echo(f"{a.id}  {agent_state(a):<8} {agent_display(a):<40} queued={queued}  last={a.last_seen_at[11:19]}")


def _settings_path(settings: str | None, project: bool) -> Path:
    if settings:
        return Path(settings).expanduser()
    if project:
        return Path.cwd() / ".claude" / "settings.json"
    return default_claude_settings_path()


@hook_app.command("install")
def hook_install_cmd(
    settings: str | None = typer.Option(None, "--settings", help="Path to a Claude Code settings.json."),
    project: bool = typer.Option(False, "--project", help="Install into ./.claude/settings.json instead of ~/.claude/settings.json."),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Add the ScreenPulse hook to Claude Code (keeps your other hooks; backs up the file once)."""
    path = _settings_path(settings, project)
    try:
        res = install_hook(path)
    except (ValueError, json.JSONDecodeError) as exc:
        if json_out:
            _print_json({"ok": False, "error": str(exc)})
        else:
            typer.echo(f"❌ Could not update {path}: {exc}", err=True)
        raise typer.Exit(code=2)
    if json_out:
        _print_json({"ok": True, **res})
    else:
        typer.echo(f"✅ Hook installed in {res['path']} for {', '.join(res['events'])}.")
        typer.echo("   New Claude Code sessions pick it up; restart running ones (or open /hooks) to load it.")


@hook_app.command("uninstall")
def hook_uninstall_cmd(
    settings: str | None = typer.Option(None, "--settings", help="Path to a Claude Code settings.json."),
    project: bool = typer.Option(False, "--project", help="Use ./.claude/settings.json."),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Remove the ScreenPulse hook from Claude Code settings (other hooks are left alone)."""
    res = uninstall_hook(_settings_path(settings, project))
    if json_out:
        _print_json({"ok": True, **res})
    else:
        typer.echo(f"✅ Removed {res['removed']} ScreenPulse hook handler(s) from {res['path']}.")


@hook_app.command("status")
def hook_status_cmd(
    settings: str | None = typer.Option(None, "--settings", help="Path to a Claude Code settings.json."),
    project: bool = typer.Option(False, "--project", help="Use ./.claude/settings.json."),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Show whether the ScreenPulse hook is installed."""
    res = hook_status(_settings_path(settings, project))
    if json_out:
        _print_json(res)
    elif res.get("complete"):
        typer.echo(f"✅ Installed in {res['path']}.")
    elif res["installed_events"]:
        typer.echo(f"⚠️ Partially installed ({', '.join(res['installed_events'])}). Run 'screenpulse hook install'.")
    else:
        typer.echo(f"Not installed in {res['path']}. Run 'screenpulse hook install'.")


# ---------- Schedule Subcommands ----------


@schedule_app.command("add")
def schedule_add(
    name: str = typer.Option(..., "--name", "-n", help="Unique schedule name (e.g. 'qwen-train')."),
    every: str | None = typer.Option(None, "--every", "-e", help="Interval like '5m', '15m', '1h'."),
    cron: str | None = typer.Option(None, "--cron", help="5-field cron expression like '*/15 * * * *'."),
    display: str | None = typer.Option(None, "--display", "-d", help="Display index ('1', '2', 'all')."),
    window: str | None = typer.Option(None, "--window", "-w", help="Window ID or app/title substring."),
    region: str | None = typer.Option(None, "--region", "-r", help="Crop region 'x,y,w,h'."),
    hd: bool = typer.Option(False, "--hd", help="Send lossless PNG document."),
    caption: str = typer.Option(
        "[{job_name}] {timestamp} • {target}",
        "--caption",
        "-c",
        help="Caption template supporting {job_name}, {timestamp}, {target}.",
    ),
    only_if_changed: bool = typer.Option(False, "--only-if-changed", help="Skip sending when screen has not changed."),
    threshold: float = typer.Option(0.005, "--threshold", help="Pixel diff threshold (0.0-1.0)."),
    stall_after: int | None = typer.Option(None, "--stall-after", help="Alert on Telegram after N unchanged captures."),
    until: str | None = typer.Option(None, "--until", help="Auto-stop after duration ('4h') or ISO timestamp."),
    paused: bool = typer.Option(False, "--paused", help="Create schedule in disabled state."),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Create a new scheduled capture job."""
    if bool(every) == bool(cron):
        msg = "Provide exactly one of --every or --cron."
        if json_out:
            _print_json({"ok": False, "error": msg})
        else:
            typer.echo(f"Error: {msg}", err=True)
        raise typer.Exit(code=2)

    try:
        if every:
            trigger_type = "interval"
            trigger_value = str(parse_duration_seconds(every))
        else:
            assert cron is not None
            trigger_type = "cron"
            trigger_value = validate_cron(cron)

        ttype, tval = _resolve_target_flags(display, window, region)
        cfg = load_config()
        target_type = ttype or cfg.capture.default_target_type
        target_value = tval or cfg.capture.default_target_value
        expires_at = parse_expiry(until).isoformat() if until else None
    except (ValueError, CaptureError, typer.BadParameter) as exc:
        if json_out:
            _print_json({"ok": False, "error": str(exc)})
        else:
            typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2)

    db = Database()
    if db.get_schedule(name.strip()):
        msg = f"Schedule named {name!r} already exists."
        if json_out:
            _print_json({"ok": False, "error": msg})
        else:
            typer.echo(f"Error: {msg}", err=True)
        raise typer.Exit(code=2)

    sched = db.create_schedule(
        name=name.strip(),
        trigger_type=trigger_type,
        trigger_value=trigger_value,
        target_type=target_type,
        target_value=target_value,
        hd_mode=hd,
        caption_template=caption,
        only_if_changed=only_if_changed,
        change_threshold=threshold,
        stall_after_ticks=stall_after,
        expires_at=expires_at,
        enabled=not paused,
    )
    _notify_daemon_reload()

    if json_out:
        _print_json({"ok": True, "schedule": sched.to_dict()})
    else:
        trig_label = (
            f"every {format_duration(int(sched.trigger_value))}"
            if sched.trigger_type == "interval"
            else f"cron '{sched.trigger_value}'"
        )
        typer.echo(
            f"✅ Created schedule '{sched.name}' ({sched.id}): {trig_label} -> "
            f"{sched.target_type}:{sched.target_value}{' [HD]' if sched.hd_mode else ''}"
        )


@schedule_app.command("list")
def schedule_list(
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """List all schedules."""
    db = Database()
    items = db.list_schedules()
    if json_out:
        _print_json({"schedules": [s.to_dict() for s in items]})
        return
    if not items:
        typer.echo("No schedules configured. Add one with 'screenpulse schedule add --name ... --every 15m'.")
        return
    for s in items:
        state = "ON " if s.enabled else "OFF"
        trig = (
            f"every {format_duration(int(s.trigger_value))}"
            if s.trigger_type == "interval"
            else f"cron '{s.trigger_value}'"
        )
        flags = []
        if s.hd_mode:
            flags.append("HD")
        if s.only_if_changed:
            flags.append("diff")
        if s.stall_after_ticks:
            flags.append(f"stall>{s.stall_after_ticks}")
        if s.expires_at:
            flags.append(f"until {s.expires_at[:16]}Z")
        extra = f" ({', '.join(flags)})" if flags else ""
        typer.echo(
            f"[{state}] {s.name:<20} {s.id}  {trig:<16} {s.target_type}:{s.target_value}{extra}"
        )


@schedule_app.command("pause")
def schedule_pause(
    target: str = typer.Argument(..., help="Schedule ID, name, or 'all'."),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Pause a specific schedule or all schedules."""
    if target.lower() == "all":
        cfg = load_config()
        cfg.scheduler.paused = True
        save_config(cfg)
        _notify_daemon_reload()
        if json_out:
            _print_json({"ok": True, "global_paused": True})
        else:
            typer.echo("⏸ Global scheduler paused.")
        return

    db = Database()
    updated = db.update_schedule(target, enabled=False)
    if not updated:
        msg = f"Schedule {target!r} not found."
        if json_out:
            _print_json({"ok": False, "error": msg})
        else:
            typer.echo(f"Error: {msg}", err=True)
        raise typer.Exit(code=1)
    _notify_daemon_reload()
    if json_out:
        _print_json({"ok": True, "schedule": updated.to_dict()})
    else:
        typer.echo(f"⏸ Paused schedule '{updated.name}'.")


@schedule_app.command("resume")
def schedule_resume(
    target: str = typer.Argument(..., help="Schedule ID, name, or 'all'."),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Resume a specific schedule or all schedules."""
    if target.lower() == "all":
        cfg = load_config()
        cfg.scheduler.paused = False
        save_config(cfg)
        _notify_daemon_reload()
        if json_out:
            _print_json({"ok": True, "global_paused": False})
        else:
            typer.echo("▶️ Global scheduler resumed.")
        return

    db = Database()
    updated = db.update_schedule(target, enabled=True)
    if not updated:
        msg = f"Schedule {target!r} not found."
        if json_out:
            _print_json({"ok": False, "error": msg})
        else:
            typer.echo(f"Error: {msg}", err=True)
        raise typer.Exit(code=1)
    _notify_daemon_reload()
    if json_out:
        _print_json({"ok": True, "schedule": updated.to_dict()})
    else:
        typer.echo(f"▶️ Resumed schedule '{updated.name}'.")


@schedule_app.command("delete")
def schedule_delete(
    target: str = typer.Argument(..., help="Schedule ID or name."),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Delete a schedule."""
    db = Database()
    ok = db.delete_schedule(target)
    if not ok:
        msg = f"Schedule {target!r} not found."
        if json_out:
            _print_json({"ok": False, "error": msg})
        else:
            typer.echo(f"Error: {msg}", err=True)
        raise typer.Exit(code=1)
    _notify_daemon_reload()
    if json_out:
        _print_json({"ok": True, "deleted": target})
    else:
        typer.echo(f"🗑 Deleted schedule {target!r}.")


@schedule_app.command("run")
def schedule_run(
    target: str = typer.Argument(..., help="Schedule ID or name."),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Run an existing schedule immediately once."""
    db = Database()
    sched = db.get_schedule(target)
    if not sched:
        msg = f"Schedule {target!r} not found."
        if json_out:
            _print_json({"ok": False, "error": msg})
        else:
            typer.echo(f"Error: {msg}", err=True)
        raise typer.Exit(code=1)

    engine = ScreenPulseEngine(db)
    rec = asyncio.run(
        engine.capture_and_deliver(
            source="cli",
            schedule=sched,
            send_to_telegram=True,
            check_lock=False,
        )
    )
    ok = rec.delivery_status in ("sent", "local_only", "skipped_unchanged")
    if json_out:
        _print_json({"ok": ok, "capture": rec.to_dict()})
    else:
        typer.echo(f"Run '{sched.name}' -> status={rec.delivery_status}")
    if not ok:
        raise typer.Exit(code=1)


# ---------- Awake Subcommands ----------


@awake_app.command("on")
def awake_on(
    for_duration: str = typer.Option("4h", "--for", help="Auto-off safety timeout (e.g. '2h', '6h')."),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Keep the Mac display awake via caffeinate."""
    try:
        secs = parse_duration_seconds(for_duration)
        status = turn_on_awake(secs)
    except Exception as exc:
        if json_out:
            _print_json({"ok": False, "error": str(exc)})
        else:
            typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1)

    if json_out:
        _print_json({"ok": True, "awake": status.to_dict()})
    else:
        typer.echo(f"☕ Keep-awake ON for {format_duration(secs)} (pid={status.pid}).")


@awake_app.command("off")
def awake_off(
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Stop ScreenPulse keep-awake assertion."""
    status = turn_off_awake()
    if json_out:
        _print_json({"ok": True, "awake": status.to_dict()})
    else:
        typer.echo("Keep-awake turned OFF.")


@awake_app.command("status")
def awake_status(
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Check current keep-awake status."""
    status = get_awake_status()
    if json_out:
        _print_json({"awake": status.to_dict()})
    else:
        if status.active:
            typer.echo(
                f"☕ Keep-awake ON (pid={status.pid}, {format_duration(status.remaining_seconds)} remaining)."
            )
        else:
            typer.echo("Keep-awake is OFF.")


# ---------- Server & LaunchAgent Subcommands ----------


@app.command()
def serve(
    host: str | None = typer.Option(None, "--host", help="Bind host (default 127.0.0.1)."),
    port: int | None = typer.Option(None, "--port", "-p", help="Bind port (default 7842)."),
    no_bot: bool = typer.Option(False, "--no-bot", help="Disable Telegram bot command polling."),
) -> None:
    """Start the local web dashboard, scheduler daemon, and Telegram bot."""
    cfg = load_config()
    bind_host = host or cfg.server.host
    bind_port = port or cfg.server.port
    typer.echo(f"Starting ScreenPulse dashboard at http://{bind_host}:{bind_port}")
    fastapi_app = create_app(enable_background=True, enable_bot=not no_bot)
    uvicorn.run(fastapi_app, host=bind_host, port=bind_port, log_level="info")


@service_app.command("install")
def service_install_cmd(
    port: int | None = typer.Option(None, "--port", "-p", help="Dashboard port."),
    no_bot: bool = typer.Option(False, "--no-bot", help="Disable Telegram bot polling."),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Install and start ScreenPulse as a macOS LaunchAgent (runs on login)."""
    try:
        res = install_service(port=port, no_bot=no_bot)
    except Exception as exc:
        if json_out:
            _print_json({"ok": False, "error": str(exc)})
        else:
            typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1)

    if json_out:
        _print_json(res)
    else:
        typer.echo(
            f"✅ Installed LaunchAgent: {res['plist_path']}\n"
            f"   Logs: {res['log_path']}"
        )


@service_app.command("uninstall")
def service_uninstall_cmd(
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Stop and remove the macOS LaunchAgent."""
    try:
        res = uninstall_service(remove_plist=True)
    except Exception as exc:
        if json_out:
            _print_json({"ok": False, "error": str(exc)})
        else:
            typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1)

    if json_out:
        _print_json(res)
    else:
        typer.echo("Removed ScreenPulse LaunchAgent.")


@service_app.command("status")
def service_status_cmd(
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Check macOS LaunchAgent status."""
    st = service_status()
    if json_out:
        _print_json(st)
    else:
        typer.echo(
            f"Service {st['label']}: installed={st['installed']}, running={st['running']}, pid={st['pid']}"
        )


@service_app.command("logs")
def service_logs_cmd(
    lines: int = typer.Option(60, "--lines", "-n", help="Number of trailing log lines to print."),
) -> None:
    """Show recent background daemon logs."""
    path = get_log_path()
    if not path.exists():
        typer.echo(f"No log file yet at {path}.")
        return
    all_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    for line in all_lines[-lines:]:
        typer.echo(line)

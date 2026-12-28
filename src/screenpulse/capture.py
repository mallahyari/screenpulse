"""macOS screen, window, and region capture engine using screencapture + Quartz."""

from __future__ import annotations

import io
import platform
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops

try:
    import Quartz  # type: ignore[import-untyped]
except Exception:  # pragma: no cover - non-macOS fallback
    Quartz = None


class CaptureError(RuntimeError):
    """Raised when a screen capture fails."""


@dataclass
class DisplayInfo:
    index: int  # 1-based index for `screencapture -D <index>`
    display_id: int
    name: str
    x: int  # global coordinate origin (points)
    y: int
    width: int  # logical points
    height: int
    pixel_width: int  # physical pixels
    pixel_height: int
    scale: float
    is_main: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class WindowInfo:
    window_id: int
    owner_name: str
    title: str
    x: int
    y: int
    width: int
    height: int
    owner_pid: int

    @property
    def label(self) -> str:
        if self.title:
            return f"{self.owner_name} — {self.title}"
        return self.owner_name

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["label"] = self.label
        return data


@dataclass
class CaptureResult:
    file_path: Path
    width: int
    height: int
    file_size_bytes: int
    resolved_target: str


def is_macos() -> bool:
    return platform.system() == "Darwin"


def check_screen_recording_permission() -> bool | None:
    """Return True/False via Quartz preflight, or None if unavailable on this platform."""
    if Quartz is None:
        return None
    preflight = getattr(Quartz, "CGPreflightScreenCaptureAccess", None)
    if preflight is None:
        return None
    try:
        return bool(preflight())
    except Exception:
        return None


def is_screen_locked() -> bool:
    """Detect whether the macOS session screen is currently locked."""
    if Quartz is None:
        return False
    copy_dict = getattr(Quartz, "CGSessionCopyCurrentDictionary", None)
    if copy_dict is None:
        return False
    try:
        info = copy_dict()
        if not info:
            return False
        return bool(info.get("CGSSessionScreenIsLocked", False))
    except Exception:
        return False


def list_displays() -> list[DisplayInfo]:
    """Enumerate active macOS displays in 1-based screencapture order."""
    if Quartz is None:
        return [
            DisplayInfo(
                index=1,
                display_id=0,
                name="Display 1",
                x=0,
                y=0,
                width=1920,
                height=1080,
                pixel_width=1920,
                pixel_height=1080,
                scale=1.0,
                is_main=True,
            )
        ]

    try:
        err, display_ids, count = Quartz.CGGetActiveDisplayList(32, None, None)
        if err != 0 or not display_ids:
            return []
        displays: list[DisplayInfo] = []
        # Ensure main display is listed first (matches screencapture -D 1 behavior)
        ordered_ids = sorted(
            list(display_ids[:count]),
            key=lambda did: (0 if Quartz.CGDisplayIsMain(did) else 1, int(did)),
        )
        for idx, did in enumerate(ordered_ids, start=1):
            bounds = Quartz.CGDisplayBounds(did)
            w = int(bounds.size.width)
            h = int(bounds.size.height)
            x = int(bounds.origin.x)
            y = int(bounds.origin.y)
            mode = Quartz.CGDisplayCopyDisplayMode(did)
            if mode is not None:
                pw = int(Quartz.CGDisplayModeGetPixelWidth(mode))
                ph = int(Quartz.CGDisplayModeGetPixelHeight(mode))
            else:
                pw = int(Quartz.CGDisplayPixelsWide(did))
                ph = int(Quartz.CGDisplayPixelsHigh(did))
            scale = round(pw / w, 2) if w > 0 else 1.0
            is_main = bool(Quartz.CGDisplayIsMain(did))
            label = f"Display {idx} (Main)" if is_main else f"Display {idx}"
            displays.append(
                DisplayInfo(
                    index=idx,
                    display_id=int(did),
                    name=label,
                    x=x,
                    y=y,
                    width=w,
                    height=h,
                    pixel_width=pw,
                    pixel_height=ph,
                    scale=scale,
                    is_main=is_main,
                )
            )
        return displays
    except Exception:
        return []


def list_windows(*, include_untitled: bool = True) -> list[WindowInfo]:
    """Enumerate visible on-screen macOS application windows."""
    if Quartz is None:
        return []

    options = (
        Quartz.kCGWindowListOptionOnScreenOnly
        | Quartz.kCGWindowListExcludeDesktopElements
    )
    raw_windows = Quartz.CGWindowListCopyWindowInfo(options, Quartz.kCGNullWindowID)
    if not raw_windows:
        return []

    ignored_owners = {"Window Server", "Control Center", "Notification Center", "Dock"}
    windows: list[WindowInfo] = []
    for win in raw_windows:
        layer = int(win.get("kCGWindowLayer", 0))
        if layer != 0:
            continue
        owner = str(win.get("kCGWindowOwnerName", "") or "").strip()
        if not owner or owner in ignored_owners:
            continue
        title = str(win.get("kCGWindowName", "") or "").strip()
        if not include_untitled and not title:
            continue
        bounds = win.get("kCGWindowBounds") or {}
        w = int(bounds.get("Width", 0))
        h = int(bounds.get("Height", 0))
        if w < 80 or h < 60:
            continue
        wid = int(win.get("kCGWindowNumber", 0))
        if wid <= 0:
            continue
        windows.append(
            WindowInfo(
                window_id=wid,
                owner_name=owner,
                title=title,
                x=int(bounds.get("X", 0)),
                y=int(bounds.get("Y", 0)),
                width=w,
                height=h,
                owner_pid=int(win.get("kCGWindowOwnerPID", 0)),
            )
        )
    return windows


def find_window(query: str, windows: list[WindowInfo] | None = None) -> WindowInfo | None:
    """Find a visible window by numeric window_id or case-insensitive app/title substring."""
    q = query.strip()
    if not q:
        return None
    pool = windows if windows is not None else list_windows()
    if q.isdigit():
        wid = int(q)
        for win in pool:
            if win.window_id == wid:
                return win

    ql = q.lower()
    # Exact owner match first (prefer titled windows)
    exact_owner = [w for w in pool if w.owner_name.lower() == ql]
    if exact_owner:
        exact_owner.sort(key=lambda w: (0 if w.title else 1, -(w.width * w.height)))
        return exact_owner[0]

    # Substring in title, owner, or combined label
    matches = [
        w
        for w in pool
        if ql in w.title.lower() or ql in w.owner_name.lower() or ql in w.label.lower()
    ]
    if matches:
        matches.sort(key=lambda w: (0 if ql in w.title.lower() else 1, -(w.width * w.height)))
        return matches[0]
    return None


def parse_region(region: str) -> tuple[int, int, int, int]:
    """Parse 'x,y,w,h' into integer coordinates and validate positive dimensions."""
    parts = [p.strip() for p in region.split(",")]
    if len(parts) != 4:
        raise CaptureError(
            f"Invalid region {region!r}. Expected format 'x,y,w,h' (e.g. '100,100,1200,800')."
        )
    try:
        x, y, w, h = (int(float(p)) for p in parts)
    except ValueError as exc:
        raise CaptureError(f"Region values must be numeric: {region!r}") from exc
    if w <= 0 or h <= 0:
        raise CaptureError(f"Region width and height must be positive: {region!r}")
    return x, y, w, h


def _run_screencapture(args: list[str]) -> None:
    if not is_macos():
        raise CaptureError("Screen capture via macOS 'screencapture' requires macOS.")
    cmd = ["/usr/sbin/screencapture", "-x", *args]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    if proc.returncode != 0:
        stderr = (proc.stderr or proc.stdout or "").strip()
        hint = ""
        if "could not create image" in stderr.lower() or proc.returncode == 1:
            hint = (
                " Check macOS System Settings -> Privacy & Security -> Screen Recording "
                "permission for your terminal/Python runtime."
            )
        raise CaptureError(f"screencapture failed (code {proc.returncode}): {stderr}.{hint}")


def _capture_all_displays(output_path: Path) -> str:
    displays = list_displays()
    if len(displays) <= 1:
        _run_screencapture(["-D", "1", str(output_path)])
        return "display:1"

    images: list[Image.Image] = []
    with tempfile.TemporaryDirectory() as tmpdir:
        for disp in displays:
            part = Path(tmpdir) / f"disp_{disp.index}.png"
            _run_screencapture(["-D", str(disp.index), str(part)])
            if part.exists():
                images.append(Image.open(part).convert("RGB"))

        if not images:
            raise CaptureError("Failed to capture any active display.")

        total_w = sum(im.width for im in images)
        max_h = max(im.height for im in images)
        canvas = Image.new("RGB", (total_w, max_h), (15, 18, 24))
        x_offset = 0
        for im in images:
            canvas.paste(im, (x_offset, 0))
            x_offset += im.width
            im.close()
        canvas.save(output_path, format="PNG")
    return f"display:all({len(displays)})"


def capture_screenshot(
    *,
    target_type: str,
    target_value: str,
    output_path: Path,
) -> CaptureResult:
    """Capture a display, window, or region into output_path (PNG)."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    ttype = target_type.strip().lower()
    tval = str(target_value).strip()

    if ttype == "display":
        if tval.lower() == "all":
            resolved = _capture_all_displays(output_path)
        else:
            if not tval.isdigit() or int(tval) < 1:
                raise CaptureError(
                    f"Invalid display index {tval!r}. Use '1', '2', ... or 'all'."
                )
            _run_screencapture(["-D", tval, str(output_path)])
            resolved = f"display:{tval}"
    elif ttype == "window":
        win = find_window(tval)
        if win is None:
            raise CaptureError(
                f"No visible window matching {tval!r}. Run 'screenpulse windows' to list available targets."
            )
        _run_screencapture(["-l", str(win.window_id), "-o", str(output_path)])
        resolved = f"window:{win.label} (#{win.window_id})"
    elif ttype == "region":
        x, y, w, h = parse_region(tval)
        _run_screencapture(["-R", f"{x},{y},{w},{h}", str(output_path)])
        resolved = f"region:{x},{y},{w},{h}"
    else:
        raise CaptureError(
            f"Unsupported target_type {target_type!r}. Must be 'display', 'window', or 'region'."
        )

    if not output_path.exists() or output_path.stat().st_size == 0:
        raise CaptureError(
            "Screenshot file was not created. Grant Screen Recording permission in "
            "System Settings -> Privacy & Security -> Screen Recording."
        )

    with Image.open(output_path) as im:
        width, height = im.size
    size_bytes = output_path.stat().st_size
    return CaptureResult(
        file_path=output_path,
        width=width,
        height=height,
        file_size_bytes=size_bytes,
        resolved_target=resolved,
    )


def compute_image_diff(path_a: Path, path_b: Path) -> float | None:
    """Compute normalized mean absolute difference [0.0, 1.0] between two images."""
    if not path_a.exists() or not path_b.exists():
        return None
    try:
        size = (160, 90)
        with Image.open(path_a) as ia, Image.open(path_b) as ib:
            ga = ia.convert("L").resize(size, Image.Resampling.BILINEAR)
            gb = ib.convert("L").resize(size, Image.Resampling.BILINEAR)
            diff = ImageChops.difference(ga, gb)
            raw = diff.tobytes()
            if not raw:
                return 0.0
            mean_diff = sum(raw) / (len(raw) * 255.0)
            return round(mean_diff, 6)
    except Exception:
        return None


def prepare_photo_for_telegram(
    image_path: Path, *, max_width: int = 1920, quality: int = 88
) -> tuple[bytes, str]:
    """Prepare a fast, crisp JPEG image payload suitable for Telegram sendPhoto."""
    with Image.open(image_path) as im:
        rgb = im.convert("RGB")
        if max_width > 0 and rgb.width > max_width:
            ratio = max_width / float(rgb.width)
            new_h = max(1, int(rgb.height * ratio))
            rgb = rgb.resize((max_width, new_h), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=quality, optimize=True)
        return buf.getvalue(), f"{image_path.stem}.jpg"

from __future__ import annotations

import io
from PIL import Image, ImageDraw
import pytest

from screenpulse.capture import (
    CaptureError,
    WindowInfo,
    compute_image_diff,
    find_window,
    parse_region,
    prepare_photo_for_telegram,
)


def test_parse_region():
    assert parse_region("10,20,800,600") == (10, 20, 800, 600)
    assert parse_region("0, 0, 1280.4, 720.9") == (0, 0, 1280, 720)
    with pytest.raises(CaptureError):
        parse_region("10,20,800")
    with pytest.raises(CaptureError):
        parse_region("10,20,0,500")


def test_find_window_matching():
    windows = [
        WindowInfo(101, "Ghostty", "ssh gpu-node-01", 0, 0, 1200, 800, 11),
        WindowInfo(102, "Google Chrome", "Weights & Biases - Run 42", 100, 100, 1400, 900, 12),
        WindowInfo(103, "Ghostty", "", 0, 0, 400, 300, 11),
    ]
    assert find_window("102", windows).window_id == 102
    assert find_window("Ghostty", windows).window_id == 101  # prefers titled window
    assert find_window("weights & biases", windows).window_id == 102
    assert find_window("nonexistent", windows) is None


def test_compute_image_diff_and_prepare_photo(tmp_path):
    img_a = tmp_path / "a.png"
    img_b = tmp_path / "b.png"
    img_c = tmp_path / "c.png"

    base = Image.new("RGB", (2400, 1200), (20, 24, 30))
    base.save(img_a, format="PNG")
    base.save(img_b, format="PNG")

    changed = base.copy()
    draw = ImageDraw.Draw(changed)
    draw.rectangle([200, 200, 1800, 1000], fill=(240, 240, 240))
    changed.save(img_c, format="PNG")

    assert compute_image_diff(img_a, img_b) == 0.0
    diff = compute_image_diff(img_a, img_c)
    assert diff is not None and diff > 0.3

    jpg_bytes, fname = prepare_photo_for_telegram(img_a, max_width=1200, quality=85)
    assert fname == "a.jpg"
    with Image.open(io.BytesIO(jpg_bytes)) as out:
        assert out.format == "JPEG"
        assert out.width == 1200
        assert out.height == 600

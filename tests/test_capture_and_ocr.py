"""Tests for Set-of-Mark annotation, image encoding, and Windows built-in OCR."""

import base64
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
import pytest

from script_gui import capture
from script_gui.capture import annotate_som, encode_image
from script_gui.models import Rect, UIElementRef
from script_gui.ocr import run_ocr_on_image, shutdown_ocr_worker


def test_annotate_som_and_encode_image(tmp_path: Path) -> None:
    src = Image.new("RGB", (1600, 900), (245, 245, 245))
    elems = [
        UIElementRef(
            ref_id=1,
            hwnd=101,
            control_type="Button",
            name="Save",
            automation_id="btnSave",
            rect=Rect(100, 100, 220, 150),
            is_enabled=True,
            depth=2,
        ),
        UIElementRef(
            ref_id=2,
            hwnd=101,
            control_type="Edit",
            name="Search",
            automation_id="txtSearch",
            rect=Rect(100, 5, 400, 45),
            is_enabled=True,
            depth=2,
        ),
    ]

    annotated = annotate_som(src, Rect(0, 0, 1600, 900), elems)
    assert annotated.size == src.size
    # Input image must remain unmodified.
    assert src.getpixel((100, 100)) == (245, 245, 245)
    assert annotated.getpixel((100, 100)) != (245, 245, 245)

    out_file = tmp_path / "shot.png"
    b64, mime, w, h = encode_image(annotated, max_width=800, image_format="png", save_path=str(out_file))
    assert mime == "image/png"
    assert w == 800
    assert h == 450
    assert out_file.exists()
    assert len(base64.b64decode(b64)) > 100


def test_windows_winrt_ocr_with_origin_offset() -> None:
    img = Image.new("RGB", (540, 140), "white")
    draw = ImageDraw.Draw(img)
    font = ImageFont.truetype(r"C:\Windows\Fonts\arial.ttf", 36)
    draw.text((30, 45), "SCRIPT GUI TEST", fill="black", font=font)

    origin = Rect(100, 200, 640, 340)
    res = run_ocr_on_image(img, origin=origin, language="en-US", search_text="SCRIPT")

    assert "SCRIPT" in res["text"].upper()
    assert len(res["matches"]) >= 1
    match = res["matches"][0]
    cx, cy = match["center"]
    assert 100 <= cx <= 640
    assert 200 <= cy <= 340

    # Second consecutive call reuses persistent OCR worker & checks case sensitivity.
    res_case_miss = run_ocr_on_image(img, origin=origin, language="en-US", search_text="script", case_sensitive=True)
    assert res_case_miss["matches"] == []
    shutdown_ocr_worker()


def test_capture_prefer_window_dc_and_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    non_black = Image.new("RGB", (200, 120), (30, 144, 255))
    all_black = Image.new("RGB", (200, 120), (0, 0, 0))
    mss_img = Image.new("RGB", (200, 120), (10, 200, 10))

    monkeypatch.setattr(capture, "get_virtual_screen_rect", lambda: Rect(0, 0, 1920, 1200))

    monkeypatch.setattr(
        capture,
        "_capture_with_printwindow",
        lambda hwnd, rect: calls.append("printwindow") or non_black,
    )
    monkeypatch.setattr(
        capture,
        "_capture_with_mss",
        lambda rect: calls.append("mss") or mss_img,
    )

    img1, _ = capture.capture_rect(Rect(10, 10, 210, 130), hwnd=123, prefer_window_dc=True)
    assert img1 is non_black
    assert calls == ["printwindow"]

    # Blank PrintWindow output should fall back to mss.
    calls.clear()
    monkeypatch.setattr(
        capture,
        "_capture_with_printwindow",
        lambda hwnd, rect: calls.append("printwindow") or all_black,
    )
    img2, _ = capture.capture_rect(Rect(10, 10, 210, 130), hwnd=123, prefer_window_dc=True)
    assert img2 is mss_img
    assert calls == ["printwindow", "mss"]


def test_printwindow_crops_dwm_shadow_margin() -> None:
    # Full window rect (with 7px left/right/bottom DWM shadow) -> tight extended frame target.
    full_img = Image.new("RGB", (214, 107), (10, 20, 30))
    for x in range(7, 207):
        for y in range(0, 100):
            full_img.putpixel((x, y), (200, 210, 220))

    cap_rect = Rect(93, 100, 307, 207)
    target_rect = Rect(100, 100, 300, 200)
    cropped = capture._crop_to_target(full_img, cap_rect, target_rect)
    assert cropped.size == (200, 100)
    assert cropped.getpixel((0, 0)) == (200, 210, 220)
    assert cropped.getpixel((199, 99)) == (200, 210, 220)

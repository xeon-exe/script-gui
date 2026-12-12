"""Tests for v0.4.0 performance, OCR span matching, UIA patterns, and token-compact tools."""

from __future__ import annotations

import json
import time
from typing import Any

from PIL import Image, ImageDraw, ImageFont
import pytest

from script_gui import ocr, server, uia, windows_api
from script_gui.capture import compute_frame_signature, resolve_region_rect
from script_gui.models import Rect, RefSnapshot, UIElementRef, WindowInfo


def test_ocr_multiword_span_upscale_and_compact_format() -> None:
    img = Image.new("RGB", (900, 140), "white")
    draw = ImageDraw.Draw(img)
    font = ImageFont.truetype(r"C:\Windows\Fonts\arial.ttf", 28)
    draw.text((20, 45), "Alpha Beta Gamma Omega", fill="black", font=font)

    origin = Rect(100, 200, 1000, 340)
    res = ocr.run_ocr_on_image(img, origin=origin, language="en-US", search_text="Beta Gamma", upscale=1.5)
    assert len(res["matches"]) >= 1
    match = res["matches"][0]
    assert match["text"].lower() == "beta gamma"
    assert 150 <= match["center"][0] <= 430

    import ctypes
    from ctypes import wintypes

    user32, gdi32 = ctypes.windll.user32, ctypes.windll.gdi32
    hdc = gdi32.CreateCompatibleDC(0)
    bmi = (ctypes.c_int32 * 11)(40, 520, -120, 1 | (32 << 16), 0, 0, 0, 0, 0, 0, 0)
    bits = ctypes.c_void_p()
    bmp = gdi32.CreateDIBSection(hdc, bmi, 0, ctypes.byref(bits), 0, 0)
    old = gdi32.SelectObject(hdc, bmp)
    rc = wintypes.RECT(0, 0, 520, 120)
    gdi32.PatBlt(hdc, 0, 0, 520, 120, 0x00FF0062)
    hfont = gdi32.CreateFontW(-36, 0, 0, 0, 400, 0, 0, 0, 178, 0, 0, 4, 0, "Segoe UI")
    oldf = gdi32.SelectObject(hdc, hfont)
    user32.DrawTextW(hdc, "Save As - حفظ باسم", -1, ctypes.byref(rc), 0x20 | 0x04 | 0x01)
    raw = ctypes.string_at(bits, 520 * 120 * 4)
    gdi32.SelectObject(hdc, oldf)
    gdi32.DeleteObject(hfont)
    gdi32.SelectObject(hdc, old)
    gdi32.DeleteObject(bmp)
    gdi32.DeleteDC(hdc)
    bidi_img = Image.frombytes("RGB", (520, 120), raw, "raw", "BGRX")
    ar_res = ocr.run_ocr_on_image(bidi_img, language="auto", search_text="حفظ باسم")
    assert "حفظ باسم" in ar_res["text"]
    assert ar_res["matches"][0]["text"] == "حفظ باسم"
    assert ar_res["matches"][0]["center"][0] > 260

    compact = ocr.format_ocr_compact(res, include_words=False)
    assert compact["line_count"] >= 1
    assert isinstance(compact["lines"][0], str)
    assert "raw_lines" not in compact

    langs = ocr.list_ocr_languages()
    assert any(l["tag"].lower().startswith("en") for l in langs)


def test_region_resolve_and_frame_signature_ocr_skip(monkeypatch: pytest.MonkeyPatch) -> None:
    base = Rect(100, 200, 900, 800)
    rel = resolve_region_rect(base, [10, 20, 210, 120], region_relative=True)
    assert rel == Rect(110, 220, 310, 320)
    with pytest.raises(ValueError):
        resolve_region_rect(base, [1, 2, 3])

    same_img = Image.new("RGB", (200, 100), "white")
    sig1 = compute_frame_signature(same_img)
    sig2 = compute_frame_signature(same_img.copy())
    assert sig1 == sig2

    ocr_calls = [0]
    monkeypatch.setattr(uia, "capture_rect", lambda rect=None, hwnd=None, prefer_window_dc=False: (same_img, Rect(0, 0, 200, 100)))

    def _fake_ocr(img, origin=None, language="en-US", search_text="", case_sensitive=False):
        ocr_calls[0] += 1
        return {"matches": []}

    monkeypatch.setattr(uia, "run_ocr_on_image", _fake_ocr)
    with pytest.raises(TimeoutError):
        uia.wait_for_ui_condition(ocr_text="Never", full_screen=True, timeout_seconds=0.35, poll_interval=0.05)
    assert ocr_calls[0] == 1


def test_wait_for_does_not_evict_global_ref_store(monkeypatch: pytest.MonkeyPatch) -> None:
    orig = RefSnapshot(
        snapshot_id="keep_me",
        created_at=time.time(),
        target_hwnd=101,
        window_title="App",
        capture_rect=Rect(0, 0, 500, 500),
        elements={
            1: UIElementRef(
                ref_id=1,
                hwnd=101,
                control_type="Button",
                name="Save",
                automation_id="btnSave",
                rect=Rect(10, 10, 80, 40),
                is_enabled=True,
                depth=1,
            )
        },
    )
    uia.GLOBAL_REF_STORE.save(orig)

    win = WindowInfo(
        hwnd=101,
        pid=100,
        process_name="app.exe",
        title="App",
        class_name="AppClass",
        rect=Rect(0, 0, 500, 500),
        is_visible=True,
        is_minimized=False,
        is_maximized=False,
        is_foreground=True,
    )
    monkeypatch.setattr(uia, "resolve_window", lambda **kw: win)
    monkeypatch.setattr(uia, "find_uia_element", lambda **kw: orig.elements[1])

    res = uia.wait_for_ui_condition(element_name="Save", element_state="enabled", timeout_seconds=0.5)
    assert res["ok"] is True
    assert uia.GLOBAL_REF_STORE.get_snapshot("keep_me") is orig


def test_desktop_act_selectors_observe_after_and_ensure_window(monkeypatch: pytest.MonkeyPatch) -> None:
    win = WindowInfo(
        hwnd=701,
        pid=7001,
        process_name="editor.exe",
        title="Editor",
        class_name="EditorWin",
        rect=Rect(0, 0, 1000, 700),
        is_visible=True,
        is_minimized=False,
        is_maximized=False,
        is_foreground=True,
    )
    save_btn = UIElementRef(
        ref_id=1,
        hwnd=701,
        control_type="Button",
        name="Save",
        automation_id="btnSave",
        rect=Rect(200, 50, 280, 90),
        is_enabled=True,
        depth=2,
        patterns=["invoke"],
    )
    slider = UIElementRef(
        ref_id=2,
        hwnd=701,
        control_type="Slider",
        name="Zoom",
        automation_id="sldZoom",
        rect=Rect(300, 50, 500, 80),
        is_enabled=True,
        depth=2,
        patterns=["range"],
        value_preview="50",
    )
    snap_after = RefSnapshot(
        snapshot_id="after1",
        created_at=time.time(),
        target_hwnd=701,
        window_title="Editor",
        capture_rect=win.rect,
        elements={1: save_btn, 2: slider},
    )

    monkeypatch.setattr(server, "check_failsafe", lambda config=None: None)
    monkeypatch.setattr(server, "resolve_window", lambda **kw: win)
    monkeypatch.setattr(server, "find_uia_element", lambda **kw: slider if kw.get("name") == "Zoom" else save_btn)
    monkeypatch.setattr(server, "inspect_window_uia", lambda **kw: snap_after)
    monkeypatch.setattr(
        server,
        "win_manage_window",
        lambda **kw: {"action": kw["action"], "status": "focused_existing", "window": win.to_dict()},
    )

    clicked: list[tuple[int, int]] = []
    uia_acts: list[dict[str, Any]] = []
    monkeypatch.setattr(server, "click_mouse", lambda **kw: clicked.append((kw["x"], kw["y"])))
    monkeypatch.setattr(server, "move_mouse", lambda *a, **kw: None)
    monkeypatch.setattr(
        server,
        "perform_uia_action",
        lambda **kw: uia_acts.append(kw) or {"ref": kw["elem"].ref_id, "uia_action": kw["action"]},
    )

    raw = server.desktop_act(
        actions=[
            {"type": "ensure_window", "process_name": "editor.exe"},
            {"type": "click", "name": "Save", "control_type": "Button"},
            {"type": "uia_set_value", "name": "Zoom", "value": 80},
            {"type": "uia_scroll", "name": "Zoom", "direction": "down", "amount": "small"},
        ],
        pace="balanced",
        step_delay_ms=0,
        observe_after="compact",
    )
    parsed = json.loads(raw)
    assert parsed["pace"] == "balanced"
    assert parsed["executed"] == 4
    assert all(r["ok"] for r in parsed["results"])
    assert clicked == [(240, 70)]
    assert uia_acts[0]["value"] == 80.0
    assert uia_acts[1]["direction"] == "down"
    assert parsed["observation"]["snapshot_id"] == "after1"
    assert parsed["observation"]["element_count"] == 2


def test_compact_list_windows_multimonitor_snap_and_diff(monkeypatch: pytest.MonkeyPatch) -> None:
    win1 = WindowInfo(
        hwnd=11,
        pid=101,
        process_name="notepad.exe",
        title="Doc1",
        class_name="Notepad",
        rect=Rect(10, 10, 500, 400),
        is_visible=True,
        is_minimized=False,
        is_maximized=False,
        is_foreground=True,
    )
    mons = [
        {"device": "M1", "primary": True, "bounds": Rect(0, 0, 1920, 1080).to_dict(), "work_area": Rect(0, 0, 1920, 1040).to_dict(), "dpi": 96, "scale": 1.0},
        {"device": "M2", "primary": False, "bounds": Rect(1920, 0, 3840, 1080).to_dict(), "work_area": Rect(1920, 0, 3840, 1040).to_dict(), "dpi": 120, "scale": 1.25},
    ]
    monkeypatch.setattr(server, "win_list_windows", lambda **kw: [win1])
    monkeypatch.setattr(server, "get_monitors_info", lambda: mons)

    compact_wins = json.loads(server.list_windows(compact=True))
    assert compact_wins["count"] == 1
    assert isinstance(compact_wins["windows"][0], str)
    assert "notepad.exe" in compact_wins["windows"][0]

    monkeypatch.setattr(windows_api, "get_monitors_info", lambda: mons)
    monkeypatch.setattr(windows_api, "get_monitor_for_rect", lambda _r: mons[0])
    next_mon = windows_api._resolve_snap_monitor(win1.rect, monitor="next")
    assert next_mon["device"] == "M2"

    old_snap = RefSnapshot(
        snapshot_id="s1",
        created_at=1.0,
        target_hwnd=11,
        window_title="Doc1",
        capture_rect=win1.rect,
        elements={
            1: UIElementRef(1, 11, "CheckBox", "Bold", "chkBold", Rect(10, 10, 50, 30), True, 1, states=["unchecked"]),
        },
    )
    new_snap = RefSnapshot(
        snapshot_id="s2",
        created_at=2.0,
        target_hwnd=11,
        window_title="Doc1",
        capture_rect=win1.rect,
        elements={
            1: UIElementRef(1, 11, "CheckBox", "Bold", "chkBold", Rect(10, 10, 50, 30), True, 1, states=["checked"]),
            2: UIElementRef(2, 11, "Button", "Apply", "btnApply", Rect(60, 10, 120, 30), True, 1),
        },
    )
    diff = new_snap.diff_against(old_snap)
    assert len(diff["changed"]) == 1
    assert len(diff["added"]) == 1
    assert diff["removed"] == []

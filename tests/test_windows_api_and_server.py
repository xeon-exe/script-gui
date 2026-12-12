"""Tests for Win32 structs, RefStore, MCP tools, and real stdio MCP handshake."""

import asyncio
import ctypes
import json
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from script_gui import server, windows_api
from script_gui.models import Rect, RefSnapshot, UIElementRef, WindowInfo
from script_gui.uia import RefStore
from script_gui.windows_api import INPUT, _resolve_vk


def test_win32_input_struct_size_and_vk_mapping() -> None:
    # 64-bit Windows SendInput requires INPUT struct size == 40 bytes.
    if ctypes.sizeof(ctypes.c_void_p) == 8:
        assert ctypes.sizeof(INPUT) == 40
    assert _resolve_vk("enter") == 0x0D
    assert _resolve_vk("ctrl") == 0x11
    assert _resolve_vk("f5") == 0x74
    assert _resolve_vk("a") == ord("A")
    with pytest.raises(ValueError, match="Unknown key"):
        _resolve_vk("nonexistent_key_xyz")


def test_ref_store_eviction_and_lookup() -> None:
    store = RefStore(max_snapshots=2)
    for idx in range(3):
        elem = UIElementRef(
            ref_id=1,
            hwnd=100 + idx,
            control_type="Button",
            name=f"Btn{idx}",
            automation_id="",
            rect=Rect(0, 0, 50, 30),
            is_enabled=True,
            depth=1,
        )
        store.save(
            RefSnapshot(
                snapshot_id=f"snap{idx}",
                created_at=time.time(),
                target_hwnd=100 + idx,
                window_title=f"Win{idx}",
                capture_rect=Rect(0, 0, 100, 100),
                elements={1: elem},
            )
        )

    assert store.get_snapshot("snap0") is None
    snap, resolved = store.resolve_ref(1)
    assert snap.snapshot_id == "snap2"
    assert resolved.name == "Btn2"

    with pytest.raises(ValueError, match="not found"):
        store.resolve_ref(99)


def test_mcp_tool_batch_and_guardrails(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_win = WindowInfo(
        hwnd=555,
        pid=1234,
        process_name="notepad.exe",
        title="Test - Notepad",
        class_name="Notepad",
        rect=Rect(100, 100, 800, 600),
        is_visible=True,
        is_minimized=False,
        is_maximized=False,
        is_foreground=True,
    )
    antigravity_win = WindowInfo(
        hwnd=999,
        pid=4321,
        process_name="Antigravity.exe",
        title="Antigravity",
        class_name="Chrome_WidgetWin_1",
        rect=Rect(0, 0, 1200, 800),
        is_visible=True,
        is_minimized=False,
        is_maximized=False,
        is_foreground=True,
    )
    snap = RefSnapshot(
        snapshot_id="testsnap",
        created_at=time.time(),
        target_hwnd=555,
        window_title="Test - Notepad",
        capture_rect=fake_win.rect,
        elements={
            1: UIElementRef(
                ref_id=1,
                hwnd=555,
                control_type="Edit",
                name="Editor",
                automation_id="15",
                rect=Rect(150, 150, 450, 350),
                is_enabled=True,
                depth=1,
            ),
            2: UIElementRef(
                ref_id=2,
                hwnd=999,
                control_type="Button",
                name="Stop",
                automation_id="",
                rect=Rect(50, 50, 120, 90),
                is_enabled=True,
                depth=1,
            ),
        },
    )
    server.GLOBAL_REF_STORE.save(snap)

    recorded: list[tuple[str, Any]] = []
    monkeypatch.setattr(
        server,
        "resolve_window",
        lambda hwnd=None, title_contains=None, process_name=None: (
            antigravity_win if hwnd == 999 else fake_win
        ),
    )
    monkeypatch.setattr(
        server,
        "click_mouse",
        lambda **kwargs: recorded.append(
            ("click", (kwargs["x"], kwargs["y"], kwargs.get("move_duration_ms"), kwargs.get("hover_ms")))
        ),
    )
    monkeypatch.setattr(server, "move_mouse", lambda x, y, duration_ms=0: recorded.append(("move", (x, y, duration_ms))))
    monkeypatch.setattr(
        server,
        "win_type_text",
        lambda **kwargs: recorded.append(("type", (kwargs["text"], kwargs.get("char_delay_ms")))) or "unicode",
    )
    monkeypatch.setattr(
        server,
        "press_keys",
        lambda **kwargs: recorded.append(("keys", kwargs["keys"])),
    )
    monkeypatch.setattr(server, "check_failsafe", lambda config=None: None)

    raw_res = server.desktop_act(
        actions=[
            {"type": "click", "ref": 1},
            {"type": "type_text", "text": "مرحبا Script", "press_enter": True},
            {"type": "hotkey", "keys": "ctrl+s"},
        ],
        step_delay_ms=0,
    )
    parsed = json.loads(raw_res)
    assert parsed["pace"] == "visual"
    assert parsed["executed"] == 3
    assert all(r["ok"] for r in parsed["results"])
    assert recorded == [
        ("click", (300, 250, 450, 120)),
        ("type", ("مرحبا Script", 22)),
        ("keys", "ctrl+s"),
    ]

    # Fast pace explicitly disables cursor/typing animation delays.
    recorded.clear()
    fast_res = json.loads(
        server.desktop_act(
            actions=[
                {"type": "click", "ref": 1},
                {"type": "type_text", "text": "fast"},
            ],
            pace="fast",
            step_delay_ms=0,
        )
    )
    assert fast_res["pace"] == "fast"
    assert recorded == [
        ("click", (300, 250, 0, 0)),
        ("type", ("fast", 0)),
    ]

    with pytest.raises(ValueError, match="Unsupported pace"):
        server.desktop_act(actions=[{"type": "sleep", "seconds": 0}], pace="turbo")

    # Self-protection must block targeting Antigravity window ref=2.
    with pytest.raises(PermissionError, match="Antigravity"):
        server.desktop_act(actions={"type": "click", "ref": 2})

    # Drag, scroll, uia_invoke, wait_for, and ocr_screen paths.
    monkeypatch.setattr(server, "drag_mouse", lambda *a, **kw: recorded.append(("drag", a[:4])))
    monkeypatch.setattr(server, "scroll_mouse", lambda **kw: recorded.append(("scroll", kw["clicks"])))
    monkeypatch.setattr(
        server,
        "perform_uia_action",
        lambda elem, action, text="": {"ref": elem.ref_id, "uia_action": action},
    )
    monkeypatch.setattr(
        server,
        "wait_for_ui_condition",
        lambda **kw: {"ok": True, "state": kw["state"]},
    )

    extra_res = json.loads(
        server.desktop_act(
            actions=[
                {"type": "drag", "from_ref": 1, "to_ref": 1},
                {"type": "scroll", "ref": 1, "clicks": -5},
                {"type": "uia_invoke", "ref": 1},
                {"type": "wait_for", "title_contains": "Notepad", "state": "present"},
            ],
            step_delay_ms=0,
        )
    )
    assert extra_res["executed"] == 4
    assert all(r["ok"] for r in extra_res["results"])

    from PIL import Image, ImageDraw, ImageFont

    ocr_img = Image.new("RGB", (480, 120), "white")
    d = ImageDraw.Draw(ocr_img)
    d.text((20, 35), "SAVE FILE", fill="black", font=ImageFont.truetype(r"C:\Windows\Fonts\arial.ttf", 34))
    monkeypatch.setattr(
        server,
        "capture_rect",
        lambda rect=None, hwnd=None, prefer_window_dc=False: (ocr_img, fake_win.rect),
    )
    ocr_payload = json.loads(server.ocr_screen(hwnd=555, language="en-US", search_text="SAVE"))
    assert "SAVE" in ocr_payload["text"].upper()
    assert len(ocr_payload["matches"]) >= 1

    # Validation checks.
    with pytest.raises(ValueError, match="empty"):
        server.desktop_act(actions=[])
    with pytest.raises(ValueError, match="max limit"):
        server.desktop_act(actions=[{"type": "sleep", "seconds": 0}] * 26)
    with pytest.raises(ValueError, match="Unknown action type"):
        server.desktop_act(actions=[{"type": "teleport"}])
    with pytest.raises(ValueError, match="sleep seconds"):
        server.desktop_act(actions=[{"type": "sleep", "seconds": 99}])

    # stop_on_error=False collects errors without raising.
    res_continue = json.loads(
        server.desktop_act(
            actions=[
                {"type": "teleport"},
                {"type": "sleep", "seconds": 0.01},
            ],
            stop_on_error=False,
            step_delay_ms=0,
        )
    )
    assert res_continue["executed"] == 2
    assert res_continue["results"][0]["ok"] is False
    assert res_continue["results"][1]["ok"] is True


def test_observe_ui_minimized_and_som_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    from PIL import Image

    minimized_win = WindowInfo(
        hwnd=777,
        pid=2222,
        process_name="calc.exe",
        title="Calculator",
        class_name="ApplicationFrameWindow",
        rect=Rect(0, 0, 0, 0),
        is_visible=True,
        is_minimized=True,
        is_maximized=False,
        is_foreground=False,
    )
    monkeypatch.setattr(server, "resolve_window", lambda hwnd=None, title_contains=None, process_name=None: minimized_win)
    min_res = server.observe_ui(hwnd=777)
    min_json = json.loads(min_res[0].text)
    assert "minimized" in min_json["error"].lower()

    active_win = WindowInfo(
        hwnd=778,
        pid=2222,
        process_name="calc.exe",
        title="Calculator",
        class_name="ApplicationFrameWindow",
        rect=Rect(50, 50, 450, 650),
        is_visible=True,
        is_minimized=False,
        is_maximized=False,
        is_foreground=True,
    )
    fake_snap = RefSnapshot(
        snapshot_id="calc1",
        created_at=time.time(),
        target_hwnd=778,
        window_title="Calculator",
        capture_rect=active_win.rect,
        elements={
            1: UIElementRef(
                ref_id=1,
                hwnd=778,
                control_type="Button",
                name="Seven",
                automation_id="num7Button",
                rect=Rect(80, 200, 150, 260),
                is_enabled=True,
                depth=2,
                patterns=["invoke"],
            )
        },
    )
    monkeypatch.setattr(server, "resolve_window", lambda hwnd=None, title_contains=None, process_name=None: active_win)
    monkeypatch.setattr(server, "inspect_window_uia", lambda **kwargs: fake_snap)
    monkeypatch.setattr(
        server,
        "capture_rect",
        lambda rect=None, hwnd=None, prefer_window_dc=False: (Image.new("RGB", (400, 600), "white"), active_win.rect),
    )

    # Auto screenshot (include_screenshot=None) skips image when UIA elements exist,
    # and returns compact 1-line strings when compact=True.
    obs_auto = server.observe_ui(hwnd=778)
    assert len(obs_auto) == 1
    auto_meta = json.loads(obs_auto[0].text)
    assert auto_meta["elements"][0].startswith("[1] Button 'Seven' @(115,230)")
    assert "screenshot_skipped" in auto_meta

    # Auto screenshot attaches image automatically when UIA finds 0 elements (e.g. games).
    empty_snap = RefSnapshot(
        snapshot_id="empty1",
        created_at=time.time(),
        target_hwnd=778,
        window_title="Game",
        capture_rect=active_win.rect,
        elements={},
    )
    monkeypatch.setattr(server, "inspect_window_uia", lambda **kwargs: empty_snap)
    obs_game = server.observe_ui(hwnd=778)
    assert len(obs_game) == 2
    assert obs_game[1].type == "image"

    # Restore fake_snap and verify explicit include_screenshot=True + compact=False.
    monkeypatch.setattr(server, "inspect_window_uia", lambda **kwargs: fake_snap)
    obs = server.observe_ui(hwnd=778, include_screenshot=True, annotate_som=True, compact=False)
    assert len(obs) == 2
    obs_meta = json.loads(obs[0].text)
    assert obs_meta["snapshot_id"] == "calc1"
    assert isinstance(obs_meta["elements"][0], dict)
    assert obs_meta["screenshot"]["annotated_som"] is True
    assert obs_meta["screenshot"]["coordinate_space"] == "physical_screen_pixels"
    assert obs_meta["screenshot"]["image_scale"] == {"x": 1.0, "y": 1.0}
    assert obs[1].type == "image"
    assert obs[1].mime_type == "image/png"


def test_stdio_mcp_server_end_to_end() -> None:
    proj_root = Path(__file__).resolve().parents[1]

    async def _run() -> list[str]:
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "script_gui.server"],
            cwd=str(proj_root),
            env={"PYTHONUTF8": "1"},
        )
        async with stdio_client(params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                tools_resp = await session.list_tools()
                names = [t.name for t in tools_resp.tools]
                log_resp = await session.call_tool("get_action_log", {"limit": 5})
                assert not log_resp.is_error
                win_resp = await session.call_tool("list_windows", {})
                assert not win_resp.is_error
                return names

    tool_names = asyncio.run(_run())
    assert set(tool_names) == {
        "list_windows",
        "manage_window",
        "observe_ui",
        "desktop_act",
        "ocr_screen",
        "get_action_log",
    }


def test_smooth_move_char_delay_and_launch_cwd(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    points: list[tuple[int, int]] = []
    monkeypatch.setattr(windows_api, "check_failsafe", lambda config=None: None)
    monkeypatch.setattr("script_gui.dpi.get_cursor_pos", lambda: (100, 100))
    monkeypatch.setattr(windows_api, "_send_abs_mouse_move", lambda x, y: points.append((x, y)))
    monkeypatch.setattr(windows_api.time, "sleep", lambda _s: None)

    windows_api.move_mouse(500, 300, duration_ms=120)
    assert len(points) >= 8
    assert points[-1] == (500, 300)

    sent_batches: list[int] = []
    monkeypatch.setattr(windows_api, "_send_inputs", lambda batch: sent_batches.append(len(batch)))
    windows_api._send_unicode_text("ABC", char_delay_ms=10)
    assert len(sent_batches) == 3

    fake_exe = tmp_path / "Game.exe"
    fake_exe.write_bytes(b"MZ")
    popen_calls: list[dict[str, Any]] = []

    class _FakeProc:
        pid = 4242

    def _fake_popen(cmd: list[str], cwd: str | None = None, shell: bool = False) -> _FakeProc:
        popen_calls.append({"cmd": cmd, "cwd": cwd, "shell": shell})
        return _FakeProc()

    monkeypatch.setattr(windows_api.subprocess, "Popen", _fake_popen)
    launch_res = windows_api.manage_window(action="launch", app_path=str(fake_exe))
    assert launch_res["pid"] == 4242
    assert launch_res["cwd"] == str(tmp_path)
    assert popen_calls == [{"cmd": [str(fake_exe)], "cwd": str(tmp_path), "shell": False}]


def test_open_start_and_focus_window_batch_and_compact_line(monkeypatch: pytest.MonkeyPatch) -> None:
    elem = UIElementRef(
        ref_id=5,
        hwnd=100,
        control_type="Edit",
        name="Search\nBox",
        automation_id="searchId",
        rect=Rect(10, 20, 110, 60),
        is_enabled=False,
        depth=1,
        patterns=["value"],
        value_preview="hello world",
    )
    line = elem.to_compact_line()
    assert line == "[5] Edit 'Search Box' @(60,40) [value] id=searchId val='hello world' (disabled)"

    events: list[str] = []
    monkeypatch.setattr(server, "check_failsafe", lambda config=None: None)
    monkeypatch.setattr(
        server,
        "open_start_menu",
        lambda allow_protected_windows=False, config=None: events.append("open_start") or {"action": "open_start"},
    )
    monkeypatch.setattr(
        server,
        "win_manage_window",
        lambda **kwargs: events.append(f"focus:{kwargs.get('title_contains')}") or {"window": {"title": "Calc"}},
    )
    res = json.loads(
        server.desktop_act(
            actions=[
                {"type": "open_start"},
                {"type": "focus_window", "title_contains": "Calc"},
            ],
            step_delay_ms=0,
        )
    )
    assert res["executed"] == 2
    assert events == ["open_start", "focus:Calc"]

    # Verify windows_api.open_start_menu switches away from Antigravity before sending Win key.
    antigravity_fg = WindowInfo(
        hwnd=999,
        pid=1,
        process_name="Antigravity.exe",
        title="Antigravity",
        class_name="Chrome_WidgetWin_1",
        rect=Rect(0, 0, 1920, 1140),
        is_visible=True,
        is_minimized=False,
        is_maximized=True,
        is_foreground=True,
    )
    monkeypatch.setattr(windows_api, "check_failsafe", lambda config=None: None)
    monkeypatch.setattr(windows_api, "get_window_info", lambda hwnd, fg_hwnd=None: antigravity_fg)
    monkeypatch.setattr(windows_api.user32, "GetForegroundWindow", lambda: 999)
    monkeypatch.setattr(windows_api.user32, "FindWindowW", lambda cls, name: 888 if cls == "Shell_TrayWnd" else 0)
    win_calls: list[Any] = []
    monkeypatch.setattr(windows_api, "focus_window", lambda h, **kw: win_calls.append(("focus_shell", h)))
    monkeypatch.setattr(windows_api, "press_keys", lambda keys, **kw: win_calls.append(("keys", keys)))
    monkeypatch.setattr(windows_api.time, "sleep", lambda _s: None)

    out = windows_api.open_start_menu()
    assert out == {"action": "open_start"}
    assert win_calls == [("focus_shell", 888), ("keys", "win")]


def test_v030_snap_click_text_uia_toggle_and_secret_logging(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from PIL import Image
    from script_gui import uia as uia_mod
    from script_gui.guardrails import ActionLogger

    # Test _compute_snap_rect and manage_window(action="snap")
    work = Rect(0, 0, 1920, 1140)
    cur = Rect(100, 100, 900, 700)
    assert windows_api._compute_snap_rect(work, "left", cur) == Rect(0, 0, 960, 1140)
    assert windows_api._compute_snap_rect(work, "right", cur) == Rect(960, 0, 1920, 1140)
    assert windows_api._compute_snap_rect(work, "bottom_right", cur) == Rect(960, 570, 1920, 1140)
    centered = windows_api._compute_snap_rect(work, "center", cur)
    assert centered.width == 800 and centered.height == 600
    assert centered.left == 560 and centered.top == 270
    with pytest.raises(ValueError, match="Unsupported snap_position"):
        windows_api._compute_snap_rect(work, "diagonal", cur)

    target_win = WindowInfo(
        hwnd=600,
        pid=2000,
        process_name="notepad.exe",
        title="CanvasApp",
        class_name="CanvasClass",
        rect=Rect(100, 100, 700, 500),
        is_visible=True,
        is_minimized=False,
        is_maximized=False,
        is_foreground=True,
    )
    snap = RefSnapshot(
        snapshot_id="v03snap",
        created_at=time.time(),
        target_hwnd=600,
        window_title="CanvasApp",
        capture_rect=target_win.rect,
        elements={
            1: UIElementRef(
                ref_id=1,
                hwnd=600,
                control_type="CheckBox",
                name="AutoSave",
                automation_id="chkAuto",
                rect=Rect(120, 140, 220, 170),
                is_enabled=True,
                depth=2,
                patterns=["toggle"],
                states=["unchecked"],
            )
        },
    )
    server.GLOBAL_REF_STORE.save(snap)

    tmp_logger = ActionLogger(log_path=tmp_path / "audit.jsonl")
    monkeypatch.setattr(server, "_LOGGER", tmp_logger)
    monkeypatch.setattr(server, "check_failsafe", lambda config=None: None)
    monkeypatch.setattr(
        server,
        "resolve_window",
        lambda hwnd=None, title_contains=None, process_name=None: target_win,
    )
    monkeypatch.setattr(
        server,
        "capture_rect",
        lambda rect=None, hwnd=None, prefer_window_dc=False: (
            Image.new("RGB", (600, 400), "white"),
            target_win.rect,
        ),
    )
    monkeypatch.setattr(
        server,
        "run_ocr_on_image",
        lambda img, origin=None, language="en-US", search_text="", case_sensitive=False: {
            "language": language,
            "text": "Play Now",
            "matches": [{"text": "Play", "rect": [200, 200, 260, 230], "center": [230, 215]}],
        },
    )

    clicks: list[tuple[int, int, int]] = []
    moves: list[tuple[int, int]] = []
    uia_calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        server,
        "click_mouse",
        lambda **kw: clicks.append((kw["x"], kw["y"], kw.get("clicks", 1))),
    )
    monkeypatch.setattr(server, "move_mouse", lambda x, y, duration_ms=0: moves.append((x, y)))
    monkeypatch.setattr(
        server,
        "perform_uia_action",
        lambda elem, action, text="", state="toggle": uia_calls.append((action, state))
        or {"ref": elem.ref_id, "uia_action": action, "state": state},
    )
    monkeypatch.setattr(server, "win_type_text", lambda **kw: "unicode")

    res = json.loads(
        server.desktop_act(
            actions=[
                {"type": "click_text", "text": "Play", "title_contains": "CanvasApp"},
                {"type": "move_to_text", "text": "Play", "title_contains": "CanvasApp"},
                {"type": "uia_toggle", "ref": 1, "state": "on"},
                {"type": "uia_scroll", "ref": 1},
                {"type": "type_text", "text": "SuperSecret123", "secret": True},
            ],
            pace="fast",
            step_delay_ms=0,
        )
    )
    assert res["executed"] == 5
    assert all(r["ok"] for r in res["results"])
    assert clicks == [(230, 215, 1)]
    assert (230, 215) in moves
    assert uia_calls == [("uia_toggle", "on"), ("uia_scroll", "toggle")]

    # Ensure secret was masked in error logging too and clear/filter work
    with pytest.raises(RuntimeError):
        monkeypatch.setattr(server, "win_type_text", lambda **kw: (_ for _ in ()).throw(RuntimeError("boom")))
        server.desktop_act(
            actions=[{"type": "type_text", "text": "TopSecretToken", "secret": True}],
            pace="fast",
        )
    raw_log = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    assert "TopSecretToken" not in raw_log
    assert "SuperSecret123" not in raw_log

    filtered = json.loads(server.get_action_log(limit=10, status_filter="error"))
    assert filtered["count"] == 1
    assert filtered["events"][0]["target"]["text"] == "<secret>"

    # Test uia.wait_for_ui_condition with ocr_text
    monkeypatch.setattr(
        uia_mod,
        "capture_rect",
        lambda rect=None, hwnd=None, prefer_window_dc=False: (Image.new("RGB", (200, 100), "white"), Rect(0, 0, 200, 100)),
    )
    monkeypatch.setattr(
        uia_mod,
        "run_ocr_on_image",
        lambda img, origin=None, language="en-US", search_text="", case_sensitive=False: {
            "matches": [{"text": "Ready", "rect": [10, 10, 80, 40], "center": [45, 25]}]
        },
    )
    wait_res = uia_mod.wait_for_ui_condition(ocr_text="Ready", full_screen=True, timeout_seconds=1.0)
    assert wait_res["ok"] is True
    assert wait_res["ocr_match"]["text"] == "Ready"

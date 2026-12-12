"""Tests for agent cursor indicator and left-click user takeover with 5s idle resume."""

from __future__ import annotations

import json
import time
from typing import Any

import pytest

from script_gui import cursor_indicator, server, session_control, user_takeover, windows_api
from script_gui.cursor_indicator import _AgentCursorManager, _render_agent_cursor_rgba
from script_gui.models import Rect, WindowInfo
from script_gui.user_takeover import (
    LLMHF_INJECTED,
    LLMHF_LOWER_IL_INJECTED,
    SCRIPT_GUI_EXTRA_INFO,
    WM_LBUTTONDOWN,
    WM_MOUSEMOVE,
    UserTakeoverGuard,
    is_physical_user_mouse_event,
)


def test_agent_cursor_render_and_scope_restores_on_error(monkeypatch: pytest.MonkeyPatch) -> None:
    img = _render_agent_cursor_rgba(32)
    assert img.size == (32, 32)
    assert img.mode == "RGBA"
    # Verify transparent background and vivid blue cursor body.
    assert img.getpixel((31, 0))[3] == 0
    r, g, b, a = img.getpixel((6, 12))
    assert a == 255 and b > r and b >= 200

    mgr = _AgentCursorManager()
    events: list[str] = []
    monkeypatch.setattr(mgr, "_apply_now", lambda: events.append("apply") or setattr(mgr, "_applied", True))
    monkeypatch.setattr(mgr, "_restore_now", lambda: events.append("restore") or setattr(mgr, "_applied", False))
    monkeypatch.setattr(cursor_indicator, "_CURSOR_MGR", mgr)
    monkeypatch.setenv("SCRIPT_GUI_VISUAL_CURSOR", "1")

    with cursor_indicator.agent_cursor_scope(True):
        assert mgr.is_applied
        mgr.set_paused(True)
        assert not mgr.is_applied
        mgr.set_paused(False)
        assert mgr.is_applied

    assert not mgr.is_applied
    assert events == ["apply", "restore", "apply", "restore"]

    events.clear()
    with pytest.raises(RuntimeError, match="boom"):
        with cursor_indicator.agent_cursor_scope(True):
            raise RuntimeError("boom")
    assert events == ["apply", "restore"]
    assert not mgr.is_applied


def test_physical_vs_synthetic_mouse_event_filtering() -> None:
    assert is_physical_user_mouse_event(WM_LBUTTONDOWN, 0, 0) is True
    assert is_physical_user_mouse_event(WM_MOUSEMOVE, 0, 0) is True
    assert is_physical_user_mouse_event(WM_LBUTTONDOWN, LLMHF_INJECTED, 0) is False
    assert is_physical_user_mouse_event(WM_LBUTTONDOWN, LLMHF_LOWER_IL_INJECTED, 0) is False
    assert is_physical_user_mouse_event(WM_LBUTTONDOWN, 0, SCRIPT_GUI_EXTRA_INFO) is False


def test_takeover_guard_pause_jitter_and_idle_resume(monkeypatch: pytest.MonkeyPatch) -> None:
    guard = UserTakeoverGuard()
    cursor_states: list[bool] = []
    monkeypatch.setattr(user_takeover, "set_agent_cursor_paused", lambda p: cursor_states.append(p))
    monkeypatch.setattr(user_takeover, "check_failsafe", lambda config=None: None)
    monkeypatch.setattr(user_takeover.user32, "GetAsyncKeyState", lambda _vk: 0)

    clock = [100.0]
    monkeypatch.setattr(user_takeover.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(user_takeover.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))

    with guard._state_lock:
        guard._armed_depth = 1

    # Synthetic left-click from agent must NOT trigger user takeover.
    guard._handle_event(WM_LBUTTONDOWN, 500, 500, LLMHF_INJECTED, 0)
    assert not guard.is_paused
    guard._handle_event(WM_LBUTTONDOWN, 500, 500, 0, SCRIPT_GUI_EXTRA_INFO)
    assert not guard.is_paused

    # Real user left-click triggers pause.
    guard._handle_event(WM_LBUTTONDOWN, 500, 500, 0, 0)
    assert guard.is_paused
    assert guard.interrupt_count == 1

    # Micro-jitter (< 4px) after 2s must NOT reset activity timer.
    clock[0] = 102.0
    guard._handle_event(WM_MOUSEMOVE, 501, 501, 0, 0)
    assert guard._last_activity_ts == 100.0

    # Real movement (>= 4px) DOES reset activity timer to 102.5.
    clock[0] = 102.5
    guard._handle_event(WM_MOUSEMOVE, 520, 510, 0, 0)
    assert guard._last_activity_ts == 102.5

    # wait_if_paused waits until 5.0s after 102.5 (= 107.5), restores cursor during pause, then re-applies.
    resumed = guard.wait_if_paused(resume_idle_seconds=5.0)
    assert resumed is True
    assert not guard.is_paused
    assert clock[0] >= 107.5
    assert cursor_states == [True, False]


def test_drag_mouse_releases_button_on_mid_drag_takeover(monkeypatch: pytest.MonkeyPatch) -> None:
    sent_flags: list[int] = []

    def _capture_inputs(batch: list[Any]) -> None:
        for inp in batch:
            sent_flags.append(int(inp.union.mi.dwFlags))

    monkeypatch.setattr(windows_api, "_send_inputs", _capture_inputs)
    monkeypatch.setattr(windows_api, "assert_point_allowed", lambda *a, **kw: None)
    monkeypatch.setattr(windows_api, "check_failsafe", lambda config=None: None)
    monkeypatch.setattr(windows_api, "move_mouse", lambda x, y, duration_ms=0: None)
    monkeypatch.setattr(windows_api.time, "sleep", lambda _s: None)

    pause_calls = [0]

    class _FakeGuard:
        def __init__(self) -> None:
            self._checks = 0

        @property
        def is_paused(self) -> bool:
            self._checks += 1
            return self._checks == 2

        def wait_if_paused(self, **_kw: Any) -> bool:
            pause_calls[0] += 1
            return pause_calls[0] == 2

    monkeypatch.setattr(windows_api, "GLOBAL_TAKEOVER_GUARD", _FakeGuard())
    windows_api.drag_mouse(100, 100, 300, 300, duration_ms=60)

    assert sent_flags.count(windows_api.MOUSEEVENTF_LEFTDOWN) == 2
    assert sent_flags.count(windows_api.MOUSEEVENTF_LEFTUP) == 2


def test_desktop_act_reports_user_interruptions(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_win = WindowInfo(
        hwnd=400,
        pid=4000,
        process_name="notepad.exe",
        title="Notes",
        class_name="Notepad",
        rect=Rect(0, 0, 800, 600),
        is_visible=True,
        is_minimized=False,
        is_maximized=False,
        is_foreground=True,
    )
    monkeypatch.setattr(server, "check_failsafe", lambda config=None: None)
    monkeypatch.setattr(server, "resolve_window", lambda **kw: fake_win)
    monkeypatch.setattr(server, "click_mouse", lambda **kw: None)

    class _FakeGuard:
        interrupt_count = 2

        def wait_if_paused(self, **_kw: Any) -> bool:
            return True

    from contextlib import contextmanager

    @contextmanager
    def _fake_takeover_scope(enabled: bool = True):
        yield _FakeGuard()

    monkeypatch.setattr(server, "user_takeover_scope", _fake_takeover_scope)
    out = json.loads(
        server.desktop_act(
            actions=[{"type": "click", "x": 150, "y": 150}],
            pace="fast",
            step_delay_ms=0,
        )
    )
    assert out["user_interruptions"] == 2
    assert out["executed"] == 1


def test_continuous_blue_cursor_session_pause_and_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    mgr = _AgentCursorManager()
    monkeypatch.setattr(mgr, "_apply_now", lambda: setattr(mgr, "_applied", True))
    monkeypatch.setattr(mgr, "_restore_now", lambda: setattr(mgr, "_applied", False))
    monkeypatch.setattr(cursor_indicator, "_CURSOR_MGR", mgr)
    monkeypatch.setattr(session_control, "is_visual_cursor_enabled", lambda: True)
    monkeypatch.setattr(cursor_indicator, "is_visual_cursor_enabled", lambda: True)
    monkeypatch.setattr(session_control, "is_user_takeover_enabled", lambda: True)
    monkeypatch.setattr(user_takeover, "is_user_takeover_enabled", lambda: True)

    guard = UserTakeoverGuard()
    monkeypatch.setattr(guard, "_ensure_hook_thread", lambda: None)
    monkeypatch.setattr(guard, "_teardown_hook_thread_if_idle", lambda: None)
    monkeypatch.setattr(user_takeover.user32, "GetAsyncKeyState", lambda _vk: 0)
    monkeypatch.setattr(session_control, "GLOBAL_TAKEOVER_GUARD", guard)
    monkeypatch.setattr(windows_api, "GLOBAL_TAKEOVER_GUARD", guard)

    coord = session_control._SessionControlCoordinator()
    monkeypatch.setattr(session_control, "_SESSION", coord)

    monkeypatch.setattr(server, "check_failsafe", lambda config=None: None)
    monkeypatch.setattr(server, "click_mouse", lambda **kw: None)

    on_res = json.loads(server.manage_window(action="cursor_on"))
    assert on_res["active"] is True
    assert mgr.is_held is True
    assert mgr.is_applied is True

    act1 = json.loads(server.desktop_act(actions=[{"type": "click", "x": 100, "y": 100}], pace="fast", step_delay_ms=0))
    assert act1["cursor_session"] == "active"
    assert mgr.is_applied is True

    guard._handle_event(WM_LBUTTONDOWN, 200, 200, 0, 0)
    assert guard.is_paused is True
    deadline = time.monotonic() + 1.0
    while mgr.is_applied and time.monotonic() < deadline:
        time.sleep(0.02)
    assert mgr.is_applied is False

    with guard._state_lock:
        guard._last_activity_ts = time.monotonic() - 10.0
    coord._resume_idle_seconds = 0.2
    guard._state_event.set()
    deadline = time.monotonic() + 1.0
    while not mgr.is_applied and time.monotonic() < deadline:
        time.sleep(0.02)
    assert mgr.is_applied is True

    act2 = json.loads(
        server.desktop_act(
            actions=[{"type": "click", "x": 120, "y": 120}],
            pace="fast",
            step_delay_ms=0,
            keep_cursor_active=False,
        )
    )
    assert "cursor_session" not in act2
    assert mgr.is_held is False
    assert mgr.is_applied is False

    assert coord.begin(ttl_seconds=5.0) is True
    assert mgr.is_applied is True
    with coord._lock:
        coord._ttl_seconds = 0.05
        coord._last_heartbeat = time.monotonic() - 1.0
    guard._state_event.set()
    deadline = time.monotonic() + 1.0
    while coord.is_active and time.monotonic() < deadline:
        time.sleep(0.02)
    assert coord.is_active is False
    assert mgr.is_applied is False
    coord.end()

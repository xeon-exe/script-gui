"""Cooperative user mouse takeover: pause on physical left-click, resume after 5s idle."""

from __future__ import annotations

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import os
import threading
import time
from typing import Any, Callable, Iterator

from .cursor_indicator import set_agent_cursor_paused
from .guardrails import GuardrailsConfig, check_failsafe

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

ULONG_PTR = ctypes.c_size_t
LRESULT = ctypes.c_ssize_t

user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
user32.CallNextHookEx.restype = LRESULT
user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
user32.UnhookWindowsHookEx.restype = wintypes.BOOL
user32.GetMessageW.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = wintypes.BOOL
user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostThreadMessageW.restype = wintypes.BOOL
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short
kernel32.GetCurrentThreadId.restype = wintypes.DWORD

WH_MOUSE_LL = 14
WM_QUIT = 0x0012
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONDOWN = 0x0204
WM_MBUTTONDOWN = 0x0207
WM_MOUSEWHEEL = 0x020A
WM_MOUSEHWHEEL = 0x020E

LLMHF_INJECTED = 0x00000001
LLMHF_LOWER_IL_INJECTED = 0x00000002
VK_LBUTTON = 0x01

# Magic dwExtraInfo stamped on every SendInput packet from this package.
SCRIPT_GUI_EXTRA_INFO = 0x58454F4E
MOVE_JITTER_DEADZONE_PX = 4


class MSLLHOOKSTRUCT(ctypes.Structure):
    """Win32 MSLLHOOKSTRUCT for WH_MOUSE_LL callbacks."""

    _fields_ = [
        ("pt", wintypes.POINT),
        ("mouseData", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class MSG(ctypes.Structure):
    """Win32 MSG struct for background hook message pump."""

    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", wintypes.WPARAM),
        ("lParam", wintypes.LPARAM),
        ("time", wintypes.DWORD),
        ("pt", wintypes.POINT),
    ]


class UserInterruptedError(RuntimeError):
    """Raised internally when a step must abort cleanly due to user takeover."""


def is_user_takeover_enabled() -> bool:
    """Return True unless disabled via SCRIPT_GUI_USER_TAKEOVER=0."""
    val = os.environ.get("SCRIPT_GUI_USER_TAKEOVER", "1").strip().lower()
    return val not in {"0", "false", "no", "off"}


def is_physical_user_mouse_event(msg_id: int, flags: int, extra_info: int) -> bool:
    """Return True only for real physical user mouse events (never injected/agent events)."""
    if flags & (LLMHF_INJECTED | LLMHF_LOWER_IL_INJECTED):
        return False
    if int(extra_info) == SCRIPT_GUI_EXTRA_INFO:
        return False
    return msg_id in {
        WM_MOUSEMOVE,
        WM_LBUTTONDOWN,
        WM_LBUTTONUP,
        WM_RBUTTONDOWN,
        WM_MBUTTONDOWN,
        WM_MOUSEWHEEL,
        WM_MOUSEHWHEEL,
    }


class UserTakeoverGuard:
    """Detects physical user left-click and pauses automation until mouse is idle."""

    def __init__(self) -> None:
        self._state_lock = threading.Lock()
        self._armed_depth = 0
        self._held = False
        self._paused = False
        self._last_activity_ts = 0.0
        self._last_pt: tuple[int, int] | None = None
        self._interrupt_count = 0

        self._thread: threading.Thread | None = None
        self._thread_id: int = 0
        self._hook_handle: int = 0
        self._hook_proc: Any = None
        self._ready_event = threading.Event()
        self._state_event = threading.Event()

    def _is_armed_unlocked(self) -> bool:
        return self._armed_depth > 0 or self._held

    def _handle_event(self, msg_id: int, x: int, y: int, flags: int, extra_info: int) -> None:
        """Pure-Python fast event handler invoked from WH_MOUSE_LL or unit tests."""
        if not is_physical_user_mouse_event(msg_id, flags, extra_info):
            return

        now = time.monotonic()
        trigger_wake = False
        with self._state_lock:
            if not self._is_armed_unlocked():
                return

            if msg_id == WM_LBUTTONDOWN:
                if not self._paused:
                    self._paused = True
                    self._interrupt_count += 1
                    trigger_wake = True
                self._last_activity_ts = now
                self._last_pt = (x, y)
            elif not self._paused:
                return
            elif msg_id == WM_MOUSEMOVE:
                if self._last_pt is None:
                    self._last_pt = (x, y)
                    self._last_activity_ts = now
                else:
                    dx = abs(x - self._last_pt[0])
                    dy = abs(y - self._last_pt[1])
                    if dx + dy >= MOVE_JITTER_DEADZONE_PX:
                        self._last_pt = (x, y)
                        self._last_activity_ts = now
            else:
                self._last_activity_ts = now

        if trigger_wake:
            self._state_event.set()

    def _hook_loop(self) -> None:
        self._thread_id = int(kernel32.GetCurrentThreadId())
        hook_cb_type = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

        def _proc(n_code: int, w_param: int, l_param: int) -> int:
            if n_code >= 0 and l_param:
                info = ctypes.cast(l_param, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                self._handle_event(
                    int(w_param),
                    int(info.pt.x),
                    int(info.pt.y),
                    int(info.flags),
                    int(info.dwExtraInfo),
                )
            return int(user32.CallNextHookEx(self._hook_handle or 0, n_code, w_param, l_param))

        self._hook_proc = hook_cb_type(_proc)
        user32.SetWindowsHookExW.restype = wintypes.HHOOK
        user32.SetWindowsHookExW.argtypes = [ctypes.c_int, hook_cb_type, wintypes.HINSTANCE, wintypes.DWORD]
        self._hook_handle = int(user32.SetWindowsHookExW(WH_MOUSE_LL, self._hook_proc, None, 0) or 0)
        self._ready_event.set()
        if not self._hook_handle:
            return

        msg = MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            if self._hook_handle:
                user32.UnhookWindowsHookEx(wintypes.HHOOK(self._hook_handle))
                self._hook_handle = 0

    def _ensure_hook_thread(self) -> None:
        with self._state_lock:
            need_start = self._thread is None or not self._thread.is_alive()
        if need_start:
            self._ready_event.clear()
            self._thread = threading.Thread(target=self._hook_loop, name="script-gui-mouse-hook", daemon=True)
            self._thread.start()
            self._ready_event.wait(timeout=1.0)

    def _teardown_hook_thread_if_idle(self) -> None:
        thread_to_join: threading.Thread | None = None
        tid = 0
        with self._state_lock:
            if not self._is_armed_unlocked():
                self._paused = False
                tid = self._thread_id
                thread_to_join = self._thread
                self._thread = None
                self._thread_id = 0
        if tid:
            try:
                user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
            except Exception:
                pass
        if thread_to_join is not None and thread_to_join.is_alive():
            thread_to_join.join(timeout=0.5)

    def start(self) -> None:
        """Arm scoped takeover detection and start WH_MOUSE_LL listener if needed."""
        with self._state_lock:
            was_armed = self._is_armed_unlocked()
            self._armed_depth += 1
            if not was_armed:
                self._paused = False
                self._interrupt_count = 0
                self._last_pt = None
        self._ensure_hook_thread()

    def stop(self) -> int:
        """Disarm one scoped takeover detection and unhook if no hold/scope remains."""
        with self._state_lock:
            self._armed_depth = max(0, self._armed_depth - 1)
            interrupts = self._interrupt_count
        self._teardown_hook_thread_if_idle()
        return interrupts

    def hold_start(self) -> None:
        """Keep takeover detection armed continuously during multi-turn sessions."""
        with self._state_lock:
            was_armed = self._is_armed_unlocked()
            self._held = True
            if not was_armed:
                self._paused = False
                self._interrupt_count = 0
                self._last_pt = None
        self._ensure_hook_thread()

    def hold_stop(self) -> int:
        """Disarm continuous takeover hold and unhook if no scope remains."""
        with self._state_lock:
            self._held = False
            interrupts = self._interrupt_count
        self._teardown_hook_thread_if_idle()
        return interrupts

    def wait_state_event(self, timeout: float = 0.15) -> None:
        """Wait briefly for an immediate pause transition signal."""
        self._state_event.wait(timeout=timeout)
        self._state_event.clear()

    def check_or_clear_idle_pause(self, resume_idle_seconds: float = 5.0) -> tuple[bool, bool]:
        """Return (is_paused, just_resumed) and clear pause once mouse has been idle."""
        if int(user32.GetAsyncKeyState(VK_LBUTTON)) & 0x8000:
            with self._state_lock:
                if self._paused:
                    self._last_activity_ts = time.monotonic()
        with self._state_lock:
            if not self._paused:
                return False, False
            if (time.monotonic() - self._last_activity_ts) >= max(0.2, float(resume_idle_seconds)):
                self._paused = False
                return False, True
            return True, False

    @property
    def is_paused(self) -> bool:
        with self._state_lock:
            return self._paused

    @property
    def interrupt_count(self) -> int:
        with self._state_lock:
            return self._interrupt_count

    def wait_if_paused(
        self,
        resume_idle_seconds: float = 5.0,
        config: GuardrailsConfig | None = None,
        on_pause_enter: Callable[[], None] | None = None,
    ) -> bool:
        """If paused by user left-click, restore cursor and wait until mouse is idle.

        Returns True if a pause occurred and resumed; False if not paused.
        """
        if not self.is_paused:
            return False

        idle_req = max(0.2, float(resume_idle_seconds))
        if on_pause_enter is not None:
            on_pause_enter()
        set_agent_cursor_paused(True)

        try:
            while True:
                check_failsafe(config=config)
                if int(user32.GetAsyncKeyState(VK_LBUTTON)) & 0x8000:
                    with self._state_lock:
                        self._last_activity_ts = time.monotonic()

                with self._state_lock:
                    if not self._paused or not self._is_armed_unlocked():
                        break
                    elapsed = time.monotonic() - self._last_activity_ts
                    if elapsed >= idle_req:
                        self._paused = False
                        break
                time.sleep(0.05)
        finally:
            set_agent_cursor_paused(False)
        return True


GLOBAL_TAKEOVER_GUARD = UserTakeoverGuard()


@contextmanager
def user_takeover_scope(enabled: bool = True) -> Iterator[UserTakeoverGuard]:
    """Arm WH_MOUSE_LL physical user takeover detection for the active batch."""
    if not enabled or not is_user_takeover_enabled():
        yield GLOBAL_TAKEOVER_GUARD
        return
    GLOBAL_TAKEOVER_GUARD.start()
    try:
        yield GLOBAL_TAKEOVER_GUARD
    finally:
        GLOBAL_TAKEOVER_GUARD.stop()

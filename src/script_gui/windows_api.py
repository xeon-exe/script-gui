"""Win32 window enumeration, management, mouse, and Unicode keyboard automation."""

from __future__ import annotations

from contextlib import contextmanager
import contextvars
import ctypes
from ctypes import wintypes
import math
from pathlib import Path
import shutil
import struct
import subprocess
import time
from typing import Any, Callable, Iterator

import psutil
import pyperclip
try:
    import win32clipboard
except ImportError:  # pragma: no cover
    win32clipboard = None  # type: ignore[assignment]

from .dpi import get_monitor_for_rect, get_monitors_info, init_dpi_awareness
from .guardrails import GuardrailsConfig, check_failsafe, is_protected_window
from .models import Rect, WindowInfo
from .user_takeover import GLOBAL_TAKEOVER_GUARD, SCRIPT_GUI_EXTRA_INFO

_RESUME_IDLE_SECONDS: contextvars.ContextVar[float] = contextvars.ContextVar(
    "script_gui_resume_idle_seconds", default=5.0
)


@contextmanager
def resume_idle_scope(seconds: float) -> Iterator[None]:
    """Bind the idle timeout used before resuming after user left-click takeover."""
    token = _RESUME_IDLE_SECONDS.set(max(0.2, float(seconds)))
    try:
        yield
    finally:
        _RESUME_IDLE_SECONDS.reset(token)


def _wait_if_user_paused(
    config: GuardrailsConfig | None = None,
    on_pause_enter: Callable[[], None] | None = None,
) -> bool:
    """Block cleanly while user took over via physical left-click until mouse is idle."""
    return GLOBAL_TAKEOVER_GUARD.wait_if_paused(
        resume_idle_seconds=_RESUME_IDLE_SECONDS.get(),
        config=config,
        on_pause_enter=on_pause_enter,
    )


init_dpi_awareness()

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
dwmapi = getattr(ctypes.windll, "dwmapi", None)

ULONG_PTR = ctypes.c_size_t

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

SW_HIDE = 0
SW_SHOWNORMAL = 1
SW_SHOWMINIMIZED = 2
SW_SHOWMAXIMIZED = 3
SW_RESTORE = 9

WM_CLOSE = 0x0010
GA_ROOT = 2
DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14
WHEEL_DELTA = 120

EXTENDED_VKS = frozenset(
    {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x5C, 0xA3, 0xA5}
)

VK_MAP: dict[str, int] = {
    "backspace": 0x08,
    "bs": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "shift": 0x10,
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "menu": 0x12,
    "pause": 0x13,
    "capslock": 0x14,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "pageup": 0x21,
    "pgup": 0x21,
    "pagedown": 0x22,
    "pgdn": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "printscreen": 0x2C,
    "prtsc": 0x2C,
    "insert": 0x2D,
    "ins": 0x2D,
    "delete": 0x2E,
    "del": 0x2E,
    "win": 0x5B,
    "lwin": 0x5B,
    "rwin": 0x5C,
    "apps": 0x5D,
    "f1": 0x70,
    "f2": 0x71,
    "f3": 0x72,
    "f4": 0x73,
    "f5": 0x74,
    "f6": 0x75,
    "f7": 0x76,
    "f8": 0x77,
    "f9": 0x78,
    "f10": 0x79,
    "f11": 0x7A,
    "f12": 0x7B,
    "f13": 0x7C,
    "f14": 0x7D,
    "f15": 0x7E,
    "f16": 0x7F,
    "f17": 0x80,
    "f18": 0x81,
    "f19": 0x82,
    "f20": 0x83,
    "f21": 0x84,
    "f22": 0x85,
    "f23": 0x86,
    "f24": 0x87,
    "numpad0": 0x60,
    "numpad1": 0x61,
    "numpad2": 0x62,
    "numpad3": 0x63,
    "numpad4": 0x64,
    "numpad5": 0x65,
    "numpad6": 0x66,
    "numpad7": 0x67,
    "numpad8": 0x68,
    "numpad9": 0x69,
    "volume_mute": 0xAD,
    "volume_down": 0xAE,
    "volume_up": 0xAF,
    "media_next": 0xB0,
    "media_prev": 0xB1,
    "media_stop": 0xB2,
    "media_play_pause": 0xB3,
    "numlock": 0x90,
    "scrolllock": 0x91,
    "lshift": 0xA0,
    "rshift": 0xA1,
    "lctrl": 0xA2,
    "rctrl": 0xA3,
    "lalt": 0xA4,
    "ralt": 0xA5,
    ";": 0xBA,
    "semicolon": 0xBA,
    "plus": 0xBB,
    "=": 0xBB,
    ",": 0xBC,
    "-": 0xBD,
    ".": 0xBE,
    "/": 0xBF,
    "`": 0xC0,
    "[": 0xDB,
    "\\": 0xDC,
    "]": 0xDD,
    "'": 0xDE,
}


class MOUSEINPUT(ctypes.Structure):
    """Win32 MOUSEINPUT struct."""

    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    """Win32 KEYBDINPUT struct."""

    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    """Win32 HARDWAREINPUT struct."""

    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    """Win32 INPUT struct."""

    _fields_ = [
        ("type", wintypes.DWORD),
        ("union", _INPUT_UNION),
    ]


def _send_inputs(inputs: list[INPUT]) -> None:
    if not inputs:
        return
    arr = (INPUT * len(inputs))(*inputs)
    sent = user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))
    if sent != len(inputs):
        raise ctypes.WinError()


def _is_window_cloaked(hwnd: int) -> bool:
    if dwmapi is None:
        return False
    cloaked = ctypes.c_int(0)
    hr = dwmapi.DwmGetWindowAttribute(
        wintypes.HWND(hwnd),
        DWMWA_CLOAKED,
        ctypes.byref(cloaked),
        ctypes.sizeof(cloaked),
    )
    return hr == 0 and cloaked.value != 0


def get_window_rect(hwnd: int) -> Rect:
    """Return tight visible window bounds using DWM extended bounds when possible."""
    rect = wintypes.RECT()
    if dwmapi is not None:
        hr = dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd),
            DWMWA_EXTENDED_FRAME_BOUNDS,
            ctypes.byref(rect),
            ctypes.sizeof(rect),
        )
        if hr == 0:
            return Rect(rect.left, rect.top, rect.right, rect.bottom)

    if not user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
        return Rect(0, 0, 0, 0)
    return Rect(rect.left, rect.top, rect.right, rect.bottom)


def _get_window_text(hwnd: int) -> str:
    length = user32.GetWindowTextLengthW(wintypes.HWND(hwnd))
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(wintypes.HWND(hwnd), buf, length + 1)
    return buf.value


def _get_class_name(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    n = user32.GetClassNameW(wintypes.HWND(hwnd), buf, 256)
    return buf.value[:n] if n > 0 else ""


def _get_process_name(pid: int) -> str:
    if pid <= 0:
        return ""
    try:
        return psutil.Process(pid).name()
    except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
        return ""


def get_window_info(hwnd: int, fg_hwnd: int | None = None) -> WindowInfo | None:
    """Build WindowInfo for a window handle, or None if invalid."""
    if not hwnd or not user32.IsWindow(wintypes.HWND(hwnd)):
        return None
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    fg = fg_hwnd if fg_hwnd is not None else int(user32.GetForegroundWindow())
    return WindowInfo(
        hwnd=int(hwnd),
        pid=int(pid.value),
        process_name=_get_process_name(int(pid.value)),
        title=_get_window_text(hwnd),
        class_name=_get_class_name(hwnd),
        rect=get_window_rect(hwnd),
        is_visible=bool(user32.IsWindowVisible(wintypes.HWND(hwnd))),
        is_minimized=bool(user32.IsIconic(wintypes.HWND(hwnd))),
        is_maximized=bool(user32.IsZoomed(wintypes.HWND(hwnd))),
        is_foreground=(int(hwnd) == fg),
    )


def list_windows(
    filter_text: str = "",
    include_minimized: bool = False,
    include_untitled: bool = False,
) -> list[WindowInfo]:
    """Enumerate visible top-level windows sorted with foreground first."""
    init_dpi_awareness()
    fg = int(user32.GetForegroundWindow())
    needle = filter_text.strip().lower()
    results: list[WindowInfo] = []

    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _callback(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(wintypes.HWND(hwnd)):
            return True
        if _is_window_cloaked(hwnd):
            return True
        is_min = bool(user32.IsIconic(wintypes.HWND(hwnd)))
        if is_min and not include_minimized:
            return True

        info = get_window_info(hwnd, fg_hwnd=fg)
        if info is None:
            return True
        if not include_untitled and not info.title.strip():
            return True
        if not is_min and not info.rect.is_valid:
            return True

        if needle:
            hay = f"{info.title} {info.process_name} {info.class_name}".lower()
            if needle not in hay:
                return True

        results.append(info)
        return True

    user32.EnumWindows(enum_proc(_callback), 0)
    results.sort(key=lambda w: (not w.is_foreground, w.is_minimized, w.title.lower()))
    return results


def resolve_window(
    hwnd: int | None = None,
    title_contains: str | None = None,
    process_name: str | None = None,
) -> WindowInfo:
    """Resolve a target window by handle, title substring, process, or foreground."""
    if hwnd is not None:
        info = get_window_info(hwnd)
        if info is None:
            raise ValueError(f"Window handle {hwnd} does not exist.")
        return info

    if title_contains or process_name:
        title_q = (title_contains or "").strip().lower()
        proc_q = (process_name or "").strip().lower()
        candidates = list_windows(include_minimized=True, include_untitled=True)
        for win in candidates:
            title_ok = not title_q or title_q in win.title.lower()
            proc_ok = not proc_q or proc_q in win.process_name.lower()
            if title_ok and proc_ok:
                return win
        raise ValueError(
            f"No matching window found (title_contains={title_contains!r}, process_name={process_name!r})."
        )

    fg = int(user32.GetForegroundWindow())
    info = get_window_info(fg, fg_hwnd=fg)
    if info is None:
        raise RuntimeError("No active foreground window found.")
    return info


def assert_window_allowed(
    win: WindowInfo,
    allow_protected_windows: bool = False,
    config: GuardrailsConfig | None = None,
) -> None:
    """Enforce self-protection guardrails against targeting Antigravity itself."""
    if allow_protected_windows:
        return
    blocked, reason = is_protected_window(win.process_name, win.title, config=config)
    if blocked:
        raise PermissionError(reason)


def get_window_at_point(x: int, y: int) -> WindowInfo | None:
    """Return top-level WindowInfo under screen point (x, y)."""
    pt = wintypes.POINT(int(x), int(y))
    child = user32.WindowFromPoint(pt)
    if not child:
        return None
    root = user32.GetAncestor(child, GA_ROOT) or child
    return get_window_info(int(root))


def assert_point_allowed(
    x: int,
    y: int,
    allow_protected_windows: bool = False,
    config: GuardrailsConfig | None = None,
) -> None:
    """Block mouse actions whose target point lands on Antigravity itself."""
    check_failsafe(config=config)
    if allow_protected_windows:
        return
    win = get_window_at_point(x, y)
    if win is not None:
        assert_window_allowed(win, allow_protected_windows=False, config=config)


def focus_window(
    hwnd: int,
    allow_protected_windows: bool = False,
    config: GuardrailsConfig | None = None,
) -> WindowInfo:
    """Bring target window to the foreground, restoring it if minimized and verifying focus."""
    info = resolve_window(hwnd=hwnd)
    assert_window_allowed(info, allow_protected_windows=allow_protected_windows, config=config)

    if user32.IsIconic(wintypes.HWND(hwnd)):
        user32.ShowWindow(wintypes.HWND(hwnd), SW_RESTORE)

    if int(user32.GetForegroundWindow()) == hwnd:
        return resolve_window(hwnd=hwnd)

    def _try_foreground() -> bool:
        fg = int(user32.GetForegroundWindow())
        cur_tid = kernel32.GetCurrentThreadId()
        fg_tid = user32.GetWindowThreadProcessId(wintypes.HWND(fg), None) if fg else 0
        attached = False
        try:
            if fg_tid and fg_tid != cur_tid:
                attached = bool(user32.AttachThreadInput(fg_tid, cur_tid, True))
            user32.BringWindowToTop(wintypes.HWND(hwnd))
            user32.SetForegroundWindow(wintypes.HWND(hwnd))
        finally:
            if attached:
                user32.AttachThreadInput(fg_tid, cur_tid, False)
        for _ in range(4):
            if int(user32.GetForegroundWindow()) == hwnd:
                return True
            time.sleep(0.02)
        return int(user32.GetForegroundWindow()) == hwnd

    if not _try_foreground():
        try:
            _send_inputs([_vk_input(0x12, key_up=False), _vk_input(0x12, key_up=True)])
            if hasattr(user32, "SwitchToThisWindow"):
                user32.SwitchToThisWindow(wintypes.HWND(hwnd), True)
            _try_foreground()
        except Exception:
            pass

    return resolve_window(hwnd=hwnd)


def open_start_menu(
    allow_protected_windows: bool = False,
    config: GuardrailsConfig | None = None,
) -> dict[str, Any]:
    """Safely open the Windows Start / Search menu without sending keys to Antigravity."""
    check_failsafe(config=config)
    fg = int(user32.GetForegroundWindow())
    fg_info = get_window_info(fg, fg_hwnd=fg)
    if fg_info is not None:
        blocked, _ = is_protected_window(fg_info.process_name, fg_info.title, config=config)
        if blocked:
            shell_hwnd = int(user32.FindWindowW("Shell_TrayWnd", None) or 0)
            if not shell_hwnd:
                shell_hwnd = int(user32.FindWindowW("Progman", None) or 0)
            if not shell_hwnd:
                raise RuntimeError(
                    "Cannot open Start menu while Antigravity is focused and no Windows shell window was found."
                )
            focus_window(shell_hwnd, allow_protected_windows=False, config=config)

    press_keys("win", allow_protected_windows=allow_protected_windows, config=config)
    time.sleep(0.35)
    return {"action": "open_start"}


def _compute_snap_rect(work: Rect, snap_position: str, current: Rect) -> Rect:
    """Compute target window Rect on `work` area for a named snap layout."""
    pos = snap_position.strip().lower().replace("-", "_")
    w = work.width
    h = work.height
    hw = w // 2
    hh = h // 2
    layouts = {
        "left": Rect(work.left, work.top, work.left + hw, work.bottom),
        "right": Rect(work.left + hw, work.top, work.right, work.bottom),
        "top": Rect(work.left, work.top, work.right, work.top + hh),
        "bottom": Rect(work.left, work.top + hh, work.right, work.bottom),
        "top_left": Rect(work.left, work.top, work.left + hw, work.top + hh),
        "top_right": Rect(work.left + hw, work.top, work.right, work.top + hh),
        "bottom_left": Rect(work.left, work.top + hh, work.left + hw, work.bottom),
        "bottom_right": Rect(work.left + hw, work.top + hh, work.right, work.bottom),
    }
    if pos in layouts:
        return layouts[pos]
    if pos == "center":
        cw = min(w, max(320, current.width if current.is_valid else int(w * 0.65)))
        ch = min(h, max(240, current.height if current.is_valid else int(h * 0.7)))
        cx = work.left + (w - cw) // 2
        cy = work.top + (h - ch) // 2
        return Rect(cx, cy, cx + cw, cy + ch)
    raise ValueError(
        f"Unsupported snap_position {snap_position!r}. "
        "Expected: left, right, top, bottom, top_left, top_right, bottom_left, bottom_right, center."
    )


def _resolve_snap_monitor(current_rect: Rect, monitor: int | str | None = None) -> dict[str, Any]:
    """Select target monitor dict for snap by current rect, index, 'primary', or 'next'/'prev'."""
    if monitor is None:
        return get_monitor_for_rect(current_rect)

    monitors = get_monitors_info()
    if not monitors:
        return get_monitor_for_rect(current_rect)

    if isinstance(monitor, str):
        key = monitor.strip().lower()
        if key == "primary":
            return next((m for m in monitors if m.get("primary")), monitors[0])
        if key in {"next", "prev", "previous"}:
            cur_mon = get_monitor_for_rect(current_rect)
            cur_dev = cur_mon.get("device")
            cur_idx = next((i for i, m in enumerate(monitors) if m.get("device") == cur_dev), 0)
            step = 1 if key == "next" else -1
            return monitors[(cur_idx + step) % len(monitors)]
        try:
            idx = int(key)
        except ValueError as exc:
            raise ValueError(
                f"Unsupported monitor selector {monitor!r}. Use index (0, 1...), 'primary', 'next', or 'prev'."
            ) from exc
    else:
        idx = int(monitor)

    if idx < 0 or idx >= len(monitors):
        raise ValueError(f"Monitor index {idx} out of range (0..{len(monitors) - 1}).")
    return monitors[idx]


def _launch_executable(app_path: str, args: list[str] | None = None) -> dict[str, Any]:
    resolved = shutil.which(app_path) or app_path
    resolved_path = Path(resolved)
    launch_cwd = str(resolved_path.parent) if resolved_path.is_file() else None
    proc = subprocess.Popen([resolved, *(args or [])], cwd=launch_cwd, shell=False)
    return {"pid": proc.pid, "app_path": resolved, "cwd": launch_cwd}


def manage_window(
    action: str,
    hwnd: int | None = None,
    title_contains: str | None = None,
    process_name: str | None = None,
    x: int | None = None,
    y: int | None = None,
    width: int | None = None,
    height: int | None = None,
    snap_position: str | None = None,
    monitor: int | str | None = None,
    app_path: str | None = None,
    args: list[str] | None = None,
    wait_timeout_seconds: float = 8.0,
    allow_protected_windows: bool = False,
    config: GuardrailsConfig | None = None,
) -> dict[str, Any]:
    """Perform a lifecycle or layout action on a window or launch/ensure an app."""
    act = action.strip().lower()
    if act == "launch":
        if not app_path:
            raise ValueError("app_path is required when action='launch'.")
        launched = _launch_executable(app_path, args=args)
        return {"action": "launch", **launched}

    if act == "ensure":
        if not any([hwnd is not None, title_contains, process_name, app_path]):
            raise ValueError("action='ensure' requires title_contains, process_name, hwnd, or app_path.")
        infer_proc = process_name
        if not infer_proc and not title_contains and app_path:
            stem = Path(app_path).name
            infer_proc = stem if stem.lower().endswith(".exe") else f"{stem}.exe"

        try:
            existing = resolve_window(
                hwnd=hwnd,
                title_contains=title_contains,
                process_name=infer_proc,
            )
            focused = focus_window(
                existing.hwnd,
                allow_protected_windows=allow_protected_windows,
                config=config,
            )
            return {
                "action": "ensure",
                "status": "focused_existing",
                "focused_verified": focused.is_foreground,
                "window": focused.to_dict(),
            }
        except Exception:
            if not app_path:
                raise

        launched = _launch_executable(app_path, args=args)
        deadline = time.monotonic() + max(0.5, min(float(wait_timeout_seconds), 30.0))
        while time.monotonic() < deadline:
            candidates = list_windows(include_minimized=True, include_untitled=False)
            for cand in candidates:
                if cand.pid == launched["pid"]:
                    focused = focus_window(
                        cand.hwnd,
                        allow_protected_windows=allow_protected_windows,
                        config=config,
                    )
                    return {
                        "action": "ensure",
                        "status": "launched_and_focused",
                        "focused_verified": focused.is_foreground,
                        "window": focused.to_dict(),
                        **launched,
                    }
            if title_contains or infer_proc:
                try:
                    found = resolve_window(title_contains=title_contains, process_name=infer_proc)
                    focused = focus_window(
                        found.hwnd,
                        allow_protected_windows=allow_protected_windows,
                        config=config,
                    )
                    return {
                        "action": "ensure",
                        "status": "launched_and_focused",
                        "focused_verified": focused.is_foreground,
                        "window": focused.to_dict(),
                        **launched,
                    }
                except Exception:
                    pass
            time.sleep(0.15)
        return {
            "action": "ensure",
            "status": "launched_pending_window",
            **launched,
        }

    win = resolve_window(hwnd=hwnd, title_contains=title_contains, process_name=process_name)
    assert_window_allowed(win, allow_protected_windows=allow_protected_windows, config=config)
    h = wintypes.HWND(win.hwnd)

    if act == "focus":
        focused = focus_window(
            win.hwnd, allow_protected_windows=allow_protected_windows, config=config
        )
        res: dict[str, Any] = {
            "action": "focus",
            "focused_verified": focused.is_foreground,
            "window": focused.to_dict(),
        }
        if not focused.is_foreground:
            res["warning"] = "Window did not report foreground status (may be elevated/UAC or locked by OS)."
        return res
    if act == "minimize":
        user32.ShowWindow(h, SW_SHOWMINIMIZED)
        return {"action": "minimize", "hwnd": win.hwnd}
    if act == "maximize":
        user32.ShowWindow(h, SW_SHOWMAXIMIZED)
        return {"action": "maximize", "window": resolve_window(hwnd=win.hwnd).to_dict()}
    if act == "restore":
        user32.ShowWindow(h, SW_RESTORE)
        return {"action": "restore", "window": resolve_window(hwnd=win.hwnd).to_dict()}
    if act == "close":
        user32.PostMessageW(h, WM_CLOSE, 0, 0)
        return {"action": "close", "hwnd": win.hwnd, "title": win.title}
    if act == "move_resize":
        if user32.IsZoomed(h) or user32.IsIconic(h):
            user32.ShowWindow(h, SW_RESTORE)
        new_x = win.rect.left if x is None else int(x)
        new_y = win.rect.top if y is None else int(y)
        new_w = win.rect.width if width is None else max(50, int(width))
        new_h = win.rect.height if height is None else max(50, int(height))
        if not user32.MoveWindow(h, new_x, new_y, new_w, new_h, True):
            raise ctypes.WinError()
        return {"action": "move_resize", "window": resolve_window(hwnd=win.hwnd).to_dict()}
    if act == "snap":
        if not snap_position:
            raise ValueError("snap_position is required when action='snap'.")
        if user32.IsZoomed(h) or user32.IsIconic(h):
            user32.ShowWindow(h, SW_RESTORE)
        mon = _resolve_snap_monitor(win.rect, monitor=monitor)
        wa = mon["work_area"]
        work_rect = Rect(wa["left"], wa["top"], wa["right"], wa["bottom"])
        target_rect = _compute_snap_rect(work_rect, snap_position, win.rect)
        if not user32.MoveWindow(
            h, target_rect.left, target_rect.top, target_rect.width, target_rect.height, True
        ):
            raise ctypes.WinError()
        return {
            "action": "snap",
            "snap_position": snap_position,
            "monitor": mon.get("device", ""),
            "window": resolve_window(hwnd=win.hwnd).to_dict(),
        }

    raise ValueError(
        f"Unsupported window action {action!r}. Expected one of: "
        "focus, minimize, maximize, restore, close, move_resize, snap, launch, ensure."
    )


def _to_abs_virtual(x: int, y: int) -> tuple[int, int]:
    from .dpi import get_virtual_screen_rect

    vrect = get_virtual_screen_rect()
    vw = max(1, vrect.width - 1)
    vh = max(1, vrect.height - 1)
    nx = int(round(((x - vrect.left) * 65535) / vw))
    ny = int(round(((y - vrect.top) * 65535) / vh))
    return max(0, min(65535, nx)), max(0, min(65535, ny))


def _send_abs_mouse_move(x: int, y: int) -> None:
    nx, ny = _to_abs_virtual(int(x), int(y))
    inp = INPUT(
        type=INPUT_MOUSE,
        union=_INPUT_UNION(
            mi=MOUSEINPUT(
                dx=nx,
                dy=ny,
                mouseData=0,
                dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
                time=0,
                dwExtraInfo=SCRIPT_GUI_EXTRA_INFO,
            )
        ),
    )
    _send_inputs([inp])


def move_mouse(x: int, y: int, duration_ms: int = 0) -> None:
    """Move cursor to physical pixel (x, y), smoothly easing when duration_ms > 0."""
    check_failsafe()
    _wait_if_user_paused()
    tx, ty = int(x), int(y)
    duration_ms = max(0, min(int(duration_ms), 3000))
    if duration_ms <= 0:
        _send_abs_mouse_move(tx, ty)
        return

    from .dpi import get_cursor_pos

    while True:
        sx, sy = get_cursor_pos()
        dist = math.hypot(tx - sx, ty - sy)
        if dist <= 3.0:
            _send_abs_mouse_move(tx, ty)
            return

        steps = max(8, min(40, duration_ms // 12))
        step_sleep = (duration_ms / 1000.0) / steps
        interrupted = False
        for i in range(1, steps + 1):
            check_failsafe()
            if _wait_if_user_paused():
                interrupted = True
                break
            t = i / steps
            eased = 1.0 - (1.0 - t) ** 3
            ix = int(round(sx + (tx - sx) * eased))
            iy = int(round(sy + (ty - sy) * eased))
            _send_abs_mouse_move(ix, iy)
            if i < steps:
                time.sleep(step_sleep)
        if not interrupted:
            _send_abs_mouse_move(tx, ty)
            return


def click_mouse(
    x: int,
    y: int,
    button: str = "left",
    clicks: int = 1,
    move_duration_ms: int = 320,
    hover_ms: int = 120,
    allow_protected_windows: bool = False,
    config: GuardrailsConfig | None = None,
) -> None:
    """Move to physical screen coordinates (x, y) and click after safety checks."""
    btn = button.strip().lower()
    btn_flags = {
        "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
        "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
        "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
    }
    if btn not in btn_flags:
        raise ValueError(f"Unsupported mouse button {button!r}.")

    _wait_if_user_paused(config=config)
    assert_point_allowed(x, y, allow_protected_windows=allow_protected_windows, config=config)
    move_mouse(x, y, duration_ms=move_duration_ms)
    pause_s = max(0.02, min(int(hover_ms), 1500) / 1000.0) if hover_ms > 0 else 0.02
    time.sleep(pause_s)
    if _wait_if_user_paused(config=config):
        assert_point_allowed(x, y, allow_protected_windows=allow_protected_windows, config=config)
        move_mouse(x, y, duration_ms=move_duration_ms)

    down_flag, up_flag = btn_flags[btn]
    for idx in range(max(1, clicks)):
        check_failsafe(config=config)
        if _wait_if_user_paused(config=config):
            assert_point_allowed(x, y, allow_protected_windows=allow_protected_windows, config=config)
            move_mouse(x, y, duration_ms=move_duration_ms)
        _send_inputs(
            [
                INPUT(
                    type=INPUT_MOUSE,
                    union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, 0, down_flag, 0, SCRIPT_GUI_EXTRA_INFO)),
                ),
                INPUT(
                    type=INPUT_MOUSE,
                    union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, 0, up_flag, 0, SCRIPT_GUI_EXTRA_INFO)),
                ),
            ]
        )
        if idx + 1 < clicks:
            time.sleep(0.05)


def drag_mouse(
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    button: str = "left",
    duration_ms: int = 320,
    move_duration_ms: int = 280,
    allow_protected_windows: bool = False,
    config: GuardrailsConfig | None = None,
) -> None:
    """Smoothly drag mouse from (x1, y1) to (x2, y2), yielding cleanly if interrupted."""
    btn = button.strip().lower()
    if btn not in {"left", "right"}:
        raise ValueError("Drag supports 'left' or 'right' button.")
    down_flag = MOUSEEVENTF_LEFTDOWN if btn == "left" else MOUSEEVENTF_RIGHTDOWN
    up_flag = MOUSEEVENTF_LEFTUP if btn == "left" else MOUSEEVENTF_RIGHTUP

    def _release_button() -> None:
        _send_inputs(
            [INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, 0, up_flag, 0, SCRIPT_GUI_EXTRA_INFO)))]
        )

    for _attempt in range(3):
        _wait_if_user_paused(config=config)
        assert_point_allowed(x1, y1, allow_protected_windows=allow_protected_windows, config=config)
        assert_point_allowed(x2, y2, allow_protected_windows=allow_protected_windows, config=config)

        move_mouse(x1, y1, duration_ms=move_duration_ms)
        time.sleep(0.08)
        if _wait_if_user_paused(config=config):
            continue

        _send_inputs(
            [INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, 0, down_flag, 0, SCRIPT_GUI_EXTRA_INFO)))]
        )
        button_released = False
        restarted = False
        try:
            steps = max(6, min(35, duration_ms // 15))
            step_sleep = max(0.005, (duration_ms / 1000.0) / steps)
            for i in range(1, steps + 1):
                if GLOBAL_TAKEOVER_GUARD.is_paused:
                    _release_button()
                    button_released = True
                    _wait_if_user_paused(config=config)
                    restarted = True
                    break
                ix = int(round(x1 + ((x2 - x1) * i) / steps))
                iy = int(round(y1 + ((y2 - y1) * i) / steps))
                move_mouse(ix, iy, duration_ms=0)
                time.sleep(step_sleep)
        finally:
            if not button_released:
                _release_button()
        if not restarted:
            return


def scroll_mouse(
    clicks: int,
    x: int | None = None,
    y: int | None = None,
    horizontal: bool = False,
    move_duration_ms: int = 250,
    allow_protected_windows: bool = False,
    config: GuardrailsConfig | None = None,
) -> None:
    """Scroll wheel at current or specified (x, y) coordinates."""
    _wait_if_user_paused(config=config)
    if x is not None and y is not None:
        assert_point_allowed(x, y, allow_protected_windows=allow_protected_windows, config=config)
        move_mouse(x, y, duration_ms=move_duration_ms)
    else:
        from .dpi import get_cursor_pos

        cx, cy = get_cursor_pos()
        assert_point_allowed(cx, cy, allow_protected_windows=allow_protected_windows, config=config)

    flag = MOUSEEVENTF_HWHEEL if horizontal else MOUSEEVENTF_WHEEL
    delta = int(clicks) * WHEEL_DELTA
    _send_inputs(
        [
            INPUT(
                type=INPUT_MOUSE,
                union=_INPUT_UNION(
                    mi=MOUSEINPUT(
                        dx=0,
                        dy=0,
                        mouseData=ctypes.c_uint32(delta).value,
                        dwFlags=flag,
                        time=0,
                        dwExtraInfo=SCRIPT_GUI_EXTRA_INFO,
                    )
                ),
            )
        ]
    )


def _resolve_vk(key_name: str) -> int:
    k = key_name.strip().lower()
    if k in VK_MAP:
        return VK_MAP[k]
    if len(k) == 1:
        ch = k.upper()
        if "A" <= ch <= "Z" or "0" <= ch <= "9":
            return ord(ch)
        vk = user32.VkKeyScanW(ord(key_name))
        if vk != -1:
            return vk & 0xFF
    raise ValueError(f"Unknown key name: {key_name!r}")


def _vk_input(vk: int, key_up: bool = False) -> INPUT:
    flags = KEYEVENTF_KEYUP if key_up else 0
    if vk in EXTENDED_VKS:
        flags |= KEYEVENTF_EXTENDEDKEY
    return INPUT(
        type=INPUT_KEYBOARD,
        union=_INPUT_UNION(ki=KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=SCRIPT_GUI_EXTRA_INFO)),
    )


def press_keys(
    keys: str | list[str],
    allow_protected_windows: bool = False,
    config: GuardrailsConfig | None = None,
) -> None:
    """Send a key press or chord (e.g. 'enter', 'ctrl+c', ['ctrl', 'shift', 's'])."""
    check_failsafe(config=config)
    _wait_if_user_paused(config=config)
    if not allow_protected_windows:
        fg = int(user32.GetForegroundWindow())
        fg_info = get_window_info(fg, fg_hwnd=fg)
        if fg_info is not None:
            assert_window_allowed(fg_info, allow_protected_windows=False, config=config)

    if isinstance(keys, str):
        stripped = keys.strip()
        parts = ["plus"] if stripped == "+" else [p.strip() for p in stripped.split("+") if p.strip()]
    else:
        parts = [str(p).strip() for p in keys if str(p).strip()]
    if not parts:
        raise ValueError("keys cannot be empty.")

    vks = [_resolve_vk(p) for p in parts]
    pressed: list[int] = []
    try:
        for vk in vks:
            _send_inputs([_vk_input(vk, key_up=False)])
            pressed.append(vk)
            time.sleep(0.01)
    finally:
        for vk in reversed(pressed):
            _send_inputs([_vk_input(vk, key_up=True)])


def _char_to_inputs(ch: str) -> list[INPUT]:
    if ch == "\n":
        return [_vk_input(0x0D, key_up=False), _vk_input(0x0D, key_up=True)]
    if ch == "\t":
        return [_vk_input(0x09, key_up=False), _vk_input(0x09, key_up=True)]
    events: list[INPUT] = []
    utf16 = ch.encode("utf-16-le")
    for i in range(0, len(utf16), 2):
        code_unit = struct.unpack("<H", utf16[i : i + 2])[0]
        events.append(
            INPUT(
                type=INPUT_KEYBOARD,
                union=_INPUT_UNION(
                    ki=KEYBDINPUT(wVk=0, wScan=code_unit, dwFlags=KEYEVENTF_UNICODE, time=0, dwExtraInfo=SCRIPT_GUI_EXTRA_INFO)
                ),
            )
        )
        events.append(
            INPUT(
                type=INPUT_KEYBOARD,
                union=_INPUT_UNION(
                    ki=KEYBDINPUT(
                        wVk=0,
                        wScan=code_unit,
                        dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP,
                        time=0,
                        dwExtraInfo=SCRIPT_GUI_EXTRA_INFO,
                    )
                ),
            )
        )
    return events


def _send_unicode_text(
    text: str,
    char_delay_ms: int = 0,
    config: GuardrailsConfig | None = None,
) -> None:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    delay_ms = max(0, min(int(char_delay_ms), 250))

    if delay_ms > 0:
        delay_s = delay_ms / 1000.0
        for idx, ch in enumerate(normalized):
            if idx % 5 == 0:
                check_failsafe(config=config)
            _wait_if_user_paused(config=config)
            _send_inputs(_char_to_inputs(ch))
            if idx + 1 < len(normalized):
                time.sleep(delay_s)
        return

    events: list[INPUT] = []
    for ch in normalized:
        events.extend(_char_to_inputs(ch))
    chunk_size = 100
    for i in range(0, len(events), chunk_size):
        _wait_if_user_paused(config=config)
        _send_inputs(events[i : i + chunk_size])
        if i + chunk_size < len(events):
            time.sleep(0.01)


def _clipboard_has_non_text_files() -> bool:
    """Return True if clipboard currently holds CF_HDROP file selection."""
    if win32clipboard is None:
        return False
    try:
        win32clipboard.OpenClipboard()
        try:
            return bool(win32clipboard.IsClipboardFormatAvailable(15))
        finally:
            win32clipboard.CloseClipboard()
    except Exception:
        return False


def _snapshot_clipboard() -> list[tuple[int, bytes | str]] | None:
    """Capture text/image byte formats from Windows clipboard without clobbering images."""
    if win32clipboard is None:
        return None
    skip_handles = {2, 3, 9, 14, 15}
    saved: list[tuple[int, bytes | str]] = []
    total_bytes = 0
    try:
        win32clipboard.OpenClipboard()
        try:
            fmt = 0
            while True:
                fmt = win32clipboard.EnumClipboardFormats(fmt)
                if not fmt:
                    break
                if fmt in skip_handles:
                    continue
                try:
                    data = win32clipboard.GetClipboardData(fmt)
                except Exception:
                    continue
                if isinstance(data, (bytes, str)):
                    size = len(data)
                    if total_bytes + size > 15 * 1024 * 1024:
                        continue
                    total_bytes += size
                    saved.append((fmt, data))
        finally:
            win32clipboard.CloseClipboard()
        return saved
    except Exception:
        return None


def _restore_clipboard(snapshot: list[tuple[int, bytes | str]] | None, fallback_text: str | None) -> None:
    """Restore previously snapshotted Windows clipboard contents."""
    if snapshot and win32clipboard is not None:
        try:
            win32clipboard.OpenClipboard()
            try:
                win32clipboard.EmptyClipboard()
                for fmt, data in snapshot:
                    try:
                        win32clipboard.SetClipboardData(fmt, data)
                    except Exception:
                        continue
                return
            finally:
                win32clipboard.CloseClipboard()
        except Exception:
            pass
    if fallback_text is not None:
        try:
            pyperclip.copy(fallback_text)
        except Exception:
            pass


def type_text(
    text: str,
    mode: str = "auto",
    clear_first: bool = False,
    press_enter: bool = False,
    char_delay_ms: int = 28,
    allow_protected_windows: bool = False,
    config: GuardrailsConfig | None = None,
) -> str:
    """Type Unicode text (Arabic/English/symbols) safely into foreground window."""
    check_failsafe(config=config)
    _wait_if_user_paused(config=config)
    if not allow_protected_windows:
        fg = int(user32.GetForegroundWindow())
        fg_info = get_window_info(fg, fg_hwnd=fg)
        if fg_info is not None:
            assert_window_allowed(fg_info, allow_protected_windows=False, config=config)

    if clear_first:
        press_keys(["ctrl", "a"], allow_protected_windows=allow_protected_windows, config=config)
        time.sleep(0.04)
        press_keys("backspace", allow_protected_windows=allow_protected_windows, config=config)
        time.sleep(0.04)

    chosen = mode.strip().lower()
    if chosen == "auto":
        if _clipboard_has_non_text_files():
            chosen = "unicode"
        else:
            max_unicode = 120 if char_delay_ms > 0 else 200
            chosen = "unicode" if len(text) <= max_unicode else "paste"

    if chosen == "unicode":
        _send_unicode_text(text, char_delay_ms=char_delay_ms, config=config)
    elif chosen == "paste":
        clip_snap = _snapshot_clipboard()
        prev: str | None = None
        if not clip_snap:
            try:
                prev = pyperclip.paste()
            except Exception:
                prev = None
        try:
            pyperclip.copy(text)
            time.sleep(0.02)
            press_keys(["ctrl", "v"], allow_protected_windows=allow_protected_windows, config=config)
            time.sleep(0.12)
        finally:
            _restore_clipboard(clip_snap, prev)
    else:
        raise ValueError(f"Unsupported typing mode {mode!r}. Use 'auto', 'unicode', or 'paste'.")

    if press_enter:
        time.sleep(0.02)
        press_keys("enter", allow_protected_windows=allow_protected_windows, config=config)

    return chosen

"""Windows Per-Monitor DPI awareness and monitor geometry helpers."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from typing import Any

from .models import Rect

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79
MONITORINFOF_PRIMARY = 1
MDT_EFFECTIVE_DPI = 0

_dpi_initialized = False
_dpi_mode = "uninitialized"


class MONITORINFOEXW(ctypes.Structure):
    """Win32 MONITORINFOEXW structure."""

    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
        ("szDevice", wintypes.WCHAR * 32),
    ]


def get_dpi_awareness_mode() -> str:
    """Return active DPI awareness mode string."""
    return _dpi_mode


def init_dpi_awareness() -> str:
    """Enable Per-Monitor DPI Awareness v2 before creating windows or capturing.

    Must run before importing or instantiating capture/input libraries so all
    screen coordinates share one unified physical pixel space.
    """
    global _dpi_initialized, _dpi_mode
    if _dpi_initialized:
        return "already_initialized"

    user32 = ctypes.windll.user32
    # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 == -4
    try:
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            _dpi_initialized = True
            _dpi_mode = "per_monitor_v2"
            return _dpi_mode
    except (AttributeError, OSError):
        pass

    # Fallback: PROCESS_PER_MONITOR_DPI_AWARE == 2
    try:
        shcore = ctypes.windll.shcore
        if shcore.SetProcessDpiAwareness(2) == 0:
            _dpi_initialized = True
            _dpi_mode = "per_monitor_v1"
            return _dpi_mode
    except (AttributeError, OSError):
        pass

    try:
        if user32.SetProcessDPIAware():
            _dpi_initialized = True
            _dpi_mode = "system_aware"
            return _dpi_mode
    except (AttributeError, OSError):
        pass

    _dpi_initialized = True
    _dpi_mode = "unaware"
    return _dpi_mode


def get_virtual_screen_rect() -> Rect:
    """Return bounding rectangle spanning all monitors in physical pixels."""
    init_dpi_awareness()
    user32 = ctypes.windll.user32
    left = int(user32.GetSystemMetrics(SM_XVIRTUALSCREEN))
    top = int(user32.GetSystemMetrics(SM_YVIRTUALSCREEN))
    width = int(user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
    height = int(user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))
    return Rect(left=left, top=top, right=left + width, bottom=top + height)


def get_cursor_pos() -> tuple[int, int]:
    """Return current cursor (x, y) position in physical screen coordinates."""
    init_dpi_awareness()
    pt = wintypes.POINT()
    if not ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
        raise ctypes.WinError()
    return int(pt.x), int(pt.y)


def get_monitors_info() -> list[dict[str, Any]]:
    """Return monitor bounds, work area, primary flag, and DPI scale factors."""
    init_dpi_awareness()
    user32 = ctypes.windll.user32
    shcore = getattr(ctypes.windll, "shcore", None)
    monitors: list[dict[str, Any]] = []

    monitor_enum_proc = ctypes.WINFUNCTYPE(
        wintypes.BOOL,
        wintypes.HMONITOR,
        wintypes.HDC,
        ctypes.POINTER(wintypes.RECT),
        wintypes.LPARAM,
    )

    def _callback(hmonitor: int, _hdc: int, _lprect: Any, _lparam: int) -> bool:
        info = MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(MONITORINFOEXW)
        if not user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
            return True

        dpi_x = ctypes.c_uint(96)
        dpi_y = ctypes.c_uint(96)
        if shcore is not None:
            try:
                shcore.GetDpiForMonitor(
                    hmonitor, MDT_EFFECTIVE_DPI, ctypes.byref(dpi_x), ctypes.byref(dpi_y)
                )
            except OSError:
                pass

        mon_rect = Rect(
            info.rcMonitor.left,
            info.rcMonitor.top,
            info.rcMonitor.right,
            info.rcMonitor.bottom,
        )
        work_rect = Rect(
            info.rcWork.left,
            info.rcWork.top,
            info.rcWork.right,
            info.rcWork.bottom,
        )
        monitors.append(
            {
                "device": info.szDevice,
                "primary": bool(info.dwFlags & MONITORINFOF_PRIMARY),
                "bounds": mon_rect.to_dict(),
                "work_area": work_rect.to_dict(),
                "dpi": int(dpi_x.value),
                "scale": round(dpi_x.value / 96.0, 2),
            }
        )
        return True

    cb = monitor_enum_proc(_callback)
    user32.EnumDisplayMonitors(0, 0, cb, 0)
    return monitors


def get_monitor_for_rect(rect: Rect) -> dict[str, Any]:
    """Return the monitor dict with the largest intersection area with `rect` (or primary)."""
    monitors = get_monitors_info()
    if not monitors:
        vrect = get_virtual_screen_rect()
        return {
            "device": "PRIMARY",
            "primary": True,
            "bounds": vrect.to_dict(),
            "work_area": vrect.to_dict(),
            "dpi": 96,
            "scale": 1.0,
        }

    best_mon = next((m for m in monitors if m.get("primary")), monitors[0])
    best_area = -1
    for m in monitors:
        b = m["bounds"]
        m_rect = Rect(b["left"], b["top"], b["right"], b["bottom"])
        inter = rect.intersect(m_rect)
        if inter is not None:
            area = inter.width * inter.height
            if area > best_area:
                best_area = area
                best_mon = m
    return best_mon

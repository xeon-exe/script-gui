"""Distinct temporary Win32 cursor indicator while the agent controls the mouse."""

from __future__ import annotations

import atexit
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import os
import threading
from typing import Iterator

from PIL import Image, ImageDraw

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

OCR_NORMAL = 32512
OCR_IBEAM = 32513
OCR_CROSS = 32515
OCR_HAND = 32649
OCR_APPSTARTING = 32650
SPI_SETCURSORS = 0x0057
SM_CXCURSOR = 13
DIB_RGB_COLORS = 0
BI_RGB = 0

_TARGET_CURSOR_IDS = (OCR_NORMAL, OCR_HAND, OCR_IBEAM, OCR_APPSTARTING, OCR_CROSS)

user32.GetDC.argtypes = [wintypes.HWND]
user32.GetDC.restype = wintypes.HDC
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
user32.ReleaseDC.restype = ctypes.c_int
user32.CreateIconIndirect.argtypes = [ctypes.c_void_p]
user32.CreateIconIndirect.restype = wintypes.HICON
user32.CopyIcon.argtypes = [wintypes.HICON]
user32.CopyIcon.restype = wintypes.HICON
user32.SetSystemCursor.argtypes = [wintypes.HICON, wintypes.DWORD]
user32.SetSystemCursor.restype = wintypes.BOOL
user32.DestroyIcon.argtypes = [wintypes.HICON]
user32.DestroyIcon.restype = wintypes.BOOL
user32.SystemParametersInfoW.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.c_void_p, wintypes.UINT]
user32.SystemParametersInfoW.restype = wintypes.BOOL

gdi32.CreateDIBSection.argtypes = [
    wintypes.HDC,
    ctypes.c_void_p,
    wintypes.UINT,
    ctypes.POINTER(ctypes.c_void_p),
    wintypes.HANDLE,
    wintypes.DWORD,
]
gdi32.CreateDIBSection.restype = wintypes.HBITMAP
gdi32.CreateBitmap.argtypes = [ctypes.c_int, ctypes.c_int, wintypes.UINT, wintypes.UINT, ctypes.c_void_p]
gdi32.CreateBitmap.restype = wintypes.HBITMAP
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteObject.restype = wintypes.BOOL


class ICONINFO(ctypes.Structure):
    """Win32 ICONINFO struct for CreateIconIndirect."""

    _fields_ = [
        ("fIcon", wintypes.BOOL),
        ("xHotspot", wintypes.DWORD),
        ("yHotspot", wintypes.DWORD),
        ("hbmMask", wintypes.HBITMAP),
        ("hbmColor", wintypes.HBITMAP),
    ]


class BITMAPV5HEADER(ctypes.Structure):
    """Win32 BITMAPV5HEADER struct for 32-bit ARGB cursor DIB creation."""

    _fields_ = [
        ("bV5Size", wintypes.DWORD),
        ("bV5Width", wintypes.LONG),
        ("bV5Height", wintypes.LONG),
        ("bV5Planes", wintypes.WORD),
        ("bV5BitCount", wintypes.WORD),
        ("bV5Compression", wintypes.DWORD),
        ("bV5SizeImage", wintypes.DWORD),
        ("bV5XPelsPerMeter", wintypes.LONG),
        ("bV5YPelsPerMeter", wintypes.LONG),
        ("bV5ClrUsed", wintypes.DWORD),
        ("bV5ClrImportant", wintypes.DWORD),
        ("bV5RedMask", wintypes.DWORD),
        ("bV5GreenMask", wintypes.DWORD),
        ("bV5BlueMask", wintypes.DWORD),
        ("bV5AlphaMask", wintypes.DWORD),
        ("bV5CSType", wintypes.DWORD),
        ("bV5Endpoints", ctypes.c_byte * 36),
        ("bV5GammaRed", wintypes.DWORD),
        ("bV5GammaGreen", wintypes.DWORD),
        ("bV5GammaBlue", wintypes.DWORD),
        ("bV5Intent", wintypes.DWORD),
        ("bV5ProfileData", wintypes.DWORD),
        ("bV5ProfileSize", wintypes.DWORD),
        ("bV5Reserved", wintypes.DWORD),
    ]


def is_visual_cursor_enabled() -> bool:
    """Return True unless disabled via SCRIPT_GUI_VISUAL_CURSOR=0."""
    val = os.environ.get("SCRIPT_GUI_VISUAL_CURSOR", "1").strip().lower()
    return val not in {"0", "false", "no", "off"}


def _render_agent_cursor_rgba(size: int) -> Image.Image:
    """Render a bold, unmistakable vivid-blue AI pointer with glowing badge."""
    scale = 2
    hi_size = size * scale
    img = Image.new("RGBA", (hi_size, hi_size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    s = hi_size / 64.0
    arrow_outer = [
        (2 * s, 2 * s),
        (2 * s, 48 * s),
        (14 * s, 36 * s),
        (23 * s, 55 * s),
        (31 * s, 51 * s),
        (22 * s, 32 * s),
        (39 * s, 31 * s),
    ]
    draw.polygon(arrow_outer, fill=(8, 18, 42, 255))

    arrow_inner = [
        (5.5 * s, 7 * s),
        (5.5 * s, 41 * s),
        (15 * s, 31.5 * s),
        (24 * s, 50 * s),
        (27.5 * s, 48 * s),
        (18.5 * s, 29.5 * s),
        (33.5 * s, 28.5 * s),
    ]
    draw.polygon(arrow_inner, fill=(24, 138, 255, 255))

    draw.line([(7 * s, 9 * s), (7 * s, 37 * s)], fill=(140, 224, 255, 245), width=max(1, int(2.5 * s)))

    bx0, by0, bx1, by1 = 36 * s, 36 * s, 60 * s, 60 * s
    draw.ellipse([bx0, by0, bx1, by1], fill=(8, 18, 42, 245), outline=(56, 189, 248, 255), width=max(2, int(2.5 * s)))
    draw.ellipse([41.5 * s, 41.5 * s, 54.5 * s, 54.5 * s], fill=(37, 99, 235, 255))
    draw.ellipse([45 * s, 45 * s, 51 * s, 51 * s], fill=(224, 247, 255, 255))

    return img.resize((size, size), Image.Resampling.LANCZOS)


def _rgba_to_hcursor(image: Image.Image, hotspot_x: int = 2, hotspot_y: int = 2) -> int:
    """Create a Win32 HCURSOR from a Pillow RGBA image via CreateIconIndirect."""
    w, h = image.size
    rgba = image.convert("RGBA").tobytes()
    bgra = bytearray(len(rgba))
    for i in range(0, len(rgba), 4):
        r, g, b, a = rgba[i], rgba[i + 1], rgba[i + 2], rgba[i + 3]
        if a == 255:
            bgra[i], bgra[i + 1], bgra[i + 2], bgra[i + 3] = b, g, r, 255
        elif a > 0:
            bgra[i] = (b * a) // 255
            bgra[i + 1] = (g * a) // 255
            bgra[i + 2] = (r * a) // 255
            bgra[i + 3] = a

    hdr = BITMAPV5HEADER()
    hdr.bV5Size = ctypes.sizeof(BITMAPV5HEADER)
    hdr.bV5Width = w
    hdr.bV5Height = -h
    hdr.bV5Planes = 1
    hdr.bV5BitCount = 32
    hdr.bV5Compression = BI_RGB
    hdr.bV5RedMask = 0x00FF0000
    hdr.bV5GreenMask = 0x0000FF00
    hdr.bV5BlueMask = 0x000000FF
    hdr.bV5AlphaMask = 0xFF000000

    bits_ptr = ctypes.c_void_p()
    screen_dc = user32.GetDC(0)
    hbm_color = gdi32.CreateDIBSection(
        screen_dc, ctypes.byref(hdr), DIB_RGB_COLORS, ctypes.byref(bits_ptr), None, 0
    )
    user32.ReleaseDC(0, screen_dc)
    if not hbm_color or not bits_ptr.value:
        raise ctypes.WinError()

    hbm_mask = gdi32.CreateBitmap(w, h, 1, 1, None)
    if not hbm_mask:
        gdi32.DeleteObject(hbm_color)
        raise ctypes.WinError()

    try:
        ctypes.memmove(bits_ptr.value, bytes(bgra), len(bgra))
        ii = ICONINFO(
            fIcon=False,
            xHotspot=hotspot_x,
            yHotspot=hotspot_y,
            hbmMask=hbm_mask,
            hbmColor=hbm_color,
        )
        hcursor = int(user32.CreateIconIndirect(ctypes.byref(ii)))
        if not hcursor:
            raise ctypes.WinError()
        return hcursor
    finally:
        gdi32.DeleteObject(hbm_color)
        gdi32.DeleteObject(hbm_mask)


class _AgentCursorManager:
    """Thread-safe ref-counted manager applying and restoring the agent Win32 cursor."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._depth = 0
        self._held = False
        self._paused = False
        self._applied = False
        self._base_hcursor: int = 0

    def _is_active_unlocked(self) -> bool:
        return self._depth > 0 or self._held

    def _ensure_template(self) -> int:
        if self._base_hcursor:
            return self._base_hcursor
        raw_cx = int(user32.GetSystemMetrics(SM_CXCURSOR) or 32)
        size = max(48, min(72, int(round(raw_cx * 1.5))))
        img = _render_agent_cursor_rgba(size)
        self._base_hcursor = _rgba_to_hcursor(img, hotspot_x=max(2, size // 12), hotspot_y=max(2, size // 12))
        return self._base_hcursor

    def _apply_now(self) -> None:
        if self._applied:
            return
        try:
            tmpl = self._ensure_template()
            for cid in _TARGET_CURSOR_IDS:
                copy_h = user32.CopyIcon(wintypes.HANDLE(tmpl))
                if copy_h:
                    user32.SetSystemCursor(copy_h, cid)
            self._applied = True
        except Exception:
            self._restore_now()

    def _restore_now(self) -> None:
        if not self._applied:
            return
        try:
            user32.SystemParametersInfoW(SPI_SETCURSORS, 0, None, 0)
        finally:
            self._applied = False

    def acquire(self) -> None:
        """Activate the distinct agent cursor (nest-safe)."""
        with self._lock:
            self._depth += 1
            if not self._paused:
                self._apply_now()

    def release(self) -> None:
        """Release one activation; restore Windows cursors when neither scoped nor held."""
        with self._lock:
            self._depth = max(0, self._depth - 1)
            if not self._is_active_unlocked():
                self._paused = False
                self._restore_now()

    def hold_acquire(self) -> None:
        """Keep the blue agent cursor active continuously across multi-turn tasks."""
        with self._lock:
            self._held = True
            if not self._paused:
                self._apply_now()

    def hold_release(self) -> None:
        """End continuous blue cursor hold and restore normal cursors when idle."""
        with self._lock:
            self._held = False
            if not self._is_active_unlocked():
                self._paused = False
                self._restore_now()

    def set_paused(self, paused: bool) -> None:
        """Temporarily yield normal Windows cursor during user mouse takeover."""
        with self._lock:
            self._paused = paused
            if paused:
                self._restore_now()
            elif self._is_active_unlocked():
                self._apply_now()

    def force_restore(self) -> None:
        """Restore system cursors unconditionally and release cached template handle."""
        with self._lock:
            self._depth = 0
            self._held = False
            self._paused = False
            if self._applied:
                self._restore_now()
            if self._base_hcursor:
                try:
                    user32.DestroyIcon(wintypes.HANDLE(self._base_hcursor))
                except Exception:
                    pass
                self._base_hcursor = 0

    @property
    def is_applied(self) -> bool:
        with self._lock:
            return self._applied

    @property
    def is_held(self) -> bool:
        with self._lock:
            return self._held


_CURSOR_MGR = _AgentCursorManager()
atexit.register(_CURSOR_MGR.force_restore)


def hold_agent_cursor(active: bool) -> None:
    """Turn continuous blue agent cursor hold ON or OFF."""
    if not active:
        _CURSOR_MGR.hold_release()
        return
    if is_visual_cursor_enabled():
        _CURSOR_MGR.hold_acquire()


def is_agent_cursor_held() -> bool:
    """Return True if continuous agent cursor hold is currently enabled."""
    return _CURSOR_MGR.is_held


def set_agent_cursor_paused(paused: bool) -> None:
    """Temporarily restore normal cursor while user is taking over, then re-apply."""
    _CURSOR_MGR.set_paused(paused)


def restore_system_cursors() -> None:
    """Immediately restore normal Windows system cursors."""
    _CURSOR_MGR.force_restore()


@contextmanager
def agent_cursor_scope(enabled: bool = True) -> Iterator[None]:
    """Context manager displaying the distinct agent cursor while active."""
    if not enabled or not is_visual_cursor_enabled():
        yield
        return
    _CURSOR_MGR.acquire()
    try:
        yield
    finally:
        _CURSOR_MGR.release()

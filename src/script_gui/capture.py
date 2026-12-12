"""Fast DPI-aware screen capture with Set-of-Mark (SoM) overlays."""

from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import io
from pathlib import Path
import threading
from typing import Iterable
import zlib

import mss
from PIL import Image, ImageDraw, ImageFont

from .dpi import get_virtual_screen_rect, init_dpi_awareness
from .models import Rect, UIElementRef

init_dpi_awareness()

PW_RENDERFULLCONTENT = 2
DIB_RGB_COLORS = 0

_THREAD_LOCAL = threading.local()

_PALETTE = [
    (220, 38, 38),    # red
    (37, 99, 235),    # blue
    (5, 150, 105),    # emerald
    (217, 119, 6),    # amber
    (124, 58, 237),   # violet
    (219, 39, 119),   # pink
]


class BITMAPINFOHEADER(ctypes.Structure):
    """Win32 BITMAPINFOHEADER struct for PrintWindow fallback."""

    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


def _get_mss_instance() -> mss.MSS:
    sct = getattr(_THREAD_LOCAL, "mss_instance", None)
    if sct is None:
        sct = mss.MSS()
        _THREAD_LOCAL.mss_instance = sct
    return sct


def _capture_with_mss(rect: Rect) -> Image.Image:
    monitor = {
        "left": rect.left,
        "top": rect.top,
        "width": rect.width,
        "height": rect.height,
    }
    try:
        sct = _get_mss_instance()
        shot = sct.grab(monitor)
        return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
    except Exception:
        try:
            old = getattr(_THREAD_LOCAL, "mss_instance", None)
            if old is not None:
                old.close()
        except Exception:
            pass
        _THREAD_LOCAL.mss_instance = mss.MSS()
        shot = _THREAD_LOCAL.mss_instance.grab(monitor)
        return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")


def compute_frame_signature(image: Image.Image) -> int:
    """Compute a fast perceptual pixel signature for frame-diff and visual stability checks."""
    thumb = image.convert("L").resize((96, 96), Image.Resampling.NEAREST)
    return int(zlib.adler32(thumb.tobytes()))


def _crop_to_target(full_img: Image.Image, cap_rect: Rect, target: Rect) -> Image.Image:
    """Crop `full_img` captured at `cap_rect` down to `target` bounds."""
    crop_box = Rect(
        left=target.left - cap_rect.left,
        top=target.top - cap_rect.top,
        right=target.right - cap_rect.left,
        bottom=target.bottom - cap_rect.top,
    ).clamp_to(Rect(0, 0, full_img.width, full_img.height))
    if crop_box.is_valid and (
        crop_box.left != 0 or crop_box.top != 0 or crop_box.width != full_img.width or crop_box.height != full_img.height
    ):
        return full_img.crop((crop_box.left, crop_box.top, crop_box.right, crop_box.bottom))
    return full_img


def _capture_with_printwindow(hwnd: int, rect: Rect) -> Image.Image:
    """Fallback single-window capture via Win32 PrintWindow cropped to `rect`."""
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32

    win_rect_st = wintypes.RECT()
    if user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(win_rect_st)):
        win_rect = Rect(win_rect_st.left, win_rect_st.top, win_rect_st.right, win_rect_st.bottom)
    else:
        win_rect = rect

    cap_rect = win_rect if win_rect.is_valid else rect
    w, h = cap_rect.width, cap_rect.height
    if w <= 0 or h <= 0:
        raise ValueError("Window rectangle has zero area.")

    hwnd_dc = user32.GetWindowDC(wintypes.HWND(hwnd))
    if not hwnd_dc:
        raise ctypes.WinError()

    mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
    bmp = gdi32.CreateCompatibleBitmap(hwnd_dc, w, h)
    old_obj = gdi32.SelectObject(mem_dc, bmp)
    try:
        ok = user32.PrintWindow(wintypes.HWND(hwnd), mem_dc, PW_RENDERFULLCONTENT)
        if not ok:
            ok = user32.PrintWindow(wintypes.HWND(hwnd), mem_dc, 0)
        if not ok:
            raise RuntimeError(f"PrintWindow failed for hwnd={hwnd}.")

        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = w
        bmi.biHeight = -h
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0

        buf = (ctypes.c_ubyte * (w * h * 4))()
        lines = gdi32.GetDIBits(mem_dc, bmp, 0, h, buf, ctypes.byref(bmi), DIB_RGB_COLORS)
        if lines == 0:
            raise RuntimeError("GetDIBits returned 0 scanlines.")
        full_img = Image.frombytes("RGB", (w, h), bytes(buf), "raw", "BGRX")
    finally:
        gdi32.SelectObject(mem_dc, old_obj)
        gdi32.DeleteObject(bmp)
        gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(wintypes.HWND(hwnd), hwnd_dc)

    return _crop_to_target(full_img, cap_rect, rect)


def capture_rect(
    rect: Rect | None = None,
    hwnd: int | None = None,
    prefer_window_dc: bool = False,
) -> tuple[Image.Image, Rect]:
    """Capture screen region or window bounds in physical pixels."""
    vrect = get_virtual_screen_rect()
    target = (rect or vrect).clamp_to(vrect)
    if not target.is_valid:
        raise ValueError(f"Invalid capture rectangle: {target}")

    if prefer_window_dc and hwnd:
        try:
            img = _capture_with_printwindow(hwnd, target)
            if img.getbbox() is not None:
                return img, target
        except Exception:
            pass

    try:
        return _capture_with_mss(target), target
    except Exception:
        if hwnd:
            return _capture_with_printwindow(hwnd, target), target
        raise


def _load_badge_font(size: int = 13) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for candidate in (r"C:\Windows\Fonts\segoeui.ttf", r"C:\Windows\Fonts\arial.ttf"):
        try:
            return ImageFont.truetype(candidate, size=size)
        except OSError:
            continue
    return ImageFont.load_default()


def resolve_region_rect(
    base_rect: Rect,
    region: list[int] | tuple[int, int, int, int] | None = None,
    region_relative: bool = False,
) -> Rect:
    """Resolve an optional [left, top, right, bottom] capture crop inside `base_rect`."""
    if region is None:
        return base_rect
    if len(region) != 4:
        raise ValueError("region must be a 4-element [left, top, right, bottom] rectangle.")
    x1, y1, x2, y2 = (int(v) for v in region)
    if region_relative:
        x1 += base_rect.left
        y1 += base_rect.top
        x2 += base_rect.left
        y2 += base_rect.top
    req = Rect(x1, y1, x2, y2)
    if not req.is_valid:
        raise ValueError(f"Invalid region rectangle {region!r}.")
    clipped = req.intersect(base_rect)
    if clipped is None:
        raise ValueError(f"Region {req.to_dict()} does not intersect target bounds {base_rect.to_dict()}.")
    return clipped


def annotate_som(
    image: Image.Image,
    capture_origin: Rect,
    elements: Iterable[UIElementRef],
) -> Image.Image:
    """Draw Set-of-Mark bounding boxes and numeric [ref] badges onto a copy of `image`."""
    annotated = image.copy()
    draw = ImageDraw.Draw(annotated)
    font = _load_badge_font(13)
    placed_labels: list[Rect] = []
    drawn_boxes: set[tuple[int, int, int, int]] = set()

    for elem in elements:
        rel_left = elem.rect.left - capture_origin.left
        rel_top = elem.rect.top - capture_origin.top
        rel_right = elem.rect.right - capture_origin.left
        rel_bottom = elem.rect.bottom - capture_origin.top

        clamped = Rect(rel_left, rel_top, rel_right, rel_bottom).clamp_to(
            Rect(0, 0, annotated.width, annotated.height)
        )
        if not clamped.is_valid or clamped.width < 2 or clamped.height < 2:
            continue
        box_key = (clamped.left, clamped.top, clamped.right, clamped.bottom)
        if box_key in drawn_boxes:
            continue
        drawn_boxes.add(box_key)

        color = _PALETTE[(elem.ref_id - 1) % len(_PALETTE)]
        draw.rectangle(
            [clamped.left, clamped.top, max(clamped.left, clamped.right - 1), max(clamped.top, clamped.bottom - 1)],
            outline=color,
            width=2,
        )

        label = str(elem.ref_id)
        tb = draw.textbbox((0, 0), label, font=font)
        tw = max(10, tb[2] - tb[0])
        th = max(12, tb[3] - tb[1])
        pad_x, pad_y = 4, 2
        bw = tw + pad_x * 2
        bh = th + pad_y * 2

        lx = max(0, min(clamped.left, annotated.width - bw))
        ly = max(0, clamped.top - bh if clamped.top >= bh else clamped.top)
        label_rect = Rect(lx, ly, lx + bw, ly + bh)

        for _ in range(4):
            collided = next((p for p in placed_labels if label_rect.intersect(p) is not None), None)
            if collided is None:
                break
            if collided.bottom + 1 + bh <= annotated.height:
                ly = collided.bottom + 1
            elif collided.right + 2 + bw <= annotated.width:
                lx = collided.right + 2
            else:
                break
            label_rect = Rect(lx, ly, lx + bw, ly + bh)

        placed_labels.append(label_rect)
        draw.rectangle([label_rect.left, label_rect.top, label_rect.right, label_rect.bottom], fill=color)
        draw.text((label_rect.left + pad_x, label_rect.top + pad_y - 1), label, fill=(255, 255, 255), font=font)

    return annotated


def encode_image(
    image: Image.Image,
    max_width: int = 1280,
    image_format: str = "png",
    save_path: str = "",
) -> tuple[str, str, int, int]:
    """Resize if wider than `max_width`, optionally save, and return base64 + metadata."""
    out = image
    if max_width > 0 and out.width > max_width:
        ratio = max_width / float(out.width)
        new_h = max(1, int(round(out.height * ratio)))
        out = out.resize((max_width, new_h), Image.Resampling.LANCZOS)

    fmt = image_format.strip().lower()
    if fmt in {"jpg", "jpeg"}:
        pil_fmt = "JPEG"
        mime = "image/jpeg"
        save_kwargs = {"quality": 88, "optimize": True}
    else:
        pil_fmt = "PNG"
        mime = "image/png"
        save_kwargs = {"optimize": True}

    buf = io.BytesIO()
    out.save(buf, format=pil_fmt, **save_kwargs)
    raw = buf.getvalue()

    if save_path.strip():
        target = Path(save_path.strip())
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)

    b64 = base64.b64encode(raw).decode("ascii")
    return b64, mime, out.width, out.height

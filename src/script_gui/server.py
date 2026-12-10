"""MCP server exposing DPI-aware Windows desktop GUI observation and control."""

from __future__ import annotations

from dataclasses import dataclass
import json
import time
from typing import Any, Callable

from .dpi import (
    get_dpi_awareness_mode,
    get_monitors_info,
    get_virtual_screen_rect,
    init_dpi_awareness,
)

init_dpi_awareness()

from mcp.server.mcpserver import MCPServer
from mcp.types import ImageContent, TextContent

from .capture import annotate_som as draw_som_overlay, capture_rect, encode_image
from .guardrails import ActionLogger, GuardrailsConfig, check_failsafe, is_protected_window
from .models import Rect, UIElementRef
from .ocr import run_ocr_on_image
from .uia import (
    GLOBAL_REF_STORE,
    RefStore,
    inspect_window_uia,
    perform_uia_action,
    wait_for_ui_condition,
)
from .windows_api import (
    assert_window_allowed,
    click_mouse,
    drag_mouse,
    list_windows as win_list_windows,
    manage_window as win_manage_window,
    move_mouse,
    open_start_menu,
    press_keys,
    resolve_window,
    scroll_mouse,
    type_text as win_type_text,
)

mcp = MCPServer(
    name="script-gui",
    title="Script GUI",
    description=(
        "DPI-aware Windows desktop GUI observation and control via UI Automation, "
        "Set-of-Mark overlays, Unicode input, batched actions, window snapping, and persistent OCR."
    ),
    version="0.3.0",
    instructions=(
        "Operate in 'visual' pace by default so the user sees cursor movement, typing, and "
        "UI navigation step by step. Prefer batching open_start / focus_window / click_text / "
        "uia_toggle / wait_for inside a single desktop_act call, and keep observe_ui compact."
    ),
)

_LOGGER = ActionLogger()


@dataclass(slots=True, frozen=True)
class _PaceProfile:
    name: str
    step_delay_ms: int
    move_duration_ms: int
    hover_ms: int
    char_delay_ms: int


_PACE_PROFILES: dict[str, _PaceProfile] = {
    "visual": _PaceProfile(
        name="visual",
        step_delay_ms=220,
        move_duration_ms=220,
        hover_ms=70,
        char_delay_ms=18,
    ),
    "fast": _PaceProfile(
        name="fast",
        step_delay_ms=60,
        move_duration_ms=0,
        hover_ms=0,
        char_delay_ms=0,
    ),
}


def _resolve_pace(pace: str) -> _PaceProfile:
    key = pace.strip().lower()
    if key not in _PACE_PROFILES:
        raise ValueError(f"Unsupported pace {pace!r}. Expected 'visual' or 'fast'.")
    return _PACE_PROFILES[key]


def _resolve_ref_point(
    ref_id: int,
    snapshot_id: str | None,
    allow_protected: bool,
    config: GuardrailsConfig,
    ref_store: RefStore,
) -> tuple[int, int, UIElementRef]:
    _, elem = ref_store.resolve_ref(ref_id, snapshot_id=snapshot_id)
    if not allow_protected:
        win = resolve_window(hwnd=elem.hwnd)
        assert_window_allowed(win, allow_protected_windows=False, config=config)
    cx, cy = elem.center
    return cx, cy, elem


def _resolve_target_point(
    step: dict[str, Any],
    allow_protected: bool,
    config: GuardrailsConfig,
    ref_store: RefStore,
) -> tuple[int, int, UIElementRef | None]:
    if "ref" in step and step["ref"] is not None:
        return _resolve_ref_point(
            int(step["ref"]),
            step.get("snapshot_id"),
            allow_protected,
            config,
            ref_store,
        )

    if step.get("x") is not None and step.get("y") is not None:
        return int(step["x"]), int(step["y"]), None

    raise ValueError("Action requires either 'ref' or both 'x' and 'y'.")


def _handle_click(
    step: dict[str, Any],
    action_name: str,
    allow_protected: bool,
    config: GuardrailsConfig,
    ref_store: RefStore,
    pace: _PaceProfile,
) -> dict[str, Any]:
    x, y, elem = _resolve_target_point(step, allow_protected, config, ref_store)
    button = str(step.get("button", "right" if action_name == "right_click" else "left"))
    clicks = int(step.get("clicks", 2 if action_name == "double_click" else 1))
    move_ms = int(step.get("move_duration_ms", pace.move_duration_ms))
    hover_ms = int(step.get("hover_ms", pace.hover_ms))
    click_mouse(
        x=x,
        y=y,
        button=button,
        clicks=clicks,
        move_duration_ms=move_ms,
        hover_ms=hover_ms,
        allow_protected_windows=allow_protected,
        config=config,
    )
    out: dict[str, Any] = {"action": action_name, "x": x, "y": y, "button": button, "clicks": clicks}
    if elem is not None:
        out["ref"] = elem.ref_id
        out["name"] = elem.name
    return out


def _handle_move(
    step: dict[str, Any],
    _action_name: str,
    allow_protected: bool,
    config: GuardrailsConfig,
    ref_store: RefStore,
    pace: _PaceProfile,
) -> dict[str, Any]:
    x, y, elem = _resolve_target_point(step, allow_protected, config, ref_store)
    move_ms = int(step.get("duration_ms", step.get("move_duration_ms", pace.move_duration_ms)))
    move_mouse(x, y, duration_ms=move_ms)
    out: dict[str, Any] = {"action": "move", "x": x, "y": y}
    if elem is not None:
        out["ref"] = elem.ref_id
    return out


def _handle_drag(
    step: dict[str, Any],
    _action_name: str,
    allow_protected: bool,
    config: GuardrailsConfig,
    ref_store: RefStore,
    pace: _PaceProfile,
) -> dict[str, Any]:
    if step.get("from_ref") is not None:
        x1, y1, _ = _resolve_ref_point(
            int(step["from_ref"]), step.get("snapshot_id"), allow_protected, config, ref_store
        )
    else:
        x1, y1 = int(step["x1"]), int(step["y1"])

    if step.get("to_ref") is not None:
        x2, y2, _ = _resolve_ref_point(
            int(step["to_ref"]), step.get("snapshot_id"), allow_protected, config, ref_store
        )
    else:
        x2, y2 = int(step["x2"]), int(step["y2"])

    button = str(step.get("button", "left"))
    duration_ms = int(step.get("duration_ms", 320))
    move_ms = int(step.get("move_duration_ms", pace.move_duration_ms))
    drag_mouse(
        x1,
        y1,
        x2,
        y2,
        button=button,
        duration_ms=duration_ms,
        move_duration_ms=move_ms,
        allow_protected_windows=allow_protected,
        config=config,
    )
    return {"action": "drag", "from": [x1, y1], "to": [x2, y2], "button": button}


def _handle_scroll(
    step: dict[str, Any],
    _action_name: str,
    allow_protected: bool,
    config: GuardrailsConfig,
    ref_store: RefStore,
    pace: _PaceProfile,
) -> dict[str, Any]:
    clicks = int(step.get("clicks", -3))
    horizontal = bool(step.get("horizontal", False))
    x = step.get("x")
    y = step.get("y")
    if step.get("ref") is not None:
        x, y, _ = _resolve_target_point(step, allow_protected, config, ref_store)
    elif x is not None and y is not None:
        x, y = int(x), int(y)
    move_ms = int(step.get("move_duration_ms", pace.move_duration_ms))
    scroll_mouse(
        clicks=clicks,
        x=x,
        y=y,
        horizontal=horizontal,
        move_duration_ms=move_ms,
        allow_protected_windows=allow_protected,
        config=config,
    )
    return {"action": "scroll", "clicks": clicks, "horizontal": horizontal}


def _handle_type_text(
    step: dict[str, Any],
    _action_name: str,
    allow_protected: bool,
    config: GuardrailsConfig,
    ref_store: RefStore,
    pace: _PaceProfile,
) -> dict[str, Any]:
    if "text" not in step:
        raise ValueError("type_text requires 'text'.")
    text = str(step["text"])
    move_ms = int(step.get("move_duration_ms", pace.move_duration_ms))
    hover_ms = int(step.get("hover_ms", pace.hover_ms))
    if step.get("ref") is not None:
        x, y, _ = _resolve_target_point(step, allow_protected, config, ref_store)
        click_mouse(
            x,
            y,
            move_duration_ms=move_ms,
            hover_ms=hover_ms,
            allow_protected_windows=allow_protected,
            config=config,
        )
        time.sleep(0.06)

    char_delay_ms = int(step.get("char_delay_ms", pace.char_delay_ms))
    used_mode = win_type_text(
        text=text,
        mode=str(step.get("mode", "auto")),
        clear_first=bool(step.get("clear_first", False)),
        press_enter=bool(step.get("press_enter", False)),
        char_delay_ms=char_delay_ms,
        allow_protected_windows=allow_protected,
        config=config,
    )
    return {
        "action": "type_text",
        "chars": len(text),
        "mode": used_mode,
        "press_enter": bool(step.get("press_enter", False)),
    }


def _handle_keys(
    step: dict[str, Any],
    action_name: str,
    allow_protected: bool,
    config: GuardrailsConfig,
    _ref_store: RefStore,
    _pace: _PaceProfile,
) -> dict[str, Any]:
    keys = step.get("keys")
    if not keys:
        raise ValueError(f"{action_name} requires 'keys' (e.g. 'ctrl+c' or ['ctrl', 's']).")
    press_keys(keys=keys, allow_protected_windows=allow_protected, config=config)
    return {"action": action_name, "keys": keys}


def _handle_uia(
    step: dict[str, Any],
    action_name: str,
    allow_protected: bool,
    config: GuardrailsConfig,
    ref_store: RefStore,
    pace: _PaceProfile,
) -> dict[str, Any]:
    if step.get("ref") is None:
        raise ValueError(f"{action_name} requires 'ref'.")
    _, elem = ref_store.resolve_ref(int(step["ref"]), snapshot_id=step.get("snapshot_id"))
    if not allow_protected:
        win = resolve_window(hwnd=elem.hwnd)
        assert_window_allowed(win, allow_protected_windows=False, config=config)
    if pace.name == "visual" and elem.rect.is_valid:
        cx, cy = elem.center
        move_mouse(cx, cy, duration_ms=pace.move_duration_ms)
        if pace.hover_ms > 0:
            time.sleep(pace.hover_ms / 1000.0)
    if action_name == "uia_toggle" or "state" in step:
        return perform_uia_action(
            elem=elem,
            action=action_name,
            text=str(step.get("text", "")),
            state=str(step.get("state", "toggle")),
        )
    return perform_uia_action(elem=elem, action=action_name, text=str(step.get("text", "")))


def _handle_text_mouse(
    step: dict[str, Any],
    action_name: str,
    allow_protected: bool,
    config: GuardrailsConfig,
    _ref_store: RefStore,
    pace: _PaceProfile,
) -> dict[str, Any]:
    query = str(step.get("text") or step.get("ocr_text") or "").strip()
    if not query:
        raise ValueError(f"{action_name} requires 'text' (or 'ocr_text').")

    full_screen = bool(step.get("full_screen", False))
    hwnd_arg = int(step["hwnd"]) if step.get("hwnd") is not None else None
    title_arg = step.get("title_contains")
    proc_arg = step.get("process_name")

    target_win = None
    if not full_screen:
        try:
            target_win = resolve_window(
                hwnd=hwnd_arg,
                title_contains=title_arg,
                process_name=proc_arg,
            )
        except Exception:
            if hwnd_arg is not None or title_arg or proc_arg:
                raise
            target_win = None

    if target_win is not None:
        assert_window_allowed(target_win, allow_protected_windows=allow_protected, config=config)
        if target_win.is_minimized:
            raise RuntimeError(
                f"Target window {target_win.title!r} is minimized; focus it before {action_name}."
            )
        cap_rect = target_win.rect
        cap_hwnd: int | None = target_win.hwnd
        prefer_dc = not target_win.is_foreground
    else:
        cap_rect = get_virtual_screen_rect()
        cap_hwnd = None
        prefer_dc = False

    language = str(step.get("language", "en-US"))
    case_sensitive = bool(step.get("case_sensitive", False))
    img, actual_rect = capture_rect(rect=cap_rect, hwnd=cap_hwnd, prefer_window_dc=prefer_dc)
    ocr_res = run_ocr_on_image(
        img,
        origin=actual_rect,
        language=language,
        search_text=query,
        case_sensitive=case_sensitive,
    )
    matches = ocr_res.get("matches", [])
    if not matches:
        raise RuntimeError(f"OCR text {query!r} not found on target surface (language={language!r}).")

    match_index = int(step.get("match_index", 0))
    if match_index < 0 or match_index >= len(matches):
        raise IndexError(
            f"match_index={match_index} out of range for {len(matches)} OCR matches of {query!r}."
        )
    chosen = matches[match_index]
    tx, ty = int(chosen["center"][0]), int(chosen["center"][1])

    move_ms = int(step.get("move_duration_ms", pace.move_duration_ms))
    if action_name == "move_to_text":
        move_mouse(tx, ty, duration_ms=move_ms)
        return {
            "action": action_name,
            "matched_text": chosen["text"],
            "x": tx,
            "y": ty,
            "match_count": len(matches),
        }

    button = str(step.get("button", "right" if action_name == "right_click_text" else "left"))
    clicks = int(step.get("clicks", 2 if action_name == "double_click_text" else 1))
    hover_ms = int(step.get("hover_ms", pace.hover_ms))
    click_mouse(
        x=tx,
        y=ty,
        button=button,
        clicks=clicks,
        move_duration_ms=move_ms,
        hover_ms=hover_ms,
        allow_protected_windows=allow_protected,
        config=config,
    )
    return {
        "action": action_name,
        "matched_text": chosen["text"],
        "x": tx,
        "y": ty,
        "button": button,
        "clicks": clicks,
        "match_count": len(matches),
    }


def _handle_wait_for(
    step: dict[str, Any],
    _action_name: str,
    _allow_protected: bool,
    _config: GuardrailsConfig,
    _ref_store: RefStore,
    _pace: _PaceProfile,
) -> dict[str, Any]:
    return wait_for_ui_condition(
        title_contains=step.get("title_contains"),
        process_name=step.get("process_name"),
        element_name=step.get("element_name"),
        automation_id=step.get("automation_id"),
        control_type=step.get("control_type"),
        ocr_text=step.get("ocr_text"),
        language=str(step.get("language", "en-US")),
        full_screen=bool(step.get("full_screen", False)),
        hwnd=int(step["hwnd"]) if step.get("hwnd") is not None else None,
        state=str(step.get("state", "present")),
        timeout_seconds=float(step.get("timeout_seconds", 5.0)),
    )


def _handle_sleep(
    step: dict[str, Any],
    _action_name: str,
    _allow_protected: bool,
    config: GuardrailsConfig,
    _ref_store: RefStore,
    _pace: _PaceProfile,
) -> dict[str, Any]:
    seconds = float(step.get("seconds", 0.5))
    if seconds < 0 or seconds > config.max_sleep_seconds:
        raise ValueError(f"sleep seconds must be between 0 and {config.max_sleep_seconds}.")
    time.sleep(seconds)
    return {"action": "sleep", "seconds": seconds}


def _handle_focus_window(
    step: dict[str, Any],
    _action_name: str,
    allow_protected: bool,
    config: GuardrailsConfig,
    _ref_store: RefStore,
    _pace: _PaceProfile,
) -> dict[str, Any]:
    res = win_manage_window(
        action="focus",
        hwnd=int(step["hwnd"]) if step.get("hwnd") is not None else None,
        title_contains=step.get("title_contains"),
        allow_protected_windows=allow_protected,
        config=config,
    )
    return {"action": "focus_window", "window": res.get("window", {})}


def _handle_open_start(
    _step: dict[str, Any],
    _action_name: str,
    allow_protected: bool,
    config: GuardrailsConfig,
    _ref_store: RefStore,
    _pace: _PaceProfile,
) -> dict[str, Any]:
    return open_start_menu(allow_protected_windows=allow_protected, config=config)


_ActionHandler = Callable[
    [dict[str, Any], str, bool, GuardrailsConfig, RefStore, _PaceProfile],
    dict[str, Any],
]

_ACTION_HANDLERS: dict[str, _ActionHandler] = {
    "click": _handle_click,
    "double_click": _handle_click,
    "right_click": _handle_click,
    "click_text": _handle_text_mouse,
    "double_click_text": _handle_text_mouse,
    "right_click_text": _handle_text_mouse,
    "move_to_text": _handle_text_mouse,
    "move": _handle_move,
    "drag": _handle_drag,
    "scroll": _handle_scroll,
    "type_text": _handle_type_text,
    "hotkey": _handle_keys,
    "key_press": _handle_keys,
    "uia_invoke": _handle_uia,
    "uia_toggle": _handle_uia,
    "uia_select": _handle_uia,
    "uia_expand": _handle_uia,
    "uia_collapse": _handle_uia,
    "uia_scroll": _handle_uia,
    "uia_focus": _handle_uia,
    "uia_set_text": _handle_uia,
    "wait_for": _handle_wait_for,
    "sleep": _handle_sleep,
    "focus_window": _handle_focus_window,
    "open_start": _handle_open_start,
}


@mcp.tool()
def list_windows(
    filter_text: str = "",
    include_minimized: bool = False,
    include_untitled: bool = False,
) -> str:
    """List visible top-level Windows windows and monitor DPI layout.

    Args:
        filter_text: Optional case-insensitive substring matching title, process, or class.
        include_minimized: Include minimized windows when True.
        include_untitled: Include untitled windows (e.g., borderless widgets) when True.
    """
    windows = win_list_windows(
        filter_text=filter_text,
        include_minimized=include_minimized,
        include_untitled=include_untitled,
    )
    payload = {
        "dpi_awareness": get_dpi_awareness_mode(),
        "monitors": get_monitors_info(),
        "virtual_screen": get_virtual_screen_rect().to_dict(),
        "count": len(windows),
        "windows": [w.to_dict() for w in windows],
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


@mcp.tool()
def manage_window(
    action: str,
    hwnd: int | None = None,
    title_contains: str | None = None,
    x: int | None = None,
    y: int | None = None,
    width: int | None = None,
    height: int | None = None,
    snap_position: str | None = None,
    app_path: str | None = None,
    args: list[str] | None = None,
    allow_protected_windows: bool = False,
) -> str:
    """Manage a window or launch an application.

    Args:
        action: One of 'focus', 'minimize', 'maximize', 'restore', 'close', 'move_resize', 'snap', 'launch'.
        hwnd: Optional explicit window handle.
        title_contains: Optional substring matching target window title.
        x: Target left coordinate for 'move_resize'.
        y: Target top coordinate for 'move_resize'.
        width: Target width for 'move_resize'.
        height: Target height for 'move_resize'.
        snap_position: Target snap region for action='snap' ('left', 'right', 'top', 'bottom', 'top_left', 'top_right', 'bottom_left', 'bottom_right', 'center').
        app_path: Executable path or name on PATH when action='launch'.
        args: Optional CLI argument list when action='launch'.
        allow_protected_windows: Override Antigravity self-protection when explicitly required.
    """
    cfg = GuardrailsConfig.from_env()
    try:
        res = win_manage_window(
            action=action,
            hwnd=hwnd,
            title_contains=title_contains,
            x=x,
            y=y,
            width=width,
            height=height,
            snap_position=snap_position,
            app_path=app_path,
            args=args,
            allow_protected_windows=allow_protected_windows,
            config=cfg,
        )
        _LOGGER.record(f"window:{action}", "ok", target={"hwnd": hwnd, "title": title_contains})
        return json.dumps(res, ensure_ascii=False, indent=2)
    except Exception as exc:
        _LOGGER.record(
            f"window:{action}",
            "error",
            target={"hwnd": hwnd, "title": title_contains},
            detail=str(exc),
        )
        raise


@mcp.tool()
def observe_ui(
    hwnd: int | None = None,
    title_contains: str | None = None,
    full_screen: bool = False,
    include_screenshot: bool | None = None,
    annotate_som: bool = True,
    compact: bool = True,
    max_elements: int = 80,
    max_depth: int = 8,
    filter_text: str = "",
    interactive_only: bool = True,
    max_image_width: int = 1280,
    image_format: str = "png",
    save_path: str = "",
) -> list[TextContent | ImageContent]:
    """Inspect a window's UI Automation elements with [ref] IDs and smart screenshot capture.

    Args:
        hwnd: Target window handle. Uses active foreground window if omitted.
        title_contains: Optional window title substring to resolve target window.
        full_screen: Capture entire virtual desktop instead of cropping to target window.
        include_screenshot: None (auto: attaches image only when UIA finds 0 elements or full_screen=True),
            True (always attach), or False (skip screenshot for fastest response).
        annotate_som: Draw Set-of-Mark numbered bounding boxes matching [ref] IDs when image is attached.
        compact: True returns concise 1-line-per-element summaries so output stays inline without file offload.
        max_elements: Maximum UIA elements to extract (1-250).
        max_depth: Maximum UIA tree depth to walk (1-20).
        filter_text: Optional substring filter across element name, automation_id, and type.
        interactive_only: Keep interactive controls only; set False to include text/headers.
        max_image_width: Resize screenshot down to this width while keeping screen coordinates intact.
        image_format: 'png' (sharp UI text) or 'jpeg' (smaller payload).
        save_path: Optional file path to save the rendered screenshot.
    """
    cfg = GuardrailsConfig.from_env()
    target_win = None
    if not full_screen:
        try:
            target_win = resolve_window(hwnd=hwnd, title_contains=title_contains)
        except Exception:
            if hwnd is not None or title_contains:
                raise
            target_win = None

    if target_win is not None:
        if target_win.is_minimized:
            return [
                TextContent(
                    text=json.dumps(
                        {
                            "error": "Target window is minimized.",
                            "hint": f"Call manage_window(action='focus', hwnd={target_win.hwnd}) first.",
                            "window": target_win.to_dict(),
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            ]
        snap = inspect_window_uia(
            hwnd=target_win.hwnd,
            window_title=target_win.title,
            window_rect=target_win.rect,
            max_elements=max_elements,
            max_depth=max_depth,
            filter_text=filter_text,
            interactive_only=interactive_only,
        )
        protected, _ = is_protected_window(target_win.process_name, target_win.title, config=cfg)
        win_summary = (
            {
                "hwnd": target_win.hwnd,
                "title": target_win.title,
                "process": target_win.process_name,
                "rect": [
                    target_win.rect.left,
                    target_win.rect.top,
                    target_win.rect.right,
                    target_win.rect.bottom,
                ],
                "is_foreground": target_win.is_foreground,
            }
            if compact
            else target_win.to_dict()
        )
        elements_payload = (
            [el.to_compact_line() for el in snap.elements.values()]
            if compact
            else [el.to_dict() for el in snap.elements.values()]
        )
        meta: dict[str, Any] = {
            "snapshot_id": snap.snapshot_id,
            "window": win_summary,
            "protected_from_actions": protected,
            "element_count": len(snap.elements),
            "elements": elements_payload,
        }
        cap_rect: Rect | None = target_win.rect
        cap_hwnd: int | None = target_win.hwnd
        should_capture = (
            include_screenshot if include_screenshot is not None else (len(snap.elements) == 0)
        )
    else:
        vrect = get_virtual_screen_rect()
        meta = {
            "snapshot_id": "fullscreen",
            "virtual_screen": vrect.to_dict(),
            "element_count": 0,
            "elements": [],
        }
        cap_rect = vrect
        cap_hwnd = None
        should_capture = include_screenshot if include_screenshot is not None else True

    contents: list[TextContent | ImageContent] = []
    if should_capture:
        prefer_dc = target_win is not None and not target_win.is_foreground
        img, actual_rect = capture_rect(rect=cap_rect, hwnd=cap_hwnd, prefer_window_dc=prefer_dc)
        if annotate_som and target_win is not None and snap.elements:
            img = draw_som_overlay(img, actual_rect, snap.elements.values())
        b64, mime, out_w, out_h = encode_image(
            img,
            max_width=max_image_width,
            image_format=image_format,
            save_path=save_path,
        )
        meta["screenshot"] = {
            "capture_rect": actual_rect.to_dict(),
            "image_size": {"width": out_w, "height": out_h},
            "coordinate_space": "physical_screen_pixels",
            "image_scale": {
                "x": round(actual_rect.width / max(1, out_w), 4),
                "y": round(actual_rect.height / max(1, out_h), 4),
            },
            "annotated_som": bool(annotate_som and target_win is not None),
        }
        contents.append(TextContent(text=json.dumps(meta, ensure_ascii=False, indent=2)))
        contents.append(ImageContent(data=b64, mimeType=mime))
    else:
        meta["screenshot_skipped"] = "UIA elements available (pass include_screenshot=True to attach)."
        contents.append(TextContent(text=json.dumps(meta, ensure_ascii=False, indent=2)))

    return contents


@mcp.tool()
def desktop_act(
    actions: list[dict[str, Any]] | dict[str, Any],
    pace: str = "visual",
    stop_on_error: bool = True,
    step_delay_ms: int | None = None,
    allow_protected_windows: bool = False,
) -> str:
    """Execute one desktop action or a sequential batch of actions.

    Defaults to `pace='visual'` so cursor movement, hover pause, and character typing
    remain clearly visible step by step on screen; pass `pace='fast'` for instant actions.

    Each action dict must specify `type`:
    - open_start: safely focus shell and open Windows Start / Search menu
    - focus_window: focus a window by `hwnd` or `title_contains`
    - click / double_click / right_click: `ref` OR (`x`, `y`), optional `button`, `clicks`
    - click_text / double_click_text / right_click_text / move_to_text: OCR-locate `text` on target window (`hwnd`/`title_contains`) or `full_screen`, optional `language`, `match_index`, `case_sensitive`
    - move: `ref` OR (`x`, `y`)
    - drag: (`from_ref` or `x1`,`y1`) and (`to_ref` or `x2`,`y2`), optional `button`, `duration_ms`
    - scroll: `clicks` (negative=down), optional `ref` OR (`x`, `y`), `horizontal`
    - type_text: `text`, optional `ref` (clicks to focus), `mode` ('auto'|'unicode'|'paste'), `clear_first`, `press_enter`, `secret`
    - hotkey / key_press: `keys` (e.g. 'ctrl+c' or ['ctrl', 'shift', 's'])
    - uia_invoke / uia_toggle / uia_select / uia_expand / uia_collapse / uia_scroll / uia_focus / uia_set_text: `ref`, plus `text` for uia_set_text, `state` ('toggle'|'on'|'off') for uia_toggle
    - wait_for: `title_contains`/`element_name`/`control_type`/`ocr_text`, optional `language`, `full_screen`, `state` ('present'|'absent'), `timeout_seconds`
    - sleep: `seconds` (max 10s)
    """
    cfg = GuardrailsConfig.from_env()
    pace_profile = _resolve_pace(pace)
    steps = [actions] if isinstance(actions, dict) else list(actions)
    if not steps:
        raise ValueError("actions cannot be empty.")
    if len(steps) > cfg.max_batch_actions:
        raise ValueError(f"Batch exceeds max limit of {cfg.max_batch_actions} actions.")

    effective_delay = pace_profile.step_delay_ms if step_delay_ms is None else int(step_delay_ms)
    delay_s = max(0.0, min(effective_delay, 2000) / 1000.0)
    results: list[dict[str, Any]] = []

    for idx, step in enumerate(steps):
        check_failsafe(config=cfg)
        act_type = str(step.get("type", "")).strip().lower()
        handler = _ACTION_HANDLERS.get(act_type)
        log_step = (
            {k: ("<secret>" if k == "text" else v) for k, v in step.items()}
            if step.get("secret")
            else step
        )
        if handler is None:
            err = f"Unknown action type {act_type!r}."
            _LOGGER.record(act_type or "unknown", "error", target=log_step, detail=err)
            if stop_on_error:
                raise ValueError(err)
            results.append({"index": idx, "ok": False, "error": err})
            continue

        try:
            res = handler(step, act_type, allow_protected_windows, cfg, GLOBAL_REF_STORE, pace_profile)
            _LOGGER.record(act_type, "ok", target=res)
            results.append({"index": idx, "ok": True, **res})
        except Exception as exc:
            _LOGGER.record(act_type, "error", target=log_step, detail=str(exc))
            if stop_on_error:
                raise
            results.append({"index": idx, "ok": False, "type": act_type, "error": str(exc)})

        if delay_s > 0 and idx + 1 < len(steps):
            time.sleep(delay_s)

    return json.dumps({"pace": pace_profile.name, "executed": len(results), "results": results}, ensure_ascii=False, indent=2)


@mcp.tool()
def ocr_screen(
    hwnd: int | None = None,
    title_contains: str | None = None,
    full_screen: bool = False,
    language: str = "en-US",
    search_text: str = "",
    case_sensitive: bool = False,
) -> str:
    """Run built-in Windows OCR on a window or screen and return text with screen coordinates.

    Args:
        hwnd: Optional target window handle. Uses active foreground window if omitted.
        title_contains: Optional title substring to pick target window.
        full_screen: Capture entire virtual screen instead of a single window.
        language: OCR language tag installed on Windows (e.g. 'en-US', 'ar-SA', or 'auto').
        search_text: Optional text query returning matching word/line centers.
        case_sensitive: Match `search_text` case-sensitively when True.
    """
    target_win = None
    if not full_screen:
        try:
            target_win = resolve_window(hwnd=hwnd, title_contains=title_contains)
        except Exception:
            if hwnd is not None or title_contains:
                raise
            target_win = None

    if target_win is not None and target_win.is_minimized:
        return json.dumps(
            {
                "error": "Target window is minimized.",
                "hint": f"Call manage_window(action='focus', hwnd={target_win.hwnd}) first.",
                "window": target_win.to_dict(),
            },
            ensure_ascii=False,
            indent=2,
        )

    cap_rect = target_win.rect if target_win is not None else get_virtual_screen_rect()
    cap_hwnd = target_win.hwnd if target_win is not None else None
    prefer_dc = target_win is not None and not target_win.is_foreground
    img, actual_rect = capture_rect(rect=cap_rect, hwnd=cap_hwnd, prefer_window_dc=prefer_dc)
    res = run_ocr_on_image(
        img,
        origin=actual_rect,
        language=language,
        search_text=search_text,
        case_sensitive=case_sensitive,
    )
    if target_win is not None:
        res["window"] = target_win.to_dict()
    return json.dumps(res, ensure_ascii=False, indent=2)


@mcp.tool()
def get_action_log(
    limit: int = 20,
    action_filter: str = "",
    status_filter: str = "",
    clear: bool = False,
) -> str:
    """Return or clear recent recorded desktop GUI actions from the audit log."""
    if clear:
        cleared = _LOGGER.clear()
        return json.dumps({"log_path": str(_LOGGER.path), "cleared": cleared}, ensure_ascii=False, indent=2)
    events = _LOGGER.read_recent(limit=limit, action_filter=action_filter, status_filter=status_filter)
    return json.dumps(
        {"log_path": str(_LOGGER.path), "count": len(events), "events": events},
        ensure_ascii=False,
        indent=2,
    )


def main() -> None:
    """Run Script GUI MCP server over stdio."""
    init_dpi_awareness()
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()

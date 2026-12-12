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

from .capture import (
    annotate_som as draw_som_overlay,
    capture_rect,
    encode_image,
    resolve_region_rect,
)
from .cursor_indicator import agent_cursor_scope
from .guardrails import ActionLogger, GuardrailsConfig, check_failsafe, is_protected_window
from .models import Rect, UIElementRef
from .ocr import format_ocr_compact, list_ocr_languages, run_ocr_on_image
from .session_control import (
    begin_control_session,
    end_control_session,
    is_control_session_active,
    touch_control_session,
)
from .uia import (
    GLOBAL_REF_STORE,
    RefStore,
    find_uia_element,
    inspect_window_uia,
    perform_uia_action,
    wait_for_ui_condition,
)
from .user_takeover import user_takeover_scope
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
    resume_idle_scope,
    scroll_mouse,
    type_text as win_type_text,
)

mcp = MCPServer(
    name="script-gui",
    title="Script GUI",
    description=(
        "High-speed DPI-aware Windows desktop GUI observation and control with CacheRequest UIA, "
        "Set-of-Mark overlays, custom agent cursor, left-click user takeover, selector-based actions, "
        "token-compact payloads, and multilingual persistent OCR."
    ),
    version="0.4.0",
    instructions=(
        "Use compact=True (default) to save tokens. Prefer single-call patterns: "
        "ensure_window to launch/focus, selector-based click/type_text/uia_* (by name or automation_id) "
        "when labels are known, and desktop_act(observe_after='compact') to avoid extra observe_ui turns. "
        "Keep pace='visual' and visual_cursor=True + pause_on_user_click=True by default."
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
        step_delay_ms=250,
        move_duration_ms=450,
        hover_ms=120,
        char_delay_ms=22,
    ),
    "balanced": _PaceProfile(
        name="balanced",
        step_delay_ms=90,
        move_duration_ms=120,
        hover_ms=35,
        char_delay_ms=8,
    ),
    "fast": _PaceProfile(
        name="fast",
        step_delay_ms=60,
        move_duration_ms=0,
        hover_ms=0,
        char_delay_ms=0,
    ),
}


def _dump_json(payload: Any, compact: bool = True) -> str:
    if compact:
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _resolve_pace(pace: str) -> _PaceProfile:
    key = pace.strip().lower()
    if key not in _PACE_PROFILES:
        raise ValueError(f"Unsupported pace {pace!r}. Expected 'visual', 'balanced', or 'fast'.")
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


def _resolve_step_element(
    step: dict[str, Any],
    allow_protected: bool,
    config: GuardrailsConfig,
    ref_store: RefStore,
    interactive_only: bool = False,
) -> UIElementRef:
    """Resolve an element by `ref` or directly via (`name` / `automation_id` / `control_type`)."""
    if step.get("ref") is not None:
        _, elem = ref_store.resolve_ref(int(step["ref"]), snapshot_id=step.get("snapshot_id"))
        if not allow_protected:
            win = resolve_window(hwnd=elem.hwnd)
            assert_window_allowed(win, allow_protected_windows=False, config=config)
        return elem

    name_q = step.get("name")
    aid_q = step.get("automation_id")
    ctype_q = step.get("control_type")
    if not any([name_q, aid_q, ctype_q]):
        raise ValueError("Action requires 'ref' or a selector ('name', 'automation_id', or 'control_type').")

    hwnd_arg = int(step["hwnd"]) if step.get("hwnd") is not None else None
    win = resolve_window(
        hwnd=hwnd_arg,
        title_contains=step.get("title_contains"),
        process_name=step.get("process_name"),
    )
    assert_window_allowed(win, allow_protected_windows=allow_protected, config=config)
    if win.is_minimized:
        raise RuntimeError(f"Target window {win.title!r} is minimized; focus it first.")

    elem = find_uia_element(
        hwnd=win.hwnd,
        name=str(name_q) if name_q is not None else None,
        automation_id=str(aid_q) if aid_q is not None else None,
        control_type=str(ctype_q) if ctype_q is not None else None,
        match_index=int(step.get("match_index", 0)),
        interactive_only=interactive_only,
    )
    if elem is None:
        raise RuntimeError(
            f"UIA element not found in {win.title!r} "
            f"(name={name_q!r}, automation_id={aid_q!r}, control_type={ctype_q!r})."
        )
    return elem


def _resolve_target_point(
    step: dict[str, Any],
    allow_protected: bool,
    config: GuardrailsConfig,
    ref_store: RefStore,
) -> tuple[int, int, UIElementRef | None]:
    if step.get("ref") is not None:
        return _resolve_ref_point(
            int(step["ref"]),
            step.get("snapshot_id"),
            allow_protected,
            config,
            ref_store,
        )

    if any(step.get(k) is not None for k in ("name", "automation_id", "control_type")):
        elem = _resolve_step_element(step, allow_protected, config, ref_store)
        cx, cy = elem.center
        return cx, cy, elem

    if step.get("x") is not None and step.get("y") is not None:
        return int(step["x"]), int(step["y"]), None

    raise ValueError("Action requires 'ref', selector ('name'/'automation_id'/'control_type'), or ('x', 'y').")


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
        out["hwnd"] = elem.hwnd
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
    if step.get("ref") is not None or any(step.get(k) is not None for k in ("name", "automation_id", "control_type")):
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
    target_hwnd: int | None = None
    if step.get("ref") is not None or any(step.get(k) is not None for k in ("name", "automation_id", "control_type")):
        x, y, elem = _resolve_target_point(step, allow_protected, config, ref_store)
        if elem is not None:
            target_hwnd = elem.hwnd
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
    out: dict[str, Any] = {
        "action": "type_text",
        "chars": len(text),
        "mode": used_mode,
        "press_enter": bool(step.get("press_enter", False)),
    }
    if target_hwnd is not None:
        out["hwnd"] = target_hwnd
    return out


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
    elem = _resolve_step_element(step, allow_protected, config, ref_store)
    if pace.name in {"visual", "balanced"} and elem.rect.is_valid:
        cx, cy = elem.center
        move_mouse(cx, cy, duration_ms=pace.move_duration_ms)
        if pace.hover_ms > 0:
            time.sleep(pace.hover_ms / 1000.0)

    kwargs: dict[str, Any] = {"elem": elem, "action": action_name, "text": str(step.get("text", ""))}
    if action_name == "uia_toggle" or "state" in step:
        kwargs["state"] = str(step.get("state", "toggle"))
    if action_name == "uia_set_value" or step.get("value") is not None:
        kwargs["value"] = float(step["value"]) if step.get("value") is not None else None
    if step.get("direction") is not None:
        kwargs["direction"] = str(step["direction"])
    if step.get("amount") is not None:
        kwargs["amount"] = str(step["amount"])

    res = perform_uia_action(**kwargs)
    res.setdefault("hwnd", elem.hwnd)
    return res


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
        base_rect = target_win.rect
        cap_hwnd: int | None = target_win.hwnd
        prefer_dc = not target_win.is_foreground
    else:
        base_rect = get_virtual_screen_rect()
        cap_hwnd = None
        prefer_dc = False

    cap_rect = resolve_region_rect(
        base_rect,
        region=step.get("region"),
        region_relative=bool(step.get("region_relative", False)),
    )
    language = str(step.get("language", "en-US"))
    case_sensitive = bool(step.get("case_sensitive", False))
    upscale = float(step.get("upscale", 1.0))

    img, actual_rect = capture_rect(rect=cap_rect, hwnd=cap_hwnd, prefer_window_dc=prefer_dc)
    ocr_kwargs: dict[str, Any] = {
        "origin": actual_rect,
        "language": language,
        "search_text": query,
        "case_sensitive": case_sensitive,
    }
    if upscale > 1.01:
        ocr_kwargs["upscale"] = upscale

    ocr_res = run_ocr_on_image(img, **ocr_kwargs)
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
    out: dict[str, Any] = {
        "action": action_name,
        "matched_text": chosen["text"],
        "x": tx,
        "y": ty,
        "button": button,
        "clicks": clicks,
        "match_count": len(matches),
    }
    if cap_hwnd is not None:
        out["hwnd"] = cap_hwnd
    return out


def _handle_wait_for(
    step: dict[str, Any],
    _action_name: str,
    _allow_protected: bool,
    _config: GuardrailsConfig,
    _ref_store: RefStore,
    _pace: _PaceProfile,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "title_contains": step.get("title_contains"),
        "process_name": step.get("process_name"),
        "element_name": step.get("element_name"),
        "automation_id": step.get("automation_id"),
        "control_type": step.get("control_type"),
        "ocr_text": step.get("ocr_text"),
        "language": str(step.get("language", "en-US")),
        "full_screen": bool(step.get("full_screen", False)),
        "hwnd": int(step["hwnd"]) if step.get("hwnd") is not None else None,
        "state": str(step.get("state", "present")),
        "timeout_seconds": float(step.get("timeout_seconds", 5.0)),
    }
    if step.get("element_state") is not None:
        kwargs["element_state"] = str(step["element_state"])
    if step.get("visual_stable_ms") is not None:
        kwargs["visual_stable_ms"] = int(step["visual_stable_ms"])
    if step.get("visual_change"):
        kwargs["visual_change"] = True
    return wait_for_ui_condition(**kwargs)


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
        process_name=step.get("process_name"),
        allow_protected_windows=allow_protected,
        config=config,
    )
    return {
        "action": "focus_window",
        "focused_verified": res.get("focused_verified", True),
        "window": res.get("window", {}),
    }


def _handle_ensure_window(
    step: dict[str, Any],
    _action_name: str,
    allow_protected: bool,
    config: GuardrailsConfig,
    _ref_store: RefStore,
    _pace: _PaceProfile,
) -> dict[str, Any]:
    return win_manage_window(
        action="ensure",
        hwnd=int(step["hwnd"]) if step.get("hwnd") is not None else None,
        title_contains=step.get("title_contains"),
        process_name=step.get("process_name"),
        app_path=step.get("app_path"),
        args=step.get("args"),
        wait_timeout_seconds=float(step.get("wait_timeout_seconds", 8.0)),
        allow_protected_windows=allow_protected,
        config=config,
    )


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
    "uia_set_value": _handle_uia,
    "wait_for": _handle_wait_for,
    "sleep": _handle_sleep,
    "focus_window": _handle_focus_window,
    "ensure_window": _handle_ensure_window,
    "open_start": _handle_open_start,
}


def _collect_post_action_observation(
    mode: str,
    results: list[dict[str, Any]],
    steps: list[dict[str, Any]],
    observe_hwnd: int | None,
    observe_title_contains: str | None,
    observe_process_name: str | None,
    allow_protected: bool,
    cfg: GuardrailsConfig,
) -> dict[str, Any] | None:
    """Capture a compact UIA or OCR observation at the end of desktop_act to save a round-trip."""
    obs_mode = mode.strip().lower()
    if obs_mode == "none":
        return None
    if obs_mode not in {"compact", "ocr"}:
        raise ValueError("observe_after must be 'none', 'compact', or 'ocr'.")

    inferred_hwnd = observe_hwnd
    if inferred_hwnd is None and not observe_title_contains and not observe_process_name:
        for res in reversed(results):
            if isinstance(res.get("hwnd"), int):
                inferred_hwnd = int(res["hwnd"])
                break
            win_obj = res.get("window")
            if isinstance(win_obj, dict) and isinstance(win_obj.get("hwnd"), int):
                inferred_hwnd = int(win_obj["hwnd"])
                break
        if inferred_hwnd is None:
            for st in reversed(steps):
                if st.get("hwnd") is not None:
                    inferred_hwnd = int(st["hwnd"])
                    break
                if st.get("title_contains"):
                    observe_title_contains = str(st["title_contains"])
                    break
                if st.get("process_name"):
                    observe_process_name = str(st["process_name"])
                    break

    try:
        target_win = resolve_window(
            hwnd=inferred_hwnd,
            title_contains=observe_title_contains,
            process_name=observe_process_name,
        )
    except Exception as exc:
        return {"error": f"Post-action observation skipped: {exc}"}

    if not allow_protected:
        blocked, _ = is_protected_window(target_win.process_name, target_win.title, config=cfg)
        if blocked:
            return {"skipped": "Foreground window belongs to protected Antigravity process."}

    if target_win.is_minimized:
        return {"error": "Target window is minimized.", "hwnd": target_win.hwnd}

    if obs_mode == "ocr":
        img, actual_rect = capture_rect(
            rect=target_win.rect,
            hwnd=target_win.hwnd,
            prefer_window_dc=not target_win.is_foreground,
        )
        ocr_res = run_ocr_on_image(img, origin=actual_rect, language="auto")
        compact_ocr = format_ocr_compact(ocr_res, include_words=False)
        compact_ocr["hwnd"] = target_win.hwnd
        return compact_ocr

    snap = inspect_window_uia(
        hwnd=target_win.hwnd,
        window_title=target_win.title,
        window_rect=target_win.rect,
        max_elements=80,
        max_depth=8,
    )
    return {
        "snapshot_id": snap.snapshot_id,
        "hwnd": target_win.hwnd,
        "title": target_win.title,
        "element_count": len(snap.elements),
        "elements": [el.to_compact_line() for el in snap.elements.values()],
    }


@mcp.tool()
def list_windows(
    filter_text: str = "",
    include_minimized: bool = False,
    include_untitled: bool = False,
    compact: bool = True,
    include_ocr_languages: bool = False,
) -> str:
    """List visible top-level Windows windows and monitor DPI layout.

    Args:
        filter_text: Optional case-insensitive substring matching title, process, or class.
        include_minimized: Include minimized windows when True.
        include_untitled: Include untitled windows (e.g., borderless widgets) when True.
        compact: True returns token-compact 1-line summaries; False returns full JSON dicts.
        include_ocr_languages: Include installed Windows OCR language tags when True.
    """
    touch_control_session()
    windows = win_list_windows(
        filter_text=filter_text,
        include_minimized=include_minimized,
        include_untitled=include_untitled,
    )
    monitors = get_monitors_info()
    if compact:
        mon_lines = [
            f"M{i}:{'primary,' if m.get('primary') else ''}"
            f"{m['bounds']['width']}x{m['bounds']['height']}"
            f"@({m['bounds']['left']},{m['bounds']['top']}) scale={m['scale']}"
            for i, m in enumerate(monitors)
        ]
        payload: dict[str, Any] = {
            "dpi": get_dpi_awareness_mode(),
            "monitors": mon_lines,
            "count": len(windows),
            "windows": [w.to_compact_line() for w in windows],
        }
    else:
        payload = {
            "dpi_awareness": get_dpi_awareness_mode(),
            "monitors": monitors,
            "virtual_screen": get_virtual_screen_rect().to_dict(),
            "count": len(windows),
            "windows": [w.to_dict() for w in windows],
        }
    if include_ocr_languages:
        try:
            payload["ocr_languages"] = list_ocr_languages()
        except Exception as exc:
            payload["ocr_languages_error"] = str(exc)
    return _dump_json(payload, compact=compact)


@mcp.tool()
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
) -> str:
    """Manage a window, launch/ensure an app, or toggle the continuous blue agent cursor.

    Args:
        action: One of 'focus', 'minimize', 'maximize', 'restore', 'close', 'move_resize', 'snap', 'launch', 'ensure', 'cursor_on', 'cursor_off'.
        hwnd: Optional explicit window handle.
        title_contains: Optional substring matching target window title.
        process_name: Optional process executable name (e.g. 'notepad.exe').
        x: Target left coordinate for 'move_resize'.
        y: Target top coordinate for 'move_resize'.
        width: Target width for 'move_resize'.
        height: Target height for 'move_resize'.
        snap_position: Snap region ('left', 'right', 'top', 'bottom', 'top_left', 'top_right', 'bottom_left', 'bottom_right', 'center').
        monitor: Optional target monitor for 'snap' (index 0/1..., 'primary', 'next', or 'prev').
        app_path: Executable path or name on PATH for 'launch' / 'ensure'.
        args: Optional CLI argument list for 'launch' / 'ensure'.
        wait_timeout_seconds: Max seconds for 'ensure' to wait for launched window (or TTL seconds for 'cursor_on').
        allow_protected_windows: Override Antigravity self-protection when explicitly required.
    """
    act_key = action.strip().lower()
    if act_key == "cursor_on":
        ttl = max(5.0, float(wait_timeout_seconds)) if wait_timeout_seconds and wait_timeout_seconds != 8.0 else 25.0
        started = begin_control_session(ttl_seconds=ttl)
        _LOGGER.record("window:cursor_on", "ok", target={"ttl": ttl})
        return _dump_json({"action": "cursor_on", "active": started, "ttl_seconds": ttl}, compact=True)
    if act_key == "cursor_off":
        end_control_session()
        _LOGGER.record("window:cursor_off", "ok")
        return _dump_json({"action": "cursor_off", "active": False}, compact=True)

    touch_control_session()
    cfg = GuardrailsConfig.from_env()
    try:
        res = win_manage_window(
            action=action,
            hwnd=hwnd,
            title_contains=title_contains,
            process_name=process_name,
            x=x,
            y=y,
            width=width,
            height=height,
            snap_position=snap_position,
            monitor=monitor,
            app_path=app_path,
            args=args,
            wait_timeout_seconds=wait_timeout_seconds,
            allow_protected_windows=allow_protected_windows,
            config=cfg,
        )
        _LOGGER.record(
            f"window:{action}",
            "ok",
            target={"hwnd": hwnd, "title": title_contains, "process": process_name},
        )
        return _dump_json(res, compact=True)
    except Exception as exc:
        _LOGGER.record(
            f"window:{action}",
            "error",
            target={"hwnd": hwnd, "title": title_contains, "process": process_name},
            detail=str(exc),
        )
        raise


@mcp.tool()
def observe_ui(
    hwnd: int | None = None,
    title_contains: str | None = None,
    process_name: str | None = None,
    full_screen: bool = False,
    region: list[int] | None = None,
    region_relative: bool = False,
    include_screenshot: bool | None = None,
    annotate_som: bool = True,
    compact: bool = True,
    max_elements: int = 80,
    max_depth: int = 8,
    filter_text: str = "",
    control_types: list[str] | None = None,
    interactive_only: bool = True,
    include_popups: bool = True,
    diff_from_last: bool = False,
    max_image_width: int = 1280,
    image_format: str = "png",
    save_path: str = "",
) -> list[TextContent | ImageContent]:
    """Inspect a window's UI Automation elements with [ref] IDs and smart screenshot capture.

    Args:
        hwnd: Target window handle. Uses active foreground window if omitted.
        title_contains: Optional window title substring to resolve target window.
        process_name: Optional process executable name (e.g. 'notepad.exe').
        full_screen: Capture entire virtual desktop instead of cropping to target window.
        region: Optional [left, top, right, bottom] crop box in physical pixels (or window-relative if region_relative=True).
        region_relative: Interpret `region` relative to target window top-left when True.
        include_screenshot: None (auto: attaches image only when UIA finds 0 elements or full_screen=True),
            True (always attach), or False (skip screenshot for fastest response).
        annotate_som: Draw Set-of-Mark numbered bounding boxes matching [ref] IDs when image is attached.
        compact: True returns concise 1-line-per-element summaries so output stays inline without file offload.
        max_elements: Maximum UIA elements to extract (1-250).
        max_depth: Maximum UIA tree depth to walk (1-20).
        filter_text: Optional substring filter across element name, automation_id, and type.
        control_types: Optional allowlist of UIA control types (e.g. ['Button', 'Edit']).
        interactive_only: Keep interactive controls only; set False to include text/headers.
        include_popups: Also include active context menus / dropdown popups owned by the target process.
        diff_from_last: Include added/removed/changed element delta vs previous snapshot of this window.
        max_image_width: Resize screenshot down to this width while keeping screen coordinates intact.
        image_format: 'png' (sharp UI text) or 'jpeg' (smaller payload).
        save_path: Optional file path to save the rendered screenshot.
    """
    touch_control_session()
    cfg = GuardrailsConfig.from_env()
    target_win = None
    if not full_screen:
        try:
            target_win = resolve_window(
                hwnd=hwnd,
                title_contains=title_contains,
                process_name=process_name,
            )
        except Exception:
            if hwnd is not None or title_contains or process_name:
                raise
            target_win = None

    snap = None
    if target_win is not None:
        if target_win.is_minimized:
            return [
                TextContent(
                    text=_dump_json(
                        {
                            "error": "Target window is minimized.",
                            "hint": f"Call manage_window(action='focus', hwnd={target_win.hwnd}) first.",
                            "window": target_win.to_dict(),
                        },
                        compact=compact,
                    )
                )
            ]
        clip_region = (
            resolve_region_rect(target_win.rect, region=region, region_relative=region_relative)
            if region is not None
            else None
        )
        uia_kwargs: dict[str, Any] = {
            "hwnd": target_win.hwnd,
            "window_title": target_win.title,
            "window_rect": target_win.rect,
            "max_elements": max_elements,
            "max_depth": max_depth,
            "filter_text": filter_text,
            "interactive_only": interactive_only,
        }
        if clip_region is not None:
            uia_kwargs["region"] = clip_region
        if control_types is not None:
            uia_kwargs["control_types"] = control_types
        if not include_popups:
            uia_kwargs["include_popups"] = False

        snap = inspect_window_uia(**uia_kwargs)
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
        if diff_from_last:
            prev = GLOBAL_REF_STORE.get_previous_for_hwnd(
                target_win.hwnd, exclude_snapshot_id=snap.snapshot_id
            )
            meta["diff"] = snap.diff_against(prev)
        cap_rect: Rect | None = clip_region or target_win.rect
        cap_hwnd: int | None = target_win.hwnd
        should_capture = (
            include_screenshot if include_screenshot is not None else (len(snap.elements) == 0)
        )
    else:
        vrect = get_virtual_screen_rect()
        cap_rect = (
            resolve_region_rect(vrect, region=region, region_relative=False)
            if region is not None
            else vrect
        )
        meta = {
            "snapshot_id": "fullscreen",
            "virtual_screen": vrect.to_dict(),
            "element_count": 0,
            "elements": [],
        }
        cap_hwnd = None
        should_capture = include_screenshot if include_screenshot is not None else True

    contents: list[TextContent | ImageContent] = []
    if should_capture:
        prefer_dc = target_win is not None and not target_win.is_foreground
        img, actual_rect = capture_rect(rect=cap_rect, hwnd=cap_hwnd, prefer_window_dc=prefer_dc)
        if annotate_som and target_win is not None and snap is not None and snap.elements:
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
        contents.append(TextContent(text=_dump_json(meta, compact=compact)))
        contents.append(ImageContent(data=b64, mimeType=mime))
    else:
        meta["screenshot_skipped"] = "UIA elements available (pass include_screenshot=True to attach)."
        contents.append(TextContent(text=_dump_json(meta, compact=compact)))

    return contents


@mcp.tool()
def desktop_act(
    actions: list[dict[str, Any]] | dict[str, Any],
    pace: str = "visual",
    stop_on_error: bool = True,
    step_delay_ms: int | None = None,
    allow_protected_windows: bool = False,
    visual_cursor: bool = True,
    pause_on_user_click: bool = True,
    resume_idle_seconds: float = 5.0,
    keep_cursor_active: bool | None = None,
    observe_after: str = "none",
    observe_hwnd: int | None = None,
    observe_title_contains: str | None = None,
    observe_process_name: str | None = None,
) -> str:
    """Execute one desktop action or a sequential batch of actions.

    Defaults to `pace='visual'`, `visual_cursor=True` (bold blue AI cursor while active),
    and `pause_on_user_click=True` (pauses on user left-click and resumes after 5s mouse idle).
    Pass `keep_cursor_active=True` on multi-step tasks so the cursor stays blue across turns
    until `keep_cursor_active=False` or `manage_window(action='cursor_off')` (auto-restores on idle).

    Each action dict must specify `type`:
    - ensure_window: focus existing window (`hwnd`/`title_contains`/`process_name`) or launch `app_path` and wait
    - open_start / focus_window (`hwnd`/`title_contains`/`process_name`)
    - click / double_click / right_click / move / scroll: `ref` OR selector (`name`/`automation_id`/`control_type`) OR (`x`, `y`)
    - click_text / double_click_text / right_click_text / move_to_text: OCR `text`, optional `language` ('auto', 'ar-SA,en-US', ...), `region`, `upscale`, `match_index`
    - drag: (`from_ref` or `x1`,`y1`) and (`to_ref` or `x2`,`y2`)
    - type_text: `text`, optional `ref` or selector (`name`/`automation_id`), `mode` ('auto'|'unicode'|'paste'), `clear_first`, `press_enter`, `secret`
    - hotkey / key_press: `keys` (e.g. 'ctrl+c' or ['ctrl', 'shift', 's'])
    - uia_invoke / uia_toggle / uia_select / uia_expand / uia_collapse / uia_scroll / uia_focus / uia_set_text / uia_set_value: `ref` or selector
    - wait_for: `title_contains`/`process_name`/`element_name`/`automation_id`/`control_type`/`element_state`/`ocr_text`/`visual_stable_ms`/`visual_change`
    - sleep: `seconds` (max 10s)
    """
    cfg = GuardrailsConfig.from_env()
    pace_profile = _resolve_pace(pace)
    steps = [actions] if isinstance(actions, dict) else list(actions)
    if not steps:
        raise ValueError("actions cannot be empty.")
    if len(steps) > cfg.max_batch_actions:
        raise ValueError(f"Batch exceeds max limit of {cfg.max_batch_actions} actions.")

    if keep_cursor_active is True and visual_cursor:
        begin_control_session(resume_idle_seconds=resume_idle_seconds)
    else:
        touch_control_session()

    effective_delay = pace_profile.step_delay_ms if step_delay_ms is None else int(step_delay_ms)
    delay_s = max(0.0, min(effective_delay, 2000) / 1000.0)
    results: list[dict[str, Any]] = []
    interrupts_total = 0

    try:
        with resume_idle_scope(resume_idle_seconds):
            with agent_cursor_scope(enabled=visual_cursor):
                with user_takeover_scope(enabled=pause_on_user_click) as takeover_guard:
                    for idx, step in enumerate(steps):
                        check_failsafe(config=cfg)
                        if pause_on_user_click and takeover_guard.wait_if_paused(
                            resume_idle_seconds=resume_idle_seconds, config=cfg
                        ):
                            _LOGGER.record("user_takeover", "ok", detail="Resumed after user mouse idle")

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
                            res = handler(
                                step, act_type, allow_protected_windows, cfg, GLOBAL_REF_STORE, pace_profile
                            )
                            _LOGGER.record(act_type, "ok", target=res)
                            results.append({"index": idx, "ok": True, **res})
                        except Exception as exc:
                            _LOGGER.record(act_type, "error", target=log_step, detail=str(exc))
                            if stop_on_error:
                                raise
                            results.append({"index": idx, "ok": False, "type": act_type, "error": str(exc)})

                        if delay_s > 0 and idx + 1 < len(steps):
                            time.sleep(delay_s)

                    interrupts_total = takeover_guard.interrupt_count
    finally:
        if keep_cursor_active is False:
            end_control_session()
        elif is_control_session_active():
            touch_control_session()

    payload: dict[str, Any] = {
        "pace": pace_profile.name,
        "executed": len(results),
        "results": results,
    }
    if interrupts_total > 0:
        payload["user_interruptions"] = interrupts_total
    if is_control_session_active():
        payload["cursor_session"] = "active"

    obs = _collect_post_action_observation(
        mode=observe_after,
        results=results,
        steps=steps,
        observe_hwnd=observe_hwnd,
        observe_title_contains=observe_title_contains,
        observe_process_name=observe_process_name,
        allow_protected=allow_protected_windows,
        cfg=cfg,
    )
    if obs is not None:
        payload["observation"] = obs

    return _dump_json(payload, compact=True)


@mcp.tool()
def ocr_screen(
    hwnd: int | None = None,
    title_contains: str | None = None,
    process_name: str | None = None,
    full_screen: bool = False,
    region: list[int] | None = None,
    region_relative: bool = False,
    language: str = "en-US",
    search_text: str = "",
    case_sensitive: bool = False,
    upscale: float = 1.0,
    compact: bool = True,
    include_words: bool = False,
    list_languages: bool = False,
) -> str:
    """Run built-in Windows OCR on a window/region and return text with screen coordinates.

    Args:
        hwnd: Optional target window handle. Uses active foreground window if omitted.
        title_contains: Optional title substring to pick target window.
        process_name: Optional process executable name (e.g. 'notepad.exe').
        full_screen: Capture entire virtual screen instead of a single window.
        region: Optional [left, top, right, bottom] crop box to speed up OCR and save tokens.
        region_relative: Interpret `region` relative to target window top-left when True.
        language: OCR language tag ('en-US', 'ar-SA', 'ar-SA,en-US', or 'auto').
        search_text: Optional text query returning matching phrase/word centers.
        case_sensitive: Match `search_text` case-sensitively when True.
        upscale: Optional upscale factor (1.0-3.0) for tiny UI text.
        compact: True returns 1-line summaries without noisy word boxes (saves 60-80% tokens).
        include_words: Include raw per-word bounding boxes even in compact mode.
        list_languages: Return installed Windows OCR recognizer languages without capturing screen.
    """
    touch_control_session()
    if list_languages:
        return _dump_json({"languages": list_ocr_languages()}, compact=compact)

    target_win = None
    if not full_screen:
        try:
            target_win = resolve_window(
                hwnd=hwnd,
                title_contains=title_contains,
                process_name=process_name,
            )
        except Exception:
            if hwnd is not None or title_contains or process_name:
                raise
            target_win = None

    if target_win is not None and target_win.is_minimized:
        return _dump_json(
            {
                "error": "Target window is minimized.",
                "hint": f"Call manage_window(action='focus', hwnd={target_win.hwnd}) first.",
                "window": target_win.to_dict(),
            },
            compact=compact,
        )

    base_rect = target_win.rect if target_win is not None else get_virtual_screen_rect()
    cap_rect = resolve_region_rect(base_rect, region=region, region_relative=region_relative)
    cap_hwnd = target_win.hwnd if target_win is not None else None
    prefer_dc = target_win is not None and not target_win.is_foreground
    img, actual_rect = capture_rect(rect=cap_rect, hwnd=cap_hwnd, prefer_window_dc=prefer_dc)

    ocr_kwargs: dict[str, Any] = {
        "origin": actual_rect,
        "language": language,
        "search_text": search_text,
        "case_sensitive": case_sensitive,
    }
    if upscale > 1.01:
        ocr_kwargs["upscale"] = upscale

    res = run_ocr_on_image(img, **ocr_kwargs)
    if target_win is not None:
        res["window"] = (
            {"hwnd": target_win.hwnd, "title": target_win.title, "process": target_win.process_name}
            if compact
            else target_win.to_dict()
        )
    if compact:
        res = format_ocr_compact(res, include_words=include_words)
    return _dump_json(res, compact=compact)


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
        return _dump_json({"log_path": str(_LOGGER.path), "cleared": cleared}, compact=True)
    events = _LOGGER.read_recent(limit=limit, action_filter=action_filter, status_filter=status_filter)
    return _dump_json(
        {"log_path": str(_LOGGER.path), "count": len(events), "events": events},
        compact=False,
    )


def main() -> None:
    """Run Script GUI MCP server over stdio."""
    init_dpi_awareness()
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()

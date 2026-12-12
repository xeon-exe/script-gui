"""Windows UI Automation inspection with CacheRequest, RefStore caching, pattern actions, and wait_for."""

from __future__ import annotations

from collections import OrderedDict, deque
from contextlib import contextmanager
import threading
import time
from typing import Any, Iterator
import uuid

import comtypes
import comtypes.client

from .capture import capture_rect, compute_frame_signature
from .dpi import get_virtual_screen_rect, init_dpi_awareness
from .guardrails import is_protected_window
from .models import Rect, RefSnapshot, UIElementRef
from .ocr import run_ocr_on_image
from .windows_api import get_window_info, list_windows, resolve_window

init_dpi_awareness()

_uia_mod_lock = threading.Lock()
_uia_mod: Any = None
_control_type_map_cache: dict[int, str] | None = None
_THREAD_LOCAL = threading.local()


def _get_uia_module() -> Any:
    global _uia_mod, _control_type_map_cache
    if _uia_mod is None:
        with _uia_mod_lock:
            if _uia_mod is None:
                comtypes.client.GetModule("UIAutomationCore.dll")
                from comtypes.gen import UIAutomationClient as mod

                _uia_mod = mod
                _control_type_map_cache = _build_control_type_map(mod)
    return _uia_mod


def _build_control_type_map(uia: Any) -> dict[int, str]:
    mapping: dict[int, str] = {}
    for attr in dir(uia):
        if attr.startswith("UIA_") and attr.endswith("ControlTypeId"):
            short = attr[4 : -len("ControlTypeId")]
            mapping[int(getattr(uia, attr))] = short
    return mapping


def _get_control_type_map(uia: Any) -> dict[int, str]:
    global _control_type_map_cache
    if _control_type_map_cache is None:
        _control_type_map_cache = _build_control_type_map(uia)
    return _control_type_map_cache


def _build_cache_request(client: Any, uia: Any) -> Any:
    cr = client.CreateCacheRequest()
    for prop_id in (
        uia.UIA_ControlTypePropertyId,
        uia.UIA_NamePropertyId,
        uia.UIA_AutomationIdPropertyId,
        uia.UIA_BoundingRectanglePropertyId,
        uia.UIA_IsEnabledPropertyId,
        uia.UIA_IsOffscreenPropertyId,
        uia.UIA_IsPasswordPropertyId,
        uia.UIA_HasKeyboardFocusPropertyId,
        uia.UIA_IsKeyboardFocusablePropertyId,
        uia.UIA_HelpTextPropertyId,
        uia.UIA_RuntimeIdPropertyId,
        uia.UIA_ValueValuePropertyId,
        uia.UIA_ValueIsReadOnlyPropertyId,
        uia.UIA_ToggleToggleStatePropertyId,
        uia.UIA_SelectionItemIsSelectedPropertyId,
        uia.UIA_ExpandCollapseExpandCollapseStatePropertyId,
        uia.UIA_RangeValueValuePropertyId,
        uia.UIA_IsInvokePatternAvailablePropertyId,
        uia.UIA_IsValuePatternAvailablePropertyId,
        uia.UIA_IsTogglePatternAvailablePropertyId,
        uia.UIA_IsSelectionItemPatternAvailablePropertyId,
        uia.UIA_IsExpandCollapsePatternAvailablePropertyId,
        uia.UIA_IsScrollItemPatternAvailablePropertyId,
        uia.UIA_IsRangeValuePatternAvailablePropertyId,
        uia.UIA_IsScrollPatternAvailablePropertyId,
    ):
        cr.AddProperty(prop_id)
    cr.TreeScope = uia.TreeScope_Element
    return cr


@contextmanager
def com_sta() -> Iterator[Any]:
    """Yield a thread-cached COM STA IUIAutomation client (and CacheRequest builder)."""
    if not getattr(_THREAD_LOCAL, "com_initialized", False):
        try:
            comtypes.CoInitialize()
        except OSError:
            pass
        _THREAD_LOCAL.com_initialized = True

    uia = _get_uia_module()
    client = getattr(_THREAD_LOCAL, "uia_client", None)
    if client is None:
        client = comtypes.client.CreateObject(uia.CUIAutomation, interface=uia.IUIAutomation)
        _THREAD_LOCAL.uia_client = client
        _THREAD_LOCAL.cache_request = _build_cache_request(client, uia)

    try:
        yield client, uia
    except comtypes.COMError:
        _THREAD_LOCAL.uia_client = None
        _THREAD_LOCAL.cache_request = None
        raise


def _get_thread_cache_request(client: Any, uia: Any) -> Any:
    cr = getattr(_THREAD_LOCAL, "cache_request", None)
    if cr is None:
        cr = _build_cache_request(client, uia)
        _THREAD_LOCAL.cache_request = cr
    return cr


INTERACTIVE_TYPES = frozenset(
    {
        "Button",
        "Edit",
        "ComboBox",
        "CheckBox",
        "RadioButton",
        "TabItem",
        "MenuItem",
        "ListItem",
        "TreeItem",
        "Hyperlink",
        "Slider",
        "SplitButton",
        "Spinner",
        "Document",
    }
)

DYNAMIC_INTERACTIVE_CANDIDATES = frozenset(
    {"Custom", "Group", "Pane", "ToolBar", "Menu", "MenuBar", "DataItem", "List", "Tree", "Text", "Image"}
)

INFORMATIVE_TYPES = frozenset({"Text", "HeaderItem", "DataItem", "Image", "StatusBar"})

POPUP_CLASSES = frozenset(
    {"#32768", "Popup", "Xaml_WindowedPopupClass", "Chrome_WidgetWin_2", "MozillaDropShadowWindowClass"}
)


class RefStore:
    """Thread-safe ring cache storing recent UI snapshots mapped by ref ID."""

    def __init__(self, max_snapshots: int = 8) -> None:
        self._max_snapshots = max(1, max_snapshots)
        self._lock = threading.Lock()
        self._snapshots: OrderedDict[str, RefSnapshot] = OrderedDict()

    def save(self, snapshot: RefSnapshot) -> None:
        """Store snapshot and evict oldest beyond capacity."""
        with self._lock:
            self._snapshots[snapshot.snapshot_id] = snapshot
            self._snapshots.move_to_end(snapshot.snapshot_id)
            while len(self._snapshots) > self._max_snapshots:
                self._snapshots.popitem(last=False)

    def get_snapshot(self, snapshot_id: str | None = None) -> RefSnapshot | None:
        """Retrieve a specific snapshot or the most recent snapshot."""
        with self._lock:
            if not self._snapshots:
                return None
            if snapshot_id:
                return self._snapshots.get(snapshot_id)
            latest_key = next(reversed(self._snapshots))
            return self._snapshots[latest_key]

    def get_previous_for_hwnd(self, hwnd: int, exclude_snapshot_id: str = "") -> RefSnapshot | None:
        """Return the most recent earlier snapshot belonging to `hwnd`."""
        with self._lock:
            for snap in reversed(self._snapshots.values()):
                if snap.snapshot_id != exclude_snapshot_id and snap.target_hwnd == hwnd:
                    return snap
            return None

    def resolve_ref(self, ref_id: int, snapshot_id: str | None = None) -> tuple[RefSnapshot, UIElementRef]:
        """Resolve an integer ref ID to its snapshot and element metadata."""
        snap = self.get_snapshot(snapshot_id)
        if snap is None:
            raise ValueError("No UI observation snapshot available. Call observe_ui first.")
        elem = snap.get(ref_id)
        if elem is None:
            raise ValueError(
                f"Element ref={ref_id} not found in snapshot {snap.snapshot_id}. "
                "Call observe_ui again to refresh element refs."
            )
        return snap, elem


GLOBAL_REF_STORE = RefStore()


def _cached_prop(el: Any, prop_id: int, default: Any = None) -> Any:
    """Read a cached UIA property safely, ignoring UIA ReservedNotSupportedValue."""
    try:
        val = el.GetCachedPropertyValueEx(prop_id, True)
    except Exception:
        return default
    if val is None:
        return default
    if isinstance(default, bool):
        return bool(val) if isinstance(val, (bool, int)) else default
    if isinstance(default, int):
        return int(val) if isinstance(val, (bool, int)) else default
    if isinstance(default, str):
        return str(val).strip() if isinstance(val, str) else default
    if isinstance(val, (str, int, float, bool, tuple, list)):
        return val
    return default


def _cached_rect(el: Any) -> Rect | None:
    try:
        r = el.CachedBoundingRectangle
        rect = Rect(int(r.left), int(r.top), int(r.right), int(r.bottom))
        return rect if rect.is_valid else None
    except Exception:
        return None


def _extract_cached_patterns(
    el: Any, uia: Any, is_password: bool
) -> tuple[list[str], list[str], str]:
    """Read pattern availability, live states, and preview value from CacheRequest."""
    patterns: list[str] = []
    states: list[str] = []
    value_preview = ""

    if _cached_prop(el, uia.UIA_IsInvokePatternAvailablePropertyId, False):
        patterns.append("invoke")

    if _cached_prop(el, uia.UIA_IsValuePatternAvailablePropertyId, False):
        patterns.append("value")
        if _cached_prop(el, uia.UIA_ValueIsReadOnlyPropertyId, False):
            states.append("readonly")
        if is_password:
            value_preview = "<password>"
        else:
            raw_val = _cached_prop(el, uia.UIA_ValueValuePropertyId, "")
            if raw_val:
                value_preview = raw_val[:80] + ("..." if len(raw_val) > 80 else "")

    if _cached_prop(el, uia.UIA_IsTogglePatternAvailablePropertyId, False):
        patterns.append("toggle")
        tstate = _cached_prop(el, uia.UIA_ToggleToggleStatePropertyId, -1)
        if tstate in (0, 1, 2):
            states.append({0: "unchecked", 1: "checked"}.get(int(tstate), "indeterminate"))

    if _cached_prop(el, uia.UIA_IsSelectionItemPatternAvailablePropertyId, False):
        patterns.append("select")
        if _cached_prop(el, uia.UIA_SelectionItemIsSelectedPropertyId, False):
            states.append("selected")

    if _cached_prop(el, uia.UIA_IsExpandCollapsePatternAvailablePropertyId, False):
        patterns.append("expand")
        estate = _cached_prop(el, uia.UIA_ExpandCollapseExpandCollapseStatePropertyId, -1)
        if estate == 0:
            states.append("collapsed")
        elif estate in (1, 2):
            states.append("expanded")

    if _cached_prop(el, uia.UIA_IsRangeValuePatternAvailablePropertyId, False):
        patterns.append("range")
        rval = _cached_prop(el, uia.UIA_RangeValueValuePropertyId, None)
        if isinstance(rval, (int, float)) and not value_preview:
            value_preview = f"{rval:g}"

    if _cached_prop(el, uia.UIA_IsScrollItemPatternAvailablePropertyId, False):
        patterns.append("scroll_item")
    if _cached_prop(el, uia.UIA_IsScrollPatternAvailablePropertyId, False):
        patterns.append("scroll")

    if _cached_prop(el, uia.UIA_HasKeyboardFocusPropertyId, False):
        states.append("focused")

    return patterns, states, value_preview


def _peek_child_text(el: Any, walker: Any, cr: Any, uia: Any) -> str:
    """Inspect direct child Text nodes when an interactive control has an empty Name."""
    try:
        child = walker.GetFirstChildElementBuildCache(el, cr)
        checked = 0
        while child and checked < 4:
            cname = _cached_prop(child, uia.UIA_NamePropertyId, "")
            if cname:
                return cname
            child = walker.GetNextSiblingElementBuildCache(child, cr)
            checked += 1
    except Exception:
        pass
    return ""


def _find_active_popup_hwnds(main_hwnd: int) -> list[int]:
    """Locate visible popup/context-menu windows owned by the target process."""
    try:
        main_info = get_window_info(main_hwnd)
        if main_info is None:
            return []
        main_pid = main_info.pid
        candidates = list_windows(include_minimized=False, include_untitled=True)
    except Exception:
        return []

    popups: list[int] = []
    for win in candidates:
        if win.hwnd == main_hwnd or not win.rect.is_valid:
            continue
        blocked, _ = is_protected_window(win.process_name, win.title)
        if blocked:
            continue
        if win.class_name == "#32768":
            popups.append(win.hwnd)
        elif win.pid == main_pid and (
            win.class_name in POPUP_CLASSES
            or (not win.title.strip() and win.rect.width < 1200 and win.rect.height < 900)
        ):
            popups.append(win.hwnd)
    return popups[:3]


def _walk_hwnd_uia(
    client: Any,
    uia: Any,
    cr: Any,
    type_map: dict[int, str],
    hwnd: int,
    clip_rect: Rect,
    max_elements: int,
    max_depth: int,
    needle: str,
    interactive_only: bool,
    allowed_control_types: set[str] | None,
    deadline: float,
    elements: dict[int, UIElementRef],
    seen_keys: set[tuple[str, str, str, int, int, int, int]],
    start_ref: int,
) -> int:
    try:
        root_el = client.ElementFromHandleBuildCache(hwnd, cr)
    except Exception:
        return start_ref

    walker = client.ControlViewWalker
    queue: deque[tuple[Any, int]] = deque([(root_el, 0)])
    ref_counter = start_ref
    visited = 0

    while queue and len(elements) < max_elements and time.monotonic() < deadline:
        el, depth = queue.popleft()
        visited += 1
        if visited > 2500:
            break

        is_offscreen = _cached_prop(el, uia.UIA_IsOffscreenPropertyId, False)
        ctype_id = _cached_prop(el, uia.UIA_ControlTypePropertyId, 0)
        ctype = type_map.get(ctype_id, f"Type({ctype_id})")
        rect = _cached_rect(el)
        name = _cached_prop(el, uia.UIA_NamePropertyId, "")
        auto_id = _cached_prop(el, uia.UIA_AutomationIdPropertyId, "")
        is_enabled = _cached_prop(el, uia.UIA_IsEnabledPropertyId, True)
        is_password = _cached_prop(el, uia.UIA_IsPasswordPropertyId, False)
        is_focusable = _cached_prop(el, uia.UIA_IsKeyboardFocusablePropertyId, False)
        patterns, states, val_preview = _extract_cached_patterns(el, uia, is_password=is_password)

        include_node = depth > 0 and not is_offscreen and rect is not None
        if include_node and clip_rect.is_valid and rect is not None:
            clipped = rect.intersect(clip_rect)
            if clipped is None:
                include_node = False
            else:
                rect = clipped

        if include_node:
            has_action_pattern = any(
                p in {"invoke", "toggle", "select", "value", "expand", "range"} for p in patterns
            )
            allowed_type = (
                ctype in INTERACTIVE_TYPES
                or (
                    ctype in DYNAMIC_INTERACTIVE_CANDIDATES
                    and (has_action_pattern or (is_focusable and bool(name)))
                )
                or (not interactive_only and ctype in INFORMATIVE_TYPES and bool(name))
            )
            if not allowed_type:
                include_node = False

        if include_node and allowed_control_types is not None:
            if ctype.lower() not in allowed_control_types:
                include_node = False

        if include_node and not name:
            help_txt = _cached_prop(el, uia.UIA_HelpTextPropertyId, "")
            if help_txt:
                name = help_txt
            elif ctype in {"Button", "MenuItem", "ListItem", "TabItem", "Custom"}:
                name = _peek_child_text(el, walker, cr, uia)

        if include_node and needle:
            hay = f"{name} {auto_id} {ctype}".lower()
            if needle not in hay:
                include_node = False

        if include_node and rect is not None:
            dedup_key = (ctype, name, auto_id, rect.left, rect.top, rect.right, rect.bottom)
            if dedup_key not in seen_keys:
                seen_keys.add(dedup_key)
                raw_rid = _cached_prop(el, uia.UIA_RuntimeIdPropertyId, ())
                rid = tuple(int(x) for x in raw_rid) if isinstance(raw_rid, (tuple, list)) else ()
                ref_counter += 1
                elements[ref_counter] = UIElementRef(
                    ref_id=ref_counter,
                    hwnd=hwnd,
                    control_type=ctype,
                    name=name,
                    automation_id=auto_id,
                    rect=rect,
                    is_enabled=is_enabled,
                    depth=depth,
                    patterns=patterns,
                    states=states,
                    value_preview=val_preview,
                    runtime_id=rid,
                )

        if depth < max_depth:
            try:
                child = walker.GetFirstChildElementBuildCache(el, cr)
                child_count = 0
                while child and child_count < 120:
                    queue.append((child, depth + 1))
                    child = walker.GetNextSiblingElementBuildCache(child, cr)
                    child_count += 1
            except Exception:
                pass

    return ref_counter


def inspect_window_uia(
    hwnd: int,
    window_title: str,
    window_rect: Rect,
    max_elements: int = 80,
    max_depth: int = 8,
    filter_text: str = "",
    interactive_only: bool = True,
    time_budget_seconds: float = 2.5,
    ref_store: RefStore | None = None,
    region: Rect | None = None,
    control_types: list[str] | None = None,
    include_popups: bool = True,
    save_to_store: bool = True,
) -> RefSnapshot:
    """Walk UIA tree using CacheRequest, extract interactive nodes & popups, and cache refs."""
    max_elements = max(1, min(int(max_elements), 250))
    max_depth = max(1, min(int(max_depth), 20))
    needle = filter_text.strip().lower()
    deadline = time.monotonic() + max(0.3, float(time_budget_seconds))
    store = ref_store or GLOBAL_REF_STORE
    allowed_ctypes = (
        {str(ct).strip().lower() for ct in control_types if str(ct).strip()}
        if control_types
        else None
    )

    elements: dict[int, UIElementRef] = {}
    seen_keys: set[tuple[str, str, str, int, int, int, int]] = set()
    ref_counter = 0

    with com_sta() as (client, uia):
        type_map = _get_control_type_map(uia)
        cr = _get_thread_cache_request(client, uia)

        if include_popups:
            for pop_hwnd in _find_active_popup_hwnds(hwnd):
                pop_info = get_window_info(pop_hwnd)
                pop_rect = pop_info.rect if pop_info is not None else Rect(0, 0, 0, 0)
                clip = region if region is not None else pop_rect
                ref_counter = _walk_hwnd_uia(
                    client,
                    uia,
                    cr,
                    type_map,
                    pop_hwnd,
                    clip,
                    max_elements,
                    max_depth,
                    needle,
                    interactive_only,
                    allowed_ctypes,
                    deadline,
                    elements,
                    seen_keys,
                    ref_counter,
                )

        main_clip = region if region is not None else window_rect
        _walk_hwnd_uia(
            client,
            uia,
            cr,
            type_map,
            hwnd,
            main_clip,
            max_elements,
            max_depth,
            needle,
            interactive_only,
            allowed_ctypes,
            deadline,
            elements,
            seen_keys,
            ref_counter,
        )

    snap = RefSnapshot(
        snapshot_id=uuid.uuid4().hex[:10],
        created_at=time.time(),
        target_hwnd=hwnd,
        window_title=window_title,
        capture_rect=region or window_rect,
        elements=elements,
    )
    if save_to_store:
        store.save(snap)
    return snap


def find_uia_element(
    hwnd: int,
    name: str | None = None,
    automation_id: str | None = None,
    control_type: str | None = None,
    match_index: int = 0,
    interactive_only: bool = False,
    time_budget_seconds: float = 1.2,
) -> UIElementRef | None:
    """Locate a live UIA element by selector without mutating GLOBAL_REF_STORE."""
    win_info = get_window_info(hwnd)
    win_rect = win_info.rect if win_info is not None else Rect(0, 0, 0, 0)
    win_title = win_info.title if win_info is not None else ""
    snap = inspect_window_uia(
        hwnd=hwnd,
        window_title=win_title,
        window_rect=win_rect,
        max_elements=180,
        max_depth=10,
        interactive_only=interactive_only,
        time_budget_seconds=time_budget_seconds,
        control_types=[control_type] if control_type else None,
        include_popups=True,
        save_to_store=False,
    )

    name_q = (name or "").strip().lower()
    aid_q = (automation_id or "").strip().lower()
    ctype_q = (control_type or "").strip().lower()

    exact_matches: list[UIElementRef] = []
    partial_matches: list[UIElementRef] = []
    for candidate in snap.elements.values():
        ok_aid = not aid_q or aid_q == candidate.automation_id.lower() or aid_q in candidate.automation_id.lower()
        ok_type = not ctype_q or ctype_q == candidate.control_type.lower()
        if not (ok_aid and ok_type):
            continue
        if not name_q:
            exact_matches.append(candidate)
            continue
        cand_name = candidate.name.strip().lower()
        if cand_name == name_q:
            exact_matches.append(candidate)
        elif name_q in cand_name:
            partial_matches.append(candidate)

    matches = exact_matches if exact_matches else partial_matches
    if not matches:
        return None
    if match_index < 0 or match_index >= len(matches):
        return None
    return matches[match_index]


def _locate_live_element(client: Any, uia: Any, elem: UIElementRef) -> Any | None:
    """Re-acquire live UIA element via RuntimeId FindFirst, BFS, or point hit-test."""
    try:
        root_el = client.ElementFromHandle(elem.hwnd)
    except Exception:
        root_el = None

    if root_el is not None and elem.runtime_id:
        try:
            cond = client.CreatePropertyCondition(uia.UIA_RuntimeIdPropertyId, list(elem.runtime_id))
            found = root_el.FindFirst(uia.TreeScope_Descendants, cond)
            if found is not None:
                return found
        except Exception:
            pass

        walker = client.ControlViewWalker
        queue: deque[tuple[Any, int]] = deque([(root_el, 0)])
        steps = 0
        while queue and steps < 1500:
            node, depth = queue.popleft()
            steps += 1
            try:
                rid = tuple(int(x) for x in node.GetRuntimeId())
                if rid == elem.runtime_id:
                    return node
            except Exception:
                pass
            if depth < 12:
                try:
                    child = walker.GetFirstChildElement(node)
                    while child:
                        queue.append((child, depth + 1))
                        child = walker.GetNextSiblingElement(child)
                except Exception:
                    pass

    cx, cy = elem.center
    try:
        from ctypes import wintypes

        return client.ElementFromPoint(wintypes.POINT(cx, cy))
    except Exception:
        return None


def perform_uia_action(
    elem: UIElementRef,
    action: str,
    text: str = "",
    state: str = "toggle",
    value: float | None = None,
    direction: str | None = None,
    amount: str = "large",
) -> dict[str, Any]:
    """Execute a native UI Automation pattern action on an indexed element."""
    act = action.strip().lower()
    with com_sta() as (client, uia):
        live = _locate_live_element(client, uia, elem)
        if live is None:
            raise RuntimeError(f"Could not re-acquire UIA element ref={elem.ref_id} ({elem.name!r}).")

        if act == "uia_focus":
            live.SetFocus()
            return {"ref": elem.ref_id, "uia_action": "focus", "name": elem.name}

        if act == "uia_scroll":
            if direction:
                ptr = live.GetCurrentPattern(uia.UIA_ScrollPatternId)
                if not ptr:
                    raise RuntimeError(f"Element ref={elem.ref_id} does not support ScrollPattern.")
                sp = ptr.QueryInterface(uia.IUIAutomationScrollPattern)
                dir_q = direction.strip().lower()
                amt_q = amount.strip().lower()
                small = amt_q == "small"
                no_amt = getattr(uia, "ScrollAmount_NoAmount", 2)
                dec = getattr(uia, "ScrollAmount_SmallDecrement" if small else "ScrollAmount_LargeDecrement", 1 if small else 0)
                inc = getattr(uia, "ScrollAmount_SmallIncrement" if small else "ScrollAmount_LargeIncrement", 4 if small else 3)
                h_amt, v_amt = {
                    "up": (no_amt, dec),
                    "down": (no_amt, inc),
                    "left": (dec, no_amt),
                    "right": (inc, no_amt),
                }.get(dir_q, (None, None))
                if h_amt is None:
                    raise ValueError("uia_scroll direction must be 'up', 'down', 'left', or 'right'.")
                sp.Scroll(h_amt, v_amt)
                return {
                    "ref": elem.ref_id,
                    "uia_action": "scroll",
                    "direction": dir_q,
                    "amount": amt_q,
                    "name": elem.name,
                }

            ptr = live.GetCurrentPattern(uia.UIA_ScrollItemPatternId)
            if not ptr:
                raise RuntimeError(f"Element ref={elem.ref_id} does not support ScrollItemPattern.")
            ptr.QueryInterface(uia.IUIAutomationScrollItemPattern).ScrollIntoView()
            return {"ref": elem.ref_id, "uia_action": "scroll_into_view", "name": elem.name}

        if act == "uia_set_value":
            if value is None:
                raise ValueError("uia_set_value requires numeric 'value'.")
            ptr = live.GetCurrentPattern(uia.UIA_RangeValuePatternId)
            if not ptr:
                raise RuntimeError(f"Element ref={elem.ref_id} does not support RangeValuePattern.")
            rp = ptr.QueryInterface(uia.IUIAutomationRangeValuePattern)
            if rp.CurrentIsReadOnly:
                raise RuntimeError(f"Element ref={elem.ref_id} is read-only.")
            min_v = float(rp.CurrentMinimum)
            max_v = float(rp.CurrentMaximum)
            clamped = max(min_v, min(max_v, float(value)))
            rp.SetValue(clamped)
            return {
                "ref": elem.ref_id,
                "uia_action": "set_range_value",
                "value": clamped,
                "name": elem.name,
            }

        if act == "uia_toggle":
            ptr = live.GetCurrentPattern(uia.UIA_TogglePatternId)
            if not ptr:
                raise RuntimeError(f"Element ref={elem.ref_id} does not support TogglePattern.")
            tp = ptr.QueryInterface(uia.IUIAutomationTogglePattern)
            desired = state.strip().lower()
            if desired not in {"toggle", "on", "off"}:
                raise ValueError("uia_toggle state must be 'toggle', 'on', or 'off'.")
            cur_val = int(tp.CurrentToggleState)
            toggled = False
            if desired == "toggle" or (desired == "on" and cur_val != 1) or (desired == "off" and cur_val != 0):
                tp.Toggle()
                toggled = True
            new_val = int(tp.CurrentToggleState)
            return {
                "ref": elem.ref_id,
                "uia_action": "toggle",
                "name": elem.name,
                "changed": toggled,
                "state": {0: "unchecked", 1: "checked"}.get(new_val, "indeterminate"),
            }

        if act in {"uia_expand", "uia_collapse"}:
            ptr = live.GetCurrentPattern(uia.UIA_ExpandCollapsePatternId)
            if not ptr:
                raise RuntimeError(f"Element ref={elem.ref_id} does not support ExpandCollapsePattern.")
            ec = ptr.QueryInterface(uia.IUIAutomationExpandCollapsePattern)
            if act == "uia_expand":
                ec.Expand()
                return {"ref": elem.ref_id, "uia_action": "expand", "name": elem.name}
            ec.Collapse()
            return {"ref": elem.ref_id, "uia_action": "collapse", "name": elem.name}

        if act == "uia_invoke":
            try:
                ptr = live.GetCurrentPattern(uia.UIA_InvokePatternId)
                if ptr:
                    ptr.QueryInterface(uia.IUIAutomationInvokePattern).Invoke()
                    return {"ref": elem.ref_id, "uia_action": "invoke", "name": elem.name}
            except Exception:
                pass
            try:
                ptr = live.GetCurrentPattern(uia.UIA_TogglePatternId)
                if ptr:
                    ptr.QueryInterface(uia.IUIAutomationTogglePattern).Toggle()
                    return {"ref": elem.ref_id, "uia_action": "toggle", "name": elem.name}
            except Exception:
                pass
            try:
                ptr = live.GetCurrentPattern(uia.UIA_SelectionItemPatternId)
                if ptr:
                    ptr.QueryInterface(uia.IUIAutomationSelectionItemPattern).Select()
                    return {"ref": elem.ref_id, "uia_action": "select", "name": elem.name}
            except Exception:
                pass
            try:
                ptr = live.GetCurrentPattern(uia.UIA_ExpandCollapsePatternId)
                if ptr:
                    ec = ptr.QueryInterface(uia.IUIAutomationExpandCollapsePattern)
                    ec.Expand()
                    return {"ref": elem.ref_id, "uia_action": "expand", "name": elem.name}
            except Exception:
                pass
            raise RuntimeError(
                f"Element ref={elem.ref_id} ({elem.control_type} {elem.name!r}) does not expose an invokable pattern; use click(ref={elem.ref_id})."
            )

        if act == "uia_select":
            ptr = live.GetCurrentPattern(uia.UIA_SelectionItemPatternId)
            if not ptr:
                raise RuntimeError(f"Element ref={elem.ref_id} does not support SelectionItemPattern.")
            ptr.QueryInterface(uia.IUIAutomationSelectionItemPattern).Select()
            return {"ref": elem.ref_id, "uia_action": "select", "name": elem.name}

        if act == "uia_set_text":
            ptr = live.GetCurrentPattern(uia.UIA_ValuePatternId)
            if not ptr:
                raise RuntimeError(f"Element ref={elem.ref_id} does not support ValuePattern; use type_text.")
            vp = ptr.QueryInterface(uia.IUIAutomationValuePattern)
            if vp.CurrentIsReadOnly:
                raise RuntimeError(f"Element ref={elem.ref_id} is read-only.")
            vp.SetValue(text)
            return {"ref": elem.ref_id, "uia_action": "set_value", "name": elem.name}

        raise ValueError(f"Unsupported UIA action {action!r}.")


def _element_matches_state(candidate: UIElementRef, element_state: str) -> bool:
    st = element_state.strip().lower()
    if not st:
        return True
    if st == "enabled":
        return candidate.is_enabled
    if st == "disabled":
        return not candidate.is_enabled
    return st in candidate.states


def wait_for_ui_condition(
    title_contains: str | None = None,
    process_name: str | None = None,
    element_name: str | None = None,
    automation_id: str | None = None,
    control_type: str | None = None,
    element_state: str | None = None,
    ocr_text: str | None = None,
    language: str = "en-US",
    full_screen: bool = False,
    hwnd: int | None = None,
    state: str = "present",
    visual_stable_ms: int | None = None,
    visual_change: bool = False,
    timeout_seconds: float = 5.0,
    poll_interval: float = 0.15,
) -> dict[str, Any]:
    """Wait until a window, UIA element/state, OCR text, or visual state is satisfied."""
    target_state = state.strip().lower()
    if target_state not in {"present", "absent"}:
        raise ValueError("state must be 'present' or 'absent'.")
    timeout_seconds = max(0.1, min(float(timeout_seconds), 30.0))
    deadline = time.monotonic() + timeout_seconds

    need_ocr = bool((ocr_text or "").strip())
    need_element = any([element_name, automation_id, control_type, element_state])
    need_visual_stable = visual_stable_ms is not None and int(visual_stable_ms) > 0

    last_ocr_sig: int | None = None
    last_ocr_match: dict[str, Any] | None = None

    initial_visual_sig: int | None = None
    stable_since: float | None = None
    last_stable_sig: int | None = None

    while True:
        win_found = None
        if not ((need_ocr or need_visual_stable or visual_change) and full_screen and hwnd is None and not title_contains and not process_name):
            try:
                win_found = resolve_window(
                    hwnd=hwnd,
                    title_contains=title_contains,
                    process_name=process_name,
                )
            except Exception:
                win_found = None

        matched = False
        matched_detail: dict[str, Any] = {}

        if need_visual_stable or visual_change:
            cap_rect = win_found.rect if (win_found is not None and not full_screen) else get_virtual_screen_rect()
            cap_hwnd = win_found.hwnd if (win_found is not None and not full_screen) else None
            if full_screen or win_found is not None:
                prefer_dc = win_found is not None and not win_found.is_foreground
                try:
                    img, _ = capture_rect(rect=cap_rect, hwnd=cap_hwnd, prefer_window_dc=prefer_dc)
                    sig = compute_frame_signature(img)
                    now = time.monotonic()
                    if visual_change:
                        if initial_visual_sig is None:
                            initial_visual_sig = sig
                        elif sig != initial_visual_sig:
                            matched = True
                            matched_detail["visual_changed"] = True
                    else:
                        req_ms = max(100, int(visual_stable_ms or 500))
                        if last_stable_sig is None or sig != last_stable_sig:
                            last_stable_sig = sig
                            stable_since = now
                        elif stable_since is not None and (now - stable_since) * 1000.0 >= req_ms:
                            matched = True
                            matched_detail["visual_stable_ms"] = req_ms
                except Exception:
                    pass
        elif need_ocr:
            ocr_match = None
            cap_rect = win_found.rect if (win_found is not None and not full_screen) else get_virtual_screen_rect()
            cap_hwnd = win_found.hwnd if (win_found is not None and not full_screen) else None
            if full_screen or win_found is not None:
                prefer_dc = win_found is not None and not win_found.is_foreground
                try:
                    img, actual_rect = capture_rect(rect=cap_rect, hwnd=cap_hwnd, prefer_window_dc=prefer_dc)
                    sig = compute_frame_signature(img)
                    if last_ocr_sig is not None and sig == last_ocr_sig:
                        ocr_match = last_ocr_match
                    else:
                        res = run_ocr_on_image(img, origin=actual_rect, language=language, search_text=ocr_text or "")
                        matches = res.get("matches", [])
                        ocr_match = matches[0] if matches else None
                        last_ocr_sig = sig
                        last_ocr_match = ocr_match
                except Exception:
                    ocr_match = None
            matched = (ocr_match is not None) if target_state == "present" else (ocr_match is None)
            if ocr_match is not None:
                matched_detail["ocr_match"] = ocr_match
        elif not need_element:
            matched = (win_found is not None) if target_state == "present" else (win_found is None)
            if win_found is not None:
                matched_detail["window"] = win_found.to_dict()
        else:
            elem_found = None
            if win_found is not None:
                candidate = find_uia_element(
                    hwnd=win_found.hwnd,
                    name=element_name,
                    automation_id=automation_id,
                    control_type=control_type,
                    interactive_only=False,
                    time_budget_seconds=1.0,
                )
                if candidate is not None and (not element_state or _element_matches_state(candidate, element_state)):
                    elem_found = candidate
            matched = (elem_found is not None) if target_state == "present" else (elem_found is None)
            if elem_found is not None:
                matched_detail["element"] = elem_found.to_dict()

        if matched:
            return {"ok": True, "state": target_state, **matched_detail}

        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out after {timeout_seconds:.1f}s waiting for state={target_state!r} "
                f"(title={title_contains!r}, element_name={element_name!r}, ocr_text={ocr_text!r})."
            )
        time.sleep(poll_interval)

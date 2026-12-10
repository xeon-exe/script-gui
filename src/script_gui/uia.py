"""Windows UI Automation inspection, RefStore caching, pattern actions, and wait_for."""

from __future__ import annotations

from collections import OrderedDict, deque
from contextlib import contextmanager
import threading
import time
from typing import Any, Iterator
import uuid

import comtypes
import comtypes.client

from .capture import capture_rect
from .dpi import get_virtual_screen_rect, init_dpi_awareness
from .models import Rect, RefSnapshot, UIElementRef
from .ocr import run_ocr_on_image
from .windows_api import resolve_window

init_dpi_awareness()

_uia_mod_lock = threading.Lock()
_uia_mod: Any = None


def _get_uia_module() -> Any:
    global _uia_mod
    if _uia_mod is None:
        with _uia_mod_lock:
            if _uia_mod is None:
                comtypes.client.GetModule("UIAutomationCore.dll")
                from comtypes.gen import UIAutomationClient as mod

                _uia_mod = mod
    return _uia_mod


@contextmanager
def com_sta() -> Iterator[Any]:
    """Initialize COM on current worker thread safely and yield an IUIAutomation client."""
    initialized = False
    try:
        comtypes.CoInitialize()
        initialized = True
    except OSError:
        # Already initialized on this thread (including MTA RPC_E_CHANGED_MODE).
        initialized = False

    try:
        uia = _get_uia_module()
        client = comtypes.client.CreateObject(uia.CUIAutomation, interface=uia.IUIAutomation)
        yield client, uia
    finally:
        if initialized:
            try:
                comtypes.CoUninitialize()
            except OSError:
                pass


def _build_control_type_map(uia: Any) -> dict[int, str]:
    mapping: dict[int, str] = {}
    for attr in dir(uia):
        if attr.startswith("UIA_") and attr.endswith("ControlTypeId"):
            short = attr[4 : -len("ControlTypeId")]
            mapping[int(getattr(uia, attr))] = short
    return mapping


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

INFORMATIVE_TYPES = frozenset({"Text", "HeaderItem", "DataItem", "Image", "StatusBar"})


class RefStore:
    """Thread-safe ring cache storing recent UI snapshots mapped by ref ID."""

    def __init__(self, max_snapshots: int = 5) -> None:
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


def _safe_rect(el: Any) -> Rect | None:
    try:
        r = el.CurrentBoundingRectangle
        rect = Rect(int(r.left), int(r.top), int(r.right), int(r.bottom))
        return rect if rect.is_valid else None
    except Exception:
        return None


def _safe_str(fn: Any, default: str = "") -> str:
    try:
        val = fn()
        return str(val).strip() if val is not None else default
    except Exception:
        return default


def _inspect_patterns(el: Any, uia: Any, is_password: bool) -> tuple[list[str], list[str], str]:
    patterns: list[str] = []
    states: list[str] = []
    value_preview = ""
    pattern_checks = [
        ("invoke", uia.UIA_InvokePatternId),
        ("value", uia.UIA_ValuePatternId),
        ("toggle", uia.UIA_TogglePatternId),
        ("select", uia.UIA_SelectionItemPatternId),
        ("expand", uia.UIA_ExpandCollapsePatternId),
        ("scroll_item", uia.UIA_ScrollItemPatternId),
    ]
    for pname, pid in pattern_checks:
        try:
            ptr = el.GetCurrentPattern(pid)
            if not ptr:
                continue
            patterns.append(pname)
            if pname == "value":
                vp = ptr.QueryInterface(uia.IUIAutomationValuePattern)
                if getattr(vp, "CurrentIsReadOnly", False):
                    states.append("readonly")
                if is_password:
                    value_preview = "<password>"
                else:
                    raw_val = vp.CurrentValue or ""
                    value_preview = raw_val[:80] + ("..." if len(raw_val) > 80 else "")
            elif pname == "toggle":
                tp = ptr.QueryInterface(uia.IUIAutomationTogglePattern)
                tstate = int(tp.CurrentToggleState)
                states.append({0: "unchecked", 1: "checked"}.get(tstate, "indeterminate"))
            elif pname == "select":
                sp = ptr.QueryInterface(uia.IUIAutomationSelectionItemPattern)
                if bool(sp.CurrentIsSelected):
                    states.append("selected")
            elif pname == "expand":
                ep = ptr.QueryInterface(uia.IUIAutomationExpandCollapsePattern)
                estate = int(ep.CurrentExpandCollapseState)
                if estate == 0:
                    states.append("collapsed")
                elif estate in (1, 2):
                    states.append("expanded")
        except Exception:
            continue

    try:
        if bool(el.CurrentHasKeyboardFocus):
            states.append("focused")
    except Exception:
        pass
    return patterns, states, value_preview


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
) -> RefSnapshot:
    """Walk UIA tree of `hwnd`, extract interactive/informative nodes, and cache refs."""
    max_elements = max(1, min(int(max_elements), 250))
    max_depth = max(1, min(int(max_depth), 20))
    needle = filter_text.strip().lower()
    deadline = time.monotonic() + max(0.3, float(time_budget_seconds))
    store = ref_store or GLOBAL_REF_STORE

    elements: dict[int, UIElementRef] = {}

    with com_sta() as (client, uia):
        type_map = _build_control_type_map(uia)
        root_el = client.ElementFromHandle(hwnd)
        walker = client.ControlViewWalker

        queue: deque[tuple[Any, int]] = deque([(root_el, 0)])
        ref_counter = 0
        visited = 0

        while queue and len(elements) < max_elements and time.monotonic() < deadline:
            el, depth = queue.popleft()
            visited += 1
            if visited > 2500:
                break

            try:
                is_offscreen = bool(el.CurrentIsOffscreen)
            except Exception:
                is_offscreen = False

            ctype_id = 0
            try:
                ctype_id = int(el.CurrentControlType)
            except Exception:
                pass
            ctype = type_map.get(ctype_id, f"Type({ctype_id})")
            rect = _safe_rect(el)
            name = _safe_str(lambda: el.CurrentName)
            auto_id = _safe_str(lambda: el.CurrentAutomationId)

            try:
                is_enabled = bool(el.CurrentIsEnabled)
            except Exception:
                is_enabled = True

            try:
                is_password = bool(el.CurrentIsPassword)
            except Exception:
                is_password = False

            include_node = depth > 0 and not is_offscreen and rect is not None
            if include_node and window_rect.is_valid:
                clipped = rect.intersect(window_rect)
                if clipped is None:
                    include_node = False
                else:
                    rect = clipped

            if include_node:
                allowed_type = (
                    ctype in INTERACTIVE_TYPES
                    or (not interactive_only and ctype in INFORMATIVE_TYPES and bool(name))
                )
                if not allowed_type:
                    include_node = False

            if include_node and needle:
                hay = f"{name} {auto_id} {ctype}".lower()
                if needle not in hay:
                    include_node = False

            if include_node and rect is not None:
                patterns, states, val_preview = _inspect_patterns(el, uia, is_password=is_password)
                try:
                    rid = tuple(int(x) for x in el.GetRuntimeId())
                except Exception:
                    rid = ()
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
                    child = walker.GetFirstChildElement(el)
                    child_count = 0
                    while child and child_count < 120:
                        queue.append((child, depth + 1))
                        child = walker.GetNextSiblingElement(child)
                        child_count += 1
                except Exception:
                    pass

    snap = RefSnapshot(
        snapshot_id=uuid.uuid4().hex[:10],
        created_at=time.time(),
        target_hwnd=hwnd,
        window_title=window_title,
        capture_rect=window_rect,
        elements=elements,
    )
    store.save(snap)
    return snap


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

    # Fallback: hit-test center point if element moved slightly or runtime_id changed.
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
            ptr = live.GetCurrentPattern(uia.UIA_ScrollItemPatternId)
            if not ptr:
                raise RuntimeError(f"Element ref={elem.ref_id} does not support ScrollItemPattern.")
            ptr.QueryInterface(uia.IUIAutomationScrollItemPattern).ScrollIntoView()
            return {"ref": elem.ref_id, "uia_action": "scroll_into_view", "name": elem.name}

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


def wait_for_ui_condition(
    title_contains: str | None = None,
    process_name: str | None = None,
    element_name: str | None = None,
    automation_id: str | None = None,
    control_type: str | None = None,
    ocr_text: str | None = None,
    language: str = "en-US",
    full_screen: bool = False,
    hwnd: int | None = None,
    state: str = "present",
    timeout_seconds: float = 5.0,
    poll_interval: float = 0.15,
) -> dict[str, Any]:
    """Wait until a window, UIA element, or OCR text enters `present` or `absent` state."""
    target_state = state.strip().lower()
    if target_state not in {"present", "absent"}:
        raise ValueError("state must be 'present' or 'absent'.")
    timeout_seconds = max(0.1, min(float(timeout_seconds), 30.0))
    deadline = time.monotonic() + timeout_seconds

    need_ocr = bool((ocr_text or "").strip())
    need_element = any([element_name, automation_id, control_type])
    el_name_q = (element_name or "").strip().lower()
    el_aid_q = (automation_id or "").strip().lower()
    el_type_q = (control_type or "").strip().lower()

    while True:
        win_found = None
        if not (need_ocr and full_screen and hwnd is None and not title_contains and not process_name):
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

        if need_ocr:
            ocr_match = None
            cap_rect = win_found.rect if (win_found is not None and not full_screen) else get_virtual_screen_rect()
            cap_hwnd = win_found.hwnd if (win_found is not None and not full_screen) else None
            if full_screen or win_found is not None:
                prefer_dc = win_found is not None and not win_found.is_foreground
                try:
                    img, actual_rect = capture_rect(rect=cap_rect, hwnd=cap_hwnd, prefer_window_dc=prefer_dc)
                    res = run_ocr_on_image(img, origin=actual_rect, language=language, search_text=ocr_text or "")
                    matches = res.get("matches", [])
                    if matches:
                        ocr_match = matches[0]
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
                snap = inspect_window_uia(
                    hwnd=win_found.hwnd,
                    window_title=win_found.title,
                    window_rect=win_found.rect,
                    max_elements=150,
                    max_depth=8,
                    interactive_only=False,
                    time_budget_seconds=1.0,
                )
                for candidate in snap.elements.values():
                    ok_name = not el_name_q or el_name_q in candidate.name.lower()
                    ok_aid = not el_aid_q or el_aid_q in candidate.automation_id.lower()
                    ok_type = not el_type_q or el_type_q == candidate.control_type.lower()
                    if ok_name and ok_aid and ok_type:
                        elem_found = candidate
                        break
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

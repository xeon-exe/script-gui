"""Core typed models for Script GUI MCP server."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(slots=True, frozen=True)
class Rect:
    """Screen rectangle in physical DPI-aware coordinates."""

    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        """Return rectangle width in pixels."""
        return max(0, self.right - self.left)

    @property
    def height(self) -> int:
        """Return rectangle height in pixels."""
        return max(0, self.bottom - self.top)

    @property
    def center(self) -> tuple[int, int]:
        """Return integer (x, y) center coordinate."""
        return (self.left + self.width // 2, self.top + self.height // 2)

    @property
    def is_valid(self) -> bool:
        """Return True when rectangle has positive area."""
        return self.width > 0 and self.height > 0

    def contains(self, x: int, y: int) -> bool:
        """Return True if point (x, y) falls inside this rectangle."""
        return self.left <= x < self.right and self.top <= y < self.bottom

    def clamp_to(self, bounds: Rect) -> Rect:
        """Clamp this rectangle so it stays within bounds."""
        return Rect(
            left=max(self.left, bounds.left),
            top=max(self.top, bounds.top),
            right=min(self.right, bounds.right),
            bottom=min(self.bottom, bounds.bottom),
        )

    def intersect(self, other: Rect) -> Rect | None:
        """Return intersection rectangle with other, or None if disjoint."""
        inter = self.clamp_to(other)
        return inter if inter.is_valid else None

    def to_dict(self) -> dict[str, int]:
        """Serialize rectangle dimensions and bounds."""
        return {
            "left": self.left,
            "top": self.top,
            "right": self.right,
            "bottom": self.bottom,
            "width": self.width,
            "height": self.height,
        }


@dataclass(slots=True)
class WindowInfo:
    """Metadata describing a top-level Windows window."""

    hwnd: int
    pid: int
    process_name: str
    title: str
    class_name: str
    rect: Rect
    is_visible: bool
    is_minimized: bool
    is_maximized: bool
    is_foreground: bool

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable summary dict."""
        return {
            "hwnd": self.hwnd,
            "pid": self.pid,
            "process_name": self.process_name,
            "title": self.title,
            "class_name": self.class_name,
            "rect": self.rect.to_dict(),
            "is_visible": self.is_visible,
            "is_minimized": self.is_minimized,
            "is_maximized": self.is_maximized,
            "is_foreground": self.is_foreground,
        }

    def to_compact_line(self) -> str:
        """Return a token-compact 1-line summary of this window."""
        flags: list[str] = []
        if self.is_foreground:
            flags.append("fg")
        if self.is_minimized:
            flags.append("min")
        elif self.is_maximized:
            flags.append("max")
        state = ",".join(flags) if flags else "vis"
        clean_title = " ".join(self.title.split())
        if len(clean_title) > 70:
            clean_title = clean_title[:67] + "..."
        return (
            f"hwnd={self.hwnd} | {self.process_name or '?'} | {state} | "
            f"[{self.rect.left},{self.rect.top},{self.rect.right},{self.rect.bottom}] | {clean_title!r}"
        )


@dataclass(slots=True)
class UIElementRef:
    """Interactive or informative UI Automation element indexed by a ref ID."""

    ref_id: int
    hwnd: int
    control_type: str
    name: str
    automation_id: str
    rect: Rect
    is_enabled: bool
    depth: int
    patterns: list[str] = field(default_factory=list)
    states: list[str] = field(default_factory=list)
    value_preview: str = ""
    runtime_id: tuple[int, ...] = ()

    @property
    def center(self) -> tuple[int, int]:
        """Return center point of the element bounding box."""
        return self.rect.center

    def to_dict(self) -> dict[str, Any]:
        """Serialize element attributes for LLM consumption."""
        data: dict[str, Any] = {
            "ref": self.ref_id,
            "type": self.control_type,
            "name": self.name,
            "rect": [self.rect.left, self.rect.top, self.rect.right, self.rect.bottom],
            "center": list(self.center),
            "enabled": self.is_enabled,
        }
        if self.automation_id:
            data["automation_id"] = self.automation_id
        if self.value_preview:
            data["value"] = self.value_preview
        if self.patterns:
            data["patterns"] = self.patterns
        if self.states:
            data["states"] = self.states
        return data

    def to_compact_line(self) -> str:
        """Serialize element to a concise 1-line summary for low-latency LLM parsing."""
        cx, cy = self.center
        clean_name = " ".join(self.name.split())
        if len(clean_name) > 55:
            clean_name = clean_name[:52] + "..."
        parts = [f"[{self.ref_id}]", self.control_type]
        if clean_name:
            parts.append(f"'{clean_name}'")
        parts.append(f"@({cx},{cy})")
        if self.patterns:
            parts.append(f"[{','.join(self.patterns)}]")
        if self.automation_id:
            parts.append(f"id={self.automation_id}")
        if self.value_preview:
            clean_val = " ".join(self.value_preview.split())
            if len(clean_val) > 40:
                clean_val = clean_val[:37] + "..."
            parts.append(f"val='{clean_val}'")
        for st in self.states:
            parts.append(f"({st})")
        if not self.is_enabled:
            parts.append("(disabled)")
        return " ".join(parts)


@dataclass(slots=True)
class RefSnapshot:
    """Cached UI observation snapshot mapping sequential ref IDs to elements."""

    snapshot_id: str
    created_at: float
    target_hwnd: int
    window_title: str
    capture_rect: Rect
    elements: dict[int, UIElementRef] = field(default_factory=dict)

    def get(self, ref_id: int) -> UIElementRef | None:
        """Return element reference by ID if present."""
        return self.elements.get(ref_id)

    def to_summary(self) -> dict[str, Any]:
        """Serialize snapshot header without overflowing payload."""
        return {
            "snapshot_id": self.snapshot_id,
            "target_hwnd": self.target_hwnd,
            "window_title": self.window_title,
            "capture_rect": asdict(self.capture_rect),
            "element_count": len(self.elements),
        }

    def diff_against(self, previous: RefSnapshot | None) -> dict[str, list[str]]:
        """Compute concise added/removed/changed lines compared to an earlier snapshot."""
        if previous is None:
            return {"added": [], "removed": [], "changed": []}

        def _sig(el: UIElementRef) -> tuple[str, str, str, int]:
            return (el.control_type, el.name, el.automation_id, el.hwnd)

        prev_by_sig: dict[tuple[str, str, str, int], UIElementRef] = {}
        for el in previous.elements.values():
            prev_by_sig.setdefault(_sig(el), el)

        cur_by_sig: dict[tuple[str, str, str, int], UIElementRef] = {}
        added: list[str] = []
        changed: list[str] = []

        for el in self.elements.values():
            sig = _sig(el)
            cur_by_sig.setdefault(sig, el)
            old = prev_by_sig.get(sig)
            if old is None:
                added.append(el.to_compact_line())
            elif (
                old.states != el.states
                or old.value_preview != el.value_preview
                or old.is_enabled != el.is_enabled
            ):
                changed.append(el.to_compact_line())

        removed = [
            el.to_compact_line()
            for sig, el in prev_by_sig.items()
            if sig not in cur_by_sig
        ]
        return {"added": added[:25], "removed": removed[:25], "changed": changed[:25]}

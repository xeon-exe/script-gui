"""Tests for geometry models and DPI awareness."""

from script_gui.dpi import (
    get_dpi_awareness_mode,
    get_monitor_for_rect,
    get_monitors_info,
    get_virtual_screen_rect,
    init_dpi_awareness,
)
from script_gui.models import Rect, UIElementRef


def test_rect_geometry_operations() -> None:
    r = Rect(10, 20, 110, 120)
    assert r.width == 100
    assert r.height == 100
    assert r.center == (60, 70)
    assert r.is_valid
    assert r.contains(10, 20)
    assert not r.contains(110, 120)

    bounds = Rect(0, 0, 50, 80)
    clamped = r.clamp_to(bounds)
    assert clamped == Rect(10, 20, 50, 80)
    assert r.intersect(Rect(200, 200, 300, 300)) is None


def test_dpi_awareness_and_monitor_geometry() -> None:
    mode = init_dpi_awareness()
    assert mode in {"per_monitor_v2", "per_monitor_v1", "system_aware", "already_initialized"}

    vrect = get_virtual_screen_rect()
    assert vrect.is_valid
    assert vrect.width >= 800
    assert vrect.height >= 600

    monitors = get_monitors_info()
    assert len(monitors) >= 1
    assert any(m["primary"] for m in monitors)
    assert all(m["scale"] >= 1.0 for m in monitors)
    assert get_dpi_awareness_mode() != "uninitialized"

    matched_mon = get_monitor_for_rect(Rect(10, 10, 200, 200))
    assert "bounds" in matched_mon and "work_area" in matched_mon

    elem = UIElementRef(
        ref_id=7,
        hwnd=10,
        control_type="CheckBox",
        name="Dark Mode",
        automation_id="chkDark",
        rect=Rect(10, 20, 110, 60),
        is_enabled=True,
        depth=2,
        patterns=["toggle"],
        states=["checked", "focused"],
    )
    assert elem.to_dict()["states"] == ["checked", "focused"]
    assert "(checked) (focused)" in elem.to_compact_line()

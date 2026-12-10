"""Tests for self-protection guardrails, fail-safe checks, and action logger."""

from pathlib import Path

import pytest

from script_gui.guardrails import (
    ActionLogger,
    GuardrailsConfig,
    check_failsafe,
    is_protected_window,
)


def test_antigravity_self_protection() -> None:
    cfg = GuardrailsConfig(protect_antigravity=True)
    blocked, reason = is_protected_window("Antigravity.exe", "My Project - Antigravity", config=cfg)
    assert blocked is True
    assert "Antigravity" in reason

    blocked2, _ = is_protected_window("notepad.exe", "Untitled - Notepad", config=cfg)
    assert blocked2 is False

    # Unrelated folder/editor named Antigravity shouldn't be blocked when process is clearly Notepad.
    blocked3, _ = is_protected_window("notepad.exe", "antigravity-notes.txt - Notepad", config=cfg)
    assert blocked3 is False

    cfg_off = GuardrailsConfig(protect_antigravity=False)
    assert is_protected_window("Antigravity.exe", "Antigravity", config=cfg_off) == (False, "")


def test_failsafe_corner() -> None:
    cfg = GuardrailsConfig(failsafe_corner_px=4)
    with pytest.raises(RuntimeError, match="Fail-safe triggered"):
        check_failsafe(cursor_pos=(0, 0), config=cfg)
    with pytest.raises(RuntimeError, match="Fail-safe triggered"):
        check_failsafe(cursor_pos=(4, 4), config=cfg)

    # Normal point safely away from corner should pass.
    check_failsafe(cursor_pos=(400, 300), config=cfg)


def test_action_logger_tail(tmp_path: Path) -> None:
    log_file = tmp_path / "actions.jsonl"
    logger = ActionLogger(log_path=log_file)
    for i in range(5):
        logger.record("click", "ok", target={"ref": i})
    logger.record("hotkey", "error", target={"keys": "ctrl+s"}, detail="blocked")

    recent = logger.read_recent(limit=3)
    assert len(recent) == 3
    assert [e["action"] for e in recent] == ["click", "click", "hotkey"]

    errors = logger.read_recent(limit=10, status_filter="error")
    assert len(errors) == 1
    assert errors[0]["action"] == "hotkey"

    clicks = logger.read_recent(limit=2, action_filter="click")
    assert [e["target"]["ref"] for e in clicks] == [3, 4]

    cleared = logger.clear()
    assert cleared == 6
    assert logger.read_recent() == []

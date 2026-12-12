"""Shared pytest fixtures isolating audit logs and live desktop hooks in unit tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from script_gui import server
from script_gui.guardrails import ActionLogger


@pytest.fixture(autouse=True)
def _isolate_audit_log_and_hooks(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Prevent tests from writing into logs/actions.jsonl or mutating system cursor globally."""
    log_path = tmp_path / "test_actions.jsonl"
    monkeypatch.setenv("SCRIPT_GUI_LOG_PATH", str(log_path))
    monkeypatch.setattr(server, "_LOGGER", ActionLogger(log_path=log_path))
    # Prevent live SetSystemCursor / WH_MOUSE_LL during mocked tests unless explicitly tested.
    monkeypatch.setenv("SCRIPT_GUI_VISUAL_CURSOR", "0")
    monkeypatch.setenv("SCRIPT_GUI_USER_TAKEOVER", "0")

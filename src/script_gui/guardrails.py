"""Safety guardrails, self-window protection, fail-safe checks, and audit log."""

from __future__ import annotations

import json
import os
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .dpi import get_cursor_pos, get_virtual_screen_rect

MAX_BATCH_ACTIONS = 25
MAX_SLEEP_SECONDS = 10.0
DEFAULT_PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _default_log_path() -> Path:
    env_path = os.environ.get("SCRIPT_GUI_LOG_PATH", "").strip()
    if env_path:
        return Path(env_path)
    if (DEFAULT_PROJECT_ROOT / "pyproject.toml").is_file():
        return DEFAULT_PROJECT_ROOT / "logs" / "actions.jsonl"
    return Path.home() / ".script-gui" / "logs" / "actions.jsonl"


@dataclass(slots=True)
class GuardrailsConfig:
    """Configuration for safety checks and execution bounds."""

    protect_antigravity: bool = True
    protected_process_names: frozenset[str] = field(
        default_factory=lambda: frozenset({"antigravity", "antigravity.exe"})
    )
    failsafe_corner_px: int = 4
    max_batch_actions: int = MAX_BATCH_ACTIONS
    max_sleep_seconds: float = MAX_SLEEP_SECONDS
    log_path: Path = field(default_factory=_default_log_path)

    @classmethod
    def from_env(cls) -> GuardrailsConfig:
        """Build configuration honoring optional environment overrides."""
        allow_env = os.environ.get("SCRIPT_GUI_ALLOW_ANTIGRAVITY", "").strip().lower()
        protect = allow_env not in {"1", "true", "yes"}
        return cls(protect_antigravity=protect)


def is_protected_window(
    process_name: str,
    title: str = "",
    config: GuardrailsConfig | None = None,
) -> tuple[bool, str]:
    """Return (is_protected, reason) if target belongs to Antigravity itself."""
    cfg = config or GuardrailsConfig.from_env()
    if not cfg.protect_antigravity:
        return False, ""

    proc_lower = (process_name or "").strip().lower()
    if proc_lower in cfg.protected_process_names:
        return (
            True,
            f"Blocked targeting Antigravity process '{process_name}'. "
            "Pass allow_protected_windows=True only when explicitly intended.",
        )

    # Electron child hosts sometimes report generic process names if metadata fails;
    # avoid false-blocking non-Antigravity folders/terminals unless process matches.
    if not proc_lower and "antigravity" in (title or "").lower():
        return (
            True,
            f"Blocked targeting protected window '{title}'. "
            "Pass allow_protected_windows=True only when explicitly intended.",
        )

    return False, ""


def check_failsafe(
    cursor_pos: tuple[int, int] | None = None,
    config: GuardrailsConfig | None = None,
) -> None:
    """Abort if mouse cursor is parked in the top-left fail-safe corner."""
    cfg = config or GuardrailsConfig.from_env()
    if cfg.failsafe_corner_px <= 0:
        return

    x, y = cursor_pos if cursor_pos is not None else get_cursor_pos()
    vrect = get_virtual_screen_rect()
    in_primary_corner = 0 <= x <= cfg.failsafe_corner_px and 0 <= y <= cfg.failsafe_corner_px
    in_virtual_corner = (
        vrect.left <= x <= vrect.left + cfg.failsafe_corner_px
        and vrect.top <= y <= vrect.top + cfg.failsafe_corner_px
    )
    if in_primary_corner or in_virtual_corner:
        raise RuntimeError(
            f"Fail-safe triggered at cursor ({x}, {y}). Move cursor away from top-left corner to resume."
        )


class ActionLogger:
    """Thread-safe JSONL audit logger for desktop actions."""

    def __init__(self, log_path: Path | None = None) -> None:
        self._path = log_path or _default_log_path()
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        """Return path to the JSONL audit log file."""
        return self._path

    def record(
        self,
        action: str,
        status: str,
        target: dict[str, Any] | None = None,
        detail: str = "",
    ) -> None:
        """Append one structured audit event."""
        entry = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "action": action,
            "status": status,
            "target": target or {},
            "detail": detail,
        }
        line = json.dumps(entry, ensure_ascii=False)
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")

    def read_recent(
        self,
        limit: int = 20,
        action_filter: str = "",
        status_filter: str = "",
    ) -> list[dict[str, Any]]:
        """Read up to the last `limit` recorded events, optionally filtered."""
        limit = max(1, min(limit, 200))
        act_q = action_filter.strip().lower()
        st_q = status_filter.strip().lower()

        with self._lock:
            if not self._path.exists():
                return []
            if not act_q and not st_q:
                raw_lines: list[str] | deque[str] = deque(maxlen=limit)
                with self._path.open("r", encoding="utf-8") as fh:
                    for line in fh:
                        stripped = line.strip()
                        if stripped:
                            raw_lines.append(stripped)
            else:
                with self._path.open("r", encoding="utf-8") as fh:
                    raw_lines = [line.strip() for line in fh if line.strip()]

        events: list[dict[str, Any]] = []
        for raw in raw_lines:
            try:
                ev = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if act_q and act_q not in str(ev.get("action", "")).lower():
                continue
            if st_q and st_q != str(ev.get("status", "")).lower():
                continue
            events.append(ev)
        return events[-limit:]

    def clear(self) -> int:
        """Clear all recorded events from the audit log and return previous line count."""
        with self._lock:
            if not self._path.exists():
                return 0
            with self._path.open("r", encoding="utf-8") as fh:
                count = sum(1 for line in fh if line.strip())
            self._path.write_text("", encoding="utf-8")
            return count

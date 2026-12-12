"""Continuous agent control session keeping the blue cursor on across multi-turn tasks."""

from __future__ import annotations

import atexit
import threading
import time

from .cursor_indicator import (
    hold_agent_cursor,
    is_agent_cursor_held,
    is_visual_cursor_enabled,
    set_agent_cursor_paused,
)
from .user_takeover import GLOBAL_TAKEOVER_GUARD, is_user_takeover_enabled

DEFAULT_HOLD_TTL_SECONDS = 25.0


class _SessionControlCoordinator:
    """Manages continuous blue cursor hold, immediate pause reaction, and dead-man's TTL."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active = False
        self._ttl_seconds = DEFAULT_HOLD_TTL_SECONDS
        self._resume_idle_seconds = 5.0
        self._last_heartbeat = 0.0
        self._stop_event = threading.Event()
        self._watchdog: threading.Thread | None = None

    def _watchdog_loop(self) -> None:
        while not self._stop_event.is_set():
            GLOBAL_TAKEOVER_GUARD.wait_state_event(timeout=0.12)
            with self._lock:
                if not self._active:
                    break
                ttl = self._ttl_seconds
                idle_req = self._resume_idle_seconds
                hb = self._last_heartbeat

            paused, just_resumed = GLOBAL_TAKEOVER_GUARD.check_or_clear_idle_pause(
                resume_idle_seconds=idle_req
            )
            if paused:
                set_agent_cursor_paused(True)
                if time.monotonic() - hb > max(ttl, 90.0):
                    self.end()
                    break
                continue

            if just_resumed:
                set_agent_cursor_paused(False)
                with self._lock:
                    self._last_heartbeat = time.monotonic()
                continue

            if time.monotonic() - hb >= ttl:
                self.end()
                break

    def begin(self, ttl_seconds: float = DEFAULT_HOLD_TTL_SECONDS, resume_idle_seconds: float = 5.0) -> bool:
        """Start (or refresh) continuous blue cursor mode across turns."""
        if not is_visual_cursor_enabled():
            return False
        with self._lock:
            self._ttl_seconds = max(5.0, min(float(ttl_seconds), 120.0))
            self._resume_idle_seconds = max(0.2, float(resume_idle_seconds))
            self._last_heartbeat = time.monotonic()
            already_active = self._active
            self._active = True
            self._stop_event.clear()

        if not already_active:
            if is_user_takeover_enabled():
                GLOBAL_TAKEOVER_GUARD.hold_start()
            hold_agent_cursor(True)
            self._watchdog = threading.Thread(
                target=self._watchdog_loop, name="script-gui-cursor-watchdog", daemon=True
            )
            self._watchdog.start()
        return True

    def touch(self) -> None:
        """Refresh the dead-man's TTL heartbeat when any desktop tool runs."""
        with self._lock:
            if self._active:
                self._last_heartbeat = time.monotonic()

    def end(self) -> None:
        """Immediately stop continuous blue cursor mode and restore normal cursor."""
        with self._lock:
            was_active = self._active
            self._active = False
            self._stop_event.set()
            wd = self._watchdog
            self._watchdog = None

        if was_active:
            hold_agent_cursor(False)
            if is_user_takeover_enabled():
                GLOBAL_TAKEOVER_GUARD.hold_stop()
        elif is_agent_cursor_held():
            hold_agent_cursor(False)

        if wd is not None and wd.is_alive() and wd is not threading.current_thread():
            wd.join(timeout=0.5)

    @property
    def is_active(self) -> bool:
        with self._lock:
            return self._active


_SESSION = _SessionControlCoordinator()
atexit.register(_SESSION.end)


def begin_control_session(
    ttl_seconds: float = DEFAULT_HOLD_TTL_SECONDS,
    resume_idle_seconds: float = 5.0,
) -> bool:
    """Activate continuous blue agent cursor across turns until ended or TTL expires."""
    return _SESSION.begin(ttl_seconds=ttl_seconds, resume_idle_seconds=resume_idle_seconds)


def touch_control_session() -> None:
    """Refresh continuous blue cursor TTL if currently active."""
    _SESSION.touch()


def end_control_session() -> None:
    """End continuous blue agent cursor immediately and restore normal Windows cursors."""
    _SESSION.end()


def is_control_session_active() -> bool:
    """Return True if continuous blue cursor session is currently active."""
    return _SESSION.is_active

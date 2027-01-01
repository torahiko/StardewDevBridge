"""Archived compatibility shim for B2 probe imports (formal C1 executor lives in input_actions.py)."""

from __future__ import annotations

from dataclasses import dataclass, field

from .input_actions import (
    ALLOWED_VK_MAP as VK_MAP,
    ImeWindowState,
    PresendCheckResult,
    WindowsInputSafetyGuard,
    check_windows_presend,
    get_foreground_hwnd_and_pid,
    get_window_ime_state,
    get_window_under_cursor_pid,
    is_button_down_os,
    send_button_event,
    switch_focus_to_safe_target_window,
)


@dataclass
class PathSafetyTracker:
    """Stops further experiments on a (path, action) if a safety counterexample is confirmed."""

    stopped: dict[tuple[str, str], str] = field(default_factory=dict)

    def mark_unsafe(self, path: str, action: str, reason: str) -> None:
        self.stopped[(path, action)] = reason

    def is_allowed(self, path: str, action: str) -> bool:
        return (path, action) not in self.stopped

    def stop_reason(self, path: str, action: str) -> str | None:
        return self.stopped.get((path, action))


__all__ = [
    "ImeWindowState",
    "PathSafetyTracker",
    "PresendCheckResult",
    "VK_MAP",
    "WindowsInputSafetyGuard",
    "check_windows_presend",
    "get_foreground_hwnd_and_pid",
    "get_window_ime_state",
    "get_window_under_cursor_pid",
    "is_button_down_os",
    "send_button_event",
    "switch_focus_to_safe_target_window",
]

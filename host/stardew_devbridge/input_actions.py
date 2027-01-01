"""Formal C1 Windows foreground input executor (decision locked at Gate G).

Single execution path: Windows SendInput + SMAPI observation/verification.
No dual-backend framework, no silent fallback, no SMAPI synthetic injection.
"""

from __future__ import annotations

import ctypes
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from .client import BridgeClient
from .discovery import _windows_probe_process
from .protocol import DEFAULT_TIMEOUT_MS, BridgeProtocolError, BridgeRemoteError
from .release_evidence import ReleaseEvidence, evaluate_release_evidence
from .window_capture import find_game_window

# Strict allowlist of Win32 virtual keys for formal C1 press/click actions.
ALLOWED_VK_MAP: dict[str, int] = {
    "MouseLeft": 0x01,
    "Tab": 0x09,
    "Enter": 0x0D,
    "Escape": 0x1B,
    "Space": 0x20,
    "Left": 0x25,
    "Up": 0x26,
    "Right": 0x27,
    "Down": 0x28,
    "OemPlus": 0xBB,
    "OemMinus": 0xBD,
    **{chr(c): c for c in range(ord("A"), ord("Z") + 1)},
    **{f"D{d}": 0x30 + d for d in range(10)},
    **{f"F{n}": 0x6F + n for n in range(1, 13)},
}

# Backwards-compatible alias for any archival B2 scripts.
VK_MAP = ALLOWED_VK_MAP

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_SCANCODE = 0x0008
KEYEVENTF_EXTENDEDKEY = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_WHEEL = 0x0800
WHEEL_DELTA = 120
MAPVK_VK_TO_VSC = 0
EXTENDED_VKS = frozenset({0x25, 0x26, 0x27, 0x28})
WM_IME_CONTROL = 0x0283
IMC_GETCONVERSIONMODE = 0x0001
IMC_GETOPENSTATUS = 0x0005
SMTO_ABORTIFHUNG = 0x0002
IME_CMODE_NATIVE = 0x0001
IME_CMODE_KATAKANA = 0x0002
IME_CMODE_FULLSHAPE = 0x0008


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_uint32),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_uint16),
        ("wScan", ctypes.c_uint16),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_uint32), ("union", _INPUT_UNION)]


def _send_input_struct(inp: _INPUT) -> bool:
    if sys.platform != "win32":
        return False
    sent = ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))
    return int(sent) == 1


def send_button_event(button: str, down: bool) -> bool:
    """Send a single allowlisted key or MouseLeft edge via Win32 SendInput."""
    if button not in ALLOWED_VK_MAP:
        raise ValueError(f"Unsupported button: {button!r}")
    if button == "MouseLeft":
        inp = _INPUT()
        inp.type = INPUT_MOUSE
        inp.union.mi = _MOUSEINPUT(0, 0, 0, MOUSEEVENTF_LEFTDOWN if down else MOUSEEVENTF_LEFTUP, 0, 0)
        return _send_input_struct(inp)

    vk = ALLOWED_VK_MAP[button]
    scan = int(ctypes.windll.user32.MapVirtualKeyW(vk, MAPVK_VK_TO_VSC)) if sys.platform == "win32" else 0
    flags = KEYEVENTF_SCANCODE | (0 if down else KEYEVENTF_KEYUP)
    if vk in EXTENDED_VKS:
        flags |= KEYEVENTF_EXTENDEDKEY
    inp = _INPUT()
    inp.type = INPUT_KEYBOARD
    # Per Win32 SendInput docs, set wVk=0 when KEYEVENTF_SCANCODE is specified.
    inp.union.ki = _KEYBDINPUT(0, scan, flags, 0, 0)
    return _send_input_struct(inp)


def send_wheel_event(delta: int) -> bool:
    """Send a single standard Win32 mouse wheel detent (+/-120) via SendInput."""
    if delta not in (WHEEL_DELTA, -WHEEL_DELTA):
        raise ValueError(f"Unsupported wheel delta: {delta!r}; expected {WHEEL_DELTA} or {-WHEEL_DELTA}.")
    inp = _INPUT()
    inp.type = INPUT_MOUSE
    inp.union.mi = _MOUSEINPUT(0, 0, int(delta) & 0xFFFFFFFF, MOUSEEVENTF_WHEEL, 0, 0)
    return _send_input_struct(inp)


def is_button_down_os(button: str) -> bool:
    if sys.platform != "win32":
        return False
    vk = ALLOWED_VK_MAP.get(button)
    if vk is None:
        return False
    state = ctypes.windll.user32.GetAsyncKeyState(vk)
    return bool(state & 0x8000)


def get_foreground_hwnd_and_pid() -> tuple[int, int]:
    if sys.platform != "win32":
        return 0, 0
    user32 = ctypes.windll.user32
    hwnd = int(user32.GetForegroundWindow())
    pid = ctypes.c_ulong()
    if hwnd:
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return hwnd, int(pid.value)


def get_window_under_cursor_pid() -> int:
    if sys.platform != "win32":
        return 0
    user32 = ctypes.windll.user32

    class POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    pt = POINT()
    if not user32.GetCursorPos(ctypes.byref(pt)):
        return 0
    hwnd = user32.WindowFromPoint(pt)
    if not hwnd:
        return 0
    pid = ctypes.c_ulong()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def switch_focus_to_safe_target_window(target_hwnd: int) -> bool:
    """Switch focus ONLY to an explicitly approved external window (retained for test tooling)."""
    if sys.platform != "win32" or not target_hwnd:
        return False
    return bool(ctypes.windll.user32.SetForegroundWindow(int(target_hwnd)))


def _parse_iso_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except ValueError:
        return None


@dataclass(frozen=True)
class ImeWindowState:
    query_ok: bool
    hkl: int
    lang_id: int
    is_open: bool
    conv_mode: int
    blocks_keyboard: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "queryOk": self.query_ok,
            "hklHex": f"0x{self.hkl:X}",
            "langIdHex": f"0x{self.lang_id:X}",
            "isOpen": self.is_open,
            "convModeHex": f"0x{self.conv_mode:X}",
            "blocksKeyboard": self.blocks_keyboard,
        }


def get_window_ime_state(hwnd: int, timeout_ms: int = 100) -> ImeWindowState:
    """Read-only non-blocking IME state query for a target HWND (never mutates user IME settings)."""
    if sys.platform != "win32" or not hwnd:
        return ImeWindowState(False, 0, 0, False, 0, False)
    try:
        user32 = ctypes.windll.user32
        imm32 = ctypes.windll.imm32
        tid = int(user32.GetWindowThreadProcessId(int(hwnd), None))
        hkl = int(user32.GetKeyboardLayout(tid)) if tid else 0
        lang_id = hkl & 0xFFFF
        ime_hwnd = int(imm32.ImmGetDefaultIMEWnd(int(hwnd)))
        if not ime_hwnd:
            return ImeWindowState(False, hkl, lang_id, False, 0, False)

        res_open = ctypes.c_size_t(0)
        ok_open = bool(user32.SendMessageTimeoutW(
            ime_hwnd, WM_IME_CONTROL, IMC_GETOPENSTATUS, 0,
            SMTO_ABORTIFHUNG, int(timeout_ms), ctypes.byref(res_open),
        ))
        res_conv = ctypes.c_size_t(0)
        ok_conv = bool(user32.SendMessageTimeoutW(
            ime_hwnd, WM_IME_CONTROL, IMC_GETCONVERSIONMODE, 0,
            SMTO_ABORTIFHUNG, int(timeout_ms), ctypes.byref(res_conv),
        ))
        if not (ok_open and ok_conv):
            return ImeWindowState(False, hkl, lang_id, False, 0, False)

        is_open = bool(res_open.value != 0)
        conv_mode = int(res_conv.value)
        blocks = is_open and bool(conv_mode & (IME_CMODE_NATIVE | IME_CMODE_KATAKANA | IME_CMODE_FULLSHAPE))
        return ImeWindowState(True, hkl, lang_id, is_open, conv_mode, blocks)
    except Exception:
        return ImeWindowState(False, 0, 0, False, 0, False)


@dataclass(frozen=True)
class PresendCheckResult:
    allowed: bool
    reason: str


def check_windows_presend(
    expected_hwnd: int,
    expected_pid: int,
    button: str,
    require_cursor_over_game: bool = False,
    expected_start_time_utc: str | None = None,
    tolerance_sec: float = 2.0,
    fg_probe: Callable[[], tuple[int, int]] = get_foreground_hwnd_and_pid,
    cursor_pid_probe: Callable[[], int] = get_window_under_cursor_pid,
    os_down_probe: Callable[[str], bool] = is_button_down_os,
    process_probe: Callable[[int], tuple[bool, datetime | None]] = _windows_probe_process,
    ime_probe: Callable[[int], ImeWindowState] | None = get_window_ime_state,
) -> PresendCheckResult:
    fg_hwnd, fg_pid = fg_probe()
    if fg_hwnd != expected_hwnd or fg_pid != expected_pid:
        return PresendCheckResult(False, f"foreground_mismatch:hwnd={fg_hwnd:#x}:pid={fg_pid}")
    if expected_start_time_utc:
        alive, actual_start = process_probe(expected_pid)
        if not alive:
            return PresendCheckResult(False, "target_process_not_alive")
        expected_start = _parse_iso_utc(expected_start_time_utc)
        if expected_start is not None and actual_start is not None:
            if abs((actual_start - expected_start).total_seconds()) > tolerance_sec:
                return PresendCheckResult(False, "process_start_time_mismatch")
    if require_cursor_over_game:
        cur_pid = cursor_pid_probe()
        if cur_pid != expected_pid:
            return PresendCheckResult(False, f"cursor_over_wrong_window:pid={cur_pid}")
    if button == "MouseWheel":
        return PresendCheckResult(True, "ok")
    if os_down_probe(button):
        return PresendCheckResult(False, f"os_button_already_down:{button}")
    if button != "MouseLeft" and ime_probe is not None:
        ime = ime_probe(expected_hwnd)
        if ime.blocks_keyboard:
            return PresendCheckResult(
                False,
                f"ime_native_mode_active:open={ime.is_open}:conv=0x{ime.conv_mode:x}:hkl=0x{ime.hkl:x}",
            )
    return PresendCheckResult(True, "ok")


@dataclass(frozen=True)
class HostSendRecord:
    op_id: str
    action: str
    button: str
    direction: str  # "down" | "up" | "wheel_up" | "wheel_down"
    monotonic_ms: float
    ok: bool
    fg_hwnd: int
    fg_pid: int
    wheel_delta: int | None = None

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "opId": self.op_id,
            "action": self.action,
            "button": self.button,
            "direction": self.direction,
            "monotonicMs": round(self.monotonic_ms, 3),
            "ok": self.ok,
            "fgHwndHex": f"0x{self.fg_hwnd:X}",
            "fgPid": self.fg_pid,
        }
        if self.wheel_delta is not None:
            data["wheelDelta"] = self.wheel_delta
        return data


@dataclass
class HostSendRecorder:
    """Append-only Host-side SendInput audit log proving zero sends on rejected/duplicate requests."""

    records: list[HostSendRecord] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def count(self) -> int:
        with self._lock:
            return len(self.records)

    def append(self, rec: HostSendRecord) -> None:
        with self._lock:
            self.records.append(rec)

    def slice_from(self, start_index: int) -> list[dict[str, object]]:
        with self._lock:
            return [r.to_dict() for r in self.records[start_index:]]


@dataclass
class WindowsInputSafetyGuard:
    """Guarantees every acquired OS press is released in finally even on timeout/disconnect/exception."""

    sender: Callable[[str, bool], bool] = send_button_event
    os_down_probe: Callable[[str], bool] = is_button_down_os
    recorder: HostSendRecorder | None = None
    fg_probe: Callable[[], tuple[int, int]] = get_foreground_hwnd_and_pid
    op_id: str = ""
    action: str = ""
    acquired: set[str] = field(default_factory=set)
    release_calls: list[tuple[str, bool]] = field(default_factory=list)

    def press_down(self, button: str) -> bool:
        fg_hwnd, fg_pid = self.fg_probe()
        ok = self.sender(button, True)
        if self.recorder is not None:
            self.recorder.append(HostSendRecord(
                op_id=self.op_id,
                action=self.action,
                button=button,
                direction="down",
                monotonic_ms=time.monotonic() * 1000.0,
                ok=ok,
                fg_hwnd=fg_hwnd,
                fg_pid=fg_pid,
            ))
        if ok:
            self.acquired.add(button)
        return ok

    def release(self, button: str) -> bool:
        fg_hwnd, fg_pid = self.fg_probe()
        ok = self.sender(button, False)
        if self.recorder is not None:
            self.recorder.append(HostSendRecord(
                op_id=self.op_id,
                action=self.action,
                button=button,
                direction="up",
                monotonic_ms=time.monotonic() * 1000.0,
                ok=ok,
                fg_hwnd=fg_hwnd,
                fg_pid=fg_pid,
            ))
        self.release_calls.append((button, ok))
        if ok:
            self.acquired.discard(button)
        return ok

    def release_all_and_verify(self, settle_sec: float = 0.03) -> dict[str, object]:
        still_down: list[str] = []
        attempted: list[dict[str, object]] = []
        for btn in sorted(self.acquired):
            ok = self.release(btn)
            attempted.append({"button": btn, "sendUpOk": ok})
        self.acquired.clear()
        if settle_sec > 0 and attempted:
            time.sleep(settle_sec)
        for item in attempted:
            btn = str(item["button"])
            if self.os_down_probe(btn):
                still_down.append(btn)
        return {
            "attempted": attempted,
            "stillDown": still_down,
            "allReleased": len(still_down) == 0,
        }


def _summarize_audit(audit_dto: dict[str, Any] | None) -> dict[str, object]:
    if not isinstance(audit_dto, dict):
        return {
            "present": False,
            "pressedCount": 0,
            "releasedCount": 0,
            "heldGameTicks": 0,
            "suppressedAtPress": None,
            "suppressedAtRelease": None,
            "suppressedObserved": False,
            "suppressedPoints": [],
            "gameVisiblePressed": None,
            "gameVisibleReleased": None,
        }
    samples = audit_dto.get("samples") or []
    presses = [s for s in samples if s.get("stage") == "button_pressed"]
    releases = [s for s in samples if s.get("stage") == "button_released"]
    ticked = [s for s in samples if s.get("stage") == "update_ticked_visible"]
    suppressed_points = [
        {
            "seq": s.get("seq"),
            "stage": s.get("stage"),
            "button": s.get("button"),
            "smapiTick": s.get("smapiTick"),
            "gameTicks": s.get("gameTicks"),
            "menuType": s.get("menuType"),
        }
        for s in samples
        if s.get("suppressed") is True
    ]

    game_vis_pressed: bool | None = None
    game_vis_released: bool | None = None
    if ticked:
        game_vis_pressed = any(s.get("gameVisibleDown") is True for s in ticked)
        if releases:
            last_rel_seq = releases[-1].get("seq")
            after_rel = [s for s in ticked if last_rel_seq is not None and s.get("seq", 0) > last_rel_seq]
            if after_rel:
                game_vis_released = after_rel[-1].get("gameVisibleDown") is False
        elif not game_vis_pressed:
            game_vis_released = None
        else:
            game_vis_released = ticked[-1].get("gameVisibleDown") is False

    return {
        "present": True,
        "pressedCount": len(presses),
        "releasedCount": len(releases),
        "heldGameTicks": audit_dto.get("heldGameTicks", 0),
        "suppressedAtPress": presses[0].get("suppressed") if presses else None,
        "suppressedAtRelease": releases[-1].get("suppressed") if releases else None,
        "suppressedObserved": len(suppressed_points) > 0,
        "suppressedPoints": suppressed_points,
        "gameVisiblePressed": game_vis_pressed,
        "gameVisibleReleased": game_vis_released,
        "samplesTruncated": bool(audit_dto.get("samplesTruncated", False)),
    }


def _err(op_id: str, action: str, code: str, message: str, host_sends: list[dict[str, object]], extra: dict[str, object] | None = None) -> dict[str, object]:
    payload: dict[str, object] = {
        "ok": False,
        "status": "error",
        "opId": op_id,
        "action": action,
        "source": "windows_sendinput",
        "observationSource": "smapi_observer",
        "hostSends": host_sends,
        "error": {"code": code, "message": message},
    }
    if extra:
        payload.update(extra)
    return payload


class WindowsInputExecutor:
    """Formal C1 executor for press_key and click_point on a connected BridgeClient.

    Enforces:
    - single Windows SendInput path + SMAPI observation,
    - explicit load generation, opId replay guard, monotonic deadlines,
    - pre-submit vs post-submit cancellation distinction,
    - independent OS release & GetAsyncKeyState verification in finally,
    - zero SendInput calls for rejected, stale, duplicate, or unsupported requests.
    """

    def __init__(
        self,
        client: BridgeClient,
        recorder: HostSendRecorder | None = None,
        sender: Callable[[str, bool], bool] = send_button_event,
        os_down_probe: Callable[[str], bool] = is_button_down_os,
        fg_probe: Callable[[], tuple[int, int]] = get_foreground_hwnd_and_pid,
        cursor_pid_probe: Callable[[], int] = get_window_under_cursor_pid,
        window_finder: Callable[..., Any] = find_game_window,
        process_probe: Callable[[int], tuple[bool, datetime | None]] = _windows_probe_process,
        ime_probe: Callable[[int], ImeWindowState] | None = get_window_ime_state,
        wheel_sender: Callable[[int], bool] = send_wheel_event,
    ) -> None:
        self._client = client
        self.recorder = recorder or HostSendRecorder()
        self._sender = sender
        self._os_down_probe = os_down_probe
        self._fg_probe = fg_probe
        self._cursor_pid_probe = cursor_pid_probe
        self._window_finder = window_finder
        self._process_probe = process_probe
        self._ime_probe = ime_probe
        self._wheel_sender = wheel_sender
        self._seen_op_ids: set[str] = set()
        self._lock = threading.Lock()

    def _claim_op_id(self, op_id: str) -> bool:
        with self._lock:
            if op_id in self._seen_op_ids:
                return False
            self._seen_op_ids.add(op_id)
            return True

    def move(self, *args: object, **kwargs: object) -> dict[str, object]:
        return self.move_short(*args, **kwargs)  # type: ignore[arg-type]

    def move_short(
        self,
        op_id: str,
        button: str,
        load: int,
        duration_ms: int = 180,
        max_ticks: int = 12,
        timeout_ms: int = DEFAULT_TIMEOUT_MS,
        settle_ms: int = 160,
        expected_direction: int | None = None,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, object]:
        """Bounded Windows foreground short movement with explicit duration/tick caps and drift check."""
        start_idx = self.recorder.count
        if not op_id or not op_id.strip():
            return _err(op_id, "move", "invalid_field", "opId is required.", [])
        if button not in ALLOWED_VK_MAP or button == "MouseLeft":
            return _err(op_id, "move", "unsupported_button", f"Button {button!r} is not allowed for move_short.", [])
        if load < 0:
            return _err(op_id, "move", "invalid_field", "load must be >= 0.", [])
        if duration_ms < 50 or duration_ms > 1000:
            return _err(op_id, "move", "invalid_field", "duration_ms must be within 50..1000.", [])
        if max_ticks < 1 or max_ticks > 45:
            return _err(op_id, "move", "invalid_field", "max_ticks must be within 1..45.", [])
        if not self._claim_op_id(op_id):
            return _err(op_id, "move", "duplicate_request", f"Duplicate opId {op_id!r}; refused with zero SendInput.", [])

        deadline = time.monotonic() + (max(100, timeout_ms) / 1000.0)
        rec = self._client.record
        if cancel_event is not None and cancel_event.is_set():
            return {
                "ok": False,
                "status": "cancelled_before_submit",
                "opId": op_id,
                "action": "move",
                "source": "windows_sendinput",
                "observationSource": "smapi_observer",
                "instanceId": rec.instance_id,
                "load": load,
                "hostSends": self.recorder.slice_from(start_idx),
            }

        win = self._window_finder(rec.pid, rec.process_start_time_utc)
        if win is None:
            return _err(op_id, "move", "preflight_failed", "Game window not found or PID/start-time mismatch.", self.recorder.slice_from(start_idx))

        try:
            obs_before = self._client.observe(load=load, timeout_ms=max(100, int((deadline - time.monotonic()) * 1000)))["data"]
            arm = self._client.input_arm(
                op_id=op_id,
                action="move",
                button=button,
                load=load,
                timeout_ms=max(100, int((deadline - time.monotonic()) * 1000)),
            )["data"]
        except BridgeRemoteError as exc:
            return _err(op_id, "move", exc.code, str(exc), self.recorder.slice_from(start_idx))
        except BridgeProtocolError as exc:
            return _err(op_id, "move", "deadline_exceeded" if "timed out" in str(exc).lower() else "protocol_error", str(exc), self.recorder.slice_from(start_idx))

        def _abort_move(status: str, code: str, message: str) -> dict[str, object]:
            try:
                self._client.op_cancel(op_id=op_id, timeout_ms=500)
            except Exception:
                pass
            try:
                self._client.input_finish(op_id=op_id, submitted=False, reason=code, load=load, timeout_ms=500)
            except Exception:
                pass
            return {
                "ok": False,
                "status": status,
                "opId": op_id,
                "action": "move",
                "source": "windows_sendinput",
                "observationSource": "smapi_observer",
                "instanceId": rec.instance_id,
                "load": load,
                "arm": arm,
                "hostSends": self.recorder.slice_from(start_idx),
                "error": {"code": code, "message": message},
            }

        if cancel_event is not None and cancel_event.is_set():
            return _abort_move("cancelled_before_submit", "cancelled", "Cancelled before SendInput(DOWN).")
        if time.monotonic() >= deadline:
            return _abort_move("error", "deadline_exceeded", "Deadline expired after input.arm before SendInput(DOWN).")

        pre = check_windows_presend(
            expected_hwnd=win.hwnd,
            expected_pid=rec.pid,
            button=button,
            require_cursor_over_game=False,
            expected_start_time_utc=rec.process_start_time_utc,
            fg_probe=self._fg_probe,
            cursor_pid_probe=self._cursor_pid_probe,
            os_down_probe=self._os_down_probe,
            process_probe=self._process_probe,
            ime_probe=self._ime_probe,
        )
        if not pre.allowed:
            if pre.reason.startswith("ime_native_mode_active"):
                return _abort_move("error", "ime_active", f"IME native/composition mode active ({pre.reason}).")
            return _abort_move("error", "preflight_failed", f"Host presend rejected: {pre.reason}")

        pl_before = obs_before.get("player") or {}
        loc_before = (obs_before.get("location") or {}).get("name")
        pos_before = (pl_before.get("pixelX"), pl_before.get("pixelY"))
        ticks_before = int(arm.get("gameTicks") or obs_before.get("gameTicks") or 0)

        guard = WindowsInputSafetyGuard(
            sender=self._sender,
            os_down_probe=self._os_down_probe,
            recorder=self.recorder,
            fg_probe=self._fg_probe,
            op_id=op_id,
            action="move",
        )
        send_down_ok = False
        stop_reason = "max_duration_reached"
        cancelled_after_submit = False
        cleanup: dict[str, object] = {"attempted": [], "stillDown": [], "allReleased": True}
        hold_start = time.monotonic()
        try:
            send_down_ok = guard.press_down(button)
            if send_down_ok:
                hold_deadline = min(deadline, hold_start + (duration_ms / 1000.0))
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        stop_reason = "cancelled_after_submit"
                        cancelled_after_submit = True
                        break
                    now = time.monotonic()
                    if now >= deadline:
                        stop_reason = "deadline_exceeded"
                        break
                    if now >= hold_deadline:
                        stop_reason = "max_duration_reached"
                        break
                    fg_hwnd, fg_pid = self._fg_probe()
                    if fg_hwnd != win.hwnd or fg_pid != rec.pid:
                        stop_reason = "focus_lost"
                        break
                    try:
                        ui_poll = self._client.ui_inspect(load=load, timeout_ms=200)["data"]
                        if not ui_poll.get("isActiveWindow") or not ui_poll.get("hasKeyboardFocus"):
                            stop_reason = "focus_lost"
                            break
                        if int(ui_poll.get("gameTicks") or 0) - ticks_before >= max_ticks:
                            stop_reason = "max_ticks_reached"
                            break
                    except (BridgeProtocolError, BridgeRemoteError, OSError):
                        stop_reason = "poll_error"
                        break
                    time.sleep(0.016)
        finally:
            cleanup = guard.release_all_and_verify(settle_sec=0.03)
        hold_elapsed_ms = round((time.monotonic() - hold_start) * 1000.0, 2)

        if not send_down_ok:
            return _abort_move("error", "send_input_failed", "Win32 SendInput(DOWN) returned false.")

        finish_resp: dict[str, Any] | None = None
        finish_error: str | None = None
        obs_after_rel: dict[str, Any] = {}
        obs_settled: dict[str, Any] = {}
        try:
            obs_deadline = min(deadline, time.monotonic() + 0.25)
            while time.monotonic() < obs_deadline:
                aud_probe = self._client.op_audit(op_id=op_id, timeout_ms=300)["data"].get("audit")
                sum_probe = _summarize_audit(aud_probe)
                if sum_probe["releasedCount"] > 0 and (
                    sum_probe["gameVisibleReleased"] is True or sum_probe["gameVisiblePressed"] is False
                ):
                    break
                time.sleep(0.016)
            finish_resp = self._client.input_finish(
                op_id=op_id,
                submitted=True,
                reason=stop_reason,
                load=load,
                timeout_ms=max(300, int(max(0.3, deadline - time.monotonic()) * 1000)),
            )["data"]
            obs_after_rel = self._client.observe(load=load, timeout_ms=500)["data"]
            if settle_ms > 0:
                time.sleep(min(settle_ms / 1000.0, max(0.0, deadline - time.monotonic())))
            obs_settled = self._client.observe(load=load, timeout_ms=500)["data"]
        except (BridgeProtocolError, BridgeRemoteError, OSError) as exc:
            finish_error = f"{type(exc).__name__}: {exc}"

        audit_dto = finish_resp.get("audit") if isinstance(finish_resp, dict) else None
        audit_summary = _summarize_audit(audit_dto)
        rel_eval = evaluate_release_evidence(ReleaseEvidence(
            path="windows",
            executor_ended=bool(cleanup.get("allReleased")),
            smapi_released=(audit_summary["releasedCount"] > 0) if audit_summary["present"] else None,
            suppressed_at_press=audit_summary["suppressedAtPress"],
            suppressed_at_release=audit_summary["suppressedAtRelease"],
            game_visible_pressed=audit_summary["gameVisiblePressed"],
            game_visible_released=audit_summary["gameVisibleReleased"],
            system_key_released=bool(cleanup.get("allReleased")),
            business_recovered=None,
        )).to_dict()

        pl_rel = obs_after_rel.get("player") or {}
        pl_set = obs_settled.get("player") or {}
        loc_after = (obs_settled.get("location") or {}).get("name")
        pos_rel = (pl_rel.get("pixelX"), pl_rel.get("pixelY"))
        pos_set = (pl_set.get("pixelX"), pl_set.get("pixelY"))

        dx_total = round(float(pos_set[0]) - float(pos_before[0]), 4) if (pos_set[0] is not None and pos_before[0] is not None) else None
        dy_total = round(float(pos_set[1]) - float(pos_before[1]), 4) if (pos_set[1] is not None and pos_before[1] is not None) else None
        drift_dx = round(float(pos_set[0]) - float(pos_rel[0]), 4) if (pos_set[0] is not None and pos_rel[0] is not None) else None
        drift_dy = round(float(pos_set[1]) - float(pos_rel[1]), 4) if (pos_set[1] is not None and pos_rel[1] is not None) else None
        facing_after = pl_set.get("facingDirection")
        same_loc = loc_before == loc_after
        dir_ok = (expected_direction is None) or (facing_after == expected_direction)

        status = "ok"
        if cancelled_after_submit:
            status = "cancelled_after_submit"
        elif finish_error is not None:
            status = "unknown_after_submit"

        return {
            "ok": status == "ok" and bool(rel_eval["releaseConfirmed"]) and same_loc and dir_ok,
            "status": status,
            "opId": op_id,
            "action": "move",
            "button": button,
            "source": "windows_sendinput",
            "observationSource": "smapi_observer",
            "instanceId": rec.instance_id,
            "load": load,
            "stopReason": stop_reason,
            "holdElapsedMs": hold_elapsed_ms,
            "durationCapMs": duration_ms,
            "maxTicks": max_ticks,
            "locationBefore": loc_before,
            "locationAfter": loc_after,
            "sameLocation": same_loc,
            "posBefore": list(pos_before),
            "posAfterRelease": list(pos_rel),
            "posSettled": list(pos_set),
            "dxTotal": dx_total,
            "dyTotal": dy_total,
            "driftDx": drift_dx,
            "driftDy": drift_dy,
            "facingBefore": pl_before.get("facingDirection"),
            "facingAfter": facing_after,
            "osCleanup": cleanup,
            "hostSends": self.recorder.slice_from(start_idx),
            "releaseEvaluation": rel_eval,
            "auditSummary": audit_summary,
            "audit": audit_dto,
            "finishError": finish_error,
        }

    def scroll(self, *args: object, **kwargs: object) -> dict[str, object]:
        return self.scroll_step(*args, **kwargs)  # type: ignore[arg-type]

    def scroll_step(
        self,
        op_id: str,
        x: int,
        y: int,
        delta: int,
        space: str = "ui",
        load: int = 0,
        expected_layout_id: str | None = None,
        expected_menu_type: str | None = None,
        expected_menu_chain: list[str] | None = None,
        expected_active_tab: int | None = None,
        timeout_ms: int = DEFAULT_TIMEOUT_MS,
        settle_ms: int = 120,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, object]:
        """Single-detent (+/-120) Windows foreground wheel step with cursor readback and invalidation."""
        start_idx = self.recorder.count
        if not op_id or not op_id.strip():
            return _err(op_id, "scroll", "invalid_field", "opId is required.", [])
        if delta not in (WHEEL_DELTA, -WHEEL_DELTA):
            return _err(op_id, "scroll", "invalid_field", f"delta must be {WHEEL_DELTA} or {-WHEEL_DELTA}.", [])
        if space not in ("raw", "ui"):
            return _err(op_id, "scroll", "invalid_field", "space must be 'raw' or 'ui'.", [])
        if load < 0:
            return _err(op_id, "scroll", "invalid_field", "load must be >= 0.", [])
        if not self._claim_op_id(op_id):
            return _err(op_id, "scroll", "duplicate_request", f"Duplicate opId {op_id!r}; refused with zero SendInput.", [])

        deadline = time.monotonic() + (max(100, timeout_ms) / 1000.0)
        rec = self._client.record
        if cancel_event is not None and cancel_event.is_set():
            return {
                "ok": False,
                "status": "cancelled_before_submit",
                "opId": op_id,
                "action": "scroll",
                "delta": delta,
                "source": "windows_sendinput",
                "observationSource": "smapi_observer",
                "instanceId": rec.instance_id,
                "load": load,
                "positioning": {"attempted": False},
                "hostSends": self.recorder.slice_from(start_idx),
            }

        win = self._window_finder(rec.pid, rec.process_start_time_utc)
        if win is None:
            return _err(op_id, "scroll", "preflight_failed", "Game window not found or PID/start-time mismatch.", self.recorder.slice_from(start_idx))

        # Stage 1: Programmatic cursor positioning + independent next-tick readback.
        rem_ms = max(50, int((deadline - time.monotonic()) * 1000))
        try:
            pos_resp = self._client.input_cursor_move(
                op_id=f"{op_id}:pos",
                x=x,
                y=y,
                space=space,
                load=load,
                expected_layout_id=expected_layout_id,
                expected_menu_type=expected_menu_type,
                expected_menu_chain=expected_menu_chain,
                expected_active_tab=expected_active_tab,
                timeout_ms=rem_ms,
            )["data"]
        except BridgeRemoteError as exc:
            return _err(
                op_id, "scroll", exc.code, str(exc),
                self.recorder.slice_from(start_idx),
                extra={"delta": delta, "positioning": {"attempted": True, "ok": False, "error": exc.code}},
            )
        except BridgeProtocolError as exc:
            return _err(
                op_id, "scroll", "deadline_exceeded" if "timed out" in str(exc).lower() else "protocol_error", str(exc),
                self.recorder.slice_from(start_idx),
                extra={"delta": delta, "positioning": {"attempted": True, "ok": False}},
            )

        positioning = {
            "attempted": True,
            "ok": True,
            "targetX": x,
            "targetY": y,
            "space": space,
            "readback": pos_resp,
        }

        if not pos_resp.get("isActiveWindow") or not pos_resp.get("hasKeyboardFocus"):
            return _err(
                op_id, "scroll", "preflight_failed", "Focus lost during cursor readback; scroll aborted before send.",
                self.recorder.slice_from(start_idx),
                extra={"delta": delta, "positioning": positioning},
            )
        if expected_layout_id is not None and pos_resp.get("layoutId") != expected_layout_id:
            return _err(
                op_id, "scroll", "stale_target", "hover_changed_layout",
                self.recorder.slice_from(start_idx),
                extra={"delta": delta, "positioning": positioning},
            )

        # Stage 2: Arm scroll trace and re-verify layout/menu/chain/tab + Win32 presend.
        arm_layout = expected_layout_id if expected_layout_id is not None else pos_resp.get("layoutId")
        arm_chain = expected_menu_chain
        if arm_chain is None and isinstance(pos_resp.get("menuChain"), list):
            arm_chain = [str(n.get("type")) for n in pos_resp["menuChain"] if isinstance(n, dict) and n.get("type")]
        arm_tab = expected_active_tab if expected_active_tab is not None else pos_resp.get("activeTab")

        rem_ms = max(50, int((deadline - time.monotonic()) * 1000))
        try:
            arm = self._client.input_arm(
                op_id=op_id,
                action="scroll",
                button="MouseWheel",
                load=load,
                expected_layout_id=arm_layout,
                expected_menu_type=expected_menu_type,
                expected_menu_chain=arm_chain,
                expected_active_tab=arm_tab,
                timeout_ms=rem_ms,
            )["data"]
        except BridgeRemoteError as exc:
            return _err(op_id, "scroll", exc.code, str(exc), self.recorder.slice_from(start_idx), extra={"delta": delta, "positioning": positioning})
        except BridgeProtocolError as exc:
            return _err(
                op_id, "scroll", "deadline_exceeded" if "timed out" in str(exc).lower() else "protocol_error", str(exc),
                self.recorder.slice_from(start_idx),
                extra={"delta": delta, "positioning": positioning},
            )

        def _abort_scroll(status: str, code: str, message: str) -> dict[str, object]:
            try:
                self._client.op_cancel(op_id=op_id, timeout_ms=500)
            except Exception:
                pass
            try:
                self._client.input_finish(op_id=op_id, submitted=False, reason=code, load=load, timeout_ms=500)
            except Exception:
                pass
            return {
                "ok": False,
                "status": status,
                "opId": op_id,
                "action": "scroll",
                "delta": delta,
                "source": "windows_sendinput",
                "observationSource": "smapi_observer",
                "instanceId": rec.instance_id,
                "load": load,
                "positioning": positioning,
                "arm": arm,
                "hostSends": self.recorder.slice_from(start_idx),
                "error": {"code": code, "message": message},
            }

        if cancel_event is not None and cancel_event.is_set():
            return _abort_scroll("cancelled_before_submit", "cancelled", "Cancelled before SendInput(WHEEL).")
        if time.monotonic() >= deadline:
            return _abort_scroll("error", "deadline_exceeded", "Deadline expired after input.arm before SendInput(WHEEL).")

        pre = check_windows_presend(
            expected_hwnd=win.hwnd,
            expected_pid=rec.pid,
            button="MouseWheel",
            require_cursor_over_game=True,
            expected_start_time_utc=rec.process_start_time_utc,
            fg_probe=self._fg_probe,
            cursor_pid_probe=self._cursor_pid_probe,
            os_down_probe=self._os_down_probe,
            process_probe=self._process_probe,
            ime_probe=None,
        )
        if not pre.allowed:
            return _abort_scroll("error", "preflight_failed", f"Host presend rejected: {pre.reason}")

        # Stage 3: Send single wheel detent and record in HostSendRecorder.
        wheel_before = arm.get("scrollWheelValue")
        fg_hwnd, fg_pid = self._fg_probe()
        sent_ok = bool(self._wheel_sender(delta))
        self.recorder.append(HostSendRecord(
            op_id=op_id,
            action="scroll",
            button="MouseWheel",
            direction="wheel_up" if delta > 0 else "wheel_down",
            monotonic_ms=time.monotonic() * 1000.0,
            ok=sent_ok,
            fg_hwnd=fg_hwnd,
            fg_pid=fg_pid,
            wheel_delta=delta,
        ))
        if not sent_ok:
            return _abort_scroll("error", "send_input_failed", "Win32 SendInput(WHEEL) returned false.")

        finish_resp: dict[str, Any] | None = None
        finish_error: str | None = None
        ui_after: dict[str, Any] | None = None
        try:
            obs_deadline = min(deadline, time.monotonic() + 0.25)
            while time.monotonic() < obs_deadline:
                aud_probe = self._client.op_audit(op_id=op_id, timeout_ms=300)["data"].get("audit")
                if isinstance(aud_probe, dict) and (aud_probe.get("wheelSamples") or []):
                    break
                time.sleep(0.016)
            if settle_ms > 0:
                rem_settle = max(0.0, min(settle_ms / 1000.0, max(0.0, deadline - time.monotonic())))
                if rem_settle > 0:
                    time.sleep(rem_settle)
            finish_resp = self._client.input_finish(
                op_id=op_id,
                submitted=True,
                reason="completed",
                load=load,
                timeout_ms=max(300, int(max(0.3, deadline - time.monotonic()) * 1000)),
            )["data"]
            ui_after = self._client.ui_inspect(timeout_ms=500, load=load)["data"]
        except (BridgeProtocolError, BridgeRemoteError, OSError) as exc:
            finish_error = f"{type(exc).__name__}: {exc}"

        audit_dto = finish_resp.get("audit") if isinstance(finish_resp, dict) else None
        wheel_samples = (audit_dto.get("wheelSamples") or []) if isinstance(audit_dto, dict) else []
        obs_delta_total = sum(int(s.get("delta") or 0) for s in wheel_samples if isinstance(s, dict))
        wheel_after = ui_after.get("scrollWheelValue") if isinstance(ui_after, dict) else None
        wheel_val_delta = (int(wheel_after) - int(wheel_before)) if (wheel_after is not None and wheel_before is not None) else None

        status = "unknown_after_submit" if finish_error is not None else "ok"
        return {
            "ok": status == "ok" and (len(wheel_samples) >= 1 or wheel_val_delta == delta),
            "status": status,
            "opId": op_id,
            "action": "scroll",
            "delta": delta,
            "source": "windows_sendinput",
            "observationSource": "smapi_observer",
            "instanceId": rec.instance_id,
            "load": load,
            "positioning": positioning,
            "arm": arm,
            "wheelValueBefore": wheel_before,
            "wheelValueAfter": wheel_after,
            "wheelValueDelta": wheel_val_delta,
            "observedWheelEvents": len(wheel_samples),
            "observedWheelDeltaTotal": obs_delta_total,
            "invalidatedPriorTarget": True,
            "hostSends": self.recorder.slice_from(start_idx),
            "uiAfter": ui_after,
            "audit": audit_dto,
            "finishError": finish_error,
            "note": "wheel_has_no_press_release_edge",
        }

    def press_key(
        self,
        op_id: str,
        button: str,
        load: int,
        expected_menu_type: str | None = None,
        expected_layout_id: str | None = None,
        expected_menu_chain: list[str] | None = None,
        expected_active_tab: int | None = None,
        timeout_ms: int = DEFAULT_TIMEOUT_MS,
        press_wait_ms: int = 250,
        settle_ms: int = 60,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, object]:
        start_idx = self.recorder.count
        if not op_id or not op_id.strip():
            return _err(op_id, "press", "invalid_field", "opId is required.", [])
        if button not in ALLOWED_VK_MAP or button == "MouseLeft":
            return _err(op_id, "press", "unsupported_button", f"Button {button!r} is not allowed for press_key.", [])
        if load < 0:
            return _err(op_id, "press", "invalid_field", "load must be >= 0.", [])
        if not self._claim_op_id(op_id):
            return _err(op_id, "press", "duplicate_request", f"Duplicate opId {op_id!r}; refused with zero SendInput.", [])

        deadline = time.monotonic() + (max(50, timeout_ms) / 1000.0)
        return self._execute_armed_edge(
            op_id=op_id,
            action="press",
            button=button,
            load=load,
            require_cursor_over_game=False,
            expected_menu_type=expected_menu_type,
            expected_layout_id=expected_layout_id,
            expected_menu_chain=expected_menu_chain,
            expected_active_tab=expected_active_tab,
            deadline=deadline,
            press_wait_ms=press_wait_ms,
            settle_ms=settle_ms,
            cancel_event=cancel_event,
            start_send_idx=start_idx,
        )

    def click_point(
        self,
        op_id: str,
        x: int,
        y: int,
        space: str = "ui",
        load: int = 0,
        expected_layout_id: str | None = None,
        expected_menu_type: str | None = None,
        expected_menu_chain: list[str] | None = None,
        expected_active_tab: int | None = None,
        timeout_ms: int = DEFAULT_TIMEOUT_MS,
        press_wait_ms: int = 250,
        settle_ms: int = 60,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, object]:
        start_idx = self.recorder.count
        if not op_id or not op_id.strip():
            return _err(op_id, "click", "invalid_field", "opId is required.", [])
        if space not in ("raw", "ui"):
            return _err(op_id, "click", "invalid_field", "space must be 'raw' or 'ui'.", [])
        if load < 0:
            return _err(op_id, "click", "invalid_field", "load must be >= 0.", [])
        if not self._claim_op_id(op_id):
            return _err(op_id, "click", "duplicate_request", f"Duplicate opId {op_id!r}; refused with zero SendInput.", [])

        deadline = time.monotonic() + (max(50, timeout_ms) / 1000.0)
        if cancel_event is not None and cancel_event.is_set():
            return {
                "ok": False,
                "status": "cancelled_before_submit",
                "opId": op_id,
                "action": "click",
                "source": "windows_sendinput",
                "observationSource": "smapi_observer",
                "positioning": {"attempted": False},
                "pressRelease": {"attempted": False},
                "hostSends": self.recorder.slice_from(start_idx),
            }

        # Stage 1: Programmatic cursor positioning + independent next-tick readback.
        rem_ms = max(50, int((deadline - time.monotonic()) * 1000))
        try:
            pos_resp = self._client.input_cursor_move(
                op_id=f"{op_id}:pos",
                x=x,
                y=y,
                space=space,
                load=load,
                expected_layout_id=expected_layout_id,
                expected_menu_type=expected_menu_type,
                expected_menu_chain=expected_menu_chain,
                expected_active_tab=expected_active_tab,
                timeout_ms=rem_ms,
            )["data"]
        except BridgeRemoteError as exc:
            return _err(
                op_id, "click", exc.code, str(exc),
                self.recorder.slice_from(start_idx),
                extra={"positioning": {"attempted": True, "ok": False, "error": exc.code}, "pressRelease": {"attempted": False}},
            )
        except BridgeProtocolError as exc:
            return _err(
                op_id, "click", "deadline_exceeded" if "timed out" in str(exc).lower() else "protocol_error", str(exc),
                self.recorder.slice_from(start_idx),
                extra={"positioning": {"attempted": True, "ok": False}, "pressRelease": {"attempted": False}},
            )

        positioning = {
            "attempted": True,
            "ok": True,
            "targetX": x,
            "targetY": y,
            "space": space,
            "readback": pos_resp,
        }

        if not pos_resp.get("isActiveWindow") or not pos_resp.get("hasKeyboardFocus"):
            return _err(
                op_id, "click", "preflight_failed", "Focus lost during cursor readback; click aborted before press.",
                self.recorder.slice_from(start_idx),
                extra={"positioning": positioning, "pressRelease": {"attempted": False}},
            )
        if expected_layout_id is not None and pos_resp.get("layoutId") != expected_layout_id:
            return _err(
                op_id, "click", "stale_target", "hover_changed_layout",
                self.recorder.slice_from(start_idx),
                extra={"positioning": positioning, "pressRelease": {"attempted": False}},
            )

        # Stage 2: Re-verify layout/menu/chain/tab/overlay before pressing MouseLeft.
        arm_layout = expected_layout_id if expected_layout_id is not None else pos_resp.get("layoutId")
        arm_chain = expected_menu_chain
        if arm_chain is None and isinstance(pos_resp.get("menuChain"), list):
            arm_chain = [str(n.get("type")) for n in pos_resp["menuChain"] if isinstance(n, dict) and n.get("type")]
        arm_tab = expected_active_tab if expected_active_tab is not None else pos_resp.get("activeTab")

        res = self._execute_armed_edge(
            op_id=op_id,
            action="click",
            button="MouseLeft",
            load=load,
            require_cursor_over_game=True,
            expected_menu_type=expected_menu_type,
            expected_layout_id=arm_layout,
            expected_menu_chain=arm_chain,
            expected_active_tab=arm_tab,
            deadline=deadline,
            press_wait_ms=press_wait_ms,
            settle_ms=settle_ms,
            cancel_event=cancel_event,
            start_send_idx=start_idx,
        )
        res["positioning"] = positioning
        res["pressRelease"] = {
            "attempted": len(res.get("hostSends") or []) > 0,
            "releaseEvaluation": res.get("releaseEvaluation"),
            "targetChangedAfterPress": res.get("targetChangedAfterPress"),
        }
        return res

    def _execute_armed_edge(
        self,
        op_id: str,
        action: str,
        button: str,
        load: int,
        require_cursor_over_game: bool,
        expected_menu_type: str | None,
        expected_layout_id: str | None,
        expected_menu_chain: list[str] | None,
        expected_active_tab: int | None,
        deadline: float,
        press_wait_ms: int,
        settle_ms: int,
        cancel_event: threading.Event | None,
        start_send_idx: int,
    ) -> dict[str, object]:
        rec = self._client.record
        if cancel_event is not None and cancel_event.is_set():
            return {
                "ok": False,
                "status": "cancelled_before_submit",
                "opId": op_id,
                "action": action,
                "source": "windows_sendinput",
                "observationSource": "smapi_observer",
                "instanceId": rec.instance_id,
                "load": load,
                "hostSends": self.recorder.slice_from(start_send_idx),
            }

        win = self._window_finder(rec.pid, rec.process_start_time_utc)
        if win is None:
            return _err(op_id, action, "preflight_failed", "Game window not found or PID/start-time mismatch.", self.recorder.slice_from(start_send_idx))

        rem_ms = int((deadline - time.monotonic()) * 1000)
        if rem_ms <= 0:
            return _err(op_id, action, "deadline_exceeded", "Deadline expired before input.arm.", self.recorder.slice_from(start_send_idx))

        try:
            arm = self._client.input_arm(
                op_id=op_id,
                action=action,
                button=button,
                load=load,
                expected_layout_id=expected_layout_id,
                expected_menu_type=expected_menu_type,
                expected_menu_chain=expected_menu_chain,
                expected_active_tab=expected_active_tab,
                timeout_ms=max(50, rem_ms),
            )["data"]
        except BridgeRemoteError as exc:
            return _err(op_id, action, exc.code, str(exc), self.recorder.slice_from(start_send_idx))
        except BridgeProtocolError as exc:
            return _err(op_id, action, "deadline_exceeded" if "timed out" in str(exc).lower() else "protocol_error", str(exc), self.recorder.slice_from(start_send_idx))

        def _abort_before_submit(status: str, code: str, message: str) -> dict[str, object]:
            try:
                self._client.op_cancel(op_id=op_id, timeout_ms=500)
            except Exception:
                pass
            try:
                self._client.input_finish(op_id=op_id, submitted=False, reason=code, load=load, timeout_ms=500)
            except Exception:
                pass
            return {
                "ok": False,
                "status": status,
                "opId": op_id,
                "action": action,
                "source": "windows_sendinput",
                "observationSource": "smapi_observer",
                "instanceId": rec.instance_id,
                "load": load,
                "arm": arm,
                "hostSends": self.recorder.slice_from(start_send_idx),
                "error": {"code": code, "message": message},
            }

        if cancel_event is not None and cancel_event.is_set():
            return _abort_before_submit("cancelled_before_submit", "cancelled", "Cancelled before SendInput(DOWN).")
        if time.monotonic() >= deadline:
            return _abort_before_submit("error", "deadline_exceeded", "Deadline expired after input.arm before SendInput(DOWN).")

        pre = check_windows_presend(
            expected_hwnd=win.hwnd,
            expected_pid=rec.pid,
            button=button,
            require_cursor_over_game=require_cursor_over_game,
            expected_start_time_utc=rec.process_start_time_utc,
            fg_probe=self._fg_probe,
            cursor_pid_probe=self._cursor_pid_probe,
            os_down_probe=self._os_down_probe,
            process_probe=self._process_probe,
            ime_probe=self._ime_probe,
        )
        if not pre.allowed:
            if pre.reason.startswith("ime_native_mode_active"):
                return _abort_before_submit(
                    "error",
                    "ime_active",
                    f"IME native/composition mode is active on the game window ({pre.reason}); switch to English mode before sending keyboard input.",
                )
            return _abort_before_submit("error", "preflight_failed", f"Host presend rejected: {pre.reason}")

        guard = WindowsInputSafetyGuard(
            sender=self._sender,
            os_down_probe=self._os_down_probe,
            recorder=self.recorder,
            fg_probe=self._fg_probe,
            op_id=op_id,
            action=action,
        )

        send_down_ok = False
        cancelled_after_submit = False
        press_ev: dict[str, Any] | None = None
        cleanup: dict[str, object] = {"attempted": [], "stillDown": [], "allReleased": True}
        try:
            send_down_ok = guard.press_down(button)
            if send_down_ok:
                rem_sec = max(0.0, deadline - time.monotonic())
                wait_sec = min(max(0.02, press_wait_ms / 1000.0), rem_sec)
                if cancel_event is not None and cancel_event.is_set():
                    cancelled_after_submit = True
                else:
                    press_ev = self._client.wait_for_push_event(op_id, "target_press_observed", timeout_sec=wait_sec)
                    if cancel_event is not None and cancel_event.is_set():
                        cancelled_after_submit = True
        finally:
            cleanup = guard.release_all_and_verify(settle_sec=0.03)

        if not send_down_ok:
            return _abort_before_submit("error", "send_input_failed", "Win32 SendInput(DOWN) returned false.")

        if settle_ms > 0:
            rem_settle = max(0.0, min(settle_ms / 1000.0, max(0.0, deadline - time.monotonic())))
            if rem_settle > 0:
                time.sleep(rem_settle)

        # Wait briefly for game-side button_released + gameVisibleDown=false observation before stopping trace.
        finish_resp: dict[str, Any] | None = None
        finish_error: str | None = None
        ui_after: dict[str, Any] | None = None
        finish_reason = "cancelled_after_submit" if cancelled_after_submit else "completed"
        try:
            obs_deadline = min(deadline, time.monotonic() + 0.25)
            while time.monotonic() < obs_deadline:
                aud_probe = self._client.op_audit(op_id=op_id, timeout_ms=300)["data"].get("audit")
                sum_probe = _summarize_audit(aud_probe)
                if sum_probe["releasedCount"] > 0 and (
                    sum_probe["gameVisibleReleased"] is True or sum_probe["gameVisiblePressed"] is False
                ):
                    break
                time.sleep(0.016)
            finish_resp = self._client.input_finish(
                op_id=op_id,
                submitted=True,
                reason=finish_reason,
                load=load,
                timeout_ms=max(300, int(max(0.3, deadline - time.monotonic()) * 1000)),
            )["data"]
            ui_after = self._client.ui_inspect(timeout_ms=500, load=load)["data"]
        except (BridgeProtocolError, BridgeRemoteError, OSError) as exc:
            finish_error = f"{type(exc).__name__}: {exc}"

        audit_dto = finish_resp.get("audit") if isinstance(finish_resp, dict) else None
        audit_summary = _summarize_audit(audit_dto)
        rel_eval = evaluate_release_evidence(ReleaseEvidence(
            path="windows",
            executor_ended=bool(cleanup.get("allReleased")),
            smapi_released=(audit_summary["releasedCount"] > 0) if audit_summary["present"] else None,
            suppressed_at_press=audit_summary["suppressedAtPress"],
            suppressed_at_release=audit_summary["suppressedAtRelease"],
            game_visible_pressed=audit_summary["gameVisiblePressed"],
            game_visible_released=audit_summary["gameVisibleReleased"],
            system_key_released=bool(cleanup.get("allReleased")),
            business_recovered=None,
        )).to_dict()

        target_changed = None
        if isinstance(ui_after, dict):
            target_changed = (
                ui_after.get("layoutId") != arm.get("layoutId")
                or ui_after.get("activeTab") != arm.get("activeTab")
            )

        status = "ok"
        if cancelled_after_submit:
            status = "cancelled_after_submit"
        elif finish_error is not None:
            status = "unknown_after_submit"

        return {
            "ok": status == "ok" and bool(rel_eval["releaseConfirmed"]),
            "status": status,
            "opId": op_id,
            "action": action,
            "button": button,
            "source": "windows_sendinput",
            "observationSource": "smapi_observer",
            "instanceId": rec.instance_id,
            "load": load,
            "arm": arm,
            "pressEventPushReceived": press_ev is not None,
            "pressEvent": press_ev,
            "osCleanup": cleanup,
            "hostSends": self.recorder.slice_from(start_send_idx),
            "releaseEvaluation": rel_eval,
            "auditSummary": audit_summary,
            "audit": audit_dto,
            "uiAfter": ui_after,
            "targetChangedAfterPress": target_changed,
            "finishError": finish_error,
        }

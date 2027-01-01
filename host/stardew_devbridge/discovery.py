"""Per-instance connection discovery and process liveness verification."""

from __future__ import annotations

import ctypes
import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .protocol import PROTOCOL_VERSION

RUNTIME_DIR_ENV = "STARDEW_DEVBRIDGE_RUNTIME_DIR"
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_EPOCH_DIFF_100NS = 116444736000000000  # FILETIME (1601) -> Unix epoch (1970)


def resolve_runtime_dir(override: str | Path | None = None) -> Path:
    if override is not None:
        return Path(override).expanduser().resolve()
    env_dir = os.environ.get(RUNTIME_DIR_ENV)
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    local_app_data = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return (Path(local_app_data) / "StardewDevBridge" / "instances").resolve()


def _parse_iso_utc(value: str) -> datetime | None:
    try:
        normalized = value.replace("Z", "+00:00")
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _windows_probe_process(pid: int) -> tuple[bool, datetime | None]:
    """Return (is_alive, start_time_utc) using Win32 limited query without external deps."""
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
            return True, None
        except OSError:
            return False, None

    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return False, None
    try:
        exit_code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False, None
        if exit_code.value != _STILL_ACTIVE:
            return False, None

        class FILETIME(ctypes.Structure):
            _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]

        creation = FILETIME()
        exit_t = FILETIME()
        kernel_t = FILETIME()
        user_t = FILETIME()
        if not kernel32.GetProcessTimes(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_t),
            ctypes.byref(kernel_t),
            ctypes.byref(user_t),
        ):
            return True, None

        filetime_100ns = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
        unix_100ns = filetime_100ns - _EPOCH_DIFF_100NS
        unix_sec = unix_100ns / 10_000_000.0
        return True, datetime.fromtimestamp(unix_sec, tz=timezone.utc)
    finally:
        kernel32.CloseHandle(handle)


@dataclass(frozen=True)
class ConnectionRecord:
    file_path: Path
    protocol_version: int
    instance_id: str
    log_tag: str
    pid: int
    process_start_time_utc: str
    host: str
    port: int
    _token: str
    bridge_version: str
    created_at_utc: str
    state: str  # "live_candidate" | "stale"
    reason: str

    def __repr__(self) -> str:
        return (
            f"ConnectionRecord(instance_id={self.instance_id!r}, log_tag={self.log_tag!r}, "
            f"pid={self.pid}, host={self.host!r}, port={self.port}, "
            f"state={self.state!r}, reason={self.reason!r}, token='[REDACTED]')"
        )

    def get_token_for_auth(self) -> str:
        """Internal accessor for TCP hello handshake only. Never log or display."""
        return self._token

    def to_safe_dict(self) -> dict[str, object]:
        return {
            "file": str(self.file_path),
            "protocolVersion": self.protocol_version,
            "instanceId": self.instance_id,
            "logTag": self.log_tag,
            "pid": self.pid,
            "processStartTimeUtc": self.process_start_time_utc,
            "host": self.host,
            "port": self.port,
            "bridgeVersion": self.bridge_version,
            "createdAtUtc": self.created_at_utc,
            "state": self.state,
            "reason": self.reason,
        }


ProcessProbe = Callable[[int], tuple[bool, datetime | None]]


def load_connection_file(
    path: Path,
    process_probe: ProcessProbe | None = None,
    start_time_tolerance_sec: float = 2.0,
) -> ConnectionRecord | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(raw, dict):
        return None

    required_str = ("instanceId", "logTag", "processStartTimeUtc", "host", "token", "bridgeVersion", "createdAtUtc")
    for key in required_str:
        if not isinstance(raw.get(key), str) or not raw[key]:
            return None
    if not isinstance(raw.get("protocolVersion"), int) or not isinstance(raw.get("pid"), int) or not isinstance(raw.get("port"), int):
        return None

    probe = process_probe or _windows_probe_process
    alive, actual_start = probe(raw["pid"])

    state = "live_candidate"
    reason = "ok"
    if raw["protocolVersion"] != PROTOCOL_VERSION:
        state = "stale"
        reason = "protocol_mismatch"
    elif raw["host"] not in ("127.0.0.1", "localhost"):
        state = "stale"
        reason = "non_loopback_host"
    elif not alive:
        state = "stale"
        reason = "process_not_alive"
    else:
        expected_start = _parse_iso_utc(raw["processStartTimeUtc"])
        if expected_start is None:
            state = "stale"
            reason = "invalid_start_time"
        elif actual_start is not None and abs((actual_start - expected_start).total_seconds()) > start_time_tolerance_sec:
            state = "stale"
            reason = "process_start_time_mismatch"

    return ConnectionRecord(
        file_path=path,
        protocol_version=raw["protocolVersion"],
        instance_id=raw["instanceId"],
        log_tag=raw["logTag"],
        pid=raw["pid"],
        process_start_time_utc=raw["processStartTimeUtc"],
        host=raw["host"],
        port=raw["port"],
        _token=raw["token"],
        bridge_version=raw["bridgeVersion"],
        created_at_utc=raw["createdAtUtc"],
        state=state,
        reason=reason,
    )


def discover_instances(
    runtime_dir: str | Path | None = None,
    include_stale: bool = False,
    process_probe: ProcessProbe | None = None,
) -> list[ConnectionRecord]:
    directory = resolve_runtime_dir(runtime_dir)
    if not directory.exists():
        return []
    records: list[ConnectionRecord] = []
    for path in sorted(directory.glob("instance-*.json")):
        rec = load_connection_file(path, process_probe=process_probe)
        if rec is None:
            continue
        if include_stale or rec.state == "live_candidate":
            records.append(rec)
    return records

"""Protocol constants, bounded UTF-8 JSONL I/O, and secret redaction."""

from __future__ import annotations

import json
import socket
import time
from typing import Any, Iterable

PROTOCOL_VERSION = 1
MAX_LINE_BYTES = 65536
DEFAULT_TIMEOUT_MS = 3000
MAX_TIMEOUT_MS = 30000


class BridgeProtocolError(RuntimeError):
    """Transport or protocol framing/validation error."""


class BridgeRemoteError(RuntimeError):
    """Structured error returned by the DevBridge Mod."""

    def __init__(self, code: str, message: str, request_id: str = "", raw: dict[str, Any] | None = None) -> None:
        self.code = code
        self.request_id = request_id
        self.raw = raw or {}
        super().__init__(f"[{code}] {message}")


def redact_text(text: str, secrets: Iterable[str] | None = None) -> str:
    """Replace any non-empty secret strings with [REDACTED]."""
    if not text or not secrets:
        return text
    out = text
    for secret in secrets:
        if secret:
            out = out.replace(secret, "[REDACTED]")
    return out


def encode_request_line(
    request_id: str,
    op: str,
    args: dict[str, Any] | None = None,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    load: int | None = None,
    version: int = PROTOCOL_VERSION,
    secrets: Iterable[str] | None = None,
) -> bytes:
    """Serialize one JSONL request line and enforce MaxLineBytes."""
    if timeout_ms <= 0 or timeout_ms > MAX_TIMEOUT_MS:
        raise BridgeProtocolError(f"timeout_ms must be within 1..{MAX_TIMEOUT_MS}")

    payload: dict[str, Any] = {
        "v": version,
        "id": request_id,
        "op": op,
        "args": args if args is not None else {},
        "timeoutMs": timeout_ms,
    }
    if load is not None:
        payload["load"] = load

    raw = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    if len(raw) - 1 > MAX_LINE_BYTES:
        raise BridgeProtocolError(redact_text(f"Request exceeds max line size ({MAX_LINE_BYTES} bytes)", secrets))
    return raw


def recv_jsonl_line(
    sock: socket.socket,
    deadline_monotonic: float,
    max_bytes: int = MAX_LINE_BYTES,
    secrets: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Read a single bounded UTF-8 JSON object line using a monotonic deadline."""
    buf = bytearray()
    while True:
        remaining = deadline_monotonic - time.monotonic()
        if remaining <= 0:
            raise BridgeProtocolError("Timed out waiting for response from bridge.")
        sock.settimeout(remaining)
        try:
            chunk = sock.recv(1)
        except socket.timeout as exc:
            raise BridgeProtocolError("Timed out waiting for response from bridge.") from exc
        except OSError as exc:
            raise BridgeProtocolError(redact_text(f"Socket read failed: {exc}", secrets)) from exc

        if not chunk:
            raise BridgeProtocolError("Connection closed by bridge before completing JSON line.")

        if chunk == b"\n":
            break

        if len(buf) >= max_bytes:
            raise BridgeProtocolError(f"Response exceeded max line size ({max_bytes} bytes).")

        buf.extend(chunk)

    if buf.endswith(b"\r"):
        buf = buf[:-1]

    try:
        text = buf.decode("utf-8")
        obj = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BridgeProtocolError(redact_text(f"Malformed JSONL response: {exc}", secrets)) from exc

    if not isinstance(obj, dict):
        raise BridgeProtocolError("Bridge response root must be a JSON object.")
    return obj

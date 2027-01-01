"""Shared loopback JSONL client used by scripts and thin CLI (supports interleaved push events)."""

from __future__ import annotations

import itertools
import socket
import time
from typing import Any, Callable

from .discovery import ConnectionRecord
from .protocol import (
    DEFAULT_TIMEOUT_MS,
    PROTOCOL_VERSION,
    BridgeProtocolError,
    BridgeRemoteError,
    encode_request_line,
    recv_jsonl_line,
    redact_text,
)


class BridgeClient:
    """Short-lived or multi-step loopback session client for one DevBridge instance."""

    def __init__(
        self,
        record: ConnectionRecord,
        client_name: str = "stardew-devbridge-host",
        connect_timeout_sec: float = 3.0,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        if record.host not in ("127.0.0.1", "localhost"):
            raise BridgeProtocolError("Refusing to connect to non-loopback host.")
        self._record = record
        self._client_name = client_name
        self._connect_timeout_sec = connect_timeout_sec
        self._on_event = on_event
        self._sock: socket.socket | None = None
        self._seq = itertools.count(1)
        self._hello_data: dict[str, Any] | None = None
        self.push_events: list[dict[str, Any]] = []

    @property
    def record(self) -> ConnectionRecord:
        return self._record

    @property
    def hello_data(self) -> dict[str, Any] | None:
        return self._hello_data

    def __enter__(self) -> "BridgeClient":
        self.connect()
        try:
            self.hello()
        except Exception:
            self.close()
            raise
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def connect(self) -> None:
        if self._sock is not None:
            return
        try:
            sock = socket.create_connection(
                (self._record.host, self._record.port),
                timeout=self._connect_timeout_sec,
            )
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._sock = sock
        except OSError as exc:
            raise BridgeProtocolError(
                redact_text(
                    f"Failed to connect to {self._record.host}:{self._record.port}: {exc}",
                    [self._record.get_token_for_auth()],
                )
            ) from exc

    def close(self) -> None:
        sock = self._sock
        self._sock = None
        self._hello_data = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def hello(self, timeout_ms: int = DEFAULT_TIMEOUT_MS) -> dict[str, Any]:
        token = self._record.get_token_for_auth()
        resp = self.request(
            "hello",
            args={
                "instanceId": self._record.instance_id,
                "token": token,
                "clientName": self._client_name,
            },
            timeout_ms=timeout_ms,
        )
        data = resp.get("data")
        if not isinstance(data, dict):
            raise BridgeProtocolError("Invalid hello response data.")
        self._hello_data = data
        return data

    def ping(self, timeout_ms: int = DEFAULT_TIMEOUT_MS) -> dict[str, Any]:
        return self.request("ping", timeout_ms=timeout_ms)

    def status(self, timeout_ms: int = DEFAULT_TIMEOUT_MS, load: int | None = None) -> dict[str, Any]:
        return self.request("status", timeout_ms=timeout_ms, load=load)

    def mods_list(self, timeout_ms: int = DEFAULT_TIMEOUT_MS, load: int | None = None) -> dict[str, Any]:
        return self.request("mods.list", timeout_ms=timeout_ms, load=load)

    def observe(
        self,
        timeout_ms: int = DEFAULT_TIMEOUT_MS,
        load: int | None = None,
        slot_indices: list[int] | None = None,
    ) -> dict[str, Any]:
        args: dict[str, Any] | None = None
        if slot_indices is not None:
            args = {"slotIndices": [int(i) for i in slot_indices]}
        return self.request("observe", args=args, timeout_ms=timeout_ms, load=load)

    def world_nearby(
        self,
        radius_tiles: int = 12,
        max_count: int = 20,
        include_invisible: bool = True,
        load: int | None = None,
        timeout_ms: int = DEFAULT_TIMEOUT_MS,
    ) -> dict[str, Any]:
        return self.request(
            "world.nearby",
            args={"radiusTiles": int(radius_tiles), "maxCount": int(max_count), "includeInvisible": bool(include_invisible)},
            load=load,
            timeout_ms=timeout_ms,
        )

    def world_tile(
        self,
        x: int,
        y: int,
        layers: list[str] | None = None,
        load: int | None = None,
        timeout_ms: int = DEFAULT_TIMEOUT_MS,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {"x": int(x), "y": int(y)}
        if layers is not None:
            args["layers"] = list(layers)
        return self.request("world.tile", args=args, load=load, timeout_ms=timeout_ms)

    def ui_inspect(self, timeout_ms: int = DEFAULT_TIMEOUT_MS, load: int | None = None) -> dict[str, Any]:
        return self.request("ui.inspect", timeout_ms=timeout_ms, load=load)

    def events_since(self, after: int = 0, max_count: int = 200, timeout_ms: int = DEFAULT_TIMEOUT_MS) -> dict[str, Any]:
        return self.request("events.since", args={"after": after, "maxCount": max_count}, timeout_ms=timeout_ms)

    def wait(
        self,
        mode: str = "state",
        player_control: bool | None = True,
        menu_type: str | None = None,
        stable_ticks: int = 3,
        after: int = 0,
        kinds: list[str] | None = None,
        timeout_ms: int = 5000,
        load: int | None = None,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {"mode": mode, "stableTicks": stable_ticks, "after": after}
        if player_control is not None:
            args["playerControl"] = player_control
        if menu_type is not None:
            args["menuType"] = menu_type
        if kinds is not None:
            args["kinds"] = kinds
        # Leave a short socket grace margin so the Mod's structured deadline_exceeded (with lastFacts) arrives first.
        return self.request("wait", args=args, timeout_ms=timeout_ms, load=load, socket_grace_ms=400)

    def trace_start(self, op_id: str, buttons: list[str], timeout_ms: int = DEFAULT_TIMEOUT_MS) -> dict[str, Any]:
        return self.request("trace.start", args={"opId": op_id, "buttons": buttons}, timeout_ms=timeout_ms)

    def trace_stop(self, op_id: str | None = None, reason: str = "done", timeout_ms: int = DEFAULT_TIMEOUT_MS) -> dict[str, Any]:
        args: dict[str, Any] = {"reason": reason}
        if op_id is not None:
            args["opId"] = op_id
        return self.request("trace.stop", args=args, timeout_ms=timeout_ms)

    def op_audit(self, op_id: str | None = None, timeout_ms: int = DEFAULT_TIMEOUT_MS) -> dict[str, Any]:
        args = {"opId": op_id} if op_id is not None else {}
        return self.request("op.audit", args=args, timeout_ms=timeout_ms)

    def op_cancel(self, request_id: str | None = None, op_id: str | None = None, timeout_ms: int = DEFAULT_TIMEOUT_MS) -> dict[str, Any]:
        args: dict[str, Any] = {}
        if request_id is not None:
            args["requestId"] = request_id
        if op_id is not None:
            args["opId"] = op_id
        return self.request("op.cancel", args=args, timeout_ms=timeout_ms)

    def auth_status(self, timeout_ms: int = DEFAULT_TIMEOUT_MS) -> dict[str, Any]:
        return self.request("auth.status", timeout_ms=timeout_ms)

    def auth_revoke(self, reason: str = "client_revoked", timeout_ms: int = DEFAULT_TIMEOUT_MS) -> dict[str, Any]:
        return self.request("auth.revoke", args={"reason": reason}, timeout_ms=timeout_ms)

    def input_cursor_move(
        self,
        op_id: str,
        x: int,
        y: int,
        space: str = "raw",
        load: int = 0,
        expected_layout_id: str | None = None,
        expected_menu_type: str | None = None,
        expected_menu_chain: list[str] | None = None,
        expected_active_tab: int | None = None,
        timeout_ms: int = DEFAULT_TIMEOUT_MS,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {"opId": op_id, "x": int(x), "y": int(y), "space": space}
        if expected_layout_id is not None:
            args["expectedLayoutId"] = expected_layout_id
        if expected_menu_type is not None:
            args["expectedMenuType"] = expected_menu_type
        if expected_menu_chain is not None:
            args["expectedMenuChain"] = list(expected_menu_chain)
        if expected_active_tab is not None:
            args["expectedActiveTab"] = int(expected_active_tab)
        return self.request("input.cursor_move", args=args, load=load, timeout_ms=timeout_ms, socket_grace_ms=400)

    def input_arm(
        self,
        op_id: str,
        action: str,
        button: str,
        load: int = 0,
        expected_layout_id: str | None = None,
        expected_menu_type: str | None = None,
        expected_menu_chain: list[str] | None = None,
        expected_active_tab: int | None = None,
        timeout_ms: int = DEFAULT_TIMEOUT_MS,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {"opId": op_id, "action": action, "button": button}
        if expected_layout_id is not None:
            args["expectedLayoutId"] = expected_layout_id
        if expected_menu_type is not None:
            args["expectedMenuType"] = expected_menu_type
        if expected_menu_chain is not None:
            args["expectedMenuChain"] = list(expected_menu_chain)
        if expected_active_tab is not None:
            args["expectedActiveTab"] = int(expected_active_tab)
        return self.request("input.arm", args=args, load=load, timeout_ms=timeout_ms)

    def input_finish(
        self,
        op_id: str,
        submitted: bool,
        reason: str = "finished",
        load: int | None = None,
        timeout_ms: int = DEFAULT_TIMEOUT_MS,
    ) -> dict[str, Any]:
        return self.request(
            "input.finish",
            args={"opId": op_id, "submitted": bool(submitted), "reason": reason},
            load=load,
            timeout_ms=timeout_ms,
        )

    def wait_for_push_event(
        self,
        op_id: str,
        event_name: str = "target_press_observed",
        timeout_sec: float = 0.5,
    ) -> dict[str, Any] | None:
        """Poll socket for a matching server-pushed event frame without dropping other frames."""
        for ev in self.push_events:
            if ev.get("event") == event_name and ev.get("opId") == op_id:
                return ev
        if self._sock is None:
            return None

        deadline = time.monotonic() + timeout_sec
        secrets = (self._record.get_token_for_auth(),)
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                frame = recv_jsonl_line(self._sock, deadline_monotonic=deadline, secrets=secrets)
            except BridgeProtocolError:
                return None
            if "event" in frame and "id" not in frame:
                self.push_events.append(frame)
                if self._on_event is not None:
                    self._on_event(frame)
                if frame.get("event") == event_name and frame.get("opId") == op_id:
                    return frame
        return None

    def request(
        self,
        op: str,
        args: dict[str, Any] | None = None,
        timeout_ms: int = DEFAULT_TIMEOUT_MS,
        load: int | None = None,
        request_id: str | None = None,
        version: int = PROTOCOL_VERSION,
        socket_grace_ms: int = 0,
    ) -> dict[str, Any]:
        if self._sock is None:
            raise BridgeProtocolError("Client is not connected.")

        req_id = request_id or f"r{next(self._seq)}"
        token = self._record.get_token_for_auth()
        secrets = (token,)
        line = encode_request_line(
            request_id=req_id,
            op=op,
            args=args,
            timeout_ms=timeout_ms,
            load=load,
            version=version,
            secrets=secrets,
        )

        deadline = time.monotonic() + ((timeout_ms + max(0, socket_grace_ms)) / 1000.0)
        try:
            self._sock.settimeout(max(0.05, deadline - time.monotonic()))
            self._sock.sendall(line)
        except OSError as exc:
            raise BridgeProtocolError(redact_text(f"Socket send failed: {exc}", secrets)) from exc

        while True:
            resp = recv_jsonl_line(self._sock, deadline_monotonic=deadline, secrets=secrets)
            # Server-pushed event frames carry "event" and no "id"; record and keep waiting for response.
            if "event" in resp and "id" not in resp:
                self.push_events.append(resp)
                if self._on_event is not None:
                    self._on_event(resp)
                continue
            break

        if resp.get("id") not in (req_id, ""):
            raise BridgeProtocolError(
                f"Response ID mismatch: expected {req_id!r}, got {resp.get('id')!r}."
            )

        status = resp.get("status")
        if status == "error":
            err = resp.get("error") or {}
            code = str(err.get("code", "unknown_error"))
            msg = redact_text(str(err.get("message", "Unknown remote error")), secrets)
            raise BridgeRemoteError(code=code, message=msg, request_id=req_id, raw=resp)

        if status != "ok":
            raise BridgeProtocolError(f"Unexpected response status: {status!r}")

        return resp

"""Offline tests for P1-A1 protocol, discovery, loopback peer, and CLI redaction."""

from __future__ import annotations

import io
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

from stardew_devbridge.cli import main as cli_main
from stardew_devbridge.client import BridgeClient
from stardew_devbridge.discovery import ConnectionRecord, discover_instances
from stardew_devbridge.protocol import (
    MAX_LINE_BYTES,
    PROTOCOL_VERSION,
    BridgeProtocolError,
    BridgeRemoteError,
    encode_request_line,
)


class _MockBridgeServer:
    """Minimal loopback JSONL peer enforcing the A1 contract."""

    def __init__(self, instance_id: str, log_tag: str, token: str, delay_ms: int = 0) -> None:
        self.instance_id = instance_id
        self.log_tag = log_tag
        self.token = token
        self.delay_ms = delay_ms
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(4)
        self.port = self._sock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        self._sock.settimeout(0.1)
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        authed = False
        with conn:
            buf = bytearray()
            while not self._stop.is_set():
                try:
                    data = conn.recv(1024)
                except OSError:
                    break
                if not data:
                    break
                buf.extend(data)
                while b"\n" in buf:
                    raw_line, _, rest = buf.partition(b"\n")
                    buf = bytearray(rest)
                    if len(raw_line) > MAX_LINE_BYTES:
                        self._send(conn, {"id": "", "status": "error", "error": {"code": "message_too_large", "message": "too large"}})
                        return
                    try:
                        req = json.loads(raw_line.decode("utf-8"))
                    except Exception:
                        self._send(conn, {"id": "", "status": "error", "error": {"code": "invalid_request", "message": "bad json"}})
                        continue
                    req_id = req.get("id", "")
                    if req.get("v") != PROTOCOL_VERSION:
                        self._send(conn, {"id": req_id, "status": "error", "error": {"code": "protocol_mismatch", "message": "bad version"}})
                        continue
                    op = req.get("op")
                    if op == "hello":
                        args = req.get("args") or {}
                        if args.get("instanceId") != self.instance_id:
                            self._send(conn, {"id": req_id, "status": "error", "error": {"code": "instance_mismatch", "message": "wrong instance"}})
                            return
                        if args.get("token") != self.token:
                            self._send(conn, {"id": req_id, "status": "error", "error": {"code": "auth_failed", "message": "auth failed"}})
                            return
                        authed = True
                        self._send(conn, {"id": req_id, "status": "ok", "data": {"instanceId": self.instance_id, "logTag": self.log_tag, "readOnly": True}})
                        continue
                    if not authed:
                        self._send(conn, {"id": req_id, "status": "error", "error": {"code": "auth_required", "message": "auth required"}})
                        continue
                    if self.delay_ms > 0:
                        time.sleep(self.delay_ms / 1000.0)
                    if op == "ping":
                        self._send(conn, {"id": req_id, "status": "ok", "tick": 10, "data": {"pong": True}})
                    elif op == "status":
                        self._send(conn, {"id": req_id, "status": "ok", "tick": 10, "data": {"instanceId": self.instance_id, "logTag": self.log_tag, "readOnly": True}})
                    elif op and op.startswith("input."):
                        self._send(conn, {"id": req_id, "status": "error", "error": {"code": "read_only_rejected", "message": "read-only"}})
                    else:
                        self._send(conn, {"id": req_id, "status": "error", "error": {"code": "unknown_op", "message": "unknown"}})

    @staticmethod
    def _send(conn: socket.socket, obj: dict[str, object]) -> None:
        conn.sendall((json.dumps(obj) + "\n").encode("utf-8"))

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=1.0)


def _make_record(port: int, instance_id: str, log_tag: str, token: str) -> ConnectionRecord:
    return ConnectionRecord(
        file_path=Path("instance-mock.json"),
        protocol_version=PROTOCOL_VERSION,
        instance_id=instance_id,
        log_tag=log_tag,
        pid=os.getpid(),
        process_start_time_utc=datetime.now(timezone.utc).isoformat(),
        host="127.0.0.1",
        port=port,
        _token=token,
        bridge_version="0.1.0",
        created_at_utc=datetime.now(timezone.utc).isoformat(),
        state="live_candidate",
        reason="ok",
    )


class TestA1ProtocolAndClient(unittest.TestCase):
    def test_valid_session_and_rejections(self) -> None:
        secret = "secret-token-a1-abcdef0123456789"
        peer = _MockBridgeServer("inst-a1", "logtag-a1", secret)
        try:
            rec = _make_record(peer.port, "inst-a1", "logtag-a1", secret)
            self.assertNotIn(secret, repr(rec))
            self.assertNotIn("token", rec.to_safe_dict())

            with BridgeClient(rec) as client:
                self.assertTrue(client.ping()["data"]["pong"])
                self.assertEqual("inst-a1", client.status()["data"]["instanceId"])

                with self.assertRaises(BridgeRemoteError) as cm_ro:
                    client.request("input.press", args={})
                self.assertEqual("read_only_rejected", cm_ro.exception.code)

                with self.assertRaises(BridgeRemoteError) as cm_unk:
                    client.request("bogus.op")
                self.assertEqual("unknown_op", cm_unk.exception.code)

                with self.assertRaises(BridgeRemoteError) as cm_ver:
                    client.request("ping", version=2)
                self.assertEqual("protocol_mismatch", cm_ver.exception.code)
        finally:
            peer.close()

    def test_wrong_token_and_instance_mismatch(self) -> None:
        secret = "secret-token-real-999999"
        peer = _MockBridgeServer("inst-real", "tag-real", secret)
        try:
            bad_tok = _make_record(peer.port, "inst-real", "tag-real", "wrong-tok")
            with self.assertRaises(BridgeRemoteError) as cm1:
                with BridgeClient(bad_tok):
                    pass
            self.assertEqual("auth_failed", cm1.exception.code)
            self.assertNotIn(secret, str(cm1.exception))
            self.assertNotIn("wrong-tok", str(cm1.exception))

            bad_inst = _make_record(peer.port, "inst-other", "tag-real", secret)
            with self.assertRaises(BridgeRemoteError) as cm2:
                with BridgeClient(bad_inst):
                    pass
            self.assertEqual("instance_mismatch", cm2.exception.code)
        finally:
            peer.close()

    def test_deadline_and_size_limit(self) -> None:
        with self.assertRaises(BridgeProtocolError):
            encode_request_line("r1", "ping", args={"big": "x" * (MAX_LINE_BYTES + 10)})

        peer = _MockBridgeServer("inst-slow", "tag-slow", "tok-slow", delay_ms=250)
        try:
            rec = _make_record(peer.port, "inst-slow", "tag-slow", "tok-slow")
            with BridgeClient(rec) as client:
                with self.assertRaises(BridgeProtocolError):
                    client.request("ping", timeout_ms=60)
        finally:
            peer.close()

    def test_discovery_filters_stale_records_and_cli_never_leaks_token(self) -> None:
        secret = "secret-never-print-me-7777"
        now = datetime.now(timezone.utc)
        peer = _MockBridgeServer("live1", "taglive1", secret)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                live_file = tmp_path / "instance-100-live1.json"
                dead_file = tmp_path / "instance-200-dead2.json"
                mismatch_file = tmp_path / "instance-300-reused3.json"

                live_file.write_text(
                    json.dumps({
                        "protocolVersion": 1,
                        "instanceId": "live1",
                        "logTag": "taglive1",
                        "pid": 100,
                        "processStartTimeUtc": now.isoformat(),
                        "host": "127.0.0.1",
                        "port": peer.port,
                        "token": secret,
                        "bridgeVersion": "0.1.0",
                        "createdAtUtc": now.isoformat(),
                    }),
                    encoding="utf-8",
                )
                dead_file.write_text(
                    json.dumps({
                        "protocolVersion": 1,
                        "instanceId": "dead2",
                        "logTag": "tagdead2",
                        "pid": 200,
                        "processStartTimeUtc": now.isoformat(),
                        "host": "127.0.0.1",
                        "port": 59999,
                        "token": "dead-secret",
                        "bridgeVersion": "0.1.0",
                        "createdAtUtc": now.isoformat(),
                    }),
                    encoding="utf-8",
                )
                mismatch_file.write_text(
                    json.dumps({
                        "protocolVersion": 1,
                        "instanceId": "reused3",
                        "logTag": "tagreused3",
                        "pid": 300,
                        "processStartTimeUtc": (now - timedelta(hours=2)).isoformat(),
                        "host": "127.0.0.1",
                        "port": 59998,
                        "token": "reused-secret",
                        "bridgeVersion": "0.1.0",
                        "createdAtUtc": now.isoformat(),
                    }),
                    encoding="utf-8",
                )

                def fake_probe(pid: int) -> tuple[bool, datetime | None]:
                    if pid == 100:
                        return True, now
                    if pid == 200:
                        return False, None
                    return True, now

                live_only = discover_instances(tmp_path, include_stale=False, process_probe=fake_probe)
                self.assertEqual(["live1"], [r.instance_id for r in live_only])

                all_recs = discover_instances(tmp_path, include_stale=True, process_probe=fake_probe)
                reasons = {r.instance_id: (r.state, r.reason) for r in all_recs}
                self.assertEqual(("live_candidate", "ok"), reasons["live1"])
                self.assertEqual(("stale", "process_not_alive"), reasons["dead2"])
                self.assertEqual(("stale", "process_start_time_mismatch"), reasons["reused3"])

                # CLI refuses --token flag
                out = io.StringIO()
                err = io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    rc = cli_main(["--runtime-dir", str(tmp_path), "discover", "--token", secret])
                self.assertEqual(2, rc)
                self.assertNotIn(secret, out.getvalue())
                self.assertNotIn(secret, err.getvalue())

                # CLI discover output never contains token
                out2 = io.StringIO()
                with redirect_stdout(out2):
                    rc2 = cli_main(["--runtime-dir", str(tmp_path), "discover", "--include-stale"])
                self.assertEqual(0, rc2)
                self.assertNotIn(secret, out2.getvalue())
                self.assertNotIn("dead-secret", out2.getvalue())
                self.assertNotIn("reused-secret", out2.getvalue())
        finally:
            peer.close()


if __name__ == "__main__":
    unittest.main()

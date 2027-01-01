"""Offline tests for P1-D1 short move, hotbar two-slot round-trip, direction/slot bindings, and CLI."""

from __future__ import annotations

import io
import json
import os
import socket
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

from stardew_devbridge.cli import main as cli_main
from stardew_devbridge.client import BridgeClient
from stardew_devbridge.discovery import ConnectionRecord
from stardew_devbridge.input_actions import HostSendRecorder, ImeWindowState, WindowsInputExecutor
from stardew_devbridge.protocol import PROTOCOL_VERSION
from stardew_devbridge.scenarios import run_hotbar_switch_roundtrip, select_direction_key, select_slot_key
from stardew_devbridge.window_capture import GameWindowInfo


class _MockD1Server:
    def __init__(self, consume_on_switch: bool = False) -> None:
        self.instance_id = "inst-d1"
        self.log_tag = "tag-d1"
        self.token = "tok-d1-secret"
        self.load_gen = 1
        self.game_ticks = 100
        self.px = 500.0
        self.py = 600.0
        self.facing = 2
        self.current_slot = 5
        self.consume_on_switch = consume_on_switch
        self.slots: dict[int, dict[str, object]] = {
            5: {"slotIndex": 5, "status": "item", "qualifiedItemId": "(O)771", "stack": 15, "isTool": False},
            10: {"slotIndex": 10, "status": "item", "qualifiedItemId": "(O)18", "stack": 2, "isTool": False},
        }
        self.slot_bindings = [[f"D{i}"] for i in range(1, 10)] + [["D0"], ["OemMinus"], ["OemPlus"]]
        self.move_bindings = {"up": ["W"], "down": ["S"], "left": ["A"], "right": ["D"]}
        self.seen_ops: set[str] = set()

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
        with conn:
            buf = bytearray()
            while not self._stop.is_set():
                try:
                    data = conn.recv(4096)
                except OSError:
                    break
                if not data:
                    break
                buf.extend(data)
                while b"\n" in buf:
                    raw, _, rest = buf.partition(b"\n")
                    buf = bytearray(rest)
                    req = json.loads(raw.decode("utf-8"))
                    op, rid, args = req["op"], req["id"], req.get("args") or {}
                    if op == "hello":
                        self._send(conn, {"id": rid, "status": "ok", "data": {"instanceId": self.instance_id, "logTag": self.log_tag, "loadGeneration": self.load_gen}})
                    elif op == "observe":
                        watched = [self.slots[i] for i in (args.get("slotIndices") or []) if i in self.slots]
                        held = self.slots.get(self.current_slot)
                        self._send(conn, {
                            "id": rid, "status": "ok",
                            "data": {
                                "location": {"name": "Town"},
                                "gameTicks": self.game_ticks,
                                "moveBindings": self.move_bindings,
                                "inventorySlotBindings": self.slot_bindings,
                                "player": {
                                    "pixelX": self.px, "pixelY": self.py, "facingDirection": self.facing,
                                    "usingTool": False, "currentToolIndex": self.current_slot,
                                    "effectiveHeldItem": held, "watchedSlots": watched,
                                },
                            },
                        })
                    elif op == "ui.inspect":
                        self.game_ticks += 3
                        self._send(conn, {"id": rid, "status": "ok", "data": {"isActiveWindow": True, "hasKeyboardFocus": True, "gameTicks": self.game_ticks}})
                    elif op == "input.arm":
                        if args["opId"] in self.seen_ops:
                            self._send(conn, {"id": rid, "status": "error", "error": {"code": "duplicate_request", "message": "dup"}})
                        else:
                            self.seen_ops.add(args["opId"])
                            self._send(conn, {"id": rid, "status": "ok", "data": {"opId": args["opId"], "gameTicks": self.game_ticks}})
                            self._send(conn, {"event": "target_press_observed", "opId": args["opId"], "button": args["button"], "seq": 1})
                    elif op == "op.audit":
                        self._send(conn, {"id": rid, "status": "ok", "data": {"audit": {"opId": args.get("opId"), "heldGameTicks": 6, "samples": [{"seq": 1, "stage": "button_pressed", "suppressed": False}, {"seq": 2, "stage": "update_ticked_visible", "gameVisibleDown": True}, {"seq": 3, "stage": "button_released", "suppressed": False}, {"seq": 4, "stage": "update_ticked_visible", "gameVisibleDown": False}]}}})
                    elif op == "input.finish":
                        op_id = args["opId"]
                        if "mv" in op_id:
                            self.px += 42.0
                            self.facing = 1
                        elif op_id.endswith("-to-b"):
                            self.current_slot = 10
                            if self.consume_on_switch:
                                self.slots[10] = {**self.slots[10], "stack": 1}
                        elif op_id.endswith("-to-a"):
                            self.current_slot = 5
                        self._send(conn, {"id": rid, "status": "ok", "data": {"opId": op_id, "stopped": True, "audit": {"opId": op_id, "heldGameTicks": 6, "samples": [{"seq": 1, "stage": "button_pressed", "suppressed": False}, {"seq": 2, "stage": "update_ticked_visible", "gameVisibleDown": True}, {"seq": 3, "stage": "button_released", "suppressed": False}, {"seq": 4, "stage": "update_ticked_visible", "gameVisibleDown": False}]}}})
                    else:
                        self._send(conn, {"id": rid, "status": "error", "error": {"code": "unknown_op", "message": op}})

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


class TestD1WorldMoveHotbar(unittest.TestCase):
    def test_bindings_helpers(self) -> None:
        self.assertEqual("Right", select_direction_key({"right": ["Right"]}, "right"))
        self.assertEqual("D", select_direction_key(None, "right"))
        self.assertEqual("OemMinus", select_slot_key([["D1"]] * 10 + [["OemMinus"], ["OemPlus"]], 10))
        self.assertEqual("OemPlus", select_slot_key([["D1"]] * 10 + [["OemMinus"], ["OemPlus"]], 11))

    def test_move_short_caps_ime_and_normal_hotbar_and_consume_detection(self) -> None:
        srv = _MockD1Server()
        try:
            now = datetime.now(timezone.utc)
            rec = ConnectionRecord(Path("d1.json"), PROTOCOL_VERSION, srv.instance_id, srv.log_tag, os.getpid(), now.isoformat(), "127.0.0.1", srv.port, srv.token, "0.1.0", now.isoformat(), "live_candidate", "ok")
            win = GameWindowInfo(100, os.getpid(), True, True, False, 0, 0, 1280, 720, 96)
            recorder = HostSendRecorder()
            os_state: dict[str, bool] = {}

            def fake_send(btn: str, down: bool) -> bool:
                os_state[btn] = down
                return True

            with BridgeClient(rec) as client:
                ex = WindowsInputExecutor(
                    client=client, recorder=recorder, sender=fake_send,
                    os_down_probe=lambda b: os_state.get(b, False),
                    fg_probe=lambda: (win.hwnd, win.pid), cursor_pid_probe=lambda: win.pid,
                    window_finder=lambda pid, start=None: win, process_probe=lambda pid: (True, now),
                    ime_probe=lambda _hwnd: ImeWindowState(True, 0x04090409, 0x0409, False, 0x0, False),
                )
                # Caps rejected with 0 sends.
                self.assertEqual("invalid_field", ex.move_short("mv-bad1", "D", load=1, duration_ms=5000)["error"]["code"])
                self.assertEqual("invalid_field", ex.move_short("mv-bad2", "D", load=1, max_ticks=100)["error"]["code"])
                self.assertEqual(0, recorder.count)

                # Normal short move.
                mv = ex.move_short("mv-ok", "D", load=1, duration_ms=120, max_ticks=6, settle_ms=0, expected_direction=1)
                self.assertTrue(mv["ok"])
                self.assertEqual(42.0, mv["dxTotal"])
                self.assertEqual(0.0, mv["driftDx"])
                self.assertTrue(mv["releaseEvaluation"]["releaseConfirmed"])
                self.assertEqual(2, recorder.count)

                # Hotbar round-trip 5 -> 10 (OemMinus) -> 5 (D6) unchanged.
                hb = run_hotbar_switch_roundtrip(client, ex, 5, 10, load=1, op_prefix="hb1")
                self.assertTrue(hb["ok"])
                self.assertEqual({"slotA": "D6", "slotB": "OemMinus"}, hb["bindingsUsed"])
                self.assertTrue(hb["checks"]["itemsUnchanged"])

                # Cancel before submit -> 0 sends.
                ev = threading.Event()
                ev.set()
                c0 = recorder.count
                mv_c = ex.move_short("mv-cancel", "A", load=1, cancel_event=ev)
                self.assertEqual("cancelled_before_submit", mv_c["status"])
                self.assertEqual(c0, recorder.count)

                # IME Chinese blocks move_short with 0 sends.
                ex_cn = WindowsInputExecutor(
                    client=client, recorder=recorder, sender=fake_send,
                    os_down_probe=lambda b: os_state.get(b, False),
                    fg_probe=lambda: (win.hwnd, win.pid), cursor_pid_probe=lambda: win.pid,
                    window_finder=lambda pid, start=None: win, process_probe=lambda pid: (True, now),
                    ime_probe=lambda _hwnd: ImeWindowState(True, 0x08040804, 0x0804, True, 0x1, True),
                )
                r_cn = ex_cn.move_short("mv-ime", "D", load=1)
                self.assertEqual("ime_active", r_cn["error"]["code"])
                self.assertEqual(c0, recorder.count)
        finally:
            srv.close()

        # Detect unexpected item consumption during hotbar switch.
        srv2 = _MockD1Server(consume_on_switch=True)
        try:
            now = datetime.now(timezone.utc)
            rec = ConnectionRecord(Path("d1.json"), PROTOCOL_VERSION, srv2.instance_id, srv2.log_tag, os.getpid(), now.isoformat(), "127.0.0.1", srv2.port, srv2.token, "0.1.0", now.isoformat(), "live_candidate", "ok")
            win = GameWindowInfo(100, os.getpid(), True, True, False, 0, 0, 1280, 720, 96)
            os_state2: dict[str, bool] = {}
            with BridgeClient(rec) as client:
                ex2 = WindowsInputExecutor(
                    client=client, sender=lambda b, d: (os_state2.__setitem__(b, d) or True),
                    os_down_probe=lambda b: os_state2.get(b, False),
                    fg_probe=lambda: (win.hwnd, win.pid), cursor_pid_probe=lambda: win.pid,
                    window_finder=lambda pid, start=None: win, process_probe=lambda pid: (True, now),
                    ime_probe=lambda _hwnd: ImeWindowState(True, 0x04090409, 0x0409, False, 0x0, False),
                )
                hb_bad = run_hotbar_switch_roundtrip(client, ex2, 5, 10, load=1, op_prefix="hb2")
                self.assertFalse(hb_bad["ok"])
                self.assertFalse(hb_bad["checks"]["itemsUnchanged"])
        finally:
            srv2.close()

    def test_cli_scroll_requires_explicit_args_and_probe_remains_rejected(self) -> None:
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            with self.assertRaises(SystemExit) as cm:
                cli_main(["scroll"])
        self.assertEqual(2, cm.exception.code)

        out2 = io.StringIO()
        err2 = io.StringIO()
        with redirect_stdout(out2), redirect_stderr(err2):
            with self.assertRaises(SystemExit) as cm2:
                cli_main(["probe.smapi_press"])
        self.assertEqual(2, cm2.exception.code)


if __name__ == "__main__":
    unittest.main()

"""Offline tests for P1-C2 snapshot diff, binding selection, vanilla round-trip, and resize rejection."""

from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path

from stardew_devbridge.client import BridgeClient
from stardew_devbridge.diff import diff_observe_snapshots
from stardew_devbridge.discovery import ConnectionRecord
from stardew_devbridge.input_actions import HostSendRecorder, ImeWindowState, WindowsInputExecutor
from stardew_devbridge.protocol import PROTOCOL_VERSION
from stardew_devbridge.scenarios import run_vanilla_menu_roundtrip, select_menu_keys
from stardew_devbridge.window_capture import GameWindowInfo


class _MockC2Server:
    def __init__(self, start_tab: int = 0, menu_bindings: list[str] | None = None, log_tag: str = "tag-c2") -> None:
        self.instance_id = "inst-c2"
        self.log_tag = log_tag
        self.token = "tok-c2-secret-abcdef"
        self.load_gen = 1
        self.start_tab = start_tab
        self.current_tab = start_tab
        self.menu_open = False
        self.menu_instance_id = 1
        self.menu_bindings = menu_bindings if menu_bindings is not None else ["Escape", "E"]
        self.seen_ops: set[str] = set()
        self.page_types = {0: "StardewValley.Menus.InventoryPage", 1: "StardewValley.Menus.SkillsPage"}
        self.mutate_instance_on_resize = False

        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(4)
        self.port = self._sock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _layout_id(self) -> str:
        if not self.menu_open:
            return "world-layout"
        return f"gm-inst-{self.menu_instance_id}"

    def _ui_snap(self) -> dict[str, object]:
        if not self.menu_open:
            return {
                "layoutId": self._layout_id(), "menuChain": [], "activeTab": None,
                "isActiveWindow": True, "hasKeyboardFocus": True, "drawSeq": 10, "menuDrawSeq": 0,
            }
        return {
            "layoutId": self._layout_id(),
            "menuChain": [{"type": "StardewValley.Menus.GameMenu", "x": 200, "y": 20, "width": 880, "height": 680, "instanceId": self.menu_instance_id}],
            "activeTab": self.current_tab,
            "isActiveWindow": True,
            "hasKeyboardFocus": True,
            "drawSeq": 20,
            "menuDrawSeq": 5,
            "vanillaGameMenu": {
                "menuInstanceId": self.menu_instance_id,
                "currentTab": self.current_tab,
                "currentPageType": self.page_types[self.current_tab],
                "invisible": False,
                "forcePreventClose": False,
                "hasChildMenu": False,
                "tabs": [
                    {"index": 0, "name": "inventory", "resolvedTabNumber": 0, "boundsUi": {"x": 264, "y": 36, "width": 64, "height": 64}, "visibleBoundsUi": {"x": 264, "y": 36, "width": 64, "height": 64}, "isVisible": True, "isPartiallyClipped": False, "safeClickUi": {"x": 296, "y": 68}, "rejectReason": None},
                    {"index": 1, "name": "skills", "resolvedTabNumber": 1, "boundsUi": {"x": 328, "y": 36, "width": 64, "height": 64}, "visibleBoundsUi": {"x": 328, "y": 36, "width": 64, "height": 64}, "isVisible": True, "isPartiallyClipped": False, "safeClickUi": {"x": 360, "y": 68}, "rejectReason": None},
                ],
            },
        }

    def _observe_snap(self) -> dict[str, object]:
        slot = {"slotIndex": 0, "status": "item", "qualifiedItemId": "(T)Axe", "stack": 1, "isTool": True, "isTemporaryItem": False, "itemStowed": False, "legacyUnmigrated": False}
        return {
            "phase": "in_world", "isWorldReady": True, "loadGeneration": self.load_gen,
            "location": {"name": "FarmHouse", "displayName": "HH"},
            "player": {"tileX": 9, "tileY": 9, "facingDirection": 1, "usingTool": False, "currentToolIndex": 0, "selectedSlot": slot, "effectiveHeldItem": slot},
            "menu": {"activeMenuType": "StardewValley.Menus.GameMenu" if self.menu_open else None},
            "menuBindings": self.menu_bindings,
        }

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
                    elif op == "status":
                        self._send(conn, {"id": rid, "status": "ok", "data": {"loadGeneration": self.load_gen, "isWorldReady": True}})
                    elif op == "observe":
                        self._send(conn, {"id": rid, "status": "ok", "data": self._observe_snap()})
                    elif op == "ui.inspect":
                        self._send(conn, {"id": rid, "status": "ok", "data": self._ui_snap()})
                    elif op == "wait":
                        self._send(conn, {"id": rid, "status": "ok", "data": {"mode": "state", "playerControl": not self.menu_open, "stableTicks": 3, "blockers": []}})
                    elif op == "input.cursor_move":
                        if args.get("expectedLayoutId") and args.get("expectedLayoutId") != self._layout_id():
                            self._send(conn, {"id": rid, "status": "error", "error": {"code": "stale_target", "message": "layout_id_mismatch"}})
                        else:
                            snap = self._ui_snap()
                            snap.update({"mouseRawX": args["x"], "mouseRawY": args["y"], "mouseUiX": args["x"], "mouseUiY": args["y"]})
                            self._send(conn, {"id": rid, "status": "ok", "data": snap})
                    elif op == "input.arm":
                        if args.get("expectedLayoutId") and args.get("expectedLayoutId") != self._layout_id():
                            self._send(conn, {"id": rid, "status": "error", "error": {"code": "stale_target", "message": "layout_id_mismatch"}})
                        elif args["opId"] in self.seen_ops:
                            self._send(conn, {"id": rid, "status": "error", "error": {"code": "duplicate_request", "message": "dup"}})
                        else:
                            self.seen_ops.add(args["opId"])
                            self._send(conn, {"id": rid, "status": "ok", "data": {"opId": args["opId"], "layoutId": self._layout_id(), "activeTab": self.current_tab, "menuChain": self._ui_snap()["menuChain"]}})
                            self._send(conn, {"event": "target_press_observed", "opId": args["opId"], "button": args["button"], "seq": 5})
                    elif op == "op.audit":
                        self._send(conn, {"id": rid, "status": "ok", "data": {"audit": {"opId": args.get("opId"), "heldGameTicks": 1, "samples": [{"seq": 5, "stage": "button_pressed", "suppressed": False}, {"seq": 6, "stage": "update_ticked_visible", "gameVisibleDown": True}, {"seq": 7, "stage": "button_released", "suppressed": False}, {"seq": 8, "stage": "update_ticked_visible", "gameVisibleDown": False}]}}})
                    elif op == "input.finish":
                        op_id = args["opId"]
                        if op_id.endswith("-open"):
                            self.menu_open = True
                            self.current_tab = self.start_tab
                        elif op_id.endswith("-close"):
                            self.menu_open = False
                        elif "-preswitch-" in op_id:
                            self.current_tab = 0
                        elif op_id.endswith("-click-skills") or op_id.endswith("-res-ok"):
                            self.current_tab = 1
                        self._send(conn, {"id": rid, "status": "ok", "data": {"opId": op_id, "stopped": True, "audit": {"opId": op_id, "heldGameTicks": 1, "samples": [{"seq": 5, "stage": "button_pressed", "suppressed": False}, {"seq": 6, "stage": "update_ticked_visible", "gameVisibleDown": True}, {"seq": 7, "stage": "button_released", "suppressed": False}, {"seq": 8, "stage": "update_ticked_visible", "gameVisibleDown": False}]}}})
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


class TestC2VanillaRoundtrip(unittest.TestCase):
    def test_select_menu_keys_and_diff(self) -> None:
        self.assertEqual(("E", "Escape"), select_menu_keys(["Escape", "E"]))
        self.assertEqual(("Tab", "Escape"), select_menu_keys(["Tab", "Escape"]))
        self.assertEqual(("I", "I"), select_menu_keys(["I"]))

        s1 = {"location": {"name": "FarmHouse"}, "menu": {"activeMenuType": None}, "player": {"currentToolIndex": 0, "usingTool": False, "selectedSlot": {"slotIndex": 0, "status": "item", "qualifiedItemId": "(O)388", "stack": 10}, "effectiveHeldItem": {"slotIndex": 0, "status": "item", "qualifiedItemId": "(O)388", "stack": 10}}}
        s2 = json.loads(json.dumps(s1))
        self.assertTrue(diff_observe_snapshots(s1, s2)["inventoryAndToolUnchanged"])

        s2["player"]["selectedSlot"]["stack"] = 9
        d = diff_observe_snapshots(s1, s2)
        self.assertFalse(d["inventoryAndToolUnchanged"])
        self.assertEqual("player.selectedSlot", d["unexpectedChanges"][0]["field"])

    def _run_with_server(self, server: _MockC2Server, log_dir: Path) -> tuple[dict[str, object], HostSendRecorder]:
        now = datetime.now(timezone.utc)
        rec = ConnectionRecord(
            file_path=Path("inst-c2.json"), protocol_version=PROTOCOL_VERSION,
            instance_id=server.instance_id, log_tag=server.log_tag, pid=os.getpid(),
            process_start_time_utc=now.isoformat(), host="127.0.0.1", port=server.port,
            _token=server.token, bridge_version="0.1.0", created_at_utc=now.isoformat(),
            state="live_candidate", reason="ok",
        )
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
            res = run_vanilla_menu_roundtrip(
                client=client, executor=ex, output_png=log_dir / "skills.png", log_dir=log_dir,
                window_finder=lambda pid, start=None: win,
                capturer=lambda c, w, out: {"ok": True, "outputPath": str(out)},
            )
        return res, recorder

    def test_roundtrip_normal_and_preswitch_from_skills_and_log_segmentation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            log_file = log_dir / "SMAPI-latest.txt"
            log_file.write_text(
                "[10:00:00 ERROR game] startup err\n"
                "[10:00:01 INFO StardewDevBridge.Mod] SDB-INSTANCE:tag-c2\n"
                "[10:00:02 INFO StardewDevBridge.Mod] SDB-READY:tag-c2:tick=0\n"
                "[10:00:03 ERROR game] pre-op err\n",
                encoding="utf-8",
            )

            srv1 = _MockC2Server(start_tab=0)
            try:
                res, rec = self._run_with_server(srv1, log_dir)
                self.assertTrue(res["ok"])
                self.assertFalse(res["preSwitchFromSkills"])
                self.assertEqual(0, res["navigationScreenshotCount"])
                self.assertEqual(1, res["keyScreenshotCount"])
                self.assertEqual(6, rec.count)  # open + click skills + close
                self.assertEqual(1, res["logDelta"]["startupErrorCount"])
                self.assertEqual(1, res["logDelta"]["preOpErrorCount"])
                self.assertEqual(0, res["logDelta"]["opDeltaErrorCount"])
            finally:
                srv1.close()

            # Already on Skills tab -> must pre-switch to inventory, then click skills!
            srv2 = _MockC2Server(start_tab=1)
            try:
                res2, rec2 = self._run_with_server(srv2, log_dir)
                self.assertTrue(res2["ok"])
                self.assertTrue(res2["preSwitchFromSkills"])
                self.assertEqual(8, rec2.count)  # open + preswitch inventory + click skills + close
            finally:
                srv2.close()

    def test_same_type_same_page_resize_rejects_stale_target_with_zero_send(self) -> None:
        srv = _MockC2Server(start_tab=0)
        srv.menu_open = True
        try:
            now = datetime.now(timezone.utc)
            rec = ConnectionRecord(
                file_path=Path("inst-c2.json"), protocol_version=PROTOCOL_VERSION,
                instance_id=srv.instance_id, log_tag=srv.log_tag, pid=os.getpid(),
                process_start_time_utc=now.isoformat(), host="127.0.0.1", port=srv.port,
                _token=srv.token, bridge_version="0.1.0", created_at_utc=now.isoformat(),
                state="live_candidate", reason="ok",
            )
            win = GameWindowInfo(100, os.getpid(), True, True, False, 0, 0, 1280, 720, 96)
            recorder = HostSendRecorder()
            os_state: dict[str, bool] = {}
            with BridgeClient(rec) as client:
                ex = WindowsInputExecutor(
                    client=client, recorder=recorder,
                    sender=lambda b, d: (os_state.__setitem__(b, d) or True),
                    os_down_probe=lambda b: os_state.get(b, False),
                    fg_probe=lambda: (win.hwnd, win.pid), cursor_pid_probe=lambda: win.pid,
                    window_finder=lambda pid, start=None: win, process_probe=lambda pid: (True, now),
                    ime_probe=lambda _hwnd: ImeWindowState(True, 0x04090409, 0x0409, False, 0x0, False),
                )
                ui1 = client.ui_inspect()["data"]
                old_layout = ui1["layoutId"]
                # Simulate Game1.SetWindowSize rebuilding GameMenu (same type, same tab 0, new instanceId).
                srv.menu_instance_id = 2

                stale_res = ex.click_point("res-stale", 360, 68, space="ui", load=1, expected_layout_id=old_layout, expected_active_tab=0)
                self.assertFalse(stale_res["ok"])
                self.assertEqual("stale_target", stale_res["error"]["code"])
                self.assertEqual(0, recorder.count)

                ui2 = client.ui_inspect()["data"]
                ok_res = ex.click_point("res-ok", 360, 68, space="ui", load=1, expected_layout_id=ui2["layoutId"], expected_active_tab=0)
                self.assertTrue(ok_res["ok"])
                self.assertEqual(2, recorder.count)
        finally:
            srv.close()


if __name__ == "__main__":
    unittest.main()

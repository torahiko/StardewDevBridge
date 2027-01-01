"""Offline unit tests for P1-D2 wheel scroll, single-use reference tickets, and scroll pixel diff."""

from __future__ import annotations

import json
import socket
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

HOST_DIR = Path(__file__).resolve().parents[1]
if str(HOST_DIR) not in sys.path:
    sys.path.insert(0, str(HOST_DIR))

from stardew_devbridge.client import BridgeClient
from stardew_devbridge.discovery import ConnectionRecord
from stardew_devbridge.input_actions import HostSendRecorder, ImeWindowState, WindowsInputExecutor
from stardew_devbridge.scenarios.unadapted_menu import click_from_reference, scroll_from_reference
from stardew_devbridge.window_capture import (
    GameWindowInfo,
    ReferenceImageTicket,
    measure_vertical_scroll_shift,
)


class _MockD2Server:
    def __init__(self) -> None:
        self.token = "tok-d2-test"
        self.instance_id = "inst-d2-001"
        self.layout_id = "layout-d2-a"
        self.menu_instance_id = 10
        self.menu_type = "FakeMod.ScrollMenu"
        self.client_w = 1280
        self.client_h = 480
        self.load = 1
        self.wheel_value = 0
        self.hover_changes_layout = False
        self.wheel_samples: list[dict[str, Any]] = []
        self._active_op: str | None = None
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(4)
        self.port = self._sock.getsockname()[1]
        self._stop = False
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop = True
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)

    def record_wheel_sent(self, delta: int) -> None:
        old = self.wheel_value
        self.wheel_value += delta
        if self._active_op is not None:
            self.wheel_samples.append({
                "seq": len(self.wheel_samples) + 1,
                "smapiTick": 100 + len(self.wheel_samples),
                "gameTicks": 500 + len(self.wheel_samples),
                "oldValue": old,
                "newValue": self.wheel_value,
                "delta": delta,
                "menuType": self.menu_type,
            })

    def _ui(self) -> dict[str, Any]:
        return {
            "instanceId": self.instance_id,
            "loadGeneration": self.load,
            "layoutId": self.layout_id,
            "menuChain": [{"type": self.menu_type, "x": 0, "y": 0, "width": self.client_w, "height": self.client_h, "instanceId": self.menu_instance_id}],
            "overlayMenuType": None,
            "activeTab": None,
            "clientWidth": self.client_w,
            "clientHeight": self.client_h,
            "uiViewportWidth": self.client_w,
            "uiViewportHeight": self.client_h,
            "isActiveWindow": True,
            "hasKeyboardFocus": True,
            "scrollWheelValue": self.wheel_value,
        }

    def _serve(self) -> None:
        while not self._stop:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                break
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

    def _handle_conn(self, conn: socket.socket) -> None:
        buf = b""
        with conn:
            while not self._stop:
                try:
                    chunk = conn.recv(4096)
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    req = json.loads(line.decode("utf-8"))
                    resp = self._dispatch(req)
                    conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))

    def _dispatch(self, req: dict[str, Any]) -> dict[str, Any]:
        rid = req["id"]
        op = req["op"]
        args = req.get("args") or {}
        if op == "hello":
            return {"id": rid, "status": "ok", "load": self.load, "data": {"instanceId": self.instance_id}}
        if op == "ui.inspect":
            return {"id": rid, "status": "ok", "load": self.load, "data": self._ui()}
        if op == "input.cursor_move":
            if args.get("expectedLayoutId") and args["expectedLayoutId"] != self.layout_id:
                return {"id": rid, "status": "error", "error": {"code": "stale_target", "message": "layout_mismatch"}}
            if self.hover_changes_layout:
                self.layout_id = "layout-hover-changed"
            return {"id": rid, "status": "ok", "load": self.load, "data": {
                "opId": args.get("opId"),
                "targetX": args["x"],
                "targetY": args["y"],
                "space": args["space"],
                "mouseRawX": args["x"],
                "mouseRawY": args["y"],
                "mouseUiX": args["x"],
                "mouseUiY": args["y"],
                "layoutId": self.layout_id,
                "menuChain": self._ui()["menuChain"],
                "overlayMenuType": None,
                "activeTab": None,
                "isActiveWindow": True,
                "hasKeyboardFocus": True,
            }}
        if op == "input.arm":
            if args.get("expectedLayoutId") and args["expectedLayoutId"] != self.layout_id:
                return {"id": rid, "status": "error", "error": {"code": "stale_target", "message": "layout_mismatch"}}
            self._active_op = args.get("opId")
            self.wheel_samples = []
            return {"id": rid, "status": "ok", "load": self.load, "data": {
                "opId": self._active_op,
                "action": args.get("action"),
                "button": args.get("button"),
                "ready": True,
                "layoutId": self.layout_id,
                "menuChain": self._ui()["menuChain"],
                "scrollWheelValue": self.wheel_value,
            }}
        if op == "op.audit":
            return {"id": rid, "status": "ok", "load": self.load, "data": {
                "audit": {"opId": self._active_op, "samples": [], "wheelSamples": list(self.wheel_samples)},
            }}
        if op == "op.cancel":
            self._active_op = None
            return {"id": rid, "status": "ok", "load": self.load, "data": {"cancelled": True}}
        if op == "input.finish":
            audit = {"opId": self._active_op, "samples": [], "wheelSamples": list(self.wheel_samples)}
            self._active_op = None
            return {"id": rid, "status": "ok", "load": self.load, "data": {"stopped": True, "audit": audit}}
        return {"id": rid, "status": "error", "error": {"code": "unknown_op", "message": op}}


class D2ScrollAndReferenceTests(unittest.TestCase):
    def _make_record(self, srv: _MockD2Server, now_iso: str) -> ConnectionRecord:
        return ConnectionRecord(
            file_path=Path("mock.json"),
            protocol_version=1,
            instance_id=srv.instance_id,
            log_tag="d2tag001",
            pid=9999,
            process_start_time_utc=now_iso,
            host="127.0.0.1",
            port=srv.port,
            bridge_version="0.1.0",
            created_at_utc=now_iso,
            state="live_candidate",
            reason="ok",
            _token=srv.token,
        )

    def _make_ticket(self, srv: _MockD2Server) -> ReferenceImageTicket:
        return ReferenceImageTicket(
            instance_id=srv.instance_id,
            load_generation=srv.load,
            menu_instance_id=srv.menu_instance_id,
            layout_id=srv.layout_id,
            client_width=srv.client_w,
            client_height=srv.client_h,
            menu_chain=[srv.menu_type],
            output_path="ref.png",
            capture_result={"ok": True},
        )

    def test_scroll_step_positive_and_negative_guards(self) -> None:
        srv = _MockD2Server()
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()
        win = GameWindowInfo(hwnd=0x1234, pid=9999, is_foreground=True, is_visible=True, is_iconic=False,
                             client_left=0, client_top=0, client_width=1280, client_height=480, dpi=96)
        recorder = HostSendRecorder()
        fg = [(win.hwnd, win.pid)]
        cursor_pid = [win.pid]
        os_state: dict[str, bool] = {}

        try:
            rec = self._make_record(srv, now_iso)
            with BridgeClient(rec) as client:
                ex = WindowsInputExecutor(
                    client=client,
                    recorder=recorder,
                    sender=lambda b, d: (os_state.__setitem__(b, d) or True),
                    wheel_sender=lambda delta: (srv.record_wheel_sent(delta) or True),
                    os_down_probe=lambda b: os_state.get(b, False),
                    fg_probe=lambda: fg[0],
                    cursor_pid_probe=lambda: cursor_pid[0],
                    window_finder=lambda pid, start=None: win,
                    process_probe=lambda pid: (True, now),
                    ime_probe=lambda _hwnd: ImeWindowState(True, 0x04090409, 0x0409, False, 0x0, False),
                )

                # Invalid deltas rejected with 0 sends.
                self.assertEqual("invalid_field", ex.scroll_step("bad-240", 300, 200, 240, load=1)["error"]["code"])
                self.assertEqual("invalid_field", ex.scroll_step("bad-0", 300, 200, 0, load=1)["error"]["code"])
                self.assertEqual(0, recorder.count)

                # Pre-submit cancel -> 0 sends.
                cancel_ev = threading.Event()
                cancel_ev.set()
                rc_cancel = ex.scroll_step("sc-cancel", 300, 200, -120, load=1, cancel_event=cancel_ev, settle_ms=0)
                self.assertEqual("cancelled_before_submit", rc_cancel["status"])
                self.assertEqual(0, recorder.count)

                # Valid -120 step.
                r_dn = ex.scroll_step("sc-dn-1", 300, 200, -120, load=1, settle_ms=0)
                self.assertTrue(r_dn["ok"])
                self.assertEqual(-120, r_dn["wheelValueDelta"])
                self.assertEqual(1, r_dn["observedWheelEvents"])
                self.assertEqual(-120, r_dn["observedWheelDeltaTotal"])
                self.assertTrue(r_dn["invalidatedPriorTarget"])
                self.assertEqual("wheel_down", r_dn["hostSends"][0]["direction"])
                self.assertEqual(-120, r_dn["hostSends"][0]["wheelDelta"])
                self.assertEqual(1, recorder.count)

                # Duplicate opId -> 0 new sends.
                r_dup = ex.scroll_step("sc-dn-1", 300, 200, -120, load=1, settle_ms=0)
                self.assertEqual("duplicate_request", r_dup["error"]["code"])
                self.assertEqual(1, recorder.count)

                # Valid +120 step.
                r_up = ex.scroll_step("sc-up-1", 300, 200, 120, load=1, settle_ms=0)
                self.assertTrue(r_up["ok"])
                self.assertEqual(120, r_up["wheelValueDelta"])
                self.assertEqual(0, r_up["wheelValueAfter"])
                self.assertEqual("wheel_up", r_up["hostSends"][0]["direction"])
                self.assertEqual(2, recorder.count)

                # Focus lost -> 0 new sends.
                fg[0] = (0x9999, 1111)
                r_fg = ex.scroll_step("sc-fg", 300, 200, -120, load=1, settle_ms=0)
                self.assertEqual("preflight_failed", r_fg["error"]["code"])
                self.assertEqual(2, recorder.count)
                fg[0] = (win.hwnd, win.pid)

                # Cursor over wrong window -> 0 new sends.
                cursor_pid[0] = 2222
                r_cur = ex.scroll_step("sc-cur", 300, 200, -120, load=1, settle_ms=0)
                self.assertEqual("preflight_failed", r_cur["error"]["code"])
                self.assertEqual(2, recorder.count)
                cursor_pid[0] = win.pid

                # Hover changed layout -> stale_target with 0 new sends (both scroll and click!).
                srv.hover_changes_layout = True
                r_hl_s = ex.scroll_step("sc-hl", 300, 200, -120, load=1, expected_layout_id=srv.layout_id, settle_ms=0)
                self.assertEqual("stale_target", r_hl_s["error"]["code"])
                self.assertIn("hover_changed_layout", r_hl_s["error"]["message"])
                srv.layout_id = "layout-d2-a"
                r_hl_c = ex.click_point("cl-hl", 300, 200, load=1, expected_layout_id=srv.layout_id, settle_ms=0)
                self.assertEqual("stale_target", r_hl_c["error"]["code"])
                self.assertIn("hover_changed_layout", r_hl_c["error"]["message"])
                self.assertEqual(2, recorder.count)
        finally:
            srv.close()

    def test_reference_ticket_single_use_and_invalidation(self) -> None:
        srv = _MockD2Server()
        now = datetime.now(timezone.utc)
        win = GameWindowInfo(hwnd=0x1234, pid=9999, is_foreground=True, is_visible=True, is_iconic=False,
                             client_left=0, client_top=0, client_width=1280, client_height=480, dpi=96)
        recorder = HostSendRecorder()
        os_state: dict[str, bool] = {}

        try:
            rec = self._make_record(srv, now.isoformat())
            with BridgeClient(rec) as client:
                ex = WindowsInputExecutor(
                    client=client,
                    recorder=recorder,
                    sender=lambda b, d: (os_state.__setitem__(b, d) or True),
                    wheel_sender=lambda delta: (srv.record_wheel_sent(delta) or True),
                    os_down_probe=lambda b: os_state.get(b, False),
                    fg_probe=lambda: (win.hwnd, win.pid),
                    cursor_pid_probe=lambda: win.pid,
                    window_finder=lambda pid, start=None: win,
                    process_probe=lambda pid: (True, now),
                    ime_probe=lambda _hwnd: ImeWindowState(True, 0x04090409, 0x0409, False, 0x0, False),
                )

                # Valid first click consumes ticket.
                t1 = self._make_ticket(srv)
                r1 = click_from_reference(client, ex, t1, 200, 200, op_id="ref-c1", settle_ms=0)
                self.assertTrue(r1["ok"])
                self.assertEqual(2, recorder.count)

                # Reusing consumed ticket fails with 0 sends.
                r1_dup = click_from_reference(client, ex, t1, 200, 200, op_id="ref-c2", settle_ms=0)
                self.assertEqual("stale_target", r1_dup["error"]["code"])
                self.assertIn("ticket_already_consumed", r1_dup["error"]["message"])
                self.assertEqual(2, recorder.count)

                # Mismatched load / menuInstanceId / layoutId / size reject with 0 sends.
                t_load = self._make_ticket(srv)
                t_load.load_generation = 99
                self.assertIn("load_generation_changed", scroll_from_reference(client, ex, t_load, 200, 200, -120, op_id="ref-s-load")["error"]["message"])

                t_inst = self._make_ticket(srv)
                t_inst.menu_instance_id = 999
                self.assertIn("menu_instance_changed", scroll_from_reference(client, ex, t_inst, 200, 200, -120, op_id="ref-s-inst")["error"]["message"])

                t_lay = self._make_ticket(srv)
                t_lay.layout_id = "old-layout"
                self.assertIn("layout_id_changed", click_from_reference(client, ex, t_lay, 200, 200, op_id="ref-c-lay")["error"]["message"])

                t_sz = self._make_ticket(srv)
                t_sz.client_height = 720
                self.assertIn("client_size_changed", scroll_from_reference(client, ex, t_sz, 200, 200, -120, op_id="ref-s-sz")["error"]["message"])
                self.assertEqual(2, recorder.count)

                # Valid scroll consumes its ticket.
                t_sc = self._make_ticket(srv)
                rs = scroll_from_reference(client, ex, t_sc, 200, 200, -120, op_id="ref-s-ok", settle_ms=0)
                self.assertTrue(rs["ok"])
                self.assertEqual(3, recorder.count)
                rs_reuse = scroll_from_reference(client, ex, t_sc, 200, 200, 120, op_id="ref-s-reuse", settle_ms=0)
                self.assertEqual("stale_target", rs_reuse["error"]["code"])
                self.assertEqual(3, recorder.count)
        finally:
            srv.close()

    def test_measure_vertical_scroll_shift_detects_motion_and_ignores_footer(self) -> None:
        def draw_page(offset_y: int, footer_color: tuple[int, int, int]) -> Image.Image:
            img = Image.new("RGB", (320, 300), (240, 232, 210))
            draw = ImageDraw.Draw(img)
            # Fixed header (y: 0..40) and fixed footer (y: 260..300)
            draw.rectangle((0, 0, 319, 39), fill=(90, 60, 40))
            draw.rectangle((0, 260, 319, 299), fill=footer_color)
            # Scrollable stripes strictly inside y: 40..260
            for idx in range(8):
                y0 = 50 + idx * 36 - offset_y
                y1 = y0 + 20
                if y1 < 40 or y0 > 260:
                    continue
                col = ((idx * 55) % 200 + 20, (idx * 97) % 180 + 30, (idx * 131) % 180 + 30)
                draw.rectangle((30, max(40, y0), 270, min(259, y1)), fill=col)
            return img

        with tempfile.TemporaryDirectory() as td:
            p0 = Path(td) / "top.png"
            p1 = Path(td) / "down.png"
            p2 = Path(td) / "footer_only.png"
            draw_page(0, (90, 60, 40)).save(p0)
            draw_page(40, (90, 60, 40)).save(p1)
            draw_page(0, (200, 30, 30)).save(p2)
            crop = (20, 45, 280, 255)

            m_dn = measure_vertical_scroll_shift(p0, p1, crop, max_shift_px=80, expected_direction="down")
            self.assertTrue(m_dn["ok"])
            self.assertTrue(m_dn["contentMoved"])
            self.assertEqual(40, m_dn["bestShiftPx"])
            self.assertTrue(m_dn["shiftConsistentWithDirection"])

            m_up = measure_vertical_scroll_shift(p1, p0, crop, max_shift_px=80, expected_direction="up")
            self.assertTrue(m_up["contentMoved"])
            self.assertEqual(-40, m_up["bestShiftPx"])
            self.assertTrue(m_up["shiftConsistentWithDirection"])

            m_footer = measure_vertical_scroll_shift(p0, p2, crop, max_shift_px=80, expected_direction="down")
            self.assertFalse(m_footer["contentMoved"])
            self.assertEqual(0, m_footer["bestShiftPx"])


if __name__ == "__main__":
    unittest.main()

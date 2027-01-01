"""Offline tests for P1-C1 formal WindowsInputExecutor, negative zero-send checks, cancel, and CLI."""

from __future__ import annotations

import io
import json
import os
import socket
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

from stardew_devbridge.cli import main as cli_main
from stardew_devbridge.client import BridgeClient
from stardew_devbridge.discovery import ConnectionRecord
from stardew_devbridge.input_actions import HostSendRecorder, ImeWindowState, WindowsInputExecutor
from stardew_devbridge.protocol import PROTOCOL_VERSION
from stardew_devbridge.window_capture import GameWindowInfo


class _MockC1Server:
    def __init__(self) -> None:
        self.instance_id = "inst-c1"
        self.log_tag = "tag-c1"
        self.token = "tok-c1-secret-0123456789"
        self.load_gen = 1
        self.authorized = True
        self.user_takeover = False
        self.layout_id = "layout-v1"
        self.active_tab = 0
        self.menu_chain = [{"type": "StardewValley.Menus.GameMenu", "x": 200, "y": 20, "width": 880, "height": 680}]
        self.mutate_layout_after_cursor_move = False
        self.mutate_tab_on_finish = False
        self.drop_finish_response = False
        self.stall_cursor_move_ms = 0
        self.seen_ops: set[str] = set()
        self.arm_calls = 0
        self.finish_calls: list[dict[str, object]] = []
        self.cancel_calls: list[dict[str, object]] = []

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
                    op = req["op"]
                    rid = req["id"]
                    args = req.get("args") or {}
                    if op == "hello":
                        self._send(conn, {"id": rid, "status": "ok", "data": {"instanceId": self.instance_id, "logTag": self.log_tag, "loadGeneration": self.load_gen}})
                    elif op == "input.cursor_move":
                        if self.stall_cursor_move_ms > 0:
                            time.sleep(self.stall_cursor_move_ms / 1000.0)
                        if not self.authorized:
                            self._send(conn, {"id": rid, "status": "error", "error": {"code": "lease_required", "message": "no lease"}})
                        elif req.get("load") != self.load_gen:
                            self._send(conn, {"id": rid, "status": "error", "error": {"code": "load_generation_mismatch", "message": "bad load"}})
                        elif args.get("expectedLayoutId") and args.get("expectedLayoutId") != self.layout_id:
                            self._send(conn, {"id": rid, "status": "error", "error": {"code": "stale_target", "message": "layout_id_mismatch"}})
                        else:
                            resp_layout = self.layout_id
                            if self.mutate_layout_after_cursor_move:
                                self.layout_id = "layout-v2-resized"
                            self._send(conn, {
                                "id": rid, "status": "ok", "tick": 11, "load": self.load_gen,
                                "data": {
                                    "opId": args["opId"], "mouseRawX": args["x"], "mouseRawY": args["y"],
                                    "mouseUiX": args["x"], "mouseUiY": args["y"],
                                    "layoutId": resp_layout, "menuChain": self.menu_chain,
                                    "activeTab": self.active_tab, "isActiveWindow": True, "hasKeyboardFocus": True,
                                },
                            })
                    elif op == "input.arm":
                        if not self.authorized:
                            self._send(conn, {"id": rid, "status": "error", "error": {"code": "lease_required", "message": "no lease"}})
                        elif req.get("load") != self.load_gen:
                            self._send(conn, {"id": rid, "status": "error", "error": {"code": "load_generation_mismatch", "message": "bad load"}})
                        elif self.user_takeover:
                            self._send(conn, {"id": rid, "status": "error", "error": {"code": "preflight_failed", "message": "user_takeover"}})
                        elif args.get("expectedLayoutId") and args.get("expectedLayoutId") != self.layout_id:
                            self._send(conn, {"id": rid, "status": "error", "error": {"code": "stale_target", "message": "layout_id_mismatch"}})
                        elif args["opId"] in self.seen_ops:
                            self._send(conn, {"id": rid, "status": "error", "error": {"code": "duplicate_request", "message": "dup"}})
                        else:
                            self.seen_ops.add(args["opId"])
                            self.arm_calls += 1
                            self._send(conn, {
                                "id": rid, "status": "ok", "tick": 12, "load": self.load_gen,
                                "data": {
                                    "opId": args["opId"], "action": args["action"], "button": args["button"],
                                    "armSeq": 20, "layoutId": self.layout_id, "menuChain": self.menu_chain, "activeTab": self.active_tab,
                                },
                            })
                            # Push simulated target_press_observed frame.
                            self._send(conn, {
                                "event": "target_press_observed", "opId": args["opId"], "button": args["button"],
                                "smapiTick": 13, "gameTicks": 13, "suppressed": False, "seq": 21,
                            })
                    elif op == "op.cancel":
                        self.cancel_calls.append(args)
                        self._send(conn, {"id": rid, "status": "ok", "data": {"waitCancelled": False, "opCancel": "cancelled_before_submit"}})
                    elif op == "op.audit":
                        if self.drop_finish_response:
                            return
                        audit = {
                            "opId": args.get("opId"), "heldGameTicks": 2, "samplesTruncated": False,
                            "samples": [
                                {"seq": 21, "stage": "button_pressed", "suppressed": False},
                                {"seq": 22, "stage": "update_ticked_visible", "gameVisibleDown": True},
                                {"seq": 23, "stage": "button_released", "suppressed": False},
                                {"seq": 24, "stage": "update_ticked_visible", "gameVisibleDown": False},
                            ],
                        }
                        self._send(conn, {"id": rid, "status": "ok", "tick": 14, "load": self.load_gen, "data": {"audit": audit}})
                    elif op == "input.finish":
                        self.finish_calls.append(args)
                        if self.drop_finish_response:
                            return
                        if self.mutate_tab_on_finish:
                            self.active_tab = 1
                        audit = {
                            "opId": args["opId"], "heldGameTicks": 2, "samplesTruncated": False,
                            "samples": [
                                {"seq": 21, "stage": "button_pressed", "suppressed": False},
                                {"seq": 22, "stage": "update_ticked_visible", "gameVisibleDown": True},
                                {"seq": 23, "stage": "button_released", "suppressed": False},
                                {"seq": 24, "stage": "update_ticked_visible", "gameVisibleDown": False},
                            ],
                        }
                        self._send(conn, {"id": rid, "status": "ok", "tick": 15, "load": self.load_gen, "data": {"opId": args["opId"], "stopped": True, "audit": audit}})
                    elif op == "ui.inspect":
                        self._send(conn, {"id": rid, "status": "ok", "tick": 16, "load": self.load_gen, "data": {"layoutId": self.layout_id, "activeTab": self.active_tab, "menuChain": self.menu_chain, "isActiveWindow": True, "hasKeyboardFocus": True}})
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


class TestC1FormalInput(unittest.TestCase):
    def _make_setup(self, server: _MockC1Server) -> tuple[ConnectionRecord, HostSendRecorder, dict[str, bool], GameWindowInfo, datetime]:
        now = datetime.now(timezone.utc)
        rec = ConnectionRecord(
            file_path=Path("inst-c1.json"), protocol_version=PROTOCOL_VERSION,
            instance_id=server.instance_id, log_tag=server.log_tag, pid=os.getpid(),
            process_start_time_utc=now.isoformat(), host="127.0.0.1", port=server.port,
            _token=server.token, bridge_version="0.1.0", created_at_utc=now.isoformat(),
            state="live_candidate", reason="ok",
        )
        win = GameWindowInfo(hwnd=1234, pid=os.getpid(), is_foreground=True, is_visible=True, is_iconic=False, client_left=0, client_top=0, client_width=1280, client_height=720, dpi=96)
        return rec, HostSendRecorder(), {"E": False, "MouseLeft": False}, win, now

    def _build_exec(self, client: BridgeClient, recorder: HostSendRecorder, os_state: dict[str, bool], win: GameWindowInfo, now: datetime) -> WindowsInputExecutor:
        def fake_send(btn: str, down: bool) -> bool:
            os_state[btn] = down
            return True

        return WindowsInputExecutor(
            client=client,
            recorder=recorder,
            sender=fake_send,
            os_down_probe=lambda b: os_state.get(b, False),
            fg_probe=lambda: (win.hwnd, win.pid),
            cursor_pid_probe=lambda: win.pid,
            window_finder=lambda pid, start=None: win,
            process_probe=lambda pid: (True, now),
            ime_probe=lambda _hwnd: ImeWindowState(True, 0x08040804, 0x0804, False, 0x0, False),
        )

    def test_normal_press_click_and_six_zero_send_rejections(self) -> None:
        server = _MockC1Server()
        try:
            rec, recorder, os_state, win, now = self._make_setup(server)
            with BridgeClient(rec) as client:
                ex = self._build_exec(client, recorder, os_state, win, now)

                # Normal press_key
                r_press = ex.press_key("op-press-1", "E", load=1, settle_ms=0)
                self.assertTrue(r_press["ok"])
                self.assertEqual("windows_sendinput", r_press["source"])
                self.assertEqual(["down", "up"], [s["direction"] for s in r_press["hostSends"]])
                self.assertTrue(r_press["releaseEvaluation"]["releaseConfirmed"])

                # Rejection 1: duplicate opId -> ZERO new SendInput!
                c0 = recorder.count
                r_dup = ex.press_key("op-press-1", "E", load=1, settle_ms=0)
                self.assertEqual("duplicate_request", r_dup["error"]["code"])
                self.assertEqual(c0, recorder.count)

                # Rejection 2: stale load generation -> ZERO new SendInput!
                r_load = ex.press_key("op-stale-load", "E", load=0, settle_ms=0)
                self.assertEqual("load_generation_mismatch", r_load["error"]["code"])
                self.assertEqual(c0, recorder.count)

                # Rejection 3: unauthorized / revoked -> ZERO new SendInput!
                server.authorized = False
                r_unauth = ex.press_key("op-unauth", "E", load=1, settle_ms=0)
                self.assertEqual("lease_required", r_unauth["error"]["code"])
                self.assertEqual(c0, recorder.count)
                server.authorized = True

                # Rejection 4: user takeover -> ZERO new SendInput!
                server.user_takeover = True
                r_tk = ex.press_key("op-takeover", "E", load=1, settle_ms=0)
                self.assertEqual("preflight_failed", r_tk["error"]["code"])
                self.assertEqual(c0, recorder.count)
                server.user_takeover = False

                # Rejection 5: stale target after cursor move (layout mutated in-between) -> ZERO new SendInput!
                server.mutate_layout_after_cursor_move = True
                r_stale = ex.click_point("op-stale-click", 362, 91, space="ui", load=1, settle_ms=0)
                self.assertEqual("stale_target", r_stale["error"]["code"])
                self.assertTrue(r_stale["positioning"]["ok"])
                self.assertFalse(r_stale["pressRelease"]["attempted"])
                self.assertEqual(c0, recorder.count)
                server.mutate_layout_after_cursor_move = False

                # Rejection 6: invalid scroll delta & invalid button/move cap -> ZERO new SendInput!
                self.assertEqual("invalid_field", ex.scroll_step("s1", 362, 91, 240, load=1)["error"]["code"])
                self.assertEqual("unsupported_button", ex.press_key("op-badbtn", "FakeKey", load=1)["error"]["code"])
                self.assertEqual("invalid_field", ex.move_short("m1", "D", load=1, duration_ms=5000)["error"]["code"])
                self.assertEqual(c0, recorder.count)

                # Normal click_point splits positioning and pressRelease; target change after press still releases.
                server.mutate_tab_on_finish = True
                r_click = ex.click_point("op-click-1", 362, 91, space="ui", load=1, settle_ms=0)
                self.assertTrue(r_click["ok"])
                self.assertTrue(r_click["positioning"]["ok"])
                self.assertTrue(r_click["pressRelease"]["attempted"])
                self.assertTrue(r_click["targetChangedAfterPress"])
                self.assertEqual(["down", "up"], [s["direction"] for s in r_click["hostSends"]])
                self.assertFalse(os_state["MouseLeft"])
        finally:
            server.close()

    def test_pre_submit_cancel_and_post_submit_cancel_and_lost_receipt(self) -> None:
        server = _MockC1Server()
        try:
            rec, recorder, os_state, win, now = self._make_setup(server)
            with BridgeClient(rec) as client:
                ex = self._build_exec(client, recorder, os_state, win, now)

                # Pre-submit cancel -> 0 SendInput
                ev = threading.Event()
                ev.set()
                r_pre = ex.press_key("op-cancel-pre", "E", load=1, cancel_event=ev, settle_ms=0)
                self.assertEqual("cancelled_before_submit", r_pre["status"])
                self.assertEqual(0, recorder.count)

                # Post-submit cancel -> still releases OS key!
                ev_post = threading.Event()

                def send_and_cancel(btn: str, down: bool) -> bool:
                    os_state[btn] = down
                    if down:
                        ev_post.set()
                    return True

                ex_post = WindowsInputExecutor(
                    client=client, recorder=recorder, sender=send_and_cancel,
                    os_down_probe=lambda b: os_state.get(b, False),
                    fg_probe=lambda: (win.hwnd, win.pid), cursor_pid_probe=lambda: win.pid,
                    window_finder=lambda pid, start=None: win, process_probe=lambda pid: (True, now),
                )
                r_post = ex_post.press_key("op-cancel-post", "E", load=1, cancel_event=ev_post, settle_ms=0)
                self.assertEqual("cancelled_after_submit", r_post["status"])
                self.assertTrue(r_post["osCleanup"]["allReleased"])
                self.assertFalse(os_state["E"])

            # Lost receipt on finish -> unknown_after_submit, OS key STILL released!
            server.drop_finish_response = True
            with BridgeClient(rec) as client2:
                ex2 = self._build_exec(client2, recorder, os_state, win, now)
                r_lost = ex2.press_key("op-lost-rcpt", "E", load=1, settle_ms=0)
                self.assertEqual("unknown_after_submit", r_lost["status"])
                self.assertTrue(r_lost["osCleanup"]["allReleased"])
                self.assertFalse(os_state["E"])
        finally:
            server.close()

    def test_cli_refuses_token_and_unreleased_commands(self) -> None:
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli_main(["press", "--button", "E", "--load", "1", "--token", "secret"])
        self.assertEqual(2, rc)
        self.assertNotIn("secret", out.getvalue())

        for forbidden_cmd in ("move", "scroll", "probe.smapi_press"):
            out2 = io.StringIO()
            err2 = io.StringIO()
            with redirect_stdout(out2), redirect_stderr(err2):
                with self.assertRaises(SystemExit) as cm:
                    cli_main([forbidden_cmd])
            self.assertEqual(2, cm.exception.code)

    def test_ime_native_mode_blocks_keyboard_with_zero_send_but_allows_english_and_click(self) -> None:
        server = _MockC1Server()
        try:
            rec, recorder, os_state, win, now = self._make_setup(server)
            cn_ime = ImeWindowState(True, 0x08040804, 0x0804, True, 0x0001, True)
            en_closed = ImeWindowState(True, 0x08040804, 0x0804, False, 0x0, False)
            en_open_alpha = ImeWindowState(True, 0x08040804, 0x0804, True, 0x0, False)
            cur_ime = [cn_ime]

            def fake_send(btn: str, down: bool) -> bool:
                os_state[btn] = down
                return True

            with BridgeClient(rec) as client:
                ex = WindowsInputExecutor(
                    client=client,
                    recorder=recorder,
                    sender=fake_send,
                    os_down_probe=lambda b: os_state.get(b, False),
                    fg_probe=lambda: (win.hwnd, win.pid),
                    cursor_pid_probe=lambda: win.pid,
                    window_finder=lambda pid, start=None: win,
                    process_probe=lambda pid: (True, now),
                    ime_probe=lambda _hwnd: cur_ime[0],
                )

                # Chinese native mode blocks keyboard press with zero SendInput.
                r_cn = ex.press_key("op-ime-cn", "E", load=1, settle_ms=0)
                self.assertFalse(r_cn["ok"])
                self.assertEqual("ime_active", r_cn["error"]["code"])
                self.assertEqual(0, recorder.count)

                # Chinese native mode does NOT block MouseLeft click.
                r_click = ex.click_point("op-ime-click", 362, 91, space="ui", load=1, settle_ms=0)
                self.assertTrue(r_click["ok"])
                self.assertEqual(2, recorder.count)

                # English (closed) allows press_key.
                cur_ime[0] = en_closed
                r_en1 = ex.press_key("op-ime-en1", "E", load=1, settle_ms=0)
                self.assertTrue(r_en1["ok"])
                self.assertEqual(4, recorder.count)

                # English (open, alphanumeric mode conv_mode=0) allows press_key.
                cur_ime[0] = en_open_alpha
                r_en2 = ex.press_key("op-ime-en2", "E", load=1, settle_ms=0)
                self.assertTrue(r_en2["ok"])
                self.assertEqual(6, recorder.count)
        finally:
            server.close()


if __name__ == "__main__":
    unittest.main()

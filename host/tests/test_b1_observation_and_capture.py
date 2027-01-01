"""Offline tests for P1-B1 layered release, causality, coordinate math, and interleaved push events."""

from __future__ import annotations

import json
import os
import socket
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image

from stardew_devbridge.causality import FocusLossObservation, classify_focus_loss_phase
from stardew_devbridge.client import BridgeClient
from stardew_devbridge.discovery import ConnectionRecord
from stardew_devbridge.protocol import PROTOCOL_VERSION, BridgeRemoteError
from stardew_devbridge.release_evidence import ReleaseEvidence, evaluate_release_evidence
from stardew_devbridge.window_capture import (
    GameWindowInfo,
    client_raw_to_screen,
    client_raw_to_ui,
    client_raw_to_world,
    screen_to_client_raw,
    ui_to_client_raw,
    validate_captured_image,
    validate_layout_freshness,
)


class TestB1ReleaseEvidence(unittest.TestCase):
    def test_suppressed_smapi_release_does_not_confirm_windows_release(self) -> None:
        ev = ReleaseEvidence(
            path="windows",
            executor_ended=True,
            smapi_released=True,
            suppressed_at_press=True,
            suppressed_at_release=True,
            game_visible_pressed=False,
            game_visible_released=True,
            system_key_released=False,  # OS key still held down!
            business_recovered=True,
        )
        res = evaluate_release_evidence(ev)
        self.assertFalse(res.release_confirmed)
        self.assertFalse(res.business_recovery_confirmed)
        self.assertTrue(res.stop_and_inspect)
        self.assertIn("system_key_not_confirmed_released", res.reasons)
        self.assertIn("smapi_release_may_be_masked_by_suppression", res.reasons)

    def test_clean_windows_release_confirmed(self) -> None:
        ev = ReleaseEvidence(
            path="windows",
            executor_ended=True,
            smapi_released=True,
            suppressed_at_press=True,
            suppressed_at_release=False,
            game_visible_pressed=False,
            game_visible_released=True,
            system_key_released=True,
            business_recovered=True,
        )
        res = evaluate_release_evidence(ev)
        self.assertTrue(res.release_confirmed)
        self.assertTrue(res.business_recovery_confirmed)
        self.assertFalse(res.stop_and_inspect)


class TestB1FocusLossCausality(unittest.TestCase):
    def test_game_sampled_press_before_host_receipt(self) -> None:
        obs = FocusLossObservation(
            submit_seq_before=10,
            focus_lost_seq=15,
            first_press_seq=12,
            first_release_seq=None,
            verified_no_sample_between_submit_and_focus_loss=False,
            host_press_receipt_received=False,  # Host did NOT receive notification yet!
            focus_loss_observed=True,
        )
        res = classify_focus_loss_phase(obs)
        self.assertEqual("after_press_before_release", res.phase)
        self.assertFalse(res.evidence_gap)
        self.assertIn("game_sampled_press_before_host_receipt", res.reasons)

    def test_missing_receipt_without_proof_is_insufficient_evidence(self) -> None:
        obs = FocusLossObservation(
            submit_seq_before=10,
            focus_lost_seq=12,
            first_press_seq=None,
            first_release_seq=None,
            verified_no_sample_between_submit_and_focus_loss=False,
            host_press_receipt_received=False,
            focus_loss_observed=True,
        )
        res = classify_focus_loss_phase(obs)
        self.assertEqual("insufficient_evidence", res.phase)
        self.assertTrue(res.evidence_gap)
        self.assertIn("missing_host_receipt_not_proof_of_unsampled", res.reasons)

    def test_verified_after_submit_before_press(self) -> None:
        obs = FocusLossObservation(
            submit_seq_before=10,
            focus_lost_seq=11,
            first_press_seq=14,
            first_release_seq=16,
            verified_no_sample_between_submit_and_focus_loss=True,
            host_press_receipt_received=True,
            focus_loss_observed=True,
        )
        res = classify_focus_loss_phase(obs)
        self.assertEqual("after_submit_before_press", res.phase)
        self.assertFalse(res.evidence_gap)


class TestB1CoordinatesAndCaptureValidation(unittest.TestCase):
    def test_scaling_conversions(self) -> None:
        # 125% UI scale, 100% world zoom
        self.assertEqual((800, 400), client_raw_to_ui(1000, 500, 1.25))
        self.assertEqual((1000, 500), ui_to_client_raw(800, 400, 1.25))
        # 150% UI scale truncation
        self.assertEqual((66, 133), client_raw_to_ui(100, 200, 1.5))
        # World coords with viewport offset and zoom 0.75
        self.assertEqual((333, 533), client_raw_to_world(100, 250, 0.75, viewport_x=200, viewport_y=200))

        win = GameWindowInfo(1, 123, True, True, False, 100, 50, 1280, 720, 120)
        sx, sy = client_raw_to_screen(40, 60, win)
        self.assertEqual((140, 110), (sx, sy))
        self.assertEqual((40, 60), screen_to_client_raw(sx, sy, win))

    def test_stale_layout_and_black_image_rejected(self) -> None:
        before = {"loadGeneration": 1, "layoutId": "aaa", "clientWidth": 1280, "clientHeight": 720, "menuChain": ["GameMenu"], "isActiveWindow": True, "hasKeyboardFocus": True}
        after_stale = dict(before, layoutId="bbb")
        ok, reasons = validate_layout_freshness(before, after_stale)
        self.assertFalse(ok)
        self.assertIn("layout_id_changed", reasons)

        after_unfocused = dict(before, isActiveWindow=False)
        ok2, reasons2 = validate_layout_freshness(before, after_unfocused)
        self.assertFalse(ok2)
        self.assertIn("focus_lost", reasons2)

        black = Image.new("RGB", (64, 64), (0, 0, 0))
        ok_img, img_reasons = validate_captured_image(black, 64, 64)
        self.assertFalse(ok_img)
        self.assertIn("solid_black_image", img_reasons)

        wrong_size = Image.new("RGB", (32, 32), (100, 150, 200))
        ok_sz, sz_reasons = validate_captured_image(wrong_size, 64, 64)
        self.assertFalse(ok_sz)
        self.assertTrue(any(r.startswith("size_mismatch") for r in sz_reasons))


class TestB1ClientPushEvents(unittest.TestCase):
    def test_interleaved_push_event_captured_without_breaking_response(self) -> None:
        token = "tok-push-test"
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        def serve() -> None:
            conn, _ = srv.accept()
            with conn:
                buf = bytearray()
                while True:
                    data = conn.recv(1024)
                    if not data:
                        break
                    buf.extend(data)
                    while b"\n" in buf:
                        raw, _, rest = buf.partition(b"\n")
                        buf = bytearray(rest)
                        req = json.loads(raw.decode("utf-8"))
                        if req["op"] == "hello":
                            conn.sendall((json.dumps({"id": req["id"], "status": "ok", "data": {"instanceId": "i1"}}) + "\n").encode())
                        elif req["op"] == "ping":
                            # Push event right before response!
                            conn.sendall((json.dumps({"event": "target_press_observed", "opId": "op1", "button": "K", "seq": 5}) + "\n").encode())
                            conn.sendall((json.dumps({"id": req["id"], "status": "ok", "data": {"pong": True}}) + "\n").encode())

        t = threading.Thread(target=serve, daemon=True)
        t.start()
        try:
            rec = ConnectionRecord(
                Path("m.json"), PROTOCOL_VERSION, "i1", "t1", os.getpid(),
                datetime.now(timezone.utc).isoformat(), "127.0.0.1", port, token, "0.1.0",
                datetime.now(timezone.utc).isoformat(), "live_candidate", "ok"
            )
            seen: list[dict[str, object]] = []
            with BridgeClient(rec, on_event=seen.append) as c:
                resp = c.ping()
            self.assertTrue(resp["data"]["pong"])
            self.assertEqual(1, len(seen))
            self.assertEqual("target_press_observed", seen[0]["event"])
        finally:
            srv.close()
            t.join(timeout=1.0)

    def test_wait_socket_grace_surfaces_mod_deadline_exceeded_with_blockers(self) -> None:
        token = "tok-wait-grace"
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        def serve() -> None:
            conn, _ = srv.accept()
            with conn:
                buf = bytearray()
                while True:
                    data = conn.recv(1024)
                    if not data:
                        break
                    buf.extend(data)
                    while b"\n" in buf:
                        raw, _, rest = buf.partition(b"\n")
                        buf = bytearray(rest)
                        req = json.loads(raw.decode("utf-8"))
                        if req["op"] == "hello":
                            conn.sendall((json.dumps({"id": req["id"], "status": "ok", "data": {"instanceId": "i1"}}) + "\n").encode())
                        elif req["op"] == "wait":
                            # Reply slightly after Mod's timeoutMs (simulating UpdateTicked delivery latency).
                            time.sleep((req["timeoutMs"] + 60) / 1000.0)
                            conn.sendall((json.dumps({
                                "id": req["id"],
                                "status": "error",
                                "error": {"code": "deadline_exceeded", "message": "Wait timed out; blockers=[active_menu:GameMenu]"},
                            }) + "\n").encode())

        t = threading.Thread(target=serve, daemon=True)
        t.start()
        try:
            rec = ConnectionRecord(
                Path("m.json"), PROTOCOL_VERSION, "i1", "t1", os.getpid(),
                datetime.now(timezone.utc).isoformat(), "127.0.0.1", port, token, "0.1.0",
                datetime.now(timezone.utc).isoformat(), "live_candidate", "ok"
            )
            with BridgeClient(rec) as c:
                with self.assertRaises(BridgeRemoteError) as cm:
                    c.wait(mode="state", player_control=True, stable_ticks=3, timeout_ms=100)
            self.assertEqual("deadline_exceeded", cm.exception.code)
            self.assertIn("active_menu:GameMenu", str(cm.exception))
        finally:
            srv.close()
            t.join(timeout=1.0)


if __name__ == "__main__":
    unittest.main()

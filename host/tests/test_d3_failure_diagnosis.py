"""Offline unit tests for P1-D3 failure attribution, timeout diagnostics, and evidence gaps."""

from __future__ import annotations

import io
import json
import socket
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HOST_DIR = Path(__file__).resolve().parents[1]
if str(HOST_DIR) not in sys.path:
    sys.path.insert(0, str(HOST_DIR))

from stardew_devbridge.cli import main as cli_main
from stardew_devbridge.client import BridgeClient
from stardew_devbridge.diagnostics import (
    build_d3_comparison_report,
    build_synthetic_submitted_not_observed,
    simulate_unavailable_evidence_cases,
)
from stardew_devbridge.discovery import ConnectionRecord
from stardew_devbridge.input_actions import HostSendRecorder, _summarize_audit
from stardew_devbridge.scenarios.failure_diagnosis import run_intentional_wait_timeout


class _MockTimeoutServer:
    def __init__(self) -> None:
        self.token = "tok-d3-test"
        self.instance_id = "inst-d3-001"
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
        if op == "hello":
            return {"id": rid, "status": "ok", "load": 1, "data": {"instanceId": self.instance_id}}
        if op == "ui.inspect":
            return {"id": rid, "status": "ok", "load": 1, "data": {
                "instanceId": self.instance_id,
                "loadGeneration": 1,
                "layoutId": "lay-d3",
                "menuChain": [{"type": "StardewValley.Menus.GameMenu", "x": 10, "y": 10, "width": 800, "height": 600, "instanceId": 3}],
                "overlayMenuType": None,
                "isActiveWindow": True,
                "hasKeyboardFocus": True,
            }}
        if op == "wait":
            return {
                "id": rid,
                "status": "error",
                "load": 1,
                "error": {"code": "deadline_exceeded", "message": "Wait timed out."},
                "data": {
                    "mode": "state",
                    "blockers": ["active_menu:StardewValley.Menus.GameMenu", "player_not_free"],
                    "stableTicks": 0,
                    "activeMenuType": "StardewValley.Menus.GameMenu",
                    "isActiveWindow": True,
                    "hasKeyboardFocus": True,
                    "isPlayerFree": False,
                    "latestSeq": 42,
                },
            }
        if op == "events.since":
            return {"id": rid, "status": "ok", "load": 1, "data": {
                "events": [{"seq": 41, "kind": "menu.changed", "data": {"newMenu": "StardewValley.Menus.GameMenu"}}],
                "gap": False,
            }}
        return {"id": rid, "status": "error", "error": {"code": "unknown_op", "message": op}}


class TestD3FailureDiagnosis(unittest.TestCase):
    def _write_fixtures(self, td: Path) -> None:
        (td / "c1-live-results.json").write_text(json.dumps({
            "imeBaseline": {"queryOk": True, "blocksKeyboard": False},
            "steps": [{
                "step": "8_neg_wait_timeout_with_last_facts",
                "passed": True,
                "hostSendDelta": 0,
                "detail": {
                    "code": "deadline_exceeded",
                    "data": {
                        "mode": "state",
                        "blockers": ["active_menu:StardewValley.Menus.GameMenu", "player_not_free"],
                        "stableTicks": 0,
                        "activeMenuType": "StardewValley.Menus.GameMenu",
                        "isActiveWindow": True,
                        "hasKeyboardFocus": True,
                        "isPlayerFree": False,
                        "paused": False,
                        "gameTicks": 100,
                        "smapiTick": 99,
                        "latestSeq": 95,
                    },
                },
            }],
        }), encoding="utf-8")

        (td / "c2-live-results.json").write_text(json.dumps({
            "imeBaseline": {"queryOk": True, "blocksKeyboard": False},
            "checks": {
                "1_full_roundtrip": {
                    "load": 1,
                    "currentPageAfterClick": "StardewValley.Menus.SkillsPage",
                    "currentTabAfterClick": 1,
                    "clickResult": {
                        "source": "windows_sendinput",
                        "hostSends": [{}, {}],
                        "audit": {"samples": []},
                        "auditSummary": {"pressedCount": 1, "releasedCount": 1},
                        "releaseEvaluation": {"releaseConfirmed": True},
                    },
                    "capture": {"ok": True, "evidenceGap": False, "outputPath": r"C:\Users\Alice\ev\c2-skills.png"},
                    "logDelta": {
                        "matched": True,
                        "evidenceGap": False,
                        "gapReasons": [],
                        "startupErrorCount": 1,
                        "preOpErrorCount": 0,
                        "opDeltaErrorCount": 0,
                        "opDeltaErrors": [],
                    },
                },
                "2_resize_stale_reject_and_relocate": {
                    "oldLayoutId": "old-lay",
                    "newLayoutId": "new-lay",
                    "oldMenuInstanceId": 8,
                    "newMenuInstanceId": 9,
                    "staleSendDelta": 0,
                    "staleResult": {
                        "source": "windows_sendinput",
                        "error": {"code": "stale_target", "message": "layout_id_mismatch"},
                    },
                    "relocateSendDelta": 2,
                    "relocatePage": "StardewValley.Menus.SkillsPage",
                },
            },
        }), encoding="utf-8")

        (td / "d2-live-results.json").write_text(json.dumps({
            "imeBaseline": {"queryOk": True, "blocksKeyboard": False},
            "steps": {
                "1_open_k": {
                    "press": {
                        "load": 1,
                        "source": "windows_sendinput",
                        "hostSends": [{}, {}],
                        "auditSummary": {"pressedCount": 1, "releasedCount": 1, "suppressedAtPress": False, "suppressedAtRelease": True},
                        "audit": {
                            "samples": [
                                {"seq": 14, "stage": "update_ticking_recheck", "button": "K", "smapiTick": 2347, "gameTicks": 2128, "suppressed": True, "menuType": "ValleyTalkNext.Presentation.SettingsMenu"},
                                {"seq": 16, "stage": "button_released", "button": "K", "smapiTick": 2347, "gameTicks": 2129, "suppressed": True, "menuType": "ValleyTalkNext.Presentation.SettingsMenu"},
                            ],
                        },
                        "releaseEvaluation": {"releaseConfirmed": True},
                        "uiAfter": {
                            "isActiveWindow": True,
                            "hasKeyboardFocus": True,
                            "menuChain": [{"type": "ValleyTalkNext.Presentation.SettingsMenu"}],
                        },
                    },
                    "capture": {"ok": True, "evidenceGap": False, "outputPath": r"C:\Users\Alice\ev\d2-ref.png"},
                    "ticket": {"layoutId": "lay-vtn"},
                },
            },
        }), encoding="utf-8")

    def test_summarize_audit_includes_suppressed_points(self) -> None:
        audit = {
            "heldGameTicks": 1,
            "samples": [
                {"seq": 1, "stage": "button_pressed", "button": "K", "smapiTick": 10, "gameTicks": 10, "suppressed": False},
                {"seq": 2, "stage": "update_ticking_recheck", "button": "K", "smapiTick": 11, "gameTicks": 10, "suppressed": True, "menuType": "SomeMenu"},
                {"seq": 3, "stage": "button_released", "button": "K", "smapiTick": 11, "gameTicks": 11, "suppressed": True, "menuType": "SomeMenu"},
            ],
        }
        summary = _summarize_audit(audit)
        self.assertTrue(summary["suppressedObserved"])
        self.assertEqual(2, len(summary["suppressedPoints"]))
        self.assertEqual("update_ticking_recheck", summary["suppressedPoints"][0]["stage"])

    def test_build_d3_comparison_report_and_cli_sanitization(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ev = Path(td)
            self._write_fixtures(ev)
            out_path = ev / "out" / "d3-report.json"

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["d3-report", "--evidence-dir", str(ev), "--output", str(out_path)])
            self.assertEqual(0, rc)
            self.assertTrue(out_path.exists())
            raw_text = out_path.read_text(encoding="utf-8")
            self.assertNotIn(r"C:\Users\Alice", raw_text)

            report = json.loads(raw_text)
            by_id = {c["stepId"]: c for c in report["cases"]}

            # 1. C1 wait timeout
            wt = by_id["c1_wait_timeout_known_menu"]
            self.assertEqual("wait_timeout", wt["outcome"])
            self.assertFalse(wt["isProductFailure"])
            self.assertTrue(wt["noFollowupInputAppended"])
            self.assertEqual("not_guessed", wt["culpritModAttribution"])

            # 2. C2 stale reject separates startup error (1) from step delta (0)
            st = by_id["c2_resize_stale_target_rejected"]
            self.assertEqual("rejected_before_submit", st["outcome"])
            self.assertFalse(st["inputExecution"]["submitted"])
            self.assertEqual(1, st["logCorrelation"]["startupErrorCount"])
            self.assertEqual(0, st["logCorrelation"]["opDeltaErrorCount"])
            self.assertEqual("no_new_errors_verified", st["logCorrelation"]["statusLabel"])

            # 3. Observed input with deliberate wrong page expectation
            wp = by_id["c2_observed_input_deliberate_wrong_page"]
            self.assertEqual("expectation_mismatch", wp["outcome"])
            self.assertFalse(wp["isProductFailure"])
            self.assertTrue(wp["inputExecution"]["pressObserved"])

            # 4. D2 suppressed open success
            sup = by_id["d2_vtn_suppressed_and_opened_success"]
            self.assertEqual("passed", sup["outcome"])
            self.assertFalse(sup["isProductFailure"])
            self.assertTrue(sup["inputExecution"]["suppressedObserved"])
            self.assertEqual(2, len(sup["inputExecution"]["suppressedPoints"]))

            # 5. Synthetic submitted_not_observed explicitly tagged
            syn = by_id["synthetic_submitted_not_observed"]
            self.assertEqual("synthetic_offline", syn["evidenceSource"])
            self.assertEqual("submitted_not_observed", syn["outcome"])
            self.assertTrue(syn["inputExecution"]["submitted"])
            self.assertFalse(syn["inputExecution"]["pressObserved"])
            self.assertEqual("input", syn["nextCheckpoint"]["category"])

            # 6. Simulated log and capture gaps are strictly distinguished from clean pass
            lg = by_id["sim_evidence_gap_log_unavailable"]
            self.assertTrue(lg["logCorrelation"]["evidenceGap"])
            self.assertIsNone(lg["logCorrelation"]["opDeltaErrorCount"])
            self.assertEqual("evidence_gap_log_unavailable", lg["logCorrelation"]["statusLabel"])
            self.assertTrue(lg["unknownLinks"])

            cg = by_id["sim_evidence_gap_capture_unavailable"]
            self.assertTrue(cg["visualEvidence"]["evidenceGap"])
            self.assertEqual("evidence_gap_capture_unavailable", cg["visualEvidence"]["statusLabel"])
            self.assertTrue(cg["unknownLinks"])

    def test_run_intentional_wait_timeout_appends_zero_input(self) -> None:
        srv = _MockTimeoutServer()
        try:
            now_iso = datetime.now(timezone.utc).isoformat()
            rec = ConnectionRecord(
                file_path=Path("mock.json"),
                protocol_version=1,
                instance_id=srv.instance_id,
                log_tag="d3tag001",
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
            recorder = HostSendRecorder()
            with BridgeClient(rec) as client:
                diag = run_intentional_wait_timeout(
                    client,
                    recorder,
                    load=1,
                    expected_player_control=True,
                    timeout_ms=600,
                    capture_fn=lambda: {"ok": False, "evidenceGap": True, "reasons": ["window_not_foreground"]},
                )
            self.assertEqual("wait_timeout", diag["outcome"])
            self.assertFalse(diag["isProductFailure"])
            self.assertTrue(diag["noFollowupInputAppended"])
            self.assertEqual(0, diag["inputExecution"]["hostSendCount"])
            self.assertEqual("not_guessed", diag["culpritModAttribution"])
            self.assertTrue(diag["visualEvidence"]["evidenceGap"])
            self.assertEqual(1, len(diag["recentEvents"]))
        finally:
            srv.close()


if __name__ == "__main__":
    unittest.main()

"""Offline tests for P1-A2 launch identity, counterexamples, and SMAPI log parsing."""

from __future__ import annotations

import io
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

from stardew_devbridge.cli import main as cli_main
from stardew_devbridge.client import BridgeClient
from stardew_devbridge.identity import CandidateRecord, compute_sha256, evaluate_launch_identity
from stardew_devbridge.protocol import PROTOCOL_VERSION
from stardew_devbridge.smapi_log import SmapiLogReader, find_session_log


def _sample_log_text(
    log_tag: str,
    mods_dir: str,
    startup_extra: str = "",
    include_ready: bool = True,
    pre_op_extra: str = "",
    op_extra: str = "",
) -> str:
    parts = [
        "[09:00:00 INFO  SMAPI] SMAPI 4.5.2 with Stardew Valley 1.6.15 build 24356 on Windows 11",
        f"[09:00:00 INFO  SMAPI] Mods go here: {mods_dir}",
        "[09:00:00 TRACE SMAPI] Log started at 2027-01-01T01:00:00 UTC",
        "[09:00:01 ERROR EarlyMod] Boom before bridge connected in C:\\Users\\Alice\\secret\\file.json token=abc123",
        "   at EarlyMod.Entry() in C:\\Users\\Alice\\src\\Mod.cs:line 12",
    ]
    if startup_extra:
        parts.append(startup_extra)
    parts.append(f"[09:00:02 INFO  Stardew DevBridge] SDB-INSTANCE:{log_tag}")
    if include_ready:
        parts.append(f"[09:00:03 INFO  Stardew DevBridge] SDB-READY:{log_tag}")
    if pre_op_extra:
        parts.append(pre_op_extra)
    if op_extra:
        parts.append(op_extra)
    return "\n".join(parts) + "\n"


class TestA2LogParsing(unittest.TestCase):
    def test_finds_exact_log_by_tag_ignoring_newer_player2_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            real_log = log_dir / "SMAPI-latest.txt"
            other_log = log_dir / "SMAPI-latest-player2.txt"

            real_log.write_text(_sample_log_text("tag-real-01", r"I:\IsoMods"), encoding="utf-8")
            other_log.write_text(_sample_log_text("tag-other-99", r"I:\OtherMods"), encoding="utf-8")
            # Make other_log strictly newer on disk.
            now = time.time()
            os.utime(real_log, (now - 100, now - 100))
            os.utime(other_log, (now, now))

            match = find_session_log(log_dir, "tag-real-01")
            self.assertTrue(match.found)
            self.assertFalse(match.evidence_gap)
            assert match.identity is not None
            self.assertEqual(real_log, match.identity.path)

            missing = find_session_log(log_dir, "tag-nope")
            self.assertFalse(missing.found)
            self.assertTrue(missing.evidence_gap)
            self.assertEqual("instance_marker_not_found", missing.reason)

    def test_segments_startup_pre_op_op_delta_and_sanitizes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "SMAPI-latest.txt"
            base = _sample_log_text("tag-seg", r"I:\IsoMods")
            log_path.write_text(base, encoding="utf-8")

            pre_op = "[09:00:04 ERROR ExistingMod] Pre-existing error after ready\n"
            with log_path.open("ab") as f:
                f.write(pre_op.encode("utf-8"))
            op_start = log_path.stat().st_size

            op_line = "[09:00:05 ERROR OpMod] New error during op\n   at OpMod.Run()\n"
            with log_path.open("ab") as f:
                f.write(op_line.encode("utf-8"))
            op_end = log_path.stat().st_size

            match = find_session_log(tmp, "tag-seg")
            assert match.identity is not None
            reader = SmapiLogReader(match.identity, extra_secrets=("secret-xyz",))
            report = reader.build_session_report("tag-seg", op_start_offset=op_start, op_end_offset=op_end)

            self.assertFalse(report.evidence_gap)
            self.assertEqual(r"I:\IsoMods", report.mods_dir)
            self.assertEqual(1, len(report.startup_errors))
            self.assertIn("EarlyMod", report.startup_errors[0]["source"])
            self.assertIn("EarlyMod.Entry()", report.startup_errors[0]["summary"])
            self.assertNotIn("Alice", report.startup_errors[0]["summary"])
            self.assertNotIn("abc123", report.startup_errors[0]["summary"])
            self.assertEqual(1, len(report.pre_op_errors))
            self.assertEqual("ExistingMod", report.pre_op_errors[0]["source"])
            self.assertEqual(1, len(report.op_delta_errors))
            self.assertEqual("OpMod", report.op_delta_errors[0]["source"])

    def test_incomplete_tail_truncation_replacement_and_missing_ready_marker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "SMAPI-latest.txt"
            log_path.write_text(_sample_log_text("tag-gap", r"I:\IsoMods", include_ready=False), encoding="utf-8")

            match = find_session_log(tmp, "tag-gap")
            assert match.identity is not None
            reader = SmapiLogReader(match.identity)
            report_no_ready = reader.build_session_report("tag-gap")
            self.assertTrue(report_no_ready.evidence_gap)
            self.assertIn("ready_marker_missing", report_no_ready.gap_reasons)

            # Incomplete trailing line held back
            with log_path.open("ab") as f:
                f.write(b"[09:00:09 ERROR TailMod] half line without newline")
            sliced = reader.read_slice(0, None)
            self.assertTrue(sliced.has_incomplete_tail)
            self.assertFalse(any(e.source == "TailMod" for e in sliced.entries))

            # Truncation detected
            truncated = reader.read_slice(start_offset=999999)
            self.assertTrue(truncated.evidence_gap)
            self.assertEqual("log_truncated", truncated.gap_reason)

            # Replacement detected (different header content -> different sha256)
            log_path.write_text("REPLACED LOG HEADER " * 40 + "\n", encoding="utf-8")
            replaced = reader.read_slice(0, None)
            self.assertTrue(replaced.evidence_gap)
            self.assertEqual("log_file_replaced", replaced.gap_reason)


class TestA2IdentityCounterexamples(unittest.TestCase):
    def _setup_fixture(self, tmp: Path, dll_content: bytes = b"dll-v1"):
        mods_dir = tmp / "IsoMods"
        target_dir = mods_dir / "TargetMod"
        target_dir.mkdir(parents=True)
        dll_path = target_dir / "TargetMod.dll"
        dll_path.write_bytes(dll_content)
        sha = compute_sha256(dll_path) or ""

        launch_time = datetime.now(timezone.utc)
        # Ensure disk mtime is strictly before launch_time for clean baseline.
        pre_launch_ts = (launch_time - timedelta(seconds=30)).timestamp()
        os.utime(dll_path, (pre_launch_ts, pre_launch_ts))

        candidate = CandidateRecord(
            mod_unique_id="example.TargetMod",
            expected_version="1.2.3",
            configuration="Debug",
            build_id="build-001",
            isolated_mods_dir=str(mods_dir),
            entry_dll_relpath="TargetMod/TargetMod.dll",
            expected_sha256=sha,
            recorded_at_utc=(launch_time - timedelta(seconds=20)).isoformat(),
        )
        status_data = {"processStartTimeUtc": launch_time.isoformat()}
        mods_data = {
            "mods": [
                {"uniqueId": "example.TargetMod", "name": "TargetMod", "version": "1.2.3", "isContentPack": False}
            ]
        }
        return candidate, status_data, mods_data, dll_path, launch_time

    def test_verified_clean_launch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cand, status_data, mods_data, _, _ = self._setup_fixture(tmp_path)
            log_path = tmp_path / "SMAPI-latest.txt"
            log_path.write_text(_sample_log_text("tag-ok", cand.isolated_mods_dir), encoding="utf-8")
            match = find_session_log(tmp_path, "tag-ok")
            assert match.identity is not None
            report = SmapiLogReader(match.identity).build_session_report("tag-ok")

            ev = evaluate_launch_identity(cand, status_data, mods_data, report)
            self.assertEqual("verified", ev.candidate_identity)
            self.assertEqual("loaded", ev.registry_status)
            self.assertEqual("ok", ev.entry_initialization)
            self.assertEqual("not_evaluated", ev.business_outcome)
            self.assertTrue(ev.can_authorize_target_input)
            self.assertTrue(ev.can_signoff_fix)

    def test_counterexample_1_same_version_different_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cand, status_data, mods_data, dll_path, launch_time = self._setup_fixture(tmp_path, b"artifact-A")
            # Different artifact bytes, same version in mods.list, mtime still before launch.
            dll_path.write_bytes(b"artifact-B")
            pre_launch_ts = (launch_time - timedelta(seconds=10)).timestamp()
            os.utime(dll_path, (pre_launch_ts, pre_launch_ts))

            log_path = tmp_path / "SMAPI-latest.txt"
            log_path.write_text(_sample_log_text("tag-c1", cand.isolated_mods_dir), encoding="utf-8")
            match = find_session_log(tmp_path, "tag-c1")
            assert match.identity is not None
            report = SmapiLogReader(match.identity).build_session_report("tag-c1")

            ev = evaluate_launch_identity(cand, status_data, mods_data, report)
            self.assertEqual("mismatch", ev.candidate_identity)
            self.assertEqual("loaded", ev.registry_status)
            self.assertFalse(ev.can_authorize_target_input)
            self.assertFalse(ev.can_signoff_fix)
            self.assertTrue(ev.can_observe)

    def test_counterexample_2_registered_but_entry_failed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cand, status_data, mods_data, _, _ = self._setup_fixture(tmp_path)
            log_path = tmp_path / "SMAPI-latest.txt"
            entry_err = "[09:00:01 ERROR TargetMod] This mod failed in the Entry method: InvalidOperationException"
            log_path.write_text(
                _sample_log_text("tag-c2", cand.isolated_mods_dir, startup_extra=entry_err),
                encoding="utf-8",
            )
            match = find_session_log(tmp_path, "tag-c2")
            assert match.identity is not None
            report = SmapiLogReader(match.identity).build_session_report("tag-c2")

            ev = evaluate_launch_identity(cand, status_data, mods_data, report)
            self.assertEqual("verified", ev.candidate_identity)
            self.assertEqual("loaded", ev.registry_status)
            self.assertEqual("failed", ev.entry_initialization)
            self.assertFalse(ev.can_authorize_target_input)
            self.assertFalse(ev.can_signoff_fix)

    def test_counterexample_3_disk_dll_replaced_after_launch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cand, status_data, mods_data, dll_path, launch_time = self._setup_fixture(tmp_path, b"original")
            # Replace file on disk AFTER process launch.
            dll_path.write_bytes(b"replaced-after-launch")
            post_launch_ts = (launch_time + timedelta(seconds=10)).timestamp()
            os.utime(dll_path, (post_launch_ts, post_launch_ts))

            log_path = tmp_path / "SMAPI-latest.txt"
            log_path.write_text(_sample_log_text("tag-c3", cand.isolated_mods_dir), encoding="utf-8")
            match = find_session_log(tmp_path, "tag-c3")
            assert match.identity is not None
            report = SmapiLogReader(match.identity).build_session_report("tag-c3")

            ev = evaluate_launch_identity(cand, status_data, mods_data, report)
            self.assertEqual("insufficient_evidence", ev.candidate_identity)
            self.assertIn("disk_artifact_modified_after_launch", ev.reasons)
            self.assertFalse(ev.can_signoff_fix)
            self.assertTrue(ev.can_observe)


class TestA2EndToEndMockPeer(unittest.TestCase):
    def test_cli_inspect_launch_with_mock_peer(self) -> None:
        token = "secret-a2-peer-token"
        instance_id = "inst-a2-mock"
        log_tag = "taga2mock123"
        launch_time = datetime.now(timezone.utc)

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(2)
        port = srv.getsockname()[1]
        stop = threading.Event()

        def serve() -> None:
            srv.settimeout(0.1)
            while not stop.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                with conn:
                    buf = bytearray()
                    while not stop.is_set():
                        data = conn.recv(2048)
                        if not data:
                            break
                        buf.extend(data)
                        while b"\n" in buf:
                            line, _, rest = buf.partition(b"\n")
                            buf = bytearray(rest)
                            req = json.loads(line.decode("utf-8"))
                            op = req["op"]
                            rid = req["id"]
                            if op == "hello":
                                resp = {"id": rid, "status": "ok", "data": {"instanceId": instance_id, "logTag": log_tag}}
                            elif op == "status":
                                resp = {
                                    "id": rid,
                                    "status": "ok",
                                    "tick": 12,
                                    "load": 0,
                                    "data": {
                                        "instanceId": instance_id,
                                        "logTag": log_tag,
                                        "processStartTimeUtc": launch_time.isoformat(),
                                        "phase": "title",
                                        "isWorldReady": False,
                                    },
                                }
                            elif op == "mods.list":
                                resp = {
                                    "id": rid,
                                    "status": "ok",
                                    "tick": 12,
                                    "load": 0,
                                    "data": {
                                        "mods": [
                                            {"uniqueId": "example.TargetMod", "name": "TargetMod", "version": "1.2.3", "isContentPack": False}
                                        ]
                                    },
                                }
                            else:
                                resp = {"id": rid, "status": "error", "error": {"code": "unknown_op", "message": "nope"}}
                            conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))

        t = threading.Thread(target=serve, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                runtime_dir = tmp_path / "runtime"
                runtime_dir.mkdir()
                log_dir = tmp_path / "logs"
                log_dir.mkdir()
                mods_dir = tmp_path / "IsoMods"
                (mods_dir / "TargetMod").mkdir(parents=True)
                dll = mods_dir / "TargetMod" / "TargetMod.dll"
                dll.write_bytes(b"mock-dll")
                pre = (launch_time - timedelta(seconds=30)).timestamp()
                os.utime(dll, (pre, pre))

                (log_dir / "SMAPI-latest.txt").write_text(_sample_log_text(log_tag, str(mods_dir)), encoding="utf-8")
                # Write discovery record with current PID + start time via monkeypatch?
                # Simpler: test cli via discovery file with real current PID & skip start mismatch by probing directly.
                cand_path = tmp_path / "candidate.json"
                cand_path.write_text(
                    json.dumps({
                        "modUniqueId": "example.TargetMod",
                        "expectedVersion": "1.2.3",
                        "configuration": "Debug",
                        "buildId": "b1",
                        "isolatedModsDir": str(mods_dir),
                        "entryDllRelpath": "TargetMod/TargetMod.dll",
                        "expectedSha256": compute_sha256(dll),
                        "recordedAtUtc": (launch_time - timedelta(seconds=20)).isoformat(),
                    }),
                    encoding="utf-8",
                )

                from stardew_devbridge.discovery import _windows_probe_process
                _, my_start = _windows_probe_process(os.getpid())
                assert my_start is not None
                (runtime_dir / f"instance-{os.getpid()}-{instance_id}.json").write_text(
                    json.dumps({
                        "protocolVersion": PROTOCOL_VERSION,
                        "instanceId": instance_id,
                        "logTag": log_tag,
                        "pid": os.getpid(),
                        "processStartTimeUtc": my_start.isoformat(),
                        "host": "127.0.0.1",
                        "port": port,
                        "token": token,
                        "bridgeVersion": "0.1.0",
                        "createdAtUtc": launch_time.isoformat(),
                    }),
                    encoding="utf-8",
                )

                out = io.StringIO()
                with redirect_stdout(out):
                    rc = cli_main([
                        "--runtime-dir", str(runtime_dir),
                        "inspect-launch",
                        "--log-dir", str(log_dir),
                        "--candidate", str(cand_path),
                    ])
                self.assertEqual(0, rc)
                raw_out = out.getvalue()
                self.assertNotIn(token, raw_out)
                payload = json.loads(raw_out)
                self.assertTrue(payload["ok"])
                self.assertEqual("verified", payload["identityEvaluation"]["candidateIdentity"])
                self.assertEqual("loaded", payload["identityEvaluation"]["registryStatus"])
                self.assertEqual("ok", payload["identityEvaluation"]["entryInitialization"])
                self.assertTrue(payload["identityEvaluation"]["canSignoffFix"])
        finally:
            stop.set()
            srv.close()
            t.join(timeout=1.0)


if __name__ == "__main__":
    unittest.main()

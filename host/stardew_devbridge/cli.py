"""Thin CLI reusing BridgeClient (never accepts or prints raw tokens)."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Sequence

from .client import BridgeClient
from .diagnostics import build_d3_comparison_report
from .discovery import ConnectionRecord, discover_instances
from .identity import CandidateRecord, evaluate_launch_identity
from .input_actions import WindowsInputExecutor
from .protocol import BridgeProtocolError, BridgeRemoteError, redact_text
from .scenarios import run_hotbar_switch_roundtrip, run_vanilla_menu_roundtrip, select_direction_key
from .smapi_log import SmapiLogReader, find_session_log, sanitize_log_text
from .window_capture import capture_game_window, find_game_window


def _reject_token_flags(argv: Sequence[str]) -> str | None:
    for arg in argv:
        if arg == "--token" or arg.startswith("--token=") or arg == "-token":
            return "Passing raw tokens on the command line is forbidden; use discovery files."
    return None


def _select_instance(
    records: list[ConnectionRecord],
    instance_id: str | None,
) -> ConnectionRecord:
    if instance_id:
        for rec in records:
            if rec.instance_id == instance_id or rec.log_tag == instance_id:
                return rec
        raise BridgeProtocolError(f"No live instance matched {instance_id!r}.")
    if not records:
        raise BridgeProtocolError("No live DevBridge instances found.")
    if len(records) > 1:
        raise BridgeProtocolError("Multiple live DevBridge instances found; specify --instance.")
    return records[0]


def _default_log_dir() -> Path:
    app_data = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(app_data) / "StardewValley" / "ErrorLogs"


def _emit_json(obj: object, secrets: Sequence[str] = ()) -> None:
    text = json.dumps(obj, ensure_ascii=False, indent=2)
    sys.stdout.write(redact_text(text, secrets) + "\n")


def main(argv: Sequence[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    flag_error = _reject_token_flags(args_list)
    if flag_error is not None:
        _emit_json({"ok": False, "error": {"code": "forbidden_argument", "message": flag_error}})
        return 2

    parser = argparse.ArgumentParser(prog="stardew-devbridge", description="Stardew DevBridge CLI (A1/A2/B1/C1)")
    parser.add_argument("--runtime-dir", default=None, help="Override instance discovery directory")
    sub = parser.add_subparsers(dest="command", required=True)

    p_discover = sub.add_parser("discover", help="List discovered bridge instances")
    p_discover.add_argument("--include-stale", action="store_true", help="Include dead/mismatched records")

    p_status = sub.add_parser("status", help="Query status from a live bridge instance")
    p_status.add_argument("--instance", default=None, help="Instance ID or log tag")

    p_mods = sub.add_parser("mods", help="List registered mods from a live bridge instance")
    p_mods.add_argument("--instance", default=None, help="Instance ID or log tag")

    p_obs = sub.add_parser("observe", help="Capture minimal player/location/menu snapshot")
    p_obs.add_argument("--instance", default=None, help="Instance ID or log tag")
    p_obs.add_argument("--load", type=int, default=None, help="Expected load generation")

    p_ui = sub.add_parser("ui-inspect", help="Inspect menu chain, viewports, scales, and mouse coordinates")
    p_ui.add_argument("--instance", default=None, help="Instance ID or log tag")

    p_ev = sub.add_parser("events", help="Read recent bridge observation events")
    p_ev.add_argument("--instance", default=None, help="Instance ID or log tag")
    p_ev.add_argument("--after", type=int, default=0, help="Cursor sequence number")

    p_wait = sub.add_parser("wait-control", help="Wait for consecutive valid control-ready ticks")
    p_wait.add_argument("--instance", default=None, help="Instance ID or log tag")
    p_wait.add_argument("--stable-ticks", type=int, default=3, help="Required consecutive valid ticks")
    p_wait.add_argument("--timeout-ms", type=int, default=5000, help="Wait timeout in milliseconds")

    p_wait_ev = sub.add_parser("wait-event", help="Wait for matching bridge event after cursor sequence")
    p_wait_ev.add_argument("--instance", default=None, help="Instance ID or log tag")
    p_wait_ev.add_argument("--after", type=int, default=0, help="Cursor sequence number")
    p_wait_ev.add_argument("--kinds", default="", help="Comma-separated event kinds")
    p_wait_ev.add_argument("--timeout-ms", type=int, default=3000, help="Wait timeout in milliseconds")

    p_press = sub.add_parser("press", help="Send a formal Windows-foreground short key press")
    p_press.add_argument("--instance", default=None, help="Instance ID or log tag")
    p_press.add_argument("--button", required=True, help="Allowlisted keyboard button name")
    p_press.add_argument("--op-id", default=None, help="Unique operation ID")
    p_press.add_argument("--load", type=int, required=True, help="Explicit load generation")
    p_press.add_argument("--expected-menu", default=None, help="Expected active menu type")
    p_press.add_argument("--expected-layout", default=None, help="Expected layoutId")
    p_press.add_argument("--expected-tab", type=int, default=None, help="Expected active GameMenu tab")
    p_press.add_argument("--timeout-ms", type=int, default=3000, help="Overall deadline in milliseconds")
    p_press.add_argument("--wait-grant-sec", type=float, default=0.0, help="Optionally wait for sdb_auth grant")

    p_click = sub.add_parser("click", help="Position cursor and send a formal Windows-foreground MouseLeft click")
    p_click.add_argument("--instance", default=None, help="Instance ID or log tag")
    p_click.add_argument("--x", type=int, required=True, help="Target X coordinate")
    p_click.add_argument("--y", type=int, required=True, help="Target Y coordinate")
    p_click.add_argument("--space", choices=("raw", "ui"), default="ui", help="Coordinate space")
    p_click.add_argument("--op-id", default=None, help="Unique operation ID")
    p_click.add_argument("--load", type=int, required=True, help="Explicit load generation")
    p_click.add_argument("--expected-menu", default=None, help="Expected active menu type")
    p_click.add_argument("--expected-layout", default=None, help="Expected layoutId")
    p_click.add_argument("--expected-tab", type=int, default=None, help="Expected active GameMenu tab")
    p_click.add_argument("--timeout-ms", type=int, default=3000, help="Overall deadline in milliseconds")
    p_click.add_argument("--wait-grant-sec", type=float, default=0.0, help="Optionally wait for sdb_auth grant")

    p_scroll = sub.add_parser("scroll", help="Position cursor and send one standard Windows-foreground wheel step (+/-120)")
    p_scroll.add_argument("--instance", default=None, help="Instance ID or log tag")
    p_scroll.add_argument("--x", type=int, required=True, help="Target X coordinate")
    p_scroll.add_argument("--y", type=int, required=True, help="Target Y coordinate")
    p_scroll.add_argument("--delta", type=int, choices=(-120, 120), required=True, help="Single wheel detent (-120 or 120)")
    p_scroll.add_argument("--space", choices=("raw", "ui"), default="ui", help="Coordinate space")
    p_scroll.add_argument("--op-id", default=None, help="Unique operation ID")
    p_scroll.add_argument("--load", type=int, required=True, help="Explicit load generation")
    p_scroll.add_argument("--expected-menu", default=None, help="Expected active menu type")
    p_scroll.add_argument("--expected-layout", default=None, help="Expected layoutId")
    p_scroll.add_argument("--timeout-ms", type=int, default=3000, help="Overall deadline in milliseconds")
    p_scroll.add_argument("--wait-grant-sec", type=float, default=0.0, help="Optionally wait for sdb_auth grant")

    p_vrt = sub.add_parser("vanilla-roundtrip", help="Run C2 vanilla GameMenu -> SkillsPage -> close round-trip")
    p_vrt.add_argument("--instance", default=None, help="Instance ID or log tag")
    p_vrt.add_argument("--output", required=True, help="Key screenshot PNG path (SkillsPage)")
    p_vrt.add_argument("--log-dir", default=None, help="SMAPI ErrorLogs directory")
    p_vrt.add_argument("--op-prefix", default="c2-rt", help="Operation ID prefix")
    p_vrt.add_argument("--timeout-ms", type=int, default=3000, help="Per-step deadline in milliseconds")
    p_vrt.add_argument("--wait-grant-sec", type=float, default=0.0, help="Optionally wait for sdb_auth grant")

    p_wn = sub.add_parser("world-nearby", help="Query bounded nearby characters in current location")
    p_wn.add_argument("--instance", default=None, help="Instance ID or log tag")
    p_wn.add_argument("--radius", type=int, default=12, help="Search radius in tiles (1..32)")
    p_wn.add_argument("--max-count", type=int, default=20, help="Maximum characters to return (1..50)")
    p_wn.add_argument("--exclude-invisible", action="store_true", help="Exclude invisible characters")
    p_wn.add_argument("--load", type=int, default=None, help="Expected load generation")

    p_wt = sub.add_parser("world-tile", help="Inspect loaded map layers and Objects entry at tile (x,y)")
    p_wt.add_argument("--instance", default=None, help="Instance ID or log tag")
    p_wt.add_argument("--x", type=int, required=True, help="Tile X coordinate")
    p_wt.add_argument("--y", type=int, required=True, help="Tile Y coordinate")
    p_wt.add_argument("--layers", default="", help="Comma-separated layer IDs (max 8)")
    p_wt.add_argument("--load", type=int, default=None, help="Expected load generation")

    p_mv = sub.add_parser("move", help="Run bounded Windows-foreground short movement")
    p_mv.add_argument("--instance", default=None, help="Instance ID or log tag")
    p_mv.add_argument("--direction", choices=("up", "down", "left", "right"), required=True, help="Movement direction")
    p_mv.add_argument("--duration-ms", type=int, default=180, help="Hold duration cap in ms (50..1000)")
    p_mv.add_argument("--max-ticks", type=int, default=12, help="Game tick cap (1..45)")
    p_mv.add_argument("--op-id", default=None, help="Unique operation ID")
    p_mv.add_argument("--load", type=int, required=True, help="Explicit load generation")
    p_mv.add_argument("--timeout-ms", type=int, default=3000, help="Overall deadline in milliseconds")
    p_mv.add_argument("--wait-grant-sec", type=float, default=0.0, help="Optionally wait for sdb_auth grant")

    p_cap = sub.add_parser("capture-window", help="Capture the verified foreground game client area")
    p_cap.add_argument("--instance", default=None, help="Instance ID or log tag")
    p_cap.add_argument("--output", required=True, help="Destination PNG path")

    p_auth = sub.add_parser("auth-status", help="Show current input lease status")
    p_auth.add_argument("--instance", default=None, help="Instance ID or log tag")

    p_inspect = sub.add_parser("inspect-launch", help="Correlate status, mods.list, SMAPI log, and candidate record")
    p_inspect.add_argument("--instance", default=None, help="Instance ID or log tag")
    p_inspect.add_argument("--log-dir", default=None, help="SMAPI ErrorLogs directory")
    p_inspect.add_argument("--candidate", default=None, help="Optional candidate JSON file path")

    p_d3 = sub.add_parser("d3-report", help="Build offline P1-D3 failure attribution comparison report from existing evidence")
    p_d3.add_argument("--evidence-dir", required=True, help="Directory containing C1/C2/D2 live evidence JSON files")
    p_d3.add_argument("--output", default=None, help="Optional destination JSON path")

    ns = parser.parse_args(args_list)

    try:
        if ns.command == "d3-report":
            report = build_d3_comparison_report(ns.evidence_dir)
            text = redact_text(json.dumps(report, ensure_ascii=False, indent=2), ())
            if ns.output:
                out_p = Path(ns.output)
                out_p.parent.mkdir(parents=True, exist_ok=True)
                out_p.write_text(text + "\n", encoding="utf-8")
            sys.stdout.write(text + "\n")
            return 0

        if ns.command == "discover":
            records = discover_instances(runtime_dir=ns.runtime_dir, include_stale=ns.include_stale)
            _emit_json({"ok": True, "instances": [r.to_safe_dict() for r in records]})
            return 0

        records = discover_instances(runtime_dir=ns.runtime_dir, include_stale=False)
        rec = _select_instance(records, ns.instance)
        secrets = (rec.get_token_for_auth(),)

        if ns.command == "status":
            with BridgeClient(rec) as client:
                resp = client.status()
            _emit_json({"ok": True, "instance": rec.to_safe_dict(), "response": resp}, secrets=secrets)
            return 0

        if ns.command == "mods":
            with BridgeClient(rec) as client:
                resp = client.mods_list()
            _emit_json({"ok": True, "instance": rec.to_safe_dict(), "response": resp}, secrets=secrets)
            return 0

        if ns.command == "observe":
            with BridgeClient(rec) as client:
                resp = client.observe(load=ns.load)
            _emit_json({"ok": True, "instance": rec.to_safe_dict(), "response": resp}, secrets=secrets)
            return 0

        if ns.command == "ui-inspect":
            with BridgeClient(rec) as client:
                resp = client.ui_inspect()
            _emit_json({"ok": True, "instance": rec.to_safe_dict(), "response": resp}, secrets=secrets)
            return 0

        if ns.command == "events":
            with BridgeClient(rec) as client:
                resp = client.events_since(after=ns.after)
            _emit_json({"ok": True, "instance": rec.to_safe_dict(), "response": resp}, secrets=secrets)
            return 0

        if ns.command == "wait-control":
            with BridgeClient(rec) as client:
                resp = client.wait(mode="state", player_control=True, stable_ticks=ns.stable_ticks, timeout_ms=ns.timeout_ms)
            _emit_json({"ok": True, "instance": rec.to_safe_dict(), "response": resp}, secrets=secrets)
            return 0

        if ns.command == "wait-event":
            kinds = [k.strip() for k in ns.kinds.split(",") if k.strip()] or None
            with BridgeClient(rec) as client:
                resp = client.wait(mode="event", player_control=None, after=ns.after, kinds=kinds, timeout_ms=ns.timeout_ms)
            _emit_json({"ok": True, "instance": rec.to_safe_dict(), "response": resp}, secrets=secrets)
            return 0

        if ns.command == "press":
            op_id = ns.op_id or f"cli-press-{uuid.uuid4().hex[:12]}"
            with BridgeClient(rec, client_name="stardew-devbridge-cli") as client:
                if ns.wait_grant_sec > 0:
                    _wait_for_grant(client, ns.wait_grant_sec)
                executor = WindowsInputExecutor(client)
                res = executor.press_key(
                    op_id=op_id,
                    button=ns.button,
                    load=ns.load,
                    expected_menu_type=ns.expected_menu,
                    expected_layout_id=ns.expected_layout,
                    expected_active_tab=ns.expected_tab,
                    timeout_ms=ns.timeout_ms,
                )
            _emit_json(res, secrets=secrets)
            return 0 if res.get("ok") else 1

        if ns.command == "vanilla-roundtrip":
            with BridgeClient(rec, client_name="stardew-devbridge-cli") as client:
                if ns.wait_grant_sec > 0:
                    _wait_for_grant(client, ns.wait_grant_sec)
                executor = WindowsInputExecutor(client)
                res = run_vanilla_menu_roundtrip(
                    client=client,
                    executor=executor,
                    output_png=ns.output,
                    log_dir=ns.log_dir,
                    op_prefix=ns.op_prefix,
                    timeout_ms=ns.timeout_ms,
                )
            _emit_json(res, secrets=secrets)
            return 0 if res.get("ok") else 1

        if ns.command == "world-nearby":
            with BridgeClient(rec) as client:
                resp = client.world_nearby(
                    radius_tiles=ns.radius,
                    max_count=ns.max_count,
                    include_invisible=not ns.exclude_invisible,
                    load=ns.load,
                )
            _emit_json({"ok": True, "instance": rec.to_safe_dict(), "response": resp}, secrets=secrets)
            return 0

        if ns.command == "world-tile":
            layers = [x.strip() for x in ns.layers.split(",") if x.strip()] or None
            with BridgeClient(rec) as client:
                resp = client.world_tile(x=ns.x, y=ns.y, layers=layers, load=ns.load)
            _emit_json({"ok": True, "instance": rec.to_safe_dict(), "response": resp}, secrets=secrets)
            return 0

        if ns.command == "move":
            op_id = ns.op_id or f"cli-move-{uuid.uuid4().hex[:12]}"
            facing_map = {"up": 0, "right": 1, "down": 2, "left": 3}
            with BridgeClient(rec, client_name="stardew-devbridge-cli") as client:
                if ns.wait_grant_sec > 0:
                    _wait_for_grant(client, ns.wait_grant_sec)
                obs = client.observe(load=ns.load)["data"]
                btn = select_direction_key(obs.get("moveBindings"), ns.direction)
                executor = WindowsInputExecutor(client)
                res = executor.move_short(
                    op_id=op_id,
                    button=btn,
                    load=ns.load,
                    duration_ms=ns.duration_ms,
                    max_ticks=ns.max_ticks,
                    timeout_ms=ns.timeout_ms,
                    expected_direction=facing_map[ns.direction],
                )
            _emit_json(res, secrets=secrets)
            return 0 if res.get("ok") else 1

        if ns.command == "click":
            op_id = ns.op_id or f"cli-click-{uuid.uuid4().hex[:12]}"
            with BridgeClient(rec, client_name="stardew-devbridge-cli") as client:
                if ns.wait_grant_sec > 0:
                    _wait_for_grant(client, ns.wait_grant_sec)
                executor = WindowsInputExecutor(client)
                res = executor.click_point(
                    op_id=op_id,
                    x=ns.x,
                    y=ns.y,
                    space=ns.space,
                    load=ns.load,
                    expected_menu_type=ns.expected_menu,
                    expected_layout_id=ns.expected_layout,
                    expected_active_tab=ns.expected_tab,
                    timeout_ms=ns.timeout_ms,
                )
            _emit_json(res, secrets=secrets)
            return 0 if res.get("ok") else 1

        if ns.command == "scroll":
            op_id = ns.op_id or f"cli-scroll-{uuid.uuid4().hex[:12]}"
            with BridgeClient(rec, client_name="stardew-devbridge-cli") as client:
                if ns.wait_grant_sec > 0:
                    _wait_for_grant(client, ns.wait_grant_sec)
                executor = WindowsInputExecutor(client)
                res = executor.scroll_step(
                    op_id=op_id,
                    x=ns.x,
                    y=ns.y,
                    delta=ns.delta,
                    space=ns.space,
                    load=ns.load,
                    expected_menu_type=ns.expected_menu,
                    expected_layout_id=ns.expected_layout,
                    timeout_ms=ns.timeout_ms,
                )
            _emit_json(res, secrets=secrets)
            return 0 if res.get("ok") else 1

        if ns.command == "auth-status":
            with BridgeClient(rec) as client:
                resp = client.auth_status()
            _emit_json({"ok": True, "instance": rec.to_safe_dict(), "response": resp}, secrets=secrets)
            return 0

        if ns.command == "capture-window":
            win = find_game_window(rec.pid, rec.process_start_time_utc)
            if win is None:
                _emit_json({"ok": False, "evidenceGap": True, "reasons": ["game_window_not_found"]})
                return 1
            with BridgeClient(rec) as client:
                res = capture_game_window(client, win, ns.output)
            _emit_json(res, secrets=secrets)
            return 0 if res.get("ok") else 1

        if ns.command == "inspect-launch":
            with BridgeClient(rec) as client:
                status_resp = client.status()
                mods_resp = client.mods_list()
            log_dir = Path(ns.log_dir) if ns.log_dir else _default_log_dir()
            match = find_session_log(log_dir, rec.log_tag)
            result: dict[str, object] = {
                "ok": True,
                "instance": rec.to_safe_dict(),
                "status": status_resp.get("data"),
                "modsCount": len((mods_resp.get("data") or {}).get("mods") or []),
                "logMatch": {"found": match.found, "evidenceGap": match.evidence_gap, "reason": match.reason},
            }
            if match.found and match.identity is not None:
                reader = SmapiLogReader(match.identity, extra_secrets=secrets)
                log_report = reader.build_session_report(rec.log_tag)
                result["logSummary"] = {
                    "path": sanitize_log_text(log_report.log_path or "", secrets),
                    "modsDir": log_report.mods_dir,
                    "readyOffset": log_report.ready_offset,
                    "evidenceGap": log_report.evidence_gap,
                    "gapReasons": log_report.gap_reasons,
                    "startupErrorCount": len(log_report.startup_errors),
                    "startupErrors": log_report.startup_errors[:10],
                    "skippedMods": log_report.skipped_mods,
                    "entryFailedMods": log_report.entry_failed_mods,
                }
                if ns.candidate:
                    cand_raw = json.loads(Path(ns.candidate).read_text(encoding="utf-8"))
                    cand = CandidateRecord(
                        mod_unique_id=cand_raw["modUniqueId"],
                        expected_version=cand_raw["expectedVersion"],
                        configuration=cand_raw["configuration"],
                        build_id=cand_raw["buildId"],
                        isolated_mods_dir=cand_raw["isolatedModsDir"],
                        entry_dll_relpath=cand_raw["entryDllRelpath"],
                        expected_sha256=cand_raw["expectedSha256"],
                        recorded_at_utc=cand_raw["recordedAtUtc"],
                    )
                    evaluation = evaluate_launch_identity(
                        cand,
                        status_resp.get("data") or {},
                        mods_resp.get("data") or {},
                        log_report,
                    )
                    result["identityEvaluation"] = evaluation.to_dict()
            _emit_json(result, secrets=secrets)
            return 0

        _emit_json({"ok": False, "error": {"code": "unknown_command", "message": str(ns.command)}})
        return 2
    except BridgeRemoteError as exc:
        _emit_json({"ok": False, "error": {"code": exc.code, "message": str(exc)}, "data": exc.raw.get("data")})
        return 1
    except (BridgeProtocolError, OSError, KeyError, json.JSONDecodeError) as exc:
        _emit_json({"ok": False, "error": {"code": "protocol_error", "message": str(exc)}})
        return 1


def _wait_for_grant(client: BridgeClient, timeout_sec: float) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        au = client.auth_status()["data"]
        if au.get("callerAuthorized"):
            return True
        time.sleep(0.2)
    return False


if __name__ == "__main__":
    raise SystemExit(main())

"""P1-C2 vanilla GameMenu round-trip scenario (zero navigation screenshots, single key image)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from ..client import BridgeClient
from ..diff import diff_observe_snapshots
from ..input_actions import ALLOWED_VK_MAP, WindowsInputExecutor
from ..protocol import BridgeRemoteError
from ..smapi_log import SmapiLogReader, find_session_log
from ..window_capture import capture_game_window, find_game_window


def _default_log_dir() -> Path:
    app_data = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(app_data) / "StardewValley" / "ErrorLogs"


def select_menu_keys(menu_bindings: list[str] | None) -> tuple[str, str]:
    """Choose real open/close keys from Game1.options.menuButton intersected with allowlist."""
    valid = [k for k in (menu_bindings or []) if k in ALLOWED_VK_MAP and k != "MouseLeft"]
    if not valid:
        return "E", "Escape"
    if "E" in valid:
        open_key = "E"
    else:
        non_esc = [k for k in valid if k != "Escape"]
        open_key = non_esc[0] if non_esc else valid[0]
    close_key = "Escape" if "Escape" in valid else valid[0]
    return open_key, close_key


def find_vanilla_tab(ui_snap: dict[str, Any], tab_name: str) -> dict[str, Any] | None:
    vgm = ui_snap.get("vanillaGameMenu")
    if not isinstance(vgm, dict):
        return None
    for tab in vgm.get("tabs") or []:
        if isinstance(tab, dict) and tab.get("name") == tab_name:
            return tab
    return None


def _pick_alternate_visible_tab(ui_snap: dict[str, Any], exclude_name: str) -> dict[str, Any] | None:
    inv = find_vanilla_tab(ui_snap, "inventory")
    if inv and inv.get("name") != exclude_name and inv.get("isVisible") and inv.get("safeClickUi"):
        return inv
    vgm = ui_snap.get("vanillaGameMenu") or {}
    for tab in vgm.get("tabs") or []:
        if (
            isinstance(tab, dict)
            and tab.get("name") != exclude_name
            and tab.get("isVisible")
            and tab.get("safeClickUi")
            and tab.get("resolvedTabNumber") == tab.get("index")
        ):
            return tab
    return None


def run_vanilla_menu_roundtrip(
    client: BridgeClient,
    executor: WindowsInputExecutor,
    output_png: str | Path,
    log_dir: str | Path | None = None,
    load: int | None = None,
    op_prefix: str = "c2-rt",
    timeout_ms: int = 3000,
    window_finder: Any = find_game_window,
    capturer: Any = capture_game_window,
) -> dict[str, Any]:
    """Run one complete vanilla GameMenu -> SkillsPage -> close round-trip with 0 nav screenshots."""
    rec = client.record
    if load is None:
        st = client.status(timeout_ms=timeout_ms)["data"]
        load = int(st["loadGeneration"])

    # Prepare SMAPI log reader anchored BEFORE any action.
    actual_log_dir = Path(log_dir) if log_dir is not None else _default_log_dir()
    log_match = find_session_log(actual_log_dir, rec.log_tag)
    reader: SmapiLogReader | None = None
    op_start_offset: int | None = None
    startup_error_count: int | None = None
    pre_op_error_count: int | None = None
    log_gap_reasons: list[str] = []
    if log_match.found and log_match.identity is not None:
        reader = SmapiLogReader(log_match.identity, extra_secrets=(rec.get_token_for_auth(),))
        pre_report = reader.build_session_report(rec.log_tag)
        startup_error_count = len(pre_report.startup_errors)
        pre_op_error_count = len(pre_report.pre_op_errors)
        if pre_report.evidence_gap:
            log_gap_reasons.extend(pre_report.gap_reasons)
        try:
            op_start_offset = log_match.identity.path.stat().st_size
        except OSError:
            log_gap_reasons.append("op_start_stat_failed")
    else:
        log_gap_reasons.append(log_match.reason)

    before = client.observe(load=load, timeout_ms=timeout_ms)["data"]
    open_key, close_key = select_menu_keys(before.get("menuBindings"))
    if (before.get("menu") or {}).get("activeMenuType") is not None:
        return {
            "ok": False,
            "error": {"code": "menu_already_open", "message": "Round-trip requires starting with no active menu."},
            "before": before,
        }

    open_res = executor.press_key(f"{op_prefix}-open", open_key, load=load, timeout_ms=timeout_ms)
    if not open_res.get("ok"):
        return {"ok": False, "stage": "open_menu", "openResult": open_res}

    try:
        client.wait(
            mode="state",
            player_control=None,
            menu_type="StardewValley.Menus.GameMenu",
            stable_ticks=2,
            timeout_ms=timeout_ms,
            load=load,
        )
    except BridgeRemoteError as exc:
        return {"ok": False, "stage": "wait_menu_open", "openResult": open_res, "error": {"code": exc.code, "message": str(exc), "data": exc.raw.get("data")}}

    ui_open = client.ui_inspect(load=load, timeout_ms=timeout_ms)["data"]
    skills_tab = find_vanilla_tab(ui_open, "skills")
    if skills_tab is None:
        return {"ok": False, "stage": "locate_skills_tab", "error": {"code": "tab_not_found", "message": "GameMenu missing 'skills' tab."}, "uiOpen": ui_open}

    vgm = ui_open.get("vanillaGameMenu") or {}
    pre_switch_from_skills = False
    pre_switch_res: dict[str, Any] | None = None
    if vgm.get("currentTab") == skills_tab.get("index"):
        alt_tab = _pick_alternate_visible_tab(ui_open, "skills")
        if alt_tab is None:
            return {"ok": False, "stage": "pre_switch_from_skills", "error": {"code": "no_visible_alternate_tab", "message": "Already on skills tab and no alternate visible tab found."}, "uiOpen": ui_open}
        alt_pt = alt_tab["safeClickUi"]
        pre_switch_res = executor.click_point(
            f"{op_prefix}-preswitch-{alt_tab['name']}",
            int(alt_pt["x"]),
            int(alt_pt["y"]),
            space="ui",
            load=load,
            expected_menu_type="StardewValley.Menus.GameMenu",
            expected_layout_id=ui_open.get("layoutId"),
            expected_active_tab=vgm.get("currentTab"),
            timeout_ms=timeout_ms,
        )
        if not pre_switch_res.get("ok"):
            return {"ok": False, "stage": "pre_switch_from_skills", "preSwitchResult": pre_switch_res}
        pre_switch_from_skills = True
        ui_open = client.ui_inspect(load=load, timeout_ms=timeout_ms)["data"]
        vgm = ui_open.get("vanillaGameMenu") or {}
        skills_tab = find_vanilla_tab(ui_open, "skills")
        if skills_tab is None:
            return {"ok": False, "stage": "relocate_skills_tab", "error": {"code": "tab_not_found"}}

    if not skills_tab.get("isVisible") or not skills_tab.get("safeClickUi"):
        return {
            "ok": False,
            "stage": "skills_tab_not_clickable",
            "error": {"code": "tab_not_visible", "message": str(skills_tab.get("rejectReason"))},
            "skillsTab": skills_tab,
        }

    pt = skills_tab["safeClickUi"]
    click_res = executor.click_point(
        f"{op_prefix}-click-skills",
        int(pt["x"]),
        int(pt["y"]),
        space="ui",
        load=load,
        expected_menu_type="StardewValley.Menus.GameMenu",
        expected_layout_id=ui_open.get("layoutId"),
        expected_active_tab=vgm.get("currentTab"),
        timeout_ms=timeout_ms,
    )
    if not click_res.get("ok"):
        return {"ok": False, "stage": "click_skills", "clickResult": click_res, "skillsTab": skills_tab}

    ui_skills = client.ui_inspect(load=load, timeout_ms=timeout_ms)["data"]
    vgm_after = ui_skills.get("vanillaGameMenu") or {}
    skills_verified = (
        vgm_after.get("currentTab") == skills_tab.get("index")
        and vgm_after.get("currentPageType") == "StardewValley.Menus.SkillsPage"
    )

    win = window_finder(rec.pid, rec.process_start_time_utc)
    cap = capturer(client, win, output_png) if (win is not None and getattr(win, "is_foreground", False)) else {
        "ok": False, "evidenceGap": True, "reasons": ["window_not_foreground_or_missing"],
    }

    close_res = executor.press_key(f"{op_prefix}-close", close_key, load=load, timeout_ms=timeout_ms)
    handback: dict[str, Any]
    try:
        handback = client.wait(mode="state", player_control=True, stable_ticks=3, timeout_ms=timeout_ms, load=load)["data"]
        handback_ok = bool(handback.get("playerControl")) and int(handback.get("stableTicks") or 0) >= 3
    except BridgeRemoteError as exc:
        handback = {"error": exc.code, "message": str(exc), "data": exc.raw.get("data")}
        handback_ok = False

    after = client.observe(load=load, timeout_ms=timeout_ms)["data"]
    snap_diff = diff_observe_snapshots(before, after)

    op_delta_errors: list[dict[str, object]] = []
    if reader is not None and op_start_offset is not None:
        delta_slice = reader.read_slice(start_offset=op_start_offset)
        if delta_slice.evidence_gap and delta_slice.gap_reason:
            log_gap_reasons.append(delta_slice.gap_reason)
        if delta_slice.has_incomplete_tail:
            log_gap_reasons.append("incomplete_tail_at_op_end")
        op_delta_errors = [
            e.to_summary_dict((rec.get_token_for_auth(),))
            for e in delta_slice.entries
            if e.is_error
        ]

    log_delta = {
        "matched": log_match.found,
        "evidenceGap": len(log_gap_reasons) > 0,
        "gapReasons": log_gap_reasons,
        "startupErrorCount": startup_error_count,
        "preOpErrorCount": pre_op_error_count,
        "opDeltaErrorCount": len(op_delta_errors),
        "opDeltaErrors": op_delta_errors,
    }

    ok = (
        bool(open_res.get("ok"))
        and bool(click_res.get("ok"))
        and skills_verified
        and bool(cap.get("ok"))
        and bool(close_res.get("ok"))
        and handback_ok
        and bool(snap_diff.get("inventoryAndToolUnchanged"))
        and bool(snap_diff.get("menuRestored"))
        and len(op_delta_errors) == 0
    )

    return {
        "ok": ok,
        "instanceId": rec.instance_id,
        "logTag": rec.log_tag,
        "load": load,
        "bindingsUsed": {"open": open_key, "close": close_key, "availableMenuBindings": before.get("menuBindings")},
        "navigationScreenshotCount": 0,
        "keyScreenshotCount": 1 if cap.get("ok") else 0,
        "preSwitchFromSkills": pre_switch_from_skills,
        "preSwitchResult": pre_switch_res,
        "skillsTabTarget": skills_tab,
        "skillsVerified": skills_verified,
        "currentPageAfterClick": vgm_after.get("currentPageType"),
        "currentTabAfterClick": vgm_after.get("currentTab"),
        "openResult": open_res,
        "clickResult": click_res,
        "closeResult": close_res,
        "handbackOk": handback_ok,
        "handback": handback,
        "capture": cap,
        "snapshotDiff": snap_diff,
        "logDelta": log_delta,
        "hostSendCount": executor.recorder.count,
    }

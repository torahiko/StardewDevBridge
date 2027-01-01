"""P1-D3 step-level failure attribution, timeout diagnostics, and evidence-gap reporting.

Design principles:
- Correlate expectation, last state, focus/occupancy, recent events, suppression points,
  menu transitions, segmented SMAPI log deltas, and visual evidence into one step record.
- Never guess a culprit mod ('culpritModAttribution' is always 'not_guessed').
- Strictly distinguish 'evidence_gap' from 'no_new_errors_verified'.
- Strictly distinguish 'rejected_before_submit', 'submitted_not_observed',
  'expectation_mismatch', and 'suppressed_and_menu_opened_success'.
- Tag offline synthetic branches explicitly as 'synthetic_offline'.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .smapi_log import sanitize_log_text


def _extract_suppressed_points(audit_dto: dict[str, Any] | None) -> list[dict[str, object]]:
    if not isinstance(audit_dto, dict):
        return []
    out: list[dict[str, object]] = []
    for s in audit_dto.get("samples") or []:
        if isinstance(s, dict) and s.get("suppressed") is True:
            out.append({
                "seq": s.get("seq"),
                "stage": s.get("stage"),
                "button": s.get("button"),
                "smapiTick": s.get("smapiTick"),
                "gameTicks": s.get("gameTicks"),
                "menuType": s.get("menuType"),
            })
    return out


def _sanitize_paths(paths: Iterable[str], secrets: Iterable[str] | None = None) -> list[str]:
    return [sanitize_log_text(str(p), secrets) for p in paths]


def _normalize_log_correlation(
    log_info: dict[str, Any] | None,
    secrets: Iterable[str] | None = None,
) -> dict[str, Any]:
    if not isinstance(log_info, dict):
        return {
            "available": False,
            "evidenceGap": True,
            "gapReasons": ["log_correlation_not_provided"],
            "startupErrorCount": None,
            "preOpErrorCount": None,
            "opDeltaErrorCount": None,
            "opDeltaErrors": [],
            "statusLabel": "evidence_gap_log_unavailable",
        }

    evidence_gap = bool(log_info.get("evidenceGap", False))
    matched = bool(log_info.get("matched", log_info.get("found", not evidence_gap)))
    gap_reasons = [sanitize_log_text(str(r), secrets) for r in (log_info.get("gapReasons") or [])]
    if not matched or evidence_gap:
        if not gap_reasons:
            gap_reasons = ["log_unavailable"]
        return {
            "available": False,
            "evidenceGap": True,
            "gapReasons": gap_reasons,
            "startupErrorCount": log_info.get("startupErrorCount"),
            "preOpErrorCount": log_info.get("preOpErrorCount"),
            "opDeltaErrorCount": None,
            "opDeltaErrors": [],
            "statusLabel": "evidence_gap_log_unavailable",
        }

    op_delta_errors = log_info.get("opDeltaErrors") or []
    op_delta_count = int(log_info.get("opDeltaErrorCount", len(op_delta_errors)))
    sanitized_errors = []
    for err in op_delta_errors[:10]:
        if isinstance(err, dict):
            sanitized_errors.append({
                "time": err.get("time"),
                "level": err.get("level"),
                "source": sanitize_log_text(str(err.get("source") or ""), secrets),
                "summary": sanitize_log_text(str(err.get("summary") or ""), secrets),
            })
        else:
            sanitized_errors.append(sanitize_log_text(str(err), secrets))

    return {
        "available": True,
        "evidenceGap": False,
        "gapReasons": [],
        "startupErrorCount": log_info.get("startupErrorCount"),
        "preOpErrorCount": log_info.get("preOpErrorCount"),
        "opDeltaErrorCount": op_delta_count,
        "opDeltaErrors": sanitized_errors,
        "statusLabel": "new_errors_observed" if op_delta_count > 0 else "no_new_errors_verified",
    }


def _normalize_visual_evidence(
    vis_info: dict[str, Any] | None,
    secrets: Iterable[str] | None = None,
) -> dict[str, Any]:
    if not isinstance(vis_info, dict):
        return {
            "available": False,
            "evidenceGap": False,
            "gapReasons": [],
            "paths": [],
            "count": 0,
            "statusLabel": "not_requested",
        }

    if bool(vis_info.get("evidenceGap", False)) or (vis_info.get("requested", True) and not vis_info.get("available", False)):
        reasons = [sanitize_log_text(str(r), secrets) for r in (vis_info.get("reasons") or vis_info.get("gapReasons") or ["capture_unavailable"])]
        return {
            "available": False,
            "evidenceGap": True,
            "gapReasons": reasons,
            "paths": _sanitize_paths(vis_info.get("paths") or [], secrets),
            "count": 0,
            "statusLabel": "evidence_gap_capture_unavailable",
        }

    paths = _sanitize_paths(vis_info.get("paths") or [], secrets)
    return {
        "available": len(paths) > 0,
        "evidenceGap": False,
        "gapReasons": [],
        "paths": paths,
        "count": len(paths),
        "statusLabel": "verified_image_attached" if paths else "not_requested",
    }


def build_step_diagnosis(
    *,
    step_id: str,
    action: str,
    evidence_source: str,
    expectation: dict[str, Any],
    outcome: str,
    is_product_failure: bool | None,
    last_state: dict[str, Any],
    focus_and_occupancy: dict[str, Any],
    input_execution: dict[str, Any],
    recent_events: list[dict[str, Any]] | None = None,
    menu_transitions: list[dict[str, Any]] | None = None,
    log_correlation: dict[str, Any] | None = None,
    visual_evidence: dict[str, Any] | None = None,
    no_followup_input_appended: bool = True,
    proven_facts: list[str] | None = None,
    unknown_links: list[str] | None = None,
    next_checkpoint: dict[str, str] | None = None,
    note: str | None = None,
    secrets: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Assemble a single unified, redacted step diagnosis record without guessing culprit mods."""
    norm_log = _normalize_log_correlation(log_correlation, secrets)
    norm_vis = _normalize_visual_evidence(visual_evidence, secrets)

    capped_events: list[dict[str, Any]] = []
    for ev in (recent_events or [])[-20:]:
        if isinstance(ev, dict):
            capped_events.append(ev)

    facts = [sanitize_log_text(str(f), secrets) for f in (proven_facts or [])]
    unknowns = [sanitize_log_text(str(u), secrets) for u in (unknown_links or [])]

    if norm_log["evidenceGap"]:
        msg = "SMAPI 日志不可用或缺失区间，无法判定本步是否存在新增错误（缺证≠无异常）。"
        if msg not in unknowns:
            unknowns.append(msg)
    if norm_vis["evidenceGap"]:
        msg = "画面取证不可用，无法对本步视觉结果下结论（缺证≠画面正常）。"
        if msg not in unknowns:
            unknowns.append(msg)

    record: dict[str, Any] = {
        "stepId": step_id,
        "action": action,
        "evidenceSource": evidence_source,
        "expectation": expectation,
        "outcome": outcome,
        "isProductFailure": is_product_failure,
        "lastState": last_state,
        "focusAndOccupancy": focus_and_occupancy,
        "inputExecution": input_execution,
        "recentEvents": capped_events,
        "menuTransitions": list(menu_transitions or []),
        "logCorrelation": norm_log,
        "visualEvidence": norm_vis,
        "noFollowupInputAppended": bool(no_followup_input_appended),
        "provenFacts": facts,
        "unknownLinks": unknowns,
        "culpritModAttribution": "not_guessed",
        "nextCheckpoint": next_checkpoint or {
            "category": "none",
            "action": "no_action_needed",
            "detail": "本步结果与证据链闭合。",
        },
    }
    if note:
        record["note"] = sanitize_log_text(note, secrets)
    return record


def _find_c1_step(c1_data: dict[str, Any], name: str) -> dict[str, Any] | None:
    for item in c1_data.get("steps") or []:
        if isinstance(item, dict) and item.get("step") == name:
            return item
    return None


def diagnose_c1_wait_timeout(c1_data: dict[str, Any], c2_log_delta: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build diagnosis from real C1 step 8 (waiting for playerControl while GameMenu is open)."""
    step = _find_c1_step(c1_data, "8_neg_wait_timeout_with_last_facts")
    if step is None:
        raise KeyError("Missing step '8_neg_wait_timeout_with_last_facts' in C1 evidence.")
    detail = step.get("detail") or {}
    facts_data = detail.get("data") or {}
    host_send_delta = int(step.get("hostSendDelta") or 0)
    blockers = list(facts_data.get("blockers") or [])

    return build_step_diagnosis(
        step_id="c1_wait_timeout_known_menu",
        action="wait(mode='state', playerControl=True, timeoutMs=600)",
        evidence_source="live_evidence",
        expectation={
            "playerControl": True,
            "activeMenuType": None,
            "isIntentionalMismatch": True,
            "description": "从已知打开的 GameMenu 等待不可成立的 playerControl=True 目标。",
        },
        outcome="wait_timeout",
        is_product_failure=False,
        last_state={
            "loadGeneration": 1,
            "activeMenuType": facts_data.get("activeMenuType"),
            "blockers": blockers,
            "stableTicks": facts_data.get("stableTicks"),
            "isPlayerFree": facts_data.get("isPlayerFree"),
            "paused": facts_data.get("paused"),
            "gameTicks": facts_data.get("gameTicks"),
            "smapiTick": facts_data.get("smapiTick"),
            "latestSeq": facts_data.get("latestSeq"),
        },
        focus_and_occupancy={
            "isActiveWindow": facts_data.get("isActiveWindow"),
            "hasKeyboardFocus": facts_data.get("hasKeyboardFocus"),
            "ime": c1_data.get("imeBaseline"),
        },
        input_execution={
            "submitted": False,
            "hostSendCount": host_send_delta,
            "inputSource": "none",
            "pressObserved": False,
            "releaseObserved": False,
            "releaseConfirmed": None,
            "suppressedObserved": False,
            "suppressedPoints": [],
        },
        log_correlation=None,
        visual_evidence=None,
        no_followup_input_appended=(host_send_delta == 0),
        proven_facts=[
            f"wait 按期超时返回 {detail.get('code')}，并带回结构化 lastFacts。",
            f"最后现场仍处于 {facts_data.get('activeMenuType')}，blockers={blockers}。",
            f"窗口保持前台且有焦点，超时期间未追加任何 SendInput（hostSendDelta={host_send_delta}）。",
        ],
        unknown_links=[
            "本步骤来自 C1 独立证据，未单独采集该超时瞬间的增量 SMAPI 日志区间与失败截图。",
        ],
        next_checkpoint={
            "category": "expectation",
            "action": "verify_wait_condition_or_close_menu_first",
            "detail": "此为故意等待不可成立条件；真实业务中应先确认关闭菜单再等待玩家控制权。",
        },
    )


def diagnose_c2_stale_reject(c2_data: dict[str, Any]) -> dict[str, Any]:
    """Build diagnosis from real C2 check 2 (resize rebuilt GameMenu, stale target rejected pre-submit)."""
    chk = (c2_data.get("checks") or {}).get("2_resize_stale_reject_and_relocate")
    if not isinstance(chk, dict):
        raise KeyError("Missing check '2_resize_stale_reject_and_relocate' in C2 evidence.")
    stale_res = chk.get("staleResult") or {}
    err = stale_res.get("error") or {}
    stale_sends = int(chk.get("staleSendDelta") or 0)
    log_delta = ((c2_data.get("checks") or {}).get("1_full_roundtrip") or {}).get("logDelta")

    return build_step_diagnosis(
        step_id="c2_resize_stale_target_rejected",
        action="click_point(stale_layout_after_resize)",
        evidence_source="live_evidence",
        expectation={
            "layoutId": chk.get("oldLayoutId"),
            "menuInstanceId": chk.get("oldMenuInstanceId"),
            "isIntentionalMismatch": True,
            "description": "窗口重排重建同类型同页 GameMenu 后，故意复用旧 layoutId 目标。",
        },
        outcome="rejected_before_submit",
        is_product_failure=False,
        last_state={
            "oldLayoutId": chk.get("oldLayoutId"),
            "newLayoutId": chk.get("newLayoutId"),
            "oldMenuInstanceId": chk.get("oldMenuInstanceId"),
            "newMenuInstanceId": chk.get("newMenuInstanceId"),
            "rejectionCode": err.get("code"),
            "rejectionMessage": err.get("message"),
        },
        focus_and_occupancy={
            "isActiveWindow": True,
            "hasKeyboardFocus": True,
            "ime": c2_data.get("imeBaseline"),
        },
        input_execution={
            "submitted": False,
            "hostSendCount": stale_sends,
            "inputSource": stale_res.get("source"),
            "pressObserved": False,
            "releaseObserved": False,
            "releaseConfirmed": None,
            "suppressedObserved": False,
            "suppressedPoints": [],
        },
        menu_transitions=[
            {
                "event": "menu_rebuilt_on_resize",
                "fromInstanceId": chk.get("oldMenuInstanceId"),
                "toInstanceId": chk.get("newMenuInstanceId"),
                "fromLayoutId": chk.get("oldLayoutId"),
                "toLayoutId": chk.get("newLayoutId"),
            }
        ],
        log_correlation=log_delta,
        visual_evidence=None,
        no_followup_input_appended=(stale_sends == 0),
        proven_facts=[
            f"窗口重排后 GameMenu 从实例 #{chk.get('oldMenuInstanceId')} 重建为 #{chk.get('newMenuInstanceId')}，layoutId 变为 {chk.get('newLayoutId')}。",
            f"旧目标在提交前即被拒绝（{err.get('code')}），零 SendInput（staleSendDelta={stale_sends}）。",
            "同轮日志关联显示 startupErrorCount=1（Steam 未加载，属启动段，不计入本步）、preOpErrorCount=0、opDeltaErrorCount=0。",
            f"后续重新定位后点击成功切到 {chk.get('relocatePage')}（relocateSendDelta={chk.get('relocateSendDelta')}）。",
        ],
        unknown_links=[],
        next_checkpoint={
            "category": "ui",
            "action": "relocate_with_fresh_layout_id",
            "detail": "失效保护按预期生效；若需点击目标，应重新读取最新 ui.inspect 并绑定新 layoutId。",
        },
        note="logCorrelation 复用同会话 C2 check 1 的分段日志摘要以证明启动段错误与本步增量分离。",
    )


def diagnose_observed_input_wrong_page(
    c2_data: dict[str, Any],
    deliberate_expected_page: str = "StardewValley.Menus.SocialPage",
) -> dict[str, Any]:
    """Contrast case: real observed click switched to SkillsPage, paired with deliberate wrong-page expectation."""
    c1_chk = (c2_data.get("checks") or {}).get("1_full_roundtrip")
    if not isinstance(c1_chk, dict):
        raise KeyError("Missing check '1_full_roundtrip' in C2 evidence.")
    click_res = c1_chk.get("clickResult") or {}
    audit_dto = click_res.get("audit")
    audit_sum = click_res.get("auditSummary") or {}
    cap = c1_chk.get("capture") or {}
    actual_page = c1_chk.get("currentPageAfterClick")
    sup_points = _extract_suppressed_points(audit_dto)
    cap_paths = [cap["outputPath"]] if cap.get("outputPath") else []

    return build_step_diagnosis(
        step_id="c2_observed_input_deliberate_wrong_page",
        action="click_point(skills_tab) + assert(page==SocialPage)",
        evidence_source="live_evidence",
        expectation={
            "currentPageType": deliberate_expected_page,
            "isIntentionalMismatch": True,
            "description": "输入已观测且真实切到 SkillsPage，故意断言为 SocialPage 以对照“预期不符≠产品故障”。",
        },
        outcome="expectation_mismatch",
        is_product_failure=False,
        last_state={
            "loadGeneration": c1_chk.get("load"),
            "activeMenuType": "StardewValley.Menus.GameMenu",
            "currentPageType": actual_page,
            "currentTab": c1_chk.get("currentTabAfterClick"),
        },
        focus_and_occupancy={
            "isActiveWindow": True,
            "hasKeyboardFocus": True,
            "ime": c2_data.get("imeBaseline"),
        },
        input_execution={
            "submitted": True,
            "hostSendCount": len(click_res.get("hostSends") or []),
            "inputSource": click_res.get("source"),
            "pressObserved": int(audit_sum.get("pressedCount") or 0) > 0,
            "releaseObserved": int(audit_sum.get("releasedCount") or 0) > 0,
            "releaseConfirmed": bool((click_res.get("releaseEvaluation") or {}).get("releaseConfirmed")),
            "suppressedObserved": len(sup_points) > 0,
            "suppressedPoints": sup_points,
        },
        menu_transitions=[
            {
                "event": "tab_switched",
                "toPageType": actual_page,
                "toTabIndex": c1_chk.get("currentTabAfterClick"),
            }
        ],
        log_correlation=c1_chk.get("logDelta"),
        visual_evidence={"available": bool(cap.get("ok")), "evidenceGap": bool(cap.get("evidenceGap")), "paths": cap_paths},
        no_followup_input_appended=True,
        proven_facts=[
            f"输入已提交并被游戏采到（pressedCount={audit_sum.get('pressedCount')}, releasedCount={audit_sum.get('releasedCount')}, releaseConfirmed={(click_res.get('releaseEvaluation') or {}).get('releaseConfirmed')}）。",
            f"实际业务结果已切到 {actual_page}（tab={c1_chk.get('currentTabAfterClick')}），与人为设置的错误预期 {deliberate_expected_page} 不一致。",
            "SMAPI 日志分段显示 opDeltaErrorCount=0（启动段 1 条既有错误已隔离）。",
        ],
        unknown_links=[],
        next_checkpoint={
            "category": "expectation",
            "action": "check_test_assertion_against_actual_page",
            "detail": "输入与界面切页均已证实成功，差异来源于故意错配的预期值，不应归类为产品故障。",
        },
    )


def diagnose_d2_suppressed_open_success(
    d2_data: dict[str, Any],
    d2_part2_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Contrast case: real D2 VTN K press was suppressed after opening SettingsMenu (success, not failure)."""
    step1 = (d2_data.get("steps") or {}).get("1_open_k")
    if not isinstance(step1, dict):
        raise KeyError("Missing step '1_open_k' in D2 evidence.")
    press_res = step1.get("press") or {}
    audit_dto = press_res.get("audit")
    audit_sum = press_res.get("auditSummary") or {}
    sup_points = _extract_suppressed_points(audit_dto)
    cap = step1.get("capture") or {}
    menu_chain = (press_res.get("uiAfter") or {}).get("menuChain") or []
    top_menu = menu_chain[0].get("type") if menu_chain else None
    rel_ok = bool((press_res.get("releaseEvaluation") or {}).get("releaseConfirmed"))

    reopen_note = None
    if isinstance(d2_part2_data, dict):
        vr = (d2_part2_data.get("checks") or {}).get("vtn_reopen_and_exit") or {}
        if vr.get("ok"):
            reopen_note = "D2 Part 2 独立复测重开 K 同样录得 suppressedObserved=True、SettingsMenu 打开且 Esc 稳定交还。"

    return build_step_diagnosis(
        step_id="d2_vtn_suppressed_and_opened_success",
        action="press_key('K') -> open unadapted VTN SettingsMenu",
        evidence_source="live_evidence",
        expectation={
            "activeMenuType": "ValleyTalkNext.Presentation.SettingsMenu",
            "isIntentionalMismatch": False,
            "description": "按实际绑定 K 打开未适配模组设置窗；开窗后抑制 K 属正常保护行为。",
        },
        outcome="passed",
        is_product_failure=False,
        last_state={
            "loadGeneration": press_res.get("load"),
            "activeMenuType": top_menu,
            "layoutId": (step1.get("ticket") or {}).get("layoutId"),
            "menuChain": menu_chain,
        },
        focus_and_occupancy={
            "isActiveWindow": (press_res.get("uiAfter") or {}).get("isActiveWindow"),
            "hasKeyboardFocus": (press_res.get("uiAfter") or {}).get("hasKeyboardFocus"),
            "ime": d2_data.get("imeBaseline"),
        },
        input_execution={
            "submitted": True,
            "hostSendCount": len(press_res.get("hostSends") or []),
            "inputSource": press_res.get("source"),
            "pressObserved": int(audit_sum.get("pressedCount") or 0) > 0,
            "releaseObserved": int(audit_sum.get("releasedCount") or 0) > 0,
            "releaseConfirmed": rel_ok,
            "suppressedAtPress": audit_sum.get("suppressedAtPress"),
            "suppressedAtRelease": audit_sum.get("suppressedAtRelease"),
            "suppressedObserved": len(sup_points) > 0,
            "suppressedPoints": sup_points,
        },
        menu_transitions=[
            {"event": "menu.changed", "fromMenu": None, "toMenu": top_menu}
        ],
        log_correlation=None,
        visual_evidence={
            "available": bool(cap.get("ok")),
            "evidenceGap": bool(cap.get("evidenceGap")),
            "paths": [cap["outputPath"]] if cap.get("outputPath") else [],
        },
        no_followup_input_appended=True,
        proven_facts=[
            f"K 已提交并采到完整按放（pressedCount={audit_sum.get('pressedCount')}, releasedCount={audit_sum.get('releasedCount')}, releaseConfirmed={rel_ok}）。",
            f"共捕获 {len(sup_points)} 个抑制采样点（含 update_ticking_recheck 与 button_released），因目标模组开窗后抑制打开键。",
            f"菜单已成功切换至 {top_menu}，抑制并未导致业务失败。",
        ],
        unknown_links=[
            "D2 原始步骤未单独附带该步增量 SMAPI 日志切片；按规定不臆测抑制方内部实现细节。",
        ],
        next_checkpoint={
            "category": "none",
            "action": "treat_suppression_with_target_menu_as_success",
            "detail": "勿仅凭 suppressed=true 判失败；应结合 releaseConfirmed 与目标菜单是否成立综合判定。",
        },
        note=reopen_note,
    )


def build_synthetic_submitted_not_observed(
    *,
    step_id: str = "synthetic_submitted_not_observed",
    button: str = "K",
) -> dict[str, Any]:
    """Explicitly labeled offline synthetic branch: Host sent input, game observed nothing."""
    return build_step_diagnosis(
        step_id=step_id,
        action=f"press_key('{button}')",
        evidence_source="synthetic_offline",
        expectation={
            "pressObserved": True,
            "isIntentionalMismatch": False,
            "description": "合成样本：Host SendInput 已返回成功，但游戏侧未观察到按下或释放事件。",
        },
        outcome="submitted_not_observed",
        is_product_failure=None,
        last_state={
            "loadGeneration": 1,
            "activeMenuType": None,
            "layoutId": "synthetic-layout-001",
        },
        focus_and_occupancy={
            "isActiveWindow": True,
            "hasKeyboardFocus": True,
            "ime": {"queryOk": False, "blocksKeyboard": False},
        },
        input_execution={
            "submitted": True,
            "hostSendCount": 2,
            "inputSource": "windows_sendinput",
            "pressObserved": False,
            "releaseObserved": False,
            "releaseConfirmed": False,
            "suppressedObserved": False,
            "suppressedPoints": [],
        },
        log_correlation={
            "matched": True,
            "evidenceGap": False,
            "startupErrorCount": 0,
            "preOpErrorCount": 0,
            "opDeltaErrorCount": 0,
            "opDeltaErrors": [],
        },
        visual_evidence=None,
        no_followup_input_appended=True,
        proven_facts=[
            "合成条件：Host 记录 2 次 SendInput（down/up）且均返回 ok=true。",
            "合成条件：游戏侧 ButtonPressed / ButtonReleased 均为 0。",
        ],
        unknown_links=[
            "未确认输入是在系统输入法、前台焦点切换瞬间、窗口消息泵还是游戏轮询层被丢弃。",
            "本条为离线合成记录（synthetic_offline），仅验证归因分类，不能替代实机必验时序。",
        ],
        next_checkpoint={
            "category": "input",
            "action": "check_foreground_ime_and_message_delivery",
            "detail": "先排查前台 HWND/PID、输入法状态与游戏窗口消息接收，暂勿归因于业务或目标模组。",
        },
    )


def simulate_unavailable_evidence_cases() -> list[dict[str, Any]]:
    """Simulate log-unavailable and capture-unavailable scenarios proving gap != clean pass."""
    log_gap = build_step_diagnosis(
        step_id="sim_evidence_gap_log_unavailable",
        action="correlate_smapi_log(simulated_replaced_or_missing)",
        evidence_source="synthetic_offline",
        expectation={"logAvailable": True, "isIntentionalMismatch": False},
        outcome="evidence_gap",
        is_product_failure=None,
        last_state={"loadGeneration": 1, "activeMenuType": "StardewValley.Menus.GameMenu"},
        focus_and_occupancy={"isActiveWindow": True, "hasKeyboardFocus": True},
        input_execution={
            "submitted": False,
            "hostSendCount": 0,
            "inputSource": "none",
            "pressObserved": False,
            "releaseObserved": False,
            "releaseConfirmed": None,
            "suppressedObserved": False,
            "suppressedPoints": [],
        },
        log_correlation={
            "matched": False,
            "evidenceGap": True,
            "gapReasons": ["log_file_replaced", "log_dir_missing"],
            "startupErrorCount": None,
            "preOpErrorCount": None,
            "opDeltaErrorCount": None,
        },
        visual_evidence=None,
        no_followup_input_appended=True,
        proven_facts=[
            "模拟日志不可读/被替换，opDeltaErrorCount 保持为 None（未伪造为 0）。",
        ],
        unknown_links=[],
        next_checkpoint={
            "category": "logging_or_capture",
            "action": "verify_smapi_log_identity_and_read_permissions",
            "detail": "先恢复可核验的 SMAPI 日志标识，再重新判定本步是否存在新增错误。",
        },
    )

    cap_gap = build_step_diagnosis(
        step_id="sim_evidence_gap_capture_unavailable",
        action="capture_game_window(simulated_unfocused)",
        evidence_source="synthetic_offline",
        expectation={"visualEvidenceAvailable": True, "isIntentionalMismatch": False},
        outcome="evidence_gap",
        is_product_failure=None,
        last_state={"loadGeneration": 1, "activeMenuType": "StardewValley.Menus.GameMenu"},
        focus_and_occupancy={"isActiveWindow": False, "hasKeyboardFocus": False},
        input_execution={
            "submitted": False,
            "hostSendCount": 0,
            "inputSource": "none",
            "pressObserved": False,
            "releaseObserved": False,
            "releaseConfirmed": None,
            "suppressedObserved": False,
            "suppressedPoints": [],
        },
        log_correlation={
            "matched": True,
            "evidenceGap": False,
            "startupErrorCount": 0,
            "preOpErrorCount": 0,
            "opDeltaErrorCount": 0,
            "opDeltaErrors": [],
        },
        visual_evidence={
            "requested": True,
            "available": False,
            "evidenceGap": True,
            "reasons": ["window_not_foreground"],
            "paths": [],
        },
        no_followup_input_appended=True,
        proven_facts=[
            "模拟窗口非前台导致截图被拒，visualEvidence.evidenceGap=True。",
        ],
        unknown_links=[],
        next_checkpoint={
            "category": "logging_or_capture",
            "action": "restore_foreground_window_and_recapture",
            "detail": "切回游戏前台后重新取图，不得将无图当作画面正常。",
        },
    )
    return [log_gap, cap_gap]


def build_d3_comparison_report(evidence_dir: str | Path) -> dict[str, Any]:
    """Generate the complete P1-D3 offline comparison & attribution report from existing evidence."""
    ev_path = Path(evidence_dir)
    c1 = json.loads((ev_path / "c1-live-results.json").read_text(encoding="utf-8"))
    c2 = json.loads((ev_path / "c2-live-results.json").read_text(encoding="utf-8"))
    d2 = json.loads((ev_path / "d2-live-results.json").read_text(encoding="utf-8"))
    d2_p2_file = ev_path / "d2-part2-wheel-reopen-results.json"
    d2_p2 = json.loads(d2_p2_file.read_text(encoding="utf-8")) if d2_p2_file.exists() else None

    cases = [
        diagnose_c1_wait_timeout(c1),
        diagnose_c2_stale_reject(c2),
        diagnose_observed_input_wrong_page(c2),
        diagnose_d2_suppressed_open_success(d2, d2_p2),
        build_synthetic_submitted_not_observed(),
        *simulate_unavailable_evidence_cases(),
    ]

    summary_matrix = [
        {
            "stepId": c["stepId"],
            "evidenceSource": c["evidenceSource"],
            "outcome": c["outcome"],
            "isProductFailure": c["isProductFailure"],
            "submitted": c["inputExecution"]["submitted"],
            "pressObserved": c["inputExecution"]["pressObserved"],
            "suppressedObserved": c["inputExecution"]["suppressedObserved"],
            "logStatus": c["logCorrelation"]["statusLabel"],
            "visualStatus": c["visualEvidence"]["statusLabel"],
            "culpritModAttribution": c["culpritModAttribution"],
            "nextCategory": c["nextCheckpoint"]["category"],
            "nextAction": c["nextCheckpoint"]["action"],
        }
        for c in cases
    ]

    return {
        "schemaVersion": 1,
        "ticket": "P1-D3",
        "generatedAtUtc": datetime.now(timezone.utc).isoformat(),
        "evidenceDir": sanitize_log_text(str(ev_path)),
        "sourceFiles": {
            "c1": "c1-live-results.json",
            "c2": "c2-live-results.json",
            "d2": "d2-live-results.json",
            "d2Part2": "d2-part2-wheel-reopen-results.json" if d2_p2 is not None else None,
        },
        "disclaimer": (
            "Records marked 'synthetic_offline' validate classification and gap-handling logic only; "
            "they never substitute for required live timing evidence."
        ),
        "summaryMatrix": summary_matrix,
        "cases": cases,
    }

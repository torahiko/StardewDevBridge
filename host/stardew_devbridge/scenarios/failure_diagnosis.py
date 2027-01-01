"""Reusable P1-D3 timeout diagnostic helper (never appends follow-up input on timeout)."""

from __future__ import annotations

from typing import Any, Callable

from ..client import BridgeClient
from ..diagnostics import build_step_diagnosis
from ..input_actions import HostSendRecorder
from ..protocol import BridgeRemoteError


def run_intentional_wait_timeout(
    client: BridgeClient,
    recorder: HostSendRecorder,
    load: int,
    expected_menu_type: str | None = None,
    expected_player_control: bool | None = None,
    expected_page_type: str | None = None,
    timeout_ms: int = 600,
    log_correlation: dict[str, Any] | None = None,
    capture_fn: Callable[[], dict[str, Any]] | None = None,
    is_intentional_mismatch: bool = True,
    step_id: str = "intentional_wait_timeout",
) -> dict[str, Any]:
    """Wait for an unreachable target and emit a full step diagnosis with zero follow-up sends."""
    send_before = recorder.count
    ui_before = client.ui_inspect(load=load)["data"]
    last_facts: dict[str, Any] = {}
    timed_out = False
    error_code = ""
    error_msg = ""

    try:
        client.wait(
            mode="state",
            player_control=expected_player_control,
            menu_type=expected_menu_type,
            stable_ticks=3,
            timeout_ms=timeout_ms,
            load=load,
        )
    except BridgeRemoteError as exc:
        if exc.code != "deadline_exceeded":
            raise
        timed_out = True
        error_code = exc.code
        error_msg = str(exc)
        raw_data = exc.raw.get("data")
        if isinstance(raw_data, dict):
            last_facts = raw_data

    ui_after = client.ui_inspect(load=load)["data"]
    after_seq = max(0, int(last_facts.get("latestSeq") or 0) - 20)
    ev_resp = client.events_since(after=after_seq, max_count=20)["data"]
    recent_events = ev_resp.get("events") or []

    visual: dict[str, Any] | None = None
    if capture_fn is not None:
        cap = capture_fn()
        visual = {
            "requested": True,
            "available": bool(cap.get("ok")),
            "evidenceGap": bool(cap.get("evidenceGap", not cap.get("ok"))),
            "reasons": cap.get("reasons") or [],
            "paths": [cap["outputPath"]] if cap.get("outputPath") and cap.get("ok") else [],
        }

    send_after = recorder.count
    no_followup = send_after == send_before

    outcome = "wait_timeout" if timed_out else "passed"
    is_prod_fail: bool | None = False if (not timed_out or is_intentional_mismatch) else True

    return build_step_diagnosis(
        step_id=step_id,
        action=f"wait(menuType={expected_menu_type!r}, playerControl={expected_player_control!r}, timeoutMs={timeout_ms})",
        evidence_source="live_session",
        expectation={
            "expectedMenuType": expected_menu_type,
            "expectedPlayerControl": expected_player_control,
            "expectedPageType": expected_page_type,
            "isIntentionalMismatch": is_intentional_mismatch,
        },
        outcome=outcome,
        is_product_failure=is_prod_fail,
        last_state={
            "loadGeneration": load,
            "activeMenuType": last_facts.get("activeMenuType") or (
                (ui_after.get("menuChain") or [{}])[0].get("type") if ui_after.get("menuChain") else None
            ),
            "layoutId": ui_after.get("layoutId"),
            "menuChain": ui_after.get("menuChain"),
            "blockers": last_facts.get("blockers") or [],
            "stableTicks": last_facts.get("stableTicks"),
            "errorCode": error_code or None,
            "errorMessage": error_msg or None,
        },
        focus_and_occupancy={
            "isActiveWindow": ui_after.get("isActiveWindow"),
            "hasKeyboardFocus": ui_after.get("hasKeyboardFocus"),
            "overlayMenuType": ui_after.get("overlayMenuType"),
            "beforeLayoutId": ui_before.get("layoutId"),
        },
        input_execution={
            "submitted": False,
            "hostSendCount": send_after - send_before,
            "inputSource": "none",
            "pressObserved": False,
            "releaseObserved": False,
            "releaseConfirmed": None,
            "suppressedObserved": False,
            "suppressedPoints": [],
        },
        recent_events=recent_events,
        log_correlation=log_correlation,
        visual_evidence=visual,
        no_followup_input_appended=no_followup,
        proven_facts=[
            f"wait 超时={timed_out}，未追加任何输入操作（hostSendDelta={send_after - send_before}）。",
        ],
        next_checkpoint={
            "category": "expectation" if is_intentional_mismatch else "ui",
            "action": "inspect_last_facts_and_blockers",
            "detail": f"blockers={last_facts.get('blockers') or []}",
        },
    )

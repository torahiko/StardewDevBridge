"""Stardew DevBridge Python Host client (P1-A1/A2/B1/C1)."""

from .causality import FocusLossClassification, FocusLossObservation, classify_focus_loss_phase
from .client import BridgeClient
from .diagnostics import (
    build_d3_comparison_report,
    build_step_diagnosis,
    build_synthetic_submitted_not_observed,
    diagnose_c1_wait_timeout,
    diagnose_c2_stale_reject,
    diagnose_d2_suppressed_open_success,
    diagnose_observed_input_wrong_page,
    simulate_unavailable_evidence_cases,
)
from .diff import diff_observe_snapshots
from .discovery import ConnectionRecord, discover_instances
from .identity import CandidateRecord, LaunchIdentityEvaluation, evaluate_launch_identity
from .input_actions import ALLOWED_VK_MAP, HostSendRecord, HostSendRecorder, ImeWindowState, WindowsInputExecutor, get_window_ime_state
from .protocol import MAX_LINE_BYTES, PROTOCOL_VERSION, BridgeProtocolError, BridgeRemoteError
from .release_evidence import ReleaseEvaluation, ReleaseEvidence, evaluate_release_evidence
from .scenarios import (
    click_from_reference,
    run_hotbar_switch_roundtrip,
    run_intentional_wait_timeout,
    run_vanilla_menu_roundtrip,
    scroll_from_reference,
    select_direction_key,
    select_slot_key,
)
from .smapi_log import SessionLogReport, SmapiLogReader, find_session_log
from .window_capture import (
    GameWindowInfo,
    ReferenceImageTicket,
    capture_game_window,
    capture_reference_image,
    client_raw_to_screen,
    client_raw_to_ui,
    client_raw_to_world,
    find_game_window,
    measure_vertical_scroll_shift,
    screen_to_client_raw,
    ui_to_client_raw,
    validate_layout_freshness,
)

__all__ = [
    "ALLOWED_VK_MAP",
    "BridgeClient",
    "BridgeProtocolError",
    "BridgeRemoteError",
    "CandidateRecord",
    "ConnectionRecord",
    "FocusLossClassification",
    "FocusLossObservation",
    "GameWindowInfo",
    "HostSendRecord",
    "HostSendRecorder",
    "ImeWindowState",
    "LaunchIdentityEvaluation",
    "MAX_LINE_BYTES",
    "PROTOCOL_VERSION",
    "ReferenceImageTicket",
    "ReleaseEvaluation",
    "ReleaseEvidence",
    "SessionLogReport",
    "SmapiLogReader",
    "WindowsInputExecutor",
    "build_d3_comparison_report",
    "build_step_diagnosis",
    "build_synthetic_submitted_not_observed",
    "capture_game_window",
    "capture_reference_image",
    "classify_focus_loss_phase",
    "click_from_reference",
    "client_raw_to_screen",
    "client_raw_to_ui",
    "client_raw_to_world",
    "diagnose_c1_wait_timeout",
    "diagnose_c2_stale_reject",
    "diagnose_d2_suppressed_open_success",
    "diagnose_observed_input_wrong_page",
    "diff_observe_snapshots",
    "discover_instances",
    "evaluate_launch_identity",
    "evaluate_release_evidence",
    "find_game_window",
    "find_session_log",
    "get_window_ime_state",
    "measure_vertical_scroll_shift",
    "run_hotbar_switch_roundtrip",
    "run_intentional_wait_timeout",
    "run_vanilla_menu_roundtrip",
    "screen_to_client_raw",
    "scroll_from_reference",
    "select_direction_key",
    "select_slot_key",
    "simulate_unavailable_evidence_cases",
    "ui_to_client_raw",
    "validate_layout_freshness",
]

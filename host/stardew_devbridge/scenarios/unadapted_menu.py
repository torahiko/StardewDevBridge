"""General-purpose helpers for single-use reference-image UI clicking and wheel scrolling.

Contains NO target-mod hardcoding or assembly references.
"""

from __future__ import annotations

from typing import Any

from ..client import BridgeClient
from ..input_actions import WindowsInputExecutor
from ..protocol import DEFAULT_TIMEOUT_MS
from ..window_capture import ReferenceImageTicket


def click_from_reference(
    client: BridgeClient,
    executor: WindowsInputExecutor,
    ticket: ReferenceImageTicket,
    x: int,
    y: int,
    op_id: str,
    space: str = "ui",
    expected_menu_type: str | None = None,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    press_wait_ms: int = 250,
    settle_ms: int = 60,
) -> dict[str, Any]:
    """Validate a single-use ReferenceImageTicket and execute one formal click_point."""
    ui_now = client.ui_inspect(load=ticket.load_generation, timeout_ms=min(500, timeout_ms))["data"]
    valid, reasons = ticket.validate_for_action(ui_now)
    if not valid:
        return {
            "ok": False,
            "status": "error",
            "opId": op_id,
            "action": "click",
            "source": "windows_sendinput",
            "observationSource": "smapi_observer",
            "hostSends": [],
            "error": {"code": "stale_target", "message": ",".join(reasons)},
            "ticket": ticket.to_dict(),
        }

    ticket.consumed = True
    res = executor.click_point(
        op_id=op_id,
        x=x,
        y=y,
        space=space,
        load=ticket.load_generation,
        expected_layout_id=ticket.layout_id,
        expected_menu_type=expected_menu_type,
        expected_menu_chain=list(ticket.menu_chain),
        timeout_ms=timeout_ms,
        press_wait_ms=press_wait_ms,
        settle_ms=settle_ms,
    )
    res["ticket"] = ticket.to_dict()
    return res


def scroll_from_reference(
    client: BridgeClient,
    executor: WindowsInputExecutor,
    ticket: ReferenceImageTicket,
    x: int,
    y: int,
    delta: int,
    op_id: str,
    space: str = "ui",
    expected_menu_type: str | None = None,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    settle_ms: int = 120,
) -> dict[str, Any]:
    """Validate a single-use ReferenceImageTicket and execute one standard wheel step."""
    ui_now = client.ui_inspect(load=ticket.load_generation, timeout_ms=min(500, timeout_ms))["data"]
    valid, reasons = ticket.validate_for_action(ui_now)
    if not valid:
        return {
            "ok": False,
            "status": "error",
            "opId": op_id,
            "action": "scroll",
            "delta": delta,
            "source": "windows_sendinput",
            "observationSource": "smapi_observer",
            "hostSends": [],
            "error": {"code": "stale_target", "message": ",".join(reasons)},
            "ticket": ticket.to_dict(),
        }

    ticket.consumed = True
    res = executor.scroll_step(
        op_id=op_id,
        x=x,
        y=y,
        delta=delta,
        space=space,
        load=ticket.load_generation,
        expected_layout_id=ticket.layout_id,
        expected_menu_type=expected_menu_type,
        expected_menu_chain=list(ticket.menu_chain),
        timeout_ms=timeout_ms,
        settle_ms=settle_ms,
    )
    res["ticket"] = ticket.to_dict()
    return res

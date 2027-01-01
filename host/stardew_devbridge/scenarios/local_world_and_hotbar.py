"""P1-D1 local world, short movement, and synchronized two-slot hotbar round-trip helpers."""

from __future__ import annotations

from typing import Any

from ..client import BridgeClient
from ..input_actions import ALLOWED_VK_MAP, WindowsInputExecutor


def select_direction_key(move_bindings: dict[str, list[str]] | None, direction: str) -> str:
    """Pick an allowlisted real key from Game1.options move*Button bindings."""
    defaults = {"up": "W", "down": "S", "left": "A", "right": "D"}
    d = direction.lower()
    if d not in defaults:
        raise ValueError(f"Unsupported direction: {direction!r}")
    candidates = (move_bindings or {}).get(d) or []
    for key in candidates:
        if key in ALLOWED_VK_MAP and key != "MouseLeft":
            return key
    return defaults[d]


def select_slot_key(inventory_slot_bindings: list[list[str]] | None, slot_index: int) -> str | None:
    """Pick an allowlisted real key from Game1.options.inventorySlot1..12 (never uses toolbarSwap)."""
    if not (0 <= slot_index <= 11):
        raise ValueError(f"slot_index must be in 0..11, got {slot_index!r}")
    if not isinstance(inventory_slot_bindings, list) or slot_index >= len(inventory_slot_bindings):
        return None
    for key in inventory_slot_bindings[slot_index]:
        if key in ALLOWED_VK_MAP and key != "MouseLeft":
            return key
    return None


def _slot_map(obs_data: dict[str, Any]) -> dict[int, dict[str, Any]]:
    pl = obs_data.get("player") or {}
    out: dict[int, dict[str, Any]] = {}
    for entry in pl.get("watchedSlots") or []:
        if isinstance(entry, dict) and entry.get("slotIndex") is not None:
            out[int(entry["slotIndex"])] = entry
    return out


def _item_signature(slot: dict[str, Any] | None) -> tuple[object, ...]:
    if not isinstance(slot, dict):
        return (None, None, None, None)
    return (slot.get("status"), slot.get("qualifiedItemId"), slot.get("stack"), slot.get("isTool"))


def run_hotbar_switch_roundtrip(
    client: BridgeClient,
    executor: WindowsInputExecutor,
    slot_a: int,
    slot_b: int,
    load: int,
    op_prefix: str = "d1-hb",
    timeout_ms: int = 3000,
) -> dict[str, Any]:
    """Switch slot_a -> slot_b -> slot_a using real inventorySlot bindings with 3 synchronized two-slot snapshots."""
    if slot_a == slot_b or not (0 <= slot_a <= 11) or not (0 <= slot_b <= 11):
        return {"ok": False, "error": {"code": "invalid_field", "message": "slot_a and slot_b must be distinct integers in 0..11."}}

    snap_before = client.observe(load=load, slot_indices=[slot_a, slot_b], timeout_ms=timeout_ms)["data"]
    key_a = select_slot_key(snap_before.get("inventorySlotBindings"), slot_a)
    key_b = select_slot_key(snap_before.get("inventorySlotBindings"), slot_b)
    if key_a is None or key_b is None:
        return {"ok": False, "error": {"code": "slot_binding_unavailable", "message": f"Missing allowlisted binding for slot {slot_a} or {slot_b}."}}

    pl_before = snap_before.get("player") or {}
    # If not starting on slot_a, switch to slot_a first so before/mid/after form a clean round-trip.
    pre_align_res = None
    if pl_before.get("currentToolIndex") != slot_a:
        pre_align_res = executor.press_key(f"{op_prefix}-align-a", key_a, load=load, timeout_ms=timeout_ms)
        if not pre_align_res.get("ok"):
            return {"ok": False, "stage": "align_slot_a", "result": pre_align_res}
        snap_before = client.observe(load=load, slot_indices=[slot_a, slot_b], timeout_ms=timeout_ms)["data"]

    sw_b = executor.press_key(f"{op_prefix}-to-b", key_b, load=load, timeout_ms=timeout_ms)
    if not sw_b.get("ok"):
        return {"ok": False, "stage": "switch_to_b", "result": sw_b}
    snap_mid = client.observe(load=load, slot_indices=[slot_a, slot_b], timeout_ms=timeout_ms)["data"]

    sw_a = executor.press_key(f"{op_prefix}-to-a", key_a, load=load, timeout_ms=timeout_ms)
    if not sw_a.get("ok"):
        return {"ok": False, "stage": "switch_to_a", "result": sw_a}
    snap_after = client.observe(load=load, slot_indices=[slot_a, slot_b], timeout_ms=timeout_ms)["data"]

    map_b, map_m, map_a = _slot_map(snap_before), _slot_map(snap_mid), _slot_map(snap_after)
    pl_b, pl_m, pl_a = snap_before.get("player") or {}, snap_mid.get("player") or {}, snap_after.get("player") or {}

    both_slots_present = (
        slot_a in map_b and slot_b in map_b
        and slot_a in map_m and slot_b in map_m
        and slot_a in map_a and slot_b in map_a
    )
    items_unchanged = both_slots_present and (
        _item_signature(map_b[slot_a]) == _item_signature(map_m[slot_a]) == _item_signature(map_a[slot_a])
        and _item_signature(map_b[slot_b]) == _item_signature(map_m[slot_b]) == _item_signature(map_a[slot_b])
    )
    indices_ok = (
        pl_b.get("currentToolIndex") == slot_a
        and pl_m.get("currentToolIndex") == slot_b
        and pl_a.get("currentToolIndex") == slot_a
    )
    held_matches = both_slots_present and (
        _item_signature(pl_b.get("effectiveHeldItem")) == _item_signature(map_b[slot_a])
        and _item_signature(pl_m.get("effectiveHeldItem")) == _item_signature(map_m[slot_b])
        and _item_signature(pl_a.get("effectiveHeldItem")) == _item_signature(map_a[slot_a])
    )
    no_tool_used = (
        pl_b.get("usingTool") is False
        and pl_m.get("usingTool") is False
        and pl_a.get("usingTool") is False
    )

    ok = both_slots_present and items_unchanged and indices_ok and held_matches and no_tool_used
    return {
        "ok": ok,
        "slotA": slot_a,
        "slotB": slot_b,
        "bindingsUsed": {"slotA": key_a, "slotB": key_b},
        "preAlignResult": pre_align_res,
        "switchToBResult": sw_b,
        "switchToAResult": sw_a,
        "checks": {
            "bothSlotsPresent": both_slots_present,
            "itemsUnchanged": items_unchanged,
            "indicesOk": indices_ok,
            "heldMatchesSlot": held_matches,
            "noToolUsed": no_tool_used,
        },
        "snapshots": {
            "before": {"currentToolIndex": pl_b.get("currentToolIndex"), "usingTool": pl_b.get("usingTool"), "watchedSlots": pl_b.get("watchedSlots"), "effectiveHeldItem": pl_b.get("effectiveHeldItem")},
            "mid": {"currentToolIndex": pl_m.get("currentToolIndex"), "usingTool": pl_m.get("usingTool"), "watchedSlots": pl_m.get("watchedSlots"), "effectiveHeldItem": pl_m.get("effectiveHeldItem")},
            "after": {"currentToolIndex": pl_a.get("currentToolIndex"), "usingTool": pl_a.get("usingTool"), "watchedSlots": pl_a.get("watchedSlots"), "effectiveHeldItem": pl_a.get("effectiveHeldItem")},
        },
    }

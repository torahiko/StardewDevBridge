"""Snapshot diff helpers for P1-C2/D1 verifying unexpected item, tool, or state mutations."""

from __future__ import annotations

from typing import Any


def _slot_key(slot: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(slot, dict):
        return None
    return {
        "slotIndex": slot.get("slotIndex"),
        "status": slot.get("status"),
        "qualifiedItemId": slot.get("qualifiedItemId"),
        "stack": slot.get("stack"),
        "isTool": slot.get("isTool"),
        "isTemporaryItem": slot.get("isTemporaryItem"),
        "itemStowed": slot.get("itemStowed"),
        "legacyUnmigrated": slot.get("legacyUnmigrated"),
    }


def diff_observe_snapshots(before: dict[str, Any], after: dict[str, Any]) -> dict[str, object]:
    """Compare two observe snapshots and flag any inventory/tool/menu differences."""
    changes: list[dict[str, object]] = []
    unexpected: list[dict[str, object]] = []

    def _cmp(field: str, a: object, b: object, is_unexpected: bool) -> None:
        if a != b:
            entry = {"field": field, "before": a, "after": b}
            changes.append(entry)
            if is_unexpected:
                unexpected.append(entry)

    loc_b = (before.get("location") or {}).get("name")
    loc_a = (after.get("location") or {}).get("name")
    _cmp("location.name", loc_b, loc_a, is_unexpected=True)

    pb = before.get("player") or {}
    pa = after.get("player") or {}
    _cmp("player.tileX", pb.get("tileX"), pa.get("tileX"), is_unexpected=False)
    _cmp("player.tileY", pb.get("tileY"), pa.get("tileY"), is_unexpected=False)
    _cmp("player.facingDirection", pb.get("facingDirection"), pa.get("facingDirection"), is_unexpected=False)

    inv_fields = (
        ("player.currentToolIndex", pb.get("currentToolIndex"), pa.get("currentToolIndex")),
        ("player.usingTool", pb.get("usingTool"), pa.get("usingTool")),
        ("player.selectedSlot", _slot_key(pb.get("selectedSlot")), _slot_key(pa.get("selectedSlot"))),
        ("player.effectiveHeldItem", _slot_key(pb.get("effectiveHeldItem")), _slot_key(pa.get("effectiveHeldItem"))),
    )
    for name, vb, va in inv_fields:
        _cmp(name, vb, va, is_unexpected=True)

    wb = [_slot_key(s) for s in (pb.get("watchedSlots") or [])]
    wa = [_slot_key(s) for s in (pa.get("watchedSlots") or [])]
    if wb or wa:
        _cmp("player.watchedSlots", wb, wa, is_unexpected=True)

    mb = (before.get("menu") or {}).get("activeMenuType")
    ma = (after.get("menu") or {}).get("activeMenuType")
    _cmp("menu.activeMenuType", mb, ma, is_unexpected=True)

    return {
        "inventoryAndToolUnchanged": len([c for c in unexpected if c["field"].startswith("player.")]) == 0,
        "menuRestored": mb == ma,
        "changes": changes,
        "unexpectedChanges": unexpected,
    }

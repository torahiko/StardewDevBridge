"""Layered release evidence evaluation separating executor, SMAPI, game-visible, OS key state, and business recovery."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ReleaseEvidence:
    path: str  # "smapi_synthetic" | "windows"
    executor_ended: bool
    smapi_released: bool | None
    suppressed_at_press: bool | None
    suppressed_at_release: bool | None
    game_visible_pressed: bool | None
    game_visible_released: bool | None
    system_key_released: bool | None  # required when path == "windows"
    business_recovered: bool | None
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReleaseEvaluation:
    release_confirmed: bool
    business_recovery_confirmed: bool
    stop_and_inspect: bool
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "releaseConfirmed": self.release_confirmed,
            "businessRecoveryConfirmed": self.business_recovery_confirmed,
            "stopAndInspect": self.stop_and_inspect,
            "reasons": list(self.reasons),
        }


def evaluate_release_evidence(ev: ReleaseEvidence) -> ReleaseEvaluation:
    reasons: list[str] = []

    if not ev.executor_ended:
        reasons.append("executor_not_ended")

    # Never infer OS key release from a suppressed SMAPI ButtonReleased event.
    if ev.path == "windows":
        if ev.system_key_released is not True:
            reasons.append("system_key_not_confirmed_released")
            if ev.smapi_released is True and ev.suppressed_at_release is True:
                reasons.append("smapi_release_may_be_masked_by_suppression")
    elif ev.path == "smapi_synthetic":
        if ev.smapi_released is not True:
            reasons.append("smapi_release_not_confirmed")
    else:
        reasons.append(f"unknown_input_path:{ev.path}")

    # Always-released game-visible state while suppressed does NOT prove press+release occurred.
    if ev.game_visible_pressed is False and ev.suppressed_at_press is True:
        reasons.append("game_visible_press_not_seen_due_to_suppression")
    if ev.game_visible_pressed is True and ev.game_visible_released is not True:
        reasons.append("game_visible_release_not_confirmed")

    release_confirmed = (
        ev.executor_ended
        and (ev.system_key_released is True if ev.path == "windows" else ev.smapi_released is True)
        and not (ev.game_visible_pressed is True and ev.game_visible_released is not True)
    )
    business_ok = release_confirmed and (ev.business_recovered is True)
    stop_and_inspect = not release_confirmed

    return ReleaseEvaluation(
        release_confirmed=release_confirmed,
        business_recovery_confirmed=business_ok,
        stop_and_inspect=stop_and_inspect,
        reasons=tuple(reasons),
    )

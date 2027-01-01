"""Focus-loss timing classification using same-end ordering and causal edges (never wall-clock subtraction)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class FocusLossObservation:
    """Causal ordering facts for a single opId (seq values are strictly game-side EventRingBuffer seqs)."""

    submit_seq_before: int | None
    focus_lost_seq: int | None
    first_press_seq: int | None
    first_release_seq: int | None
    # True only when we have verified no input sampling ran between submit and focus loss.
    verified_no_sample_between_submit_and_focus_loss: bool
    # True when Host never received the push notification (must NOT be equated with not_sampled).
    host_press_receipt_received: bool
    focus_loss_observed: bool
    has_gap: bool = False
    # True only when every intervening sample tick was explicitly logged as unsampled/not down.
    verified_all_intervening_samples_unsampled: bool = False


@dataclass(frozen=True)
class FocusLossClassification:
    phase: str  # "before_submit" | "after_submit_before_press" | "after_press_before_release" | "after_release" | "insufficient_evidence"
    evidence_gap: bool
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "phase": self.phase,
            "evidenceGap": self.evidence_gap,
            "reasons": list(self.reasons),
        }


def classify_focus_loss_phase(obs: FocusLossObservation) -> FocusLossClassification:
    reasons: list[str] = []

    if obs.has_gap:
        return FocusLossClassification("insufficient_evidence", True, ("event_buffer_gap",))
    if not obs.focus_loss_observed or obs.focus_lost_seq is None:
        return FocusLossClassification("insufficient_evidence", True, ("focus_loss_not_observed",))
    if obs.submit_seq_before is None:
        return FocusLossClassification("insufficient_evidence", True, ("submit_anchor_missing",))

    # Note: host_press_receipt_received == False NEVER implies first_press_seq is None!
    if not obs.host_press_receipt_received and obs.first_press_seq is not None:
        reasons.append("game_sampled_press_before_host_receipt")

    if obs.focus_lost_seq < obs.submit_seq_before:
        return FocusLossClassification("before_submit", False, tuple(reasons))

    # If game recorded press strictly BEFORE focus loss:
    if obs.first_press_seq is not None and obs.first_press_seq < obs.focus_lost_seq:
        if obs.first_release_seq is not None and obs.first_release_seq <= obs.focus_lost_seq:
            return FocusLossClassification("after_release", False, tuple(reasons))
        return FocusLossClassification("after_press_before_release", False, tuple(reasons))

    # If focus loss happened strictly before press AND after submit:
    if obs.first_press_seq is not None and obs.focus_lost_seq < obs.first_press_seq:
        return FocusLossClassification("after_submit_before_press", False, tuple(reasons))

    # No press event was ever recorded on game side:
    if obs.first_press_seq is None:
        if obs.verified_no_sample_between_submit_and_focus_loss:
            reasons.append("verified_no_sample_before_focus_loss")
            return FocusLossClassification("after_submit_before_press", False, tuple(reasons))
        if obs.verified_all_intervening_samples_unsampled:
            reasons.append("verified_all_intervening_samples_unsampled")
            return FocusLossClassification("after_submit_before_press", False, tuple(reasons))
        if not obs.host_press_receipt_received:
            reasons.append("missing_host_receipt_not_proof_of_unsampled")
        reasons.append("cannot_prove_no_sample_between_submit_and_focus_loss")
        return FocusLossClassification("insufficient_evidence", True, tuple(reasons))

    # Exact same seq collision (rare/synthetic tie) -> insufficient evidence.
    reasons.append("ambiguous_same_sequence_order")
    return FocusLossClassification("insufficient_evidence", True, tuple(reasons))

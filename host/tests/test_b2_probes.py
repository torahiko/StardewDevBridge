"""Offline tests for P1-B2 Windows safety guard, pre-send checks, and path safety stopping."""

from __future__ import annotations

import unittest

from stardew_devbridge.b2_probes import (
    PathSafetyTracker,
    WindowsInputSafetyGuard,
    check_windows_presend,
)
from stardew_devbridge.causality import FocusLossObservation, classify_focus_loss_phase


class TestB2WindowsProbesOffline(unittest.TestCase):
    def test_presend_rejects_bad_foreground_wrong_cursor_and_already_down(self) -> None:
        r1 = check_windows_presend(
            expected_hwnd=100,
            expected_pid=500,
            button="E",
            fg_probe=lambda: (200, 600),
            os_down_probe=lambda _: False,
        )
        self.assertFalse(r1.allowed)
        self.assertIn("foreground_mismatch", r1.reason)

        r2 = check_windows_presend(
            expected_hwnd=100,
            expected_pid=500,
            button="MouseLeft",
            require_cursor_over_game=True,
            fg_probe=lambda: (100, 500),
            cursor_pid_probe=lambda: 999,
            os_down_probe=lambda _: False,
        )
        self.assertFalse(r2.allowed)
        self.assertIn("cursor_over_wrong_window", r2.reason)

        r3 = check_windows_presend(
            expected_hwnd=100,
            expected_pid=500,
            button="D",
            fg_probe=lambda: (100, 500),
            os_down_probe=lambda _: True,
        )
        self.assertFalse(r3.allowed)
        self.assertIn("os_button_already_down", r3.reason)

    def test_safety_guard_releases_on_exception_without_receipt(self) -> None:
        sent: list[tuple[str, bool]] = []
        os_state = {"D": False}

        def fake_sender(btn: str, down: bool) -> bool:
            sent.append((btn, down))
            os_state[btn] = down
            return True

        guard = WindowsInputSafetyGuard(sender=fake_sender, os_down_probe=lambda b: os_state.get(b, False))
        try:
            self.assertTrue(guard.press_down("D"))
            raise RuntimeError("simulated_disconnect_or_timeout")
        except RuntimeError:
            pass
        finally:
            cleanup = guard.release_all_and_verify(settle_sec=0)

        self.assertEqual([("D", True), ("D", False)], sent)
        self.assertTrue(cleanup["allReleased"])
        self.assertEqual([], cleanup["stillDown"])

    def test_safety_tracker_isolates_stopped_path_and_action(self) -> None:
        tracker = PathSafetyTracker()
        tracker.mark_unsafe("smapi_synthetic", "keyboard_short_press", "late_fire_after_focus_restore")
        self.assertFalse(tracker.is_allowed("smapi_synthetic", "keyboard_short_press"))
        # Other actions/paths are NOT automatically eliminated.
        self.assertTrue(tracker.is_allowed("smapi_synthetic", "short_move"))
        self.assertTrue(tracker.is_allowed("windows", "keyboard_short_press"))

    def test_focus_loss_classification_covers_late_fire_and_verified_zero_sample(self) -> None:
        late_fire = classify_focus_loss_phase(
            FocusLossObservation(
                submit_seq_before=10,
                focus_lost_seq=11,
                first_press_seq=14,
                first_release_seq=15,
                verified_no_sample_between_submit_and_focus_loss=True,
                host_press_receipt_received=True,
                focus_loss_observed=True,
            )
        )
        self.assertEqual("after_submit_before_press", late_fire.phase)
        self.assertFalse(late_fire.evidence_gap)

        zero_sample_no_press = classify_focus_loss_phase(
            FocusLossObservation(
                submit_seq_before=20,
                focus_lost_seq=21,
                first_press_seq=None,
                first_release_seq=None,
                verified_no_sample_between_submit_and_focus_loss=True,
                host_press_receipt_received=False,
                focus_loss_observed=True,
            )
        )
        self.assertEqual("after_submit_before_press", zero_sample_no_press.phase)
        self.assertFalse(zero_sample_no_press.evidence_gap)
        self.assertIn("verified_no_sample_before_focus_loss", zero_sample_no_press.reasons)

        explicit_intervening = classify_focus_loss_phase(
            FocusLossObservation(
                submit_seq_before=30,
                focus_lost_seq=33,
                first_press_seq=None,
                first_release_seq=None,
                verified_no_sample_between_submit_and_focus_loss=False,
                verified_all_intervening_samples_unsampled=True,
                host_press_receipt_received=False,
                focus_loss_observed=True,
            )
        )
        self.assertEqual("after_submit_before_press", explicit_intervening.phase)
        self.assertFalse(explicit_intervening.evidence_gap)
        self.assertIn("verified_all_intervening_samples_unsampled", explicit_intervening.reasons)

        unverified = classify_focus_loss_phase(
            FocusLossObservation(
                submit_seq_before=40,
                focus_lost_seq=43,
                first_press_seq=None,
                first_release_seq=None,
                verified_no_sample_between_submit_and_focus_loss=False,
                verified_all_intervening_samples_unsampled=False,
                host_press_receipt_received=False,
                focus_loss_observed=True,
            )
        )
        self.assertEqual("insufficient_evidence", unverified.phase)
        self.assertTrue(unverified.evidence_gap)


if __name__ == "__main__":
    unittest.main()

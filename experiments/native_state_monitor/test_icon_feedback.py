"""Offline regressions for temporal icon evidence and count-based feedback."""
from __future__ import annotations

import random
import unittest
from unittest.mock import patch

import numpy as np

from icon_feedback import IconFeedbackConfig, NativeIconFeedbackController
from icon_live import IconStabilizer, LiveIconReader, PARTS


def frame(*parts, unmatched=0):
    boxes = [{"part": part, "score": 0.9, "matched": True} for part in parts]
    boxes.extend({"part": "chest", "score": 0.1, "matched": False}
                 for _ in range(unmatched))
    return {"valid": True, "readable": True, "boxes": boxes,
            "candidates": len(boxes), "red_boxes_present": bool(boxes)}


def confirmed(*parts, trusted=True):
    return {"valid": True, "readable": True, "red_boxes_present": True,
            "red_confirmed": True, "count": len(parts),
            "count_trusted": trusted, "parts": list(parts)}


class StabilizerTests(unittest.TestCase):
    def test_two_consecutive_frames_and_independent_holds(self):
        stabilizer = IconStabilizer()
        self.assertEqual(stabilizer.update(frame("arm_left", "leg_right"), 0)["parts"], [])
        second = stabilizer.update(frame("arm_left", "leg_right"), 0.1)
        self.assertEqual(second["count"], 2)
        held = stabilizer.update(frame("arm_left"), 0.5)
        self.assertEqual(held["parts"], ["arm_left", "leg_right"])
        self.assertEqual(held["held_parts"], ["leg_right"])
        expired = stabilizer.update(frame("arm_left"), 0.91)
        self.assertEqual(expired["parts"], ["arm_left"])

    def test_unmatched_frame_breaks_confirmation(self):
        stabilizer = IconStabilizer()
        stabilizer.update(frame("arm_left"), 0)
        stabilizer.update(frame(unmatched=1), 0.1)
        self.assertEqual(stabilizer.update(frame("arm_left"), 0.2)["parts"], [])
        self.assertEqual(stabilizer.update(frame("arm_left"), 0.3)["parts"], ["arm_left"])

    def test_held_arm_and_current_leg_do_not_create_trusted_double_count(self):
        # Live seq 5203 had one right-leg box and an older held right arm.
        stabilizer = IconStabilizer()
        controller = NativeIconFeedbackController()
        stabilizer.update(frame("arm_right"), 0)
        arm = stabilizer.update(frame("arm_right"), 0.1)
        controller.update(arm, 0.1)
        fallback = controller.update(stabilizer.update(frame("leg_right"), 0.2), 0.2)[0]
        self.assertEqual(fallback.reason, "visual_icon_part_fallback")
        held = stabilizer.update(frame("leg_right"), 0.3)
        self.assertEqual(held["candidates"], 1)
        self.assertEqual(held["parts"], ["arm_right", "leg_right"])
        self.assertEqual(held["held_parts"], ["arm_right"])
        self.assertFalse(held["count_trusted"])
        self.assertEqual(controller.update(held, 0.3), [])
        self.assertEqual(controller.strength, 15)
        expired = stabilizer.update(frame("leg_right"), 0.91)
        self.assertEqual(expired["parts"], ["leg_right"])
        self.assertTrue(expired["count_trusted"])

    def test_no_red_or_invalid_clears_immediately(self):
        for clearing in (frame(), {"valid": False, "readable": False}):
            with self.subTest(clearing=clearing):
                stabilizer = IconStabilizer()
                stabilizer.update(frame("arm_left"), 0)
                stabilizer.update(frame("arm_left"), 0.1)
                self.assertEqual(stabilizer.update(clearing, 0.2)["parts"], [])
                self.assertEqual(stabilizer.update(frame("arm_left"), 0.3)["parts"], [])

    def test_long_gap_and_clock_regression_clear_confirmation(self):
        stabilizer = IconStabilizer()
        stabilizer.update(frame("arm_left"), 0)
        stabilizer.update(frame("arm_left"), 0.1)
        self.assertEqual(stabilizer.update(frame("arm_left"), 2)["parts"], [])
        self.assertFalse(stabilizer.update(frame("arm_left"), 1)["valid"])

    def test_unmatched_candidates_and_duplicates_keep_count_uncertain(self):
        stabilizer = IconStabilizer()
        stabilizer.update(frame("arm_left", unmatched=1), 0)
        result = stabilizer.update(frame("arm_left", unmatched=1), 0.1)
        self.assertEqual(result["candidates"], 2)
        self.assertEqual(len(result["boxes"]), 2)
        self.assertEqual(result["parts"], ["arm_left"])
        self.assertFalse(result["count_trusted"])
        duplicate = stabilizer.update(frame("arm_left", "arm_left"), 0.2)
        self.assertEqual(duplicate["count"], 1)
        self.assertFalse(duplicate["count_trusted"])


class FakeCapture:
    def __init__(self):
        self.monitors = [{}, {"left": 0, "top": 0, "width": 200, "height": 100}]
        self.image = np.zeros((100, 200, 4), dtype=np.uint8)
        self.fail = False
        self.closed = False

    def grab(self, monitor):
        if self.fail:
            raise OSError("fake capture failure")
        return self.image

    def close(self):
        self.closed = True


class ReaderTests(unittest.TestCase):
    def setUp(self):
        self.capture = FakeCapture()
        self.bounds = (0, 0, 200, 100)
        self.now = 0
        self.reader = LiveIconReader(
            capture=self.capture, templates={part: None for part in PARTS},
            game_bounds=lambda: self.bounds, expected_size=(200, 100),
            clock=lambda: self.now)
        self.addCleanup(self.reader.close)

    def establish_icon(self):
        boxes = [{"x": 2, "y": 2, "w": 20, "h": 20}]
        with patch("icon_live.find_red_boxes", return_value=boxes), patch(
                "icon_live.classify_candidate", return_value=("arm_left", 0.9)):
            self.reader.read()
            self.now = 0.1
            self.assertEqual(self.reader.read()["count"], 1)

    def test_background_size_and_capture_failures_clear_old_parts(self):
        for failure in ("background", "size", "shape", "grab"):
            with self.subTest(failure=failure):
                self.setUp()
                self.establish_icon()
                if failure == "background":
                    self.bounds = None
                elif failure == "size":
                    self.reader.expected_size = (1920, 1080)
                elif failure == "shape":
                    self.capture.image = np.zeros((80, 200, 4), dtype=np.uint8)
                else:
                    self.capture.fail = True
                self.now = 0.2
                failed = self.reader.read()
                self.assertFalse(failed["valid"])
                self.assertIsNone(failed["count"])
                self.assertEqual(failed["parts"], [])
                if failure == "grab":
                    self.assertTrue(self.capture.closed)

    def test_foreground_changed_during_capture_and_close(self):
        self.reader._game_bounds = unittest.mock.Mock(side_effect=[self.bounds, None])
        self.assertEqual(self.reader.read()["reason"], "foreground_changed_during_capture")
        self.reader.close()
        self.assertTrue(self.capture.closed)
        self.assertEqual(self.reader.read()["reason"], "reader_closed")

    def test_reset_requires_fresh_confirmation_without_closing_capture(self):
        self.establish_icon()
        self.reader.reset()
        self.assertFalse(self.capture.closed)
        boxes = [{"x": 2, "y": 2, "w": 20, "h": 20}]
        with patch("icon_live.find_red_boxes", return_value=boxes), patch(
                "icon_live.classify_candidate", return_value=("arm_left", 0.9)):
            self.now = 0.2
            self.assertIsNone(self.reader.read()["count"])
            self.now = 0.3
            self.assertEqual(self.reader.read()["count"], 1)


class FeedbackTests(unittest.TestCase):
    def test_count_strengths_increase_and_zero_or_invalid_stops(self):
        controller = NativeIconFeedbackController()
        for count in range(1, 6):
            command = controller.update(confirmed(*PARTS[:count]), count)[0]
            self.assertEqual(command.kind, "sustain_start")
            self.assertEqual(command.strength, (15, 18, 21, 24, 27)[count - 1])
        self.assertEqual(controller.update({"valid": True, "readable": True,
                                           "red_boxes_present": False}, 6)[0].kind,
                         "sustain_stop")
        controller.update(confirmed("arm_left"), 7)
        self.assertEqual(controller.update(None, 8)[0].kind, "sustain_stop")
        self.assertEqual(controller.strength, 0)

    def test_three_to_zero_adds_once_until_recovery(self):
        controller = NativeIconFeedbackController()
        icons = confirmed("arm_left", "leg_left")
        healthy = (3, 3, 3, 3, 3)
        injured = (3, 0, 3, 0, 3)
        controller.update(icons, 0, levels=healthy)
        self.assertEqual(controller.update(icons, 0.1, levels=injured)[0].strength, 21)
        self.assertEqual(controller.update(icons, 0.2, levels=injured), [])
        self.assertEqual(controller.update(icons, 0.3, levels=healthy)[0].strength, 18)
        # The old minor tier pulses never enter this policy.
        self.assertEqual(controller.update(icons, 0.4, levels=(3, 2, 3, 3, 3)), [])

    def test_uncertain_count_uses_only_confirmed_part_priority(self):
        controller = NativeIconFeedbackController(rng=random.Random(4))
        icons = confirmed("chest", "leg_right", "arm_left", "arm_right", trusted=False)
        command = controller.update(icons, 0)[0]
        self.assertIn(command.limb, ("arm_left", "arm_right"))
        self.assertEqual(command.strength, 15)
        self.assertEqual(controller.update(icons, 0.1), [])
        self.assertEqual(controller.update(confirmed("chest", "leg_right", trusted=False), 0.2)[0].limb,
                         "leg_right")
        self.assertEqual(controller.update(confirmed("chest", trusted=False), 0.3)[0].limb,
                         "chest")
        no_part = confirmed(trusted=False)
        self.assertEqual(controller.update(no_part, 0.4)[0].kind, "sustain_stop")

    def test_first_two_frame_confirmation_preserves_three_to_zero_bonus(self):
        controller = NativeIconFeedbackController()
        no_red = {"valid": True, "readable": True, "red_boxes_present": False}
        self.assertEqual(controller.update(no_red, 0, levels=(3, 3, 3, 3, 3)), [])
        first = confirmed("arm_left")
        first["red_confirmed"] = False
        self.assertEqual(controller.update(first, 0.1, levels=(3, 0, 3, 3, 3)), [])
        commands = controller.update(confirmed("arm_left"), 0.2, levels=(3, 0, 3, 3, 3))
        self.assertEqual(commands[0].strength, 18)

    def test_identity_invalid_and_reset_remove_bonus(self):
        controller = NativeIconFeedbackController()
        icons = confirmed("arm_left")
        controller.update(icons, 10, levels=(3, 3, 3, 3, 3), session="a", generation=1)
        controller.update(icons, 11, levels=(3, 0, 3, 3, 3), session="a", generation=1)
        commands = controller.update(icons, 0, levels=(3, 0, 3, 3, 3), session="b", generation=1)
        self.assertEqual([command.kind for command in commands], ["sustain_stop", "sustain_start"])
        self.assertEqual(commands[-1].strength, 15)
        self.assertEqual(controller.update(icons, 1, valid=False)[0].kind, "sustain_stop")
        controller.reset()
        self.assertEqual(controller.strength, 0)

    def test_unknown_or_first_frame_never_triggers(self):
        controller = NativeIconFeedbackController()
        unknown = confirmed(trusted=False)
        unknown["boxes"] = [{"part": "arm_left", "score": 0.1, "matched": False}]
        self.assertEqual(controller.update(unknown, 0, levels=(0, 0, 0, 0, 0)), [])
        first = confirmed("arm_left")
        first["red_confirmed"] = False
        self.assertEqual(controller.update(first, 0.1), [])

    def test_strength_config_rejects_invalid_tables(self):
        for table in ((0, 15), (0, 15, 15, 21, 24, 27), (0, 15, 18, 21, 24, 101)):
            with self.subTest(table=table), self.assertRaises(ValueError):
                IconFeedbackConfig(count_strengths=table)


if __name__ == "__main__":
    unittest.main()

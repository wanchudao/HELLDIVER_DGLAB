"""Reproduce narrow and wide limb signals without a game, screen or device."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from monitor import parse_observation
from native_hud import HudModel, NativeFeedbackLogger, render, LimbFeedbackController
from native_rules import observations


def wide(value="ffffffffff00ffff", flags="000980000000000a", **changes):
    row = dict(schema=1, session="replay", avatar_generation=0, seq=1,
               valid=True, reason=None, hp=27, max_hp=125,
               flags=[flags, None, None],
               zone_diagnostic=dict(status="read", lua_type="string", value=value))
    row.update(changes)
    return parse_observation(row)


class NativeLimbDisplayTests(unittest.TestCase):
    def test_native_state_drives_rules_without_an_icon_or_build_dependency(self):
        model = HudModel()
        healthy = model.update(wide("FFFFFFFFFFFFFFFF", "000800000000020a", hp=125,
            zone_health_sample=dict(kind="unavailable", reason="zone_format_unverified")))
        self.assertEqual(healthy.display_levels, (15, 15, 15, 15, 15))
        injured = model.update(wide("ffffffffff55ffff", "000800000000000a", hp=77))
        self.assertEqual(injured.display_levels, (15, 15, 15, 5, 5))
        self.assertEqual(injured.leg_flags, 0)
        both = model.update(wide(build="unrelated"))
        self.assertEqual(both.display_levels, (15, 15, 15, 0, 0))
        self.assertEqual(both.leg_flags, 3)
        for mode in ("standard", "compact", "streamer"):
            text = render(both, mode, show_estimates=False)
            self.assertIn("部位状态  双腿断伤", text)
            self.assertNotIn("?", text)
        self.assertIsNone(both.levels)
        self.assertIsNone(both.icon_parts)
        self.assertEqual(observations(both)["limb.leg_break"], "both")
        self.assertIs(observations(both)["limb.any_leg_broken"], True)
        self.assertFalse(any(k.endswith(".tier") for k in observations(both)))
        with TemporaryDirectory() as tmp:
            log = Path(tmp) / "out.jsonl"
            NativeFeedbackLogger(str(log)).write(mode="mock", state=both, commands=[])
            record = json.loads(log.read_text(encoding="utf-8"))
            self.assertEqual(record["leg_flags"], 3)
            self.assertEqual(record["leg_break"], "both")
            self.assertEqual(record["injury_source"], "zone_zero")
            self.assertEqual(record["injury_parts"], ["leg_left", "leg_right"])
            self.assertEqual(record["arm_break"], "none")
            self.assertEqual(record["zone_wide_levels"], [15, 15, 15, 0, 0])
            self.assertIsNone(record["levels"])

    def test_wide_zero_is_per_part_and_independent_of_flags_and_icons(self):
        model = HudModel()
        names = ("limb.chest.bleeding", "limb.arm_left.broken", "limb.arm_right.broken",
                 "limb.leg_left.broken", "limb.leg_right.broken")
        for mask in range(32):
            for flag in (None, "000800000000000a", "000980000000000a", "0004c0000000000a"):
                with self.subTest(mask=mask, flag=flag):
                    # Include a zero-valued head. It must never count as a sixth injury.
                    nums = [0 if mask & (1 << i) else 1+i for i in range(5)]
                    zone = "f" * 10 + "".join(str(n) for n in reversed(nums)) + "0"
                    state = model.update(wide(zone, flag))
                    values = observations(state)
                    self.assertEqual([values[k] for k in names], [n == 0 for n in nums])
                    self.assertEqual(values["limb.injury_count"], mask.bit_count())
                    self.assertEqual(values["limb.arm_break"], ("none","single","both")[nums[1:3].count(0)])
                    self.assertEqual(values["limb.leg_break"], ("none","single","both")[nums[3:].count(0)])
                    self.assertIs(values["limb.any_leg_broken"], bool(mask & 24))
                    self.assertIs(values["limb.any_arm_broken"], bool(mask & 6))
                    self.assertFalse(any(k.endswith((".tier", ".icon")) for k in values))
        self.assertEqual(model.update(wide("ffffffffff55ffff")).leg_flags, 3)
        self.assertEqual(model.update(wide("ffffffffff55ffff")).leg_break, "none")
        self.assertEqual(model.update(wide(flags=None)).leg_break, "both")

    def test_film_side_order_and_chest_in_hud_and_command_line_mock(self):
        model = HudModel()
        controller = LimbFeedbackController()
        for i, (value, label, events) in enumerate((
                ("ffffffffffff3fff", "部位状态  无", []),
                ("ffffffffffff0fff", "右臂断伤", ["sustain_start"]),
                ("ffffffffff700fff", "右臂断伤 · 左腿断伤", []),
                ("ffffffffff0ff00f", "左臂断伤 · 右腿断伤 · 胸部流血", []),
                ("ffffffffffffff0f", "胸部流血", []),
                ("ffffffffffffff1f", "部位状态  无", ["sustain_stop"]))):
            state = model.update(wide(value, flags=None))
            self.assertIn(label, render(state, "standard"))
            self.assertEqual([c.kind for c in controller.update(state.limb_signal, i)], events)

    def test_clear_on_death_missing_read_and_generation_change(self):
        model = HudModel()
        for sample in (wide(hp=0), wide(hp=125, avatar_generation=1, zone_diagnostic=None),
                       wide(zone_diagnostic=dict(status="unavailable")),
                       wide(valid=False, reason="not_in_mission"), wide(zone_diagnostic=None)):
            self.assertEqual(model.update(wide()).leg_flags, 3)
            state = model.update(sample)
            self.assertIsNone(state.leg_flags)
            self.assertIsNone(state.display_levels)
            self.assertNotIn("双腿", state.injury_signal_text)
            self.assertIsNone(state.injury_parts)
            self.assertFalse(any(k.startswith("limb.") for k in observations(state)))

    def test_unrecognized_samples_never_invent_damage_or_lose_health(self):
        for value in ("F" * 15, "f" * 15 + "x", "0" * 16, None, -1, 1.5):
            state = HudModel().update(wide(value))
            self.assertEqual(state.hp_value, 27)
            self.assertIsNone(state.display_levels)
            self.assertIsNone(state.leg_flags)
        denied = wide(zone_health_sample=dict(kind="unavailable", reason="field_missing"))
        self.assertIsNone(HudModel().update(denied).display_levels)

    def test_narrow_zero_pair_first_one_then_two_flags_on_sparse_rows(self):
        model = HudModel()
        one = model.update(wide(zone_diagnostic=None, flags="000440000000020a",
                               zone_health_sample=dict(kind="change", value=-3905)))
        self.assertEqual(one.levels, (3, 3, 2, 0, 0))
        self.assertEqual(one.leg_flags, 1)
        self.assertEqual(one.leg_break, "single")
        self.assertIsNone(one.injury_parts)
        self.assertNotIn("limb.chest.bleeding", observations(one))
        self.assertNotIn("limb.leg_right.broken", observations(one))
        two = model.update(parse_observation(dict(schema=1, session="replay", seq=2,
            avatar_generation=0, valid=True, reason=None, hp=4, max_hp=125,
            flags=["0004c0000000020a", None, None])))
        self.assertEqual(two.levels, one.levels)
        self.assertEqual(two.leg_flags, 3)
        changed = model.update(wide())
        self.assertIsNone(changed.levels)
        self.assertEqual(changed.display_levels, (15, 15, 15, 0, 0))

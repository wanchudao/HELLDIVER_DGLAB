"""Reproduce narrow and wide limb signals without a game, screen or device."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from monitor import parse_observation
from native_hud import HudModel, NativeFeedbackLogger, render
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
            self.assertIn("断腿状态  双腿", text)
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
            self.assertEqual(record["zone_wide_levels"], [15, 15, 15, 0, 0])
            self.assertIsNone(record["levels"])

    def test_no_flags_no_assertion_and_zero_alone_does_not_prove_a_break(self):
        model = HudModel()
        self.assertIsNone(model.update(wide(flags=None)).leg_flags)
        self.assertEqual(model.update(wide(flags="000800000000000a")).leg_flags, 0)
        self.assertEqual(model.update(wide(flags="000880000000000a")).leg_flags, 1)
        self.assertEqual(model.update(wide("ffffffffff55ffff")).leg_flags, 3)
        for flags, expected in (("000800000000000a", "none"), ("000880000000000a", "single"),
                                ("000900000000000a", "single"), ("000980000000000a", "both")):
            for value in ("ffffffffffffffff", "ffffffffff55ffff", "ffffffffff00ffff"):
                state = model.update(wide(value, flags))
                self.assertEqual(observations(state)["limb.leg_break"], expected)
                self.assertEqual(observations(state)["limb.any_leg_broken"], expected != "none")
        self.assertNotIn("limb.leg_break", observations(model.update(wide(flags=None))))
        self.assertIsNone(model.update(wide(flags="0004c0000000000a")).leg_flags)

    def test_clear_on_death_missing_read_and_generation_change(self):
        model = HudModel()
        for sample in (wide(hp=0), wide(hp=125, avatar_generation=1, zone_diagnostic=None),
                       wide(zone_diagnostic=dict(status="unavailable")),
                       wide(valid=False, reason="not_in_mission"), wide(zone_diagnostic=None)):
            self.assertEqual(model.update(wide()).leg_flags, 3)
            state = model.update(sample)
            self.assertIsNone(state.leg_flags)
            self.assertIsNone(state.display_levels)
            self.assertNotIn("双腿", state.leg_signal_text)
            self.assertNotIn("limb.leg_break", observations(state))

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
        two = model.update(parse_observation(dict(schema=1, session="replay", seq=2,
            avatar_generation=0, valid=True, reason=None, hp=4, max_hp=125,
            flags=["0004c0000000020a", None, None])))
        self.assertEqual(two.levels, one.levels)
        self.assertEqual(two.leg_flags, 3)
        changed = model.update(wide())
        self.assertIsNone(changed.levels)
        self.assertEqual(changed.display_levels, (15, 15, 15, 0, 0))

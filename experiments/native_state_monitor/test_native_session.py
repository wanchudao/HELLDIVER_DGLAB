"""Regressions through the application session and the existing Chef protocol."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import native_settings
from native_hp import initial_settings
from native_output import NativeMockFeedbackBridge
from native_hud import render
from native_rules import observations
from native_session import NativeSession


class IconReader:
    def __init__(self):
        self.frame = {"valid": True, "readable": True, "red_boxes_present": False,
                      "parts": [], "count": 0, "count_trusted": True}
        self.closed = False

    def read(self):
        return self.frame

    def close(self):
        self.closed = True


class NativeSessionTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / "chef.log"
        self.path.touch()
        self.settings = native_settings.defaults()
        self.settings["log_path"] = str(self.path)
        self.settings["sender"].update(channel_mode="both", max_strength=100, max_strength_b=100)
        self.clock = 10.0
        self.reader = IconReader()
        config = {"sender": self.settings["sender"], "trigger": dict(self.settings["trigger"], max_frame_gap_sec=.6)}
        self.bridge = NativeMockFeedbackBridge(config, clock=lambda: self.clock)
        self.session = NativeSession(self.settings, self.bridge, Path(self.folder.name) / "decisions.jsonl",
                                     clock=lambda: self.clock, icon_reader=self.reader)
        self.addCleanup(self.session.close)
        self.seq = 0

    def feed(self, **values):
        self.clock += .15
        self.seq += 1
        row = dict(schema=1, session="live-session", avatar_generation=0, seq=self.seq,
                   valid=True, reason=None, hp=100, max_hp=100, stamina=.8,
                   elapsed_s=self.seq * .15, num_stims=4,
                   zone_health_sample={"kind": "baseline", "value": -1})
        row.update(values)
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row) + "\n")
        self.session.poll()

    def arm(self):
        self.feed()
        self.assertTrue(self.session.set_enabled(True))
        self.feed()

    def configure_hp(self, *, low=None, drop=None, channel_a=None, channel_b=None):
        settings = copy.deepcopy(self.settings)
        hp = initial_settings(settings)
        for section, overrides in (("low", low), ("drop", drop), ("A", channel_a), ("B", channel_b)):
            hp[section].update(overrides or {})
        settings["hp_feedback"] = hp
        path = self.path.parent / "hp_settings.json"
        native_settings.save(path, settings)
        self.assertEqual(native_settings.load(path)["hp_feedback"], hp)
        self.session.close()
        settings = native_settings.load(path)
        self.bridge = NativeMockFeedbackBridge(native_settings.output_config(settings), clock=lambda: self.clock)
        self.session = NativeSession(settings, self.bridge, self.path.parent / "hp_decisions.jsonl",
                                     clock=lambda: self.clock, mode="mock")
        self.addCleanup(self.session.close)

    def feed_hp(self, hp, **values):
        self.feed(hp=hp, num_stims=None, **values)

    def configure_rules(self, rules, *, source=None, legacy_death=False):
        settings = copy.deepcopy(self.settings)
        settings.update(feedback_rules=rules, custom_source_path=str(source) if source else "",
                        legacy_feedback=dict(stim=False, death=legacy_death, limb=False))
        self.session.close()
        self.bridge = NativeMockFeedbackBridge(native_settings.output_config(settings), clock=lambda: self.clock)
        self.session = NativeSession(settings, self.bridge, None, clock=lambda: self.clock)
        self.addCleanup(self.session.close)

    def hp_output(self):
        return tuple((self.session.last_outputs[channel]["strength"],
                      self.session.last_outputs[channel]["waveform"]) for channel in ("A", "B"))

    def test_start_ignores_history_and_needs_fresh_measurement(self):
        self.assertFalse(self.session.set_enabled(True))
        self.assertEqual(self.session.last_outputs, {})
        self.arm()
        self.assertTrue(self.bridge.enabled)

    def _leg_frame(self, mask, zone="ffffffffffffffff", **extra):
        flags = f"{(1 << 51) | (mask << 47):016x}" if mask is not None else None
        self.feed(zone_health_sample=None, flags=[flags, None, None],
                  zone_diagnostic=dict(status="read", lua_type="string", value=zone), **extra)

    def test_leg_rules_follow_zero_with_or_without_flags_across_both_mixer_modes(self):
        for priority in (False, True):
            with self.subTest(priority=priority):
                self.settings["playback_priority"]["enabled"] = priority
                self.configure_rules([
                    dict(id="anyleg", name="anyleg", mode="sustain", strength_a=9, strength_b=0,
                         conditions=[dict(field="limb.any_leg_broken", operator="eq", value=True)]),
                    dict(id="both", name="both", mode="sustain", strength_a=0, strength_b=11,
                         conditions=[dict(field="limb.leg_break", operator="eq", value="both")]),
                ])
                self._leg_frame(0)
                self.assertTrue(self.session.set_enabled(True))
                for mask, levels, expected in [
                        (0, "ffffffffff55ffff", (0, 0)), (0, "ffffffffff00ffff", (9, 11)),
                        (1, "ffffffffffffffff", (0, 0)), (2, "ffffffffff00ffff", (9, 11)),
                        (3, "ffffffffff70ffff", (9, 0)), (3, "ffffffffff77ffff", (0, 0)),
                        (0, "ffffffffff07ffff", (9, 0)), (3, "ffffffffffffffff", (0, 0)),
                        (None, "ffffffffff00ffff", (9, 11))]:
                    self._leg_frame(mask, levels)
                    self.assertEqual(tuple(a[0] for a in self.hp_output()), expected)
                    self.assertIsNone(self.session.state.icon_observation)
                self._leg_frame(3, "ffffffffff00ffff")
                self._leg_frame(3, "ffffffffff00ffff", hp=0)
                self.assertFalse(self.session.active_rules)
                self.assertEqual(tuple(a[0] for a in self.hp_output()), (0, 0))
                self._leg_frame(0, avatar_generation=1)
                self.assertFalse(self.session.active_rules)

    def test_leg_break_no_retrigger_on_tier_change_stale_clears_and_pauses(self):
        self.configure_rules([dict(id="both", name="both", mode="sustain",
            conditions=[dict(field="limb.leg_break", operator="eq", value="both")])])
        self._leg_frame(0)
        self.assertTrue(self.session.set_enabled(True))
        self._leg_frame(3, "ffffffffff00ffff")
        self.assertEqual([c.reason for c in self.session.last_commands], ["both"])
        self._leg_frame(0, "ffffffffff003fff")
        self.assertFalse(self.session.last_commands)
        self.clock += .75
        self.session.poll()
        self.assertFalse(self.bridge.enabled)
        self.assertEqual(self.hp_output()[0][0], 0)
        self._leg_frame(3, "ffffffffff00ffff")
        self.assertEqual(self.hp_output()[0][0], 0)
        self.assertTrue(self.session.set_enabled(True))
        self._leg_frame(3, "ffffffffff00ffff")
        self.session.set_enabled(False)
        self._leg_frame(3, "ffffffffff00ffff")
        self.assertEqual(self.hp_output()[0][0], 0)

    def test_five_zero_rules_only_confirm_active_parts_and_stop_on_lost_read(self):
        fields = ("limb.chest.bleeding", "limb.arm_left.broken", "limb.arm_right.broken",
                  "limb.leg_left.broken", "limb.leg_right.broken")
        for priority in (False, True):
            self.settings["playback_priority"]["enabled"] = priority
            self.configure_rules([dict(id=f"part{i}", name=f"part{i}", mode="sustain",
                strength_a=7, strength_b=11,
                conditions=[dict(field=field, operator="eq", value=True)])
                for i, field in enumerate(fields)])
            self._leg_frame(None)
            self.assertTrue(self.session.set_enabled(True))
            for i in range(5):
                for value in (15, 9, 3, 1, 0, 0, 1):
                    z = list("f" * 16)
                    z[-2-i] = format(value, "x")
                    self._leg_frame(None, "".join(z))
                    self.assertEqual(tuple(self.session.active_rules), (f"part{i}",) if not value else ())
                    self.assertEqual(tuple(c[0] for c in self.hp_output()), (7, 11) if not value else (0, 0))
            self._leg_frame(None, "ffffffffff00000f")
            self.assertEqual(set(self.session.active_rules), {f"part{i}" for i in range(5)})
            self._leg_frame(None, "ffffffffff700fff")
            self.assertEqual(set(self.session.active_rules), {"part2", "part3"})
            self._leg_frame(None, "ffffffffff700fff")
            self.assertFalse(self.session.last_commands)
            self.feed(zone_health_sample=None)
            self.assertFalse(self.session.active_rules)
            self.assertEqual(tuple(c[0] for c in self.hp_output()), (0, 0))
            self._leg_frame(None, "ffffffffffffff0f")
            self.assertEqual(tuple(self.session.active_rules), ("part0",))
            self._leg_frame(None, "ffffffffffffff0f", hp=0)
            self.assertFalse(self.session.active_rules)
            self._leg_frame(None, avatar_generation=1)
            self.assertFalse(self.session.active_rules)

    def _start_ultimatum_rule(self):
        self.configure_rules([dict(
            id="empty", name="empty", mode="sustain", strength_a=12,
            conditions=[dict(field="weapon.ultimatum.chamber", operator="eq", value="empty"),
                        dict(field="weapon.ultimatum.rounds", operator="eq", value=0)])])
        self.arm()
        ready = dict(type="ultimatum", capacity=1, rounds=1, magazines=0,
                     chamber_state="ready", chamber_empty=False)
        empty = dict(ready, rounds=0, chamber_state="empty", chamber_empty=True)
        self.feed(weapon=ready)
        self.assertEqual(self.hp_output()[0][0], 0)
        self.feed(weapon=empty)
        self.assertEqual(self.hp_output()[0][0], 12)
        self.assertEqual([c.reason for c in self.session.last_commands], ["empty"])
        return ready, empty

    def test_ultimatum_hold_across_switches_until_confirmed_ready(self):
        ready, empty = self._start_ultimatum_rule()
        other = dict(ready, type="eruptor", rounds=4, capacity=5)
        pending = dict(ready, chamber_state="unknown", rounds=None)
        for weapon in [None] * 80 + [other, pending, empty, None, empty]:
            self.feed(weapon=weapon)
            state = self.session.state
            values = observations(state)
            self.assertEqual(values.get("weapon.kind"), (weapon or {}).get("type"))
            self.assertEqual(values["weapon.ultimatum.chamber"], "empty")
            self.assertEqual(values["weapon.ultimatum.rounds"], 0)
            self.assertEqual(state.ultimatum_empty_retained, weapon != empty)
            self.assertEqual("上次确认" in render(state), weapon != empty)
            if weapon is None or weapon == other:
                self.assertNotIn("weapon.ultimatum.reserve", values)
            self.assertEqual(self.hp_output()[0][0], 12)
            self.assertFalse(self.session.last_commands)
        self.feed(weapon=ready)
        self.assertEqual(self.hp_output()[0][0], 0)
        self.feed(weapon=None)
        self.assertNotIn("weapon.ultimatum.chamber", observations(self.session.state))
        self.assertFalse(self.session.state.retained_weapon_text)
        self.feed(weapon=empty)
        self.assertEqual([c.reason for c in self.session.last_commands], ["empty"])

    def test_ultimatum_hold_ends_at_death_mission_or_avatar_boundary(self):
        for reset in (dict(hp=0), dict(valid=False, reason="not_in_mission"),
                      dict(avatar_generation=1), dict(session="next-session")):
            with self.subTest(reset=reset):
                self._start_ultimatum_rule()
                self.feed(weapon=None)
                self.assertTrue(self.session.state.ultimatum_empty_retained)
                self.feed(**reset)
                self.assertFalse(self.session.state.ultimatum_empty_retained)
                self.assertNotIn("empty", self.session.active_rules)
                self.assertEqual(self.hp_output()[0][0], 0)
                self.feed(weapon=None)
                self.assertNotIn("weapon.ultimatum.chamber", observations(self.session.state))

    def test_ultimatum_hold_never_keeps_output_after_pause_or_stale_log(self):
        self._start_ultimatum_rule()
        self.feed(weapon=None)
        self.session.set_enabled(False)
        self.feed(weapon=None)
        self.assertEqual(self.hp_output()[0][0], 0)
        self.assertTrue(self.session.set_enabled(True))
        self.feed(weapon=None)
        self.assertEqual(self.hp_output()[0][0], 12)
        self.clock += .7
        self.session.poll()
        self.assertFalse(self.session.state.ultimatum_empty_retained)
        self.assertEqual(self.hp_output()[0][0], 0)
        self.feed(weapon=None)
        self.assertEqual(self.hp_output()[0][0], 0)

    def test_hp_low_confirmation_drop_window_duration_and_independent_mix(self):
        self.settings["sender"].update(max_strength=25, max_strength_b=30)
        self.configure_hp(
            low=dict(enter=65, exit=70, confirm=.12, delay=.1, strength_a=10, strength_b=12,
                     wave_a="weak_pulse", wave_b="official_tide"),
            drop=dict(enabled=True, minimum=10, window=.3, duration=.65,
                      strength_a=18, strength_b=6, wave_a="official_combo", wave_b="official_taps"),
            channel_b=dict(strength="max", waveform="max"),
        )
        self.feed_hp(65)
        self.assertTrue(self.session.set_enabled(True))
        self.feed_hp(62)
        self.feed_hp(62)
        self.assertEqual(self.hp_output(), ((0, ""), (0, "")))
        self.feed_hp(62)
        base = ((10, "weak_pulse"), (12, "official_tide"))
        self.assertEqual(self.hp_output(), base)
        self.feed_hp(56)
        self.assertFalse(self.session.last_commands)
        self.feed_hp(50)
        mixed = ((25, "official_combo"), (12, "official_tide"))
        self.assertEqual(self.hp_output(), mixed)
        self.assertEqual([c.duration for c in self.session.last_commands if c.reason == "hp_drop"], [.65])
        for _ in range(4):
            self.feed_hp(50)
            self.assertFalse(self.session.last_commands)
            self.assertEqual(self.hp_output(), mixed)
        self.feed_hp(50)
        self.assertEqual(self.hp_output(), base)
        self.feed_hp(68)
        self.assertEqual(self.hp_output(), base)
        self.feed_hp(70)
        self.assertEqual(self.hp_output(), ((0, ""), (0, "")))

    def test_hp_raw_curve_retrigger_extension_pulse_channel_and_data_loss(self):
        self.configure_hp(
            low=dict(unit="raw", enter=100, exit=120, shape="linear",
                     points=[[0, 40, 10], [100, 0, 30]], channels="a"),
            drop=dict(enabled=True, unit="raw", minimum=10, window=0, duration=.7, delay=.2,
                      strength_b=16, channels="b", retrigger="extend"),
            channel_b=dict(strength="priority", exclusive="drop"),
        )
        self.feed_hp(90, max_hp=200)
        self.assertTrue(self.session.set_enabled(True))
        self.feed_hp(75, max_hp=200)
        self.assertEqual(self.hp_output(), ((10, "weak_pulse"), (0, "")))
        self.feed_hp(75, max_hp=200)
        self.assertEqual(self.hp_output()[1], (0, ""))
        self.feed_hp(75, max_hp=200)
        self.assertEqual(self.hp_output()[1], (16, "official_combo"))
        self.feed_hp(60, max_hp=200)
        self.feed_hp(60, max_hp=200)
        self.feed_hp(60, max_hp=200)
        extension = self.session.last_commands[0]
        self.assertFalse(extension.restart)
        self.assertAlmostEqual(extension.duration, .95)
        self.feed_hp(45, max_hp=200)
        self.clock += .61
        self.session.poll()
        self.assertFalse(self.bridge.enabled)
        self.assertEqual(self.hp_output(), ((0, ""), (0, "")))
        self.feed_hp(15, max_hp=200)
        self.assertEqual(self.hp_output(), ((0, ""), (0, "")))
        self.assertTrue(self.session.set_enabled(True))
        self.feed_hp(15, max_hp=200)
        self.assertFalse(self.session.last_commands)
        self.assertEqual(self.hp_output(), ((34, "weak_pulse"), (0, "")))

    def test_hp_priority_exclusive_and_cooldown(self):
        self.configure_hp(
            low=dict(strength_a=10, strength_b=8),
            drop=dict(enabled=True, minimum=5, window=0, duration=.25, cooldown=.5,
                      strength_a=15, strength_b=20),
            channel_a=dict(strength="priority", waveform="max", low_priority=2),
            channel_b=dict(strength="sum", exclusive="low"),
        )
        self.feed_hp(100)
        self.assertTrue(self.session.set_enabled(True))
        self.feed_hp(100, max_hp=200)
        self.assertFalse(self.session.last_commands)
        self.feed_hp(80, max_hp=200)
        self.assertEqual(self.hp_output(), ((10, "official_combo"), (8, "weak_pulse")))
        self.feed_hp(60, max_hp=200)
        self.assertFalse(self.session.last_commands)
        self.feed_hp(60, max_hp=200)
        low_only = ((10, "weak_pulse"), (8, "weak_pulse"))
        self.assertEqual(self.hp_output(), low_only)
        self.feed_hp(60, max_hp=200)
        self.feed_hp(40, max_hp=200)
        self.assertEqual([c.reason for c in self.session.last_commands], ["hp_drop"])

    def test_custom_source_baseline_expiry_and_restoration_are_independent_of_native_hp(self):
        folder = self.path.parent
        manifest_path = folder / "source.json"
        readings = folder / "weapon.json"
        manifest_path.write_text(json.dumps({
            "schema": 1, "id": "new_weapon", "name": "New weapon", "snapshot": readings.name,
            "stale_after_s": .25,
            "fields": {
                "held": {"label": "Held", "type": "boolean"},
                "rounds": {"label": "Rounds", "type": "integer"},
                "reserve": {"label": "Reserve", "type": "integer"},
            },
        }), encoding="utf-8")

        def publish(seq, *, run="first"):
            readings.write_text(json.dumps({
                "schema": 1, "source": "new_weapon", "run": run, "seq": seq,
                "values": {"held": False, "rounds": 0, "reserve": False, "extra": 12},
            }), encoding="utf-8")

        publish(8)
        settings = copy.deepcopy(self.settings)
        settings["custom_source_path"] = str(manifest_path)
        native_settings.save(folder / "settings.json", settings)
        self.session.close()
        self.bridge = NativeMockFeedbackBridge(settings, clock=lambda: self.clock)
        self.session = NativeSession(native_settings.load(folder / "settings.json"), self.bridge,
                                     folder / "custom_decisions.jsonl", clock=lambda: self.clock)
        self.addCleanup(self.session.close)
        self.arm()
        self.assertEqual(self.session.custom_source.sample.status, "waiting")

        publish(9)
        self.feed(hp=50)
        sample = self.session.custom_source.sample
        self.assertEqual(sample.values, {"held": False, "rounds": 0, "reserve": None})
        self.assertEqual(type(sample.values["rounds"]), int)
        self.assertEqual(sample.seq, 9)
        self.feed(hp=50)
        self.feed(hp=50)
        self.assertEqual(self.session.custom_source.sample.status, "stale")
        self.assertEqual(self.session.custom_source.sample.values, {})
        self.assertTrue(self.bridge.enabled)
        self.assertGreater(self.session.last_outputs["A"]["strength"], 0)

        publish(8)
        self.feed(hp=50)
        self.assertEqual(self.session.custom_source.sample.status, "invalid")
        publish(0, run="second")
        self.feed(hp=50)
        self.assertEqual(self.session.custom_source.sample.status, "ready")
        readings.unlink()
        self.feed(hp=50)
        self.assertEqual(self.session.custom_source.sample.status, "unavailable")
        publish(0, run="second")
        self.feed(hp=50)
        self.assertEqual(self.session.custom_source.sample.status, "unavailable")
        publish(1, run="second")
        self.feed(hp=50)
        self.assertEqual(self.session.custom_source.sample.status, "ready")

    def test_icon_count_changes_and_clear_reach_the_output(self):
        self.arm()
        self.reader.frame = dict(valid=True, readable=True, red_boxes_present=True,
                                 red_confirmed=True, count_trusted=True,
                                 count=2, parts=["arm_left", "leg_left"])
        self.feed()
        self.assertEqual(self.bridge.outputs()["A"]["strength"], 18)
        self.reader.frame = dict(valid=True, readable=True, red_boxes_present=False,
                                 count=0, parts=[], count_trusted=True)
        self.feed()
        self.assertEqual(self.bridge.outputs()["A"]["strength"], 0)

    def test_stale_does_not_restart_when_log_resumes(self):
        self.arm()
        self.feed(hp=50)
        self.assertGreater(self.bridge.outputs()["A"]["strength"], 0)
        self.clock += .7
        self.session.poll()
        self.assertFalse(self.bridge.enabled)
        self.assertEqual(self.bridge.outputs()["A"]["strength"], 0)
        self.feed(hp=50)
        self.assertFalse(self.bridge.enabled)

    def test_pause_clears_and_has_no_delayed_commands(self):
        self.arm()
        self.feed(hp=50)
        self.session.set_enabled(False)
        self.feed(hp=100)
        self.assertEqual(self.bridge.outputs()["A"]["strength"], 0)
        self.assertEqual(self.session.last_commands, [])
        self.assertTrue(self.session.set_enabled(True))
        self.feed(hp=100)
        self.assertEqual(self.session.last_commands, [])

    def test_dynamic_icon_strength_uses_independent_channel_settings(self):
        self.settings["sender"].update(injury_pulse_strength=20, injury_pulse_strength_b=40)
        self.arm()
        self.reader.frame = dict(valid=True, readable=True, red_boxes_present=True,
                                 red_confirmed=True, count_trusted=True,
                                 count=1, parts=["arm_left"])
        self.feed()
        outputs = self.bridge.outputs()
        self.assertEqual(outputs["A"]["strength"], 15)
        self.assertEqual(outputs["B"]["strength"], 30)

    def test_close_releases_reader_and_clears_outputs(self):
        self.arm()
        self.feed(hp=50)
        self.session.close()
        self.assertTrue(self.reader.closed)
        self.assertEqual(self.bridge.outputs()["A"]["strength"], 0)

    def test_dead_measurement_cannot_arm_output(self):
        self.feed(hp=0)
        self.assertFalse(self.session.set_enabled(True))

    def test_first_frame_after_start_can_report_death_once(self):
        self.feed()
        self.assertTrue(self.session.set_enabled(True))
        self.feed(hp=0)
        self.assertEqual([c.kind for c in self.session.last_commands], ["death_pulse"])
        self.feed(hp=0)
        self.assertEqual(self.session.last_commands, [])

    def test_respawn_after_missed_polls_requires_explicit_restart(self):
        self.arm()
        self.feed(hp=0)
        # A delayed worker can receive the respawn before polling the timeout.
        self.clock += .7
        self.feed(avatar_generation=1, hp=50)
        self.assertFalse(self.bridge.enabled)
        self.assertEqual(self.bridge.reason, "stale")
        self.assertEqual(self.hp_output(), ((0, ""), (0, "")))
        self.feed(avatar_generation=1, hp=50)
        self.assertFalse(self.bridge.enabled)
        self.assertTrue(self.session.set_enabled(True))

    def test_respawn_on_a_new_pair_requires_explicit_restart(self):
        self.arm()
        self.feed(hp=0)
        self.bridge._sender.pairing_token = lambda: 2
        self.feed(avatar_generation=1, hp=50)
        self.assertFalse(self.bridge.enabled)
        self.assertEqual(self.bridge.reason, "connection_changed")
        self.assertEqual(self.hp_output(), ((0, ""), (0, "")))
        self.assertTrue(self.session.set_enabled(True))

    def test_generation_change_without_death_clears_previous_pulses(self):
        self.configure_hp(drop=dict(enabled=True, minimum=5, window=0, duration=2))
        self.arm()
        self.feed_hp(90)
        self.assertGreater(self.hp_output()[0][0], 0)
        self.feed_hp(100, avatar_generation=1)
        self.assertTrue(self.bridge.enabled)
        self.assertEqual(self.hp_output(), ((0, ""), (0, "")))

    def test_challenge_survives_a_valid_respawn_and_f8_resets_it(self):
        self.session.vitals.death_feedback_mode = "until_reset"
        self.arm()
        self.feed(hp=0)
        self.assertTrue(self.session.vitals.challenge_failed)
        self.feed(avatar_generation=1)
        self.assertTrue(self.bridge.enabled)
        self.assertTrue(self.session.vitals.challenge_failed)
        self.assertGreater(self.bridge.outputs()["A"]["strength"], 0)
        self.session.set_enabled(False)
        self.assertFalse(self.session.vitals.challenge_failed)

    def test_new_mission_requires_a_new_start(self):
        self.arm()
        self.feed(session="second-session")
        self.assertFalse(self.bridge.enabled)
        self.assertEqual(self.bridge.outputs()["A"]["strength"], 0)

    def test_rule_respawn_event_and_death_exit_cross_avatar_generation(self):
        death = {"field": "player.dead", "operator": "eq", "value": True}
        respawn = {"field": "player.respawn", "operator": "eq", "value": True}
        self.configure_rules([
            dict(id="death", name="death", mode="enter", conditions=[death], duration=5, strength_a=34),
            dict(id="revival", name="revival", mode="exit", conditions=[death], duration=.25, strength_a=8),
            dict(id="respawn", name="respawn", mode="enter", conditions=[respawn], strength_a=0, strength_b=13),
        ])
        self.arm()
        self.feed(hp=0)
        self.assertEqual(self.hp_output(), ((34, "weak_pulse"), (0, "")))
        self.feed(avatar_generation=1)
        self.assertTrue(self.bridge.enabled)
        self.assertEqual(self.session.active_rules, ("revival", "respawn"))
        self.assertEqual(self.hp_output(), ((8, "weak_pulse"), (13, "weak_pulse")))
        self.feed(avatar_generation=1)
        self.assertEqual(self.session.last_commands, [])

    def test_custom_death_pulse_survives_built_in_death_on_other_channel(self):
        self.settings["sender"].update(death_pulse_strength=20, death_pulse_strength_b=0)
        self.configure_rules([
            dict(id="death", name="death", mode="enter", duration=.05, strength_a=0,
                 strength_b=13, waveform_b="official_taps",
                 conditions=[{"field": "player.dead", "operator": "eq", "value": True}]),
        ], legacy_death=True)
        self.arm()
        self.feed(hp=0)
        self.assertEqual(self.hp_output(), ((20, "death_pulse"), (13, "official_taps")))
        self.feed(hp=0)
        self.assertEqual(self.hp_output(), ((20, "death_pulse"), (0, "")))

    def test_external_rule_revokes_without_a_new_native_frame_or_lease_renewal(self):
        folder = self.path.parent
        manifest = folder / "source.json"
        snapshot = folder / "readings.json"
        manifest.write_text(json.dumps(dict(schema=1, id="example", name="Example", snapshot=snapshot.name,
                                            stale_after_s=.25, fields={"rounds": {"label": "Rounds", "type": "integer"}})),
                            encoding="utf-8")
        external = {"field": "custom.example.rounds", "operator": "eq", "value": 0}
        native = {"field": "hp.percent", "operator": "gte", "value": 90}
        self.configure_rules([
            dict(id="external", name="external", conditions=[external], strength_a=13),
            dict(id="native", name="native", conditions=[native], strength_a=0, strength_b=8),
        ], source=manifest)
        self.arm()

        source_seq = 0

        def publish(values, run="first"):
            nonlocal source_seq
            source_seq += 1
            snapshot.write_text(json.dumps(dict(schema=1, source="example", run=run, seq=source_seq, values=values)),
                                encoding="utf-8")

        for reason in ("stale", "missing field", "new writer"):
            with self.subTest(reason=reason):
                publish({"rounds": 0})
                self.feed()
                self.assertEqual(self.hp_output(), ((13, "weak_pulse"), (8, "weak_pulse")))
                lease = self.bridge.mixer.lease_deadline
                if reason == "missing field":
                    publish({})
                elif reason == "new writer":
                    publish({"rounds": 0}, run="second")
                self.clock += .27 if reason == "stale" else .12
                self.assertTrue(self.session.poll())
                self.assertEqual(self.session.active_rules, ("native",))
                self.assertEqual(self.hp_output(), ((0, ""), (8, "weak_pulse")))
                self.assertEqual(self.bridge.mixer.lease_deadline, lease)

    def test_self_stim_reaches_pulse_and_healing_sustain_once(self):
        self.arm()
        for _ in range(12):
            self.feed()
        self.feed(hp=50)
        self.feed(hp=85, num_stims=3)
        self.assertEqual([c.kind for c in self.session.last_commands], ["stim_pulse"])
        self.assertEqual(self.session.last_commands[0].strength, 8)
        self.assertEqual(self.bridge.outputs()["A"]["strength"], 13)
        self.feed(hp=100, num_stims=3)
        self.assertEqual(self.session.last_commands, [])


class SettingsTests(unittest.TestCase):
    def test_saved_configuration_round_trip_and_validation(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "settings.json"
            settings = native_settings.defaults()
            settings["icon_strengths"] = [0, 10, 20, 30, 40, 50]
            native_settings.save(path, settings)
            self.assertEqual(native_settings.load(path), settings)
            invalid = copy.deepcopy(settings)
            invalid["sender"]["max_strength"] = 101
            with self.assertRaises(ValueError):
                native_settings.save(path, invalid)
            self.assertEqual(native_settings.load(path), settings)

    def test_hp_preset_round_trip_excludes_capture_and_pairing(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            settings = native_settings.defaults()
            preset = native_settings.demo_preset()
            settings["hp_presets"] = {"练习": preset}
            native_settings.save(root / "settings.json", settings)
            saved = native_settings.load(root / "settings.json")
            self.assertEqual(saved["hp_presets"]["练习"], preset)
            self.assertIsNone(saved["hp_feedback"])
            path = root / "preset.json"
            native_settings.export_hp_preset(path, "练习", preset, settings)
            name, imported = native_settings.load_hp_preset(path, saved)
            self.assertEqual((name, imported), ("练习", preset))
            self.assertNotIn("log_path", path.read_text(encoding="utf-8"))
            invalid = {**preset, "channels": {**preset["channels"], "max_strength_b": 101}}
            with self.assertRaises(ValueError):
                native_settings.export_hp_preset(path, "练习", invalid, settings)
            self.assertEqual(native_settings.load_hp_preset(path, saved), ("练习", preset))


if __name__ == "__main__":
    unittest.main()

"""Critical offline regressions for data-driven feedback."""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from native_hud import HudState
from native_output import NativeMockFeedbackBridge
from native_rules import FeedbackRules, available_fields, observations, validate_rules
from native_session import NativeSession
import native_settings
from src.feedback_mixer import FeedbackMixer


def condition(field, value, operator="eq"):
    return dict(field=field, operator=operator, value=value)


def rule(identity, conditions, **options):
    return dict(id=identity, name=identity, conditions=conditions, **options)


class CustomRuleTests(unittest.TestCase):
    def test_retired_tier_disables_entire_saved_rule_while_preserving_other_rules(self):
        old = rule("old", [condition("limb.arm_left.tier", 0), condition("hp.value", 10)],
                   logic="any", enabled=True)
        current = rule("new", [condition("hp.value", 10)])
        self.assertFalse(any(k.endswith(".tier") for k in available_fields()))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.json"
            path.write_text(json.dumps(dict(feedback_rules=[old, current])), encoding="utf-8")
            settings = native_settings.load(path)
            native_settings.save(path, settings)
            saved, other = native_settings.load(path)["feedback_rules"]
        self.assertEqual(saved["conditions"], old["conditions"])
        self.assertFalse(saved["enabled"])
        self.assertTrue(other["enabled"])
        engine = FeedbackRules([old, current])
        _, events = engine.update({"hp.value": 10, "limb.arm_left.tier": 0}, 0)
        self.assertEqual([event.reason for event in events], ["new"])

    def test_zero_tier_never_synthesizes_a_break_and_arm_icons_are_independent(self):
        for parts, held, readable in [(("arm_left",), (), True), (("arm_left",), ("arm_left",), True),
                                      (("arm_right",), (), False), ((), (), True)]:
            state = HudState(valid=True, levels=(0, 0, 0, 0, 0),
                             icon_observation=dict(valid=readable, readable=readable,
                                                   red_confirmed=True, parts=parts, held_parts=held))
            values = observations(state)
            self.assertFalse(any(k.endswith(".tier") for k in values))
            self.assertNotIn("limb.leg_break", values)
            self.assertEqual(values.get("limb.arm_left.icon") is True, bool(readable and parts and not held))

    def test_delayed_enter_uses_false_to_true_and_cancels_on_unknown(self):
        engine = FeedbackRules([rule("low_stamina", [condition("stamina.percent", 15, "lt")],
                                     mode="enter", confirm=.1, delay=.2, duration=.15)])
        self.assertEqual(engine.update({"stamina.percent": 25}, 0, seed=True)[0], ())
        self.assertEqual(engine.update({"stamina.percent": 12}, .1)[0], ())
        self.assertEqual(engine.update({}, .2)[0], ())
        self.assertEqual(engine.update({"stamina.percent": 12}, .5)[0], ())
        engine.update({"stamina.percent": 25}, .6)
        engine.update({"stamina.percent": 12}, .7)
        layers, commands = engine.update({"stamina.percent": 12}, 1.0)
        self.assertEqual(commands[0].reason, "low_stamina")
        self.assertAlmostEqual(layers[0].until, 1.15)
        self.assertEqual(engine.active_names(1.15), ())

    def test_later_event_condition_supports_delay_and_cancels_on_unknown_gate(self):
        engine = FeedbackRules([rule("stim", [condition("hp.percent", 25, "gt"),
                                             condition("stim.self", False, "ne")],
                                     mode="enter", confirm=.1, delay=.1, duration=.2)])
        engine.update({"hp.percent": 40, "stim.self": False}, 0, seed=True)
        self.assertEqual(engine.update({"hp.percent": 40, "stim.self": True}, .1)[0], ())
        self.assertEqual(engine.update({"hp.percent": 40, "stim.self": False}, .2)[0], ())
        layers, commands = engine.update({"hp.percent": 40, "stim.self": False}, .3)
        self.assertEqual([pulse.reason for pulse in commands], ["stim"])
        self.assertAlmostEqual(layers[0].until, .5)
        self.assertEqual(engine.update({"stim.self": False}, .4)[0], ())

    def test_sustain_seed_and_repeat_after_missing_sample(self):
        threshold = condition("stamina.percent", 30, "lte")
        sustain = FeedbackRules([rule("stamina", [threshold])])
        low = {"stamina.percent": 30}
        self.assertEqual(sustain.update(low, 1, seed=True), ((), []))
        self.assertEqual(sustain.active_names(1), ())
        layers, events = sustain.update(low, 1.1)
        self.assertEqual([event.reason for event in events], ["stamina"])
        self.assertIsNone(layers[0].until)
        self.assertEqual(sustain.update({"stamina.percent": 30.01}, 1.2), ((), []))

        repeat = FeedbackRules([rule("repeat", [threshold], mode="repeat", confirm=.1,
                                      delay=.1, duration=.15, cooldown=.8)])
        self.assertEqual(repeat.update(low, 1, seed=True), ((), []))
        self.assertEqual(repeat.update(low, 1.19), ((), []))
        self.assertEqual(len(repeat.update(low, 1.2)[1]), 1)
        self.assertEqual(repeat.update({}, 1.25), ((), []))
        self.assertEqual(repeat.update(low, 1.3), ((), []))
        self.assertEqual(repeat.update(low, 1.99), ((), []))
        self.assertEqual(len(repeat.update(low, 2)[1]), 1)
        self.assertEqual(repeat.update({"stamina.percent": 31}, 2.2), ((), []))
        self.assertEqual(repeat.update({"stamina.percent": 31}, 4), ((), []))

    def test_pulses_and_numeric_history_restart_at_life_boundaries(self):
        alive = {"player.dead": False, "player.respawn": False, "hp.percent": 100}
        fading = {**alive, "hp.percent": 20}
        dead = {"player.dead": True, "player.respawn": False, "hp.percent": 0}
        revived = {**alive, "player.respawn": True}
        engine = FeedbackRules([
            rule("living", [condition("hp.percent", 30, "lt"), condition("player.dead", False)],
                 mode="enter", duration=10),
            rule("death", [condition("player.dead", True)], mode="enter", duration=10),
            rule("revive", [condition("hp.percent", 90, "gte"), condition("player.respawn", True)],
                 mode="enter", duration=.1),
            rule("heal", [condition("hp.percent", 0, "gte"), condition("player.dead", False)],
                 mode="increase", duration=10),
        ])
        engine.update(alive, 0, seed=True)
        self.assertEqual([layer.identity for layer in engine.update(fading, .1)[0]], ["living"])
        self.assertEqual([layer.identity for layer in engine.update(dead, .2, dead=True)[0]], ["death"])
        self.assertEqual([layer.identity for layer in engine.update(revived, .3)[0]], ["revive"])
        self.assertEqual(engine.update(alive, .5)[0], ())

    def test_change_requires_first_field_type_even_if_other_condition_matches(self):
        rounds = "custom.demo.rounds"
        engine = FeedbackRules([rule("rounds", [condition(rounds, 0, "gte"), condition("hp.percent", 20, "lte")],
                                     mode="change", logic="any")])
        engine.update({rounds: "seven", "hp.percent": 15}, 1)
        self.assertEqual(engine.update({rounds: "six", "hp.percent": 15}, 1.1), ((), []))
        self.assertEqual(engine.update({rounds: 5, "hp.percent": 15}, 1.2), ((), []))
        self.assertEqual([event.reason for event in engine.update({rounds: 4, "hp.percent": 15}, 1.3)[1]],
                         ["rounds"])

    def test_numeric_operators_and_unknown_condition_combinations(self):
        threshold = "hp.percent"
        for operator, equal_result in (("eq", True), ("ne", False), ("lt", False),
                                       ("lte", True), ("gt", False), ("gte", True)):
            with self.subTest(operator=operator):
                engine = FeedbackRules([rule("number", [condition(threshold, 50, operator)])])
                self.assertEqual(bool(engine.update({threshold: 50}, 1)[0]), equal_result)
                for invalid in (None, False, "50", float("nan"), float("inf")):
                    self.assertEqual(engine.update({threshold: invalid}, 2)[0], ())

        clauses = [condition(threshold, 50, "lte"), condition("stamina.percent", 30, "lte"),
                   condition("stim.count", 0)]
        state = {threshold: 30, "stamina.percent": 40}
        for logic, matches in (("all", False), ("any", True), ("at_least", False)):
            with self.subTest(logic=logic):
                engine = FeedbackRules([rule("combo", clauses, logic=logic, at_least=2)])
                self.assertEqual(bool(engine.update(state, 1)[0]), matches)
                self.assertEqual(bool(engine.update({**state, "stim.count": 0}, 2)[0]), logic != "all")

    def test_exit_waits_for_known_false_and_cancels_if_condition_returns(self):
        engine = FeedbackRules([rule("exit", [condition("stamina.percent", 30, "lte")], mode="exit",
                                     confirm=.1, delay=.2, duration=.15, cooldown=.5)])
        low = {"stamina.percent": 30}
        high = {"stamina.percent": 80}
        sequence = ((low, 1), ({}, 1.1), (high, 1.2), (high, 1.6),
                    (low, 1.7), (high, 1.8), (low, 1.9), (low, 2.2),
                    (high, 2.3), (high, 2.59))
        for values, time in sequence:
            self.assertEqual(engine.update(values, time), ((), []))
        layers, events = engine.update(high, 2.6)
        self.assertEqual([event.reason for event in events], ["exit"])
        self.assertAlmostEqual(layers[0].until, 2.75)
        self.assertEqual(engine.update(high, 2.9), ((), []))

    def test_text_boolean_and_numeric_changes_and_window_expiry(self):
        for field, target, before, after in (("weapon.eruptor.chamber", "empty", "ready", "empty"),
                                             ("weapon.recoilless.chamber_empty", True, False, True)):
            with self.subTest(field=field):
                engine = FeedbackRules([rule("changed", [condition(field, target)], mode="change")])
                self.assertEqual(engine.update({field: before}, 0, seed=True), ((), []))
                self.assertEqual([event.reason for event in engine.update({field: after}, .1)[1]], ["changed"])
                self.assertEqual(engine.update({field: before}, .2)[1], [])

        hp = "hp.value"
        engine = FeedbackRules([rule("rise", [condition(hp, 0, "gte")], mode="increase", min_change=10,
                                     window=.25, duration=.1)])
        for now, amount in ((0, 20), (.1, 15), (.3, 21)):
            self.assertEqual(engine.update({hp: amount}, now), ((), []))
        self.assertEqual([event.reason for event in engine.update({hp: 25}, .35)[1]], ["rise"])
        engine.reset()
        for now, amount in ((1, 15), (1.15, 20), (1.26, 25)):
            self.assertEqual(engine.update({hp: amount}, now), ((), []))

    def test_named_active_layers_reset_only_affected_external_fields(self):
        event_field, other_field = "custom.demo.rounds", "custom.demo.alt"
        values = {event_field: 0, other_field: False, "hp.percent": 30}
        engine = FeedbackRules([
            rule("one", [condition(event_field, 0)]),
            rule("two", [condition(other_field, False)]),
            rule("native", [condition("hp.percent", 35, "lte")]),
        ])
        self.assertEqual([layer.identity for layer in engine.update(values, 1)[0]], ["one", "two", "native"])
        self.assertEqual(engine.reset_external({event_field}), {"one"})
        self.assertEqual(engine.active_names(1), ("two", "native"))
        self.assertEqual(engine.reset_external(), {"one", "two"})
        self.assertEqual(engine.active_names(1), ("native",))

    def test_per_channel_priority_ignores_zero_strength_and_keeps_caps_and_legacy_wave(self):
        condition_hp = [condition("hp.percent", 89, "lte")]
        engine = FeedbackRules([
            rule("first", condition_hp, priority=1, strength_a=12, strength_b=3,
                 waveform_a="weak_pulse", waveform_b="weak_pulse"),
            rule("higher", condition_hp, priority=5, strength_a=0, strength_b=7,
                 waveform_a="death_pulse", waveform_b="death_pulse"),
            rule("tie", condition_hp, priority=5, strength_a=0, strength_b=1,
                 waveform_b="heal_pulse"),
        ])
        settings = native_settings.defaults()
        settings["sender"].update(channel_mode="both", max_strength=10, max_strength_b=9)
        mixer = FeedbackMixer(native_settings.output_config(settings))
        layers, events = engine.update({"hp.percent": 80}, 1)
        self.assertEqual(len(events), 3)
        mixer.update_continuous(low_health=False, healing=False, hp=.8, now=1, rule_layers=layers)
        outputs = mixer.outputs(1)
        self.assertEqual((outputs["A"].strength, outputs["A"].waveform), (10, "weak_pulse"))
        self.assertEqual((outputs["B"].strength, outputs["B"].waveform), (9, "death_pulse"))
        mixer.add_pulse("heal_pulse", strength=1, strength_b=1, duration=.1, now=1, waveform="heal_pulse")
        self.assertEqual([output.waveform for output in mixer.outputs(1).values()], ["heal_pulse", "heal_pulse"])
        self.assertEqual(mixer.outputs(1.15)["B"].waveform, "death_pulse")

    def test_qualified_count_and_stim_one_frame_event(self):
        clauses = [condition("stim.self", True), condition("hp.percent", 28, "gt"),
                   condition("stamina.percent", 90, "gte")]
        engine = FeedbackRules([rule("stim", clauses, logic="all", mode="enter", delay=.15)])
        engine.update({"stim.self": False, "hp.percent": 40, "stamina.percent": 100}, 0)
        engine.update({"stim.self": True, "hp.percent": 60, "stamina.percent": 100}, .1)
        layers, commands = engine.update({"stim.self": False, "hp.percent": 60, "stamina.percent": 100}, .3)
        self.assertEqual(len(layers), 1)
        self.assertEqual(commands[0].reason, "stim")
        count = FeedbackRules([rule("mixed", clauses, logic="at_least", at_least=2)])
        self.assertEqual(count.update({"stim.self": False, "hp.percent": 60}, 0)[0], ())
        self.assertEqual(len(count.update({"stim.self": True, "hp.percent": 60}, 1)[0]), 1)

    def test_weapon_fields_and_change_window(self):
        state = HudState(valid=True, weapon=dict(type="recoilless", raw_fields=dict(chamber_empty=True)))
        self.assertEqual(observations(state)["weapon.recoilless.chamber_empty"], True)
        self.assertNotIn("weapon.recoilless.reserve", available_fields())
        with self.assertRaises(ValueError):
            validate_rules([rule("unknown", [condition("weapon.recoilless.reserve", 0)])])
        engine = FeedbackRules([rule("drain", [condition("stamina.percent", 99, "lt")],
                                     mode="decrease", window=.3, min_change=15)])
        for now, value in ((0, 100), (.1, 95), (.2, 89)):
            self.assertEqual(engine.update({"stamina.percent": value}, now)[0], ())
        layers, commands = engine.update({"stamina.percent": 84}, .3)
        self.assertEqual(len(layers), 1)
        self.assertEqual(commands[0].reason, "drain")

    def test_actual_session_uses_caps_and_clears_stale_or_paused(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "chef.jsonl"
            source.touch()
            settings = native_settings.defaults()
            settings["log_path"] = str(source)
            settings["sender"].update(channel_mode="both", max_strength=13, max_strength_b=11)
            settings["legacy_feedback"] = dict(stim=False, death=False, limb=False)
            settings["feedback_rules"] = validate_rules([
                rule("stamina", [condition("stamina.percent", 30, "lt")], strength_a=20,
                     strength_b=6, waveform_a="weak_pulse", waveform_b="heal_pulse"),
                rule("use_stim", [condition("stim.self", True)], mode="enter", duration=.12,
                     strength_a=0, strength_b=8, waveform_b="death_pulse", priority=1),
            ])
            settings["stim_strength_4"] = [0] * 5
            now = 0.0
            seq = 0
            clock = lambda: now
            bridge = NativeMockFeedbackBridge(native_settings.output_config(settings), clock=clock)
            session = NativeSession(settings, bridge, None, clock=clock)
            with closing(session):
                def feed(hp, stamina, count, delta=.1):
                    nonlocal now, seq
                    now += delta
                    seq += 1
                    row = dict(schema=1, session="tests", avatar_generation=0, seq=seq, valid=True,
                               reason=None, hp=hp, max_hp=100, elapsed_s=now, stamina=stamina, num_stims=count)
                    with source.open("a", encoding="utf-8") as stream:
                        stream.write(json.dumps(row) + "\n")
                    session.poll()

                def strengths():
                    return [session.last_outputs[ch]["strength"] for ch in ("A", "B")]

                feed(80, .25, 4)
                self.assertTrue(session.set_enabled(True))
                for _ in range(16):
                    feed(80, .25, 4)
                self.assertEqual(strengths(), [13, 6])
                self.assertEqual(session.active_rules, ("stamina",))
                feed(85, .25, 3)
                self.assertEqual(strengths(), [13, 11])
                self.assertEqual(session.last_outputs["B"]["waveform"], "death_pulse")
                self.assertEqual(session.last_commands[0].reason, "use_stim")
                self.assertEqual(session.active_rules, ("stamina", "use_stim"))
                now += .15
                session.poll()
                self.assertEqual(strengths(), [13, 6])
                self.assertEqual(session.active_rules, ("stamina",))
                now += .7
                session.poll()
                self.assertEqual(strengths(), [0, 0])
                self.assertEqual(session.active_rules, ())
                feed(85, .25, 3)
                self.assertEqual(strengths(), [0, 0])

    def test_external_source_rule_executes_and_new_run_reseeds_change(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            native = folder / "native.jsonl"
            manifest = folder / "source.json"
            snapshot = folder / "snapshot.json"
            native.touch()
            manifest.write_text(json.dumps({
                "schema": 1, "id": "demo", "name": "Demo", "snapshot": snapshot.name,
                "stale_after_s": .3,
                "fields": {"rounds": {"label": "Rounds", "type": "integer"}},
            }), encoding="utf-8")

            def publish(run, seq, rounds):
                snapshot.write_text(json.dumps({
                    "schema": 1, "source": "demo", "run": run, "seq": seq,
                    "values": {"rounds": rounds},
                }), encoding="utf-8")

            settings = native_settings.defaults()
            settings["log_path"] = str(native)
            settings["custom_source_path"] = str(manifest)
            settings["feedback_rules"] = [
                rule("empty", [condition("custom.demo.rounds", 0)], strength_a=9),
                rule("changed", [condition("custom.demo.rounds", 0, "gte")],
                     mode="change", strength_a=7, duration=.15),
            ]
            now = 0.0
            seq = 0
            clock = lambda: now
            bridge = NativeMockFeedbackBridge(native_settings.output_config(settings), clock=clock)
            publish("first", 0, 5)
            with closing(NativeSession(settings, bridge, None, clock=clock)) as session:
                def tick():
                    nonlocal now, seq
                    now += .12
                    seq += 1
                    row = dict(schema=1, session="test", avatar_generation=0, seq=seq, valid=True,
                               reason=None, hp=100, max_hp=100, elapsed_s=now)
                    with native.open("a", encoding="utf-8") as stream:
                        stream.write(json.dumps(row) + "\n")
                    session.poll()

                tick()
                self.assertTrue(session.set_enabled(True))
                publish("first", 1, 2)
                tick()
                self.assertEqual(session.active_rules, ())
                publish("first", 2, 0)
                tick()
                self.assertEqual(session.active_rules, ("empty", "changed"))
                self.assertEqual(session.last_outputs["A"]["strength"], 16)
                publish("second", 0, 1)
                tick()
                self.assertEqual(session.active_rules, ())
                self.assertEqual(session.last_outputs["A"]["strength"], 0)
                publish("second", 1, 0)
                tick()
                self.assertEqual(session.active_rules, ("empty", "changed"))
                for _ in range(3):
                    tick()
                self.assertEqual(session.custom_source.sample.status, "stale")
                self.assertEqual(session.active_rules, ())
                self.assertEqual(session.last_outputs["A"]["strength"], 0)

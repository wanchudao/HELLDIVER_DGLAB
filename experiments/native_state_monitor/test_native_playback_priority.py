"""Playback outcomes through Chef ingestion, the native session and the mock bridge."""
from __future__ import annotations

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from native_hp import initial_settings
from native_output import NativeMockFeedbackBridge
from native_session import NativeSession
import native_settings
from src.playback_priority import BUILTIN_RULES, playback_order


LOW = "builtin.hp_low"
DROP = "builtin.hp_drop"
DEATH = "builtin.death"
BLOCKER = "blocker"
EXTERNAL = "external_pulse"


def channel(*order, strength="priority", interruptions=None, timeout=1):
    return dict(strength=strength, queue_timeout=timeout, order=list(order),
                rules={identity: dict(interruption=rule) for identity, rule in (interruptions or {}).items()})


def config(a, b=None, *, enabled=True):
    return dict(enabled=enabled, A=a, B=b if b is not None else channel())


def custom_rule(identity, field, target, *, operator="eq", mode="sustain", duration=.3,
                strength_a=22, strength_b=0, waveform="death_pulse"):
    return dict(id=identity, name=identity, mode=mode, duration=duration,
                strength_a=strength_a, strength_b=strength_b, waveform_a=waveform,
                conditions=[dict(field=field, operator=operator, value=target)])


class Run:
    def __init__(self, folder, playback, *, hp=True, external=False, death=False, rules=()):
        self.time = 10.0
        self.seq = 0
        self.native = folder / "chef.jsonl"
        self.native.touch()
        self.snapshot = folder / "snapshot.json"
        self.external_seq = 0
        settings = native_settings.defaults()
        settings.update(log_path=str(self.native), feedback_rules=list(rules),
                        legacy_feedback=dict(stim=False, limb=False, death=death))
        settings["sender"].update(channel_mode="both", max_strength=100, max_strength_b=100,
                                  death_pulse_strength=37, death_pulse_strength_b=0)
        settings["trigger"]["low_health_threshold_percent"] = 0
        if hp:
            profile = initial_settings(settings)
            profile["low"].update(enabled=True, enter=70, exit=75, strength_a=10, strength_b=12,
                                  wave_a="weak_pulse", wave_b="official_tide")
            profile["drop"].update(enabled=True, minimum=10, window=0, duration=.42,
                                   strength_a=18, strength_b=6,
                                   wave_a="official_combo", wave_b="official_taps")
            settings["hp_feedback"] = profile
        if external:
            manifest = folder / "source.json"
            self.write_json(manifest, dict(schema=1, id="demo", name="Demo", snapshot=self.snapshot.name,
                                           stale_after_s=1.5, fields={"empty": dict(type="boolean", label="Empty")}))
            settings["custom_source_path"] = str(manifest)
        if playback is not None:
            settings["playback_priority"] = playback
        else:
            settings.pop("playback_priority", None)
        saved = folder / "settings.json"
        self.write_json(saved, settings)
        self.settings = native_settings.load(saved)
        clock = lambda: self.time
        self.bridge = NativeMockFeedbackBridge(native_settings.output_config(self.settings), clock=clock)
        self.session = NativeSession(self.settings, self.bridge, None, clock=clock)

    @staticmethod
    def write_json(path, record):
        path.write_text(json.dumps(record), encoding="utf-8")

    def publish(self, empty):
        self.external_seq += 1
        self.write_json(self.snapshot, dict(schema=1, source="demo", run="test", seq=self.external_seq,
                                            values={"empty": empty}))

    def feed(self, hp=100, stamina=.8, *, delta=.12, generation=0):
        self.time += delta
        self.seq += 1
        row = dict(schema=1, session="mock", avatar_generation=generation, seq=self.seq, valid=True,
                   reason=None, hp=hp, max_hp=100, elapsed_s=self.time, stamina=stamina, num_stims=4)
        with self.native.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row) + "\n")
        self.session.poll()
        return self.output()

    def output(self, channel="A"):
        sample = self.session.last_outputs[channel]
        return sample["strength"], sample["waveform"], sample.get("rule_id")


class PlaybackPriorityTests(unittest.TestCase):
    def run_session(self, priority, *, start_hp=65, **options):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        run = Run(Path(folder.name), priority, **options)
        self.addCleanup(run.session.close)
        if options.get("external"):
            run.publish(False)
        run.feed(start_hp)
        self.assertTrue(run.session.set_enabled(True))
        run.feed(start_hp)
        return run

    def test_old_settings_and_disabled_priority_preserve_original_hp_mix(self):
        disabled = config(channel(LOW, DROP, interruptions={LOW: "skip", DROP: "queue"}), enabled=False)
        old = self.run_session(None)
        opted_out = self.run_session(disabled)
        self.assertFalse(old.settings["playback_priority"]["enabled"])
        for run in (old, opted_out):
            with self.subTest(explicit=run is opted_out):
                self.assertEqual(run.output(), (10, "weak_pulse", None))
                self.assertEqual(run.feed(50), (28, "official_combo", None))
                self.assertEqual(run.output("B"), (18, "official_taps", None))
                self.assertEqual(run.feed(50, delta=.43), (10, "weak_pulse", None))

    def test_drag_order_and_strength_are_independent_between_channels(self):
        run = self.run_session(config(
            channel(LOW, DROP, strength="sum"),
            channel(DROP, LOW, strength="max"),
        ))
        self.assertEqual(run.output(), (10, "weak_pulse", LOW))
        self.assertEqual(run.output("B"), (12, "official_tide", LOW))
        self.assertEqual(run.feed(50), (28, "weak_pulse", LOW))
        self.assertEqual(run.output("B"), (12, "official_taps", DROP))
        self.assertEqual(run.feed(50, delta=.43), (10, "weak_pulse", LOW))
        self.assertEqual(run.output("B"), (12, "official_tide", LOW))

    def test_legacy_priorities_migrate_to_order_with_saved_order_breaking_ties(self):
        legacy = channel(BLOCKER, LOW, DROP)
        legacy.update(tie="keep", rules={LOW: {"interruption": "remaining", "priority": 10},
                                         DROP: {"interruption": "queue", "priority": 10},
                                         BLOCKER: {"interruption": "skip", "priority": -10}})
        run = self.run_session(config(legacy), rules=[custom_rule(BLOCKER, "stamina.percent", 0)])
        migrated = run.settings["playback_priority"]["A"]
        order = migrated["order"]
        self.assertEqual(set(order), set(BUILTIN_RULES) | {BLOCKER})
        self.assertLess(order.index(LOW), order.index(DROP))
        self.assertLess(order.index(DROP), order.index(BLOCKER))
        self.assertNotIn("tie", migrated)
        self.assertEqual(migrated["rules"][DROP], {"interruption": "queue"})
        self.assertEqual(run.feed(50), (10, "weak_pulse", LOW))

    def test_new_global_rank_overrides_custom_legacy_priority_and_appends_new_rules(self):
        rule = dict(custom_rule(BLOCKER, "stamina.percent", 20, operator="lt"), priority=100)
        run = self.run_session(config(channel(LOW, BLOCKER)), rules=[rule])
        self.assertEqual(run.feed(65, .1), (10, "weak_pulse", LOW))
        order = run.settings["playback_priority"]["A"]["order"]
        new = dict(custom_rule("new_rule", "stamina.percent", 0), priority=100)
        saved = native_settings.validate(dict(run.settings, feedback_rules=[rule, new]))
        self.assertEqual(saved["playback_priority"]["A"]["order"], order + ["new_rule"])
        self.assertEqual(playback_order({}, [rule])[:4], [DEATH, "builtin.stim", "builtin.heal", BLOCKER])

    def test_native_hp_pulse_resumes_only_within_its_original_duration(self):
        priority = config(channel(BLOCKER, DROP, LOW))
        run = self.run_session(priority, rules=[custom_rule(BLOCKER, "stamina.percent", 20, operator="lt")])
        self.assertEqual(run.feed(50), (18, "official_combo", DROP))
        self.assertEqual(run.feed(50, .1), (22, "death_pulse", BLOCKER))
        self.assertEqual(run.feed(50), (18, "official_combo", DROP))
        self.assertEqual(run.feed(50, delta=.2), (10, "weak_pulse", LOW))

        self.assertEqual(run.feed(35), (18, "official_combo", DROP))
        for _ in range(4):
            self.assertEqual(run.feed(35, .1), (22, "death_pulse", BLOCKER))
        self.assertEqual(run.feed(35), (10, "weak_pulse", LOW))

    def test_external_pulse_can_wait_beyond_its_original_deadline(self):
        run = self.queued_source()
        for _ in range(4):
            self.assertEqual(run.feed(stamina=.1), (22, "death_pulse", BLOCKER))
        self.assertEqual(run.feed(), (16, "official_taps", EXTERNAL))
        self.assertEqual(run.feed(delta=.2), (16, "official_taps", EXTERNAL))
        self.assertEqual(run.feed(delta=.11), (0, "", None))

    def test_queued_pulse_expires_after_wait_timeout(self):
        run = self.queued_source()
        for _ in range(9):
            self.assertEqual(run.feed(stamina=.1), (22, "death_pulse", BLOCKER))
        self.assertEqual(run.feed(), (0, "", None))

    def test_subunit_priority_pulse_does_not_block_audible_output(self):
        soft = custom_rule("soft", "stamina.percent", 20, operator="lt", mode="enter", strength_a=.4)
        priority = config(channel("soft", interruptions={"soft": "queue"}))
        run = self.run_session(priority, rules=[soft])
        self.assertEqual(run.feed(65, .1), (10, "weak_pulse", LOW))
        for _ in range(9):
            self.assertEqual(run.feed(65, .1), (10, "weak_pulse", LOW))

    def queued_source(self):
        priority = config(channel(DEATH, BLOCKER, EXTERNAL, interruptions={EXTERNAL: "queue"}))
        rules = [custom_rule(BLOCKER, "stamina.percent", 20, operator="lt"),
                 custom_rule(EXTERNAL, "custom.demo.empty", True, mode="enter", duration=.3,
                             strength_a=16, waveform="official_taps")]
        run = self.run_session(priority, hp=False, external=True, death=True, rules=rules)
        self.assertEqual(run.feed(stamina=.1), (22, "death_pulse", BLOCKER))
        run.publish(True)
        self.assertEqual(run.feed(stamina=.1), (22, "death_pulse", BLOCKER))
        return run

    def test_waiting_external_pulse_is_canceled_when_source_goes_unavailable(self):
        run = self.queued_source()
        run.snapshot.unlink()
        run.time += .12
        run.session.poll()
        self.assertEqual(run.session.custom_source.sample.status, "unavailable")
        self.assertEqual(run.output(), (22, "death_pulse", BLOCKER))
        self.assertEqual(run.feed(), (0, "", None))

    def test_death_and_f8_each_clear_waiting_external_pulse(self):
        with self.subTest(action="death"):
            run = self.queued_source()
            self.assertEqual(run.feed(0, .1), (37, "death_pulse", DEATH))
            self.assertEqual(run.feed(generation=1), (0, "", None))
            self.assertEqual(run.feed(generation=1), (0, "", None))
        with self.subTest(action="F8"):
            run = self.queued_source()
            self.assertFalse(run.session.set_enabled(False))
            self.assertEqual(run.feed(), (0, "", None))
            self.assertTrue(run.session.set_enabled(True))
            self.assertEqual(run.feed(), (0, "", None))

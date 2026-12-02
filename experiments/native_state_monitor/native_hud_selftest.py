"""Offline self-test for native_hud (not collected by test_*.py)."""
from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from monitor import Monitor, Observation, parse_observation
from native_hud import (FeedbackCommand, HudFeedback, HudModel, HudState, LimbFeedbackConfig,
                        LimbFeedbackController, MockFeedbackBridge,
                        StimFeedbackConfig, StimFeedbackController, render, replay_log)


def obs(**kw):
    base = dict(session="s", seq=1, generation=0, valid=True, reason=None,
                hp=125, hp_raw=None, max_hp=125, stamina=0.5, t=1.0, zone_raw=-1,
                zone_reason=None, num_stims=4, flags=None)
    base.update(kw)
    return Observation(**base)


class RenderTests(unittest.TestCase):
    def test_modes(self) -> None:
        state = HudState(hp_pct=80.0, stamina_pct=73.0,
                         levels=(3, 3, 2, 1, 0), valid=True)
        self.assertIn("LA 3", render(state, "standard"))
        self.assertIn("HP80", render(state, "compact"))
        self.assertIn("L3 R2", render(state, "streamer").replace("L3", "L3"))
        self.assertIn("R0*", render(state, "streamer"))

    def test_visual_icons_remain_confirmed_without_legacy_estimate_markers(self) -> None:
        from limb_estimate import LimbEstimator
        estimator = LimbEstimator()
        estimator.update(session="s", generation=1, hp=125, max_hp=125,
                         levels=(3, 3, 3, 3, 3), dead=False)
        frame = estimator.update(session="s", generation=1, hp=39, max_hp=125,
                                 levels=(3, 3, 3, 0, 0), dead=False)
        state = HudState(hp_pct=31.2, stamina_pct=100, levels=(3, 3, 3, 0, 0),
                         valid=True, limb_est=frame.parts,
                         icon_count=2, icon_parts=("leg_left", "leg_right"))
        legacy = render(state)
        self.assertIn("LL 0?   RL 0?*", legacy)
        self.assertIn("estimate only", legacy)
        for mode in ("standard", "compact", "streamer"):
            with self.subTest(mode=mode):
                text = render(state, mode, show_estimates=False)
                self.assertIn("TIER 0-3", text)
                self.assertIn("DEBUFF 2 LL RL", text)
                self.assertNotIn("?", text)
                self.assertNotIn("estimate only", text)
        self.assertIn("LL 0   RL 0*", render(state, show_estimates=False))

    def test_hiding_estimates_does_not_invent_missing_tiers(self) -> None:
        state = HudState(valid=False, reason="stale", levels=None)
        text = render(state, show_estimates=False)
        self.assertIn("stale", text)
        self.assertIn("CHEST ?", text)
        self.assertNotIn("estimate only", text)

    def test_current_weapon_and_chamber_state_follow_the_log(self) -> None:
        model = HudModel()
        sample = dict(schema=1, session="s", avatar_generation=0, valid=True,
                      reason=None, hp=125, max_hp=125)
        eruptor = dict(type="eruptor", rounds=3, capacity=5, magazines=6, chamber_empty=False)
        ultimatum = dict(type="ultimatum", capacity=1, magazines=0)
        frames = [
            ({**eruptor, "chamber_state": "ready"}, "ERUPTOR 3/5 MAGS 6 READY"),
            ({**eruptor, "chamber_state": "bolt_cycle_required"}, "ERUPTOR 3/5 MAGS 6 待拉栓"),
            (None, None),
            ({**ultimatum, "rounds": 0, "chamber_empty": True, "chamber_state": "empty"},
             "ULTIMATUM 0/1 MAGS 0 EMPTY"),
            ({**ultimatum, "rounds": 1, "chamber_empty": False, "chamber_state": "ready"},
             "ULTIMATUM 1/1 MAGS 0 READY"),
            ({**ultimatum, "rounds": None, "chamber_state": "unknown"}, "ULTIMATUM ?/1 MAGS 0 ?"),
        ]
        for seq, (weapon, expected) in enumerate(frames, 1):
            state = model.update(parse_observation(dict(sample, seq=seq, weapon=weapon)))
            for mode in ("standard", "compact", "streamer"):
                text = render(state, mode)
                if expected is None:
                    self.assertNotIn("ERUPTOR", text)
                    self.assertNotIn("ULTIMATUM", text)
                else:
                    self.assertIn(expected, text)

    def test_stim_capacity_from_first_spawn_count(self) -> None:
        for count, expected in ((2, 4), (6, 6)):
            model = HudModel()
            state = model.update(obs(num_stims=count, zone_raw=-1))
            self.assertEqual(state.stim_capacity, expected)

    def test_four_stim_spawn_defaults_to_four_and_upgrades_above_four(self) -> None:
        model = HudModel()
        state = model.update(obs(num_stims=4, zone_raw=-1))
        self.assertEqual(state.stim_capacity, 4)
        state = model.update(obs(num_stims=5, zone_raw=-1))
        self.assertEqual(state.stim_capacity, 6)
        state = model.update(obs(num_stims=6, zone_raw=-1))
        self.assertEqual(state.stim_capacity, 6)

    def test_unknown_levels(self) -> None:
        state = HudState(hp_pct=None, stamina_pct=None, levels=None, valid=False)
        self.assertIn("?", render(state, "compact"))
        self.assertIn("--", render(state, "standard"))

    def test_death_boundaries_drop_cached_zones(self) -> None:
        model = HudModel()
        self.assertEqual(model.update(obs(zone_raw=-13)).worst_level, 0)
        dead = model.update(obs(hp=0, hp_raw=-4, zone_raw=None))
        self.assertIsNone(dead.levels)
        self.assertEqual(dead.hp_raw, -4)
        for mode in ("standard", "compact", "streamer"):
            self.assertIn("DEAD", render(dead, mode))
        measured = model.update(obs(hp=0, hp_raw=0, zone_raw=-13))
        self.assertEqual(measured.worst_level, 0)
        recovered = model.update(obs(hp=0.01, zone_raw=None))
        self.assertIsNone(recovered.levels)
        self.assertNotIn("DEAD", render(recovered))

    def test_live_poll_drains_batch_and_clears_stale_once(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "chef.log"
            now = 10.0
            monitor = Monitor(path, clock=lambda: now)
            row = dict(schema=1, session="s", avatar_generation=1, valid=True,
                       hp=100, max_hp=100, reason=None, flags=None)
            records = [dict(row, seq=1, zone_health_sample=dict(kind="baseline", value=-13)),
                       dict(row, seq=2)]
            path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
            model = HudModel()
            first, second = model.poll(monitor)
            self.assertEqual((first.seq, second.seq, second.worst_level), (1, 2, 0))
            self.assertEqual(list(model.poll(monitor)), [])
            now += 2.1
            stale, = model.poll(monitor)
            self.assertEqual(stale.reason, "stale")
            self.assertIsNone(stale.levels)
            self.assertEqual(list(model.poll(monitor)), [])
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(dict(row, seq=3)) + "\n")
            resumed, = model.poll(monitor)
            self.assertIsNone(resumed.levels)


class FeedbackTests(unittest.TestCase):
    def setUp(self) -> None:
        self.c = LimbFeedbackController(LimbFeedbackConfig(
            sustain_mode="until_heal"))

    def test_tier_pulses_and_sustain(self) -> None:
        c = self.c
        self.assertEqual(c.update((3, 3, 3, 3), 0.0), [])
        cmds = c.update((2, 3, 3, 3), 0.1)
        self.assertEqual([x.kind for x in cmds], ["injury_pulse"])
        self.assertEqual(cmds[0].reason, "body_tier_3_to_2")
        cmds = c.update((1, 3, 3, 3), 0.2)
        self.assertEqual(cmds[0].reason, "body_tier_2_to_1")
        cmds = c.update((0, 3, 3, 3), 0.3)
        self.assertEqual([x.kind for x in cmds],
                         ["injury_pulse", "sustain_start"])
        self.assertEqual(cmds[0].reason, "body_tier_1_to_0")
        self.assertEqual(c.update((0, 3, 3, 3), 0.4), [])
        cmds = c.update((3, 3, 3, 3), 0.5)
        self.assertEqual([x.kind for x in cmds], ["sustain_stop"])

    def test_capped_and_blocked(self) -> None:
        c = LimbFeedbackController(LimbFeedbackConfig(
            sustain_mode="capped", sustain_max_seconds=2.0))
        c.update((1, 3, 3, 3), 0.0)
        cmds = c.update((0, 3, 3, 3), 0.1)
        self.assertIn("sustain_start", [x.kind for x in cmds])
        self.assertIn("sustain_stop", [x.kind for x in c.update((0, 3, 3, 3), 2.2)])
        self.assertNotIn("sustain_start",
                         [x.kind for x in c.update((0, 3, 3, 3), 2.3)])

    def test_invalid_stops_and_resets(self) -> None:
        c = self.c
        c.update((1, 3, 3, 3), 0.0)
        c.update((0, 3, 3, 3), 0.1)
        cmds = c.update(None, 0.2, valid=False)
        self.assertEqual([x.kind for x in cmds], ["sustain_stop"])

    def test_multiple_limbs_merge_to_one_pulse(self) -> None:
        c = self.c
        c.update((3, 3, 3, 3), 0.0)
        cmds = c.update((2, 1, 3, 3), 0.1)
        pulses = [x for x in cmds if x.kind == "injury_pulse"]
        self.assertEqual(len(pulses), 1)
        self.assertEqual(pulses[0].reason, "body_tier_2_to_1")

    def test_chest_tier_fires(self) -> None:
        c = self.c
        c.update((3, 3, 3, 3, 3), 0.0)
        cmds = c.update((0, 3, 3, 3, 3), 0.1)
        self.assertEqual([x.kind for x in cmds],
                         ["injury_pulse", "sustain_start"])
        self.assertEqual(cmds[0].reason, "body_tier_1_to_0")
        self.assertEqual(cmds[0].limb, "chest")


class StimFeedbackTests(unittest.TestCase):
    def state(self, count, hp, stamina, gen=1, valid=True, cap=4):
        return HudState(hp_pct=hp, stamina_pct=stamina, levels=(3,3,3,3),
                        stim_current=count, stim_capacity=cap, valid=valid,
                        generation=gen, now=1.0)

    def test_self_stim_uses_table_and_suppresses_heal(self) -> None:
        c = StimFeedbackController()
        c.update(self.state(4, 50, 50), 0.0)
        cmds = c.update(self.state(3, 100, 100), 2.1)
        self.assertEqual([x.kind for x in cmds], ["stim_pulse"])
        self.assertEqual(cmds[0].strength, 8)
        self.assertTrue(c.self_stim_detected)
        self.assertTrue(c.heal_detected)

    def test_self_stim_full_hp_low_stamina(self) -> None:
        c = StimFeedbackController()
        c.update(self.state(4, 100, 20), 0.0)
        cmds = c.update(self.state(3, 100, 100), 2.1)
        self.assertEqual([x.kind for x in cmds], ["stim_pulse"])
        self.assertTrue(c.self_stim_detected)
        self.assertFalse(c.heal_detected)

    def test_give_is_silent(self) -> None:
        c = StimFeedbackController()
        c.update(self.state(4, 100, 100), 0.0)
        self.assertEqual(c.update(self.state(3, 100, 100), 2.1), [])

    def test_received_heal_uses_hp_logic(self) -> None:
        c = StimFeedbackController()
        c.update(self.state(4, 50, 50), 0.0)
        cmds = c.update(self.state(4, 80, 50), 2.0)
        self.assertEqual([x.kind for x in cmds], ["heal_pulse"])
        self.assertFalse(c.self_stim_detected)
        self.assertTrue(c.heal_detected)

    def test_restored_vital_is_not_a_stim_jump(self) -> None:
        for hp, stamina in ((None, 90), (60, None)):
            with self.subTest(hp=hp, stamina=stamina):
                c = StimFeedbackController()
                c.update(self.state(4, 60, 90), 0.0)
                c.update(self.state(4, hp, stamina), 2.0)
                self.assertEqual(c.update(self.state(3, 60, 90), 2.1), [])
                self.assertFalse(c.self_stim_detected)
                self.assertFalse(c.heal_detected)
                self.assertEqual(c.update(self.state(3, 60, 90), 2.2), [])

    def test_delayed_stim_cannot_use_a_vital_interrupted_during_the_window(self) -> None:
        for gap_on_drop in (True, False):
            with self.subTest(gap_on_drop=gap_on_drop):
                c = StimFeedbackController()
                c.update(self.state(4, 50, 15), 0.0)
                self.assertEqual(c.update(self.state(3, 50, None if gap_on_drop else 15), 2.0), [])
                if not gap_on_drop:
                    self.assertEqual(c.update(self.state(3, 50, None), 2.1), [])
                self.assertEqual(c.update(self.state(3, 50, 90), 2.2), [])
                self.assertFalse(c.self_stim_detected)
                commands = c.update(self.state(3, 80, 90), 2.3)
                self.assertEqual([x.kind for x in commands], ["stim_pulse"])
                self.assertTrue(c.self_stim_detected)
                self.assertTrue(c.heal_detected)

    def test_restored_hp_is_not_healing_and_detection_ignores_stim_strength(self) -> None:
        c = StimFeedbackController(StimFeedbackConfig(strength_4=(0, 0, 0, 0, 0)))
        c.update(self.state(4, None, 90), 0.0)
        self.assertEqual(c.update(self.state(4, 50, 90), 2.0), [])
        self.assertFalse(c.heal_detected)
        self.assertEqual(c.update(self.state(3, 80, 90), 2.1), [])
        self.assertTrue(c.self_stim_detected)
        self.assertTrue(c.heal_detected)
        c.update(self.state(3, 80, 90), 2.2)
        self.assertFalse(c.heal_detected)

    def test_revive_suppresses_heal(self) -> None:
        c = StimFeedbackController()
        c.update(self.state(4, 10, 10, gen=1), 0.0)
        self.assertEqual(c.update(self.state(4, 40, 50, gen=2), 2.0), [])
        self.assertEqual(c.update(self.state(3, 60, 75, gen=2), 2.1), [])
        self.assertEqual(c.update(self.state(3, 80, 95, gen=2), 3.4), [])
        after = c.update(self.state(3, 100, 95, gen=2), 3.6)
        self.assertEqual([cmd.kind for cmd in after], ["heal_pulse"])

    def test_death_and_invalid_gap_start_grace_on_first_live_frame(self) -> None:
        for recovered_generation in (1, 2):
            with self.subTest(generation=recovered_generation):
                policy = HudFeedback(None, None, False)
                model = HudModel()
                samples = [
                    (1.0, obs(generation=1)),
                    (2.0, obs(generation=1, hp=0, hp_raw=-10)),
                    (3.0, obs(generation=recovered_generation, valid=False,
                              hp=None, reason="avatar_missing")),
                    (10.0, obs(generation=recovered_generation, hp=35)),
                    (10.1, obs(generation=recovered_generation, hp=60, num_stims=3)),
                    (11.4, obs(generation=recovered_generation, hp=60, num_stims=2)),
                    (11.7, obs(generation=recovered_generation, hp=80, num_stims=2)),
                ]
                for t, sample in samples:
                    self.assertEqual(policy.update(model.update(sample), t)[0], [])
                alive = model.update(obs(generation=recovered_generation, hp=100, num_stims=1))
                commands, _ = policy.update(alive, 12.0)
                self.assertEqual([cmd.kind for cmd in commands], ["stim_pulse"])

    def test_late_recovery_does_not_confirm_pending_self_stim(self) -> None:
        c = StimFeedbackController()
        c.update(self.state(4, 50, 15), 0.0)
        c.update(self.state(3, 50, 15), 2.0)
        self.assertEqual(c.update(self.state(3, 50, 90), 4.0), [])
        commands = c.update(self.state(3, 80, 90), 4.1)
        self.assertEqual([cmd.kind for cmd in commands], ["heal_pulse"])

    def test_six_capacity_table(self) -> None:
        c = StimFeedbackController(StimFeedbackConfig())
        c.update(self.state(6, 50, 50, cap=6), 0.0)
        cmds = c.update(self.state(5, 100, 100, cap=6), 2.1)
        self.assertEqual(cmds[0].kind, "stim_pulse")
        self.assertEqual(cmds[0].strength, 6)

    def test_self_stim_jump_arrives_after_drop(self) -> None:
        c = StimFeedbackController()
        c.update(self.state(2, 7, 100), 0.0)
        self.assertEqual(c.update(self.state(1, 7, 100), 2.1), [])
        cmds = c.update(self.state(1, 57, 100), 2.3)
        self.assertEqual([x.kind for x in cmds], ["stim_pulse"])
        self.assertEqual(cmds[0].strength, 25)


class EstimatorTests(unittest.TestCase):
    def test_mark_sequence_estimates(self) -> None:
        from limb_estimate import LimbEstimator
        seq = [
            (1, 125, (3, 3, 3, 3, 3)),
            (1, 113, (3, 3, 1, 3, 3)),
            (1, 101, (3, 3, 0, 3, 3)),
            (1, 89, (3, 3, 0, 3, 3)),
            (3, 125, (3, 3, 3, 3, 3)),
            (3, 112, (3, 3, 1, 3, 3)),
            (3, 99, (3, 3, 0, 3, 3)),
            (3, 36, (0, 3, 0, 3, 3)),
        ]
        est = LimbEstimator()
        labels = []
        for gen, hp, levels in seq:
            frame = est.update(session="s", generation=gen, hp=hp, max_hp=125,
                               levels=levels, dead=False)
            labels.append({p.part: p.broken for p in frame.parts})
        self.assertEqual(labels[2]["arm_right"], "possible")
        self.assertEqual(labels[3]["arm_right"], "yes")
        self.assertEqual(labels[6]["arm_right"], "possible")
        self.assertEqual(labels[7]["chest"], "yes")

    def test_render_markers(self) -> None:
        from limb_estimate import LimbEstimator
        est = LimbEstimator()
        est.update(session="s", generation=1, hp=125, max_hp=125,
                   levels=(3, 3, 3, 3, 3), dead=False)
        frame = est.update(session="s", generation=1, hp=89, max_hp=125,
                           levels=(3, 3, 0, 3, 3), dead=False)
        state = HudState(hp_pct=71.2, stamina_pct=100, levels=(3, 3, 0, 3, 3),
                         valid=True, limb_est=frame.parts)
        text = render(state, "streamer")
        self.assertIn("R0!", text)
        self.assertIn("estimate only", render(state, "standard"))


class MockBridgeTests(unittest.TestCase):
    def test_replay_legacy_invalid_and_dead_clear_all_output(self) -> None:
        row = dict(schema=1, session="s", avatar_generation=1, valid=True,
                   reason=None, max_hp=125, hp=100, num_stims=4, flags=None)
        normal = dict(kind="baseline", value=-1)
        damaged = dict(kind="change", value=-13)
        invalid = dict(valid=False, hp=None, max_hp=None, reason="health_invalid")
        samples = [dict(zone_health_sample=normal), dict(zone_health_sample=damaged),
                   invalid, dict(zone_health_sample=normal), dict(zone_health_sample=damaged),
                   dict(hp=0, hp_raw=-8, num_stims=3, zone_health_sample=damaged),
                   dict(hp=125)]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "chef.log"
            output = Path(folder) / "decisions.jsonl"
            with path.open("w", encoding="utf-8") as handle:
                for seq, sample in enumerate(samples, 1):
                    record = dict(row, seq=seq, elapsed_s=50 + seq * 0.1)
                    record.update(sample)
                    handle.write(json.dumps(record) + "\n")
            with contextlib.redirect_stdout(io.StringIO()):
                replay_log(str(path), mock_feedback=True, feedback_log=str(output))
            decisions = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(decisions), len(samples))
        self.assertEqual(decisions[0]["t"], 50.1)
        self.assertGreater(decisions[1]["outputs"]["A"]["strength"], 0)
        self.assertGreater(decisions[4]["outputs"]["A"]["strength"], 0)
        legacy, dead, resumed = decisions[2], decisions[5], decisions[6]
        self.assertEqual((legacy["seq"], legacy["reason"]), (3, "health_invalid"))
        self.assertIsNone(legacy["dead"])
        self.assertIsNone(legacy["hp_raw"])
        self.assertIsNone(legacy["levels"])
        self.assertEqual((dead["hp_pct"], dead["hp_raw"], dead["dead"]), (0, -8, True))
        for boundary in (legacy, dead):
            # The tier-0 estimate is not "yes" here, so no zero layer starts;
            # what matters is that no stale command/output survives.
            self.assertEqual([c["kind"] for c in boundary["commands"]], [])
            self.assertTrue(all(ch["strength"] == 0 for ch in boundary["outputs"].values()))
        self.assertIsNone(resumed["levels"])
        self.assertEqual(resumed["commands"], [])

    def test_mock_continuous_layer_obeys_sustain_mode(self) -> None:
        state = HudState(valid=True, levels=(0, 3, 3, 3, 3), generation=1)
        for mode in ("off", "capped"):
            feedback = HudFeedback(LimbFeedbackConfig(sustain_mode=mode, sustain_max_seconds=1),
                                   None, True)
            with contextlib.redirect_stdout(io.StringIO()):
                _, before = feedback.update(state, 1.0)
                _, after = feedback.update(state, 2.1)
            self.assertEqual(before["A"]["strength"], 0 if mode == "off" else 6)
            self.assertEqual(after["A"]["strength"], 0)

    def test_injury_reaches_mixer(self) -> None:
        lines = []
        bridge = MockFeedbackBridge(emit=lines.append)
        bridge.apply([FeedbackCommand("injury_pulse", 20, 2.0, "test")], 1.0)
        self.assertTrue(any("A=20" in line for line in lines))

    def test_limb_zero_continuous_layer(self) -> None:
        bridge = MockFeedbackBridge(limb_zero_strength=7)
        bridge.tick(0.0, True)
        self.assertEqual(bridge.mixer.outputs(0.0)["A"].strength, 7)
        bridge.tick(0.1, False)
        self.assertEqual(bridge.mixer.outputs(0.1)["A"].strength, 0)


if __name__ == "__main__":
    unittest.main()

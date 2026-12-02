"""Output bridge regressions use fake clocks, senders and WebSockets only."""
from __future__ import annotations

import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

try:
    from .native_hud import FeedbackCommand, HudState
    from .native_output import (HardwareFeedbackBridge, NativeMockFeedbackBridge,
                                NativeVitalsFeedbackController, _MockSender)
except ImportError:
    from native_hud import FeedbackCommand, HudState
    from native_output import (HardwareFeedbackBridge, NativeMockFeedbackBridge,
                               NativeVitalsFeedbackController, _MockSender)


class FakeHardwareSender(_MockSender):
    def __init__(self, config, clock):
        super().__init__(config, clock)
        self.epoch = 1
        self.connected = True
        self.initializations = 0
        self.closed = False

    def init_sender(self, config, *, qr_callback=None):
        self.initializations += 1
        if qr_callback is not None:
            qr_callback("ws://offline.invalid/pair")

    def pairing_token(self):
        return self.epoch if self.connected else None

    def ui_output_snapshot(self):
        return dict(super().ui_output_snapshot(), connected=self.connected)

    def safe_stop(self):
        super().safe_stop()
        self.closed = True


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.clock = lambda: self.now
        self.config = {"sender": {"channel_mode": "both", "max_strength": 20,
                                  "max_strength_b": 11},
                       "trigger": {"max_frame_gap_sec": .6}}
        self.bridge = NativeMockFeedbackBridge(self.config, clock=self.clock)

    def start(self, bridge=None):
        bridge = bridge or self.bridge
        bridge.tick(valid=True, hp=1)
        self.assertTrue(bridge.set_enabled(True))
        bridge.tick(valid=True, hp=1)

    def assert_zero(self, bridge=None):
        values = (bridge or self.bridge).outputs()
        self.assertEqual({ch: value["strength"] for ch, value in values.items()},
                         {"A": 0, "B": 0})

    def test_default_is_paused_and_requires_fresh_frame(self):
        self.assertFalse(self.bridge.enabled)
        self.assertFalse(self.bridge.set_enabled(True))
        self.bridge.ingest([FeedbackCommand("injury_pulse", 20, 2)])
        self.assert_zero()

    def test_hardware_requires_explicit_boolean_opt_in(self):
        fake = FakeHardwareSender(self.config, self.clock)
        bridge = HardwareFeedbackBridge(self.config, sender=fake, clock=self.clock)
        self.assertEqual(fake.initializations, 0)
        self.assertFalse(bridge.set_enabled(True))
        bridge.close()
        with self.assertRaises(ValueError):
            HardwareFeedbackBridge(self.config, hardware_enabled="yes", sender=fake)

    def test_command_intensity_duration_and_two_channel_caps(self):
        self.start()
        self.bridge.ingest([FeedbackCommand("injury_pulse", 18, .3)])
        self.assertEqual(self.bridge.outputs()["A"]["strength"], 18)
        self.assertEqual(self.bridge.outputs()["B"]["strength"], 11)
        self.now += .31
        self.bridge.tick(valid=True, hp=1)
        self.assert_zero()

    def test_sustain_and_heal_overlap_then_sustain_stop_retains_pulse(self):
        self.start()
        self.bridge.ingest([FeedbackCommand("sustain_start", 6),
                            FeedbackCommand("stim_pulse", 9, .4)])
        self.assertEqual(self.bridge.outputs()["A"]["strength"], 15)
        self.bridge.ingest([FeedbackCommand("sustain_stop")])
        self.assertEqual(self.bridge.outputs()["A"]["strength"], 9)
        self.now += .41
        self.bridge.tick(valid=True, hp=1)
        self.assert_zero()

    def test_sustain_command_strength_is_used(self):
        self.start()
        self.bridge.ingest([FeedbackCommand("sustain_start", 7)])
        self.assertEqual(self.bridge.outputs()["A"]["strength"], 7)
        self.now += .3
        self.bridge.tick(valid=True, hp=.9)
        self.assertEqual(self.bridge.outputs()["A"]["strength"], 7)

    def test_heartbeat_does_not_renew_stale_frame(self):
        self.start()
        self.bridge.ingest([FeedbackCommand("sustain_start", 7),
                            FeedbackCommand("injury_pulse", 10, 5)])
        self.now += .3
        self.bridge.tick()
        self.assertTrue(self.bridge.enabled)
        self.now += .31
        self.bridge.tick()
        self.assertFalse(self.bridge.enabled)
        self.assertEqual(self.bridge.reason, "stale")
        self.assert_zero()
        self.bridge.tick(valid=True, hp=1)
        self.assertFalse(self.bridge.enabled)

    def test_invalid_pause_and_close_clear_pulses_and_continuous_layers(self):
        for operation in ("invalid", "pause", "close"):
            self.start()
            self.bridge.ingest([FeedbackCommand("injury_pulse", 15, 5),
                                FeedbackCommand("sustain_start", 7)])
            if operation == "invalid":
                self.bridge.tick(valid=False)
            elif operation == "pause":
                self.bridge.stop()
            else:
                self.bridge.close()
            self.assertFalse(self.bridge.enabled)
            self.assert_zero()
            self.bridge = NativeMockFeedbackBridge(self.config, clock=self.clock)

    def test_death_clears_old_layers_and_accepts_only_death_pulse(self):
        self.start()
        self.bridge.ingest([FeedbackCommand("sustain_start", 7),
                            FeedbackCommand("heal_pulse", 8, 5)])
        self.bridge.tick(valid=True, hp=0, dead=True)
        self.assert_zero()
        self.bridge.ingest([FeedbackCommand("injury_pulse", 10, 1),
                            FeedbackCommand("death_pulse", 12, .3)])
        self.assertEqual(self.bridge.outputs()["A"]["strength"], 12)
        self.assertFalse(self.bridge.mixer.healing)
        self.assertFalse(self.bridge.mixer.limb_zero)
        self.now += .31
        self.bridge.tick(valid=True, hp=0, dead=True)
        self.assert_zero()

    def test_continuous_death_clears_on_revive_but_challenge_can_continue(self):
        self.start()
        self.bridge.tick(valid=True, hp=0, dead=True, death_active=True)
        self.assertGreater(self.bridge.outputs()["A"]["strength"], 0)
        self.bridge.tick(valid=True, hp=1, dead=False, death_active=False)
        self.assert_zero()
        self.bridge.tick(valid=True, hp=1, death_active=True)
        self.assertGreater(self.bridge.outputs()["A"]["strength"], 0)

    def test_repair_between_ticks_requires_explicit_restart(self):
        fake = FakeHardwareSender(self.config, self.clock)
        bridge = HardwareFeedbackBridge(self.config, hardware_enabled=True,
                                         sender=fake, clock=self.clock)
        self.assertEqual(fake.initializations, 1)
        self.start(bridge)
        bridge.ingest([FeedbackCommand("sustain_start", 7)])
        # A complete disconnect + re-pair can occur between two UI polls.
        fake.epoch += 1
        bridge.tick(valid=True, hp=1)
        self.assertFalse(bridge.enabled)
        self.assertEqual(bridge.reason, "connection_changed")
        self.assert_zero(bridge)
        self.assertTrue(bridge.set_enabled(True))
        bridge.close()
        self.assertTrue(fake.closed)

    def test_nan_command_cancels_existing_output(self):
        self.start()
        self.bridge.ingest([FeedbackCommand("sustain_start", 7)])
        self.bridge.ingest([FeedbackCommand("injury_pulse", float("nan"), 1)])
        self.assertFalse(self.bridge.enabled)
        self.assert_zero()

    def test_native_low_health_does_not_start_healing(self):
        self.start()
        self.bridge.tick(valid=True, hp=.3, low_health=True)
        self.assertTrue(self.bridge.mixer.low_health)
        self.assertFalse(self.bridge.mixer.healing)

    def test_confirmed_heal_sustain_overlaps_and_stops_on_death_or_pause(self):
        self.start()
        self.bridge.tick(valid=True, hp=.6, healing=True)
        self.bridge.ingest([FeedbackCommand("injury_pulse", 7, .2)])
        self.assertTrue(self.bridge.mixer.healing)
        self.assertEqual(self.bridge.outputs()["A"]["strength"], 12)
        self.now += .21
        self.bridge.tick(valid=True, hp=.7, healing=True)
        self.assertEqual(self.bridge.outputs()["A"]["strength"], 5)
        self.bridge.tick(valid=True, hp=0, dead=True, healing=True)
        self.assertFalse(self.bridge.mixer.healing)
        self.assert_zero()
        self.bridge.tick(valid=True, hp=.9, healing=True)
        self.assertTrue(self.bridge.mixer.healing)
        self.bridge.stop()
        self.assert_zero()
        self.assertFalse(self.bridge._healing)


class VitalsTests(unittest.TestCase):
    def state(self, hp, *, generation=1, valid=True):
        return HudState(hp_pct=hp, session="real-sample", generation=generation,
                        valid=valid, dead=hp == 0)

    def test_death_needs_positive_baseline_same_avatar(self):
        policy = NativeVitalsFeedbackController({})
        self.assertEqual(policy.update(self.state(0), 0), [])
        policy.update(self.state(100), .1)
        commands = policy.update(self.state(0), .2)
        self.assertEqual([c.kind for c in commands], ["death_pulse"])
        self.assertEqual(policy.update(self.state(0), .3), [])
        policy.update(self.state(100), .4)
        self.assertEqual(policy.update(self.state(0, generation=2), .5), [])

    def test_low_health_percent_setting_and_healing_not_duplicated(self):
        policy = NativeVitalsFeedbackController({"trigger": {"low_health_threshold_percent": 35}})
        self.assertEqual(policy.update(self.state(34), 0), [])
        self.assertTrue(policy.low_health)
        self.assertEqual(policy.update(self.state(80), .1), [])
        self.assertFalse(policy.low_health)
        self.assertEqual(policy.update(self.state(20), .2), [])

    def test_until_revive_and_until_reset_lifecycles(self):
        for mode in ("until_revive", "until_reset"):
            policy = NativeVitalsFeedbackController({"trigger": {"death_feedback_mode": mode}})
            policy.update(self.state(100), 0)
            self.assertEqual(policy.update(self.state(0), .1), [])
            self.assertTrue(policy.death_active)
            policy.update(self.state(None, valid=False), .2)
            self.assertFalse(policy.death_active)
            policy.update(self.state(100, generation=2), .3)
            self.assertEqual(policy.death_active, mode == "until_reset")
            policy.reset(preserve_challenge=True)
            self.assertEqual(policy.challenge_failed, mode == "until_reset")
            policy.reset_challenge()
            self.assertFalse(policy.death_active)
            self.assertFalse(policy.challenge_failed)

    def test_gap_cannot_create_delayed_death(self):
        policy = NativeVitalsFeedbackController({"trigger": {"max_frame_gap_sec": .6}})
        policy.update(self.state(100), 0)
        self.assertEqual(policy.update(self.state(0), 2), [])


class SenderExtensionTests(unittest.TestCase):
    def setUp(self):
        from src import dglab_sender
        from src.feedback_mixer import FeedbackMixer, MixedOutput
        self.sender = dglab_sender
        self.messages = []
        client = SimpleNamespace(
            is_paired=lambda: True,
            send_json=lambda message, **kwargs: self.messages.append(message) is None)
        self.mixer = FeedbackMixer({"sender": {"channel_mode": "both", "max_strength": 20,
                                              "max_strength_b": 11}})
        self.stack = ExitStack()
        self.stack.enter_context(patch.multiple(
            dglab_sender, _client=client, _mixer=self.mixer,
            _rendered_output=MixedOutput(), _rendered_output_b=MixedOutput(),
            _next_waveform_at=0.0, _next_waveform_at_b=0.0,
            _operation_generation=0, _pair_generation=1,
            _channel_generation={"A": 0, "B": 0}, _safety_timers={},
            _ui_strengths={"A": (None, None), "B": (None, None)}))
        self.stack.enter_context(patch.object(dglab_sender, "_schedule_safety_timer"))
        self.stack.enter_context(patch.object(dglab_sender.time, "monotonic", return_value=100.0))
        self.stack.enter_context(patch.object(dglab_sender.time, "sleep"))
        self.addCleanup(self.stack.close)

    def test_real_sender_api_honors_native_overrides_and_caps(self):
        self.assertTrue(self.sender.update_continuous(
            low_health=False, healing=False, hp=1, limb_zero=True,
            limb_zero_strength=8, limb_zero_strength_b=4, pair_token=1)["dispatched"])
        original = self.sender.ACTION_PROFILES["injury_pulse"].copy()
        self.assertTrue(self.sender.send_action(
            "injury_pulse", strength=7, strength_b=10, duration=.25,
            pair_token=1)["dispatched"])
        self.assertEqual(self.mixer.pulses["injury_pulse"][:2], (7.0, 100.25))
        self.assertEqual(self.sender._rendered_output.strength, 15)
        self.assertEqual(self.sender._rendered_output_b.strength, 11)
        self.assertEqual(self.sender.ACTION_PROFILES["injury_pulse"], original)

    def test_changed_pair_epoch_rejects_stale_commands_inside_sender(self):
        token = self.sender.pairing_token()
        self.sender._invalidate_client_actions(self.sender._client)
        self.assertNotEqual(self.sender.pairing_token(), token)
        self.assertFalse(self.sender.send_action(
            "injury_pulse", strength=10, duration=1, pair_token=token)["dispatched"])
        self.assertFalse(self.sender.update_continuous(
            low_health=True, healing=False, hp=.2, pair_token=token)["dispatched"])
        self.assertEqual(self.messages, [])

    def test_invalid_override_sends_nothing(self):
        self.assertFalse(self.sender.send_action(
            "injury_pulse", strength=float("nan"))["dispatched"])
        self.assertEqual(self.messages, [])

    def test_qr_callback_receives_url_without_opening_viewer(self):
        urls = []
        client = self.sender._DglabWSClient("ws://offline.invalid", qr_callback=urls.append)
        client._show_qrcode("ws://offline.invalid/pair")
        self.assertEqual(urls, ["ws://offline.invalid/pair"])


if __name__ == "__main__":
    unittest.main()

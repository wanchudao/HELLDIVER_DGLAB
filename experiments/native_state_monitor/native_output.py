"""Native feedback lifecycle shared by offline output and the DG-LAB sender.

Constructing a hardware bridge connects only when ``hardware_enabled=True``.
Output starts paused and needs a fresh native frame plus an explicit start.
"""
from __future__ import annotations

import math
from pathlib import Path
import sys
import threading
import time
from typing import Iterable

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.feedback_mixer import FeedbackMixer, FramePulse, action_profiles, bounded_number, validate_death_mode


_PULSES = {"injury_pulse": ("injury_pulse", "builtin.hp_drop"),
           "stim_pulse": ("heal_pulse", "builtin.stim"), "heal_pulse": ("heal_pulse", "builtin.heal"),
           "death_pulse": ("death_pulse", "builtin.death")}


class _MockSender:
    def __init__(self, config: dict, clock) -> None:
        self.clock = clock
        self.mixer = FeedbackMixer(config)
        self.profiles = action_profiles(config)

    def pairing_token(self):
        return 1

    def send_action(self, action, payload=None, *, strength=None, strength_b=None,
                    duration=None, pair_token=None, restart_waveform=True, playback_identity=None):
        profile = self.profiles[action]
        self.mixer.add_pulse(
            action, strength=profile["strength"] if strength is None else strength,
            strength_b=profile["strength_b"] if strength_b is None else strength_b,
            duration=profile["duration"] if duration is None else duration,
            waveform=profile["waveform"], now=self.clock(),
            damage_pct=(payload or {}).get("damage_pct", 1.0), playback_identity=playback_identity)
        return {"dispatched": True, "mode": "mock"}

    def update_continuous(self, *, limb_zero_strength=None,
                          limb_zero_strength_b=None, pair_token=None, frame_pulses=(), **values):
        if limb_zero_strength is not None:
            self.mixer.limb_zero_strength = limb_zero_strength
        if limb_zero_strength_b is not None:
            self.mixer.limb_zero_strength_b = limb_zero_strength_b
        now = self.clock()
        self.mixer.update_continuous(**values, now=now)
        self.mixer.add_frame_pulses(frame_pulses, now)
        return {"dispatched": True, "mode": "mock"}

    def stop_output(self):
        self.mixer.reset()

    def clear_rule_layers(self, identities, *, pair_token):
        self.mixer.clear_rule_layers(identities)
        return True

    def safe_stop(self):
        self.stop_output()

    def ui_output_snapshot(self):
        return {"connected": True,
                "strengths": {ch: value.strength
                              for ch, value in self.mixer.outputs(self.clock()).items()}}


class _FeedbackBridge:
    def __init__(self, config: dict, *, sender, clock=None,
                 hardware_enabled: bool = True, mode: str) -> None:
        # Validate the same settings used by the existing sender before use.
        FeedbackMixer(config)
        self._profiles = action_profiles(config)
        self._clock = clock or time.monotonic
        self._sender = sender
        self._hardware_enabled = hardware_enabled
        self._mode = mode
        self._playback_enabled = config.get("playback_priority", {}).get("enabled", False)
        self._lease = bounded_number(
            config.get("trigger", {}).get("max_frame_gap_sec", 1.0),
            "max_frame_gap_sec", .05, 5.0)
        self._lock = threading.RLock()
        self._enabled = False
        self._closed = False
        self._armed_pair = None
        self._last_frame = None
        self._valid = False
        self._dead = False
        self._hp = 1.0
        self._low_health = False
        self._low_health_strengths = None
        self._rule_layers = ()
        self._healing = False
        self._death_active = False
        self._sustain = False
        self._sustain_strength = bounded_number(
            config.get("sender", {}).get("limb_zero_strength", 6),
            "limb_zero_strength", 0, 100)
        self._sustain_strength_b = bounded_number(
            config.get("sender", {}).get("limb_zero_strength_b", self._sustain_strength),
            "limb_zero_strength_b", 0, 100)
        self.reason = "paused" if hardware_enabled else "hardware_not_enabled"
        self.last_error = ""

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def paired(self) -> bool:
        return bool(self._sender is not None
                    and self._sender.ui_output_snapshot().get("connected"))

    def _fresh(self, now: float) -> bool:
        return (self._valid and self._last_frame is not None
                and 0 <= now - self._last_frame < self._lease)

    def set_enabled(self, enabled: bool) -> bool:
        with self._lock:
            if not enabled:
                self.stop("paused")
                return False
            if self._closed or not self._hardware_enabled:
                self.reason = "closed" if self._closed else "hardware_not_enabled"
                return False
            token = self._sender.pairing_token()
            if token is None:
                self.reason = "not_paired"
                return False
            if not self._fresh(self._clock()):
                self.reason = "waiting_for_fresh_frame"
                return False
            # Starting never replays commands received while paused.
            self._sender.stop_output()
            self._armed_pair = token
            self._enabled = True
            self.reason = "running"
            self.last_error = ""
            return True

    def stop(self, reason: str = "paused") -> None:
        with self._lock:
            self._clear_output_state(reason)
            if self._sender is not None:
                self._sender.stop_output()

    def _clear_output_state(self, reason):
        self._enabled = False
        self._armed_pair = None
        self._sustain = False
        self._low_health = False
        self._low_health_strengths = None
        self._rule_layers = ()
        self._healing = False
        self._death_active = False
        self.reason = reason

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._clear_output_state("closed")
            self._closed = True
            if self._sender is not None:
                self._sender.safe_stop()

    def _check_output(self, now: float) -> bool:
        if not self._enabled:
            return False
        if self._sender.pairing_token() != self._armed_pair:
            self.stop("connection_changed")
            return False
        if not self._fresh(now):
            self.stop("stale")
            return False
        return True

    def _continuous(self, cancelled_rule_ids=(), frame_pulses=()) -> bool:
        overrides = ({"low_health_strengths": self._low_health_strengths}
                     if self._low_health_strengths is not None else {})
        if self._rule_layers:
            overrides["rule_layers"] = self._rule_layers
        if cancelled_rule_ids:
            overrides["cancelled_rule_ids"] = cancelled_rule_ids
        if frame_pulses:
            overrides["frame_pulses"] = frame_pulses
        result = self._sender.update_continuous(
            low_health=self._low_health and not self._dead,
            healing=self._healing and not self._dead,
            hp=self._hp, death_active=self._death_active,
            limb_zero=self._sustain and not self._dead,
            limb_zero_strength=self._sustain_strength,
            limb_zero_strength_b=self._sustain_strength_b,
            pair_token=self._armed_pair, **overrides)
        if not isinstance(result, dict) or result.get("dispatched") is not True:
            self.last_error = str(result.get("error", "continuous output rejected")
                                  if isinstance(result, dict) else "continuous output rejected")
            self.stop("sender_rejected")
            return False
        return True

    def clear_rule_layers(self, identities, now: float) -> None:
        with self._lock:
            remaining = tuple(layer for layer in self._rule_layers if layer.identity not in identities)
            if (not self._playback_enabled and remaining == self._rule_layers) or not self._check_output(now):
                return
            self._rule_layers = remaining
            try:
                if not self._sender.clear_rule_layers(identities, pair_token=self._armed_pair):
                    self.stop("sender_rejected")
            except Exception as exc:
                self.last_error = str(exc)
                self.stop("sender_error")

    def tick(self, now: float | None = None, *, valid: bool | None = None,
             dead: bool = False, hp: float | None = None,
             low_health: bool = False, death_active: bool = False, healing: bool = False,
             limb_zero: bool | None = None, low_health_strengths=None, rule_layers=(), cancelled_rule_ids=(),
             frame_commands=(), avatar_changed: bool = False) -> dict:
        """Only calls with ``valid=True`` renew the native frame lease."""
        with self._lock:
            now = self._clock() if now is None else now
            if not math.isfinite(now):
                self._valid = False
                self.stop("invalid_time")
                return self.status()
            if self._enabled and self._sender.pairing_token() != self._armed_pair:
                self.stop("connection_changed")
            if valid is not None:
                if valid is not True:
                    self._valid = False
                    if self._enabled:
                        self.stop("invalid")
                    return self.status()
                try:
                    hp_value = bounded_number(hp, "native hp", 0, 1)
                except ValueError as exc:
                    self._valid = False
                    self.last_error = str(exc)
                    self.stop("invalid")
                    return self.status()
                if self._enabled and self._last_frame is not None and not self._fresh(now):
                    self.stop("stale")
                if self._enabled and (avatar_changed or bool(dead) != self._dead):
                    # Clear the old life without re-arming a new pair or an expired session.
                    self._sender.stop_output()
                    self._sustain = False
                self._valid = True
                self._last_frame = now
                self._hp = hp_value
                self._dead = bool(dead)
                self._low_health = bool(low_health)
                self._low_health_strengths = low_health_strengths
                self._rule_layers = tuple(rule_layers)
                self._healing = bool(healing)
                self._death_active = bool(death_active)
                if limb_zero is not None:
                    self._sustain = bool(limb_zero)
            if not self._check_output(now):
                return self.status()
            if valid is True:
                try:
                    pulses, _ = self._collect_commands(frame_commands)
                    self._continuous(cancelled_rule_ids, pulses)
                except Exception as exc:
                    self.last_error = str(exc)
                    self.stop("sender_error")
            return self.status()

    def _collect_commands(self, commands):
        pulses = []
        sustain_changed = False
        for command in commands:
            kind = command.kind
            if kind == "sustain_stop":
                self._sustain = False
                sustain_changed = True
                continue
            if self._dead and kind != "death_pulse":
                continue
            strength = bounded_number(command.strength, "command strength", 0, 100)
            strength_b = getattr(command, "strength_b", None)
            if kind == "sustain_start":
                self._sustain = True
                self._sustain_strength = strength
                self._sustain_strength_b = bounded_number(strength if strength_b is None else strength_b,
                                                          "command strength B", 0, 100)
                sustain_changed = True
                continue
            if kind not in _PULSES:
                raise ValueError(f"unsupported native command: {kind}")
            action, identity = _PULSES[kind]
            if strength_b is None:
                strength_b = self._profiles[action]["strength_b"] if kind == "death_pulse" else strength
            pulses.append(FramePulse(action, identity, strength, bounded_number(strength_b, "command strength B", 0, 100),
                                     bounded_number(command.duration, "command duration", .01, 60),
                                     getattr(command, "restart", True)))
        return pulses, sustain_changed

    def ingest(self, commands: Iterable, now: float | None = None) -> list[dict]:
        with self._lock:
            now = self._clock() if now is None else now
            if not self._check_output(now):
                return []
            try:
                pulses, sustain_changed = self._collect_commands(commands)
                if sustain_changed and not self._continuous():
                    return []
                results = []
                for pulse in pulses:
                    options = {} if pulse.restart else {"restart_waveform": False}
                    if self._playback_enabled:
                        options["playback_identity"] = pulse.identity
                    result = self._sender.send_action(
                        pulse.action, strength=pulse.strength, strength_b=pulse.strength_b,
                        duration=pulse.duration, pair_token=self._armed_pair, **options)
                    results.append(result)
                    if not isinstance(result, dict) or result.get("dispatched") is not True:
                        self.last_error = str(result.get("error", "pulse rejected")
                                              if isinstance(result, dict) else "pulse rejected")
                        self.stop("sender_rejected")
                        break
                return results
            except Exception as exc:
                self.last_error = str(exc)
                self.stop("sender_error")
                return []

    def outputs(self, now: float | None = None) -> dict:
        if isinstance(self._sender, _MockSender):
            values = self._sender.mixer.outputs(self._clock() if now is None else now)
            result = {ch: {"strength": value.strength, "waveform": value.waveform} for ch, value in values.items()}
            selected = self._sender.mixer.playback_selected() if self._playback_enabled else {}
        else:
            snapshot = self._sender.ui_output_snapshot() if self._sender is not None else {}
            result = {ch: {"strength": snapshot.get("strengths", {}).get(ch), "waveform": None} for ch in ("A", "B")}
            selected = snapshot.get("playback", {})
        for channel, identity in selected.items():
            if identity and result[channel]["strength"]:
                result[channel]["rule_id"] = identity
        return result

    def status(self) -> dict:
        return {"mode": self._mode, "enabled": self._enabled, "paired": self.paired,
                "reason": self.reason, "last_error": self.last_error,
                "channels": self.outputs()}


class HardwareFeedbackBridge(_FeedbackBridge):
    def __init__(self, config: dict, *, hardware_enabled: bool = False,
                 sender=None, clock=None, qr_callback=None) -> None:
        if type(hardware_enabled) is not bool:
            raise ValueError("hardware_enabled must be boolean")
        # Validate before starting any connection thread.
        FeedbackMixer(config)
        if hardware_enabled:
            if sender is None:
                from src import dglab_sender as sender
            try:
                sender.init_sender(config, qr_callback=qr_callback)
            except BaseException:
                sender.safe_stop()
                raise
        else:
            sender = None
        super().__init__(config, sender=sender, clock=clock,
                         hardware_enabled=hardware_enabled, mode="dglab")


class NativeMockFeedbackBridge(_FeedbackBridge):
    def __init__(self, config: dict, *, clock=None) -> None:
        clock = clock or time.monotonic
        super().__init__(config, sender=_MockSender(config, clock), clock=clock, mode="mock")

    @property
    def mixer(self):
        return self._sender.mixer


class NativeVitalsFeedbackController:
    """Native HP drives low-health/death; the existing stim policy owns healing."""

    def __init__(self, config: dict, *, injury_enabled: bool = False) -> None:
        trigger = config.get("trigger", {})
        self.profiles = action_profiles(config)
        self.death_feedback_mode = validate_death_mode(trigger.get("death_feedback_mode", "pulse"))
        threshold = trigger.get("low_health_hp_threshold")
        if threshold is None:
            threshold = bounded_number(trigger.get("low_health_threshold_percent", 75),
                                       "low_health_threshold_percent", 0, 100) / 100
        self.threshold = bounded_number(threshold,
                                        "low_health_hp_threshold", 0, 1)
        self.death_threshold = bounded_number(trigger.get("death_hp_threshold", 0),
                                              "death_hp_threshold", 0, 1)
        self._lease = bounded_number(trigger.get("max_frame_gap_sec", 1.0),
                                     "max_frame_gap_sec", .05, 5.0)
        self.injury_enabled = bool(injury_enabled)
        self.reset()

    def reset(self, *, preserve_challenge: bool = False) -> None:
        marked = (preserve_challenge and self.death_feedback_mode == "until_reset"
                  and getattr(self, "death_marked", False))
        self.low_health = False
        self.death_active = False
        self.death_marked = marked
        self._avatar = None
        self._previous_hp = None
        self._last_time = None

    reset_challenge = reset

    @property
    def challenge_failed(self) -> bool:
        return self.death_feedback_mode == "until_reset" and self.death_marked

    def update(self, state, now: float) -> list:
        self.low_health = False
        self.death_active = False
        hp = getattr(state, "hp_pct", None)
        if (not state.valid or hp is None or isinstance(hp, bool)
                or not isinstance(hp, (int, float)) or not math.isfinite(hp)
                or not 0 <= hp <= 100 or not math.isfinite(now)):
            self._previous_hp = None
            self._last_time = None
            return []
        hp /= 100.0
        avatar = (state.session, state.generation)
        if (avatar != self._avatar or self._last_time is None
                or not 0 <= now - self._last_time < self._lease):
            self._previous_hp = None
        previous = self._previous_hp
        self._avatar = avatar
        self._previous_hp = hp
        self._last_time = now
        dead = bool(state.dead) or hp <= self.death_threshold
        commands = []
        if dead:
            if previous is not None and previous > self.death_threshold:
                if self.death_feedback_mode == "pulse":
                    try:
                        from .native_hud import FeedbackCommand
                    except ImportError:
                        from native_hud import FeedbackCommand
                    profile = self.profiles["death_pulse"]
                    commands.append(FeedbackCommand("death_pulse", profile["strength"],
                                                    profile["duration"], "native_hp_zero"))
                else:
                    self.death_marked = True
        else:
            if self.death_feedback_mode == "until_revive":
                self.death_marked = False
            self.low_health = hp < self.threshold
            if self.injury_enabled and previous is not None and hp < previous:
                try:
                    from .native_hud import FeedbackCommand
                except ImportError:
                    from native_hud import FeedbackCommand
                profile = self.profiles["injury_pulse"]
                strength = profile["strength"] * (previous - hp)
                commands.append(FeedbackCommand("injury_pulse", max(1, round(strength))
                                                if strength > 0 else 0,
                                                profile["duration"], "native_hp_drop"))
        self.death_active = self.death_marked and self.death_feedback_mode != "pulse"
        return commands

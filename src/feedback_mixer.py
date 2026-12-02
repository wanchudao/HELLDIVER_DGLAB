"""Feedback strength and waveform selection for A/B, independent of device IO.

持续层与短脉冲相加强度，波形按优先级选择，绝不永久累加强度。
所有层共用有效帧租约：采集卡住后，即使没有下一帧也能被 sender 清零。
"""

import math
import logging
import time
from dataclasses import dataclass
from src.playback_priority import PlaybackChannel, PlaybackLayer, validate_playback_priority
from src.waveforms import WAVEFORM_V3

DEATH_FEEDBACK_MODES = ("pulse", "until_revive", "until_reset")
PULSE_IDENTITIES = {"injury_pulse": "builtin.hp_drop", "heal_pulse": "builtin.heal",
                    "death_pulse": "builtin.death"}


def validate_death_mode(value):
    if not isinstance(value, str) or value not in DEATH_FEEDBACK_MODES:
        raise ValueError("死亡反馈模式必须为 pulse、until_revive 或 until_reset")
    return value


def selected_channels(sender: dict) -> tuple[str, ...]:
    mode = sender.get("channel_mode", "a")
    if mode not in ("a", "b", "both"):
        raise ValueError("channel_mode 必须为 a、b 或 both")
    return {"a": ("A",), "b": ("B",), "both": ("A", "B")}[mode]


def configured_waveform(sender, name, default):
    wave = sender.get(f"{name}_waveform", default)
    if not isinstance(wave, str) or wave not in WAVEFORM_V3:
        raise ValueError(f"{name}: 未知波形 {wave!r}")
    return wave


def action_profiles(config: dict) -> dict:
    """Mock/设备共享同一组强度、时长和波形映射。"""
    sender = config.get("sender", {})
    channels = selected_channels(sender)
    defaults = {
        "injury_pulse": (20, 2, "weak_pulse"),
        "death_pulse": (40, 5, "death_pulse"),
        "heal_pulse": (15, 2, "heal_pulse"),
        "low_health": (10, 3, "weak_pulse"),
    }
    return {
        name: {"channel": channels[0], "waveform": configured_waveform(sender, name, waveform),
               "strength": bounded_number(sender.get(f"{name}_strength", strength),
                                           f"{name}_strength", 0, 100),
               "strength_b": bounded_number(sender.get(f"{name}_strength_b",
                                                       sender.get(f"{name}_strength", strength)),
                                             f"{name}_strength_b", 0, 100),
               "duration": bounded_number(sender.get(f"{name}_duration", duration),
                                           f"{name}_duration", .01, 60)}
        for name, (strength, duration, waveform) in defaults.items()
    }


def bounded_number(value, name: str, minimum: float, maximum: float) -> float:
    """拒绝 NaN/Infinity 和越界配置，避免安全边界被非有限值绕过。"""
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite number")
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite number") from exc
    if not math.isfinite(result) or not minimum <= result <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return result


@dataclass(frozen=True)
class MixedOutput:
    strength: int = 0
    waveform: str = ""


@dataclass(frozen=True)
class RuleLayer:
    identity: str
    strength_a: float
    strength_b: float
    waveform_a: str
    waveform_b: str
    priority: float = 0
    until: float | None = None


@dataclass(frozen=True)
class FramePulse:
    action: str
    identity: str
    strength: float
    strength_b: float
    duration: float
    restart: bool


@dataclass(frozen=True)
class HpMixBreakdown:
    output: MixedOutput
    action: str
    limit: int
    enabled: bool
    low: float = 0
    drop: float = 0
    before_cap: float = 0
    mode: str = ""
    exclusive: str = ""


class FeedbackMixer:
    """Time-bound layers with per-channel caps and optional HP-specific mixing."""

    def __init__(self, config: dict):
        sender = config.get("sender", {})
        trigger = config.get("trigger", {})
        self.channels = selected_channels(sender)
        self.profiles = action_profiles(config)
        self.hp_mix = config.get("hp_mix")
        priority = config.get("playback_priority")
        self.playback_priority = validate_playback_priority(priority) if priority is not None else None
        self.max_strength = bounded_number(sender.get("max_strength", 100),
                                           "max_strength", 0, 100)
        self.low_strength = bounded_number(sender.get("low_health_strength", 10),
                                           "low_health_strength", 0, 100)
        self.healing_strength = bounded_number(sender.get("healing_sustain_strength", 5),
                                               "healing_sustain_strength", 0, 100)
        self.max_strength_b = bounded_number(sender.get("max_strength_b", self.max_strength),
                                             "max_strength_b", 0, 100)
        self.low_strength_b = bounded_number(sender.get("low_health_strength_b", self.low_strength),
                                             "low_health_strength_b", 0, 100)
        self.healing_strength_b = bounded_number(sender.get("healing_sustain_strength_b", self.healing_strength),
                                                 "healing_sustain_strength_b", 0, 100)
        self.limb_zero_strength = bounded_number(sender.get("limb_zero_strength", 6),
                                                 "limb_zero_strength", 0, 100)
        self.limb_zero_strength_b = bounded_number(
            sender.get("limb_zero_strength_b", self.limb_zero_strength),
            "limb_zero_strength_b", 0, 100)
        self.low_waveform = configured_waveform(sender, "low_health", "weak_pulse")
        self.healing_waveform = configured_waveform(sender, "healing_sustain", "heal_pulse")
        self.limb_zero_waveform = configured_waveform(sender, "limb_zero", "weak_pulse")
        self.lease_sec = bounded_number(trigger.get("max_frame_gap_sec", 1.0),
                                        "max_frame_gap_sec", 0.05, 5.0)
        self.reset()

    def reset(self):
        self.low_health = False
        self.low_health_strengths = None
        self.healing = False
        self.limb_zero = False
        self.death_active = False
        self.dead = False
        self.lease_deadline = 0.0
        self.pulses: dict[str, tuple[float, float, str, float]] = {}
        self.rule_layers: tuple[RuleLayer, ...] = ()
        self._reset_playback()

    @property
    def playback_enabled(self):
        return bool(self.playback_priority and self.playback_priority["enabled"])

    def _reset_playback(self):
        self._playback = ({channel: PlaybackChannel(self.playback_priority[channel]) for channel in self.channels}
                          if self.playback_enabled else {})
        self._playback_pulses = {}
        self._pulse_occurrence = 0

    def _expire(self, now: float):
        if now >= self.lease_deadline:
            self.reset()
            return
        self.pulses = {name: pulse for name, pulse in self.pulses.items()
                       if pulse[1] > now}
        self.rule_layers = tuple(layer for layer in self.rule_layers if layer.until is None or layer.until > now)
        if self.playback_enabled:
            self._playback_pulses = {key: entry for key, entry in self._playback_pulses.items()
                                     if entry[1][1] > now}

    def clear_rule_layers(self, identities):
        identities = frozenset(identities)
        self.rule_layers = tuple(layer for layer in self.rule_layers if layer.identity not in identities)
        for channel in self._playback.values():
            channel.cancel(identities)

    def update_continuous(self, *, low_health: bool, healing: bool, hp: float, now: float,
                          death_active: bool = False, limb_zero: bool = False, low_health_strengths=None,
                          rule_layers=(), cancelled_rule_ids=()):
        hp = bounded_number(hp, "hp", 0, 1)
        if low_health_strengths is not None:
            a, b = low_health_strengths
            low_health_strengths = (bounded_number(a, "low health strength A", 0, 100),
                                    bounded_number(b, "low health strength B", 0, 100))
        self._expire(now)
        layers = tuple(rule_layers)
        if self.playback_enabled:
            if self.dead != (hp == 0):
                self._reset_playback()
            present = {layer.identity for layer in layers}
            cancelled = set(cancelled_rule_ids) | {layer.identity for layer in self.rule_layers
                                                   if layer.until is not None and layer.identity not in present}
            if cancelled:
                self.clear_rule_layers(cancelled)
                layers = tuple(layer for layer in layers if layer.identity not in cancelled)
        self.lease_deadline = now + self.lease_sec
        self.low_health = bool(low_health) and hp > 0
        self.low_health_strengths = low_health_strengths
        self.healing = bool(healing) and hp > 0
        self.limb_zero = bool(limb_zero) and hp > 0
        self.death_active = bool(death_active)
        self.dead = hp == 0
        self.rule_layers = layers
        if hp > 0:
            self.pulses.pop("death_pulse", None)

    def add_pulse(self, action: str, *, strength: float, duration: float,
                  waveform: str, now: float, damage_pct: float = 1.0, strength_b=None,
                  playback_identity=None):
        strength = bounded_number(strength, "pulse strength", 0, 100)
        strength_b = bounded_number(strength if strength_b is None else strength_b,
                                    "pulse strength B", 0, 100)
        if waveform not in WAVEFORM_V3:
            raise ValueError(f"未知波形: {waveform}")
        duration = bounded_number(duration, "pulse duration", 0.01, 60)
        if action == "injury_pulse":
            damage_pct = bounded_number(damage_pct, "damage_pct", 0, 1)
            strength *= damage_pct
            strength_b *= damage_pct
            if strength > 0:
                strength = max(1.0, strength)  # 最小正伤害保留一个设备强度单位
            if strength_b > 0:
                strength_b = max(1.0, strength_b)
        self._expire(now)
        if action == "death_pulse":
            if self.playback_enabled:
                if not self.dead:
                    self.reset()
                    self.dead = True
                self.pulses.clear()
            else:
                death_rules = self.rule_layers if self.dead else ()
                self.reset()  # 死亡时不再叠加低血/治疗，也不遗留旧脉冲
                self.rule_layers = death_rules
        self.lease_deadline = now + self.lease_sec
        pulse = (strength, now + duration, waveform, strength_b)
        self.pulses[action] = pulse
        if self.playback_enabled:
            identity = playback_identity or PULSE_IDENTITIES.get(action)
            if identity is not None:
                self._pulse_occurrence += 1
                self._playback_pulses[identity] = (action, pulse, self._pulse_occurrence)

    def add_frame_pulses(self, pulses, now):
        for pulse in pulses:
            self.add_pulse(pulse.action, strength=pulse.strength, strength_b=pulse.strength_b,
                           duration=pulse.duration, waveform=self.profiles[pulse.action]["waveform"], now=now,
                           playback_identity=pulse.identity)

    def output(self, now: float) -> MixedOutput:
        """兼容旧单路调用方；新发送器与日志使用 outputs() 的两路快照。"""
        return self.outputs(now)[self.channels[0]]

    def _contributes(self, strength_a, strength_b):
        return (("A" in self.channels and self.max_strength > 0 and strength_a > 0)
                or ("B" in self.channels and self.max_strength_b > 0 and strength_b > 0))

    def outputs(self, now: float) -> dict[str, MixedOutput]:
        self._expire(now)
        if self.playback_enabled:
            return self._priority_outputs(now)
        if self.hp_mix is not None:
            return {ch: self._mix_hp_channel(ch).output for ch in ("A", "B")}
        dominant = self.dominant_action(now)
        waveform = (self.profiles["death_pulse"]["waveform"] if dominant == "death_continuous"
                    else self.pulses[dominant][2] if dominant else "")
        if not waveform and self.healing and self._contributes(self.healing_strength, self.healing_strength_b):
            waveform = self.healing_waveform
        if not waveform and self.low_health and self._contributes(self.low_strength, self.low_strength_b):
            waveform = self.low_waveform
        if not waveform and self.limb_zero and self._contributes(
                self.limb_zero_strength, self.limb_zero_strength_b):
            waveform = self.limb_zero_waveform
        result = {}
        for ch, low, heal, zero, limit, pulse_index in (
                ("A", self.low_strength, self.healing_strength,
                 self.limb_zero_strength, self.max_strength, 0),
                ("B", self.low_strength_b, self.healing_strength_b,
                 self.limb_zero_strength_b, self.max_strength_b, 3)):
            strength = (low if self.low_health else 0) + (heal if self.healing else 0)
            strength += zero if self.limb_zero else 0
            strength += sum(p[pulse_index] for p in self.pulses.values())
            if self.death_active:
                strength += self.profiles["death_pulse"]["strength" if ch == "A" else "strength_b"]
            added, rule_wave = self._rule_channel(ch)
            strength += added
            legacy_override = (self.profiles["death_pulse"]["strength" if ch == "A" else "strength_b"]
                               if dominant == "death_continuous" else self.pulses[dominant][pulse_index]
                               if dominant in ("death_pulse", "heal_pulse") else 0)
            selected_wave = rule_wave if rule_wave and not legacy_override else waveform
            # 先量化再限幅；不会把 25.7 的旧配置上限四舍五入到 26。
            strength = min(int(limit), int(round(strength))) if ch in self.channels else 0
            result[ch] = MixedOutput(strength, selected_wave) if strength > 0 else MixedOutput()
        return result

    def playback_selected(self) -> dict[str, str]:
        """Winning rule per channel from the last evaluated output snapshot."""
        if not self.playback_enabled:
            return {}
        return {channel: self._playback[channel].selected if channel in self._playback else ""
                for channel in ("A", "B")}

    def _priority_outputs(self, now):
        result = {"A": MixedOutput(), "B": MixedOutput()}
        for channel, state in self._playback.items():
            first = channel == "A"
            limit = int(self.max_strength if first else self.max_strength_b)
            if not limit:
                continue
            strength, wave = state.mix(self._priority_layers(channel), now)
            strength = min(limit, round(strength))
            if strength:
                result[channel] = MixedOutput(strength, wave)
        return result

    def _priority_layers(self, channel):
        first = channel == "A"
        strength_key = "strength" if first else "strength_b"
        hp_mix = self.hp_mix[channel] if self.hp_mix else {}
        if not self.dead:
            if self.low_health:
                low = self.low_health_strengths or (self.low_strength, self.low_strength_b)
                yield PlaybackLayer("builtin.hp_low", low[0 if first else 1],
                                    hp_mix.get("low_wave", self.low_waveform))
            if self.healing:
                yield PlaybackLayer("builtin.healing_tail", self.healing_strength if first else self.healing_strength_b,
                                    self.healing_waveform)
            if self.limb_zero:
                yield PlaybackLayer("builtin.limb", self.limb_zero_strength if first else self.limb_zero_strength_b,
                                    self.limb_zero_waveform)
        if self.death_active:
            death = self.profiles["death_pulse"]
            yield PlaybackLayer("builtin.death", death[strength_key], death["waveform"])
        for identity, (action, pulse, occurrence) in self._playback_pulses.items():
            if self.dead and action != "death_pulse":
                continue
            wave = hp_mix.get("drop_wave", pulse[2]) if action == "injury_pulse" else pulse[2]
            yield PlaybackLayer(identity, pulse[0 if first else 3], wave, until=pulse[1], occurrence=occurrence)
        for layer in self.rule_layers:
            yield PlaybackLayer(layer.identity, layer.strength_a if first else layer.strength_b,
                                layer.waveform_a if first else layer.waveform_b, until=layer.until)

    def _rule_channel(self, channel):
        first = channel == "A"
        strength = 0.0
        waveform = ""
        priority = -math.inf
        for layer in self.rule_layers:
            value = layer.strength_a if first else layer.strength_b
            if value <= 0:
                continue
            strength += value
            if layer.priority > priority:
                waveform = layer.waveform_a if first else layer.waveform_b
                priority = layer.priority
        return strength, waveform

    def _mix_hp_channel(self, channel: str) -> HpMixBreakdown:
        first = channel == "A"
        limit = int(self.max_strength if first else self.max_strength_b)
        if channel not in self.channels or limit == 0:
            return HpMixBreakdown(MixedOutput(), "", limit, channel in self.channels)
        mix = self.hp_mix[channel]
        index = 0 if first else 3
        low_a, low_b = self.low_health_strengths or (self.low_strength, self.low_strength_b)
        low = low_a if first else low_b
        drop = self.pulses.get("injury_pulse")
        candidates = []
        if self.low_health and low > 0:
            candidates.append(("low", low, mix["low_priority"], mix["low_wave"]))
        if drop is not None and drop[index] > 0:
            candidates.append(("drop", drop[index], mix["drop_priority"], mix["drop_wave"]))

        def priority(item):
            return item[2], item[0] == "drop"

        exclusive = [item for item in candidates if mix["exclusive"] in ("both", item[0])]
        exclusive_source = ""
        if exclusive:
            candidates = [max(exclusive, key=priority)]
            exclusive_source = candidates[0][0]
        hp_strength, hp_wave, hp_action = 0, "", ""
        if candidates:
            strongest = max(candidates, key=lambda item: (item[1], *priority(item)))
            highest = max(candidates, key=priority)
            if mix["strength"] == "sum":
                hp_strength = sum(item[1] for item in candidates)
            else:
                hp_strength = (strongest if mix["strength"] == "max" else highest)[1]
            winner = strongest if mix["waveform"] == "max" else highest
            hp_action = "injury_pulse" if winner[0] == "drop" else "low_health"
            hp_wave = winner[3]

        # Existing layers keep their additive strengths and established waveform priority.
        healing = (self.healing_strength if first else self.healing_strength_b) if self.healing else 0
        limb = (self.limb_zero_strength if first else self.limb_zero_strength_b) if self.limb_zero else 0
        death = self.profiles["death_pulse"]
        death_strength = death["strength" if first else "strength_b"] if self.death_active else 0
        actions = [
            ("death_continuous", death_strength, death["waveform"]),
            *((action, pulse[index], pulse[2]) for action in ("death_pulse", "heal_pulse")
              if (pulse := self.pulses.get(action)) is not None),
        ]
        rule_strength, rule_wave = self._rule_channel(channel)
        before_cap = hp_strength + healing + limb + rule_strength + sum(value for _, value, _ in actions)
        wave_choices = actions + [
            ("custom_rule", rule_strength, rule_wave),
            ("injury_pulse", hp_strength if hp_action == "injury_pulse" else 0, hp_wave),
            ("healing_sustain", healing, self.healing_waveform),
            ("low_health", hp_strength if hp_action == "low_health" else 0, hp_wave),
            ("limb_zero", limb, self.limb_zero_waveform),
        ]
        strength = min(limit, round(before_cap))
        action, waveform = next(((name, wave) for name, value, wave in wave_choices if value > 0), ("", ""))
        output = MixedOutput(strength, waveform) if strength > 0 else MixedOutput()
        return HpMixBreakdown(output, action if strength > 0 else "", limit, True,
                              low if self.low_health else 0, drop[index] if drop is not None else 0,
                              before_cap, mix["strength"], exclusive_source)

    def hp_breakdown(self, now: float) -> dict[str, HpMixBreakdown]:
        self._expire(now)
        return {} if self.hp_mix is None else {channel: self._mix_hp_channel(channel) for channel in ("A", "B")}

    def restart_channels(self, action: str, now: float, *, playback_identity=None) -> tuple[str, ...]:
        self._expire(now)
        if self.playback_enabled:
            outputs = self._priority_outputs(now)
            identity = playback_identity or PULSE_IDENTITIES.get(action)
            return tuple(channel for channel, selected in self.playback_selected().items()
                         if selected == identity and outputs[channel].strength)
        if self.hp_mix is None:
            if action != self.dominant_action(now):
                return ()
            if action in ("death_pulse", "death_continuous", "heal_pulse"):
                return self.channels
            return tuple(ch for ch in self.channels if not self._rule_channel(ch)[0])
        return tuple(ch for ch in self.channels if self._mix_hp_channel(ch).action == action)

    def dominant_action(self, now: float) -> str:
        self._expire(now)
        death = self.profiles["death_pulse"]
        if self.death_active and self._contributes(death["strength"], death["strength_b"]):
            return "death_continuous"
        return next((name for name in ("death_pulse", "heal_pulse", "injury_pulse")
                     if name in self.pulses and self._contributes(self.pulses[name][0], self.pulses[name][3])), "")


class MockFeedbackSender:
    """使用真实合成逻辑，但没有线程、socket或设备协议输出。"""

    def __init__(self, config: dict, clock=None):
        self.clock = clock or time.monotonic
        self.mixer = FeedbackMixer(config)
        self.profiles = action_profiles(config)
        self._last_output = MixedOutput()

    def _result(self, action="none"):
        outputs = self.mixer.outputs(self.clock())
        output = outputs[self.mixer.channels[0]]
        if action != "none" or outputs != self._last_output:
            logging.getLogger(__name__).info(
                "[MOCK SEND] action=%s channels=%s", action, outputs)
        self._last_output = outputs
        return {"dispatched": True, "mode": "mock", "action": action,
                "strength": output.strength, "waveform": output.waveform,
                "channels": {ch: vars(value) for ch, value in outputs.items()}}

    def update_continuous(self, **kwargs):
        self.mixer.update_continuous(**kwargs, now=self.clock())
        return self._result()

    def send_action(self, action, payload=None):
        profile = self.profiles[action]
        self.mixer.add_pulse(action, strength=profile["strength"], duration=profile["duration"],
                             strength_b=profile["strength_b"],
                             waveform=profile["waveform"], now=self.clock(),
                             damage_pct=(payload or {}).get("damage_pct", 1.0))
        return self._result(action)

    def stop_output(self):
        self.mixer.reset()
        self._result()

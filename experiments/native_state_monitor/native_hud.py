"""Native status HUD and limb feedback policy (offline/read-only).

Reads the existing Chef JSONL via ``monitor.Monitor``.  It never reads game
memory, injects, or writes game files.  The Tk overlay is optional and only
paints the data this process reads from the log.

Display modes:
  standard  - HP/stamina/chest + four limbs, readable
  compact   - one line
  streamer  - tiny always-visible, borderless, click-through overlay

Mock feedback runs the existing FeedbackMixer on those observations.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Iterable, Sequence

try:
    from monitor import Monitor, Observation, format_weapon, parse_observation
    from zone_label_probe import decode_zone
    from limb_estimate import LimbEstimator, PARTS as ESTIMATE_PARTS
except ImportError:  # pragma: no cover - package-style import
    from .monitor import Monitor, Observation, format_weapon, parse_observation  # type: ignore
    from .zone_label_probe import decode_zone  # type: ignore
    from .limb_estimate import LimbEstimator, PARTS as ESTIMATE_PARTS  # type: ignore

BODY_PARTS = ("chest", "arm_left", "arm_right", "leg_left", "leg_right")
ZONE_INDEX = {"chest": 1, "arm_left": 2, "arm_right": 3,
              "leg_left": 4, "leg_right": 5}
RIGHT_LEG_PROVISIONAL = True


@dataclass(frozen=True)
class HudState:
    hp_pct: float | None = None
    stamina_pct: float | None = None
    levels: tuple[int, int, int, int, int] | None = None
    raw: int | None = None
    stim_current: int | None = None
    stim_capacity: int | None = None
    valid: bool = False
    reason: str | None = None
    session: str | None = None
    generation: int | None = None
    seq: int | None = None
    now: float | None = None
    hp_raw: int | float | None = None
    dead: bool | None = None
    limb_est: tuple | None = None
    limb_est_reason: str | None = None
    weapon: dict | None = None
    icon_count: int | None = None
    icon_parts: tuple[str, ...] | None = None
    icon_observation: dict | None = None
    posture: dict | None = None
    weapon_objects: list | None = None
    weapon_probe: dict | None = None
    hp_value: float | None = None
    hp_max: float | None = None
    # Read-only evidence. Existing rules and the estimator still receive only
    # the legacy levels, never projected 0..15 values or guessed red icons.
    zone_wide: str | None = None
    flag_word: int | None = None
    # This is independent of 'weapon', which always describes the current hand.
    ultimatum_empty_retained: bool = False

    @property
    def retained_weapon_text(self) -> str:
        return "最后通牒  空膛（上次确认）" if self.ultimatum_empty_retained else ""

    @property
    def display_levels(self) -> tuple[int, int, int, int, int] | None:
        if self.zone_wide is None:
            return self.levels
        # Low nibble is the head. As in the narrow layout, show groups 1..5.
        chest, la, ra, ll, rl = self.zone_wide[-2:-7:-1]
        return int(chest, 16), int(la, 16), int(ra, 16), int(ll, 16), int(rl, 16)

    @property
    def leg_flags(self) -> int | None:
        """Candidate pair in the local avatar's first flag word, LSB = 0."""
        levels = self.display_levels
        if not self.valid or self.dead or levels is None or self.flag_word is None:
            return None
        # These two observed layouts move the pair and a nearby common bit
        # together. Reject a conflicting layout instead of keying on build ID.
        wide = self.zone_wide is not None
        anchor = (self.flag_word >> 50) & 3
        if anchor not in (0, 2 if wide else 1):
            return None
        mask = (self.flag_word >> (47 if wide else 46)) & 3
        # Zero by itself never asserts an injury. Reject inconsistent signals
        # without guessing the left/right order from a double-leg sample.
        if mask.bit_count() > levels[-2:].count(0):
            return None
        return mask

    @property
    def leg_signal_text(self) -> str:
        if not self.valid or self.dead or self.display_levels is None:
            return ""
        if self.flag_word is None and self.zone_wide is None:
            return ""
        label = {0: "未亮", 1: "单腿", 2: "单腿", 3: "双腿"}.get(self.leg_flags, "未确认")
        return f"断腿信号  {label}"

    @property
    def worst_level(self) -> int | None:
        if self.levels is None:
            return None
        return min(self.levels)


class HudModel:
    """Hold the last zone levels across 10 Hz records without zone samples."""

    def __init__(self, *, assume_booster: bool = False) -> None:
        self._session: str | None = None
        self._generation: int | None = None
        self._levels: tuple[int, int, int, int, int] | None = None
        self._raw: int | None = None
        self._stim_capacity: int | None = None
        self._stim_probe_done = False
        self._assume_booster = assume_booster
        self._dead: bool | None = None
        self._stream_status = "waiting"
        self._estimator = LimbEstimator()
        self._head_tier: int | None = None
        self._ultimatum_empty = False

    def _unknown(self, reason: str | None, *, seq: int | None = None,
                 now: float | None = None, hp_raw: int | float | None = None) -> HudState:
        self._levels = None
        self._raw = None
        self._dead = None
        self._ultimatum_empty = False
        return HudState(valid=False, reason=reason, session=self._session,
                        generation=self._generation, seq=seq, now=now, hp_raw=hp_raw)

    def poll(self, monitor: Monitor) -> Iterable[HudState]:
        """Consume every accepted line once, including sparse zone samples."""
        resets = monitor.reader.resets
        status = monitor.poll()
        if monitor.reader.resets != resets:
            self._session = None
            self._generation = None
            self._stream_status = "waiting"
            yield self._unknown("log_reset")
        for observation in monitor.take_new():
            yield self.update(observation)
        if status.state in ("waiting", "stale") and status.state != self._stream_status:
            yield self._unknown(status.state)
        self._stream_status = status.state

    def update(self, observation: Observation) -> HudState:
        if (self._session != observation.session
                or self._generation != observation.generation):
            self._session = observation.session
            self._generation = observation.generation
            self._levels = None
            self._raw = None
            self._stim_capacity = None
            self._stim_probe_done = False
            self._estimator.reset("new_avatar")
            self._head_tier = None
            self._dead = None

        if not observation.valid:
            return self._unknown(observation.reason, seq=observation.seq,
                                 now=observation.t, hp_raw=observation.hp_raw)

        dead = observation.hp == 0
        if self._dead != dead:
            self._levels = None
            self._raw = None
            # A session/avatar change also resets _dead to None.
            self._ultimatum_empty = False
        self._dead = dead

        # An absent weapon, a different weapon or an intermediate reading is
        # not a confirmed recovery. Never cache the hand binding or reserve.
        weapon = observation.weapon or {}
        confirmed_empty = False
        if not dead and weapon.get("type") == "ultimatum":
            chamber = weapon.get("chamber_state")
            if (chamber == "empty" and weapon.get("rounds") == 0
                    and weapon.get("chamber_empty") is not False):
                self._ultimatum_empty = confirmed_empty = True
            elif (chamber == "ready" and weapon.get("rounds") == 1
                  and weapon.get("chamber_empty") is not True):
                self._ultimatum_empty = False

        if observation.zone_raw is not None:
            try:
                six = decode_zone(observation.zone_raw)
            except (TypeError, ValueError):
                self._levels = None
                self._raw = None
            else:
                self._levels = (six[1], six[2], six[3], six[4], six[5])
                self._raw = observation.zone_raw
                self._head_tier = six[0]
        elif observation.zone_reason is not None or observation.zone_wide is not None:
            self._levels = None
            self._raw = None
            self._head_tier = None

        hp_pct = None
        if observation.hp is not None and observation.max_hp:
            hp_pct = max(0.0, min(100.0, 100.0 * observation.hp / observation.max_hp))
        stamina_pct = None
        if observation.stamina is not None:
            stamina_pct = max(0.0, min(100.0, 100.0 * observation.stamina))

        stim_current = observation.num_stims
        if not self._stim_probe_done and stim_current is not None:
            # First valid count after a new avatar: with Hellpod Space
            # Optimization this is the capacity (4 or 6).  Without it the
            # first count is 2 (capacity 4).  A bare 4 is ambiguous unless
            # the operator asserts the booster is active.
            self._stim_probe_done = True
            if stim_current == 6:
                self._stim_capacity = 6
            elif stim_current == 2:
                self._stim_capacity = 4
            elif stim_current == 4:
                # Default heuristic: a 4-stim spawn is normal armor + Hellpod.
                # If the player later carries more than 4, the capacity is
                # corrected to 6 for this avatar below.
                self._stim_capacity = 4

        if (self._stim_capacity is not None and stim_current is not None
                and stim_current > self._stim_capacity):
            if stim_current > 4:
                self._stim_capacity = 6

        estimate = self._estimator.update(
            session=self._session, generation=self._generation,
            hp=observation.hp, max_hp=observation.max_hp,
            levels=self._levels, head_tier=self._head_tier, dead=dead)

        return HudState(hp_pct=hp_pct, stamina_pct=stamina_pct,
                        levels=self._levels, raw=self._raw,
                        zone_wide=observation.zone_wide if not dead else None,
                        flag_word=(int(observation.flags[0], 16) if not dead
                                   and observation.flags and observation.flags[0] else None),
                        stim_current=stim_current,
                        stim_capacity=self._stim_capacity, valid=True,
                        reason=None, session=self._session,
                        generation=self._generation, seq=observation.seq,
                        now=observation.t, hp_raw=observation.hp_raw, dead=dead,
                        hp_value=observation.hp, hp_max=observation.max_hp, weapon=observation.weapon,
                        ultimatum_empty_retained=self._ultimatum_empty and not confirmed_empty,
                        posture=observation.posture,
                        weapon_objects=observation.weapon_objects,
                        weapon_probe=observation.weapon_probe,
                        limb_est=((estimate.parts if self._levels is not None and not dead
                                   else None)),
                        limb_est_reason=(None if self._levels is not None and not dead
                                         else ("dead" if dead else "no_zone_data")))


@dataclass(frozen=True)
class LimbFeedbackConfig:
    minor_3_to_2_strength: int = 8
    minor_3_to_2_duration: float = 0.6
    minor_2_to_1_strength: int = 12
    minor_2_to_1_duration: float = 0.8
    severe_1_to_0_strength: int = 28
    severe_1_to_0_duration: float = 2.0
    sustain_mode: str = "until_heal"  # until_heal | capped | off
    sustain_max_seconds: float = 8.0
    sustain_strength: int = 6

    def __post_init__(self) -> None:
        if self.sustain_mode not in ("until_heal", "capped", "off"):
            raise ValueError("sustain_mode must be until_heal, capped, or off")
        if not math.isfinite(self.sustain_max_seconds) or self.sustain_max_seconds <= 0:
            raise ValueError("sustain_max_seconds must be > 0")
        for name in ("minor_3_to_2_strength", "minor_2_to_1_strength",
                     "severe_1_to_0_strength", "sustain_strength"):
            value = getattr(self, name)
            if not isinstance(value, int) or not 0 <= value <= 100:
                raise ValueError(f"{name} must be 0..100")
        for name in ("minor_3_to_2_duration", "minor_2_to_1_duration",
                     "severe_1_to_0_duration"):
            value = getattr(self, name)
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be > 0")


@dataclass(frozen=True)
class FeedbackCommand:
    kind: str          # injury_pulse | sustain_start | sustain_stop
    strength: float = 0
    duration: float = 0.0
    reason: str = ""
    limb: str | None = None
    strength_b: float | None = None
    restart: bool = True


class LimbFeedbackController:
    """Convert limb tiers to one merged pulse + optional zero-tier sustain.

    A pulse is emitted only for a tier drop, never for unchanged/recovered
    levels.  Several limbs dropping on one update merge to the highest
    severity.  The sustain layer is one layer, not per limb.
    """

    def __init__(self, config: LimbFeedbackConfig | None = None) -> None:
        self.config = config or LimbFeedbackConfig()
        self._prev: tuple[int, ...] | None = None
        self._sustain = False
        self._sustain_started: float | None = None
        self._sustain_blocked = False

    def reset(self) -> None:
        self._prev = None
        self._sustain = False
        self._sustain_started = None
        self._sustain_blocked = False

    @property
    def sustain_active(self) -> bool:
        return self._sustain

    @staticmethod
    def _severity(old: int, new: int) -> str | None:
        if new >= old:
            return None
        if new == 0:
            return "severe"
        if new == 1:
            return "minor2"
        if new == 2:
            return "minor1"
        return "minor2"

    def _start_sustain(self, now: float, out: list[FeedbackCommand]) -> None:
        if self.config.sustain_mode == "off" or self._sustain:
            return
        self._sustain = True
        self._sustain_started = now
        out.append(FeedbackCommand("sustain_start",
                                   strength=self.config.sustain_strength,
                                   reason="zero_tier", limb=None))

    def _stop_sustain(self, reason: str, out: list[FeedbackCommand]) -> None:
        if not self._sustain:
            return
        self._sustain = False
        self._sustain_started = None
        out.append(FeedbackCommand("sustain_stop", reason=reason))

    def update(self, levels: Sequence[int] | None, now: float,
               valid: bool = True, allow_zero: bool = True) -> list[FeedbackCommand]:
        if not math.isfinite(now):
            now = time.monotonic()
        out: list[FeedbackCommand] = []
        if not valid or levels is None:
            self._stop_sustain("invalid_or_missing", out)
            self._prev = None
            self._sustain_blocked = False
            return out

        if len(levels) == 4:
            current = (3,) + tuple(int(v) for v in levels)
        elif len(levels) == 5:
            current = tuple(int(v) for v in levels)
        else:
            self._stop_sustain("invalid_length", out)
            self._prev = None
            return out
        if any(v < 0 or v > 3 for v in current):
            self._stop_sustain("invalid_level", out)
            self._prev = None
            return out

        if self._prev is not None:
            severity = None
            selected_limb = None
            for i, part in enumerate(BODY_PARTS):
                candidate = self._severity(self._prev[i], current[i])
                if candidate == "severe":
                    severity, selected_limb = "severe", part
                elif candidate in ("minor1", "minor2") and severity not in ("severe",):
                    if severity is None or candidate == "minor2":
                        severity, selected_limb = candidate, part
            if severity == "minor1":
                out.append(FeedbackCommand(
                    "injury_pulse", self.config.minor_3_to_2_strength,
                    self.config.minor_3_to_2_duration,
                    "body_tier_3_to_2", selected_limb))
            elif severity == "minor2":
                out.append(FeedbackCommand(
                    "injury_pulse", self.config.minor_2_to_1_strength,
                    self.config.minor_2_to_1_duration,
                    "body_tier_2_to_1", selected_limb))
            elif severity == "severe":
                out.append(FeedbackCommand(
                    "injury_pulse", self.config.severe_1_to_0_strength,
                    self.config.severe_1_to_0_duration,
                    "body_tier_1_to_0", selected_limb))

        any_zero = any(v == 0 for v in current)
        if not any_zero or not allow_zero:
            if not any_zero:
                self._sustain_blocked = False
            self._stop_sustain("healed_or_above_zero" if not any_zero
                               else "zero_not_estimated_broken", out)
        elif not self._sustain and not self._sustain_blocked:
            self._start_sustain(now, out)

        if self._sustain and self.config.sustain_mode == "capped" \
                and self._sustain_started is not None \
                and now - self._sustain_started >= self.config.sustain_max_seconds:
            self._stop_sustain("sustain_cap", out)
            self._sustain_blocked = True

        self._prev = current
        return out


@dataclass(frozen=True)
class StimFeedbackConfig:
    # Index = stims remaining after the use. 4/4 and 6/6 are unused (0).
    strength_4: tuple[int, int, int, int, int] = (0, 8, 15, 25, 34)
    strength_6: tuple[int, int, int, int, int, int, int] = (0, 6, 12, 18, 24, 30, 34)
    hp_heal_strength: int = 15
    hp_heal_duration: float = 2.0
    hp_jump_min_pct: float = 1.0
    stamina_jump_min_pct: float = 12.0
    revive_suppress_seconds: float = 1.5
    self_stim_window_seconds: float = 0.5

    def __post_init__(self) -> None:
        if len(self.strength_4) != 5 or len(self.strength_6) != 7:
            raise ValueError("stim strength tables must be 4+1 and 6+1 entries")
        for table in (self.strength_4, self.strength_6):
            if any(not isinstance(v, int) or not 0 <= v <= 100 for v in table):
                raise ValueError("stim strengths must be 0..100")
        if not 0 <= self.hp_heal_strength <= 100:
            raise ValueError("hp_heal_strength must be 0..100")
        if self.hp_jump_min_pct < 0 or self.stamina_jump_min_pct < 0:
            raise ValueError("jump thresholds must be >= 0")
        if self.revive_suppress_seconds < 0:
            raise ValueError("revive_suppress_seconds must be >= 0")
        if self.self_stim_window_seconds <= 0:
            raise ValueError("self_stim_window_seconds must be > 0")


class StimFeedbackController:
    """Four-way stim policy: self / give / receive / revive.

    Priority: revive suppression > stim event > HP heal event.  A stim-use
    event suppresses the HP-heal path in the same short window.
    """

    def __init__(self, config: StimFeedbackConfig | None = None) -> None:
        self.config = config or StimFeedbackConfig()
        self._generation: int | None = None
        self._prev_count: int | None = None
        self._prev_hp: float | None = None
        self._prev_stamina: float | None = None
        self._suppress_until = 0.0
        self._heal_suppressed_until = 0.0
        self._pending_stim: dict[str, float | int | None] | None = None
        self.self_stim_detected = False
        self.heal_detected = False

    def reset(self) -> None:
        self._generation = None
        self._prev_count = None
        self._prev_hp = None
        self._prev_stamina = None
        self._suppress_until = 0.0
        self._heal_suppressed_until = 0.0
        self._pending_stim = None
        self.self_stim_detected = False
        self.heal_detected = False

    def _strength(self, capacity: int | None, remaining: int) -> int | None:
        # Tables are ordered by used count: 4/4, 3/4, ..., 0/4.
        if capacity == 4 and 0 <= remaining <= 4:
            return self.config.strength_4[4 - remaining]
        if capacity == 6 and 0 <= remaining <= 6:
            return self.config.strength_6[6 - remaining]
        return None

    @staticmethod
    def _rose(current: float | None, previous: float | None, minimum: float) -> bool:
        return (current is not None and previous is not None and current > previous
                and current - previous >= minimum)

    def update(self, state: HudState, now: float) -> list[FeedbackCommand]:
        self.self_stim_detected = False
        self.heal_detected = False
        if state.dead:
            self.reset()
            return []
        if not state.valid:
            self._prev_count = None
            self._prev_hp = None
            self._prev_stamina = None
            self._pending_stim = None
            return []

        if state.generation != self._generation:
            # Start the grace period on the first live measurement. An unknown
            # interval between death and recovery can be longer than the grace.
            self._generation = state.generation
            self._suppress_until = now + self.config.revive_suppress_seconds
            self._heal_suppressed_until = self._suppress_until
            self._prev_count = None

        if self._prev_count is None or state.stim_current is None or now < self._suppress_until:
            # Follow the current readings without arming a delayed pulse.
            if (self._prev_count is not None and state.stim_current is not None
                    and state.stim_current < self._prev_count):
                self._heal_suppressed_until = max(
                    self._heal_suppressed_until, now + self.config.self_stim_window_seconds)
            self._prev_count = state.stim_current
            self._prev_hp = state.hp_pct
            self._prev_stamina = state.stamina_pct
            self._pending_stim = None
            return []

        count = state.stim_current
        drop = self._prev_count - count
        hp_rose = self._rose(state.hp_pct, self._prev_hp, self.config.hp_jump_min_pct)
        out: list[FeedbackCommand] = []

        # A stim use is observable one frame before its HP/stamina jump.  Hold
        # the drop for a short window instead of calling it "give" immediately.
        if self._pending_stim is not None:
            pending = self._pending_stim
            # After an unreadable sample, this vital can no longer confirm the pending use.
            if state.hp_pct is None:
                pending["hp"] = None
            if state.stamina_pct is None:
                pending["sta"] = None
            hp_rose_since_drop = self._rose(state.hp_pct, pending["hp"], self.config.hp_jump_min_pct)
            stamina_rose_since_drop = self._rose(
                state.stamina_pct, pending["sta"], self.config.stamina_jump_min_pct)
            if now > float(pending["at"]) + self.config.self_stim_window_seconds:
                self._pending_stim = None
            elif hp_rose_since_drop or stamina_rose_since_drop:
                self.self_stim_detected = True
                self.heal_detected = hp_rose_since_drop
                strength = self._strength(
                    int(pending["capacity"]) if pending["capacity"] is not None else None,
                    int(pending["remaining"]))
                if strength is not None and strength > 0:
                    out.append(FeedbackCommand(
                        "stim_pulse", strength=strength, duration=0.8,
                        reason="self_stim", limb=None))
                self._heal_suppressed_until = max(
                    self._heal_suppressed_until, now + 0.5)
                self._pending_stim = None

        if drop > 0:
            self._heal_suppressed_until = now + self.config.self_stim_window_seconds
            self._pending_stim = {
                "at": now,
                "hp": self._prev_hp if state.hp_pct is not None else None,
                "sta": self._prev_stamina if state.stamina_pct is not None else None,
                "remaining": count,
                "capacity": state.stim_capacity,
            }
            stamina_rose = self._rose(state.stamina_pct, self._prev_stamina, self.config.stamina_jump_min_pct)
            if hp_rose or stamina_rose:
                self.self_stim_detected = True
                self.heal_detected = self.heal_detected or hp_rose
                strength = self._strength(state.stim_capacity, count)
                if strength is not None and strength > 0:
                    out.append(FeedbackCommand(
                        "stim_pulse", strength=strength, duration=0.8,
                        reason="self_stim", limb=None))
                self._heal_suppressed_until = max(
                    self._heal_suppressed_until, now + 0.5)
                self._pending_stim = None

        if self._pending_stim is None and drop <= 0 and hp_rose and now >= self._heal_suppressed_until:
            self.heal_detected = True
            out.append(FeedbackCommand(
                "heal_pulse", strength=self.config.hp_heal_strength,
                duration=self.config.hp_heal_duration,
                reason="received_heal", limb=None))

        self._prev_count = count
        self._prev_hp = state.hp_pct
        self._prev_stamina = state.stamina_pct
        return out


class NativeFeedbackLogger:
    """Append one JSONL record per observation; no device, no game."""

    def __init__(self, path: str | None) -> None:
        self.path = Path(path) if path else None
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, *, mode: str, state: HudState,
              commands: Sequence[FeedbackCommand],
              outputs: dict[str, object] | None = None) -> None:
        if self.path is None:
            return
        record = {
            "ts": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            "mode": mode,
            "session": state.session,
            "seq": state.seq,
            "generation": state.generation,
            "t": state.now,
            "valid": state.valid,
            "reason": state.reason,
            "hp_raw": state.hp_raw,
            "dead": state.dead,
            "hp_pct": None if state.hp_pct is None else round(state.hp_pct, 3),
            "stamina_pct": None if state.stamina_pct is None else round(state.stamina_pct, 3),
            "levels": list(state.levels) if state.levels is not None else None,
            "weapon": state.weapon,
            "ultimatum_empty_retained": state.ultimatum_empty_retained,
            "icon_count": state.icon_count,
            "icon_parts": list(state.icon_parts) if state.icon_parts else None,
            "icon_observation": state.icon_observation,
            "sources": {"vitals": "Chef JSONL", "icons": "screen templates"},
            "posture": state.posture,
            "weapon_objects": state.weapon_objects,
            "weapon_probe": state.weapon_probe,
            "zone_raw": state.raw,
            "zone_wide": state.zone_wide,
            "zone_wide_levels": state.display_levels if state.zone_wide is not None else None,
            "leg_flags": state.leg_flags,
            "stim": state.stim_current,
            "stim_capacity": state.stim_capacity,
            "commands": [
                {"kind": c.kind, "strength": c.strength,
                 "strength_b": getattr(c, "strength_b", None),
                 "duration": c.duration, "reason": c.reason, "limb": c.limb}
                for c in commands
            ],
        }
        if state.limb_est is not None:
            codes = {"yes": "!", "likely": "~", "possible": "?",
                     "unknown": "?", "no": "n"}
            record["limb_est"] = "".join(
                codes.get(getattr(p, "broken", "no"), "?") for p in state.limb_est)
            record["limb_est_reason"] = state.limb_est_reason
        if outputs is not None:
            record["outputs"] = outputs
        try:
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError as exc:
            print(f"native feedback log failed: {exc}", file=sys.stderr)


class MockFeedbackBridge:
    """Compute native feedback A/B outputs using the offline mixer."""

    def __init__(self, *, emit=None, limb_zero_strength: int = 6) -> None:
        root = Path(__file__).resolve().parents[2]
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        from src.feedback_mixer import FeedbackMixer
        self.mixer = FeedbackMixer({"sender": {"limb_zero_strength": limb_zero_strength}})
        self.emit = emit or (lambda text: print(text, flush=True))

    def tick(self, now: float, limb_zero: bool) -> None:
        """Refresh the limb-zero continuous layer; call on every valid frame."""
        self.mixer.update_continuous(
            low_health=False, healing=False, hp=1.0,
            now=now, limb_zero=limb_zero)

    def outputs(self, now: float) -> dict[str, object]:
        return {ch: {"strength": value.strength, "waveform": value.waveform}
                for ch, value in self.mixer.outputs(now).items()}

    def apply(self, commands: Sequence[FeedbackCommand], now: float) -> None:
        for command in commands:
            if command.kind == "injury_pulse":
                self.mixer.add_pulse(
                    "injury_pulse", strength=command.strength,
                    duration=command.duration, waveform="weak_pulse",
                    now=now, damage_pct=1.0)
            elif command.kind in ("stim_pulse", "heal_pulse"):
                self.mixer.add_pulse(
                    "heal_pulse", strength=command.strength,
                    duration=command.duration, waveform="heal_pulse",
                    now=now, damage_pct=1.0)
            elif command.kind in ("sustain_start", "sustain_stop"):
                # tick() owns the continuous layer; no extra pulse here.
                continue
            else:
                self.emit(f"[MOCK] unknown command {command.kind}")
                continue
            self.emit(f"[MOCK] {command.kind} {command.reason} "
                      f"strength={command.strength} duration={command.duration:.2f}s")
        outputs = self.mixer.outputs(now)
        if any(value.strength for value in outputs.values()):
            self.emit("[MOCK] A=" + str(outputs["A"].strength)
                      + (f" B={outputs['B'].strength}" if "B" in outputs else ""))


class HudFeedback:
    """Apply the same feedback lifecycle in replay and in the live overlay."""

    def __init__(self, feedback: LimbFeedbackConfig | None,
                 stim_feedback: StimFeedbackConfig | None, mock_feedback: bool) -> None:
        self.limb = LimbFeedbackController(feedback)
        self.stim = StimFeedbackController(stim_feedback)
        self.mock = MockFeedbackBridge(
            limb_zero_strength=self.limb.config.sustain_strength) if mock_feedback else None
        self._avatar: tuple[str | None, int | None] | None = None

    def update(self, state: HudState, now: float
               ) -> tuple[list[FeedbackCommand], dict[str, object] | None]:
        avatar = (state.session, state.generation)
        changed = avatar != self._avatar
        commands: list[FeedbackCommand] = []
        if changed:
            commands.extend(self.limb.update(None, now))
            self.stim.reset()
            self._avatar = avatar
        active = state.valid and not state.dead
        allow_zero = True
        if state.limb_est is not None:
            allow_zero = any(getattr(p, "broken", "no") == "yes"
                             for p in state.limb_est)
        commands.extend(self.limb.update(state.levels, now, valid=active,
                                         allow_zero=allow_zero))
        commands.extend(self.stim.update(state, now))
        if self.mock is None:
            return commands, None
        if changed or not active:
            self.mock.mixer.reset()
        if active:
            self.mock.tick(now, self.limb.sustain_active)
        if commands:
            self.mock.apply(commands, now)
        return commands, self.mock.outputs(now)


def replay_log(log_path: str, *, mode: str = "standard",
               feedback: LimbFeedbackConfig | None = None,
               stim_feedback: StimFeedbackConfig | None = None,
               mock_feedback: bool = False,
               feedback_log: str | None = None) -> int:
    """Offline replay: no Tk, no game, no device."""
    model = HudModel()
    policy = HudFeedback(feedback, stim_feedback, mock_feedback)
    logger = NativeFeedbackLogger(feedback_log)
    count = 0
    last_text = None
    with open(log_path, "r", encoding="utf-8", errors="replace") as handle:
        for index, line in enumerate(handle):
            line = line.strip()
            if not line:
                continue
            try:
                observation = parse_observation(json.loads(line))
            except (ValueError, TypeError, json.JSONDecodeError):
                continue
            state = model.update(observation)
            now = state.now if state.now is not None else index * 0.1
            commands, outputs = policy.update(state, now)
            logger.write(mode="replay", state=state, commands=commands,
                         outputs=outputs)
            text = render(state, mode)
            if text != last_text or commands:
                print(f"t={now:8.2f} gen={state.generation} {text}")
                for command in commands:
                    print(f"  -> {command.kind} {command.reason} "
                          f"strength={command.strength} duration={command.duration:.2f}s")
                last_text = text
            count += 1
    print(f"replayed {count} observations")
    return 0


def _pct(value: float | None) -> str:
    return "--" if value is None else f"{int(round(value))}"


def _tier(levels: tuple[int, int, int, int, int] | None
          ) -> tuple[str, str, str, str, str]:
    if levels is None:
        return ("?", "?", "?", "?", "?")
    return tuple(str(v) for v in levels)  # type: ignore[return-value]


def _estimate_marker(state: HudState, index: int) -> str:
    if not state.limb_est or index >= len(state.limb_est):
        return ""
    label = getattr(state.limb_est[index], "broken", "no")
    return {"yes": "!", "likely": "~", "possible": "?", "unknown": "?"}.get(label, "")


def render(state: HudState, mode: str = "standard", *, show_estimates: bool = True) -> str:
    """Render measured tiers and visual icons, optionally adding legacy estimates."""
    if mode not in ("standard", "compact", "streamer"):
        raise ValueError("mode must be standard, compact, or streamer")
    chest, la, ra, ll, rl = _tier(state.display_levels)
    wide = state.zone_wide is not None
    if wide:
        show_estimates = False
    if show_estimates:
        chest += _estimate_marker(state, 0)
        la += _estimate_marker(state, 1)
        ra += _estimate_marker(state, 2)
        ll += _estimate_marker(state, 3)
        rl += _estimate_marker(state, 4)
    tier_label = "部位值 0-15 | " if wide else ("" if show_estimates else "TIER 0-3 | ")
    rl_display = rl + ("*" if RIGHT_LEG_PROVISIONAL else "")
    hp = _pct(state.hp_pct)
    status = "DEAD " if state.dead else ""
    if not state.valid and state.reason:
        status = f"{state.reason} "
    sta = _pct(state.stamina_pct)
    stim = "--" if state.stim_current is None else str(state.stim_current)
    if state.stim_current is not None and state.stim_capacity is not None:
        stim = f"{state.stim_current}/{state.stim_capacity}"
    weapon = format_weapon(state.weapon)
    if state.retained_weapon_text:
        separator = " | " if mode == "compact" else "\n"
        weapon = separator.join(part for part in (weapon, state.retained_weapon_text) if part)
    signal = state.leg_signal_text
    icons = None
    if state.icon_count is not None:
        names = {"chest": "CHEST", "arm_left": "LA", "arm_right": "RA",
                 "leg_left": "LL", "leg_right": "RL"}
        parts = " ".join(names.get(p, p) for p in (state.icon_parts or ()))
        icons = f"DEBUFF {state.icon_count}" + (f" {parts}" if parts else "")
    posture = None
    if state.posture:
        stance = state.posture.get("stance")
        motion = state.posture.get("motion_mode")
        aim = state.posture.get("aim")
        posture = f"STANCE {stance if stance is not None else '?'}"
        posture += f" MOTION {motion if motion is not None else '?'}"
        if aim is not None:
            posture += f" AIM {aim:.2f}"
    if mode == "compact":
        return (f"{status}HP{hp} STA{sta} STIM{stim} | {tier_label}C{chest} "
                f"L{la} R{ra} L{ll} R{rl_display}"
                + (f" | {signal}" if signal else "")
                + (f" | {weapon}" if weapon else "")
                + (f" | {icons}" if icons else "")
                + (f" | {posture}" if posture else ""))
    if mode == "streamer":
        return (f"{status}HP {hp}  STA {sta}  STIM {stim}\n"
                f"{tier_label}C{chest}  L{la} R{ra}  L{ll} R{rl_display}"
                + (f"\n{signal}" if signal else "")
                + (f"\n{weapon}" if weapon else "")
                + (f"\n{icons}" if icons else "")
                + (f"\n{posture}" if posture else ""))
    if wide:
        if state.hp_value is not None and state.hp_max:
            hp = f"{state.hp_value:g}/{state.hp_max:g} · {hp}"
        body = (f"{tier_label}胸 {chest}\n"
                f"左臂 {la}   右臂 {ra}\n"
                f"左腿 {ll}   右腿 {rl}")
    elif not show_estimates and state.valid and state.display_levels is None:
        body = "等待增援" if state.dead else "暂无部位读数，检查 F9 中的 Diagnostics"
    else:
        body = (f"{tier_label}CHEST {chest}\n"
                f"LA {la}   RA {ra}\n"
                f"LL {ll}   RL {rl_display}")
    text = (f"{status}HP {hp}%   STA {sta}%   STIM {stim}\n{body}"
            + (f"\n{signal}" if signal else "")
            + (f"\n{weapon}" if weapon else "")
            + (f"\n{icons}" if icons else "")
            + (f"\n{posture}" if posture else ""))
    if show_estimates and any(_estimate_marker(state, i) for i in range(5)):
        text += "\nEST ! yes  ~ likely  ? uncertain  (estimate only)"
    return text


def _apply_clickthrough(root) -> None:
    """Best-effort Win32 styles: no focus, no taskbar, click-through."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes

        root.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id()) or root.winfo_id()
        user32 = ctypes.windll.user32
        get_long = user32.GetWindowLongW
        set_long = user32.SetWindowLongW
        get_long.argtypes = [wintypes.HWND, ctypes.c_int]
        get_long.restype = ctypes.c_long
        set_long.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
        set_long.restype = ctypes.c_long
        GWL_EXSTYLE = -20
        WS_EX_LAYERED = 0x00080000
        WS_EX_TRANSPARENT = 0x00000020
        WS_EX_NOACTIVATE = 0x08000000
        WS_EX_TOOLWINDOW = 0x00000080
        style = get_long(hwnd, GWL_EXSTYLE)
        set_long(hwnd, GWL_EXSTYLE,
                 style | WS_EX_LAYERED | WS_EX_TRANSPARENT
                 | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)
    except Exception:
        # Overlay still works as a normal borderless window if styling fails.
        pass


def run_feed(log_path: str, *, feedback: LimbFeedbackConfig | None = None,
             stim_feedback: StimFeedbackConfig | None = None,
             mock_feedback: bool = False,
             feedback_log: str | None = None,
             icon_reader=None) -> int:
    """Headless feed: read Chef JSONL, write the decision log. No Tk."""
    model = HudModel()
    limb = LimbFeedbackController(feedback)
    stim = StimFeedbackController(stim_feedback)
    logger = NativeFeedbackLogger(feedback_log)
    mock = MockFeedbackBridge(
        limb_zero_strength=feedback.sustain_strength if feedback else 6
    ) if mock_feedback else None
    monitor = Monitor(log_path)
    try:
        while True:
            status = monitor.poll()
            observation = getattr(status, "observation", None)
            if observation is None:
                time.sleep(0.05)
                continue
            state = model.update(observation)
            if icon_reader is not None:
                icons = icon_reader.read()
                state = replace(state, icon_count=icons["count"],
                                icon_parts=tuple(icons["parts"]))
            now = state.now if state.now is not None else time.monotonic()
            allow_zero = True
            if state.limb_est is not None:
                allow_zero = any(getattr(p, "broken", "no") == "yes"
                                 for p in state.limb_est)
            commands = limb.update(state.levels, now,
                                   valid=state.valid and not state.dead,
                                   allow_zero=allow_zero)
            commands += stim.update(state, now)
            any_zero = state.levels is not None and any(v == 0 for v in state.levels)
            if mock is not None:
                mock.tick(now, any_zero and allow_zero)
                if commands:
                    mock.apply(commands, now)
            outputs = mock.outputs(now) if mock is not None else None
            logger.write(mode="live", state=state, commands=commands,
                         outputs=outputs)
            time.sleep(0.05)
    except KeyboardInterrupt:
        return 0


def run_overlay(log_path: str, *, mode: str = "streamer",
                opacity: float = 0.12, scale: float = 0.45,
                position: str = "top_left",
                assume_booster: bool = False,
                feedback: LimbFeedbackConfig | None = None,
                stim_feedback: StimFeedbackConfig | None = None,
                mock_feedback: bool = False,
                feedback_log: str | None = None,
                icon_reader=None) -> int:
    try:
        import tkinter as tk
    except ImportError:
        print("tkinter is not available; use the renderer module instead", file=sys.stderr)
        return 2

    model = HudModel(assume_booster=assume_booster)
    policy = HudFeedback(feedback, stim_feedback, mock_feedback)
    logger = NativeFeedbackLogger(feedback_log)
    monitor = Monitor(log_path)
    root = tk.Tk()
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    root.attributes("-alpha", max(0.02, min(1.0, opacity)))
    root.configure(bg="#010101")
    try:
        root.wm_attributes("-transparentcolor", "#010101")
    except tk.TclError:
        pass
    font_size = max(7, int(round(11 * scale)))
    label = tk.Label(root, text="HP --  STA --\nL? R?  L? R?",
                     justify="left", anchor="nw", bg="#010101", fg="#d8d8d8",
                     font=("Consolas", font_size), padx=2, pady=1)
    label.pack()
    root.update_idletasks()
    if position == "center":
        x = max(0, (root.winfo_screenwidth() - root.winfo_width()) // 2)
        y = max(0, (root.winfo_screenheight() - root.winfo_height()) // 2)
    else:
        x, y = 12, 12
    root.geometry(f"+{x}+{y}")
    _apply_clickthrough(root)

    def poll() -> None:
        for state in model.poll(monitor):
            if icon_reader is not None:
                icons = icon_reader.read()
                state = replace(state, icon_count=icons["count"],
                                icon_parts=tuple(icons["parts"]))
            now = state.now if state.now is not None else time.monotonic()
            commands, outputs = policy.update(state, now)
            logger.write(mode="live", state=state, commands=commands,
                         outputs=outputs)
            label.configure(text=render(state, mode))
            worst = state.worst_level
            label.configure(fg="#ff5555" if worst == 0 else
                            "#ffb347" if worst == 1 else
                            "#ffe066" if worst == 2 else "#d8d8d8")
        root.after(50, poll)

    root.after(50, poll)
    try:
        root.mainloop()
    except KeyboardInterrupt:
        root.destroy()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", help="helldiver_native_state.log")
    parser.add_argument("--mode", choices=("standard", "compact", "streamer"),
                        default="streamer")
    parser.add_argument("--opacity", type=float, default=0.12)
    parser.add_argument("--scale", type=float, default=0.45)
    parser.add_argument("--position", choices=("top_left", "center"), default="top_left")
    parser.add_argument("--mock-feedback", action="store_true",
                        help="feed commands into FeedbackMixer and print A/B output; no device")
    parser.add_argument("--replay", action="store_true",
                        help="replay the log offline; no Tk, no game, no device")
    parser.add_argument("--no-overlay", action="store_true",
                        help="headless feed: write the decision log without the floating window")
    parser.add_argument("--feedback-log",
                        default=str(Path(__file__).with_name("logs") / "native_feedback.jsonl"),
                        help="JSONL decisions log; empty string disables")
    parser.add_argument("--icons", action="store_true",
                        help="read the five HUD debuff icons from the screen (offline template matcher)")
    parser.add_argument("--sustain-mode", choices=("until_heal", "capped", "off"),
                        default="until_heal")
    parser.add_argument("--sustain-max", type=float, default=8.0)
    parser.add_argument("--sustain-strength", type=int, default=6)
    parser.add_argument("--minor-3-2-strength", type=int, default=8)
    parser.add_argument("--minor-3-2-duration", type=float, default=0.6)
    parser.add_argument("--minor-2-1-strength", type=int, default=12)
    parser.add_argument("--minor-2-1-duration", type=float, default=0.8)
    parser.add_argument("--severe-1-0-strength", type=int, default=28)
    parser.add_argument("--severe-1-0-duration", type=float, default=2.0)
    parser.add_argument("--stim-strength-4", default="0,8,15,25,34",
                        help="used-count order: 4/4,3/4,2/4,1/4,0/4")
    parser.add_argument("--stim-strength-6", default="0,6,12,18,24,30,34",
                        help="used-count order: 6/6,5/6,...,0/6")
    parser.add_argument("--hp-heal-strength", type=int, default=15)
    parser.add_argument("--hp-heal-duration", type=float, default=2.0)
    parser.add_argument("--hp-jump", type=float, default=1.0,
                        help="HP percentage rise treated as healing")
    parser.add_argument("--stamina-jump", type=float, default=12.0,
                        help="stamina percentage rise treated as self-stim")
    parser.add_argument("--revive-suppress", type=float, default=1.5,
                        help="seconds to suppress heal after a new avatar")
    parser.add_argument("--stim-window", type=float, default=0.5,
                        help="seconds to wait for a self-stim HP/stamina jump")
    args = parser.parse_args(argv)
    if not (0.02 <= args.opacity <= 1.0):
        parser.error("--opacity must be 0.02..1.0")
    if not (0.1 <= args.scale <= 3.0):
        parser.error("--scale must be 0.1..3.0")
    try:
        strength_4 = tuple(int(v) for v in args.stim_strength_4.split(","))
        strength_6 = tuple(int(v) for v in args.stim_strength_6.split(","))
        feedback = LimbFeedbackConfig(
            minor_3_to_2_strength=args.minor_3_2_strength,
            minor_3_to_2_duration=args.minor_3_2_duration,
            minor_2_to_1_strength=args.minor_2_1_strength,
            minor_2_to_1_duration=args.minor_2_1_duration,
            severe_1_to_0_strength=args.severe_1_0_strength,
            severe_1_to_0_duration=args.severe_1_0_duration,
            sustain_mode=args.sustain_mode,
            sustain_max_seconds=args.sustain_max,
            sustain_strength=args.sustain_strength)
        stim_feedback = StimFeedbackConfig(
            strength_4=strength_4,
            strength_6=strength_6,
            hp_heal_strength=args.hp_heal_strength,
            hp_heal_duration=args.hp_heal_duration,
            hp_jump_min_pct=args.hp_jump,
            stamina_jump_min_pct=args.stamina_jump,
            revive_suppress_seconds=args.revive_suppress,
            self_stim_window_seconds=args.stim_window)
    except ValueError as exc:
        parser.error(str(exc))
    if args.replay:
        return replay_log(args.log, mode=args.mode,
                          feedback=feedback, stim_feedback=stim_feedback,
                          mock_feedback=args.mock_feedback,
                          feedback_log=args.feedback_log)
    icon_reader = None
    if args.icons:
        from icon_live import LiveIconReader
        icon_reader = LiveIconReader()
    if args.no_overlay:
        return run_feed(args.log, feedback=feedback, stim_feedback=stim_feedback,
                        mock_feedback=args.mock_feedback,
                        feedback_log=args.feedback_log,
                        icon_reader=icon_reader)
    return run_overlay(args.log, mode=args.mode, opacity=args.opacity,
                       scale=args.scale, position=args.position,
                       feedback=feedback, stim_feedback=stim_feedback,
                       mock_feedback=args.mock_feedback,
                       feedback_log=args.feedback_log,
                       icon_reader=icon_reader)


if __name__ == "__main__":
    raise SystemExit(main())

"""Feedback decisions from visual icon evidence, without device IO."""
from __future__ import annotations

import math
import random
from dataclasses import dataclass
from typing import Sequence

PARTS = ("chest", "arm_left", "arm_right", "leg_left", "leg_right")


@dataclass(frozen=True)
class IconFeedbackConfig:
    # Editable defaults chosen for this implementation, in icon-count order.
    count_strengths: tuple[int, ...] = (0, 15, 18, 21, 24, 27)
    zero_transition_bonus: int = 3

    def __post_init__(self) -> None:
        if (len(self.count_strengths) != 6 or self.count_strengths[0] != 0
                or any(type(value) is not int or not 0 <= value <= 100
                       for value in self.count_strengths)
                or any(a >= b for a, b in zip(self.count_strengths, self.count_strengths[1:]))):
            raise ValueError("count_strengths must contain 0 then five increasing strengths <= 100")
        if type(self.zero_transition_bonus) is not int or not 0 <= self.zero_transition_bonus <= 100:
            raise ValueError("zero_transition_bonus must be 0..100")


@dataclass(frozen=True)
class IconFeedbackCommand:
    kind: str
    strength: int = 0
    duration: float = 0.0
    reason: str = ""
    limb: str | None = None
    strength_b: int | None = None


class NativeIconFeedbackController:
    """Maintain one count-based layer and clear it immediately on invalid input."""

    def __init__(self, config: IconFeedbackConfig | None = None, *, rng=None) -> None:
        self.config = config or IconFeedbackConfig()
        self._rng = rng or random.Random()
        self.reset()

    def reset(self) -> None:
        self._active: tuple[int, str | None] | None = None
        self._identity: tuple | None = None
        self._previous_levels: tuple[int, ...] | None = None
        self._bonus_parts: set[str] = set()
        self._fallback_part: str | None = None
        self._last_time: float | None = None

    @property
    def sustain_active(self) -> bool:
        return self._active is not None

    @property
    def strength(self) -> int:
        return self._active[0] if self._active is not None else 0

    def _stop(self, reason: str, *, clear_history: bool = True) -> list[IconFeedbackCommand]:
        commands = [IconFeedbackCommand("sustain_stop", reason=reason)] if self._active else []
        self._active = None
        if clear_history:
            self._previous_levels = None
            self._bonus_parts.clear()
        self._fallback_part = None
        return commands

    @staticmethod
    def _levels(levels: Sequence[int] | None) -> tuple[int, ...] | None:
        if (levels is None or len(levels) != len(PARTS)
                or any(type(level) is not int or not 0 <= level <= 3 for level in levels)):
            return None
        return tuple(levels)

    def update(self, icons: dict | None, now: float, *,
               levels: Sequence[int] | None = None, valid: bool = True,
               session=None, generation=None) -> list[IconFeedbackCommand]:
        commands: list[IconFeedbackCommand] = []
        identity = (session, generation)
        if identity != self._identity:
            commands.extend(self._stop("icon_avatar_changed"))
            self._identity = identity
            self._last_time = None
        if (not math.isfinite(now)
                or (self._last_time is not None and now < self._last_time)):
            self._last_time = None
            return commands + self._stop("icon_clock_invalid")
        self._last_time = now
        current_levels = self._levels(levels)
        if (not valid or not isinstance(icons, dict)
                or icons.get("valid") is not True or icons.get("readable") is not True):
            return commands + self._stop("icons_unavailable")
        if icons.get("red_boxes_present") is False:
            commands.extend(self._stop("no_red_boxes"))
            self._previous_levels = current_levels
            return commands
        if icons.get("red_boxes_present") is not True:
            return commands + self._stop("icons_unavailable")
        if current_levels is not None:
            if self._previous_levels is not None:
                for part, old, new in zip(PARTS, self._previous_levels, current_levels):
                    if old == 3 and new == 0:
                        self._bonus_parts.add(part)
            self._bonus_parts = {part for part in self._bonus_parts
                                 if current_levels[PARTS.index(part)] == 0}
        else:
            self._bonus_parts.clear()
        self._previous_levels = current_levels

        if icons.get("red_confirmed") is not True:
            return commands + self._stop("icons_unconfirmed", clear_history=False)
        parts = [part for part in PARTS if part in icons.get("parts", ())]
        if not parts:
            return commands + self._stop("icon_parts_unknown", clear_history=False)
        self._bonus_parts.intersection_update(parts)

        count = icons.get("count")
        trusted = (icons.get("count_trusted") is True and type(count) is int
                   and 1 <= count <= 5 and count == len(parts))
        selected = None
        if trusted:
            strength = self.config.count_strengths[count]
            self._fallback_part = None
            reason = "visual_icon_count"
        else:
            eligible = next(group for group in (
                [part for part in parts if part.startswith("arm_")],
                [part for part in parts if part.startswith("leg_")],
                [part for part in parts if part == "chest"],
            ) if group)
            if self._fallback_part not in eligible:
                self._fallback_part = self._rng.choice(eligible)
            selected = self._fallback_part
            strength = self.config.count_strengths[1]
            reason = "visual_icon_part_fallback"
        if self._bonus_parts:
            strength = min(100, strength + self.config.zero_transition_bonus)
            reason += "_3_to_0_bonus"
        active = (strength, selected)
        if active != self._active:
            commands.append(IconFeedbackCommand("sustain_start", strength=strength,
                                                reason=reason, limb=selected))
            self._active = active
        return commands

    def process(self, state) -> list[IconFeedbackCommand]:
        """Adapter for HUD states, kept free of a native_hud import cycle."""
        return self.update(
            getattr(state, "icon_observation", None), state.now,
            levels=getattr(state, "levels", None),
            valid=state.valid and not state.dead,
            session=state.session, generation=state.generation)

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

    def __post_init__(self) -> None:
        if (len(self.count_strengths) != 6 or self.count_strengths[0] != 0
                or any(type(value) is not int or not 0 <= value <= 100
                       for value in self.count_strengths)
                or any(a >= b for a, b in zip(self.count_strengths, self.count_strengths[1:]))):
            raise ValueError("count_strengths must contain 0 then five increasing strengths <= 100")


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
        self._fallback_part: str | None = None
        self._last_time: float | None = None

    @property
    def sustain_active(self) -> bool:
        return self._active is not None

    @property
    def strength(self) -> int:
        return self._active[0] if self._active is not None else 0

    def _stop(self, reason: str) -> list[IconFeedbackCommand]:
        commands = [IconFeedbackCommand("sustain_stop", reason=reason)] if self._active else []
        self._active = None
        self._fallback_part = None
        return commands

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
        # Keep the keyword for old callers. Icon feedback ignores raw levels.
        del levels
        if (not valid or not isinstance(icons, dict)
                or icons.get("valid") is not True or icons.get("readable") is not True):
            return commands + self._stop("icons_unavailable")
        if icons.get("red_boxes_present") is False:
            commands.extend(self._stop("no_red_boxes"))
            return commands
        if icons.get("red_boxes_present") is not True:
            return commands + self._stop("icons_unavailable")
        if icons.get("red_confirmed") is not True:
            return commands + self._stop("icons_unconfirmed")
        parts = [part for part in PARTS if part in icons.get("parts", ())]
        if not parts:
            return commands + self._stop("icon_parts_unknown")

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
            valid=state.valid and not state.dead,
            session=state.session, generation=state.generation)

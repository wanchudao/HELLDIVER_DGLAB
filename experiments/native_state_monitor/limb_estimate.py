"""Per-limb broken *estimate* from zone tiers and main-HP deltas.

Chef exposes only a 4-level zone health tier, not the game's zoneState.
This module therefore NEVER claims a debuff.  It keeps an interval per part
and emits a conservative label:

    yes       interval proves the part can no longer be above 0
    likely    point estimate <= max/8
    possible  point estimate <= max/4
    no        tier > 0, or tier 0 with too little evidence
    unknown   multi-zone/ambiguous attribution, or no data

Pure Python; no I/O, no game access, no device.
"""
from __future__ import annotations

from dataclasses import dataclass

PARTS = ("chest", "arm_left", "arm_right", "leg_left", "leg_right")
ZONE_MAX = {"chest": 60.0, "arm_left": 35.0, "arm_right": 35.0,
            "leg_left": 45.0, "leg_right": 45.0}
AFFECTS_MAIN = {"chest": 1.0, "arm_left": 0.85, "arm_right": 0.85,
                "leg_left": 0.85, "leg_right": 0.85}


def _tier_point(tier: int, maximum: float) -> float:
    # Tier 3 is only exact full.  The other tiers are represented by a
    # midpoint; bounds are handled separately.
    return {3: maximum, 2: maximum * 5.0 / 6.0,
            1: maximum * 0.5, 0: maximum / 6.0}[tier]


def _tier_bounds(tier: int, maximum: float) -> tuple[float, float]:
    if tier == 3:
        return maximum, maximum
    if tier == 2:
        return maximum * 2.0 / 3.0, maximum
    if tier == 1:
        return maximum / 3.0, maximum * 2.0 / 3.0
    return 0.0, maximum / 3.0


@dataclass(frozen=True)
class PartEstimate:
    part: str
    tier: int | None
    hp_est: float
    hp_lo: float
    hp_hi: float
    broken: str
    confidence: float
    basis: str
    ambiguous: bool
    ambiguous_reason: str | None


@dataclass(frozen=True)
class EstimateFrame:
    parts: tuple[PartEstimate, ...]
    head_tier: int | None
    reason: str | None = None


class LimbEstimator:
    def __init__(self) -> None:
        self.reset("new")

    def reset(self, reason: str = "reset") -> None:
        self._session: str | None = None
        self._generation: int | None = None
        self._prev_hp: float | None = None
        self._prev_levels: tuple[int, int, int, int, int] | None = None
        self._est = {p: ZONE_MAX[p] for p in PARTS}
        self._lo = {p: ZONE_MAX[p] for p in PARTS}
        self._hi = {p: ZONE_MAX[p] for p in PARTS}
        self._ambiguous = {p: False for p in PARTS}
        self._reason = {p: "no_data" for p in PARTS}
        self._tiers = {p: 3 for p in PARTS}
        self._head_tier: int | None = None
        self.reason = reason

    def _set_from_tier(self, part: str, tier: int) -> None:
        maximum = ZONE_MAX[part]
        self._est[part] = _tier_point(tier, maximum)
        self._lo[part], self._hi[part] = _tier_bounds(tier, maximum)
        self._ambiguous[part] = False
        self._reason[part] = "tier"

    def _apply_damage(self, part: str, main_damage: float) -> None:
        damage = max(0.0, main_damage) / AFFECTS_MAIN[part]
        for table in (self._est, self._lo, self._hi):
            table[part] = max(0.0, table[part] - damage)
        self._reason[part] = "hp_delta"
        self._ambiguous[part] = False

    def update(self, *, session: str | None, generation: int | None,
               hp: float | None, max_hp: float | None,
               levels: tuple[int, int, int, int, int] | None,
               head_tier: int | None = None,
               dead: bool | None = None) -> EstimateFrame | None:
        if session != self._session or generation != self._generation:
            self._session = session
            self._generation = generation
            self._prev_hp = None
            self._prev_levels = None
            for part in PARTS:
                self._set_from_tier(part, 3)
        self._head_tier = head_tier

        if levels is None or hp is None or dead:
            return EstimateFrame(tuple(self._make_parts()), self._head_tier,
                                 self.reason)

        current = tuple(int(v) for v in levels)
        for i, part in enumerate(PARTS):
            self._tiers[part] = current[i]
        if all(v == 3 for v in current):
            for part in PARTS:
                self._set_from_tier(part, 3)

        if self._prev_levels is not None and self._prev_hp is not None:
            main_delta = self._prev_hp - hp
            changed = [PARTS[i] for i in range(5)
                       if current[i] < self._prev_levels[i]]
            zero = [PARTS[i] for i in range(5) if current[i] == 0]
            if main_delta > 0:
                if len(changed) == 1:
                    self._apply_damage(changed[0], main_delta)
                elif not changed and len(zero) == 1:
                    # A limb already at tier 0 can break with no tier change:
                    # attribute only when it is the sole zero sink.
                    self._apply_damage(zero[0], main_delta)
                else:
                    for part in set(changed + zero):
                        self._ambiguous[part] = True
                        self._reason[part] = "multi_zone_or_unattributed"
            elif main_delta < 0:
                # Healing: trust the new tier, never accumulate.
                for part in changed:
                    self._set_from_tier(part, current[PARTS.index(part)])

        for i, part in enumerate(PARTS):
            if current[i] > 0 and self._hi[part] <= 0:
                # Contradictory; trust the tier.
                self._set_from_tier(part, current[i])

        self._prev_hp = hp
        self._prev_levels = current
        return EstimateFrame(tuple(self._make_parts()), self._head_tier, None)

    def _make_parts(self) -> list[PartEstimate]:
        out = []
        for part in PARTS:
            maximum = ZONE_MAX[part]
            tier = self._tiers[part]
            broken = "no"
            ambiguous = self._ambiguous[part]
            if tier == 0:
                if ambiguous:
                    broken = "unknown"
                elif self._hi[part] <= 0:
                    broken = "yes"
                elif self._est[part] <= maximum / 8.0:
                    broken = "likely"
                elif self._est[part] <= maximum / 4.0:
                    broken = "possible"
            out.append(PartEstimate(
                part=part, tier=tier, hp_est=round(self._est[part], 2),
                hp_lo=round(self._lo[part], 2), hp_hi=round(self._hi[part], 2),
                broken=broken, confidence=0.9 if broken == "yes" else 0.5,
                basis=self._reason[part], ambiguous=ambiguous,
                ambiguous_reason="multi_zone" if ambiguous else None))
        return out

    def _tier_from_est(self, part: str) -> int:
        # The estimator's tier is not authoritative; it is shown only as a
        # debug hint.  Prefer the last known tier from the caller instead.
        value = self._est[part]
        maximum = ZONE_MAX[part]
        return min(3, max(0, int(3.0 * value / maximum)))

"""Settings and decisions for continuous low HP and short HP-drop feedback."""
from __future__ import annotations

from collections import deque
import math

from native_hud import FeedbackCommand
from src.feedback_mixer import bounded_number
from src.waveforms import WAVEFORM_V3


def initial_settings(settings: dict) -> dict:
    sender = settings["sender"]
    threshold = settings["trigger"]["low_health_threshold_percent"]
    low = dict(enabled=threshold > 0, unit="percent", enter=threshold, exit=threshold,
               confirm=0, delay=0, shape="fixed", points=[], channels="both",
               strength_a=sender["low_health_strength"], strength_b=sender["low_health_strength_b"],
               wave_a=sender["low_health_waveform"], wave_b=sender["low_health_waveform"])
    drop = dict(enabled=False, unit="percent", minimum=5, window=0.3, delay=0, duration=0.6,
                cooldown=0, retrigger="restart", shape="fixed", points=[], channels="both",
                strength_a=sender["injury_pulse_strength"], strength_b=sender["injury_pulse_strength_b"],
                wave_a=sender["injury_pulse_waveform"], wave_b=sender["injury_pulse_waveform"])
    mix = dict(strength="sum", waveform="priority", low_priority=0, drop_priority=1,
               exclusive="none")
    return {"low": low, "drop": drop, "A": dict(mix), "B": dict(mix)}


def validate_hp_settings(values: dict, settings: dict) -> dict:
    defaults = initial_settings(settings)
    if not isinstance(values, dict) or set(values) - set(defaults):
        raise ValueError("HP 规则设置格式无效")
    for key, supplied in values.items():
        if not isinstance(supplied, dict) or set(supplied) - set(defaults[key]):
            raise ValueError(f"HP 规则设置包含未识别字段（{key}）")
        defaults[key].update(supplied)

    def choose(rule, key, choices):
        if rule[key] not in choices:
            raise ValueError(f"HP 规则的 {key} 选项无效")

    def number(rule, key, minimum, maximum, label):
        try:
            rule[key] = bounded_number(rule[key], label, minimum, maximum)
        except (OverflowError, ValueError):
            raise ValueError(f"{label}须在 {minimum}–{maximum} 之间") from None

    for key in ("low", "drop"):
        rule = defaults[key]
        if type(rule["enabled"]) is not bool:
            raise ValueError("请选择是否启用 HP 规则")
        choose(rule, "unit", ("percent", "raw"))
        choose(rule, "channels", ("a", "b", "both"))
        choose(rule, "shape", ("fixed", "step", "linear"))
        for field in ("wave_a", "wave_b"):
            choose(rule, field, tuple(WAVEFORM_V3))
        for field in ("strength_a", "strength_b"):
            number(rule, field, 0, 100, f"{field[-1].upper()} 强度")
        number(rule, "delay", 0, 60, "开始延迟（秒）")
        maximum = 100 if rule["unit"] == "percent" else 1_000_000
        points = rule["points"]
        if not isinstance(points, list) or len(points) > 32:
            raise ValueError("强度表最多 32 个点")
        normalized = []
        for point in points:
            if not isinstance(point, (tuple, list)) or len(point) != 3:
                raise ValueError("强度表每项需要读数、A 强度和 B 强度")
            row = dict(zip(("x", "a", "b"), point))
            number(row, "x", 0, maximum, "强度表读数")
            number(row, "a", 0, 100, "强度表 A 强度")
            number(row, "b", 0, 100, "强度表 B 强度")
            if normalized and row["x"] <= normalized[-1][0]:
                raise ValueError("强度表读数须从小到大且无重复")
            normalized.append([row["x"], row["a"], row["b"]])
        if rule["shape"] != "fixed" and not normalized:
            raise ValueError("分档和曲线至少需要一个强度点")
        rule["points"] = normalized
        if key == "low":
            number(rule, "enter", 0, maximum, "进入血量")
            number(rule, "exit", rule["enter"], maximum, "退出血量")
            number(rule, "confirm", 0, 60, "低血量确认时间（秒）")
        else:
            number(rule, "minimum", 0.001, maximum, "掉血门槛")
            number(rule, "window", 0, 10, "掉血统计窗口（秒）")
            number(rule, "duration", 0.01, 60, "掉血播放时长（秒）")
            number(rule, "cooldown", 0, 60, "掉血冷却（秒）")
            choose(rule, "retrigger", ("ignore", "restart", "extend"))

    for channel in ("A", "B"):
        rule = defaults[channel]
        choose(rule, "strength", ("sum", "max", "priority"))
        choose(rule, "waveform", ("priority", "max"))
        choose(rule, "exclusive", ("none", "low", "drop", "both"))
        number(rule, "low_priority", -100, 100, "低血量优先级")
        number(rule, "drop_priority", -100, 100, "掉血优先级")
    return defaults


def _strengths(rule: dict, value: float) -> tuple[float, float]:
    if rule["shape"] == "fixed":
        strengths = rule["strength_a"], rule["strength_b"]
    else:
        points = rule["points"]
        left = points[0]
        strengths = tuple(left[1:])
        for right in points[1:]:
            if value < right[0]:
                if rule["shape"] == "linear" and value > left[0]:
                    weight = (value - left[0]) / (right[0] - left[0])
                    strengths = tuple(a + (b - a) * weight for a, b in zip(left[1:], right[1:]))
                break
            left = right
            strengths = tuple(left[1:])
    return tuple(strength if rule["channels"] in ("both", channel) else 0
                 for strength, channel in zip(strengths, ("a", "b")))


class HpFeedback:
    def __init__(self, settings: dict) -> None:
        self.low = settings["low"]
        self.drop = settings["drop"]
        self.reset()

    def reset(self) -> None:
        self.low_active = False
        self.low_strengths = (0, 0)
        self._low_since = None
        self._history = deque(maxlen=256)
        self._pending = None
        self._last_wall = None
        self._last_sample = None
        self._last_max_hp = None
        self._using_elapsed = None
        self._cooldown_until = -math.inf
        self._pulse_until = -math.inf
        self._pulse_strengths = (0, 0)

    def activity(self, now: float) -> tuple[str, str, float]:
        low_status = "已关闭"
        if self.low["enabled"]:
            low_status = "生效" if self.low_active else "确认中" if self._low_since is not None else "未达门槛"
        if not self.drop["enabled"]:
            return low_status, "已关闭", 0
        if now < self._pulse_until:
            return low_status, "播放中", self._pulse_until - now
        if self._pending is not None:
            return low_status, "等待播放", max(0, self._pending[0] - now)
        if now < self._cooldown_until:
            return low_status, "冷却中", self._cooldown_until - now
        return low_status, "待触发", 0

    def update(self, state, now: float) -> list[FeedbackCommand]:
        if not state.valid or state.dead or not state.hp_pct:
            self.reset()
            return []
        using_elapsed = state.now is not None
        sample_time = state.now if using_elapsed else now
        if (self._last_wall is not None and
                (not 0 <= now - self._last_wall < 0.6 or self._using_elapsed != using_elapsed
                 or not 0 <= sample_time - self._last_sample < 0.6)):
            self.reset()
        self._last_wall, self._last_sample, self._using_elapsed = now, sample_time, using_elapsed
        self._update_low(state.hp_pct if self.low["unit"] == "percent" else state.hp_value, now)
        if not self.drop["enabled"]:
            return []
        if self.drop["unit"] == "percent":
            if state.hp_max != self._last_max_hp:
                self._history.clear()
            self._last_max_hp = state.hp_max
            value = state.hp_pct
        else:
            value = state.hp_value
        return self._update_drop(value, sample_time, now)

    def _update_low(self, value: float | None, now: float) -> None:
        rule = self.low
        if not rule["enabled"] or value is None or value >= rule["exit"]:
            self.low_active = False
            self._low_since = None
        elif not self.low_active:
            if value >= rule["enter"]:
                self._low_since = None
            else:
                if self._low_since is None:
                    self._low_since = now
                self.low_active = now - self._low_since >= rule["confirm"] + rule["delay"]
        self.low_strengths = _strengths(rule, value) if self.low_active else (0, 0)

    def _update_drop(self, value: float | None, sample_time: float, now: float) -> list[FeedbackCommand]:
        if value is None:
            self._history.clear()
            self._pending = None
            return []
        rule = self.drop
        history = self._history
        if rule["window"]:
            while history and sample_time - history[0][0] > rule["window"] + 1e-9:
                history.popleft()
        difference = history[0][1] - value if history else 0
        if not rule["window"]:
            history.clear()
        history.append((sample_time, value))
        if self._pending is not None:
            due, pending_difference = self._pending
            if now < due:
                return []
            self._pending = None
            history.clear()
            history.append((sample_time, value))
            return self._play(pending_difference, now)
        if difference < rule["minimum"] and not math.isclose(difference, rule["minimum"], abs_tol=1e-9):
            return []
        history.clear()
        history.append((sample_time, value))
        if now < self._cooldown_until or (now < self._pulse_until and rule["retrigger"] == "ignore"):
            return []
        if rule["delay"]:
            self._pending = (now + rule["delay"], difference)
            return []
        return self._play(difference, now)

    def _play(self, difference: float, now: float) -> list[FeedbackCommand]:
        rule = self.drop
        extend = now < self._pulse_until and rule["retrigger"] == "extend"
        duration = min(60, rule["duration"] + (self._pulse_until - now if extend else 0))
        strengths = self._pulse_strengths if extend else _strengths(rule, difference)
        if not any(strengths):
            return []
        self._pulse_strengths = strengths
        self._pulse_until = now + duration
        self._cooldown_until = now + rule["cooldown"]
        return [FeedbackCommand("injury_pulse", strengths[0], duration, "hp_drop",
                                strength_b=strengths[1], restart=not extend)]

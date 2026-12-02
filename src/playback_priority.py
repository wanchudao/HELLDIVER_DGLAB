"""Per-channel waveform arbitration and timed playback interruption."""

from dataclasses import dataclass
import re


BUILTIN_RULES = {
    "builtin.hp_low": "低血量持续",
    "builtin.hp_drop": "掉血短提示",
    "builtin.limb": "肢体与 DEBUFF",
    "builtin.stim": "自扎针",
    "builtin.heal": "回血确认",
    "builtin.healing_tail": "治疗舒缓尾段",
    "builtin.death": "死亡反馈",
}
DEFAULT_INTERRUPTION = "remaining"

_PRIORITIES = dict(zip(BUILTIN_RULES, (50, 125, 25, 500, 500, 75, 1000)))
_RULE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def default_playback_priority():
    return {"enabled": False, **{
        channel: dict(strength="sum", queue_timeout=10.0, order=[], rules={})
        for channel in ("A", "B")
    }}


def _number(value, minimum, maximum, label):
    if type(value) not in (int, float) or not minimum <= value <= maximum:
        raise ValueError(f"{label}须在 {minimum} 至 {maximum} 之间")
    return float(value)


def _valid_id(identity):
    return isinstance(identity, str) and (identity in BUILTIN_RULES or _RULE_ID.fullmatch(identity))


def _ordered_ids(channel, priorities):
    order = [identity for identity in channel.get("order", ()) if identity in priorities]
    rules = channel.get("rules", {})
    legacy = "tie" in channel or any("priority" in rule for rule in rules.values())
    if legacy:
        # R7 ties that kept the current waveform now use the previously saved order.
        all_ids = dict.fromkeys([*order, *priorities])
        return sorted(all_ids, key=lambda key: rules.get(key, {}).get("priority", priorities[key]), reverse=True)
    defaults = sorted(priorities, key=priorities.__getitem__, reverse=True)
    return list(dict.fromkeys([*order, *defaults]))


def _priorities(custom_rules):
    return {**_PRIORITIES, **{rule["id"]: 250 + rule.get("priority", 0) for rule in custom_rules}}


def playback_order(channel, custom_rules=()):
    """Complete the current ranking from the built-in and custom rule catalog."""
    return _ordered_ids(channel, _priorities(custom_rules))


def validate_playback_priority(value, *, custom_rules=None):
    defaults = default_playback_priority()
    if not isinstance(value, dict) or set(value) - defaults.keys():
        raise ValueError("全局播放配置包含无效字段")
    enabled = value.get("enabled", False)
    if type(enabled) is not bool:
        raise ValueError("全局播放启用状态无效")
    result = {"enabled": enabled}
    for channel in ("A", "B"):
        entry = value.get(channel, {})
        if not isinstance(entry, dict) or set(entry) - (defaults[channel].keys() | {"tie"}):
            raise ValueError(f"通道 {channel} 的播放配置包含无效字段")
        entry = defaults[channel] | entry
        if entry["strength"] not in ("sum", "max", "priority") or entry.get("tie", "order") not in ("keep", "order"):
            raise ValueError(f"通道 {channel} 的强度合成或旧版排序设置无效")
        order = entry["order"]
        if (not isinstance(order, list) or len(order) > 128 or any(not _valid_id(key) for key in order)
                or len(set(order)) != len(order)):
            raise ValueError(f"通道 {channel} 的规则顺序无效")
        overrides = entry["rules"]
        if not isinstance(overrides, dict) or len(overrides) > 128:
            raise ValueError(f"通道 {channel} 的规则配置无效")
        clean = {}
        for identity, override in overrides.items():
            if (not _valid_id(identity) or not isinstance(override, dict) or "interruption" not in override
                    or set(override) - {"priority", "interruption"}):
                raise ValueError("播放配置需要有效的规则和打断策略")
            interruption = override["interruption"]
            if interruption not in ("skip", "remaining", "queue"):
                raise ValueError("规则打断策略无效")
            if "priority" in override:
                _number(override["priority"], -1000, 1000, "旧版优先级")
            clean[identity] = {"interruption": interruption}
        if custom_rules is None:
            priorities = dict(_PRIORITIES)
            for identity in (*order, *overrides):
                priorities.setdefault(identity, 250)
        else:
            priorities = _priorities(custom_rules)
        order = _ordered_ids(entry, priorities)
        if len(order) > 128:
            raise ValueError(f"通道 {channel} 的规则过多")
        result[channel] = dict(strength=entry["strength"],
                               queue_timeout=_number(entry["queue_timeout"], 1, 60, "排队超时"),
                               order=order, rules={key: clean[key] for key in order if key in clean})
    return result


@dataclass(frozen=True)
class PlaybackLayer:
    identity: str
    strength: float
    waveform: str
    until: float | None = None
    occurrence: int | float | None = None


@dataclass
class _TimedLayer:
    layer: PlaybackLayer
    interruption: str
    remaining: float
    waiting_since: float | None = None


class PlaybackChannel:
    """Arbitrate waveform and pulse lifetimes for one enabled output channel."""

    def __init__(self, config):
        self.config = config
        self.order = {identity: position for position, identity in enumerate(config["order"])}
        self.timed: dict[str, _TimedLayer] = {}
        self.seen = {}
        self.selected = ""
        self._last_update = None

    def cancel(self, identities):
        for identity in identities:
            self.timed.pop(identity, None)
            self.seen.pop(identity, None)
        if self.selected in identities:
            self.selected = ""

    def _rank(self, layer):
        return self.order.get(layer.identity, len(self.order)), layer.identity

    def mix(self, layers, now):
        sustain = []
        if self._last_update is not None:
            previous = self.timed.get(self.selected)
            if previous is not None and previous.interruption == "queue":
                previous.remaining -= max(0, now - self._last_update)
        self._last_update = now

        mode = self.config["strength"]
        for layer in layers:
            if layer.strength <= 0 or (mode != "sum" and round(layer.strength) == 0):
                continue
            if layer.until is None:
                sustain.append(layer)
                continue
            token = layer.until if layer.occurrence is None else layer.occurrence
            if layer.until <= now or self.seen.get(layer.identity) == token:
                continue
            self.seen[layer.identity] = token
            # A fresh retrigger supersedes an older pending occurrence of the same rule.
            strategy = self.config["rules"].get(layer.identity, {}).get("interruption", DEFAULT_INTERRUPTION)
            self.timed[layer.identity] = _TimedLayer(layer, strategy, layer.until - now)

        timeout = self.config["queue_timeout"]
        for identity, pulse in tuple(self.timed.items()):
            if pulse.interruption == "queue":
                expired = pulse.remaining <= 1e-9 or (pulse.waiting_since is not None
                                                       and now - pulse.waiting_since + 1e-9 >= timeout)
            else:
                expired = now >= pulse.layer.until
            if expired:
                del self.timed[identity]

        candidates = sustain + [pulse.layer for pulse in self.timed.values()]
        winner = min(candidates, key=self._rank, default=None)
        if winner is None:
            self.selected = ""
            return 0, ""

        self.selected = winner.identity
        contributing = [layer.strength for layer in sustain]
        for identity, pulse in tuple(self.timed.items()):
            if pulse.layer is winner:
                pulse.waiting_since = None
                contributing.append(pulse.layer.strength)
            elif pulse.interruption == "skip":
                del self.timed[identity]
            elif pulse.interruption == "remaining":
                contributing.append(pulse.layer.strength)
            elif pulse.waiting_since is None:
                pulse.waiting_since = now
        strength = (sum(contributing) if mode == "sum" else max(contributing, default=0) if mode == "max"
                    else winner.strength)
        return strength, winner.waveform

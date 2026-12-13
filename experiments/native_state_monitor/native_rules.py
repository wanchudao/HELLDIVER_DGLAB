"""Configurable feedback driven by validated native and external observations."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import math
import re

from icon_feedback import PARTS
from native_hud import FeedbackCommand, INJURY_NAMES
from src.feedback_mixer import RuleLayer, bounded_number
from src.waveforms import WAVEFORM_V3


_TOKEN = re.compile(r"[a-zA-Z0-9_-]{1,64}")
_EXTERNAL_FIELD = re.compile(r"custom\.[a-z][a-z0-9_]{0,47}\.[a-z][a-z0-9_]{0,47}")
_MODES = {"sustain", "enter", "exit", "repeat", "change", "increase", "decrease"}
_OPS = {"eq", "ne", "lt", "lte", "gt", "gte"}
_CHANGE = {"change", "increase", "decrease"}
_EVENTS = {"player.respawn", "stim.self", "stim.heal"}
_NUMERIC = {"number", "integer"}
_PART_NAMES = dict(zip(PARTS, ("胸", "左臂", "右臂", "左腿", "右腿")))
_WEAPONS = {"eruptor": "R-36", "ultimatum": "最后通牒", "recoilless": "无后坐力炮",
            "autocannon": "机炮（实验性）", "spear": "飞矛（实验性）", "airburst": "空爆（实验性）"}
_INJURY_FIELDS = {part: ("limb.chest.bleeding" if part == "chest" else f"limb.{part}.broken")
                  for part in INJURY_NAMES}
_ARM_BREAKS = {"both": "双臂", "single": "单臂", "none": "未断"}
_LEG_BREAKS = {"both": "双腿", "single": "单腿", "none": "未断"}
_RETIRED_TIERS = frozenset(f"limb.{part}.tier" for part in PARTS)
_CHAMBERS = {"ready": "就绪", "empty": "空膛", "bolt_cycle_required": "待拉栓"}


def _field(label, kind, group, choices=None) -> dict:
    result = {"label": label, "type": kind, "group": group}
    if choices is not None:
        result["choices"] = choices
    return result


def available_fields(manifest=None) -> dict:
    fields = {
        "hp.percent": _field("生命值百分比", "number", "生命值"),
        "hp.value": _field("当前生命值", "number", "生命值"),
        "hp.max": _field("最大生命值", "number", "生命值"),
        "player.dead": _field("死亡", "boolean", "死亡与复活"),
        "player.alive": _field("存活", "boolean", "死亡与复活"),
        "player.respawn": _field("复活事件", "boolean", "死亡与复活"),
        "stamina.percent": _field("体力百分比", "number", "体力"),
        "stim.count": _field("剩余治疗针", "integer", "治疗针"),
        "stim.capacity": _field("治疗针容量（推断）", "integer", "治疗针"),
        "stim.self": _field("确认自扎针事件", "boolean", "治疗针"),
        "stim.heal": _field("检测到回血事件", "boolean", "治疗针"),
        **{key: _field(INJURY_NAMES[part], "boolean", "肢体与 DEBUFF")
           for part, key in _INJURY_FIELDS.items()},
        "limb.arm_break": _field("断臂状态", "text", "肢体与 DEBUFF", _ARM_BREAKS),
        "limb.any_arm_broken": _field("至少一条手臂断伤", "boolean", "肢体与 DEBUFF"),
        "limb.injury_count": _field("归零部位数", "integer", "肢体与 DEBUFF"),
        "limb.leg_break": _field("断腿状态", "text", "肢体与 DEBUFF", _LEG_BREAKS),
        "limb.any_leg_broken": _field("至少一条腿断伤", "boolean", "肢体与 DEBUFF"),
        "limb.icon_count": _field("已确认 DEBUFF 图标数", "integer", "肢体与 DEBUFF"),
        "weapon.kind": _field("当前已识别武器", "text", "武器", _WEAPONS),
        "weapon.recoilless.chamber_empty": _field("无后坐力炮空膛", "boolean", "武器"),
    }
    for part, title in _PART_NAMES.items():
        fields[f"limb.{part}.icon"] = _field(f"{title} DEBUFF 图标", "boolean", "肢体与 DEBUFF")
    for weapon in ("eruptor", "ultimatum"):
        title = _WEAPONS[weapon]
        fields[f"weapon.{weapon}.rounds"] = _field(f"{title}子弹数", "integer", "武器")
        fields[f"weapon.{weapon}.reserve"] = _field(f"{title}备用弹药", "integer", "武器")
        chambers = _CHAMBERS if weapon == "eruptor" else {key: _CHAMBERS[key] for key in ("ready", "empty")}
        fields[f"weapon.{weapon}.chamber"] = _field(f"{title}枪膛状态", "text", "武器", chambers)
    if manifest is not None:
        for key, info in manifest.fields.items():
            label = f"{info.label}（{info.unit}）" if info.unit else info.label
            fields[f"custom.{manifest.source_id}.{key}"] = _field(label, info.kind, "自定义数据来源")
    return fields


_BUILTINS = available_fields()


def _valid_number(value) -> bool:
    return (type(value) in (int, float) and -1e9 <= value <= 1e9)


def _value_type(value, kind) -> bool:
    return (type(value) is bool if kind == "boolean" else
            isinstance(value, str) and bool(value.strip()) and value.isprintable() and len(value) <= 64
            if kind == "text" else
            _valid_number(value) and (kind != "integer" or int(value) == value))


def validate_rules(config) -> list[dict]:
    if not isinstance(config, list) or len(config) > 32:
        raise ValueError("自定义反馈规则最多 32 条")
    defaults = dict(enabled=True, mode="sustain", logic="all", at_least=1, confirm=0, delay=0,
                    duration=1, cooldown=0, min_change=0, window=0, strength_a=10, strength_b=0,
                    waveform_a="weak_pulse", waveform_b="weak_pulse", priority=0)
    ranges = {"confirm": (0, 60), "delay": (0, 60), "duration": (.01, 60), "cooldown": (0, 60),
              "min_change": (0, 1e9), "window": (0, 10), "strength_a": (0, 100),
              "strength_b": (0, 100), "priority": (-100, 100)}
    results = []
    identities = set()
    for item in config:
        if not isinstance(item, dict) or set(item) - (defaults.keys() | {"id", "name", "conditions"}):
            raise ValueError("自定义反馈规则包含无效字段")
        rule = {**defaults, **item}
        identity, name = rule.get("id"), rule.get("name")
        if not isinstance(identity, str) or not _TOKEN.fullmatch(identity) or identity in identities:
            raise ValueError("规则 ID 无效或重复")
        if not isinstance(name, str) or not name.strip() or len(name) > 48 or not name.isprintable():
            raise ValueError("规则名称应为 1–48 个可显示字符")
        identities.add(identity)
        mode, logic = rule["mode"], rule["logic"]
        if (type(rule["enabled"]) is not bool or type(mode) is not str or mode not in _MODES
                or type(logic) is not str or logic not in ("all", "any", "at_least")):
            raise ValueError("规则启用状态、触发或条件组合无效")
        conditions = rule.get("conditions")
        if not isinstance(conditions, list) or not 1 <= len(conditions) <= 8:
            raise ValueError("每条规则需要 1–8 项条件")
        count = rule["at_least"]
        if type(count) is not int or not 1 <= count <= 8 or (logic == "at_least" and count > len(conditions)):
            raise ValueError("至少满足几项的数值无效")
        clean_conditions = []
        for index, condition in enumerate(conditions):
            if not isinstance(condition, dict) or set(condition) != {"field", "operator", "value"}:
                raise ValueError("反馈条件需要数据项、比较方式和目标值")
            field_id, operator, value = (condition[key] for key in ("field", "operator", "value"))
            if (not isinstance(field_id, str) or (field_id not in _BUILTINS and field_id not in _RETIRED_TIERS
                    and not _EXTERNAL_FIELD.fullmatch(field_id))
                    or not isinstance(operator, str) or operator not in _OPS):
                raise ValueError("反馈条件的数据项或比较方式无效")
            if field_id in _RETIRED_TIERS:
                # Retain the entire old rule for editing. Dropping a condition
                # from an "all" or "any" rule could broaden its trigger.
                rule["enabled"] = False
                kind = "integer"
            else:
                kind = _BUILTINS.get(field_id, {}).get("type")
            needs_number = operator not in ("eq", "ne") or (index == 0 and mode in ("increase", "decrease"))
            if (kind is not None and not _value_type(value, kind)
                    or kind is None and not any(_value_type(value, x) for x in ("number", "boolean", "text"))
                    or needs_number and not _valid_number(value)):
                raise ValueError(f"{field_id} 的目标值类型无效")
            choices = _BUILTINS.get(field_id, {}).get("choices")
            if choices is not None and value not in choices:
                raise ValueError(f"{field_id} 的目标值不在选项中")
            clean_conditions.append(dict(condition))
        rule.update(name=name.strip(), conditions=clean_conditions)
        for key, (minimum, maximum) in ranges.items():
            try:
                rule[key] = bounded_number(rule[key], key, minimum, maximum)
            except (ValueError, OverflowError) as exc:
                raise ValueError(f"规则参数 {key} 超出范围") from exc
        for key in ("waveform_a", "waveform_b"):
            if not isinstance(rule[key], str) or rule[key] not in WAVEFORM_V3:
                raise ValueError("规则波形无效")
        results.append(rule)
    return results


def observations(state, *, source=None, commands=(), self_stim=False, heal_detected=False, respawned=False) -> dict:
    if not state.valid:
        return {}
    values = {"hp.percent": state.hp_pct, "hp.value": state.hp_value, "hp.max": state.hp_max,
              "player.alive": not state.dead, "player.dead": bool(state.dead), "player.respawn": respawned}
    if state.dead:
        return values
    kinds = {command.kind for command in commands}
    values.update({"stamina.percent": state.stamina_pct, "stim.count": state.stim_current,
                   "stim.capacity": state.stim_capacity, "stim.self": self_stim,
                   "stim.heal": "heal_pulse" in kinds or heal_detected})

    # Use the exact same state as the HUD. Unknown is absent, never "healed".
    injuries = state.injury_parts
    if injuries is not None:
        values.update({key: part in injuries for part, key in _INJURY_FIELDS.items()})
        values["limb.arm_break"] = state.arm_break
        values["limb.any_arm_broken"] = state.arm_break != "none"
        values["limb.injury_count"] = len(injuries)
    if state.leg_break is not None:
        values["limb.leg_break"] = state.leg_break
        values["limb.any_leg_broken"] = state.leg_break != "none"
    vision = state.icon_observation or {}
    present = set()
    trusted = vision.get("valid") is True and vision.get("readable") is True
    if trusted:
        if vision.get("red_confirmed") is True:
            present = set(vision.get("parts", ())) - set(vision.get("held_parts", ()))
        if vision.get("count_trusted") is True:
            values["limb.icon_count"] = vision.get("count")
    known_absence = trusted and (vision.get("red_boxes_present") is False or vision.get("count_trusted") is True)
    for part in PARTS:
        if part in present or known_absence:
            values[f"limb.{part}.icon"] = part in present

    weapon = state.weapon or {}
    kind = weapon.get("type")
    if kind in _WEAPONS:
        values["weapon.kind"] = kind
    if kind in ("eruptor", "ultimatum"):
        chamber = weapon.get("chamber_state")
        values.update({f"weapon.{kind}.rounds": weapon.get("rounds"),
                       f"weapon.{kind}.reserve": weapon.get("magazines"),
                       f"weapon.{kind}.chamber": chamber if chamber in _CHAMBERS else None})
    elif kind == "recoilless":
        values["weapon.recoilless.chamber_empty"] = (weapon.get("raw_fields") or {}).get("chamber_empty")
    if state.ultimatum_empty_retained:
        # The probe defines the Ultimatum's 0/1 count from the same chamber
        # state. Keep both conditions continuous but never spoof weapon.kind.
        values["weapon.ultimatum.chamber"] = "empty"
        values["weapon.ultimatum.rounds"] = 0
    if source is not None and source.sample.status == "ready":
        prefix = f"custom.{source.manifest.source_id}."
        values.update({prefix + key: value for key, value in source.sample.values.items()})
    return values


def _read_condition(condition, values):
    actual = values.get(condition["field"])
    expected = condition["value"]
    operator = condition["operator"]
    if actual is None:
        return None
    if _valid_number(expected):
        if not _valid_number(actual):
            return None
    elif type(actual) is not type(expected):
        return None
    if operator == "eq":
        return actual == expected
    if operator == "ne":
        return actual != expected
    if operator == "lt":
        return actual < expected
    if operator == "lte":
        return actual <= expected
    if operator == "gt":
        return actual > expected
    return actual >= expected


def _match(rule, values):
    checks = [_read_condition(condition, values) for condition in rule["conditions"]]
    threshold = len(checks) if rule["logic"] == "all" else rule["at_least"] if rule["logic"] == "at_least" else 1
    satisfied = checks.count(True)
    if satisfied >= threshold:
        return True
    return False if satisfied + checks.count(None) < threshold else None


@dataclass
class _RunningRule:
    previous: bool | None = None
    since: float = 0
    due: float | None = None
    playing_until: float = -math.inf
    next_play: float = -math.inf
    sustaining: bool = False
    latched: tuple[str, ...] = ()
    history: deque = field(default_factory=lambda: deque(maxlen=256))


class FeedbackRules:
    def __init__(self, config):
        self.rules = [rule for rule in validate_rules(config) if rule["enabled"]]
        self.reset()

    def reset(self):
        self._runtime = {rule["id"]: _RunningRule() for rule in self.rules}
        self._active = ()
        self._dead = False
        self.invalid_rule_ids = frozenset()

    def active_names(self, now):
        return tuple(name for _, name, until in self._active if until is None or now < until)

    def reset_external(self, fields=None):
        fields = None if fields is None else frozenset(fields)
        identities = frozenset(rule["id"] for rule in self.rules if any(
            item["field"].startswith("custom.") and (fields is None or item["field"] in fields)
            for item in rule["conditions"]))
        for identity in identities:
            self._discard_inputs(identity)
        self._active = tuple(active for active in self._active if active[0] not in identities)
        return identities

    def _discard_inputs(self, identity):
        self._runtime[identity] = _RunningRule(next_play=self._runtime[identity].next_play)

    def update(self, values, now, *, seed=False, dead=False):
        layers, events, names = [], [], []
        invalid = set()
        life_changed = dead != self._dead
        self._dead = dead
        for rule in self.rules:
            identity, mode = rule["id"], rule["mode"]
            runtime = self._runtime[identity]
            if life_changed:
                # Keep the last match so death enter and exit can see the state transition.
                runtime = self._runtime[identity] = _RunningRule(previous=runtime.previous)
            if runtime.due is None and now >= runtime.playing_until:
                runtime.latched = ()
            first = rule["conditions"][0]
            first_field = first["field"]
            if dead and not any(c["field"] == "player.dead" and _read_condition(c, values) is True
                                for c in rule["conditions"]):
                self._runtime[identity] = _RunningRule()
                invalid.add(identity)
                continue
            matched = _match(rule, values)
            held = {key: True for key in runtime.latched if type(values.get(key)) is bool}
            held_match = _match(rule, {**values, **held}) if held else matched
            changed_value = values.get(first_field)
            if held_match is None or (mode in _CHANGE and _read_condition(first, values) is None):
                self._discard_inputs(identity)
                invalid.add(identity)
                continue
            previous = runtime.previous
            if life_changed or matched is not previous:
                runtime.since = now
            runtime.previous = matched
            delay = rule["confirm"] + rule["delay"]
            observed_events = ()
            if mode == "sustain":
                fired = False
            elif mode in _CHANGE:
                changed = self._has_change(rule, runtime, changed_value, now)
                fired = matched and changed
            elif mode == "exit":
                fired = not dead and previous is True and not matched
            elif mode == "repeat":
                fired = matched and now - runtime.since + 1e-9 >= delay
            else:
                observed_events = tuple(c["field"] for c in rule["conditions"] if c["field"] in _EVENTS
                                        and values.get(c["field"]) is True and _read_condition(c, values) is True)
                fired = matched and (previous is False or (previous is None and observed_events))
            sustain = mode == "sustain" and matched and now - runtime.since + 1e-9 >= delay
            if sustain and not runtime.sustaining and not seed:
                events.append(FeedbackCommand("rule", rule["strength_a"], 0,
                                              rule["name"], strength_b=rule["strength_b"]))
            runtime.sustaining = sustain and not seed
            if fired and not seed and runtime.due is None and now >= max(runtime.next_play, runtime.playing_until):
                runtime.due = now + (0 if mode == "repeat" else delay)
                runtime.latched = observed_events
                held_match = matched
            if runtime.due is not None:
                if held_match is not (mode != "exit"):
                    runtime.due = None
                    runtime.latched = ()
                elif now + 1e-9 >= runtime.due:
                    runtime.due = None
                    runtime.playing_until = now + rule["duration"]
                    runtime.next_play = now + rule["cooldown"]
                    events.append(FeedbackCommand("rule", rule["strength_a"], rule["duration"],
                                                  rule["name"], strength_b=rule["strength_b"]))
            playing = mode != "sustain" and now < runtime.playing_until
            if not seed and (sustain or playing):
                names.append((identity, rule["name"], None if sustain else runtime.playing_until))
                layers.append(RuleLayer(identity, rule["strength_a"], rule["strength_b"],
                                        rule["waveform_a"], rule["waveform_b"], rule["priority"],
                                        None if sustain else runtime.playing_until))
        self._active = tuple(names)
        self.invalid_rule_ids = frozenset(invalid)
        return tuple(layers), events

    @staticmethod
    def _has_change(rule, runtime, current, now):
        history = runtime.history
        window = rule["window"]
        while window and history and now - history[0][0] > window + 1e-9:
            history.popleft()
        previous = history[0][1] if history else None
        if not window:
            history.clear()
        history.append((now, current))
        if previous is None:
            return False
        if _valid_number(current) and _valid_number(previous):
            delta = current - previous
            magnitude = delta if rule["mode"] == "increase" else -delta if rule["mode"] == "decrease" else abs(delta)
            changed = magnitude > 0 and magnitude >= rule["min_change"]
        else:
            changed = rule["mode"] == "change" and type(current) is type(previous) and current != previous
        if changed:
            history.clear()
            history.append((now, current))
        return changed

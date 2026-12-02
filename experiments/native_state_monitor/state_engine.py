"""12 项本地 Helldiver 状态的离线状态机（只读、纯 Python）。

这个模块只消费 Native State Monitor 已经落盘的原始观测，不调用游戏、不连设备、
不写游戏目录。它把「原始字段」变成「状态开始/结束」事件，并且严格区分：

* 只认有当前 build 证据的字段：`zone_health`（9d550ad3）六组 2 位档位、
  `num_stims`（5f8eb478 / ei6_t2）、`flags` 第二组 bit26（0x04000000，施针动作候选）。
* 其余 7 项（胸伤/流血、毒气、虫毒、着火、减速、眩晕、溺水）没有任何已证的
  active 字段。它们的状态**永远保持 unknown**，不会因为掉血、回血、移动变慢、
  状态表里存在同名效果就被判成 active 或 inactive。
* 数据缺失 / 字段读失败 → 对应状态回退 unknown，而不是“结束”。未知不等于没有。
* 角色代际（avatar_generation）或会话（session）变化会重置所有角色状态；治疗针
  回血不会改变代际，因此不会被误判成“新角色/状态结束”。

证据等级（写进每个快照/事件）：

* ``confirmed``：字段直读 + 本机真实日志/截图标签（如左臂 g2）。
* ``strong``：字段直读 + 多份真实样本一致，但左右/语义仍有候选成分（如腿 g4/g5）。
* ``candidate``：有真实样本支持，但字段语义或组合条件尚未完全证明（如 g4=左腿）。
* ``config``：只来自本机数据表的定义值，不代表当前生效（如 Stim Heal 4 s）。
* ``none``：没有 active 读取路径，状态只能是 unknown。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Iterable, Mapping

from status_source import (
    ACTIVE_SOURCE_KEYS,
    SourceReading,
    SourceValue,
    StatusSource,
    UnavailableStatusSource,
)


# --------------------------------------------------------------------------- 证据与三态

class Evidence(str, Enum):
    CONFIRMED = "confirmed"
    STRONG = "strong"
    CANDIDATE = "candidate"
    CONFIG = "config"
    NONE = "none"


class TriState(str, Enum):
    ACTIVE = "active"
    INACTIVE = "inactive"
    UNKNOWN = "unknown"


# 12 项：key、中文名、证据等级、读取路径说明。
# 顺序与用户列表一致，方便报告逐项对照。
STATE_DEFS: tuple[tuple[str, str, Evidence, str], ...] = (
    ("arm_left_injury", "左臂伤", Evidence.CONFIRMED,
     "zone_health g2（bits 4-5）；3=未伤档，<3=受伤档"),
    ("arm_right_injury", "右臂伤", Evidence.CANDIDATE,
     "zone_health g3（bits 6-7）；由单左臂 -49 与双臂 -241 的差集定位"),
    ("leg_left_injury", "左腿伤", Evidence.CANDIDATE,
     "zone_health g4（bits 8-9）；档位与可独立变化已证，左右标签是候选（HD2Runtime 实体顺序）"),
    ("leg_right_injury", "右腿伤", Evidence.CANDIDATE,
     "zone_health g5（bits 10-11）；档位与可独立变化已证，左右标签是候选"),
    ("chest_bleed", "胸伤/流血", Evidence.NONE,
     "没有已证的 active 字段；g0/g1 头/胸归属未定，且部位档位不等于流血状态"),
    ("gas", "毒气", Evidence.NONE,
     "没有已证的 active 字段；Gas/Gas_Confusion 只是本机数据表定义"),
    ("bug_poison", "虫毒", Evidence.NONE,
     "没有已证的 active 字段；Poison/Poison_Heavy/Acid 只是数据表定义"),
    ("fire", "着火", Evidence.NONE,
     "没有已证的 active 字段；Fire/Burning* 只是数据表定义"),
    ("slow", "减速", Evidence.NONE,
     "没有已证的 active 字段；Slowed/FlamerSlowed 只是数据表定义，且禁止用速度变慢推断"),
    ("stun", "眩晕", Evidence.NONE,
     "没有已证的 active 字段；Stun* 只是数据表定义"),
    ("drowning", "溺水", Evidence.NONE,
     "没有已证的 active 字段；Submerged/Choked 只是数据表定义，且禁止用死亡推断"),
    ("stim_heal", "治疗针回血", Evidence.STRONG,
     "num_stims 下降（确认）或 bit26 动作 + 紧接回血（候选）；回血期结束=回满/4 s 上限/代际切换"),
)

STATE_KEYS = tuple(item[0] for item in STATE_DEFS)
STATE_CN = {item[0]: item[1] for item in STATE_DEFS}
STATE_EVIDENCE = {item[0]: item[2] for item in STATE_DEFS}
STATE_PATH = {item[0]: item[3] for item in STATE_DEFS}

# 六组 2 位档位的部位顺序（HD2Runtime 的实体顺序；g0/g1 的标签仍未被本机样本正面确认）。
ZONE_NAMES = ("head", "chest", "arm_left", "arm_right", "leg_left", "leg_right")
ZONE_CN = {
    "head": "头",
    "chest": "胸",
    "arm_left": "左臂",
    "arm_right": "右臂",
    "leg_left": "左腿",
    "leg_right": "右腿",
}
ZONE_INJURY_STATE = {
    "arm_left": "arm_left_injury",
    "arm_right": "arm_right_injury",
    "leg_left": "leg_left_injury",
    "leg_right": "leg_right_injury",
}
# g4/g5 的左右标签只有外部实体顺序支持，本机多份单腿样本只能证明两组独立。
ZONE_CONFIDENCE = {
    "arm_left": Evidence.CONFIRMED,
    "arm_right": Evidence.CANDIDATE,
    "leg_left": Evidence.CANDIDATE,
    "leg_right": Evidence.CANDIDATE,
    "head": Evidence.CANDIDATE,
    "chest": Evidence.CANDIDATE,
}

# 本机数据表（build 26568081）里的 Stim Heal 定义 4 s；Med-Kit/Adreno 的 6 s
# 来自 NarrowHUD 外部资料，本机没有读 armor_set，所以这里只用 4 s 作为上限，
# 并把它标成 config —— 它不是“观测到的效果时长”。
STIM_WINDOW_S = 4.0
# 施针动作（flags[2] bit26 = 0x04000000）到第一段回血的观测间隔上限：4/4 样本的
# 观测跨度是 0.8166 s，真值夹逼 [0.817, 1.050) s；这里取 1.05 s 作为候选条件。
STIM_ACTION_HEAL_WINDOW_S = 1.05


class StateEngineError(ValueError):
    """输入帧不符合本模块的约束。"""


# --------------------------------------------------------------------------- 输入帧

@dataclass(frozen=True)
class Frame:
    """一行 monitor 观测（已经过 schema 校验）的只读视图。

    zone_raw 只在 zone_health_sample 的 baseline/change 或 MARK 的 raw_snapshot
    里出现；zone_reason 在 kind=unavailable 时出现。其余字段缺失一律 None。
    """

    session: str
    seq: int
    generation: int
    t: float | None
    valid: bool
    reason: str | None = None
    hp: float | None = None
    max_hp: float | None = None
    zone_raw: int | None = None
    zone_reason: str | None = None
    num_stims: int | None = None
    flags: tuple[str | None, str | None, str | None] | None = None

    def check(self) -> None:
        if not isinstance(self.session, str) or not self.session:
            raise StateEngineError("session must be a non-empty string")
        if type(self.seq) is not int or self.seq < 0:
            raise StateEngineError("seq must be a non-negative integer")
        if type(self.generation) is not int or self.generation < 0:
            raise StateEngineError("avatar_generation must be a non-negative integer")
        if self.t is not None and not isinstance(self.t, (int, float)):
            raise StateEngineError("t must be a number or None")
        if self.zone_raw is not None:
            if type(self.zone_raw) is not int:
                raise StateEngineError("zone_raw must be an integer or None")
            if not -2147483648 <= self.zone_raw <= 4294967295:
                raise StateEngineError("zone_raw outside 32-bit range")
        if self.num_stims is not None and (type(self.num_stims) is not int or self.num_stims < 0):
            raise StateEngineError("num_stims must be a non-negative integer or None")


def decode_zone(raw: int) -> tuple[int, int, int, int, int, int]:
    """把有符号/无符号 32 位 zone_health 解成六组 2 位档位（g0..g5）。"""

    if type(raw) is not int:
        raise StateEngineError("zone_health must be an integer")
    if raw < 0:
        raw += 4294967296
    if not 0 <= raw <= 0xFFFFFFFF:
        raise StateEngineError("zone_health outside 32-bit range")
    return tuple((raw >> (2 * index)) & 3 for index in range(6))  # type: ignore[return-value]


def flag_bit(flags: tuple[str | None, str | None, str | None] | None, word: int, bit: int) -> bool | None:
    """读三组 64 位 flags 的某一位；word 是 1..3，bit 是 0..63。

    日志里的 16 个十六进制字符是**大端文本**（最左边是最高位），与 NarrowHUD
    的 sub(12,12)/4%2 读法一致。字段缺失或格式不对返回 None，绝不猜 0。
    """

    if flags is None or not 1 <= word <= 3 or not 0 <= bit <= 63:
        return None
    text = flags[word - 1]
    if not isinstance(text, str) or len(text) != 16:
        return None
    try:
        value = int(text, 16)
    except ValueError:
        return None
    return bool((value >> bit) & 1)


# --------------------------------------------------------------------------- 事件与快照

@dataclass(frozen=True)
class StateEvent:
    key: str
    kind: str  # start / end / unknown
    t: float | None
    seq: int
    session: str
    generation: int
    evidence: Evidence
    reason: str
    detail: Mapping[str, object] = field(default_factory=dict)

    @property
    def name_cn(self) -> str:
        return STATE_CN.get(self.key, self.key)

    def as_dict(self) -> dict[str, object]:
        return {
            "state": self.key,
            "name_cn": self.name_cn,
            "event": self.kind,
            "t": self.t,
            "seq": self.seq,
            "session": self.session,
            "avatar_generation": self.generation,
            "evidence": self.evidence.value,
            "reason": self.reason,
            "detail": dict(self.detail),
        }


@dataclass
class StateSnapshot:
    key: str
    value: TriState
    since: float | None
    evidence: Evidence
    reason: str
    detail: dict[str, object] = field(default_factory=dict)

    @property
    def name_cn(self) -> str:
        return STATE_CN.get(self.key, self.key)

    def as_dict(self) -> dict[str, object]:
        return {
            "state": self.key,
            "name_cn": self.name_cn,
            "value": self.value.value,
            "since": self.since,
            "evidence": self.evidence.value,
            "reason": self.reason,
            "detail": dict(self.detail),
        }


# --------------------------------------------------------------------------- 状态机

class NativeStateEngine:
    """把按时间顺序的 Frame 变成 12 项状态与开始/结束事件。

    用法::

        engine = NativeStateEngine()
        for frame in frames:
            for event in engine.feed(frame):
                ...
        snapshots = engine.snapshot()

    重要：``feed`` 必须按日志顺序调用；session/generation 变化由引擎自己发现并重置。
    """

    def __init__(self, *, stim_window_s: float = STIM_WINDOW_S,
                 status_source: StatusSource | None = None) -> None:
        if not 0 < stim_window_s <= 60:
            raise StateEngineError("stim_window_s must be in (0, 60]")
        self.stim_window_s = float(stim_window_s)
        self.status_source: StatusSource = status_source or UnavailableStatusSource()
        if not callable(getattr(self.status_source, "read", None)):
            raise StateEngineError("status_source must provide read(frame)")
        self._states: dict[str, StateSnapshot] = {}
        self._session: str | None = None
        self._generation: int | None = None
        self._last_seq: int | None = None
        self._zone_levels: tuple[int, ...] | None = None
        self._zone_seen = False
        self._prev_stims: int | None = None
        self._prev_bit26: bool | None = None
        self._stim_started: float | None = None
        self._stim_evidence = Evidence.STRONG
        self._stim_last_hp: float | None = None
        self._stim_basis: str | None = None
        self._action_at: float | None = None
        self._last_frame: Frame | None = None
        self._zone_unavailable_reason: str | None = None
        self._external_seen = False
        self._init_states(None, Evidence.NONE, "not_started")

    # -- 初始化/重置 ------------------------------------------------------

    def _init_states(self, since: float | None, evidence: Evidence, reason: str) -> None:
        self._states = {
            key: StateSnapshot(key=key, value=TriState.UNKNOWN, since=since,
                               evidence=evidence if evidence != Evidence.NONE else STATE_EVIDENCE[key],
                               reason=reason)
            for key in STATE_KEYS
        }

    def _events_for_reset(self, frame: Frame, reason: str, *, include_unknown: bool = True) -> list[StateEvent]:
        events: list[StateEvent] = []
        for key in STATE_KEYS:
            state = self._states[key]
            if state.value is TriState.ACTIVE:
                events.append(self._event(key, "end", frame, state.evidence, reason,
                                          {"previous": "active"}))
            if include_unknown:
                # unknown 的项不需要在每次重置时重复报；但角色代际变化要留一条标记。
                events.append(self._event(key, "unknown", frame, STATE_EVIDENCE[key], reason,
                                          {"previous": state.value.value}))
        self._init_states(frame.t, Evidence.NONE, reason)
        return events

    def _begin_session(self, frame: Frame) -> list[StateEvent]:
        self._session = frame.session
        self._generation = frame.generation
        self._prev_stims = None
        self._prev_bit26 = None
        self._stim_started = None
        self._stim_basis = None
        self._stim_last_hp = None
        self._action_at = None
        self._zone_levels = None
        self._zone_seen = False
        self._zone_unavailable_reason = None
        self._external_seen = False
        self._init_states(frame.t, Evidence.NONE, "tracking_started")
        events = [self._event(key, "unknown", frame, STATE_EVIDENCE[key], "no_active_signal")
                  for key in STATE_KEYS if STATE_EVIDENCE[key] is Evidence.NONE]
        events.append(self._event("stim_heal", "unknown", frame, Evidence.STRONG,
                                  "waiting_for_stim_signal"))
        events.append(self._event("arm_left_injury", "unknown", frame, Evidence.CONFIRMED,
                                  "waiting_for_zone_health"))
        events.append(self._event("arm_right_injury", "unknown", frame, Evidence.CANDIDATE,
                                  "waiting_for_zone_health"))
        events.append(self._event("leg_left_injury", "unknown", frame, Evidence.CANDIDATE,
                                  "waiting_for_zone_health"))
        events.append(self._event("leg_right_injury", "unknown", frame, Evidence.CANDIDATE,
                                  "waiting_for_zone_health"))
        return events

    # -- 事件辅助 ---------------------------------------------------------

    def _event(self, key: str, kind: str, frame: Frame, evidence: Evidence, reason: str,
               detail: Mapping[str, object] | None = None) -> StateEvent:
        return StateEvent(key=key, kind=kind, t=frame.t, seq=frame.seq, session=frame.session,
                          generation=frame.generation, evidence=evidence, reason=reason,
                          detail=dict(detail or {}))

    def _set(self, key: str, value: TriState, frame: Frame, evidence: Evidence, reason: str,
             detail: Mapping[str, object] | None = None) -> bool:
        """更新快照并返回是否发生变化（值或原因变化）。"""

        state = self._states[key]
        changed = state.value is not value or state.reason != reason
        if changed:
            self._states[key] = StateSnapshot(key=key, value=value, since=frame.t,
                                              evidence=evidence, reason=reason,
                                              detail=dict(detail or {}))
        else:
            # 值没变也要把新的 detail 与证据留在快照上，便于排查。
            state.detail = dict(detail or state.detail)
            state.evidence = evidence
        return changed

    # -- 主入口 -----------------------------------------------------------

    def feed(self, frame: Frame) -> list[StateEvent]:
        frame.check()
        if self._last_seq is not None and frame.seq <= self._last_seq and frame.session == self._session:
            raise StateEngineError("seq must strictly increase within a session")
        self._last_seq = frame.seq
        self._last_frame = frame

        if self._session is None:
            events = self._begin_session(frame)
        elif frame.session != self._session:
            events = self._events_for_reset(frame, "session_changed", include_unknown=False)
            self._begin_session(frame)
        elif self._generation is not None and frame.generation != self._generation:
            events = self._events_for_reset(frame, "avatar_generation_changed")
            self._generation = frame.generation
            self._zone_levels = None
            self._zone_seen = False
            self._zone_unavailable_reason = None
            self._prev_stims = None
            self._prev_bit26 = None
            self._stim_started = None
            self._stim_last_hp = None
            self._action_at = None
        else:
            events = []

        # 每帧都维护 stim 的计数/动作基线：即使帧无效也要防止把死亡/重生后的
        # 数值跳变当成用针。
        self._update_stim(frame, events)
        self._update_zone(frame, events)
        self._update_components(frame, events)
        self._update_external_status(frame, events)
        return events

    # -- stim -------------------------------------------------------------

    def _update_stim(self, frame: Frame, events: list[StateEvent]) -> None:
        key = "stim_heal"
        stims = frame.num_stims
        bit26 = flag_bit(frame.flags, 2, 26)
        t = frame.t

        used = False
        used_delta = 0
        if stims is not None and self._prev_stims is not None and stims < self._prev_stims:
            used = True
            used_delta = self._prev_stims - stims
        self._prev_stims = stims if stims is not None else self._prev_stims

        # 施针动作（flags[2] bit26）只是候选：单独亮起不能证明打针。这里记录
        # 上升沿，只有紧接一次回血（<= 1.05 s，4/4 观测跨度的上界）才成立；
        # 针数下降才是 strong 证据。
        action_now = bool(bit26)
        action_edge = action_now and self._prev_bit26 is False
        self._prev_bit26 = bit26 if bit26 is not None else self._prev_bit26
        if action_edge and t is not None:
            self._action_at = t

        hp = frame.hp if frame.valid else None
        heal_now = (
            hp is not None
            and self._stim_last_hp is not None
            and hp > self._stim_last_hp
        )
        if hp is not None:
            self._stim_last_hp = hp
        if self._action_at is not None and t is not None and t - self._action_at > STIM_ACTION_HEAL_WINDOW_S:
            self._action_at = None

        starting = False
        if used:
            starting = True
            self._stim_evidence = Evidence.STRONG
            self._stim_basis = "num_stims_decreased"
            self._action_at = None
        elif heal_now and self._action_at is not None and self._states[key].value is not TriState.ACTIVE:
            starting = True
            self._stim_evidence = Evidence.CANDIDATE
            self._stim_basis = "bit26_action_plus_heal"
            self._action_at = None

        if starting:
            if self._states[key].value is not TriState.ACTIVE:
                events.append(self._event(key, "start", frame, self._stim_evidence,
                                          self._stim_basis or "stim_used",
                                          {"num_stims": stims, "used_delta": used_delta,
                                           "bit26": bit26, "hp": frame.hp}))
            self._stim_started = t if t is not None else self._stim_started
            self._set(key, TriState.ACTIVE, frame, self._stim_evidence,
                      self._stim_basis or "stim_used",
                      {"num_stims": stims, "used_delta": used_delta,
                       "bit26": bit26, "hp": frame.hp})

        if not frame.valid:
            # 死亡/退出/字段坏掉：回血状态无法确认，回退 unknown，不能报“结束”。
            if self._states[key].value is not TriState.UNKNOWN:
                self._set(key, TriState.UNKNOWN, frame, self._stim_evidence,
                          frame.reason or "invalid_observation")
                events.append(self._event(key, "unknown", frame, self._stim_evidence,
                                          frame.reason or "invalid_observation"))
            return

        if self._states[key].value is TriState.ACTIVE:
            end_reason: str | None = None
            if hp is not None and frame.max_hp and hp >= frame.max_hp and self._zone_levels is not None \
                    and all(level == 3 for index, level in enumerate(self._zone_levels)
                            if ZONE_NAMES[index] in ZONE_INJURY_STATE):
                end_reason = "recovered_full_health_and_limbs"
            elif self._stim_started is not None and t is not None \
                    and t - self._stim_started >= self.stim_window_s:
                end_reason = "stim_window_elapsed"
            if end_reason is not None:
                events.append(self._event(key, "end", frame, self._stim_evidence, end_reason,
                                          {"hp": frame.hp, "max_hp": frame.max_hp,
                                           "started_at": self._stim_started}))
                self._stim_started = None
                self._stim_basis = None
                self._set(key, TriState.INACTIVE, frame, self._stim_evidence, end_reason)
        elif self._states[key].value is TriState.UNKNOWN \
                and self._stim_started is not None and t is not None \
                and t - self._stim_started >= self.stim_window_s:
            # 回血中途进入死亡/退出/字段坏掉，回退 unknown 后窗口已过：可以确定
            # 这段回血期已经结束，但结束原因不是“回满”，而是“窗口到期（中途失去观测）”。
            reason = "stim_window_elapsed_after_unknown"
            events.append(self._event(key, "end", frame, self._stim_evidence, reason,
                                      {"started_at": self._stim_started}))
            self._stim_started = None
            self._stim_basis = None
            self._set(key, TriState.INACTIVE, frame, self._stim_evidence, reason)

    # -- zone_health ------------------------------------------------------

    def _update_zone(self, frame: Frame, events: list[StateEvent]) -> None:
        if frame.zone_reason is not None:
            # 读失败：四项部位状态全部回退 unknown；不结束受伤，也不清掉上一次档位
            # （一旦下一帧恢复可读，可以判断是 still injured 还是 recovered）。
            reason = "zone_" + frame.zone_reason
            if self._zone_unavailable_reason != reason:
                self._zone_unavailable_reason = reason
                for zone, key in ZONE_INJURY_STATE.items():
                    if self._states[key].value is not TriState.UNKNOWN:
                        self._set(key, TriState.UNKNOWN, frame, ZONE_CONFIDENCE[zone], reason)
                        events.append(self._event(key, "unknown", frame, ZONE_CONFIDENCE[zone], reason))
            return

        if frame.zone_raw is None:
            return

        levels = decode_zone(frame.zone_raw)
        self._zone_unavailable_reason = None
        self._zone_levels = levels
        self._zone_seen = True

        for index, zone in enumerate(ZONE_NAMES):
            key = ZONE_INJURY_STATE.get(zone)
            if key is None:
                continue
            level = levels[index]
            active = level < 3
            evidence = ZONE_CONFIDENCE[zone]
            detail = {"level": level, "raw": frame.zone_raw, "levels": list(levels),
                      "source": "zone_health"}
            current = self._states[key]
            if active:
                if current.value is not TriState.ACTIVE:
                    self._set(key, TriState.ACTIVE, frame, evidence, "zone_level_below_full", detail)
                    events.append(self._event(key, "start", frame, evidence,
                                              "zone_level_below_full", detail))
                else:
                    self._set(key, TriState.ACTIVE, frame, evidence, "zone_level_below_full", detail)
            else:
                if current.value is TriState.ACTIVE:
                    self._set(key, TriState.INACTIVE, frame, evidence, "zone_level_full", detail)
                    events.append(self._event(key, "end", frame, evidence, "zone_level_full", detail))
                elif current.value is TriState.UNKNOWN:
                    self._set(key, TriState.INACTIVE, frame, evidence, "zone_level_full", detail)
                    # 从 unknown 恢复到“满档”不报 start，也不需要 end；留一条 inactive 快照。

    # -- 固定 unknown 项与快照 -------------------------------------------

    def _update_components(self, frame: Frame, events: list[StateEvent]) -> None:
        # chest_bleed/gas/... 没有任何 active 字段：状态永远是 unknown。
        # 只在会话/代际切换时发过 unknown；这里不产生新事件，避免 10 Hz 刷屏。
        for key in STATE_KEYS:
            if STATE_EVIDENCE[key] is not Evidence.NONE:
                continue
            if self._external_seen:
                # The replaceable source owns these keys once it has answered;
                # it must be allowed to preserve active/inactive across frames.
                continue
            detail = {}
            if key == "chest_bleed" and self._zone_levels is not None:
                detail = {"g0": self._zone_levels[0], "g1": self._zone_levels[1],
                          "note": "g0/g1 头/胸归属未定；部位档位也不等于流血"}
            self._set(key, TriState.UNKNOWN, frame, Evidence.NONE, "no_active_signal", detail)

    def _update_external_status(self, frame: Frame, events: list[StateEvent]) -> None:
        """Consume the optional active-status source, fail closed on any gap.

        The default ``UnavailableStatusSource`` returns nothing, so all seven
        keys stay unknown and existing behavior is unchanged.  A source may only
        answer the seven keys; a missing/unknown reading turns an existing
        active/inactive value back to unknown, never into an end.
        """

        try:
            readings = self.status_source.read(frame)
        except Exception:
            readings = {}
        if not isinstance(readings, Mapping):
            readings = {}
        if not readings:
            # The default source is empty.  Do not rewrite the existing
            # no_active_signal reasons, but once a source has answered, its
            # disappearance must turn values unknown (never into an end).
            if not self._external_seen:
                return
            for key in ACTIVE_SOURCE_KEYS:
                current = self._states[key]
                if current.value is not TriState.UNKNOWN:
                    self._set(key, TriState.UNKNOWN, frame, Evidence.NONE,
                              "active_source_unavailable")
                    events.append(self._event(key, "unknown", frame, Evidence.NONE,
                                              "active_source_unavailable"))
            return
        self._external_seen = True

        for key in ACTIVE_SOURCE_KEYS:
            reading = readings.get(key) if isinstance(readings, Mapping) else None
            current = self._states[key]
            if reading is None or reading.value is SourceValue.UNKNOWN:
                reason = (reading.reason if isinstance(reading, SourceReading) and reading.reason
                          else "active_source_unavailable")
                if current.value is not TriState.UNKNOWN or current.reason != reason:
                    self._set(key, TriState.UNKNOWN, frame, Evidence.NONE, reason)
                    if current.value is not TriState.UNKNOWN:
                        events.append(self._event(key, "unknown", frame, Evidence.NONE, reason))
                continue
            if not isinstance(reading, SourceReading):
                continue
            try:
                reading.check()
                evidence = Evidence(reading.evidence)
            except (StateEngineError, ValueError):
                reason = "invalid_source_reading"
                if current.value is not TriState.UNKNOWN:
                    self._set(key, TriState.UNKNOWN, frame, Evidence.NONE, reason)
                    events.append(self._event(key, "unknown", frame, Evidence.NONE, reason))
                continue
            detail = dict(reading.detail)
            detail.update({"source_reason": reading.reason, "source_key": key})
            if reading.started_at is not None:
                detail["source_started_at"] = reading.started_at
            if reading.ends_at is not None:
                detail["source_ends_at"] = reading.ends_at

            if reading.value is SourceValue.ACTIVE:
                if current.value is not TriState.ACTIVE:
                    self._set(key, TriState.ACTIVE, frame, evidence, reading.reason, detail)
                    events.append(self._event(key, "start", frame, evidence, reading.reason, detail))
                else:
                    self._set(key, TriState.ACTIVE, frame, evidence, reading.reason, detail)
            elif reading.value is SourceValue.INACTIVE:
                if current.value is TriState.ACTIVE:
                    self._set(key, TriState.INACTIVE, frame, evidence, reading.reason, detail)
                    events.append(self._event(key, "end", frame, evidence, reading.reason, detail))
                elif current.value is TriState.UNKNOWN:
                    self._set(key, TriState.INACTIVE, frame, evidence, reading.reason, detail)

    def snapshot(self) -> dict[str, dict[str, object]]:
        return {key: self._states[key].as_dict() for key in STATE_KEYS}

    def state(self, key: str) -> StateSnapshot:
        if key not in self._states:
            raise KeyError(key)
        return self._states[key]


# --------------------------------------------------------------------------- 日志 → 帧

def frames_from_records(records: Iterable[Mapping[str, object]]) -> Iterable[Frame]:
    """把 monitor 的 JSON 记录（字典）转成 Frame；坏记录抛 StateEngineError。

    这是 replay/测试共用的薄适配层。字段缺失时按 None 处理；只有 schema 已由
    monitor 校验过的记录才应该传进来。
    """

    for obj in records:
        session = obj.get("session")
        seq = obj.get("seq")
        generation = obj.get("avatar_generation")
        if not isinstance(session, str) or type(seq) is not int or type(generation) is not int:
            raise StateEngineError("record lacks session/seq/avatar_generation")
        zone_raw = None
        zone_reason = None
        sample = obj.get("zone_health_sample")
        if isinstance(sample, dict):
            kind = sample.get("kind")
            if kind in ("baseline", "change"):
                value = sample.get("value")
                if type(value) is int:
                    zone_raw = value
                else:
                    zone_reason = "invalid_value"
            elif kind == "unavailable":
                reason = sample.get("reason")
                zone_reason = reason if isinstance(reason, str) and reason else "unavailable"
        elif "raw_snapshot" in obj and isinstance(obj["raw_snapshot"], dict):
            # MARK 快照：avatar.fields["9d550ad3"].value
            avatar = obj["raw_snapshot"].get("avatar")
            if isinstance(avatar, dict):
                fields = avatar.get("fields")
                if isinstance(fields, dict):
                    entry = fields.get("9d550ad3")
                    if isinstance(entry, dict) and type(entry.get("value")) is int:
                        zone_raw = entry["value"]

        flags = obj.get("flags")
        flags_tuple: tuple[str | None, str | None, str | None] | None = None
        if isinstance(flags, list) and len(flags) == 3:
            flags_tuple = tuple(flags)  # type: ignore[assignment]

        t = obj.get("elapsed_s")
        yield Frame(
            session=session,
            seq=seq,
            generation=generation,
            t=float(t) if isinstance(t, (int, float)) else None,
            valid=obj.get("valid") is True,
            reason=obj.get("reason") if isinstance(obj.get("reason"), str) else None,
            hp=obj.get("hp") if isinstance(obj.get("hp"), (int, float)) else None,
            max_hp=obj.get("max_hp") if isinstance(obj.get("max_hp"), (int, float)) else None,
            zone_raw=zone_raw,
            zone_reason=zone_reason,
            num_stims=obj.get("num_stims") if type(obj.get("num_stims")) is int else None,
            flags=flags_tuple,
        )

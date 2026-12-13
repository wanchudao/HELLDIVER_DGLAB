"""Helldivers 2 Native State Experimental - 离线只读日志监视器（阶段一）。

本文件只做两件事：
1. TailReader：按字节尾读一个只追加的日志文件，输出完整行；
2. Monitor：解析本目录约定的 schema=1 JSON 行，维护 session/seq 基线并渲染状态。

不读取游戏、不加载 Lua、不联网，也不推断治疗、死亡或异常状态。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
from dataclasses import dataclass
from typing import Any, Callable

SCHEMA_VERSION = 1

# 用于判断“同一文件是否被原地截断后又迅速长回”的短锚点。
ANCHOR_BYTES = 32
DEFAULT_MAX_LINE_BYTES = 64 * 1024
DEFAULT_READ_LIMIT = 256 * 1024

# 每个 flags 位置是 64 位，即 16 个十六进制字符（大小写与前导零原样保留）。
_HEX16 = re.compile(r"^[0-9a-fA-F]{16}$")


class TailReader:
    """按字节尾读文件，返回完整行；不做协议解析。

    启动时文件已存在则从 EOF 开始，已有历史被跳过；若 EOF 不在 LF 上，
    先丢弃旧半行的剩余部分直到首个 LF。启动时文件不存在，则文件之后
    第一次出现时从头读取。

    每次 poll 重新打开/关闭文件（Windows 下便于处理替换），单轮最多读
    read_limit 字节。文件身份以打开句柄的 fstat 为准；同一文件变小视为
    截断；同身份且长度未回退时，用偏移前的短锚点发现常见的“原地截断后
    迅速长回”。完全相同的原地改写无法识别，属于已知限制。
    """

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
        read_limit: int = DEFAULT_READ_LIMIT,
    ) -> None:
        if max_line_bytes <= 0:
            raise ValueError("max_line_bytes must be > 0")
        if read_limit <= 0:
            raise ValueError("read_limit must be > 0")
        self.path = os.fspath(path)
        self.max_line_bytes = max_line_bytes
        self.read_limit = read_limit

        # 快照启动时文件是否存在，决定“从尾部”还是“从头”开始。
        # 同时记录构造时的长度：首次 poll 前写入的新行属于启动后的数据，不能当历史跳过。
        try:
            self._start_size: int | None = os.path.getsize(self.path)
        except OSError:
            self._start_size = None
        self._tail_at_start = self._start_size is not None

        self.offset = 0
        self._partial = b""
        self._anchor = b""
        self._skip_to_lf = False
        self._discard_until_lf = False
        self._identity: tuple[int, int] | None = None
        self._started = False

        self.unavailable = False
        self.resets = 0
        self.oversize_lines = 0
        self.last_read_size = 0

    def poll(self) -> list[bytes]:
        """读取当前可读的完整行；打不开文件时返回空列表并保持状态。"""
        self.last_read_size = 0
        try:
            with open(self.path, "rb") as handle:
                stat = os.fstat(handle.fileno())
                identity = self._identity_of(stat)
                if not self._started:
                    self._begin(handle, stat, identity)
                else:
                    self._resync(handle, stat, identity)
                self.unavailable = False
                return self._read_lines(handle)
        except OSError:
            # 文件暂时不存在、被占用或不可读：保留偏移与半行，下次重试。
            self.unavailable = True
            return []

    @staticmethod
    def _identity_of(stat: os.stat_result) -> tuple[int, int] | None:
        inode = getattr(stat, "st_ino", 0)
        if not inode:
            return None
        return (getattr(stat, "st_dev", 0), inode)

    def _begin(self, handle: Any, stat: os.stat_result, identity: tuple[int, int] | None) -> None:
        self._started = True
        self._identity = identity
        self._partial = b""
        self._anchor = b""
        self._skip_to_lf = False
        self._discard_until_lf = False

        if not self._tail_at_start:
            # 启动时没有文件：之后新建的文件按“新日志”从头读。
            self.offset = 0
            return

        size = self._start_size or 0
        if stat.st_size < size:
            # 构造后、首次轮询前文件已被截短/替换：按当前内容从头读。
            size = 0
        self.offset = size
        if size > 0:
            handle.seek(max(0, size - ANCHOR_BYTES))
            anchor = handle.read(ANCHOR_BYTES)
            self._anchor = anchor
            if not anchor.endswith(b"\n"):
                # EOF 处于旧半行中间：后续补完这一行的字节也属于旧历史。
                self._skip_to_lf = True

    def _resync(self, handle: Any, stat: os.stat_result, identity: tuple[int, int] | None) -> None:
        reset = False
        if identity is not None and self._identity is not None and identity != self._identity:
            # 路径已指向另一个文件（替换）。
            reset = True
        elif stat.st_size < self.offset:
            # 同一文件被截短。
            reset = True
        elif self._anchor and self.offset >= len(self._anchor) and stat.st_size >= self.offset:
            handle.seek(self.offset - len(self._anchor))
            if handle.read(len(self._anchor)) != self._anchor:
                # 偏移前的内容变了：同文件截断后已长回旧长度以上。
                reset = True

        if reset:
            self._reset(identity)
        else:
            self._identity = identity

    def _reset(self, identity: tuple[int, int] | None) -> None:
        # 换流时必须清掉半行，绝不能让两份文件的内容拼成一行。
        self.offset = 0
        self._partial = b""
        self._anchor = b""
        self._skip_to_lf = False
        self._discard_until_lf = False
        self._identity = identity
        self.resets += 1

    def _read_lines(self, handle: Any) -> list[bytes]:
        handle.seek(self.offset)
        data = handle.read(self.read_limit)
        self.last_read_size = len(data)
        if not data:
            return []

        self.offset += len(data)
        self._anchor = (self._anchor + data)[-ANCHOR_BYTES:]

        if self._skip_to_lf:
            newline = data.find(b"\n")
            if newline < 0:
                return []
            data = data[newline + 1:]
            self._skip_to_lf = False

        if self._discard_until_lf:
            newline = data.find(b"\n")
            if newline < 0:
                return []
            data = data[newline + 1:]
            self._discard_until_lf = False

        combined = self._partial + data
        self._partial = b""
        parts = combined.split(b"\n")
        tail = parts.pop()

        lines: list[bytes] = []
        for raw in parts:
            if len(raw) > self.max_line_bytes:
                self.oversize_lines += 1
                continue
            if raw.endswith(b"\r"):
                raw = raw[:-1]
            lines.append(raw)

        if len(tail) > self.max_line_bytes:
            # 超长且尚未结束：丢掉整个缓冲区，继续丢弃到下一个 LF 为止。
            self.oversize_lines += 1
            self._discard_until_lf = True
        else:
            self._partial = tail

        return lines


class ProtocolError(ValueError):
    """一行 JSON 不符合 schema=1 协议。"""


@dataclass(frozen=True)
class Observation:
    session: str
    seq: int
    generation: int
    valid: bool
    reason: str | None
    hp: int | float | None
    max_hp: int | float | None
    stamina: int | float | None
    flags: tuple[str | None, str | None, str | None] | None
    # Optional direct stim count (field 5f8eb478). Old logs omit it.
    num_stims: int | None = None
    # 可选：日志里的任务内经过秒数。旧日志可能没有。
    t: float | None = None
    # 可选：zone_health_sample 的原始整数（baseline/change 时出现）。
    zone_raw: int | None = None
    # 可选：zone_health_sample 的读失败原因（unavailable 时出现）。
    zone_reason: str | None = None
    # Chef's finite reading before clamping HP. Older writers omit it.
    hp_raw: int | float | None = None
    # Optional current-weapon state; older logs may contain a legacy Eruptor record.
    weapon: dict[str, Any] | None = None
    # Optional raw posture/motion probe, and MARK-time owned-object roles.
    posture: dict[str, Any] | None = None
    weapon_objects: list[dict[str, Any]] | None = None
    weapon_probe: dict[str, Any] | None = None
    # Dense type-9 sample. Never coerce it to the sparse, 2-bit tier protocol.
    zone_wide: str | None = None


@dataclass(frozen=True)
class Status:
    state: str  # waiting / valid / unknown / stale
    observation: Observation | None = None


def _read_optional_number(obj: dict[str, Any], key: str, *, required: bool) -> int | float | None:
    if key not in obj:
        if required:
            raise ProtocolError(f"missing {key}")
        return None
    value = obj[key]
    if value is None:
        return None
    if type(value) not in (int, float):
        raise ProtocolError(f"{key} must be a number or null")
    if type(value) is float and not math.isfinite(value):
        raise ProtocolError(f"{key} must be finite")
    return value


def _reject_json_constant(name: str) -> Any:
    # 标准 JSON 没有 NaN/Infinity；Python 默认会接受它们，这里整行按坏行拒绝，
    # 避免这些值藏在扩展键里悄悄刷新新鲜度。
    raise ValueError(f"unsupported JSON constant: {name}")


def _parse_flags(value: Any) -> tuple[str | None, str | None, str | None] | None:
    if value is None:
        return None
    if not isinstance(value, list) or len(value) != 3:
        raise ProtocolError("flags must be null or a list of three positions")
    parsed: list[str | None] = []
    for item in value:
        if item is None:
            parsed.append(None)
        elif type(item) is str and _HEX16.fullmatch(item):
            parsed.append(item)
        else:
            raise ProtocolError("flags positions must be 16 hex characters (64-bit) or null")
    return (parsed[0], parsed[1], parsed[2])


WEAPON_LABELS = {
    "eruptor": "ERUPTOR", "ultimatum": "ULTIMATUM",
    "recoilless": "RECOILLESS", "autocannon": "AUTOCANNON",
    "spear": "SPEAR", "airburst": "AIRBURST",
}
EXPERIMENTAL_WEAPONS = {"recoilless", "autocannon", "spear", "airburst"}
CHAMBER_LABELS = {
    "ready": "READY",
    "bolt_cycle_required": "待拉栓",
    "empty": "EMPTY",
    "unknown": "?",
}


def _parse_weapon(value: Any) -> dict[str, Any] | None:
    """Validate optional weapon telemetry, including legacy Eruptor rows.

    It must never invalidate HP: this is a nice-to-have field.
    """
    if not isinstance(value, dict):
        return None
    weapon_type = value.get("type")
    if not isinstance(weapon_type, str) or weapon_type not in WEAPON_LABELS:
        return None
    experimental = value.get("experimental") is True
    if weapon_type in EXPERIMENTAL_WEAPONS:
        if not experimental:
            return None
        raw = value.get("raw_fields")
        fields = {}
        if isinstance(raw, dict):
            for key in ("rounds", "magazines", "reload_stage"):
                item = raw.get(key)
                if type(item) is int and 0 <= item <= 65535:
                    fields[key] = item
            if type(raw.get("chamber_empty")) is bool:
                fields["chamber_empty"] = raw["chamber_empty"]
        return {"type": weapon_type, "capacity": None, "rounds": None,
                "magazines": None, "chamber_empty": None, "chamber_state": "unknown",
                "experimental": True, "raw_fields": fields}
    rounds = value.get("rounds")
    capacity = value.get("capacity")
    chamber = value.get("chamber_empty")
    magazines = value.get("magazines")
    chamber_state = value.get("chamber_state")
    if chamber_state is not None and (
        not isinstance(chamber_state, str) or chamber_state not in CHAMBER_LABELS
        or (weapon_type != "eruptor" and chamber_state == "bolt_cycle_required")
    ):
        chamber_state = "unknown"
    if rounds is None:
        if chamber_state != "unknown":
            return None
    elif type(rounds) is not int or not 0 <= rounds <= 20:
        return None
    if type(capacity) is not int or not 1 <= capacity <= 20:
        return None
    if chamber is not None and type(chamber) is not bool:
        return None
    if magazines is not None and (type(magazines) is not int or not 0 <= magazines <= 20):
        return None
    result = {"type": weapon_type, "capacity": capacity, "rounds": rounds,
              "chamber_empty": chamber, "magazines": magazines}
    if chamber_state is not None:
        result["chamber_state"] = chamber_state
    return result


def format_weapon(value: Any) -> str | None:
    weapon = _parse_weapon(value)
    if weapon is None:
        return None
    if weapon.get("experimental") is True:
        text = f"{WEAPON_LABELS[weapon['type']]} EXPERIMENTAL"
        # Two live GR-8 snapshots on build 26568081 aligned this boolean with
        # loaded -> user-confirmed empty. It does not prove reload readiness
        # or expose the backpack's remaining ammunition.
        if weapon["type"] == "recoilless":
            empty = weapon["raw_fields"].get("chamber_empty")
            if empty is not None:
                text += " 空膛" if empty else " 膛内有弹"
        return text
    state = weapon.get("chamber_state")
    if state is None:
        state = "empty" if weapon["rounds"] == 0 and weapon["chamber_empty"] is True else "unknown"
    rounds = "?" if weapon["rounds"] is None else weapon["rounds"]
    magazines = "" if weapon["magazines"] is None else f" MAGS {weapon['magazines']}"
    return f"{WEAPON_LABELS[weapon['type']]} {rounds}/{weapon['capacity']}{magazines} {CHAMBER_LABELS[state]}"


def _parse_posture(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    out = {}
    for key in ("stance", "motion_mode"):
        item = value.get(key)
        if type(item) is int and 0 <= item <= 20:
            out[key] = item
    aim = value.get("aim")
    if type(aim) in (int, float) and math.isfinite(aim):
        out["aim"] = aim
    return out or None


def _probe_value(value: Any) -> Any:
    if isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict) and value.get("status") == "read":
        return value.get("value")
    return None


def _parse_weapon_objects(value: Any) -> list[dict[str, Any]] | None:
    if not isinstance(value, list):
        return None
    out = []
    for item in value:
        if not isinstance(item, dict):
            continue
        object_id = item.get("id")
        fields = item.get("fields")
        if not isinstance(object_id, str) or not isinstance(fields, dict):
            continue
        clean = {}
        for key, val in fields.items():
            parsed = _probe_value(val)
            if parsed is not None:
                clean[str(key)] = parsed
        out.append({"id": object_id, "fields": clean})
    return out


def _parse_weapon_probe(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    object_id = value.get("id")
    fields = value.get("fields")
    if not isinstance(object_id, str) or not isinstance(fields, dict):
        return None
    clean = {}
    for key, val in fields.items():
        parsed = _probe_value(val)
        if parsed is not None:
            clean[str(key)] = parsed
    return {"id": object_id, "fields": clean}


def parse_observation(obj: Any) -> Observation:
    """检查一行已解码 JSON，成功返回 Observation，失败抛 ProtocolError。"""
    if not isinstance(obj, dict):
        raise ProtocolError("line must be a JSON object")

    schema = obj.get("schema")
    if type(schema) is not int or schema != SCHEMA_VERSION:
        raise ProtocolError("schema must be 1")

    session = obj.get("session")
    if type(session) is not str or not session:
        raise ProtocolError("session must be a non-empty string")

    seq = obj.get("seq")
    if type(seq) is not int or seq < 0:
        raise ProtocolError("seq must be a non-negative integer")

    generation = obj.get("avatar_generation")
    if type(generation) is not int or generation < 0:
        raise ProtocolError("avatar_generation must be a non-negative integer")

    valid = obj.get("valid")
    if type(valid) is not bool:
        raise ProtocolError("valid must be a boolean")

    if "reason" not in obj:
        raise ProtocolError("missing reason")
    reason = obj["reason"]
    if reason is not None and type(reason) is not str:
        raise ProtocolError("reason must be a string or null")
    if not valid and (not isinstance(reason, str) or not reason.strip()):
        raise ProtocolError("invalid observation requires a non-empty reason")

    hp = _read_optional_number(obj, "hp", required=True)
    hp_raw = _read_optional_number(obj, "hp_raw", required=False)
    max_hp = _read_optional_number(obj, "max_hp", required=True)
    stamina = _read_optional_number(obj, "stamina", required=False)
    num_stims = _read_optional_number(obj, "num_stims", required=False)
    if num_stims is not None:
        # A stim count is a whole number; 3.0 is not accepted because it hides a
        # writer bug rather than a real count.
        if type(num_stims) is not int or num_stims < 0:
            raise ProtocolError("num_stims must be a non-negative integer or null")

    if valid:
        if hp is None or max_hp is None:
            raise ProtocolError("valid observation requires hp and max_hp")
        if not max_hp > 0:
            raise ProtocolError("max_hp must be > 0")
        if not 0 <= hp <= max_hp:
            raise ProtocolError("hp must be within 0..max_hp")
        if stamina is not None and not 0 <= stamina <= 1:
            raise ProtocolError("stamina must be within 0..1")
    else:
        # 无效观测一律视为未知：不展示数字，也绝不合成 HP=0。
        hp = None
        max_hp = None
        stamina = None
        num_stims = None

    flags = _parse_flags(obj.get("flags"))
    t = obj.get("elapsed_s")
    if t is not None:
        if type(t) not in (int, float) or not math.isfinite(t):
            raise ProtocolError("elapsed_s must be a finite number or null")
    zone_raw, zone_reason = _parse_zone_sample(obj)
    zone_wide = None
    if valid and "zone_diagnostic" in obj and zone_raw is None:
        diagnostic = obj["zone_diagnostic"]
        if (zone_reason in (None, "zone_format_unverified")
                and isinstance(diagnostic, dict) and diagnostic.get("status") == "read"
                and diagnostic.get("lua_type") == "string"):
            value = diagnostic.get("value")
            # In the observed 6-zone layout the unused high groups stay full.
            # Ignore a zero-filled buffer or a different packing scheme.
            if (isinstance(value, str) and _HEX16.fullmatch(value)
                    and value[:10].lower() == "f" * 10):
                zone_wide = value.lower()
        # A format transition or failed read must also drop cached legacy tiers.
        zone_reason = zone_reason or ("zone_format_unverified" if zone_wide else "invalid_value")
    return Observation(
        session=session,
        seq=seq,
        generation=generation,
        valid=valid,
        reason=reason,
        hp=hp,
        hp_raw=hp_raw,
        max_hp=max_hp,
        stamina=stamina,
        flags=flags,
        num_stims=num_stims,
        t=float(t) if t is not None else None,
        zone_raw=zone_raw,
        zone_reason=zone_reason,
        zone_wide=zone_wide,
        weapon=_parse_weapon(obj.get("weapon")),
        posture=_parse_posture(obj.get("posture")),
        weapon_objects=_parse_weapon_objects(obj.get("weapon_objects")),
        weapon_probe=_parse_weapon_probe(obj.get("weapon_probe")),
    )


def _parse_zone_sample(obj: dict[str, Any]) -> tuple[int | None, str | None]:
    """解析 zone_health_sample 或 MARK 的 raw_snapshot.avatar.fields.9d550ad3。

    只接受整数；读失败返回原因而不是伪造 0。MARK 快照只作为一次性样本，
    与逐样本的 zone_health_sample 使用同一解码路径。
    """

    sample = obj.get("zone_health_sample")
    if isinstance(sample, dict):
        kind = sample.get("kind")
        if kind in ("baseline", "change"):
            value = sample.get("value")
            if type(value) is int and -2147483648 <= value <= 4294967295:
                return value, None
            return None, "invalid_value"
        if kind == "unavailable":
            reason = sample.get("reason")
            if isinstance(reason, str) and reason:
                return None, reason
            return None, "unavailable"
        return None, "invalid_kind"
    raw = obj.get("raw_snapshot")
    if isinstance(raw, dict):
        avatar = raw.get("avatar")
        if isinstance(avatar, dict):
            fields = avatar.get("fields")
            if isinstance(fields, dict):
                entry = fields.get("9d550ad3")
                if isinstance(entry, dict):
                    value = entry.get("value")
                    if type(value) is int and -2147483648 <= value <= 4294967295:
                        return value, None
    return None, None


class Monitor:
    """将 TailReader 的字节行转成状态；同一 session 的 seq 严格递增。"""

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        clock: Callable[[], float] = time.monotonic,
        stale_s: float = 2.0,
        max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
        read_limit: int = DEFAULT_READ_LIMIT,
    ) -> None:
        if not math.isfinite(stale_s) or stale_s <= 0:
            raise ValueError("stale_s must be a finite number > 0")
        self.reader = TailReader(path, max_line_bytes=max_line_bytes, read_limit=read_limit)
        self._clock = clock
        self.stale_s = stale_s

        self.bad_lines = 0
        self.duplicates = 0
        self._new: list[Observation] = []
        self._reset_baseline()

    @property
    def oversize_lines(self) -> int:
        return self.reader.oversize_lines

    def _reset_baseline(self) -> None:
        self._session: str | None = None
        self._generation: int | None = None
        self._last_seq: int | None = None
        self._observation: Observation | None = None
        self._last_accept: float | None = None
        self._new = []

    def take_new(self) -> list[Observation]:
        """返回自上次调用以来新接受的观测（按日志顺序），供状态机消费。"""

        new = self._new
        self._new = []
        return new

    def poll(self) -> Status:
        resets_before = self.reader.resets
        lines = self.reader.poll()
        if self.reader.resets != resets_before:
            # 文件截断/替换后，旧 session 的 seq 门限不再适用。
            self._reset_baseline()

        for raw in lines:
            self._consume(raw)
        return self._status()

    def _consume(self, raw: bytes) -> None:
        try:
            obj = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
            observation = parse_observation(obj)
        except (UnicodeDecodeError, ValueError, RecursionError):
            # 坏行包括：非法 UTF-8/JSON、超长整数（ValueError）、非标准
            # NaN/Infinity，以及 ProtocolError（ValueError 子类）。
            self.bad_lines += 1
            return

        # seq 门限只按 session 比较：同一 session 内 avatar_generation 变化
        # 不重置递增要求，避免换角色后重复/倒序的旧 seq 再次被接受。
        same_session = self._session is not None and observation.session == self._session
        if same_session and self._last_seq is not None and observation.seq <= self._last_seq:
            # 重复或倒序：不更新基线，也不刷新新鲜度。
            self.duplicates += 1
            return

        # 新 session 视为基线切换；同一 session 内只更新 generation。无效观测同样可前进 seq。
        self._session = observation.session
        self._generation = observation.generation
        self._last_seq = observation.seq
        self._observation = observation
        self._last_accept = self._clock()
        self._new.append(observation)

    def _status(self) -> Status:
        if self._last_accept is None or self._observation is None:
            return Status("waiting")
        if self._clock() - self._last_accept > self.stale_s:
            # 过期时不携带旧观测，避免重复展示上一血量。
            return Status("stale")
        state = "valid" if self._observation.valid else "unknown"
        return Status(state, self._observation)


def _format_number(value: int | float | None) -> str:
    if value is None:
        return "unknown"
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return repr(value)
    return str(value)


def render(status: Status) -> str:
    """把状态渲染成单行文本；stale 时绝不附带旧血量。"""
    if status.state in ("waiting", "stale"):
        return f"state={status.state}"

    observation = status.observation
    if observation is None:  # 防御性兜底，正常不会发生
        return "state=waiting"

    parts = [
        f"state={status.state}",
        f"session={json.dumps(observation.session, ensure_ascii=False)}",
        f"seq={observation.seq}",
        f"gen={observation.generation}",
    ]
    if observation.valid:
        parts.extend(
            [
                f"hp={_format_number(observation.hp)}",
                f"max_hp={_format_number(observation.max_hp)}",
                f"stamina={_format_number(observation.stamina)}",
            ]
        )
        if observation.num_stims is not None:
            parts.append(f"stims={observation.num_stims}")
    else:
        parts.append(f"reason={json.dumps(observation.reason, ensure_ascii=False)}")

    if observation.flags is not None:
        parts.append(
            "flags=" + ",".join("null" if item is None else item for item in observation.flags)
        )
    if observation.zone_raw is not None:
        parts.append(f"zone={observation.zone_raw}")
    elif observation.zone_reason is not None:
        parts.append(f"zone=unavailable:{observation.zone_reason}")
    return " ".join(parts)


def observation_frame(observation: Observation):
    """把 monitor 观测转成 state_engine.Frame（同一份 schema，不另建协议）。"""

    from state_engine import Frame

    return Frame(
        session=observation.session,
        seq=observation.seq,
        generation=observation.generation,
        t=observation.t,
        valid=observation.valid,
        reason=observation.reason,
        hp=observation.hp,
        max_hp=observation.max_hp,
        zone_raw=observation.zone_raw,
        zone_reason=observation.zone_reason,
        num_stims=observation.num_stims,
        flags=observation.flags,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="只读 Helldivers 2 原生状态日志监视器")
    parser.add_argument("--path", required=True, help="被监视的 .log 文件")
    parser.add_argument("--interval", type=float, default=0.2, help="轮询间隔秒，默认 0.2")
    parser.add_argument("--stale-s", type=float, default=2.0, help="无新观测多久后标记 stale，默认 2 秒")
    parser.add_argument("--states", action="store_true",
                        help="同时回放 12 项状态（只读；无证据项保持 unknown）")
    args = parser.parse_args(argv)

    if not math.isfinite(args.interval) or args.interval <= 0:
        parser.error("--interval must be a finite number > 0")
    if not math.isfinite(args.stale_s) or args.stale_s <= 0:
        parser.error("--stale-s must be a finite number > 0")

    monitor = Monitor(args.path, stale_s=args.stale_s)
    engine = None
    if args.states:
        from state_engine import NativeStateEngine

        engine = NativeStateEngine()
    last_line: str | None = None
    last_states: str | None = None
    try:
        while True:
            status = monitor.poll()
            if engine is not None:
                for observation in monitor.take_new():
                    for event in engine.feed(observation_frame(observation)):
                        print("state_event " + json.dumps(event.as_dict(), ensure_ascii=False, sort_keys=True),
                              flush=True)
                snapshot = engine.snapshot()
                states_line = " ".join(
                    f"{item['name_cn']}={item['value']}" for item in snapshot.values()
                )
                if states_line != last_states:
                    print("states " + states_line, flush=True)
                    last_states = states_line
            line = render(status)
            if line != last_line:
                print(line, flush=True)
                last_line = line
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())

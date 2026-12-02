"""Read one optional, independently refreshed local data source."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
from pathlib import Path
import re


_ID = re.compile(r"[a-z][a-z0-9_]{0,47}")
_FILE_LIMIT = 16 * 1024
_FIELD_TYPES = {"integer", "number", "boolean", "text"}


def _read_object(path: Path) -> dict:
    with path.open("rb") as stream:
        data = stream.read(_FILE_LIMIT + 1)
    if len(data) > _FILE_LIMIT:
        raise ValueError("JSON 文件超过 16 KiB")
    result = json.loads(data.decode("utf-8-sig"))
    if not isinstance(result, dict) or type(result.get("schema")) is not int or result["schema"] != 1:
        raise ValueError("需要 schema 为 1 的 JSON 对象")
    return result


def _short_text(value, limit: int) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= limit
            and value == value.strip() and value.isprintable())


@dataclass(frozen=True)
class SourceField:
    label: str
    kind: str
    unit: str = ""

    def read(self, value):
        if self.kind == "integer" and type(value) is int:
            return value
        if self.kind == "number" and (type(value) is int or
                                      type(value) is float and math.isfinite(value)):
            return value
        if self.kind == "boolean" and type(value) is bool:
            return value
        if self.kind == "text" and _short_text(value, 64):
            return value
        return None


@dataclass(frozen=True)
class SourceManifest:
    source_id: str
    name: str
    snapshot_path: Path
    fields: dict[str, SourceField]
    stale_after_s: float


def load_manifest(path: Path) -> SourceManifest:
    document = _read_object(path)
    source_id = document.get("id")
    name = document.get("name")
    snapshot = document.get("snapshot")
    timeout = document.get("stale_after_s", 1.0)
    fields = document.get("fields")
    if not isinstance(source_id, str) or not _ID.fullmatch(source_id) or not _short_text(name, 48):
        raise ValueError("自定义来源需要有效的 id 和显示名称")
    if (not isinstance(snapshot, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}\.json", snapshot)
            or snapshot.casefold() == path.name.casefold()):
        raise ValueError("snapshot 必须是同目录下独立的 .json 文件名")
    if type(timeout) not in (int, float) or not 0.25 <= timeout <= 5:
        raise ValueError("stale_after_s 必须在 0.25 至 5 秒之间")
    if not isinstance(fields, dict) or not 1 <= len(fields) <= 32:
        raise ValueError("自定义来源需要 1 至 32 个字段")
    parsed = {}
    for key, description in fields.items():
        if not _ID.fullmatch(key) or not isinstance(description, dict):
            raise ValueError(f"字段定义无效：{key}")
        label = description.get("label")
        kind = description.get("type")
        unit = description.get("unit", "")
        if (not _short_text(label, 32) or not isinstance(kind, str) or kind not in _FIELD_TYPES
                or (unit != "" and not _short_text(unit, 12))):
            raise ValueError(f"字段标签、类型或单位无效：{key}")
        parsed[key] = SourceField(label, kind, unit)
    return SourceManifest(source_id, name, path.with_name(snapshot), parsed, float(timeout))


@dataclass(frozen=True)
class SourceSample:
    status: str
    values: dict[str, int | float | bool | str | None] = field(default_factory=dict)
    run: str | None = None
    seq: int | None = None


class CustomDataSource:
    def __init__(self, manifest: SourceManifest) -> None:
        self.manifest = manifest
        self._last_key = None
        self._accepted_at = None
        self.sample = SourceSample("waiting")
        # Data already on disk when the session starts is a baseline.
        try:
            self._last_key, _ = self._read_snapshot()
        except (OSError, ValueError, RecursionError):
            pass

    def _read_snapshot(self) -> tuple[tuple[str, int], dict]:
        row = _read_object(self.manifest.snapshot_path)
        run = row.get("run")
        seq = row.get("seq")
        values = row.get("values")
        if (row.get("source") != self.manifest.source_id or not _short_text(run, 64)
                or type(seq) is not int or not 0 <= seq < 2**63 or not isinstance(values, dict)):
            raise ValueError("自定义读数的来源、运行标识、序号或字段无效")
        return (run, seq), values

    def poll(self, now: float) -> SourceSample:
        try:
            key, values = self._read_snapshot()
        except FileNotFoundError:
            return self._clear("waiting" if self._last_key is None else "unavailable")
        except OSError:
            return self._clear("unavailable")
        except (ValueError, RecursionError):
            return self._clear("invalid")

        if self._last_key is not None and key[0] == self._last_key[0] and key[1] < self._last_key[1]:
            return self._clear("invalid")
        if key != self._last_key:
            self._last_key = key
            self._accepted_at = now
            self.sample = SourceSample(
                "ready", {name: field.read(values.get(name)) for name, field in self.manifest.fields.items()},
                run=key[0], seq=key[1],
            )
        elif self._accepted_at is not None and now - self._accepted_at >= self.manifest.stale_after_s:
            return self._clear("stale")
        return self.sample

    def _clear(self, status: str) -> SourceSample:
        self._accepted_at = None
        self.sample = SourceSample(status)
        return self.sample

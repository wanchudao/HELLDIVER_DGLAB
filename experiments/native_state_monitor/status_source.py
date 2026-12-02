"""Read-only active-status source adapters for the Native State engine.

The existing engine reads ``zone_health``, ``num_stims`` and the stim action bit.
Those cover only five of the twelve requested states.  The seven active statuses
(chest bleed, gas, bug poison, fire, slow, stun, drowning) have no verified
current-build Chef field.  This module adds a *replaceable* boundary so a future
authorized source can be attached without weakening fail-closed semantics.

What is implemented here:

* ``StatusSource``: a small protocol.  A source returns readings only for the
  seven active-status keys; anything it omits stays ``unknown``.
* ``UnavailableStatusSource``: the default.  It never reports active/inactive.
* ``FixtureStatusSource``: deliberate test-only source; it is not used by the
  CLI and makes no claim about the current game.
* ``StrictJsonDumpStatusSource``: parses a *pre-recorded, explicitly authorized
  dump*.  It does not open, attach to, read or write a game process.  It refuses
  wrong builds/hashes, missing complete-snapshot provenance, unsorted samples,
  status names instead of normalized target keys, incomplete raw entries, and
  active/target/raw inconsistencies.  A real dump must declare a raw-snapshot
  digest and an explicit per-target mapping with evidence; without them it
  cannot produce active/inactive readings.

No HP delta, heal-after-stim, movement speed, static status table, old-build
address, or guessed status name/id is accepted as a source reading.  In
particular, ``Bleed`` is not automatically chest bleed, and ``Choked`` /
``Submerged`` are not automatically drowning.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Mapping, Protocol


# The seven keys the external source may answer.  The five zone/stim keys remain
# owned by state_engine and must not be overridden here.
ACTIVE_SOURCE_KEYS: tuple[str, ...] = (
    "chest_bleed",
    "gas",
    "bug_poison",
    "fire",
    "slow",
    "stun",
    "drowning",
)

# Full 12-item coverage map, kept independent of state_engine to avoid a cycle.
SOURCE_COVERAGE: Mapping[str, str] = {
    "arm_left_injury": "zone_health",
    "arm_right_injury": "zone_health",
    "leg_left_injury": "zone_health",
    "leg_right_injury": "zone_health",
    "chest_bleed": "active_status_source",
    "gas": "active_status_source",
    "bug_poison": "active_status_source",
    "fire": "active_status_source",
    "slow": "active_status_source",
    "stun": "active_status_source",
    "drowning": "active_status_source",
    "stim_heal": "num_stims+flags",
}

DUMP_SCHEMA = "native_state/active_status_dump/v2"
DUMP_SOURCE = "authorized_offline_dump"
PROVENANCE_KIND = "authorized_current_build_dump"
CURRENT_BUILD = "26568081"

# Never inferred from a status name.  A dump must provide an explicit mapping
# with evidence for each target key; this tuple is only the fixed coverage set.
UNVERIFIED_NAME_NOTE = (
    "Bleed != chest_bleed; Choked/Submerged != drowning; Gas/Gas_Confusion, "
    "Poison/Poison_Heavy, Fire/Burning*, Slowed/FlamerSlowed and Stun* are "
    "source candidates, not target-state names."
)

ALLOWED_EVIDENCE = ("confirmed", "strong", "candidate")


class StatusSourceError(ValueError):
    """The source cannot be trusted; callers must stay unknown."""


class SourceValue(str, Enum):
    ACTIVE = "active"
    INACTIVE = "inactive"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class SourceReading:
    """One source's answer for one of the seven active-status keys.

    ``evidence`` may be ``confirmed``/``strong``/``candidate`` only; a source
    that cannot name its evidence must return ``unknown`` or raise.  ``detail``
    is copied into the event/snapshot for provenance.
    """

    key: str
    value: SourceValue
    reason: str
    evidence: str = "none"
    started_at: float | None = None
    ends_at: float | None = None
    detail: Mapping[str, object] = field(default_factory=dict)

    def check(self) -> None:
        if self.key not in ACTIVE_SOURCE_KEYS:
            raise StatusSourceError(f"source may not answer {self.key!r}")
        if not isinstance(self.reason, str) or not self.reason:
            raise StatusSourceError("reading needs a non-empty reason")
        if self.evidence not in ALLOWED_EVIDENCE + ("none",):
            raise StatusSourceError(f"invalid evidence {self.evidence!r}")
        if self.value is not SourceValue.UNKNOWN and self.evidence not in ALLOWED_EVIDENCE:
            raise StatusSourceError("active/inactive needs confirmed/strong/candidate evidence")
        for value in (self.started_at, self.ends_at):
            if value is not None and not isinstance(value, (int, float)):
                raise StatusSourceError("timestamps must be numeric or None")


class StatusSource(Protocol):
    def read(self, frame: object) -> Mapping[str, SourceReading]:
        """Return readings for a subset of ACTIVE_SOURCE_KEYS.

        A missing key means unknown for this frame.  Raising is not allowed to
        become active; the engine treats an exception as no readings.
        """


class UnavailableStatusSource:
    """Default source: no active-status read path exists in this build."""

    def read(self, frame: object) -> Mapping[str, SourceReading]:
        return {}


class FixtureStatusSource:
    """Test-only source.  Never wire this into monitor/replay production paths."""

    def __init__(self, readings: Mapping[str, SourceReading]) -> None:
        self._readings = dict(readings)

    def read(self, frame: object) -> Mapping[str, SourceReading]:
        return dict(self._readings)


class StrictJsonDumpStatusSource:
    """Read a complete, pre-recorded dump with explicit provenance and mapping.

    The dump format is deliberately larger than a boolean list: it must contain
    a complete owner snapshot, raw status entries, a per-target raw-id mapping
    with evidence, and a raw-snapshot digest.  This prevents an arbitrary JSON
    object or a lone boolean from being treated as a current game reading.

    Required top-level fields::

        schema: "native_state/active_status_dump/v2"
        build: "26568081"
        source: "authorized_offline_dump"
        complete_snapshot: true
        owner_id: non-negative integer
        avatar_generation: non-negative integer
        session_id: non-empty string
        raw_snapshot_sha256: 64 hex chars
        provenance: {
            kind: "authorized_current_build_dump",
            tool, run_id, captured_at: non-empty strings,
            build: expected build,
            game_exe_sha256, game_dll_sha256: 64 hex chars,
            layout_verified: true,
            complete_snapshot: true,
            normalizer, mapping_verified_by: non-empty strings,
            mapping_evidence: non-empty string
        }
        mapping: {target_key: {ids: [raw int ids], verified: true, evidence: str}}
                 for all seven target keys
        samples: [{
            t, seq, complete: true,
            owner_id, avatar_generation, session_id (must match top level),
            active: [normalized target keys],
            raw_entries: [{id:int, on:bool, ends:number, clock:number}, ...]
        }]
        valid_until: optional number >= last t; default last t

    The digest covers the identity plus the complete sample list; it is an
    integrity check, not a cryptographic attestation of who captured the dump.
    """

    def __init__(
        self,
        payload: Mapping[str, Any],
        *,
        expected_build: str = CURRENT_BUILD,
        expected_exe_sha256: str | None = None,
    ) -> None:
        if not isinstance(payload, Mapping):
            raise StatusSourceError("payload must be a mapping")
        if payload.get("schema") != DUMP_SCHEMA:
            raise StatusSourceError("wrong dump schema")
        if payload.get("build") != expected_build:
            raise StatusSourceError("dump build does not match current build")
        if payload.get("source") != DUMP_SOURCE:
            raise StatusSourceError("dump source is not authorized_offline_dump")
        if payload.get("complete_snapshot") is not True:
            raise StatusSourceError("dump is not declared complete")

        provenance = payload.get("provenance")
        if not isinstance(provenance, Mapping):
            raise StatusSourceError("dump lacks provenance")
        for key in ("tool", "run_id", "captured_at", "normalizer", "mapping_verified_by",
                    "mapping_evidence"):
            if not isinstance(provenance.get(key), str) or not provenance[key]:
                raise StatusSourceError(f"provenance lacks {key}")
        if provenance.get("kind") != PROVENANCE_KIND:
            raise StatusSourceError("wrong provenance kind")
        if provenance.get("build") != expected_build:
            raise StatusSourceError("provenance build mismatch")
        if provenance.get("layout_verified") is not True:
            raise StatusSourceError("provenance lacks layout verification")
        if provenance.get("complete_snapshot") is not True:
            raise StatusSourceError("provenance is not complete")
        exe_sha = provenance.get("game_exe_sha256")
        dll_sha = provenance.get("game_dll_sha256")
        if not _is_sha256(exe_sha) or not _is_sha256(dll_sha):
            raise StatusSourceError("provenance lacks executable/game.dll sha256")
        if expected_exe_sha256 is not None and exe_sha != expected_exe_sha256:
            raise StatusSourceError("provenance executable hash does not match local build")

        owner_id = payload.get("owner_id")
        generation = payload.get("avatar_generation")
        session_id = payload.get("session_id")
        if type(owner_id) is not int or owner_id < 0:
            raise StatusSourceError("owner_id must be a non-negative integer")
        if type(generation) is not int or generation < 0:
            raise StatusSourceError("avatar_generation must be a non-negative integer")
        if not isinstance(session_id, str) or not session_id:
            raise StatusSourceError("session_id must be a non-empty string")

        mapping = _validate_mapping(payload.get("mapping"))
        raw_samples = payload.get("samples")
        if not isinstance(raw_samples, list) or not raw_samples:
            raise StatusSourceError("dump has no samples")

        samples: list[tuple[float, frozenset[str], int]] = []
        last_t: float | None = None
        last_seq: int | None = None
        for index, sample in enumerate(raw_samples):
            if not isinstance(sample, Mapping):
                raise StatusSourceError(f"sample {index} is not a mapping")
            if sample.get("complete") is not True:
                raise StatusSourceError(f"sample {index} is not complete")
            t = sample.get("t")
            if not _number(t) or not _finite(t):
                raise StatusSourceError(f"sample {index} has invalid t")
            if last_t is not None and float(t) <= last_t:
                raise StatusSourceError("sample times must strictly increase")
            last_t = float(t)
            seq = sample.get("seq")
            if type(seq) is not int or seq < 0:
                raise StatusSourceError(f"sample {index} has invalid seq")
            if last_seq is not None and seq <= last_seq:
                raise StatusSourceError("sample seq must strictly increase")
            last_seq = seq
            if sample.get("owner_id") != owner_id or sample.get("avatar_generation") != generation \
                    or sample.get("session_id") != session_id:
                raise StatusSourceError(f"sample {index} identity mismatch")
            active_raw = sample.get("active")
            if not isinstance(active_raw, list) or not all(isinstance(x, str) for x in active_raw):
                raise StatusSourceError(f"sample {index} active must be a string list")
            active: set[str] = set()
            for key in active_raw:
                if key not in ACTIVE_SOURCE_KEYS:
                    raise StatusSourceError(
                        f"sample {index} uses unnormalized/unknown target {key!r}; "
                        "status names are not accepted")
                if key in active:
                    raise StatusSourceError(f"sample {index} duplicates target {key!r}")
                active.add(key)
            raw_entries = sample.get("raw_entries")
            if not isinstance(raw_entries, list):
                raise StatusSourceError(f"sample {index} lacks raw_entries")
            by_id: dict[int, bool] = {}
            for entry in raw_entries:
                if not isinstance(entry, Mapping):
                    raise StatusSourceError(f"sample {index} raw entry is not a mapping")
                rid = entry.get("id")
                on = entry.get("on")
                if type(rid) is not int or rid < 0 or type(on) is not bool:
                    raise StatusSourceError(f"sample {index} raw entry id/on invalid")
                if rid in by_id:
                    raise StatusSourceError(f"sample {index} duplicates raw id {rid}")
                if not _number(entry.get("ends")) or not _finite(entry.get("ends")):
                    raise StatusSourceError(f"sample {index} raw entry ends invalid")
                if not _number(entry.get("clock")) or not _finite(entry.get("clock")):
                    raise StatusSourceError(f"sample {index} raw entry clock invalid")
                by_id[rid] = on
            # A complete snapshot must be internally consistent: every target's
            # mapped raw entries say active iff the normalized active list says so.
            for key in ACTIVE_SOURCE_KEYS:
                ids = mapping[key]
                raw_on = any(by_id.get(rid) is True for rid in ids)
                if raw_on != (key in active):
                    raise StatusSourceError(
                        f"sample {index} target/raw mismatch for {key}")
            samples.append((float(t), frozenset(active), seq))

        digest_payload = {
            "owner_id": owner_id,
            "avatar_generation": generation,
            "session_id": session_id,
            "samples": raw_samples,
        }
        expected_digest = payload.get("raw_snapshot_sha256")
        if not _is_sha256(expected_digest):
            raise StatusSourceError("raw_snapshot_sha256 must be 64 hex chars")
        actual_digest = hashlib.sha256(_canonical(digest_payload)).hexdigest()
        if actual_digest.lower() != expected_digest.lower():
            raise StatusSourceError("raw snapshot digest mismatch")

        valid_until = payload.get("valid_until")
        if valid_until is None:
            valid_until = samples[-1][0]
        if not _number(valid_until) or not _finite(valid_until):
            raise StatusSourceError("valid_until must be finite")
        if float(valid_until) < samples[-1][0]:
            raise StatusSourceError("valid_until is before the last sample")
        self._valid_until = float(valid_until)
        self._samples = samples
        self._mapping = mapping
        self._provenance = {
            "source": DUMP_SOURCE,
            "build": payload["build"],
            "game_exe_sha256": exe_sha,
            "game_dll_sha256": dll_sha,
            "captured_at": provenance["captured_at"],
            "layout_verified": True,
            "complete_snapshot": True,
            "tool": provenance["tool"],
            "run_id": provenance["run_id"],
            "normalizer": provenance["normalizer"],
            "mapping_verified_by": provenance["mapping_verified_by"],
            "mapping_evidence": provenance["mapping_evidence"],
            "raw_snapshot_sha256": actual_digest,
        }

    @classmethod
    def from_path(
        cls,
        path: str | Path,
        *,
        expected_build: str = CURRENT_BUILD,
        expected_exe_sha256: str | None = None,
    ) -> "StrictJsonDumpStatusSource":
        try:
            payload = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise StatusSourceError(f"cannot read dump: {exc}") from exc
        return cls(payload, expected_build=expected_build, expected_exe_sha256=expected_exe_sha256)

    @property
    def provenance(self) -> Mapping[str, object]:
        return dict(self._provenance)

    def read(self, frame: object) -> Mapping[str, SourceReading]:
        t = getattr(frame, "t", None)
        if not isinstance(t, (int, float)) or isinstance(t, bool):
            return {}
        if float(t) > self._valid_until:
            return {}
        # latest sample at or before t; no extrapolation past the validity window
        chosen = None
        for sample_t, keys, _seq in self._samples:
            if float(t) < sample_t:
                break
            chosen = (sample_t, keys)
        if chosen is None:
            return {}
        sample_t, keys = chosen
        readings: dict[str, SourceReading] = {}
        for key in ACTIVE_SOURCE_KEYS:
            active = key in keys
            readings[key] = SourceReading(
                key=key,
                value=SourceValue.ACTIVE if active else SourceValue.INACTIVE,
                reason="dump_status_active" if active else "dump_status_absent",
                evidence="candidate",
                detail={"source_sample_t": sample_t, **self._provenance},
            )
        return readings


def _validate_mapping(value: object) -> dict[str, tuple[int, ...]]:
    if not isinstance(value, Mapping):
        raise StatusSourceError("dump lacks explicit target mapping")
    if set(value) != set(ACTIVE_SOURCE_KEYS):
        raise StatusSourceError("mapping must cover exactly the seven target keys")
    out: dict[str, tuple[int, ...]] = {}
    for key in ACTIVE_SOURCE_KEYS:
        item = value[key]
        if not isinstance(item, Mapping):
            raise StatusSourceError(f"mapping {key} is not a mapping")
        if item.get("verified") is not True:
            raise StatusSourceError(f"mapping {key} is not verified")
        evidence = item.get("evidence")
        if not isinstance(evidence, str) or not evidence:
            raise StatusSourceError(f"mapping {key} lacks evidence")
        ids = item.get("ids")
        if not isinstance(ids, list) or not ids or not all(type(x) is int and x >= 0 for x in ids):
            raise StatusSourceError(f"mapping {key} ids invalid")
        if len(set(ids)) != len(ids):
            raise StatusSourceError(f"mapping {key} has duplicate ids")
        out[key] = tuple(ids)
    return out


def _canonical(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(
        c in "0123456789abcdefABCDEF" for c in value)


def _number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _finite(value: object) -> bool:
    try:
        number = float(value)
        return number == number and abs(number) != float("inf")
    except (TypeError, ValueError):
        return False


def validate_source_reading(reading: SourceReading) -> SourceReading:
    reading.check()
    return reading

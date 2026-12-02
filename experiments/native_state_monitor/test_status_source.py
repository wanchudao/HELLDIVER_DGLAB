"""Fail-closed tests for the replaceable active-status source adapter.

Synthetic complete dumps are used only to exercise schema/gating/start/end
logic.  They are not a current-build status read.  The default engine source is
`UnavailableStatusSource`, so all seven active statuses stay unknown.
"""

from __future__ import annotations

import hashlib
import json
import unittest
from pathlib import Path

from state_engine import Evidence, Frame, NativeStateEngine, STATE_KEYS, TriState
from status_source import (
    ACTIVE_SOURCE_KEYS,
    CURRENT_BUILD,
    DUMP_SCHEMA,
    DUMP_SOURCE,
    PROVENANCE_KIND,
    SOURCE_COVERAGE,
    FixtureStatusSource,
    SourceReading,
    SourceValue,
    StatusSourceError,
    StrictJsonDumpStatusSource,
    UnavailableStatusSource,
)


def frame(seq: int, t: float, *, hp: float = 100.0, zone: int = -1,
          session: str = "s", generation: int = 0) -> Frame:
    return Frame(session=session, seq=seq, generation=generation, t=t, valid=True,
                 hp=hp, max_hp=100.0, zone_raw=zone, num_stims=4)


def target_mapping():
    return {
        key: {"ids": [index], "verified": True, "evidence": f"fixture mapping {key}"}
        for index, key in enumerate(ACTIVE_SOURCE_KEYS, 1)
    }


def strict_payload(samples, *, mapping=None, valid_until=None, **overrides):
    mapping = mapping or target_mapping()
    owner_id, generation, session_id = 123, 4, "fixture-session"
    prepared = []
    for seq, sample in enumerate(samples, 1):
        active = list(sample["active"])
        raw_entries = []
        for key in ACTIVE_SOURCE_KEYS:
            for rid in mapping[key]["ids"]:
                raw_entries.append({"id": rid, "on": key in active,
                                    "ends": 10.0 + rid, "clock": 1.0})
        prepared.append({
            "t": sample["t"],
            "seq": sample.get("seq", seq),
            "complete": True,
            "owner_id": owner_id,
            "avatar_generation": generation,
            "session_id": session_id,
            "active": active,
            "raw_entries": raw_entries,
        })
    digest_payload = {"owner_id": owner_id, "avatar_generation": generation,
                      "session_id": session_id, "samples": prepared}
    digest = hashlib.sha256(json.dumps(digest_payload, ensure_ascii=False, sort_keys=True,
                                       separators=(",", ":")).encode("utf-8")).hexdigest()
    data = {
        "schema": DUMP_SCHEMA,
        "build": CURRENT_BUILD,
        "source": DUMP_SOURCE,
        "complete_snapshot": True,
        "owner_id": owner_id,
        "avatar_generation": generation,
        "session_id": session_id,
        "raw_snapshot_sha256": digest,
        "provenance": {
            "kind": PROVENANCE_KIND,
            "tool": "fixture-tool",
            "run_id": "fixture-run",
            "captured_at": "2026-11-15T00:00:00+08:00",
            "build": CURRENT_BUILD,
            "game_exe_sha256": "a" * 64,
            "game_dll_sha256": "b" * 64,
            "layout_verified": True,
            "complete_snapshot": True,
            "normalizer": "fixture-normalizer",
            "mapping_verified_by": "fixture-test",
            "mapping_evidence": "synthetic only",
        },
        "mapping": mapping,
        "samples": prepared,
    }
    if valid_until is not None:
        data["valid_until"] = valid_until
    data.update(overrides)
    return data


class SchemaTests(unittest.TestCase):
    def test_coverage_is_exactly_the_twelve_engine_keys(self) -> None:
        self.assertEqual(set(SOURCE_COVERAGE), set(STATE_KEYS))
        self.assertEqual(len(ACTIVE_SOURCE_KEYS), 7)
        self.assertEqual(set(ACTIVE_SOURCE_KEYS),
                         {key for key, path in SOURCE_COVERAGE.items()
                          if path == "active_status_source"})

    def test_schema_file_matches_module_coverage(self) -> None:
        path = Path(__file__).with_name("status_source_schema.json")
        schema = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(schema["schema"], "native_state/status_source_schema/v1")
        self.assertEqual(schema["build"], CURRENT_BUILD)
        states = {item["key"]: item for item in schema["states"]}
        self.assertEqual(set(states), set(STATE_KEYS))
        self.assertEqual({key: item["source"] for key, item in states.items()},
                         dict(SOURCE_COVERAGE))
        self.assertEqual(schema["active_status_source"]["keys"], list(ACTIVE_SOURCE_KEYS))
        self.assertEqual(schema["active_status_source"]["dump_schema"], DUMP_SCHEMA)
        self.assertEqual(schema["active_status_source"]["default_implementation"],
                         "UnavailableStatusSource")
        self.assertNotIn("NAME_TO_KEY", schema["active_status_source"])

    def test_no_automatic_status_name_mapping(self) -> None:
        # The parser intentionally exposes no NAME_TO_KEY; names must be
        # normalized by an external, verified dump mapping.
        import status_source
        self.assertFalse(hasattr(status_source, "NAME_TO_KEY"))


class DefaultTests(unittest.TestCase):
    def test_default_source_keeps_seven_unknown(self) -> None:
        engine = NativeStateEngine()
        engine.feed(frame(0, 0.0, hp=20, zone=-3841))
        snap = engine.snapshot()
        for key in ACTIVE_SOURCE_KEYS:
            self.assertEqual(snap[key]["value"], TriState.UNKNOWN.value, key)
            self.assertEqual(snap[key]["evidence"], Evidence.NONE.value, key)
        events = engine.feed(frame(1, 0.5, hp=100, zone=-1))
        self.assertFalse(any(e.key in ACTIVE_SOURCE_KEYS and e.kind == "start" for e in events))

    def test_unavailable_source_is_explicit(self) -> None:
        source = UnavailableStatusSource()
        self.assertEqual(source.read(frame(0, 0.0)), {})


class StrictSourceTests(unittest.TestCase):
    def test_valid_complete_dump_start_and_end(self) -> None:
        source = StrictJsonDumpStatusSource(strict_payload([
            {"t": 1.0, "active": ["gas"]},
            {"t": 2.0, "active": []},
        ], valid_until=3.0), expected_exe_sha256="a" * 64)
        engine = NativeStateEngine(status_source=source)
        engine.feed(frame(0, 0.5))
        events = engine.feed(frame(1, 1.5))
        gas = [e for e in events if e.key == "gas"]
        self.assertEqual([(e.kind, e.reason) for e in gas], [("start", "dump_status_active")])
        self.assertEqual(engine.snapshot()["gas"]["value"], TriState.ACTIVE.value)
        self.assertEqual(engine.snapshot()["gas"]["evidence"], Evidence.CANDIDATE.value)
        self.assertIn("raw_snapshot_sha256", engine.snapshot()["gas"]["detail"])
        events = engine.feed(frame(2, 2.5))
        gas = [e for e in events if e.key == "gas"]
        self.assertEqual([(e.kind, e.reason) for e in gas], [("end", "dump_status_absent")])
        self.assertEqual(engine.snapshot()["gas"]["value"], TriState.INACTIVE.value)

    def test_status_names_are_rejected_not_mapped(self) -> None:
        for name in ("Bleed", "Gas", "Choked", "Submerged", "Stun Medium"):
            with self.subTest(name=name):
                with self.assertRaises(StatusSourceError):
                    StrictJsonDumpStatusSource(strict_payload([
                        {"t": 1.0, "active": [name]},
                    ]))

    def test_wrong_build_is_rejected(self) -> None:
        with self.assertRaises(StatusSourceError):
            StrictJsonDumpStatusSource(strict_payload([{"t": 1, "active": []}],
                                                      build="26251122"))

    def test_incomplete_snapshot_is_rejected(self) -> None:
        with self.assertRaises(StatusSourceError):
            StrictJsonDumpStatusSource(strict_payload([{"t": 1, "active": []}],
                                                      complete_snapshot=False))

    def test_incomplete_sample_is_rejected(self) -> None:
        data = strict_payload([{"t": 1, "active": []}])
        data["samples"][0]["complete"] = False
        with self.assertRaises(StatusSourceError):
            StrictJsonDumpStatusSource(data)

    def test_missing_provenance_is_rejected(self) -> None:
        data = strict_payload([{"t": 1, "active": []}])
        data.pop("provenance")
        with self.assertRaises(StatusSourceError):
            StrictJsonDumpStatusSource(data)

    def test_mapping_without_verification_is_rejected(self) -> None:
        mapping = target_mapping()
        mapping["gas"]["verified"] = False
        with self.assertRaises(StatusSourceError):
            StrictJsonDumpStatusSource(strict_payload([{"t": 1, "active": []}],
                                                      mapping=mapping))

    def test_mapping_must_cover_all_seven(self) -> None:
        data = strict_payload([{"t": 1, "active": []}])
        data["mapping"].pop("drowning")
        with self.assertRaises(StatusSourceError):
            StrictJsonDumpStatusSource(data)

    def test_active_raw_mismatch_is_rejected(self) -> None:
        data = strict_payload([{"t": 1, "active": ["gas"]}])
        for entry in data["samples"][0]["raw_entries"]:
            entry["on"] = False
        with self.assertRaises(StatusSourceError):
            StrictJsonDumpStatusSource(data)

    def test_digest_mismatch_is_rejected(self) -> None:
        data = strict_payload([{"t": 1, "active": []}])
        data["raw_snapshot_sha256"] = "c" * 64
        with self.assertRaises(StatusSourceError):
            StrictJsonDumpStatusSource(data)

    def test_identity_mismatch_is_rejected(self) -> None:
        data = strict_payload([{"t": 1, "active": []}])
        data["samples"][0]["owner_id"] += 1
        with self.assertRaises(StatusSourceError):
            StrictJsonDumpStatusSource(data)

    def test_exe_hash_mismatch_is_rejected(self) -> None:
        with self.assertRaises(StatusSourceError):
            StrictJsonDumpStatusSource(strict_payload([{"t": 1, "active": []}]),
                                       expected_exe_sha256="c" * 64)

    def test_unsorted_samples_are_rejected(self) -> None:
        data = strict_payload([{"t": 2, "active": []}, {"t": 1, "active": ["gas"]}])
        with self.assertRaises(StatusSourceError):
            StrictJsonDumpStatusSource(data)


class EngineSourceTests(unittest.TestCase):
    def test_missing_sample_stays_unknown_not_end(self) -> None:
        source = StrictJsonDumpStatusSource(strict_payload([
            {"t": 1.0, "active": ["gas"]},
        ], valid_until=2.0))
        engine = NativeStateEngine(status_source=source)
        engine.feed(frame(0, 1.0))
        self.assertEqual(engine.snapshot()["gas"]["value"], TriState.ACTIVE.value)
        events = engine.feed(frame(1, 3.0))
        self.assertEqual(engine.snapshot()["gas"]["value"], TriState.UNKNOWN.value)
        self.assertFalse(any(e.key == "gas" and e.kind == "end" for e in events))
        self.assertIn("unknown", [e.kind for e in events if e.key == "gas"])

    def test_source_exception_fails_closed(self) -> None:
        class Broken:
            def read(self, frame):
                raise RuntimeError("boom")

        engine = NativeStateEngine(status_source=Broken())
        engine.feed(frame(0, 0.0))
        for key in ACTIVE_SOURCE_KEYS:
            self.assertEqual(engine.snapshot()[key]["value"], TriState.UNKNOWN.value, key)

    def test_disappearing_source_unknown_not_end(self) -> None:
        class Flaky:
            def __init__(self):
                self.n = 0

            def read(self, frame):
                self.n += 1
                if self.n == 1:
                    return {"gas": SourceReading("gas", SourceValue.ACTIVE,
                                                 "fixture_active", "candidate")}
                return {}

        engine = NativeStateEngine(status_source=Flaky())
        engine.feed(frame(0, 0.0))
        events = engine.feed(frame(1, 0.5))
        self.assertEqual(engine.snapshot()["gas"]["value"], TriState.UNKNOWN.value)
        self.assertFalse(any(e.key == "gas" and e.kind == "end" for e in events))
        self.assertIn("unknown", [e.kind for e in events if e.key == "gas"])

    def test_fixture_only_source_can_be_injected_in_tests(self) -> None:
        source = FixtureStatusSource({
            "gas": SourceReading("gas", SourceValue.ACTIVE, "fixture", "candidate"),
        })
        engine = NativeStateEngine(status_source=source)
        events = engine.feed(frame(0, 0.0))
        self.assertIn("gas", [e.key for e in events if e.kind == "start"])


if __name__ == "__main__":
    unittest.main()

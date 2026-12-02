"""12 项状态机的离线测试。

覆盖用户要求的可证明项：
* zone_health 六组解码（含 -961 单腿、-3841 双腿、-769/-2049 单腿）；
* 左右臂的开始/结束；腿的独立性（左右标签标 candidate）；
* 未知七项始终 unknown，不因掉血/回血/速度而改变；
* 一次字段失败回退 unknown，绝不伪造 end；
* 角色代际隔离：治疗针回血保持同一代际，重生/切角色清空；
* 并发状态（受伤 + 回血）可同时表示；
* 事件时间戳单调、可回放；
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import monitor
from state_engine import (
    Evidence,
    Frame,
    NativeStateEngine,
    STATE_KEYS,
    TriState,
    decode_zone,
    flag_bit,
    frames_from_records,
)

def frame(seq: int, t: float, *, gen: int = 0, valid: bool = True,
          hp: float | None = 125, max_hp: float | None = 125,
          zone: int | None = None, zone_reason: str | None = None,
          stims: int | None = None,
          flags: tuple[str | None, str | None, str | None] | None = None,
          session: str = "s", reason: str | None = None) -> Frame:
    return Frame(session=session, seq=seq, generation=gen, t=t, valid=valid, reason=reason,
                 hp=hp, max_hp=max_hp, zone_raw=zone, zone_reason=zone_reason,
                 num_stims=stims, flags=flags)


def kinds(events, key: str) -> list[tuple[str, str]]:
    return [(e.kind, e.reason) for e in events if e.key == key]


class DecodeTests(unittest.TestCase):
    def test_known_raw_values(self) -> None:
        cases = {
            -1: (3, 3, 3, 3, 3, 3),
            -49: (3, 3, 0, 3, 3, 3),        # previous MARK2: single left arm
            -241: (3, 3, 0, 0, 3, 3),       # previous MARK3/4: both arms
            -3841: (3, 3, 3, 3, 0, 0),      # current MARK1: both legs
            -961: (3, 3, 3, 0, 0, 3),       # previous MARK1: right arm + g4 only
            -769: (3, 3, 3, 3, 0, 3),       # 2026-11-15 g4 only
            -2049: (3, 3, 3, 3, 3, 1),      # 2026-11-15 g5 only
            -2561: (3, 3, 3, 3, 1, 1),
            -1281: (3, 3, 3, 3, 2, 2),
        }
        for raw, expected in cases.items():
            self.assertEqual(decode_zone(raw), expected, raw)

    def test_flag_bit26(self) -> None:
        flags = ("0000000000000000", "0000000004000000", "0000000000000000")
        self.assertTrue(flag_bit(flags, 2, 26))
        self.assertFalse(flag_bit(flags, 2, 25))
        self.assertFalse(flag_bit(flags, 1, 26))
        self.assertIsNone(flag_bit(None, 2, 26))
        self.assertIsNone(flag_bit(("bad", None, None), 1, 1))


class LimbStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = NativeStateEngine()

    def test_baseline_full_is_inactive_not_active(self) -> None:
        self.engine.feed(frame(0, 0.0, zone=-1))
        snap = self.engine.snapshot()
        for key in ("arm_left_injury", "arm_right_injury", "leg_left_injury", "leg_right_injury"):
            self.assertEqual(snap[key]["value"], "inactive", key)

    def test_left_arm_start_and_end(self) -> None:
        events = self.engine.feed(frame(0, 0.0, zone=-1))
        events += self.engine.feed(frame(1, 0.5, zone=-49))
        self.assertEqual(events[-1].key, "arm_left_injury")
        self.assertEqual(events[-1].kind, "start")
        self.assertEqual(self.engine.snapshot()["arm_right_injury"]["value"], "inactive")
        events = self.engine.feed(frame(2, 1.0, zone=-1))
        self.assertEqual(kinds(events, "arm_left_injury"), [("end", "zone_level_full")])

    def test_legs_are_independent(self) -> None:
        self.engine.feed(frame(0, 0.0, zone=-1))
        self.engine.feed(frame(1, 0.5, zone=-769))       # g4 only
        self.assertEqual(self.engine.snapshot()["leg_left_injury"]["value"], "active")
        self.assertEqual(self.engine.snapshot()["leg_right_injury"]["value"], "inactive")
        self.engine.feed(frame(2, 1.0, zone=-2049))      # g5 only
        self.assertEqual(self.engine.snapshot()["leg_right_injury"]["value"], "active")
        self.assertEqual(self.engine.snapshot()["leg_left_injury"]["value"], "inactive")
        states = self.engine.snapshot()
        self.assertEqual(states["leg_left_injury"]["evidence"], Evidence.CANDIDATE.value)

    def test_missing_zone_falls_back_unknown_without_end(self) -> None:
        self.engine.feed(frame(0, 0.0, zone=-49))
        events = self.engine.feed(frame(1, 0.5, zone_reason="field_read_failed"))
        self.assertEqual(kinds(events, "arm_left_injury"), [("unknown", "zone_field_read_failed")])
        self.assertEqual(self.engine.snapshot()["arm_left_injury"]["value"], "unknown")
        # 下一帧仍然受伤：恢复 active，并再报一次 start（resume），不是 end。
        events = self.engine.feed(frame(2, 1.0, zone=-49))
        self.assertEqual(kinds(events, "arm_left_injury"), [("start", "zone_level_below_full")])

    def test_generation_change_ends_and_resets(self) -> None:
        self.engine.feed(frame(0, 0.0, gen=0, zone=-49))
        events = self.engine.feed(frame(1, 0.5, gen=1, hp=125, zone=-1))
        self.assertIn(("end", "avatar_generation_changed"), kinds(events, "arm_left_injury"))
        snap = self.engine.snapshot()
        self.assertEqual(snap["arm_left_injury"]["value"], "inactive")  # 新代际的满档
        self.assertNotEqual(snap["stim_heal"]["value"], "active")


    def test_session_change_ends_without_stim(self) -> None:
        self.engine.feed(frame(0, 0.0, session="a", hp=20, zone=-49))
        events = self.engine.feed(frame(0, 0.5, session="b", hp=125, zone=-1))
        self.assertIn(("end", "session_changed"), kinds(events, "arm_left_injury"))
        self.assertFalse(any(e.key == "stim_heal" and e.kind == "start" for e in events))
        self.assertEqual(self.engine.snapshot()["stim_heal"]["value"], "unknown")


class UnknownStateTests(unittest.TestCase):
    def test_seven_states_stay_unknown_through_damage_and_heal(self) -> None:
        engine = NativeStateEngine()
        engine.feed(frame(0, 0.0, zone=-3841, hp=20))
        engine.feed(frame(1, 0.3, zone=-1, hp=125))
        snap = engine.snapshot()
        for key in ("chest_bleed", "gas", "bug_poison", "fire", "slow", "stun", "drowning"):
            self.assertEqual(snap[key]["value"], "unknown", key)
            self.assertEqual(snap[key]["evidence"], "none", key)

    def test_no_stim_from_health_recovery_alone(self) -> None:
        engine = NativeStateEngine()
        engine.feed(frame(0, 0.0, hp=30, zone=-1))
        engine.feed(frame(1, 0.2, hp=125, zone=-1))
        self.assertEqual(engine.snapshot()["stim_heal"]["value"], "unknown")


class StimStateTests(unittest.TestCase):
    def test_num_stims_decrease_starts_and_full_recovery_ends(self) -> None:
        engine = NativeStateEngine()
        engine.feed(frame(0, 0.0, hp=50, stims=2, zone=-1))
        events = engine.feed(frame(1, 0.5, hp=50, stims=1, zone=-1))
        self.assertEqual(kinds(events, "stim_heal"), [("start", "num_stims_decreased")])
        self.assertEqual(engine.snapshot()["stim_heal"]["evidence"], "strong")
        events = engine.feed(frame(2, 1.0, hp=125, stims=1, zone=-1))
        self.assertEqual(kinds(events, "stim_heal"), [("end", "recovered_full_health_and_limbs")])

    def test_bit26_action_plus_heal_is_candidate(self) -> None:
        engine = NativeStateEngine()
        on = ("0000000000000000", "0000000004000000", "0000000000000000")
        engine.feed(frame(0, 0.0, hp=50, flags=("0000000000000000",) * 3))
        events = engine.feed(frame(1, 0.2, hp=50, flags=on))
        self.assertEqual(kinds(events, "stim_heal"), [])
        events = engine.feed(frame(2, 1.0, hp=112, flags=on))  # within 1.05 s
        self.assertEqual(kinds(events, "stim_heal"), [("start", "bit26_action_plus_heal")])
        self.assertEqual(engine.snapshot()["stim_heal"]["evidence"], "candidate")

    def test_bit26_without_heal_does_not_start(self) -> None:
        engine = NativeStateEngine()
        on = ("0000000000000000", "0000000004000000", "0000000000000000")
        engine.feed(frame(0, 0.0, hp=125, flags=("0000000000000000",) * 3))
        engine.feed(frame(1, 0.2, hp=125, flags=on))
        engine.feed(frame(2, 3.0, hp=125, flags=on))  # no heal, window passed
        self.assertEqual(engine.snapshot()["stim_heal"]["value"], "unknown")

    def test_generation_change_is_not_a_stim(self) -> None:
        engine = NativeStateEngine()
        engine.feed(frame(0, 0.0, gen=0, hp=20, zone=-1))
        events = engine.feed(frame(1, 0.5, gen=1, hp=125, zone=-1))
        self.assertFalse(any(e.key == "stim_heal" and e.kind == "start" for e in events))

    def test_invalid_mid_heal_goes_unknown_then_window_ends(self) -> None:
        engine = NativeStateEngine()
        engine.feed(frame(0, 0.0, hp=50, stims=1, zone=-1))
        engine.feed(frame(1, 0.5, hp=70, stims=0, zone=-1))
        self.assertEqual(engine.snapshot()["stim_heal"]["value"], "active")
        events = engine.feed(frame(2, 1.0, valid=False, reason="health_invalid"))
        self.assertEqual(kinds(events, "stim_heal"), [("unknown", "health_invalid")])
        events = engine.feed(frame(3, 5.0, hp=125, zone=-1))
        self.assertIn(("end", "stim_window_elapsed_after_unknown"), kinds(events, "stim_heal"))
        self.assertEqual(engine.snapshot()["stim_heal"]["value"], "inactive")

    def test_concurrent_injury_and_heal(self) -> None:
        engine = NativeStateEngine()
        engine.feed(frame(0, 0.0, hp=50, stims=2, zone=-49))
        engine.feed(frame(1, 0.2, hp=50, stims=1, zone=-49))
        snap = engine.snapshot()
        self.assertEqual(snap["arm_left_injury"]["value"], "active")
        self.assertEqual(snap["stim_heal"]["value"], "active")

    def test_event_times_are_non_decreasing(self) -> None:
        engine = NativeStateEngine()
        events = []
        events += engine.feed(frame(0, 0.0, zone=-1, stims=2))
        events += engine.feed(frame(1, 0.2, zone=-49, stims=1))
        events += engine.feed(frame(2, 0.5, zone=-1))
        times = [e.t for e in events]
        self.assertEqual(times, sorted(times))


class RecordAdapterTests(unittest.TestCase):
    def test_zone_sample_and_mark_snapshot(self) -> None:
        sample = {
            "schema": 1, "session": "s", "seq": 0, "avatar_generation": 0, "valid": True,
            "reason": None,
            "elapsed_s": 1.5, "hp": 50, "max_hp": 125,
            "zone_health_sample": {"kind": "change", "value": -49},
            "flags": ["0000000000000000", "0000000000000000", "0000000000000000"],
            "num_stims": 2,
        }
        parsed = monitor.parse_observation(sample)
        self.assertEqual(parsed.zone_raw, -49)
        self.assertEqual(parsed.t, 1.5)
        self.assertEqual(parsed.num_stims, 2)
        frame_obj = monitor.observation_frame(parsed)
        self.assertEqual(frame_obj.zone_raw, -49)

        mark = {
            "schema": 1, "session": "s", "seq": 0, "avatar_generation": 0, "valid": True,
            "reason": None,
            "hp": 37, "max_hp": 125,
            "raw_snapshot": {"avatar": {"fields": {"9d550ad3": {"value": -3841}}}},
        }
        parsed = monitor.parse_observation(mark)
        self.assertEqual(parsed.zone_raw, -3841)

    def test_unavailable_sample_is_reason_not_zero(self) -> None:
        parsed = monitor.parse_observation({
            "schema": 1, "session": "s", "seq": 0, "avatar_generation": 0, "valid": True,
            "reason": None,
            "hp": 100, "max_hp": 125,
            "zone_health_sample": {"kind": "unavailable", "reason": "field_missing"},
        })
        self.assertIsNone(parsed.zone_raw)
        self.assertEqual(parsed.zone_reason, "field_missing")
        self.assertIn("zone=unavailable:field_missing", monitor.render(monitor.Status("valid", parsed)))


class MonitorIntegrationTests(unittest.TestCase):
    """证明 Lua → 日志 → monitor.Observation → state_engine.Frame 的同一数据流。"""

    def test_monitor_feeds_engine_with_zone_samples(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "helldiver_native_state.log"
            path.touch()
            mon = monitor.Monitor(str(path))
            lines = [
                {"schema": 1, "session": "s", "seq": 0, "avatar_generation": 0,
                 "valid": True, "reason": None, "hp": 125, "max_hp": 125,
                 "elapsed_s": 1.0, "flags": ["0000000000000000"] * 3,
                 "zone_health_sample": {"kind": "baseline", "value": -1}},
                {"schema": 1, "session": "s", "seq": 1, "avatar_generation": 0,
                 "valid": True, "reason": None, "hp": 84, "max_hp": 125,
                 "elapsed_s": 1.5, "flags": ["0000000000000000"] * 3,
                 "zone_health_sample": {"kind": "change", "value": -49}},
                {"schema": 1, "session": "s", "seq": 2, "avatar_generation": 0,
                 "valid": True, "reason": None, "hp": 125, "max_hp": 125,
                 "elapsed_s": 2.0, "flags": ["0000000000000000"] * 3,
                 "zone_health_sample": {"kind": "change", "value": -1}},
            ]
            with path.open("a", encoding="utf-8", newline="\n") as handle:
                for line in lines:
                    handle.write(json.dumps(line) + "\n")
            mon.poll()
            engine = NativeStateEngine()
            events = []
            for observation in mon.take_new():
                events += engine.feed(monitor.observation_frame(observation))
            self.assertEqual(
                [item for item in kinds(events, "arm_left_injury") if item[0] != "unknown"],
                [("start", "zone_level_below_full"), ("end", "zone_level_full")],
            )
            self.assertEqual(engine.snapshot()["arm_left_injury"]["value"], "inactive")
            self.assertEqual(engine.snapshot()["arm_left_injury"]["since"], 2.0)


if __name__ == "__main__":
    unittest.main()

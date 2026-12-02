"""monitor.py 的离线测试。

只使用本目录下的临时子目录；TemporaryDirectory 会在测试结束时自动清理。
所有时间推进都通过可控时钟完成，不依赖 sleep。
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest

import monitor

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def make_record(**overrides: object) -> str:
    record = {
        "schema": 1,
        "session": "session-a",
        "seq": 0,
        "avatar_generation": 0,
        "valid": True,
        "reason": None,
        "hp": 90,
        "max_hp": 100,
        "stamina": 0.5,
        "flags": ["0000BEEF0000BEEF", "0000000000000000", None],
    }
    record.update(overrides)
    return json.dumps(record, ensure_ascii=False)


class MonitorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix=".test-monitor-", dir=BASE_DIR)
        self.addCleanup(self.temp.cleanup)
        self.path = os.path.join(self.temp.name, "state.log")
        self.clock = FakeClock()

    def make_monitor(self, **kwargs: object) -> monitor.Monitor:
        kwargs.setdefault("clock", self.clock)
        kwargs.setdefault("stale_s", 2.0)
        return monitor.Monitor(self.path, **kwargs)

    def write(self, data: str | bytes, mode: str = "ab") -> None:
        if isinstance(data, str):
            data = data.encode("utf-8")
        with open(self.path, mode) as handle:
            handle.write(data)

    def append_record(self, **overrides: object) -> None:
        self.write(make_record(**overrides) + "\n")

    def test_startup_skips_existing_history_and_old_partial(self) -> None:
        self.write(make_record(seq=7) + "\n" + '{"legacy":', mode="wb")
        mon = self.make_monitor()
        self.assertEqual(mon.poll().state, "waiting")

        self.write("...tail\n" + make_record(seq=0) + "\n")
        status = mon.poll()
        self.assertEqual(status.state, "valid")
        self.assertIsNotNone(status.observation)
        assert status.observation is not None
        self.assertEqual(status.observation.seq, 0)

    def test_missing_file_then_created_reads_from_head(self) -> None:
        mon = self.make_monitor()
        self.assertEqual(mon.poll().state, "waiting")

        self.write(make_record(seq=5) + "\n" + make_record(seq=6) + "\n", mode="wb")
        status = mon.poll()
        self.assertEqual(status.state, "valid")
        self.assertIsNotNone(status.observation)
        assert status.observation is not None
        self.assertEqual(status.observation.seq, 6)

    def test_crlf_and_incremental_line(self) -> None:
        self.write(b"", mode="wb")
        mon = self.make_monitor()
        line = (make_record(seq=0) + "\r\n").encode("utf-8")

        self.write(line[:-2])
        self.assertEqual(mon.poll().state, "waiting")
        self.write(line[-2:])

        status = mon.poll()
        self.assertEqual(status.state, "valid")
        self.assertIsNotNone(status.observation)
        assert status.observation is not None
        self.assertEqual(status.observation.seq, 0)

    def test_duplicate_and_out_of_order_do_not_keep_fresh(self) -> None:
        mon = self.make_monitor()
        self.append_record(seq=1)
        self.assertEqual(mon.poll().state, "valid")

        self.clock.advance(1.0)
        self.append_record(seq=1)
        self.append_record(seq=0)
        status = mon.poll()
        self.assertEqual(status.state, "valid")
        self.assertIsNotNone(status.observation)
        assert status.observation is not None
        self.assertEqual(status.observation.seq, 1)
        self.assertEqual(mon.duplicates, 2)

        self.clock.advance(1.5)  # 距真正被接受的 seq=1 已 2.5 秒
        self.assertEqual(mon.poll().state, "stale")

    def test_invalid_observation_can_advance_seq_but_hides_numbers(self) -> None:
        mon = self.make_monitor()
        self.append_record(
            seq=5,
            valid=False,
            reason="hud_missing",
            hp=37,
            max_hp=100,
            stamina=0.4,
        )
        status = mon.poll()
        self.assertEqual(status.state, "unknown")
        self.assertIsNotNone(status.observation)
        assert status.observation is not None
        self.assertIsNone(status.observation.hp)
        text = monitor.render(status)
        self.assertIn("hud_missing", text)
        self.assertNotIn("hp=", text)
        self.assertNotIn("37", text)

        # 同一个 seq 即使改为 valid=true 也算重复，说明无效观测已前进 seq。
        self.append_record(seq=5, valid=True, hp=0, max_hp=100, stamina=None)
        status = mon.poll()
        self.assertEqual(status.state, "unknown")
        self.assertEqual(mon.duplicates, 1)

        self.append_record(seq=6, valid=True, hp=0, max_hp=100, stamina=None)
        status = mon.poll()
        self.assertEqual(status.state, "valid")
        text = monitor.render(status)
        self.assertIn("hp=0", text)
        self.assertIn("stamina=unknown", text)
        self.assertNotIn("death", text)

    def test_raw_health_survives_normalization_and_invalid_observations(self) -> None:
        mon = self.make_monitor()
        self.append_record(seq=1, hp=0, hp_raw=-6.5)
        self.append_record(seq=2, valid=False, reason="health_invalid",
                           hp=None, max_hp=None, hp_raw=110)
        self.append_record(seq=3, valid=False, reason="health_invalid",
                           hp=None, max_hp=None)
        mon.poll()
        self.assertEqual([(o.valid, o.hp, o.hp_raw) for o in mon.take_new()],
                         [(True, 0, -6.5), (False, None, 110), (False, None, None)])

    def test_stale_hides_previous_hp_and_recovers(self) -> None:
        mon = self.make_monitor()
        self.append_record(seq=0, hp=88)
        self.assertEqual(mon.poll().state, "valid")

        self.clock.advance(2.5)
        status = mon.poll()
        self.assertEqual(status.state, "stale")
        self.assertEqual(monitor.render(status), "state=stale")
        self.assertNotIn("88", monitor.render(status))

        self.append_record(seq=1, hp=50)
        status = mon.poll()
        self.assertEqual(status.state, "valid")
        self.assertIsNotNone(status.observation)
        assert status.observation is not None
        self.assertEqual(status.observation.hp, 50)

    def test_seq_must_increase_across_generation_change_in_session(self) -> None:
        mon = self.make_monitor()
        self.append_record(seq=5, session="writer-a", avatar_generation=0)
        self.assertEqual(mon.poll().state, "valid")

        # 同一 session 内换角色不重置 seq 门限：seq=2 仍是倒序。
        self.append_record(seq=2, session="writer-a", avatar_generation=1, hp=80)
        status = mon.poll()
        self.assertEqual(status.state, "valid")
        self.assertIsNotNone(status.observation)
        assert status.observation is not None
        self.assertEqual(status.observation.generation, 0)
        self.assertEqual(status.observation.seq, 5)
        self.assertEqual(mon.duplicates, 1)

        # 之后 seq=6 才通过，并接受新 generation。
        self.append_record(seq=6, session="writer-a", avatar_generation=1, hp=80)
        status = mon.poll()
        self.assertEqual(status.state, "valid")
        self.assertIsNotNone(status.observation)
        assert status.observation is not None
        self.assertEqual(status.observation.generation, 1)
        self.assertEqual(status.observation.seq, 6)

        # 新 session 从头开始，seq=0 允许。
        self.append_record(seq=0, session="writer-b", avatar_generation=0, hp=70)
        status = mon.poll()
        self.assertEqual(status.state, "valid")
        self.assertIsNotNone(status.observation)
        assert status.observation is not None
        self.assertEqual(status.observation.session, "writer-b")
        self.assertEqual(status.observation.seq, 0)

    def test_truncation_resets_baseline(self) -> None:
        mon = self.make_monitor()
        self.append_record(seq=5, session="same-session", hp=99.5)
        self.assertEqual(mon.poll().state, "valid")

        replacement = make_record(seq=0, session="same-session", hp=1) + "\n"
        self.write(replacement, mode="wb")

        status = mon.poll()
        self.assertEqual(status.state, "valid")
        self.assertIsNotNone(status.observation)
        assert status.observation is not None
        self.assertEqual(status.observation.seq, 0)
        self.assertEqual(status.observation.hp, 1)
        self.assertGreaterEqual(mon.reader.resets, 1)

    def test_replacement_resets_baseline(self) -> None:
        mon = self.make_monitor()
        self.append_record(seq=3, session="same-session")
        self.assertEqual(mon.poll().state, "valid")

        other = os.path.join(self.temp.name, "replacement.log")
        with open(other, "wb") as handle:
            handle.write(
                (make_record(seq=0, session="replacement-session-longer", hp=42) + "\n").encode(
                    "utf-8"
                )
            )
        os.replace(other, self.path)

        status = mon.poll()
        self.assertEqual(status.state, "valid")
        self.assertIsNotNone(status.observation)
        assert status.observation is not None
        self.assertEqual(status.observation.session, "replacement-session-longer")
        self.assertEqual(status.observation.seq, 0)
        self.assertGreaterEqual(mon.reader.resets, 1)

    def test_same_file_rewrite_growth_detected_by_anchor(self) -> None:
        self.write(b"X" * 100, mode="wb")
        reader = monitor.TailReader(self.path)
        self.assertEqual(reader.poll(), [])
        self.assertEqual(reader.resets, 0)

        # 长度超过旧偏移，仅靠“变小”发现不了，需要短锚点。
        self.write(b"Y" * 120 + b"\n", mode="wb")
        self.assertEqual(reader.poll(), [b"Y" * 120])
        self.assertEqual(reader.resets, 1)
        self.assertEqual(reader.offset, 121)

    def test_oversize_line_is_dropped_and_reader_recovers(self) -> None:
        # 上限高于正常记录（约 200 字节），但低于被丢弃的超长行。
        mon = self.make_monitor(max_line_bytes=220, read_limit=40)
        payload = b"x" * 300 + b"\n" + (make_record(seq=0) + "\n").encode("utf-8")
        self.write(payload, mode="wb")

        status = None
        for _ in range(60):
            status = mon.poll()
            self.assertLessEqual(mon.reader.last_read_size, 40)
            if status.state == "valid":
                break

        self.assertIsNotNone(status)
        assert status is not None
        self.assertEqual(status.state, "valid")
        self.assertIsNotNone(status.observation)
        assert status.observation is not None
        self.assertEqual(status.observation.seq, 0)
        self.assertGreaterEqual(mon.oversize_lines, 1)

    def test_bad_json_and_schema_types_do_not_keep_fresh(self) -> None:
        mon = self.make_monitor()
        self.append_record(seq=1)
        self.assertEqual(mon.poll().state, "valid")

        self.clock.advance(1.0)
        bad = [
            "not-json",
            make_record(seq=2, schema=True),
            make_record(seq=3, hp=True),
            make_record(seq=4, valid=False, reason=None, hp=None, max_hp=None),
            make_record(seq=5, flags=["BEEF", "00", None]),
        ]
        self.write("".join(item + "\n" for item in bad))

        status = mon.poll()
        self.assertEqual(status.state, "valid")
        self.assertIsNotNone(status.observation)
        assert status.observation is not None
        self.assertEqual(status.observation.seq, 1)
        self.assertEqual(mon.bad_lines, 5)

        self.clock.advance(1.5)  # 坏行发生在 1.0 秒处，但不应刷新新鲜度
        self.assertEqual(mon.poll().state, "stale")

    def test_flags_are_preserved_and_invalid_flags_rejected(self) -> None:
        mon = self.make_monitor()
        self.append_record(seq=0, flags=["beef000000000000", "0000000000000000", None])
        status = mon.poll()
        self.assertEqual(status.state, "valid")
        self.assertIn("flags=beef000000000000,0000000000000000,null", monitor.render(status))

        self.append_record(seq=1, flags=None)
        status = mon.poll()
        self.assertEqual(status.state, "valid")
        self.assertNotIn("flags=", monitor.render(status))

        self.append_record(seq=2, flags=["AAA", "0000", None])
        status = mon.poll()
        self.assertEqual(status.state, "valid")
        self.assertIsNotNone(status.observation)
        assert status.observation is not None
        self.assertEqual(status.observation.seq, 1)
        self.assertEqual(mon.bad_lines, 1)

        # 15 位也不合法；错误描述应说明要求 16 位。
        short = json.loads(
            make_record(seq=3, flags=["0123456789ABCDE", "0000000000000000", None])
        )
        with self.assertRaises(monitor.ProtocolError) as ctx:
            monitor.parse_observation(short)
        self.assertIn("16", str(ctx.exception))

    def test_num_stims_is_optional_and_never_shown_for_unknown(self) -> None:
        mon = self.make_monitor()
        self.append_record(seq=0, num_stims=2)
        status = mon.poll()
        self.assertEqual(status.state, "valid")
        self.assertIsNotNone(status.observation)
        assert status.observation is not None
        self.assertEqual(status.observation.num_stims, 2)
        self.assertIn("stims=2", monitor.render(status))

        # Old writers omit the key entirely; that must stay valid and must not
        # invent a count.
        self.append_record(seq=1)
        status = mon.poll()
        self.assertEqual(status.state, "valid")
        self.assertIsNotNone(status.observation)
        assert status.observation is not None
        self.assertIsNone(status.observation.num_stims)
        self.assertNotIn("stims=", monitor.render(status))

        # An invalid observation hides numbers, including the stim count.
        self.append_record(seq=2, valid=False, reason="hud_missing", num_stims=1)
        status = mon.poll()
        self.assertEqual(status.state, "unknown")
        self.assertIsNotNone(status.observation)
        assert status.observation is not None
        self.assertIsNone(status.observation.num_stims)
        self.assertNotIn("stims=", monitor.render(status))

    def test_bad_num_stims_is_a_bad_line(self) -> None:
        mon = self.make_monitor()
        self.append_record(seq=1)
        self.assertEqual(mon.poll().state, "valid")

        self.clock.advance(1.0)
        bad = [
            make_record(seq=2, num_stims=1.5),
            make_record(seq=3, num_stims=-1),
            make_record(seq=4, num_stims=True),
            make_record(seq=5, num_stims="3"),
        ]
        self.write("".join(item + "\n" for item in bad))
        status = mon.poll()
        self.assertEqual(status.state, "valid")
        self.assertIsNotNone(status.observation)
        assert status.observation is not None
        self.assertEqual(status.observation.seq, 1)
        self.assertEqual(mon.bad_lines, 4)
        with self.assertRaises(monitor.ProtocolError):
            monitor.parse_observation(json.loads(make_record(seq=6, num_stims=1.0)))

    def test_too_long_integer_and_non_standard_constants_are_bad_lines(self) -> None:
        mon = self.make_monitor()
        self.append_record(seq=1)
        self.assertEqual(mon.poll().state, "valid")

        huge = make_record(seq=2).replace('"seq": 2', '"seq": ' + "9" * 5000)
        try:
            json.loads(huge)
        except ValueError:
            pass
        else:
            self.skipTest("当前 Python 不限制整数字面量长度")

        self.clock.advance(1.0)
        bad = [
            huge,
            make_record(seq=3, hp=float("nan")),
            make_record(seq=4, stamina=float("-inf")),
            # 扩展键中的非标准常量同样应整行拒绝，不能刷新新鲜度。
            make_record(seq=5, debug=float("inf")),
        ]
        self.write("".join(item + "\n" for item in bad))

        status = mon.poll()
        self.assertEqual(status.state, "valid")
        self.assertIsNotNone(status.observation)
        assert status.observation is not None
        self.assertEqual(status.observation.seq, 1)
        self.assertEqual(mon.bad_lines, 4)

        self.clock.advance(1.5)  # 坏行发生在 1.0 秒处，但不应刷新新鲜度
        self.assertEqual(mon.poll().state, "stale")

    def test_weapon_probe_unwraps_read_status_values(self) -> None:
        obj = json.loads(make_record(weapon_probe={
            "id": "301",
            "fields": {
                "slot0": {"status": "read", "lua_type": "number", "value": 1},
                "rounds": {"status": "read", "lua_type": "number", "value": 0},
                "chamber": {"status": "read", "lua_type": "boolean", "value": True},
            },
        }))
        obs = monitor.parse_observation(obj)
        self.assertEqual(obs.weapon_probe, {
            "id": "301",
            "fields": {"slot0": 1, "rounds": 0, "chamber": True},
        })

    def test_experimental_support_weapons_preserve_raw_values_without_ammo_claims(self) -> None:
        for weapon_type in monitor.EXPERIMENTAL_WEAPONS:
            with self.subTest(weapon=weapon_type):
                obj = json.loads(make_record(weapon={
                    "type": weapon_type, "experimental": True,
                    "capacity": 1, "rounds": 1, "chamber_state": "ready",
                    "raw_fields": {"rounds": 1, "magazines": 4, "reload_stage": 4096,
                                   "chamber_empty": False, "undeclared": 123},
                }))
                weapon = monitor.parse_observation(obj).weapon
                self.assertIsNotNone(weapon)
                self.assertIsNone(weapon["rounds"])
                self.assertIsNone(weapon["capacity"])
                self.assertEqual(weapon["chamber_state"], "unknown")
                self.assertEqual(weapon["raw_fields"], {
                    "rounds": 1, "magazines": 4, "reload_stage": 4096, "chamber_empty": False,
                })
                suffix = " 膛内有弹" if weapon_type == "recoilless" else ""
                self.assertEqual(monitor.format_weapon(weapon),
                                 monitor.WEAPON_LABELS[weapon_type] + " EXPERIMENTAL" + suffix)
                obj["weapon"]["experimental"] = False
                self.assertIsNone(monitor.parse_observation(obj).weapon)

    def test_experimental_weapon_discards_invalid_raw_counters(self) -> None:
        weapon = monitor._parse_weapon({
            "type": "autocannon", "experimental": True,
            "raw_fields": {"rounds": True, "magazines": -1,
                           "reload_stage": 1.5, "chamber_empty": 1},
        })
        self.assertEqual(weapon["raw_fields"], {})

    def test_only_recoilless_uses_valid_boolean_for_chamber_display(self) -> None:
        for value, suffix in ((True, " 空膛"), (False, " 膛内有弹"),
                              (1, ""), (0, ""), ("false", ""), (None, "")):
            with self.subTest(value=value):
                weapon = {"type": "recoilless", "experimental": True,
                          "raw_fields": {"chamber_empty": value, "rounds": 0}}
                self.assertEqual(monitor.format_weapon(weapon), "RECOILLESS EXPERIMENTAL" + suffix)
        self.assertEqual(monitor.format_weapon({"type": "autocannon", "experimental": True,
                                               "raw_fields": {"chamber_empty": True}}),
                         "AUTOCANNON EXPERIMENTAL")

    def test_recoilless_display_loaded_empty_loaded(self) -> None:
        for stage, empty, expected in ((0, False, "膛内有弹"), (1, True, "空膛"), (4, False, "膛内有弹")):
            with self.subTest(stage=stage):
                weapon = {"type": "recoilless", "experimental": True,
                          "raw_fields": {"rounds": 0, "magazines": 0, "reload_stage": stage, "chamber_empty": empty}}
                obs = monitor.parse_observation(json.loads(make_record(weapon=weapon)))
                self.assertEqual(monitor.format_weapon(obs.weapon), "RECOILLESS EXPERIMENTAL " + expected)
                self.assertIsNone(obs.weapon["rounds"])
                self.assertIsNone(obs.weapon["magazines"])
                self.assertNotIn("READY", monitor.format_weapon(obs.weapon))


if __name__ == "__main__":
    unittest.main()

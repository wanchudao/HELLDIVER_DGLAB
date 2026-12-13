"""SDK v1 integration with a synthetic JSONL stream and a loopback DGHub host."""
import asyncio
from contextlib import asynccontextmanager
from http import HTTPStatus
import json
from pathlib import Path
import sys
from urllib.parse import parse_qs, urlsplit

import pytest
from websockets.asyncio.server import serve


ROOT = Path(__file__).resolve().parents[1]
NATIVE = ROOT / "experiments" / "native_state_monitor"
sys.path.insert(0, str(NATIVE))

import native_settings
from native_hp import initial_settings
from native_session import NativeSession
from src.waveforms import WAVEFORM_NAMES

from dghub_native.bridge import DGHubFeedbackBridge
from dghub_native.transport import DGHubGateway, HostEnvironment


PLUGIN_ID = "helldiver_dglab_r8"
TOKEN = "fixture:token?one&two"
PRESET_A = "测试呼吸"
PRESET_B = "潮汐"
TARGET = "test-target-a"
NEW_TARGET = "test-target-b"


async def until(predicate, *, tick=None, timeout=4):
    async with asyncio.timeout(timeout):
        while not predicate():
            if tick is not None:
                tick()
            await asyncio.sleep(.01)


def positive(message):
    return (message.get("op") == "trigger" and message.get("action") in {"both", "strength"}
            and message.get("delta_pct", 0) > 0)


def waveform(message):
    return (message.get("op") == "pulse"
            or message.get("op") == "trigger" and message.get("action") in {"both", "waveform"})


def zero_channels(messages, *, target=None):
    channels = set()
    for message in messages:
        if (message.get("op") == "set_strength" and message.get("pct") == 0
                and (target is None or message.get("target_id") == target)):
            if message["channel"] == "both":
                channels.update(("a", "b"))
            else:
                channels.add(message["channel"])
    return channels


class FakeHost:
    def __init__(self, manifest, *, config=None, accept=True):
        self.manifest = manifest
        self.config = {"idle_strength": 0, "output_allowed": True,
                       "target_id": TARGET, "preset_weak_pulse": PRESET_A}
        self.config.update(config or {})
        self.accept = accept
        self.received = []
        self.websocket = None
        self.layer = {}

    async def on_request(self, connection, request):
        path = urlsplit(request.path)
        if path.path != "/api/bilibili/pulse-presets":
            return None
        assert parse_qs(path.query) == {"device_family": ["coyote"]}
        defaults = {
            field["default"]
            for section in self.manifest["config_schema"] for field in section["fields"]
            if field["type"] == "preset" and field.get("default")
        }
        presets = defaults | {*WAVEFORM_NAMES.values(), PRESET_A, "心跳节奏", "CS2-死亡"}
        frames = [[[10, 10, 10, 10], [0, 20, 50, 100]]] * 4
        body = {"status": "success", "presets": [
            {"name": name, "device_family": "coyote", "format_version": 3, "waveform": frames}
            for name in sorted(presets)
        ]}
        response = connection.respond(HTTPStatus.OK, json.dumps(body, ensure_ascii=False))
        del response.headers["Content-Type"]
        response.headers["Content-Type"] = "application/json; charset=utf-8"
        return response

    async def connect(self, websocket):
        self.websocket = websocket
        path = urlsplit(websocket.request.path)
        assert path.path == "/ws/plugin"
        assert parse_qs(path.query) == {"token": [TOKEN]}
        hello = json.loads(await websocket.recv())
        assert hello == {"op": "hello", "token": TOKEN, "manifest": self.manifest}
        self.received.append(hello)
        await self.send("hello_ack", accepted=self.accept, sdk_version="1.0",
                        reason=None if self.accept else "fixture denied")
        if self.accept:
            await self.send("config", data=self.config)
            await self.device()
        async for raw in websocket:
            message = json.loads(raw)
            self.received.append(message)
            self.apply(message)

    def apply(self, message):
        if not (positive(message) or message.get("op") == "set_strength"):
            return
        channel = message["channel"]
        channels = ("a", "b") if channel == "both" else (channel,)
        target = message.get("target_id", self.config["target_id"])
        for part in channels:
            if message["op"] == "set_strength":
                self.layer[target, part] = (message["pct"], float("inf"))
            else:
                self.layer[target, part] = (
                    message["delta_pct"],
                    asyncio.get_running_loop().time() + message["duration_s"],
                )

    def strengths(self, target=TARGET):
        now = asyncio.get_running_loop().time()
        return tuple(self.layer.get((target, ch), (0, 0))[0]
                     if self.layer.get((target, ch), (0, 0))[1] > now else 0 for ch in ("a", "b"))

    async def send(self, op, **fields):
        await self.websocket.send(json.dumps({"op": op, **fields}))

    async def device(self, *, connected=True):
        await self.send("device_info", connected=connected,
                        device_type="v3" if connected else "",
                        max_strength_a=200 if connected else 0,
                        max_strength_b=200 if connected else 0)

    async def change(self, key, value):
        self.config[key] = value
        await self.send("config_changed", key=key, value=value)


class NativeInput:
    def __init__(self, directory, gateway, *, rules=(), priority=False):
        self.path = directory / "chef-fixture.jsonl"
        self.path.touch()
        self.seq = 0
        settings = native_settings.defaults()
        settings.update(log_path=str(self.path), icons=False)
        settings["sender"].update(channel_mode="both", max_strength=30, max_strength_b=30)
        hp = initial_settings(settings)
        hp["low"].update(enter=65, exit=70, confirm=0, delay=0, strength_a=16, strength_b=22,
                         wave_a="weak_pulse", wave_b="official_tide")
        hp["drop"]["enabled"] = False
        settings["hp_feedback"] = hp
        settings['feedback_rules'] = list(rules)
        settings['playback_priority']['enabled'] = priority
        self.bridge = DGHubFeedbackBridge(native_settings.output_config(settings), gateway)
        self.session = NativeSession(settings, self.bridge, None)
        self.poll()

    def feed(self, hp=50, *, valid=True, **values):
        self.seq += 1
        packet = dict(schema=1, session="test-session", avatar_generation=0, seq=self.seq,
                      valid=valid, reason=None if valid else "out_of_mission",
                      hp=hp, max_hp=100, stamina=.8, elapsed_s=self.seq * .15, num_stims=4,
                      zone_health_sample={"kind": "baseline", "value": -1})
        packet.update(values)
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(packet) + "\n")
        self.poll()

    def poll(self):
        self.session.poll()
        self.bridge.flush()

    def arm(self):
        self.feed()
        assert self.session.set_enabled(True)
        self.feed()

    def assert_wire_outputs(self, messages, *, target=TARGET):
        assert {(m["channel"], m["delta_pct"], m.get("target_id")) for m in messages if positive(m)} >= {
            ("a", 16, target), ("b", 22, target)}
        assert {(m["channel"], m["preset"], m.get("target_id")) for m in messages if waveform(m)} >= {
            ("a", PRESET_A, target), ("b", PRESET_B, target)}
        leases = [m for m in messages if positive(m)]
        assert all(m["strength_mode"] == "rollback" and 0 < m["duration_s"] <= .5 for m in leases)
        waves = [m for m in messages if waveform(m)]
        assert all(m["op"] == "trigger" and 0 < m["duration_s"] <= 1 for m in waves)


def launcher(monkeypatch, server):
    env = {"DGHUB_HOST": "127.0.0.1", "DGHUB_PORT": str(server.sockets[0].getsockname()[1]),
           "DGHUB_TOKEN": TOKEN, "DGHUB_PLUGIN_ID": PLUGIN_ID, "DGHUB_PLUGIN_ROOT": str(ROOT)}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return DGHubGateway(HostEnvironment.from_environ())


def seen_outputs(host, messages, *, target=TARGET):
    expected = {("a", PRESET_A), ("b", PRESET_B)}
    return (host.strengths(target) == (16, 22)
            and {(m["channel"], m.get("preset")) for m in messages if waveform(m)} >= expected)


def test_native_feedback_sdk_handshake_arm_independent_waves_pause_and_stale(monkeypatch, tmp_path):
    async def run():
        host = FakeHost(json.loads((ROOT / "manifest.json").read_text(encoding="utf-8")))
        async with serve(host.connect, "127.0.0.1", 0, process_request=host.on_request) as server:
            gateway = launcher(monkeypatch, server)
            gateway.start()
            native = NativeInput(tmp_path, gateway)
            try:
                assert not native.session.set_enabled(True)
                await until(lambda: gateway.paired)
                native.feed()
                await asyncio.sleep(.08)
                assert not any(positive(m) or waveform(m) for m in host.received)
                assert zero_channels(host.received, target=TARGET) == {"a", "b"}

                native.arm()
                await until(lambda: seen_outputs(host, host.received), tick=native.poll)
                native.assert_wire_outputs(host.received)

                pause_start = len(host.received)
                native.session.set_enabled(False)
                native.feed()
                await until(lambda: zero_channels(host.received[pause_start:], target=TARGET) == {"a", "b"})
                stable_pause = len(host.received)
                await asyncio.sleep(.08)
                assert host.strengths() == (0, 0)
                assert not any(positive(m) or waveform(m) for m in host.received[stable_pause:])

                new_start = len(host.received)
                native.arm()
                await until(lambda: seen_outputs(host, host.received[new_start:]), tick=native.poll)
                await until(lambda: not native.bridge.enabled, tick=native.poll)
                await until(lambda: host.strengths() == (0, 0))
                native.feed()
                assert not native.bridge.enabled

                await host.send("stop", reason="fixture stop")
                await until(gateway.finished.is_set)
                assert not gateway.paired
            finally:
                native.session.close()
                await asyncio.to_thread(gateway.close)

    asyncio.run(run())


def test_device_and_target_generations_require_rearming(monkeypatch, tmp_path):
    async def run():
        host = FakeHost(json.loads((ROOT / "manifest.json").read_text(encoding="utf-8")))
        async with serve(host.connect, "127.0.0.1", 0, process_request=host.on_request) as server:
            gateway = launcher(monkeypatch, server)
            gateway.start()
            native = NativeInput(tmp_path, gateway)
            try:
                await until(lambda: gateway.paired)
                original_token = gateway.pairing_token()
                native.arm()
                await until(lambda: seen_outputs(host, host.received), tick=native.poll)

                disconnect_start = len(host.received)
                await host.device(connected=False)
                await until(lambda: not gateway.paired and not native.bridge.enabled, tick=native.poll)
                await until(lambda: zero_channels(host.received[disconnect_start:], target=TARGET) == {"a", "b"})
                await host.device()
                await until(lambda: gateway.paired)
                assert gateway.pairing_token() != original_token
                start = len(host.received)
                gateway.publish(original_token, {"A": {"strength": 70, "waveform": "weak_pulse"},
                                                 "B": {"strength": 0, "waveform": ""}})
                native.feed()
                await asyncio.sleep(.08)
                assert not any(positive(m) or waveform(m) for m in host.received[start:])
                assert not native.bridge.enabled

                native.arm()
                await until(lambda: seen_outputs(host, host.received[start:]), tick=native.poll)
                reroute_start = len(host.received)
                reconnect_token = gateway.pairing_token()
                await host.change("target_id", NEW_TARGET)
                await until(lambda: gateway.pairing_token() != reconnect_token and not native.bridge.enabled,
                            tick=native.poll)
                await until(lambda: zero_channels(host.received[reroute_start:], target=TARGET) == {"a", "b"})
                await host.device()
                await until(lambda: gateway.paired and gateway.pairing_token() is not None)
                assert not any(positive(m) and m.get("target_id") == NEW_TARGET
                               for m in host.received[reroute_start:])

                native.arm()
                await until(lambda: seen_outputs(host, host.received[reroute_start:], target=NEW_TARGET),
                            tick=native.poll)
                native.assert_wire_outputs(host.received[reroute_start:], target=NEW_TARGET)
            finally:
                native.session.close()
                await asyncio.to_thread(gateway.close)

    asyncio.run(run())


def test_output_interlock_and_baseline_gate(monkeypatch, tmp_path):
    async def run():
        host = FakeHost(json.loads((ROOT / "manifest.json").read_text(encoding="utf-8")),
                        config={"output_allowed": False})
        async with serve(host.connect, "127.0.0.1", 0, process_request=host.on_request) as server:
            gateway = launcher(monkeypatch, server)
            gateway.start()
            native = NativeInput(tmp_path, gateway)
            try:
                await until(lambda: zero_channels(host.received, target=TARGET) == {"a", "b"})
                native.feed()
                assert not native.session.set_enabled(True)
                assert not any(positive(m) or waveform(m) for m in host.received)

                await host.change("idle_strength", 10)
                await host.change("output_allowed", True)
                native.feed()
                await asyncio.sleep(.4)
                assert not native.session.set_enabled(True)
                assert not any(positive(m) or waveform(m) for m in host.received)

                await host.change("idle_strength", 0)
                await until(lambda: gateway.paired)
                native.arm()
                await until(lambda: seen_outputs(host, host.received), tick=native.poll)

                inhibit_start = len(host.received)
                await host.change("output_allowed", False)
                await until(lambda: not native.bridge.enabled, tick=native.poll)
                await until(lambda: zero_channels(host.received[inhibit_start:], target=TARGET) == {"a", "b"})
                assert not any(m.get("strength_mode") == "permanent" or m["op"] == "set_config"
                               for m in host.received)
                assert host.strengths() == (0, 0)
            finally:
                native.session.close()
                await asyncio.to_thread(gateway.close)

    asyncio.run(run())


def test_rejected_handshake_never_sends_output(monkeypatch):
    async def run():
        host = FakeHost(json.loads((ROOT / "manifest.json").read_text(encoding="utf-8")), accept=False)
        async with serve(host.connect, "127.0.0.1", 0, process_request=host.on_request) as server:
            gateway = launcher(monkeypatch, server)
            gateway.start()
            try:
                await until(gateway.finished.is_set)
                assert not gateway.paired
                assert gateway.error and TOKEN not in gateway.error
                assert [m["op"] for m in host.received] == ["hello"]
            finally:
                await asyncio.to_thread(gateway.close)

    asyncio.run(run())


@pytest.mark.parametrize("host", ["192.0.2.1", "example.com", "127.0.0.1:5"])
def test_environment_rejects_non_local_endpoint_without_printing_token(monkeypatch, host):
    env = {"DGHUB_HOST": host, "DGHUB_PORT": "49152", "DGHUB_TOKEN": TOKEN,
           "DGHUB_PLUGIN_ID": PLUGIN_ID, "DGHUB_PLUGIN_ROOT": str(ROOT)}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(ValueError) as caught:
        HostEnvironment.from_environ()
    assert TOKEN not in str(caught.value)



@pytest.mark.parametrize("explicit_stop", [True, False])
def test_active_output_stops_with_host_and_leases_expire_on_disconnect(monkeypatch, tmp_path, explicit_stop):
    async def run():
        host = FakeHost(json.loads((ROOT / "manifest.json").read_text(encoding="utf-8")))
        async with serve(host.connect, "127.0.0.1", 0, process_request=host.on_request) as server:
            gateway = launcher(monkeypatch, server)
            gateway.start()
            native = NativeInput(tmp_path, gateway)
            try:
                await until(lambda: gateway.paired)
                native.arm()
                await until(lambda: seen_outputs(host, host.received), tick=native.poll)
                stop_index = len(host.received)
                if explicit_stop:
                    await host.send("stop", reason="fixture stop")
                else:
                    await host.websocket.close(code=1001, reason="fixture disconnect")
                await until(gateway.finished.is_set, tick=native.poll)
                assert not gateway.paired
                native.feed()
                assert not native.bridge.enabled
                assert not any(positive(m) or waveform(m) for m in host.received[stop_index:])
                if explicit_stop:
                    assert zero_channels(host.received[stop_index:], target=TARGET) == {"a", "b"}
                    assert not gateway.error
                else:
                    assert gateway.error and TOKEN not in gateway.error
                await until(lambda: host.strengths() == (0, 0))
            finally:
                native.session.close()
                await asyncio.to_thread(gateway.close)

    asyncio.run(run())


@asynccontextmanager
async def sdk_session(monkeypatch, tmp_path, **options):
    manifest = json.loads((ROOT / "manifest.json").read_text(encoding="utf-8"))
    host = FakeHost(manifest)
    async with serve(host.connect, "127.0.0.1", 0, process_request=host.on_request) as server:
        gateway = launcher(monkeypatch, server)
        gateway.start()
        native = NativeInput(tmp_path, gateway, **options)
        try:
            await until(lambda: gateway.paired)
            yield host, gateway, native
        finally:
            native.session.close()
            await asyncio.to_thread(gateway.close)


@pytest.mark.parametrize("event", ["missed_poll", "repaired", "pause"])
def test_respawn_must_not_rearm_after_interruption(monkeypatch, tmp_path, event):
    async def run():
        async with sdk_session(monkeypatch, tmp_path) as (host, gateway, native):
            native.arm()
            await until(lambda: seen_outputs(host, host.received), tick=native.poll)
            native.feed(0)
            # No native poll between the last frame and the respawn. The host
            # transport continues to run on its own thread during this gap.
            if event == "missed_poll":
                await asyncio.sleep(.85)
            elif event == "repaired":
                old_pair = gateway.pairing_token()
                await host.device(connected=False)
                await until(lambda: not gateway.paired)
                await host.device()
                await until(lambda: gateway.paired)
                assert gateway.pairing_token() != old_pair
            else:
                native.session.set_enabled(False)
            await until(lambda: host.strengths() == (0, 0))
            index = len(host.received)
            for _ in range(3):
                native.feed(50, avatar_generation=1)
                assert not native.bridge.enabled
                await asyncio.sleep(.06)
            assert not any(positive(m) or waveform(m) for m in host.received[index:])
            assert host.strengths() == (0, 0)
            assert native.session.set_enabled(True)
            native.feed(50, avatar_generation=1)
            await until(lambda: seen_outputs(host, host.received[index:]), tick=native.poll)

    asyncio.run(run())


def test_first_frame_death_then_normal_respawn(monkeypatch, tmp_path):
    async def run():
        async with sdk_session(monkeypatch, tmp_path) as (host, gateway, native):
            native.feed(100)
            assert native.session.set_enabled(True)
            native.feed(0)
            assert [c.kind for c in native.session.last_commands] == ["death_pulse"]
            native.feed(0)
            assert not native.session.last_commands
            native.feed(50, avatar_generation=1)
            assert native.bridge.enabled
            await until(lambda: seen_outputs(host, host.received), tick=native.poll)

    asyncio.run(run())


@pytest.mark.parametrize("priority", [False, True])
def test_native_conditions_reach_host_and_clear_independently(monkeypatch, tmp_path, priority):
    async def run():
        fields = ["limb.chest.bleeding", "limb.arm_left.broken", "limb.arm_right.broken",
                  "limb.leg_left.broken", "limb.leg_right.broken"]
        rules = [dict(id=f"part{i}", name=f"part{i}", mode="sustain",
                      strength_a=7+i, strength_b=0, waveform_a="weak_pulse",
                      conditions=[dict(field=field, operator="eq", value=True)])
                 for i, field in enumerate(fields)]
        rules.append(dict(id="empty", name="empty", mode="sustain",
                          strength_a=0, strength_b=9, waveform_b="official_tide",
                          conditions=[dict(field="weapon.ultimatum.chamber", operator="eq", value="empty")]))
        ready = dict(type="ultimatum", capacity=1, rounds=1, magazines=0,
                     chamber_state="ready", chamber_empty=False)
        empty = dict(ready, rounds=0, chamber_state="empty", chamber_empty=True)
        async with sdk_session(monkeypatch, tmp_path, rules=rules, priority=priority) as (host, _, native):
            async def sample(a, b, index=None, level=0, weapon=None):
                digits = list("f" * 16)
                if index is not None:
                    digits[-2-index] = format(level, "x")
                native.feed(100, weapon=weapon, zone_health_sample=None,
                            zone_diagnostic=dict(status="read", lua_type="string", value="".join(digits)))
                assert tuple(native.session.last_outputs[k]["strength"] for k in ("A", "B")) == (a, b)
                await until(lambda: host.strengths() == (a, b), tick=native.poll, timeout=1.5)

            native.feed(100, weapon=ready)
            assert native.session.set_enabled(True)
            await sample(0, 9, weapon=empty)
            for i in range(5):
                await sample(0, 9, i, 1)
                await sample(7+i, 9, i)
                assert native.session.state.ultimatum_empty_retained
                await sample(0, 9, i, 3)
            await sample(0, 0, weapon=ready)
            assert not native.session.state.ultimatum_empty_retained
            await sample(9, 9, 2, weapon=empty)
            native.session.set_enabled(False)
            await until(lambda: host.strengths() == (0, 0))
            assert not native.bridge.enabled

    asyncio.run(run())


def test_preview_uses_only_the_local_mixer_even_with_a_host(monkeypatch, tmp_path):
    import queue
    import time
    from native_app import SessionWorker

    class NoAccess:
        def __getattr__(self, name):
            raise AssertionError(f"Preview touched the DGHub host: {name}")

    log = tmp_path / "preview-input.jsonl"
    log.touch()
    settings = native_settings.defaults()
    settings.update(log_path=str(log), icons=False)
    events = queue.Queue()
    worker = SessionWorker(settings, False, events, gateway=NoAccess(), log_folder=tmp_path)
    assert worker.gateway is None

    def snapshot(predicate):
        cutoff = time.monotonic() + 3
        while time.monotonic() < cutoff:
            kind, data = events.get(timeout=3)
            assert kind != "error", data
            if kind == "snapshot" and predicate(data):
                return data
        pytest.fail("preview did not produce the requested status")

    def feed(seq):
        packet = dict(schema=1, session="preview", avatar_generation=0, seq=seq,
                      valid=True, reason=None, hp=33, max_hp=100, stamina=.4,
                      elapsed_s=seq * .15, num_stims=2)
        with log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(packet) + "\n")

    worker.start()
    try:
        snapshot(lambda data: not data["bridge"]["enabled"])
        feed(1)
        snapshot(lambda data: data["state"].valid)
        worker.commands.put("toggle")
        snapshot(lambda data: data["bridge"]["enabled"])
        feed(2)
        preview = snapshot(lambda data: data["state"].seq == 2)
        assert preview["bridge"]["enabled"]
        assert worker.backend is None
        worker.commands.put("pause")
        snapshot(lambda data: not data["bridge"]["enabled"])
    finally:
        worker.stop()
        worker.join(timeout=4)
        assert not worker.is_alive()

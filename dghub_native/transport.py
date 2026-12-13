"""DGHub SDK v1 transport for the R8 desktop plugin.

The native worker publishes a short-lived snapshot. Only the WebSocket thread
writes control messages or advances host configuration and routing.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from ipaddress import ip_address
import json
import logging
import math
import os
from pathlib import Path
import threading
import time
from urllib.parse import quote

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from dghub_plugin.preset_catalog import fetch_catalog_snapshot
from dghub_native.manifest import DEFAULT_PRESETS, PLUGIN_ID, PRESET_KEYS, manifest


CHANNELS = ("A", "B")
STRENGTH_LEASE = .30
STRENGTH_REFRESH = .10
SNAPSHOT_TIMEOUT = .18
_WIRE_LOG = logging.Logger("helldiver.dghub_r8.wire", level=logging.CRITICAL)
_WIRE_LOG.addHandler(logging.NullHandler())


class _LocalConnect(connect):
    def process_redirect(self, exc):
        return exc


@dataclass(frozen=True)
class HostEnvironment:
    host: str
    port: int
    token: str = field(repr=False)
    plugin_root: Path

    @classmethod
    def from_environ(cls, environ=None):
        data = os.environ if environ is None else environ
        try:
            host = data["DGHUB_HOST"]
            host = "127.0.0.1" if host == "localhost" else host
            port = data["DGHUB_PORT"]
            token = data["DGHUB_TOKEN"]
            root = Path(data["DGHUB_PLUGIN_ROOT"])
            if (not ip_address(host).is_loopback or not port.isascii() or not port.isdigit()
                    or not 1 <= int(port) <= 65535 or not 1 <= len(token) <= 4096
                    or any(ord(char) < 32 for char in token) or data["DGHUB_PLUGIN_ID"] != PLUGIN_ID
                    or not root.is_absolute() or not (root / "manifest.json").is_file()):
                raise ValueError
            return cls(host, int(port), token, root.resolve())
        except (KeyError, OSError, TypeError, ValueError):
            raise ValueError("请从 DGHub 插件中心启用 R8 插件。") from None

    def uri(self):
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"ws://{host}:{self.port}/ws/plugin?token={quote(self.token, safe='')}"


@dataclass(frozen=True)
class _HostConfig:
    target: str | None
    allows_output: bool
    zero_baseline: bool
    presets: dict[str, str]

    @classmethod
    def parse(cls, data):
        allowed = data.get("output_allowed", True)
        enabled = data.get("enabled", True)
        baseline = data.get("idle_strength", 0)
        target = data.get("target_id") or None
        if type(allowed) is not bool or type(enabled) is not bool or type(baseline) is not int:
            raise ValueError("Invalid host output configuration")
        if target is not None and (not isinstance(target, str) or not 1 <= len(target) <= 128
                                   or any(ord(char) < 32 for char in target)):
            raise ValueError("Invalid host target")
        presets = {wave: data.get(key, DEFAULT_PRESETS[wave]) for wave, key in PRESET_KEYS.items()}
        if any(not isinstance(name, str) or len(name) > 128 or any(ord(char) < 32 for char in name)
               for name in presets.values()):
            raise ValueError("Invalid waveform preset")
        return cls(target, enabled and allowed, baseline == 0, presets)


@dataclass(frozen=True)
class _Output:
    strength: int = 0
    waveform: str = ""
    rule: str = ""


@dataclass
class _Delivery:
    strength: int = 0
    renew_at: float = 0.0
    wave: tuple[str, str] | None = None
    wave_until: float = 0.0


class DGHubGateway:
    def __init__(self, environment, *, catalog_loader=fetch_catalog_snapshot):
        self.environment = environment
        self.catalog_loader = catalog_loader
        self.finished = threading.Event()
        self.error = ""
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="DGHub SDK", daemon=True)
        self._lock = threading.Lock()
        self._config_data = {}
        self._config = None
        self._catalog = None
        self._device = None
        self._generation = 0
        self._ready_at = math.inf
        self._intent = None
        self._intent_expires = 0.0
        self._revision = 0
        self._clear_routes = set()
        self._delivered = {channel: _Delivery() for channel in CHANNELS}
        self._last_status = None
        self._source = ("pending", "等待任务内的兼容日志读数")

    def start(self):
        self._thread.start()

    def close(self):
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=4)

    @property
    def paired(self):
        return self.pairing_token() is not None

    def _pairing_token(self):
        if (not self._stop.is_set() and not self.finished.is_set()
                and self._config and self._config.allows_output and self._config.zero_baseline
                and self._catalog is not None and self._device and self._device[:2] == (True, "v3")
                and max(self._device[2:]) > 0 and time.monotonic() >= self._ready_at):
            return self._generation
        return None

    def pairing_token(self):
        with self._lock:
            return self._pairing_token()

    def publish(self, token, outputs):
        offer = tuple(
            _Output(item["strength"], item["waveform"], item.get("rule_id", ""))
            for item in (outputs[channel] for channel in CHANNELS)
        )
        if any(type(value.strength) is not int or not 0 <= value.strength <= 100 for value in offer):
            raise ValueError("Invalid R8 channel strength")
        with self._lock:
            if token is None or token != self._pairing_token():
                return
            if offer != self._intent:
                self._revision += 1
                self._intent = offer
            self._intent_expires = time.monotonic() + SNAPSHOT_TIMEOUT

    def clear(self, token):
        with self._lock:
            if token is not None and token == self._generation and self._intent is not None:
                self._intent = None
                self._revision += 1
                self._clear_routes.add(self._config.target)

    def report_source(self, valid):
        with self._lock:
            self._source = (("ok", "已收到有效任务读数") if valid
                            else ("pending", "等待任务内的兼容日志读数"))

    def _invalidate(self, *targets):
        # Called with the lock held, before exposing a new generation.
        self._generation += 1
        self._revision += 1
        self._intent = None
        self._ready_at = time.monotonic() + STRENGTH_LEASE
        self._clear_routes.update(targets)

    def _run(self):
        try:
            asyncio.run(self._session())
        except _HostError as exc:
            self.error = str(exc)
        except Exception:
            self.error = "DGHub 会话中断。请在插件中心停用后重新启用。"
        finally:
            self._stop.set()
            self.finished.set()

    async def _session(self):
        async with _LocalConnect(self.environment.uri(), open_timeout=3, close_timeout=.25,
                                 ping_interval=2, ping_timeout=2, max_size=65536, max_queue=16,
                                 proxy=None, logger=_WIRE_LOG) as socket:
            await self._write(socket, {"op": "hello", "token": self.environment.token,
                                       "manifest": manifest()})
            ack = await asyncio.wait_for(self._receive(socket), 3)
            if (ack.get("op") != "hello_ack" or ack.get("accepted") is not True
                    or str(ack.get("sdk_version", "")).split(".")[0] != "1"):
                raise _HostError("DGHub 拒绝了 SDK v1 握手。")
            catalog_task = asyncio.create_task(self.catalog_loader(self.environment))
            incoming = asyncio.create_task(self._receive(socket))
            started = time.monotonic()
            try:
                while not self._stop.is_set():
                    if catalog_task is not None and catalog_task.done():
                        try:
                            catalog, _fingerprint = catalog_task.result()
                        except Exception:
                            raise _HostError("无法校验 DGHub 的 V3 波形目录。") from None
                        with self._lock:
                            self._catalog = catalog
                        catalog_task = None
                    done, _ = await asyncio.wait((incoming,), timeout=.02)
                    if incoming in done:
                        packet = incoming.result()
                        if packet.get("op") == "stop":
                            return
                        self._handle(packet)
                        incoming = asyncio.create_task(self._receive(socket))
                    if self._config is None and time.monotonic() - started > 5:
                        raise _HostError("DGHub 未发送插件配置。")
                    await self._drive(socket)
            finally:
                tasks = [task for task in (incoming, catalog_task) if task is not None]
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await self._stop_output(socket)

    @staticmethod
    async def _receive(socket):
        raw = await socket.recv()
        if not isinstance(raw, str):
            raise ValueError("Expected a text message")
        packet = json.loads(raw)
        if not isinstance(packet, dict):
            raise ValueError("Expected a message object")
        return packet

    def _handle(self, message):
        op = message.get("op")
        if op in {"config", "config_changed"}:
            if op == "config":
                data = message.get("data")
                if not isinstance(data, dict):
                    raise ValueError("Expected a configuration object")
            else:
                key = message.get("key")
                if self._config is None or not isinstance(key, str):
                    raise ValueError("Unexpected configuration change")
                data = {**self._config_data, key: message.get("value")}
            config = _HostConfig.parse(data)
            with self._lock:
                previous = self._config
                self._config_data = data
                self._config = config
                if previous != config:
                    if previous is not None and previous.target != config.target:
                        self._device = None
                        self._invalidate(previous.target, config.target)
                    else:
                        self._invalidate(config.target)
        elif op == "device_info":
            connected = message.get("connected")
            kind = message.get("device_type", "")
            limits = tuple(message.get(name, 0) for name in ("max_strength_a", "max_strength_b"))
            if (type(connected) is not bool or kind not in ("", "v2", "v3")
                    or any(type(limit) is not int or not 0 <= limit <= 200 for limit in limits)):
                raise ValueError("Invalid DGHub device information")
            with self._lock:
                device = (connected, kind, *limits)
                if device != self._device:
                    self._device = device
                    if self._config is not None:
                        self._invalidate(self._config.target)
        # SDK keepalive uses native WebSocket control frames on DGHub 1.9.x.

    @staticmethod
    async def _write(socket, packet, *, target=None):
        if target is not None:
            packet = {**packet, "target_id": target}
        await asyncio.wait_for(socket.send(json.dumps(packet, ensure_ascii=False, allow_nan=False)), .15)

    async def _send_zeros(self, socket, target):
        for channel in CHANNELS:
            await self._write(socket, {"op": "set_strength", "channel": channel.lower(), "pct": 0},
                              target=target)
        self._delivered = {channel: _Delivery() for channel in CHANNELS}

    async def _stop_output(self, socket):
        with self._lock:
            self._stop.set()
            targets = set(self._clear_routes)
            if self._config is not None:
                targets.add(self._config.target)
        for target in targets:
            try:
                await self._send_zeros(socket, target)
            except (ConnectionClosed, TimeoutError):
                return

    def _is_current(self, revision):
        with self._lock:
            return (self._revision == revision and self._pairing_token() is not None
                    and time.monotonic() < self._intent_expires)

    async def _drive(self, socket):
        now = time.monotonic()
        with self._lock:
            config = self._config
            if config is None:
                return
            if self._intent is not None and now >= self._intent_expires:
                if any(value.strength for value in self._intent):
                    self._invalidate(config.target)
                else:
                    self._intent = None
            routes, self._clear_routes = self._clear_routes, set()
            enabled = self._pairing_token() is not None
            outputs = self._intent if enabled and self._intent else (_Output(), _Output())
            revision = self._revision
            catalog = self._catalog
            limits = self._device[2:] if self._device else (0, 0)
        for target in routes:
            await self._send_zeros(socket, target)
        for channel, value, limit in zip(CHANNELS, outputs, limits):
            info = catalog.get(config.presets.get(value.waveform)) if catalog and limit else None
            await self._send_channel(socket, config.target, channel, value, info, revision)
        await self._status(socket, config, catalog, enabled)

    async def _send_channel(self, socket, target, channel, value, info, revision):
        delivery = self._delivered[channel]
        if not value.strength or info is None:
            if delivery.strength:
                await self._write(socket, {"op": "set_strength", "channel": channel.lower(), "pct": 0},
                                  target=target)
                self._delivered[channel] = _Delivery()
            return
        now = time.monotonic()
        wave = (info.name, value.rule)
        if wave != delivery.wave or now >= delivery.wave_until:
            if not self._is_current(revision):
                return
            duration = 1.0 if info.random else min(info.cycle_seconds, 300)
            await self._write(socket, {"op": "trigger", "action": "waveform", "preset": info.name,
                                       "duration_s": duration, "channel": channel.lower()}, target=target)
            delivery.wave = wave
            delivery.wave_until = time.monotonic() + duration
        if value.strength != delivery.strength or now >= delivery.renew_at:
            if not self._is_current(revision):
                return
            await self._write(socket, {"op": "trigger", "action": "strength", "channel": channel.lower(),
                                       "delta_pct": value.strength, "strength_mode": "rollback",
                                       "duration_s": STRENGTH_LEASE}, target=target)
            delivery.strength = value.strength
            delivery.renew_at = time.monotonic() + STRENGTH_REFRESH

    async def _status(self, socket, config, catalog, enabled):
        strengths = tuple(self._delivered[channel].strength for channel in CHANNELS)
        missing = tuple(name for name in config.presets.values() if catalog is not None and name not in catalog)
        with self._lock:
            source_state, source_detail = self._source
        state = (config.zero_baseline, config.allows_output, catalog is not None, enabled,
                 strengths, source_state, missing)
        if state == self._last_status:
            return
        if not config.zero_baseline:
            display = "请将本插件的待机强度设为 0"
        elif not config.allows_output:
            display = "反馈输出已关闭"
        elif not enabled:
            display = "等待 DGHub 连接 V3 设备"
        elif any(strengths):
            display = "R8 反馈输出"
        else:
            display = "已连接 · 等待读数或 F8"
        waveform_step = ("pending", "正在读取 DGHub 的 V3 预设")
        if catalog is not None:
            waveform_step = (("warn", f"{len(missing)} 项映射不可用，请在插件配置页选择已有预设")
                             if missing else ("ok", "波形映射已校验"))
        fields = {"display_status": display, "requested_a_pct": strengths[0], "requested_b_pct": strengths[1],
                  "startup_check": {"title": "R8 启动检查", "steps": [
                      {"key": "plugin", "title": "插件", "state": "ok", "detail": "已连接 DGHub SDK v1"},
                      {"key": "source", "title": "任务读数", "state": source_state, "detail": source_detail},
                      {"key": "waveforms", "title": "波形预设",
                       "state": waveform_step[0], "detail": waveform_step[1]},
                  ]}}
        await self._write(socket, {"op": "status", "fields": fields})
        self._last_status = state


class _HostError(Exception):
    pass
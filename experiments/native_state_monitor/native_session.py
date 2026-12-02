"""One live Chef reader shared by the test window, overlay and output bridge."""
from __future__ import annotations

import time
from dataclasses import replace
from pathlib import Path

from custom_data_source import CustomDataSource, load_manifest
from monitor import Monitor
from native_hud import HudModel, HudState, NativeFeedbackLogger, StimFeedbackConfig, StimFeedbackController
from native_hp import HpFeedback
from native_rules import FeedbackRules, observations


class NativeSession:
    def __init__(self, settings: dict, bridge, decision_log: Path | None, *, clock=time.monotonic,
                 icon_reader=None, mode="live") -> None:
        from icon_feedback import IconFeedbackConfig, NativeIconFeedbackController
        from native_output import NativeVitalsFeedbackController

        self.settings = settings
        self.bridge = bridge
        self.clock = clock
        self.mode = mode
        self.monitor = Monitor(settings["log_path"], clock=clock, stale_s=0.6)
        source_path = settings.get("custom_source_path")
        self.custom_source = CustomDataSource(load_manifest(Path(source_path))) if source_path else None
        self._next_source_poll = -float("inf")
        self.model = HudModel()
        self.logger = NativeFeedbackLogger(str(decision_log) if decision_log is not None else None)
        self.stim = StimFeedbackController(StimFeedbackConfig(
            strength_4=tuple(settings["stim_strength_4"]),
            strength_6=tuple(settings["stim_strength_6"]),
            hp_heal_strength=15))
        self.icons = NativeIconFeedbackController(IconFeedbackConfig(
            count_strengths=tuple(settings["icon_strengths"])))
        self.vitals = NativeVitalsFeedbackController({"sender": settings["sender"], "trigger": settings["trigger"]})
        hp = settings.get("hp_feedback")
        self.hp_feedback = HpFeedback(hp) if hp is not None else None
        self.rules = FeedbackRules(settings.get("feedback_rules", []))
        self.playback_enabled = settings.get("playback_priority", {}).get("enabled", False)
        self.legacy = settings.get("legacy_feedback", {})
        self.active_rules = ()
        self.icon_reader = icon_reader
        self.state = HudState(reason="waiting")
        self.last_commands = []
        self.last_outputs = {}
        self._avatar = None
        self._last_read = -float("inf")
        self._last_icons = -float("inf")
        self._icon_result = None
        self.closed = False
        self._healing_until = -float("inf")

    def _reset_controllers(self, *, preserve_challenge: bool = False) -> None:
        self.stim.reset()
        self.icons.reset()
        self.vitals.reset(preserve_challenge=preserve_challenge)
        if self.hp_feedback is not None:
            self.hp_feedback.reset()
        self.rules.reset()
        self.active_rules = ()
        self._healing_until = -float("inf")

    def set_enabled(self, enabled: bool) -> bool:
        self._reset_controllers()
        if not enabled:
            self.bridge.stop()
            return False
        if not self.state.valid or self.state.dead or self.clock() - self._last_read > 0.6:
            return False
        self.bridge.set_enabled(True)
        enabled = self.bridge.enabled
        if enabled and self.hp_feedback is not None:
            self.hp_feedback.update(self.state, self.clock())
        if enabled and self.rules.rules:
            self.rules.update(observations(self.state, source=self.custom_source), self.clock(), seed=True)
        return enabled

    def _read_icons(self, state: HudState, now: float) -> dict | None:
        if self.icon_reader is None:
            return None
        if not state.valid or state.dead:
            if self._icon_result is not None and hasattr(self.icon_reader, "reset"):
                self.icon_reader.reset()
            self._icon_result = None
            self._last_icons = -float("inf")
            return None
        if now - self._last_icons >= 0.10:
            self._icon_result = self.icon_reader.read()
            self._last_icons = now
        return self._icon_result

    def _channel_strengths(self, commands: list) -> list:
        result = []
        sender = self.settings["sender"]
        for command in commands:
            if command.kind == "sustain_start":
                event, reference = "injury_pulse", 20
            elif command.kind in ("heal_pulse", "stim_pulse"):
                event, reference = "heal_pulse", 15
            else:
                result.append(command)
                continue
            strength = min(100, round(command.strength * sender[event + "_strength"] / reference))
            strength_b = min(100, round(command.strength * sender[event + "_strength_b"] / reference))
            result.append(replace(command, strength=strength, strength_b=strength_b))
        return result

    def poll(self) -> bool:
        if self.closed:
            return False
        changed = False
        revoked_rule_ids = frozenset()
        if self.custom_source is not None:
            now = self.clock()
            if now >= self._next_source_poll:
                previous = self.custom_source.sample
                current = self.custom_source.poll(now)
                self._next_source_poll = now + 0.1
                changed = current != previous
                if previous.run != current.run:
                    revoked_rule_ids = self.rules.reset_external()
                elif changed and current.status == "ready":
                    prefix = f"custom.{self.custom_source.manifest.source_id}."
                    missing = {prefix + key for key, value in previous.values.items()
                               if value is not None and current.values.get(key) is None}
                    if missing:
                        revoked_rule_ids = self.rules.reset_external(missing)
        rule_events = []
        saw_native = False
        for state in self.model.poll(self.monitor):
            saw_native = True
            now = self.clock()
            avatar = (state.session, state.generation)
            respawned = (state.valid and not state.dead and self.state.valid and self.state.dead
                         and state.session == self.state.session)
            resume_after_respawn = False
            if avatar != self._avatar:
                if self._avatar is not None:
                    resume_after_respawn = (state.valid and avatar[0] == self._avatar[0]
                                            and self.bridge.enabled)
                    self.bridge.stop()
                self._reset_controllers(preserve_challenge=(self._avatar is not None
                                                            and avatar[0] == self._avatar[0]))
                if resume_after_respawn and respawned and self.rules.rules:
                    self.rules.update(observations(self.state), now, seed=True, dead=True)
                self._avatar = avatar
                self._icon_result = None
                self._last_icons = -float("inf")
                if self.icon_reader is not None and hasattr(self.icon_reader, "reset"):
                    self.icon_reader.reset()
            if state.valid:
                self._last_read = now
            icons = self._read_icons(state, now)
            if icons is not None:
                state = replace(state, icon_count=icons.get("count"),
                                icon_parts=tuple(icons.get("parts") or ()), icon_observation=icons)
            self.state = state
            commands = self.vitals.update(state, now)
            if not self.legacy.get("death", True):
                commands = [command for command in commands if command.kind != "death_pulse"]
            low_health = self.vitals.low_health
            low_strengths = None
            if self.hp_feedback is not None:
                commands.extend(self.hp_feedback.update(state, now))
                low_health = self.hp_feedback.low_active
                low_strengths = self.hp_feedback.low_strengths
            stim_commands = []
            if state.valid and not state.dead:
                stim_commands = self.stim.update(state, now)
                if self.legacy.get("stim", True):
                    commands.extend(stim_commands)
            else:
                self.stim.reset()
            if self.legacy.get("limb", True):
                commands.extend(self.icons.update(
                    icons or {}, now, levels=state.levels,
                    valid=state.valid and not state.dead and self.icon_reader is not None,
                    session=state.session, generation=state.generation))
            commands = self._channel_strengths(commands)
            if state.valid and not state.dead:
                for command in commands:
                    if command.kind in ("stim_pulse", "heal_pulse"):
                        self._healing_until = now + 2.0
            else:
                self._healing_until = -float("inf")
            layers, outgoing = (), []
            if self.rules.rules and (self.bridge.enabled or resume_after_respawn):
                values = observations(state, source=self.custom_source,
                                      self_stim=self.stim.self_stim_detected,
                                      heal_detected=self.stim.heal_detected, respawned=respawned)
                layers, outgoing = self.rules.update(values, now, dead=bool(state.dead))
            continuous = dict(valid=state.valid, dead=bool(state.dead),
                              hp=None if state.hp_pct is None else state.hp_pct / 100,
                              low_health=low_health, low_health_strengths=low_strengths,
                              death_active=self.vitals.death_active and self.legacy.get("death", True),
                              healing=now < self._healing_until)
            if self.playback_enabled:
                continuous["frame_commands"] = commands
            if self.rules.rules:
                continuous["rule_layers"] = layers
                if self.playback_enabled:
                    continuous["cancelled_rule_ids"] = revoked_rule_ids | self.rules.invalid_rule_ids
            self.bridge.tick(now, **continuous)
            if resume_after_respawn and self.bridge.set_enabled(True):
                self.bridge.tick(now, **continuous)
            revoked_rule_ids = frozenset()
            if self.bridge.enabled:
                if not self.playback_enabled:
                    self.bridge.ingest(commands, now)
                self.last_commands = commands + outgoing
                rule_events.extend(outgoing)
            else:
                self.last_commands = []
                if self.hp_feedback is not None:
                    self.hp_feedback.reset()
            self.last_outputs = self.bridge.outputs(now)
            self.logger.write(mode=self.mode, state=state, commands=self.last_commands,
                              outputs=self.last_outputs)
            changed = True
        if saw_native and rule_events:
            self.last_commands = [command for command in self.last_commands if command.kind != "rule"] + rule_events
        now = self.clock()
        if revoked_rule_ids and not saw_native:
            self.bridge.clear_rule_layers(revoked_rule_ids, now)
        self.bridge.tick(now)
        self.last_outputs = self.bridge.outputs(now)
        if not self.bridge.enabled:
            if self.rules.rules:
                self.rules.reset()
            self.active_rules = ()
        else:
            self.active_rules = self.rules.active_names(now)
        return changed

    def close(self) -> None:
        self.closed = True
        try:
            self.bridge.close()
        finally:
            if self.icon_reader is not None:
                self.icon_reader.close()

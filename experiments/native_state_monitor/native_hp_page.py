"""HP rules and A/B settings for the native desktop."""
from __future__ import annotations

import copy
import tkinter as tk
from tkinter import messagebox, ttk

import native_settings
from native_ui import Details, page_heading
from src.waveforms import WAVEFORM_NAMES


_UNITS = {"百分比／百分点": "percent", "游戏 HP": "raw"}
_CHANNELS = {"仅 A": "a", "仅 B": "b", "A+B": "both"}
_SHAPES = {"固定": "fixed", "分档": "step", "线性曲线": "linear"}
_WAVES = {label: key for key, label in WAVEFORM_NAMES.items()}
_STRENGTH = {"相加": "sum", "取高": "max", "按优先级取值": "priority"}
_WAVEFORM = {"优先级最高": "priority", "强度最高": "max"}
_EXCLUSIVE = {"都参与合成": "none", "低血量独占": "low", "掉血独占": "drop", "按优先级独占": "both"}
_RETRIGGER = {"忽略": "ignore", "从头播放": "restart", "延长本次": "extend"}


def _number_text(value):
    return str(int(value)) if isinstance(value, float) and value.is_integer() else str(value)


class HpPage(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent, style="Page.TFrame")
        self.app = app
        self._fields = {}
        self._channels = {}
        self._unit_labels = {}
        self._tabs = {}
        self._panes = {}
        self._selected = None
        self._filling = False
        self._refresh_job = None
        self._visible = False
        self._guide_draft = None
        self._baseline = None

        heading = page_heading(self, "反馈规则 / HP", "HP 反馈")
        self.save_button = ttk.Button(heading, text="保存规则", style="Accent.TButton", command=self.save)
        self.save_button.pack(side="right", anchor="s")
        ttk.Button(heading, text="返回反馈规则", style="Quiet.TButton",
                   command=lambda: app.navigate("feedback")).pack(side="right", anchor="s", padx=8)
        self.notice = tk.StringVar(master=self)
        self.notice_label = ttk.Label(self, textvariable=self.notice, style="PageNote.TLabel")
        self.notice_label.pack(fill="x", pady=(0, 8))

        panel = ttk.Frame(self, style="Panel.TFrame")
        panel.pack(fill="x")
        tab_bar = ttk.Frame(panel, padding=(12, 10))
        tab_bar.pack(fill="x")
        ttk.Separator(panel).pack(fill="x")
        editor = ttk.Frame(panel, padding=(18, 15))
        editor.pack(fill="x")
        for key, title in (("drop", "掉血短提示"), ("low", "低血量持续"), ("mix", "A/B 合成")):
            button = ttk.Button(tab_bar, text=title, style="Tab.TButton", command=lambda name=key: self.select(name))
            button.pack(side="left", padx=(0, 3))
            self._tabs[key] = button
            pane = self._panes[key] = ttk.Frame(editor)
            if key == "mix":
                self._build_mix(pane)
            else:
                self._build_rule(pane, key)
        self.set_preset(native_settings.hp_preset(app.settings), clean=True)
        self.select("drop")

    def _field(self, parent, group, key, title, row, column, *, choices=None, focus=False):
        area = ttk.Frame(parent)
        area.grid(row=row, column=column, sticky="ew", padx=(0, 5) if column == 0 else (5, 0), pady=(0, 8))
        label = ttk.Label(area, text=title, style="Focus.TLabel" if focus else "Muted.TLabel")
        label.pack(anchor="w", pady=(0, 3))
        if key in ("enter", "exit", "minimum"):
            self._unit_labels[group, key] = (label, title)
        variable = tk.StringVar(master=self)
        if choices:
            control = ttk.Combobox(area, textvariable=variable, values=tuple(choices), state="readonly", width=13)
        else:
            control = ttk.Entry(area, textvariable=variable, width=12, style="Focus.TEntry" if focus else "TEntry")
        control.pack(fill="x")
        parent.columnconfigure(column, weight=1, uniform="fields")
        self._bind_field(group, key, variable, choices)

    def _bind_field(self, group, key, variable, choices=None):
        self._fields[group, key] = (variable, choices)
        variable.trace_add("write", self._edited)

    def _build_rule(self, parent, group):
        is_drop = group == "drop"
        header = ttk.Frame(parent)
        header.pack(fill="x", pady=(0, 11))
        ttk.Label(header, text="触发与播放" if is_drop else "进入与退出", style="Section.TLabel").pack(side="left")
        enabled = tk.BooleanVar(master=self)
        ttk.Checkbutton(header, text="启用", variable=enabled).pack(side="right")
        self._bind_field(group, "enabled", enabled)
        trigger = ttk.Frame(parent)
        trigger.pack(fill="x")
        if is_drop:
            fields = (("minimum", "最少掉血量"), ("window", "统计窗口（秒）"),
                      ("duration", "播放时长（秒）"), ("cooldown", "冷却时间（秒）"))
        else:
            fields = (("enter", "低于此血量进入"), ("exit", "达到此血量退出"),
                      ("confirm", "确认时间（秒）"), ("delay", "确认后延迟（秒）"))
        for index, (key, title) in enumerate(fields):
            self._field(trigger, group, key, title, index // 2, index % 2, focus=key == "duration")

        more = Details(parent, "更多播放设置" if is_drop else "计算单位")
        more.pack(fill="x", pady=(0, 6))
        self._field(more.content, group, "unit", "计算单位", 0, 0, choices=_UNITS)
        if is_drop:
            self._field(more.content, group, "delay", "确认后延迟（秒）", 0, 1)
            self._field(more.content, group, "retrigger", "播放中再次触发", 1, 0, choices=_RETRIGGER)
            ttk.Label(more.content, text="窗口为 0 时比较相邻读数。", style="Muted.TLabel").grid(
                row=1, column=1, sticky="sw", pady=(0, 10))

        ttk.Separator(parent).pack(fill="x", pady=(4, 11))
        ttk.Label(parent, text="通道输出", style="Section.TLabel").pack(anchor="w", pady=(0, 5))
        outputs = ttk.Frame(parent)
        outputs.pack(fill="x")
        outputs.columnconfigure(1, weight=2, uniform="channel-fields")
        outputs.columnconfigure(2, weight=3, uniform="channel-fields")
        ttk.Label(outputs, text="固定强度", style="Muted.TLabel").grid(row=0, column=1, sticky="w", padx=(8, 0))
        ttk.Label(outputs, text="波形", style="Muted.TLabel").grid(row=0, column=2, sticky="w", padx=(8, 0))
        for row, channel in enumerate(("a", "b"), 1):
            route = tk.BooleanVar(master=self)
            self._channels[group, channel] = route
            route.trace_add("write", self._edited)
            ttk.Checkbutton(outputs, text=channel.upper(), variable=route).grid(row=row, column=0, sticky="w")
            strength, wave = tk.StringVar(master=self), tk.StringVar(master=self)
            self._bind_field(group, f"strength_{channel}", strength)
            self._bind_field(group, f"wave_{channel}", wave, _WAVES)
            ttk.Entry(outputs, textvariable=strength, width=5).grid(
                row=row, column=1, sticky="ew", padx=(8, 0), pady=(4, 0))
            ttk.Combobox(outputs, textvariable=wave, values=tuple(_WAVES), state="readonly", width=13).grid(
                row=row, column=2, sticky="ew", padx=(8, 0), pady=(4, 0))

        curve = Details(parent, "强度分档与曲线")
        curve.pack(fill="x", pady=(8, 0))
        self._field(curve.content, group, "shape", "强度模式", 0, 0, choices=_SHAPES)
        self._field(curve.content, group, "points", "读数、A、B", 0, 1)
        ttk.Label(curve.content, text="示例 20,16,12 / 50,8,4", style="Muted.TLabel").grid(
            row=1, column=0, columnspan=2, sticky="w")

    def _build_mix(self, parent):
        ttk.Label(parent, text="设备通道与上限", style="Section.TLabel").pack(anchor="w", pady=(0, 9))
        channels = ttk.Frame(parent)
        channels.pack(fill="x")
        self._field(channels, "sender", "channel_mode", "设备通道", 0, 0, choices=_CHANNELS)
        self._field(channels, "sender", "max_strength", "A 总强度上限", 1, 0)
        self._field(channels, "sender", "max_strength_b", "B 总强度上限", 1, 1)
        ttk.Separator(parent).pack(fill="x", pady=(2, 9))
        settings = ttk.Frame(parent)
        settings.pack(fill="x")
        for column, channel in enumerate(("A", "B")):
            group = ttk.Frame(settings)
            group.grid(row=0, column=column, sticky="new", padx=(0, 5) if column == 0 else (5, 0))
            settings.columnconfigure(column, weight=1, uniform="channel-settings")
            ttk.Label(group, text=f"通道 {channel}", style="Section.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 7))
            for row, (key, label, choices) in enumerate((
                    ("strength", "强度合成", _STRENGTH), ("waveform", "波形来源", _WAVEFORM),
                    ("exclusive", "独占模式", _EXCLUSIVE)), 1):
                self._field(group, channel, key, label, row, 0, choices=choices)
            priorities = Details(group, "规则优先级")
            priorities.grid(row=4, column=0, sticky="ew")
            self._field(priorities.content, channel, "low_priority", "低血量", 0, 0)
            self._field(priorities.content, channel, "drop_priority", "掉血", 1, 0)
        ttk.Label(parent, text="优先级数字越大越优先，同分时掉血优先。", style="Muted.TLabel").pack(
            anchor="w", pady=(6, 0))

    def select(self, key):
        if self._selected is not None:
            self._panes[self._selected].pack_forget()
        self._selected = key
        self._panes[key].pack(fill="x")
        for name, button in self._tabs.items():
            button.configure(style="Selected.Tab.TButton" if name == key else "Tab.TButton")

    def _values(self):
        return tuple(variable.get() for variable, _ in self._fields.values()) + tuple(
            variable.get() for variable in self._channels.values())

    @property
    def dirty(self):
        return self._values() != self._baseline

    def set_preset(self, profile, *, clean=False):
        self._filling = True
        try:
            rules = profile["hp_feedback"]
            for (group, key), (variable, choices) in self._fields.items():
                value = (profile["channels"] if group == "sender" else rules[group])[key]
                if choices:
                    value = next(label for label, option in choices.items() if option == value)
                elif key == "points":
                    value = " / ".join(",".join(_number_text(x) for x in point) for point in value)
                elif type(value) is float:
                    value = _number_text(value)
                variable.set(value)
            for (group, channel), route in self._channels.items():
                route.set(rules[group]["channels"] in ("both", channel))
        finally:
            self._filling = False
        self._refresh_units()
        if clean:
            self._baseline = self._values()
        self._edited()

    def configured(self):
        settings = copy.deepcopy(self.app.settings)
        rules = settings["hp_feedback"] = {section: {} for section in ("low", "drop", "A", "B")}
        for (group, key), (variable, choices) in self._fields.items():
            value = variable.get()
            if choices:
                value = choices[value]
            elif key == "points":
                value = [point.strip().split(",") for point in value.split("/")] if value.strip() else []
            target = settings["sender"] if group == "sender" else rules[group]
            target[key] = value
        for group in ("low", "drop"):
            a, b = (self._channels[group, channel].get() for channel in ("a", "b"))
            if not (a or b) and rules[group]["enabled"]:
                title = "低血量持续" if group == "low" else "掉血短提示"
                raise ValueError(f"{title}至少需要一个输出通道")
            rules[group]["channels"] = "both" if a == b else "a" if a else "b"
        return native_settings.validate(settings)

    def activate(self):
        self._visible = True
        if not self.dirty and self._guide_draft is None:
            self.set_preset(native_settings.hp_preset(self.app.settings), clean=True)
        self._refresh_notice()

    def deactivate(self):
        self._visible = False
        self._cancel_refresh()

    def update_controls(self):
        enabled = self._guide_draft is None and not self.app.is_running()
        self.save_button.configure(state="normal" if enabled else "disabled")

    def _edited(self, *_args):
        if self._filling or not self._visible:
            return
        self._refresh_units()
        self._cancel_refresh()
        self._refresh_job = self.after(140, self._refresh_notice)

    def _cancel_refresh(self):
        if self._refresh_job is not None:
            self.after_cancel(self._refresh_job)
            self._refresh_job = None

    def _refresh_units(self):
        for (group, _field), (label, title) in self._unit_labels.items():
            unit = self._fields[group, "unit"][0].get()
            suffix = "HP" if unit == "游戏 HP" else "百分点" if group == "drop" else "%"
            label.configure(text=f"{title}（{suffix}）")

    def _refresh_notice(self):
        self._cancel_refresh()
        try:
            self.configured()
        except (ValueError, KeyError, tk.TclError) as exc:
            self.notice_label.configure(style="PageError.TLabel")
            self.notice.set(str(exc))
            return
        self.notice_label.configure(style="PageNote.TLabel")
        self.notice.set("使用导航 · 演示规则" if self._guide_draft is not None else
                        "草稿未保存" if self.dirty else "保存后下次读取生效")

    def save(self):
        if self.app.is_running() or self._guide_draft is not None:
            return
        try:
            self.app.save_settings(self.configured())
        except (OSError, ValueError, KeyError) as exc:
            messagebox.showerror("HP 规则未保存", str(exc), parent=self)
            return
        self._baseline = self._values()
        self._refresh_notice()
        self.notice.set("规则已保存，下次读取生效。")
        self.app.add_history("已保存 HP 反馈规则")

    def begin_guide(self):
        if self._guide_draft is None:
            self._guide_draft = self._values()
            self.set_preset(native_settings.demo_preset())
        self.select("drop")
        self.update_controls()

    def end_guide(self):
        if self._guide_draft is None:
            return
        fields = self._guide_draft
        self._filling = True
        try:
            variables = [variable for variable, _ in self._fields.values()]
            for variable, value in zip(variables + list(self._channels.values()), fields):
                variable.set(value)
        finally:
            self._filling = False
        self._guide_draft = None
        self.update_controls()
        self._edited()

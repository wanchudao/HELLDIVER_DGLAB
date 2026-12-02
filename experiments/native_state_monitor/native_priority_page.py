"""Configure A/B playback priority and what happens to interrupted feedback."""
from __future__ import annotations

import copy
from dataclasses import dataclass
import math
import tkinter as tk
from tkinter import ttk

from native_hp import initial_settings
from native_ui import Details, page_heading
from src.playback_priority import (BUILTIN_RULES, DEFAULT_INTERRUPTION, default_playback_priority, playback_order,
                                   validate_playback_priority)


_STRENGTH = {
    "sum": "将强度相加",
    "max": "取最高强度",
    "priority": "使用优先规则的强度",
}
_INTERRUPTION = {
    "skip": "跳过这次",
    "remaining": "在原结束时间前续播",
    "queue": "排队补播",
}


@dataclass(frozen=True)
class _RuleInfo:
    name: str
    enabled: bool
    timed: bool


def _catalog(settings):
    hp = settings["hp_feedback"] or initial_settings(settings)
    legacy = settings["legacy_feedback"]
    enabled = {
        "builtin.hp_low": hp["low"]["enabled"],
        "builtin.hp_drop": hp["drop"]["enabled"],
        "builtin.limb": legacy["limb"],
        "builtin.stim": legacy["stim"],
        "builtin.heal": legacy["stim"],
        "builtin.healing_tail": legacy["stim"],
        "builtin.death": legacy["death"],
    }
    sustained = {"builtin.hp_low", "builtin.limb", "builtin.healing_tail"}
    if settings["trigger"]["death_feedback_mode"] != "pulse":
        sustained.add("builtin.death")
    entries = {
        identity: _RuleInfo(title, enabled[identity], identity not in sustained)
        for identity, title in BUILTIN_RULES.items()
    }
    entries.update({
        rule["id"]: _RuleInfo(rule["name"], rule["enabled"], rule["mode"] != "sustain")
        for rule in settings["feedback_rules"]
    })
    return entries


class PlaybackPriorityPage(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent, style="Page.TFrame")
        self.app = app
        self._channel = "A"
        self._selected = None
        self._loaded = None
        self._draft = {}
        self._catalog = {}
        self._rendered_rows = {}
        self._default_order = []
        self._filling = False
        self._dragged = None
        self._drag_start = 0
        self._drag_y = 0
        self._dragging = False
        self._scroll_job = None
        self.notice = tk.StringVar(master=self)
        self.lock_note = tk.StringVar(master=self)
        self.policy_note = tk.StringVar(master=self)
        self.selection_title = tk.StringVar(master=self)
        self.rule_note = tk.StringVar(master=self)
        self.enabled = tk.BooleanVar(master=self)
        self.strength = tk.StringVar(master=self)
        self.timeout = tk.StringVar(master=self)
        self.interruption = tk.StringVar(master=self)

        header = page_heading(self, "反馈规则", "播放优先级")
        self.save_button = ttk.Button(header, text="保存设置", style="Accent.TButton", command=self.save)
        self.save_button.pack(side="right", anchor="s")
        self.notice_label = ttk.Label(self, textvariable=self.notice, style="PageNote.TLabel",
                                      wraplength=500, justify="left")
        self.notice_label.pack(fill="x", pady=(0, 5))
        ttk.Label(self, textvariable=self.lock_note, style="PageNote.TLabel", wraplength=500,
                  justify="left").pack(fill="x", pady=(0, 5))

        panel = ttk.Frame(self, style="Panel.TFrame", padding=(14, 12))
        panel.pack(fill="x")
        self.enable_check = ttk.Checkbutton(panel, text="启用自定义播放排行", variable=self.enabled,
                                            command=self._show_policy)
        self.enable_check.pack(anchor="w")
        ttk.Label(panel, textvariable=self.policy_note, style="Muted.TLabel", wraplength=480,
                  justify="left").pack(anchor="w", pady=(3, 8))

        tabs = ttk.Frame(panel)
        tabs.pack(fill="x")
        self._tabs = {}
        for channel in ("A", "B"):
            button = ttk.Button(tabs, text=f"通道 {channel}", style="Tab.TButton",
                                command=lambda key=channel: self.select_channel(key))
            button.pack(side="left", padx=(0, 5))
            self._tabs[channel] = button
        rules = ttk.Frame(self, style="Panel.TFrame", padding=(14, 12))
        rules.pack(fill="x", pady=(11, 0))
        list_header = ttk.Frame(rules)
        list_header.pack(fill="x")
        ttk.Label(list_header, text="规则排行", style="Section.TLabel").pack(side="left")
        self.reset_button = ttk.Button(list_header, text="恢复默认排行", style="Quiet.TButton",
                                       command=self.reset_order)
        self.reset_button.pack(side="right")
        ttk.Label(rules, text="按住规则拖动。越靠上越优先。",
                  style="Muted.TLabel", wraplength=480, justify="left").pack(anchor="w", pady=(3, 7))
        table = ttk.Frame(rules)
        table.pack(fill="x")
        self.tree = ttk.Treeview(table, columns=("drag", "title", "state"), show="headings",
                                 height=7, selectmode="browse")
        for key, label, width, minwidth, stretch in (
                ("drag", "拖动", 52, 45, False),
                ("title", "规则", 250, 112, True),
                ("state", "类型 / 配置状态", 152, 118, False)):
            self.tree.heading(key, text=label)
            self.tree.column(key, width=width, minwidth=minwidth, stretch=stretch)
        self.tree.column("drag", anchor="center")
        scroll = ttk.Scrollbar(table, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="x", expand=True)
        self.tree.bind("<<TreeviewSelect>>", self._select_rule)
        self.tree.bind("<ButtonPress-1>", self._begin_drag)
        self.tree.bind("<B1-Motion>", self._drag_row)
        self.tree.bind("<ButtonRelease-1>", self._finish_drag)
        self.tree.bind("<Unmap>", self._finish_drag)
        self.tree.bind("<MouseWheel>", self._wheel)
        self.tree.bind("<Alt-Up>", lambda event: self._move_selected(-1))
        self.tree.bind("<Alt-Down>", lambda event: self._move_selected(1))

        details = Details(self, "强度与抢占设置")
        details.pack(fill="x", pady=(8, 0))
        advanced = ttk.Frame(details.content, style="Panel.TFrame", padding=(14, 10))
        advanced.pack(fill="x")
        self.strength_box = self._field(advanced, "重叠时的强度", self.strength, _STRENGTH)
        self.timeout_field = self._field(advanced, "最长排队时间（秒）", self.timeout)
        ttk.Separator(advanced).pack(fill="x", pady=(0, 9))
        ttk.Label(advanced, textvariable=self.selection_title, style="Section.TLabel", wraplength=480,
                  justify="left").pack(anchor="w", pady=(0, 5))
        self.interruption_box = self._field(advanced, "短提示被抢占时", self.interruption, _INTERRUPTION)
        ttk.Label(advanced, textvariable=self.rule_note, style="Muted.TLabel", wraplength=480,
                  justify="left").pack(anchor="w", pady=(3, 0))
        self.strength.trace_add("write", self._edit_channel)
        self.timeout.trace_add("write", self._edit_channel)
        self.interruption.trace_add("write", self._edit_rule)
        self.activate()

    @staticmethod
    def _field(parent, title, variable, options=None):
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=(0, 6))
        ttk.Label(row, text=title, style="Muted.TLabel").pack(anchor="w", pady=(0, 2))
        if options:
            control = ttk.Combobox(row, textvariable=variable, width=19,
                                   values=tuple(options.values()), state="readonly")
        else:
            control = ttk.Entry(row, textvariable=variable, width=12)
        control.pack(fill="x")
        return control

    @staticmethod
    def _key(labels, value):
        return next(key for key, label in labels.items() if label == value)

    def activate(self):
        config = self.app.settings.get("playback_priority") or default_playback_priority()
        self._catalog = _catalog(self.app.settings)
        custom_rules = self.app.settings["feedback_rules"]
        self._default_order = playback_order({}, custom_rules)
        if config != self._loaded:
            self._loaded = copy.deepcopy(config)
            self._draft = {key: copy.deepcopy(config[key]) for key in ("A", "B")}
            self.enabled.set(config["enabled"])
        for values in self._draft.values():
            values["order"] = playback_order(values, custom_rules)
            values["rules"] = {identity: rule for identity, rule in values["rules"].items()
                               if identity in self._catalog}
        self._show_policy()
        self.select_channel(self._channel)

    def _show_policy(self):
        text = ("保存后，下次开始读取时按新排行播放。" if self.enabled.get()
                else "可先调整 A/B 排行，勾选启用后保存。")
        self.policy_note.set(text)

    def select_channel(self, key):
        self._finish_drag()
        self._channel = key
        values = self._draft[key]
        self._filling = True
        try:
            self.strength.set(_STRENGTH[values["strength"]])
            self.timeout.set(values["queue_timeout"])
        finally:
            self._filling = False
        for item, button in self._tabs.items():
            mode = self.app.settings["sender"]["channel_mode"]
            active = mode == "both" or mode == item.lower()
            button.configure(style="Selected.Tab.TButton" if item == key else "Tab.TButton",
                             text=f"通道 {item}" if active else f"通道 {item} · 未启用")
        self._render_rows()

    def _interruption(self, identity):
        return self._draft[self._channel]["rules"].get(identity, {}).get("interruption", DEFAULT_INTERRUPTION)

    def _row_values(self, identity):
        rule = self._catalog[identity]
        kind = "短提示" if rule.timed else "持续"
        status = "已启用" if rule.enabled else "已关闭"
        return "≡", rule.name, f"{kind} · {status}"

    def _render_rows(self):
        order = self._draft[self._channel]["order"]
        current = self.tree.get_children()
        stale = set(current) - self._catalog.keys()
        if stale:
            self.tree.delete(*stale)
        rows = {identity: self._row_values(identity) for identity in order}
        for identity, values in rows.items():
            if identity not in self._rendered_rows:
                self.tree.insert("", "end", iid=identity, values=values)
            elif values != self._rendered_rows[identity]:
                self.tree.item(identity, values=values)
        self._rendered_rows = rows
        if current != tuple(order):
            self.tree.set_children("", *order)
        identity = self._selected if self._selected in self._catalog else order[0]
        if self.tree.selection() != (identity,):
            self.tree.selection_set(identity)
            self.tree.see(identity)
        self._select_rule(force=True)

    def _select_rule(self, _event=None, *, force=False):
        selection = self.tree.selection()
        if not selection or selection[0] not in self._catalog:
            return
        if not force and self._selected == selection[0]:
            return
        self._selected = selection[0]
        identity = self._selected
        rule = self._catalog[identity]
        self._filling = True
        try:
            interruption = _INTERRUPTION[self._interruption(identity)] if rule.timed else "仅用于短提示"
            self.interruption.set(interruption)
        finally:
            self._filling = False
        self.selection_title.set(f"通道 {self._channel} · {rule.name}")
        note = ("跳过会结束本次。在原结束时间前续播会继续计时。排队补播会暂停计时，超时则丢弃。"
                if rule.timed else "持续反馈只在条件仍成立时参与播放。")
        self.rule_note.set(note)
        self.update_controls()

    def _edit_channel(self, *_):
        if self._filling:
            return
        self._draft[self._channel].update(strength=self._key(_STRENGTH, self.strength.get()),
                                          queue_timeout=self.timeout.get())

    def _edit_rule(self, *_):
        if self._filling or self._selected is None or not self._catalog[self._selected].timed:
            return
        interruption = self._key(_INTERRUPTION, self.interruption.get())
        self._draft[self._channel]["rules"][self._selected] = {"interruption": interruption}

    def _writable(self):
        return not self.app.is_running() and not self.app.guide_running

    def update_controls(self):
        running = self.app.is_running()
        guided = self.app.guide_running
        writable = not (running or guided)
        note = "点顶部「停止全部」后可修改设置。" if running else "结束使用导航后可修改设置。" if guided else ""
        self.lock_note.set(note)
        for control in (self.save_button, self.enable_check, self.timeout_field):
            control.configure(state="normal" if writable else "disabled")
        self.strength_box.configure(state="readonly" if writable else "disabled")
        timed = self._selected in self._catalog and self._catalog[self._selected].timed
        self.interruption_box.configure(state="readonly" if writable and timed else "disabled")
        self._update_reset()
        if not writable:
            self._finish_drag()

    def _update_reset(self):
        changed = self._draft[self._channel]["order"] != self._default_order
        state = "normal" if self._writable() and changed else "disabled"
        if str(self.reset_button.cget("state")) != state:
            self.reset_button.configure(state=state)

    def _begin_drag(self, event):
        self._finish_drag()
        if self._writable():
            self._dragged = self.tree.identify_row(event.y)
            self._drag_start = event.y

    def _drag_row(self, event):
        if not self._dragged or not self._writable():
            return
        if not self._dragging and abs(event.y - self._drag_start) < 4:
            return "break"
        if not self._dragging:
            self._dragging = True
            self.tree.configure(cursor="fleur")
        self._drag_y = event.y
        self._place_dragged()
        if self._scroll_job is None and self._scroll_direction():
            self._scroll_job = self.after(65, self._drag_scroll)
        return "break"

    def _place_dragged(self):
        y = min(self._drag_y, self.tree.winfo_height() - 3)
        target = self.tree.identify_row(y)
        if target == self._dragged:
            return
        top_edge = y <= 0 or self.tree.identify_region(24, y) == "heading"
        old = self.tree.index(self._dragged)
        if target:
            bounds = self.tree.bbox(target)
            if not bounds:
                return
            _, top, _, height = bounds
            slot = self.tree.index(target) + (y >= top + height / 2)
        elif top_edge and self.tree.yview()[0] == 0:
            slot = 0
        elif not top_edge and self.tree.yview()[1] == 1:
            slot = len(self.tree.get_children())
        else:
            return
        self._move_row(self._dragged, slot - (old < slot))

    def _scroll_direction(self):
        first, last = self.tree.yview()
        if self._drag_y < 48 and first > 0:
            return -1
        if self._drag_y >= self.tree.winfo_height() - 22 and last < 1:
            return 1
        return 0

    def _drag_scroll(self):
        self._scroll_job = None
        if not self._dragging or not self._writable():
            return
        direction = self._scroll_direction()
        if direction:
            outside = self._drag_y < 0 or self._drag_y >= self.tree.winfo_height()
            self.tree.yview_scroll(direction * (2 if outside else 1), "units")
            self._place_dragged()
            self._scroll_job = self.after(65, self._drag_scroll)

    def _finish_drag(self, _event=None):
        if self._scroll_job is not None:
            self.after_cancel(self._scroll_job)
            self._scroll_job = None
        if self._dragging:
            self.tree.configure(cursor="")
        self._dragged = None
        self._dragging = False

    def _move_selected(self, direction):
        if self._writable() and self._selected in self._catalog:
            self._move_row(self._selected, self.tree.index(self._selected) + direction)
            self.tree.see(self._selected)
        return "break"

    def _move_row(self, identity, index):
        order = self._draft[self._channel]["order"]
        if 0 <= index < len(order) and self.tree.index(identity) != index:
            self.tree.move(identity, "", index)
            self._draft[self._channel]["order"] = list(self.tree.get_children())
            self._update_reset()

    def _wheel(self, event):
        direction = -int(event.delta / 120)
        first, last = self.tree.yview()
        if (direction < 0 and first > 0) or (direction > 0 and last < 1):
            self.tree.yview_scroll(direction, "units")
            return "break"

    def reset_order(self):
        if self._writable():
            self._finish_drag()
            self._draft[self._channel]["order"] = self._default_order.copy()
            self._render_rows()

    @staticmethod
    def _number(value, minimum, maximum, label):
        try:
            number = float(value)
            if math.isfinite(number) and minimum <= number <= maximum:
                return number
        except (ValueError, OverflowError):
            pass
        raise ValueError(f"{label}需填写 {minimum:g} 到 {maximum:g} 之间的数字。")

    def _collect(self):
        values = copy.deepcopy(self._draft)
        for key, config in values.items():
            config["queue_timeout"] = self._number(config["queue_timeout"], 1, 60, f"通道 {key} 排队时间")
        return validate_playback_priority(dict(enabled=self.enabled.get(), **values),
                                          custom_rules=self.app.settings["feedback_rules"])

    def save(self):
        if not self._writable():
            return
        self._finish_drag()
        try:
            values = self._collect()
            self.app.save_settings(dict(self.app.settings, playback_priority=values))
        except (OSError, ValueError) as exc:
            self.notice.set(f"设置未保存。{exc}")
            self.notice_label.configure(style="PageError.TLabel")
            return
        self.activate()
        self.notice.set("设置已保存，下次开始读取后生效。")
        self.notice_label.configure(style="PageNote.TLabel")

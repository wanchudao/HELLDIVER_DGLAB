"""Native editor for conditions and feedback actions from real input fields."""
from __future__ import annotations

import copy
import math
from pathlib import Path
import tkinter as tk
from tkinter import messagebox, ttk
from uuid import uuid4

from custom_data_source import load_manifest
from native_rules import available_fields, validate_rules
from native_ui import Details, page_heading
from src.waveforms import WAVEFORM_NAMES


_CATEGORIES = {
    "all": "全部", "hp": "生命值", "stamina": "体力", "stim": "治疗针",
    "limb": "肢体 / DEBUFF", "death": "死亡与复活", "weapon": "武器", "external": "自定义数据源",
}
_MODES = {
    "sustain": "条件成立期间持续", "enter": "进入条件时短响",
    "exit": "离开条件时短响", "change": "读数变化时短响",
    "increase": "读数增加时短响", "decrease": "读数减少时短响",
    "repeat": "条件成立期间重复",
}
_LOGIC = {"all": "全部满足", "any": "任一满足", "at_least": "至少满足 N 项"}
_OPERATORS = {"eq": "等于", "ne": "不等于", "lt": "小于", "lte": "小于等于",
              "gt": "大于", "gte": "大于等于"}
_NUMBER_TYPES = {"integer", "number"}
_WAVE_BY_LABEL = {label: key for key, label in WAVEFORM_NAMES.items()}
_BOOLEAN = {True: "是", False: "否"}
_NUMBERS = {
    "confirm": ("确认时间（秒）", 0), "delay": ("确认后延迟（秒）", 0),
    "duration": ("播放时长（秒）", .65), "cooldown": ("冷却或重复间隔（秒）", 0),
    "min_change": ("最小变化量", 1), "window": ("变化统计窗口（秒）", 0),
    "strength_a": ("A 强度", 10), "strength_b": ("B 强度", 0),
}
_EXAMPLES = {
    "hp": ("hp.percent", "lt", 25, "sustain", "低血量提示"),
    "stamina": ("stamina.percent", "lt", 20, "sustain", "体力不足"),
    "stim": ("stim.count", "eq", 1, "enter", "仅剩一针"),
    "limb": ("limb.leg_break", "eq", "both", "sustain", "双腿断伤"),
    "death": ("player.dead", "eq", True, "enter", "死亡提示"),
    "weapon": ("weapon.recoilless.chamber_empty", "eq", True, "enter", "无后坐力炮空膛"),
}


def _category(field):
    prefix = field.split(".", 1)[0]
    return {"player": "death", "custom": "external"}.get(prefix, prefix)


def _plain(value):
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _default_value(spec):
    choices = spec.get("choices")
    if choices:
        return next(iter(choices))
    return True if spec["type"] == "boolean" else ""


class CustomRulesPage(ttk.Frame):
    """Edit saved rules in place; the active feedback session uses its own snapshot."""

    def __init__(self, parent, app):
        super().__init__(parent, style="Page.TFrame")
        self.app = app
        self._category = "all"
        self._draft = None
        self._draft_id = None
        self._draft_baseline = None
        self._choosing = False
        self._fields = {}
        self._rules_cache = {}
        self._manifest_error = None
        self.notice = tk.StringVar(master=self)

        header = page_heading(self, "反馈配置", "自定义规则")
        self.new_button = ttk.Button(header, text="新建规则", style="Accent.TButton", command=self.new_rule)
        self.new_button.pack(side="right", anchor="s")
        filters = ttk.Frame(self, style="Page.TFrame")
        filters.pack(fill="x", pady=(0, 9))
        self._filters = {}
        for index, (key, title) in enumerate(_CATEGORIES.items()):
            button = ttk.Button(filters, text=title, style="Tab.TButton",
                                command=lambda current=key: self.focus_category(current))
            button.grid(row=index // 4, column=index % 4, sticky="w", padx=(0, 4), pady=2)
            self._filters[key] = button
        self._filter_columns = 4
        filters.bind("<Configure>", self._layout_filters)

        list_panel = ttk.Frame(self, style="Panel.TFrame", padding=(13, 11))
        list_panel.pack(fill="x")
        self.list_title = tk.StringVar(master=self, value="已保存规则")
        head = ttk.Frame(list_panel)
        head.pack(fill="x", pady=(0, 7))
        ttk.Label(head, textvariable=self.list_title, style="Section.TLabel").pack(side="left")
        self.source_button = ttk.Button(head, text="配置数据源", style="Quiet.TButton",
                                        command=lambda: self.app.show_page("sources"))
        self._table = ttk.Frame(list_panel)
        self._tree = ttk.Treeview(self._table, columns=("name", "sources", "mode", "state"), show="headings",
                                  selectmode="browse", height=4)
        self._table_scroll = ttk.Scrollbar(self._table, orient="vertical", command=self._tree.yview)
        self._tree.configure(yscrollcommand=self._table_scroll.set)
        for key, title, width, minwidth, stretch in (
                ("name", "名称", 200, 125, True), ("sources", "来源", 136, 95, True),
                ("mode", "触发方式", 140, 114, True), ("state", "状态", 65, 50, False)):
            self._tree.heading(key, text=title)
            self._tree.column(key, width=width, minwidth=minwidth, stretch=stretch, anchor="w")
        self._tree.pack(side="left", fill="both", expand=True)
        self._tree.bind("<<TreeviewSelect>>", self._select_saved)
        self._empty = ttk.Label(list_panel, style="Muted.TLabel", wraplength=480)
        self._empty.pack(fill="x", pady=(7, 0))

        self._edit_host = ttk.Frame(self, style="Page.TFrame")
        self._edit_host.pack(fill="x", pady=(11, 0))
        self._notice_label = ttk.Label(self, textvariable=self.notice, style="PageNote.TLabel",
                                       justify="left", wraplength=480)
        self._notice_label.pack(fill="x", pady=(7, 0))
        self._form_note = tk.StringVar(master=self)
        self.activate()

    def activate(self):
        self._refresh_fields()
        self._refresh_list()
        self.update_controls()

    def deactivate(self):
        # Retain the draft when visiting data-source settings.
        pass

    def focus_category(self, key):
        key = "external" if key in ("source", "custom") else key
        self._category = key if key in _CATEGORIES else "all"
        self.activate()

    def _layout_filters(self, event):
        widths = [button.winfo_reqwidth() + 4 for button in self._filters.values()]
        columns = next((count for count in (4, 3, 2)
                        if sum(max(widths[index::count]) for index in range(count)) <= event.width), 1)
        if columns != self._filter_columns:
            self._filter_columns = columns
            for index, button in enumerate(self._filters.values()):
                button.grid_configure(row=index // columns, column=index % columns)

    def update_controls(self):
        can_edit = not getattr(self.app, "guide_running", False)
        self.new_button.configure(state="normal" if can_edit and len(self._rules_cache) < 32 else "disabled")
        if self._draft is not None:
            writable = can_edit and not self.app.is_running()
            self._save_button.configure(state="normal" if writable else "disabled")
            self._duplicate_button.configure(state="normal" if can_edit and len(self._rules_cache) < 32 else "disabled")
            saved = self._draft_id in self._rules_cache
            self._delete_button.configure(state="normal" if writable and saved else "disabled")
            self._form_note.set("" if writable else "停止全部后可保存规则。" if can_edit else "结束使用导航后可保存规则。")

    def _refresh_fields(self):
        source = getattr(self.app, "custom_path", None)
        path = source.get().strip() if source is not None else self.app.settings.get("custom_source_path", "")
        manifest = None
        self._manifest_error = None
        if path:
            try:
                manifest = load_manifest(Path(path))
            except (OSError, ValueError, RecursionError) as exc:
                self._manifest_error = str(exc)
        self._fields = available_fields(manifest)
        for row in getattr(self, "_conditions", ()):
            row.refresh_catalog()

    def _refresh_list(self):
        self._rules_cache = {rule["id"]: rule for rule in self.app.settings.get("feedback_rules", ())}
        visible = [
            rule for rule in self._rules_cache.values()
            if self._category == "all" or any(_category(row["field"]) == self._category for row in rule["conditions"])
        ]
        items = self._tree.get_children()
        if items:
            self._tree.delete(*items)
        for rule in visible:
            groups = dict.fromkeys(_CATEGORIES.get(_category(cond["field"]), "其他")
                                   for cond in rule["conditions"])
            summary = "、".join(groups)
            self._tree.insert("", "end", iid=rule["id"],
                              values=(rule["name"], summary, _MODES.get(rule["mode"], rule["mode"]),
                                      "已启用" if rule["enabled"] else "已关闭"))
        if self._draft_id and self._tree.exists(self._draft_id):
            self._tree.selection_set(self._draft_id)
        self.list_title.set(f"已保存规则  ·  {len(visible)}")
        if visible:
            self._tree.configure(height=min(4, len(visible)))
            self._table.pack(fill="x", before=self._empty)
        else:
            self._table.pack_forget()
        if len(visible) > 4:
            self._table_scroll.pack(side="right", fill="y", before=self._tree)
        else:
            self._table_scroll.pack_forget()
        for key, button in self._filters.items():
            button.configure(style="Selected.Tab.TButton" if key == self._category else "Tab.TButton")
        if self._category == "external":
            self.source_button.pack(side="right")
            external_fields = any(_category(key) == "external" for key in self._fields)
            if not external_fields:
                self._empty.configure(text=self._manifest_error or "在「数据与设备」选择来源配置后，字段会出现在条件列表。")
                return
        else:
            self.source_button.pack_forget()
        if visible:
            self._empty.configure(text="")
        elif self._category == "all":
            self._empty.configure(text="选择上方的数据类别，再点「新建规则」。")
        else:
            self._empty.configure(text=f"点「新建规则」，从一条{_CATEGORIES[self._category]}条件开始。")

    def _select_saved(self, _event):
        selection = self._tree.selection()
        if not selection or self._choosing or selection[0] == self._draft_id:
            return
        selected = selection[0]
        if selected not in self._rules_cache:
            return
        if self._accept_replacement():
            self._open(self._rules_cache[selected])
        else:
            self._choosing = True
            try:
                if self._draft_id and self._tree.exists(self._draft_id):
                    self._tree.selection_set(self._draft_id)
                else:
                    self._tree.selection_remove(selected)
            finally:
                self._choosing = False

    def _accept_replacement(self):
        return (self._draft is None or self._raw() == self._draft_baseline or messagebox.askyesno(
            "切换规则", "放弃这个未保存的草稿？", parent=self))

    def _set_notice(self, text, *, error=False):
        self.notice.set(text)
        self._notice_label.configure(style="PageError.TLabel" if error else "PageNote.TLabel")

    def new_rule(self):
        if (getattr(self.app, "guide_running", False) or len(self._rules_cache) >= 32
                or not self._accept_replacement()):
            return
        self._refresh_fields()
        category = "hp" if self._category == "all" else self._category
        candidates = [key for key in self._fields if _category(key) == category]
        if not candidates:
            self._set_notice("先在「数据与设备」选择自定义数据源，再回来新建规则。", error=True)
            return
        example = _EXAMPLES.get(category)
        if example and example[0] in candidates:
            field, operator, value, mode, name = example
        else:
            field = candidates[0]
            value = _default_value(self._fields[field])
            operator, mode, name = "eq", "enter", "自定义来源提醒"
        rule = {
            "id": uuid4().hex, "name": name, "enabled": False, "mode": mode,
            "logic": "all", "at_least": 1, "conditions": [{"field": field, "operator": operator, "value": value}],
            "confirm": 0, "delay": 0, "duration": .65, "cooldown": 0,
            "min_change": 0, "window": 0, "strength_a": 10, "strength_b": 0,
            "waveform_a": "weak_pulse", "waveform_b": "weak_pulse", "priority": 0,
        }
        self._open(rule)
        self._set_notice("新规则为关闭状态。核对条件、波形和强度后，可勾选启用。")

    def _open(self, rule):
        for child in self._edit_host.winfo_children():
            child.destroy()
        self._set_notice("")
        self._draft = copy.deepcopy(rule)
        self._draft_id = rule["id"]
        self._controls = {}
        self._conditions = []

        panel = ttk.Frame(self._edit_host, style="Panel.TFrame", padding=13)
        panel.pack(fill="x")
        header = ttk.Frame(panel)
        header.pack(fill="x", pady=(0, 7))
        ttk.Label(header, text="编辑规则", style="Section.TLabel").pack(side="left")
        self._enabled = tk.BooleanVar(master=self, value=bool(rule["enabled"]))
        ttk.Checkbutton(header, text="启用", variable=self._enabled).pack(side="right")
        general = ttk.Frame(panel)
        general.pack(fill="x")
        self._entry(general, "name", "规则名称", rule["name"], row=0, column=0)
        self._entry(general, "mode", "触发方式", _MODES[rule["mode"]],
                    row=0, column=1, choices=tuple(_MODES.values()), callback=self._update_mode)

        ttk.Separator(panel).pack(fill="x", pady=9)
        pattern = ttk.Frame(panel)
        pattern.pack(fill="x")
        self._entry(pattern, "logic", "条件组合", _LOGIC[rule["logic"]], row=0, column=0,
                    choices=tuple(_LOGIC.values()), callback=self._update_logic)
        self._at_least = self._entry(pattern, "at_least", "最少满足项数", rule.get("at_least", 1), row=0, column=1)
        self._condition_frame = ttk.Frame(panel)
        self._condition_frame.pack(fill="x")
        self._add_button = ttk.Button(panel, text="添加条件", style="Quiet.TButton", command=self._add_condition)
        self._add_button.pack(anchor="w")
        self._mode_note = tk.StringVar(master=self)
        self._mode_note_label = ttk.Label(panel, textvariable=self._mode_note, style="Muted.TLabel", wraplength=480)
        self._mode_note_label.pack(fill="x", pady=(4, 0))
        self._hp_zero_note = ttk.Label(panel, style="PageNote.TLabel", wraplength=480, justify="left",
                                       text="生命值等于 0 属于死亡状态。要做死亡提示，请用「死亡与复活 · 死亡」条件。")
        for condition in rule["conditions"]:
            self._append_condition(condition)

        ttk.Separator(panel).pack(fill="x", pady=9)
        ttk.Label(panel, text="反馈输出", style="Section.TLabel").pack(anchor="w", pady=(0, 4))
        output = ttk.Frame(panel)
        output.pack(fill="x")
        for column, channel in enumerate(("a", "b")):
            self._entry(output, f"strength_{channel}", f"{channel.upper()} 强度（0–100）",
                        rule[f"strength_{channel}"], row=0, column=column)
            wave = rule[f"waveform_{channel}"]
            self._entry(output, f"waveform_{channel}", f"{channel.upper()} 波形", WAVEFORM_NAMES.get(wave, wave),
                        row=1, column=column, choices=tuple(_WAVE_BY_LABEL))
        advanced = Details(panel, "确认与时长", opened=True)
        advanced.pack(fill="x", pady=(4, 5))
        self._advanced = {}
        for index, key in enumerate(("confirm", "delay", "duration", "cooldown", "min_change", "window")):
            label, fallback = _NUMBERS[key]
            self._advanced[key] = self._entry(advanced.content, key, label, rule.get(key, fallback),
                                               row=index // 2, column=index % 2)
        buttons = ttk.Frame(panel)
        buttons.pack(fill="x")
        self._save_button = ttk.Button(buttons, text="保存规则", style="Accent.TButton", command=self.save_rule)
        self._save_button.pack(side="right")
        self._delete_button = ttk.Button(buttons, text="删除", style="Quiet.TButton", command=self.remove_rule)
        self._delete_button.pack(side="left")
        self._duplicate_button = ttk.Button(buttons, text="复制为草稿", style="Quiet.TButton", command=self.duplicate)
        self._duplicate_button.pack(side="left", padx=4)
        ttk.Label(panel, textvariable=self._form_note, style="Muted.TLabel").pack(anchor="w", pady=(4, 0))
        self._update_mode()
        self._update_logic()
        self._draft_baseline = self._raw()
        self.update_controls()
        if not self._tree.exists(self._draft_id) and self._tree.selection():
            self._tree.selection_remove(*self._tree.selection())

    def _entry(self, parent, key, label, value, *, row, column, choices=None, callback=None):
        field = ttk.Frame(parent)
        field.grid(row=row, column=column, sticky="ew", padx=(0, 5) if column == 0 else (5, 0), pady=(0, 6))
        parent.columnconfigure(column, weight=1, uniform="rule-fields")
        ttk.Label(field, text=label, style="Muted.TLabel").pack(anchor="w", pady=(0, 3))
        variable = tk.StringVar(master=self, value=_plain(value))
        if choices is None:
            control = ttk.Entry(field, textvariable=variable, width=12)
        else:
            control = ttk.Combobox(field, textvariable=variable, values=choices, state="readonly", width=14)
            if callback is not None:
                control.bind("<<ComboboxSelected>>", lambda _event: callback())
        control.pack(fill="x")
        self._controls[key] = variable
        return field

    def _append_condition(self, condition):
        row = _ConditionRow(self._condition_frame, self, condition)
        row.pack(fill="x", pady=(0, 5))
        self._conditions.append(row)
        self._update_condition_controls()

    def _add_condition(self):
        if not self._fields or len(self._conditions) >= 8:
            return
        field = self._conditions[-1].field if self._conditions else next(iter(self._fields))
        if field not in self._fields:
            field = next(iter(self._fields))
        self._append_condition({"field": field, "operator": "eq", "value": _default_value(self._fields[field])})

    def _remove_condition(self, row):
        if len(self._conditions) > 1:
            self._conditions.remove(row)
            row.destroy()
            self._update_condition_controls()
            self._update_mode()

    def _update_condition_controls(self):
        self._add_button.configure(state="normal" if len(self._conditions) < 8 else "disabled")
        for row in self._conditions:
            row.remove.configure(state="normal" if len(self._conditions) > 1 else "disabled")
        self._update_condition_hint()

    def _update_condition_hint(self, *_):
        if (any(row.is_hp_zero() for row in self._conditions)
                and not any(row.field == "player.dead" for row in self._conditions)):
            self._hp_zero_note.pack(fill="x", pady=(2, 0), after=self._mode_note_label)
        else:
            self._hp_zero_note.pack_forget()

    def _update_mode(self):
        mode = self._mode()
        value_changes = mode in ("change", "increase", "decrease")
        numeric = bool(self._conditions and self._conditions[0].kind in _NUMBER_TYPES)
        self._inactive_numbers = set()
        if mode == "sustain":
            self._inactive_numbers.update(("duration", "cooldown"))
        if not value_changes:
            self._inactive_numbers.add("window")
        if not value_changes or not numeric:
            self._inactive_numbers.add("min_change")
        for key, control in self._advanced.items():
            if key in self._inactive_numbers:
                control.grid_remove()
            else:
                control.grid()
        if mode in ("increase", "decrease") and not numeric:
            self._mode_note.set("增加或减少需要第一行选择数值型读数。")
        elif value_changes:
            self._mode_note.set("第一行读数用于比较变化，全部条件仍参与判断。")
        elif mode == "repeat":
            self._mode_note.set("条件解除时结束重复，间隔可在下方设置。")
        else:
            self._mode_note.set("")

    def _update_logic(self):
        if self._controls["logic"].get() == _LOGIC["at_least"]:
            self._at_least.grid()
        else:
            self._at_least.grid_remove()

    def _mode(self):
        return next(key for key, value in _MODES.items() if value == self._controls["mode"].get())

    def _raw(self):
        return (self._enabled.get(), tuple(var.get() for var in self._controls.values()),
                tuple(row.raw() for row in self._conditions))

    def _collect(self):
        by_logic = {label: key for key, label in _LOGIC.items()}
        values = {key: variable.get().strip() for key, variable in self._controls.items()}
        rule = {
            "id": self._draft_id, "name": values["name"], "enabled": self._enabled.get(),
            "mode": self._mode(), "logic": by_logic[values["logic"]],
            "priority": self._draft.get("priority", 0),
            "conditions": [row.collect() for row in self._conditions],
            "waveform_a": _WAVE_BY_LABEL[values["waveform_a"]],
            "waveform_b": _WAVE_BY_LABEL[values["waveform_b"]],
        }
        try:
            rule["at_least"] = int(values["at_least"]) if rule["logic"] == "at_least" else 1
        except ValueError:
            raise ValueError("最少满足项数需要填写整数。") from None
        for key, (label, fallback) in _NUMBERS.items():
            if key in self._inactive_numbers:
                rule[key] = self._draft.get(key, fallback)
                continue
            try:
                rule[key] = float(values[key])
            except ValueError:
                raise ValueError(f"{label}需要填写有效数字。") from None
        validated = validate_rules([rule])[0]
        if rule["enabled"] and not validated["enabled"]:
            raise ValueError("旧损伤档位已停用。请改用对应的断伤、胸部流血或画面图标条件。")
        return validated

    def save_rule(self):
        if self._draft is None or self.app.is_running() or getattr(self.app, "guide_running", False):
            return
        try:
            rule = self._collect()
            settings = copy.deepcopy(self.app.settings)
            rules = settings.get("feedback_rules", [])
            index = next((idx for idx, old in enumerate(rules) if old["id"] == rule["id"]), len(rules))
            rules[index:index + 1] = [rule]
            settings["feedback_rules"] = validate_rules(rules)
            self.app.save_settings(settings)
        except (OSError, ValueError, KeyError, tk.TclError) as exc:
            self._set_notice(f"规则未保存。{exc}", error=True)
            return
        self._draft = rule
        self._draft_baseline = self._raw()
        self._set_notice(f"已保存「{rule['name']}」，下次开始会话时生效。")
        self._refresh_list()
        self.update_controls()

    def remove_rule(self):
        if self.app.is_running() or getattr(self.app, "guide_running", False):
            return
        active = self._rules_cache.get(self._draft_id)
        if active is None or not messagebox.askyesno("删除规则", f"删除「{active['name']}」？", parent=self):
            return
        try:
            settings = copy.deepcopy(self.app.settings)
            settings["feedback_rules"] = [rule for rule in settings["feedback_rules"] if rule["id"] != active["id"]]
            self.app.save_settings(settings)
        except (OSError, ValueError) as exc:
            self._set_notice(f"规则未删除。{exc}", error=True)
            return
        self._draft = self._draft_id = None
        self._conditions = []
        for child in self._edit_host.winfo_children():
            child.destroy()
        self._refresh_list()
        self._set_notice(f"已删除「{active['name']}」。")

    def duplicate(self):
        if self._draft is None or len(self._rules_cache) >= 32 or getattr(self.app, "guide_running", False):
            return
        try:
            copy_rule = self._collect()
        except (ValueError, KeyError, tk.TclError) as exc:
            self._set_notice(f"规则未复制。{exc}", error=True)
            return
        copy_rule.update(id=uuid4().hex, name=copy_rule["name"][:45] + " 副本", enabled=False)
        self._open(copy_rule)
        self._set_notice("副本已打开，可修改后保存。")


class _ConditionRow(ttk.Frame):
    def __init__(self, parent, editor, condition):
        super().__init__(parent)
        self.editor = editor
        self.field = condition["field"]
        self._kind = self._infer_kind(condition["value"])
        self._operator = tk.StringVar(master=self, value=_OPERATORS[condition["operator"]])
        self._field_var = tk.StringVar(master=self)
        self._value = tk.StringVar(master=self)
        self._labels = {}
        self._values_by_label = {}
        self._field_drafts = {}
        self.field_box = ttk.Combobox(self, textvariable=self._field_var, state="readonly", width=20)
        self.field_box.grid(row=0, column=0, sticky="ew")
        self.field_box.bind("<<ComboboxSelected>>", self._field_changed)
        self.operator_box = ttk.Combobox(self, textvariable=self._operator, state="readonly", width=9)
        self.operator_box.grid(row=0, column=1, sticky="ew", padx=5)
        self.remove = ttk.Button(self, text="移除", style="Quiet.TButton", command=lambda: editor._remove_condition(self))
        self.remove.grid(row=0, column=3, sticky="e", padx=(5, 0))
        self.columnconfigure(0, weight=3)
        self.columnconfigure(2, weight=2)
        self._value_input = None
        self.refresh_catalog()
        self._set_value_input(condition["value"])
        self._traces = [(var, var.trace_add("write", editor._update_condition_hint))
                        for var in (self._operator, self._value)]
        self.bind("<Destroy>", self._remove_traces)

    @staticmethod
    def _infer_kind(value):
        return {bool: "boolean", int: "integer", float: "number"}.get(type(value), "text")

    @property
    def kind(self):
        return self._kind

    def is_hp_zero(self):
        if self.field not in ("hp.percent", "hp.value") or self._operator.get() != _OPERATORS["eq"]:
            return False
        try:
            return float(self._value.get()) == 0
        except ValueError:
            return False

    def _remove_traces(self, _event):
        for variable, callback in self._traces:
            variable.trace_remove("write", callback)

    def refresh_catalog(self):
        metadata = self.editor._fields
        labels = {}
        for key, spec in metadata.items():
            label = f"{spec['group']} · {spec['label']}" if spec.get("group") else spec["label"]
            if label in labels:
                label = f"{label} ({key})"
            labels[label] = key
        if self.field not in labels.values():
            labels[f"当前不可用 · {self.field}"] = self.field
        self._labels = labels
        self.field_box.configure(values=tuple(labels))
        self._field_var.set(next(label for label, key in labels.items() if key == self.field))

    def _field_changed(self, _event):
        selected = self._labels[self._field_var.get()]
        spec = self.editor._fields.get(selected)
        if spec is None or selected == self.field:
            return
        self._field_drafts[self.field] = (self._operator.get(), self._value.get())
        self.field = selected
        self._kind = spec["type"]
        example = _EXAMPLES.get(_category(selected))
        operator, value = example[1:3] if example and example[0] == selected else ("eq", _default_value(spec))
        self._operator.set(_OPERATORS[operator])
        self._set_value_input(value)
        if selected in self._field_drafts:
            operator_label, previous_value = self._field_drafts[selected]
            self._operator.set(operator_label)
            self._value.set(previous_value)
        self.editor._update_mode()

    def _set_value_input(self, value):
        if self._value_input is not None:
            self._value_input.destroy()
        spec = self.editor._fields.get(self.field, {"type": self._kind})
        self._kind = spec["type"]
        options = tuple(_OPERATORS.values()) if self._kind in _NUMBER_TYPES else tuple(_OPERATORS[key] for key in ("eq", "ne"))
        self.operator_box.configure(values=options)
        choices = spec.get("choices") or (_BOOLEAN if self._kind == "boolean" else None)
        if choices:
            by_label = {label: key for key, label in choices.items()}
            if value not in by_label.values():
                by_label[_plain(value)] = value
            self._values_by_label = by_label
            self._value.set(next(label for label, key in by_label.items() if key == value))
            self._value_input = ttk.Combobox(self, textvariable=self._value, values=tuple(by_label),
                                             state="readonly", width=12)
        else:
            self._values_by_label = {}
            self._value.set(_plain(value))
            self._value_input = ttk.Entry(self, textvariable=self._value, width=12)
        self._value_input.grid(row=0, column=2, sticky="ew")

    def raw(self):
        return self.field, self._operator.get(), self._value.get()

    def collect(self):
        raw = self._value.get().strip()
        if self._values_by_label:
            value = self._values_by_label[raw]
        elif self._kind in _NUMBER_TYPES:
            try:
                value = int(raw) if self._kind == "integer" else float(raw)
                if not math.isfinite(value):
                    raise ValueError
            except (ValueError, OverflowError):
                raise ValueError("条件值需要填写有效数字。") from None
        else:
            value = raw
        operator = next(key for key, label in _OPERATORS.items() if label == self._operator.get())
        return {"field": self.field, "operator": operator, "value": value}

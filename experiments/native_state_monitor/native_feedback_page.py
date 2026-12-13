"""Show session status and entry points for each kind of feedback."""
from __future__ import annotations

import copy
import tkinter as tk
from tkinter import messagebox, ttk

from native_hp import initial_settings
from native_rules_page import _category as rule_field_category
from native_ui import page_heading


_DEATH_MODES = {
    "pulse": "定时反馈",
    "until_revive": "持续至复活",
    "until_reset": "一次也不能死（F8 重置）",
}
_BUILT_INS = {
    "stim": "内置治疗反馈",
    "limb": "内置图标反馈（画面）",
    "death": "内置死亡反馈",
}


class FeedbackPage(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent, style="Page.TFrame")
        self.app = app
        self.switches = {}
        self.hp_status = {}
        self.custom_status = {}
        self.custom_buttons = {}
        self.cards = {}
        self._columns = 0

        heading = page_heading(self, "", "反馈规则")
        ttk.Button(heading, text="播放优先级", style="Accent.TButton",
                   command=lambda: app.navigate("priority")).pack(side="right", anchor="s")
        ttk.Button(heading, text="自定义规则", style="Accent.TButton",
                   command=lambda: app.navigate("custom")).pack(side="right", anchor="s", padx=(0, 6))
        session = ttk.Frame(self, style="Panel.TFrame", padding=(15, 12))
        session.pack(fill="x", pady=(0, 14))
        session_head = ttk.Frame(session)
        session_head.pack(fill="x")
        ttk.Button(session_head, text="查看 A/B 输出", command=lambda: app.navigate("overview")).pack(side="right")
        ttk.Label(session_head, text="当前会话", style="Section.TLabel").pack(anchor="w")
        ttk.Label(session_head, textvariable=app.session_text, style="Status.TLabel").pack(anchor="w", pady=(3, 0))
        if getattr(app, "session_detail", None) is not None:
            self._wrap_label(session, textvariable=app.session_detail).pack(fill="x", pady=(2, 0))

        ttk.Label(self, text="规则配置", style="Section.TLabel").pack(anchor="w", pady=(0, 4))
        ttk.Label(self, text="这里显示已保存的配置。实时强度见运行总览。",
                  style="PageNote.TLabel", wraplength=480, justify="left").pack(anchor="w", pady=(0, 9))
        self.lock_note = ttk.Label(self, style="PageNote.TLabel", wraplength=480, justify="left")
        body = self.body = ttk.Frame(self, style="Page.TFrame")
        body.pack(fill="x")

        hp = self._card(body, "HP", "血量阈值、掉血提示和 A/B 合成。", "hp")
        for key, label in (("low", "低血量持续"), ("drop", "掉血短提示")):
            self.hp_status[key], _ = self._setting_row(hp, label, "打开设置",
                                                      lambda current=key: self.open_hp(current))
        self._button(hp, "A/B 合成设置", lambda: self.open_hp("mix"))
        self._card(body, "体力", "用剩余体力、消耗或恢复编写规则。", "stamina")
        stim = self._card(body, "治疗针", "读取剩余针数，确认自扎针和治疗事件。", "stim")
        self._built_in(stim, "stim")
        self._button(stim, "治疗强度与波形", app.feedback_settings)
        limb = self._card(body, "肢体与 DEBUFF", "在 F9 开启 Diagnostics。自定义规则按各部位归零判断左右断臂、断腿和胸部流血，恢复到正数即解除。无需画面图标。", "limb")
        self._built_in(limb, "limb")
        self._wrap_label(limb, textvariable=app.icon_asset_status).pack(fill="x", pady=(1, 3))
        self._button(limb, "图标读取设置", lambda: app.navigate("sources"))
        self._button(limb, "图标强度表", app.display_settings)
        death = self._card(body, "死亡与复活", "以确认的死亡或复活状态作为条件。", "death")
        self._built_in(death, "death")
        self.death_status, _ = self._setting_row(death, "死亡模式", "打开设置", app.feedback_settings)
        self._card(body, "武器", "按已识别的武器、弹药或膛内状态编写规则。", "weapon")
        external = self._card(body, "自定义数据源", "使用所选配置声明的字段编写规则。", "external")
        self.source_status = tk.StringVar(master=self)
        self._wrap_label(external, textvariable=self.source_status).pack(fill="x", pady=(1, 3))
        self._button(external, "配置数据源", lambda: app.navigate("sources"))
        for category, card in self.cards.items():
            ttk.Separator(card).pack(fill="x", pady=(8, 6))
            self.custom_status[category], self.custom_buttons[category] = self._setting_row(
                card, "自定义规则", "新建规则", lambda current=category: self.open_category(current))
        self._layout_cards(1)
        body.bind("<Configure>", lambda event: self._layout_cards(2 if event.width >= 760 else 1))

    def _layout_cards(self, columns):
        if columns == self._columns:
            return
        self._columns = columns
        for column in range(2):
            self.body.columnconfigure(column, weight=int(column < columns), uniform="signals" if column < columns else "")
        for index, card in enumerate(self.cards.values()):
            column = index % columns
            padx = (0, 6) if columns == 2 and column == 0 else (6, 0) if columns == 2 else 0
            card.grid(row=index // columns, column=column, sticky="nsew", padx=padx, pady=(0, 12))

    def _card(self, parent, title, description, category):
        card = ttk.Frame(parent, style="Panel.TFrame", padding=(15, 12))
        self.cards[category] = card
        ttk.Label(card, text=title, style="Section.TLabel").pack(anchor="w")
        self._wrap_label(card, text=description).pack(fill="x", pady=(4, 6))
        return card

    @staticmethod
    def _wrap_label(parent, **kwargs):
        label = ttk.Label(parent, style="Muted.TLabel", wraplength=280, justify="left", **kwargs)
        parent.bind("<Configure>", lambda event: label.configure(wraplength=max(100, event.width - 30)), add="+")
        return label

    @staticmethod
    def _button(parent, title, command):
        ttk.Button(parent, text=title, command=command).pack(anchor="w", pady=(3, 0))

    def _setting_row(self, card, label, title, command):
        row = ttk.Frame(card)
        row.pack(fill="x", pady=(3, 2))
        status = tk.StringVar(master=self)
        button = ttk.Button(row, text=title, style="Quiet.TButton", command=command)
        button.pack(side="right")
        detail = ttk.Frame(row)
        detail.pack(side="left", fill="x", expand=True)
        ttk.Label(detail, text=label).pack(anchor="w")
        self._wrap_label(detail, textvariable=status).pack(fill="x")
        return status, button

    def _built_in(self, card, key):
        variable = tk.BooleanVar(master=self)
        control = ttk.Checkbutton(card, variable=variable, command=lambda: self.set_legacy(key))
        control.pack(anchor="w", pady=(2, 0))
        self.switches[key] = variable, control

    def open_hp(self, section):
        self.app.navigate("rules")
        self.app.hp_page.select(section)

    def open_category(self, category):
        if not self._counts[category][0]:
            self.app.open_custom_rules(category)
        else:
            self.app.navigate("custom")
            if not self.app.guide_running:
                self.app.custom_rules_page.focus_category(category)

    def update_controls(self):
        settings = self.app.settings
        running = self.app.is_running()
        guided = self.app.guide_running
        lock = "点顶部「停止全部」后可修改规则。" if running else "结束使用导航后可修改规则。" if guided else ""
        if lock:
            self.lock_note.configure(text=lock)
            self.lock_note.pack(anchor="w", pady=(0, 9), before=self.body)
        else:
            self.lock_note.pack_forget()
        for key, (variable, control) in self.switches.items():
            enabled = settings["legacy_feedback"][key]
            variable.set(enabled)
            control.configure(text=_BUILT_INS[key] + ("已启用" if enabled else "已关闭"),
                              state="disabled" if running or guided else "normal")
        hp = settings["hp_feedback"] or initial_settings(settings)
        low, drop = hp["low"], hp["drop"]
        threshold_unit = "%" if low["unit"] == "percent" else " HP"
        self.hp_status["low"].set(
            f"已启用 · 低于 {low['enter']:g}{threshold_unit} 进入" if low["enabled"] else "已关闭")
        self.hp_status["drop"].set(f"已启用 · 播放 {drop['duration']:g} 秒" if drop["enabled"] else "已关闭")
        self.death_status.set(_DEATH_MODES[settings["trigger"]["death_feedback_mode"]])
        self.source_status.set("已选择来源配置" if settings["custom_source_path"] else "尚未选择来源配置")

        self._counts = {category: [0, 0] for category in self.custom_status}
        for rule in settings["feedback_rules"]:
            for category in {rule_field_category(row["field"]) for row in rule["conditions"]}:
                if category in self._counts:
                    counts = self._counts[category]
                    counts[0] += 1
                    counts[1] += int(rule["enabled"])
        for category, (total, enabled) in self._counts.items():
            self.custom_status[category].set(f"已保存 {total} 条 · 已启用 {enabled} 条" if total else "暂无规则")
            self.custom_buttons[category].configure(text="查看规则" if total else "新建规则")

    def set_legacy(self, key):
        if self.app.is_running() or self.app.guide_running:
            self.update_controls()
            return
        settings = copy.deepcopy(self.app.settings)
        settings["legacy_feedback"][key] = self.switches[key][0].get()
        try:
            self.app.save_settings(settings)
        except (OSError, ValueError) as error:
            messagebox.showerror("无法保存反馈开关", str(error), parent=self)
        finally:
            self.update_controls()

"""Save, load and exchange HP presets without carrying device or capture settings."""
from __future__ import annotations

import copy
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import native_settings
from native_ui import page_heading


class PresetPage(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent, style="Page.TFrame")
        self.app = app
        heading = page_heading(self, "反馈配置", "预设")
        self.import_button = ttk.Button(heading, text="导入…", command=self.import_file)
        self.import_button.pack(side="right", anchor="s")
        self.panel = ttk.Frame(self, style="Panel.TFrame", padding=16)
        self.panel.pack(fill="x")
        self.rows = ttk.Frame(self.panel)
        self.rows.pack(fill="x")
        controls = ttk.Frame(self.panel)
        controls.pack(fill="x", pady=(14, 0))
        self.name = tk.StringVar(master=self)
        self.feedback = tk.StringVar(master=self)
        ttk.Label(controls, text="预设名称", style="Muted.TLabel").pack(side="left")
        self.name_field = ttk.Entry(controls, textvariable=self.name, width=18)
        self.name_field.pack(side="left", fill="x", expand=True, padx=8)
        self.name_field.bind("<Return>", lambda _event: self.store_draft())
        self.save_button = ttk.Button(controls, text="保存当前草稿", style="Accent.TButton", command=self.store_draft)
        self.save_button.pack(side="right")
        ttk.Label(self.panel, textvariable=self.feedback, style="Muted.TLabel", wraplength=700).pack(
            anchor="w", pady=(8, 0))
        self.refresh()

    def refresh(self):
        for child in self.rows.winfo_children():
            child.destroy()
        self._row(native_settings.DEMO_PRESET, native_settings.demo_preset(), built_in=True)
        for name, profile in self.app.settings["hp_presets"].items():
            self._row(name, profile)
        self.update_controls()

    def update_controls(self):
        state = "disabled" if self.app.guide_running else "normal"
        self.name_field.configure(state=state)
        self.save_button.configure(state=state)
        self.import_button.configure(state=state)

    def _row(self, name, profile, *, built_in=False):
        line = ttk.Frame(self.rows)
        line.pack(fill="x", pady=8)
        labels = ttk.Frame(line)
        labels.pack(side="left", fill="x", expand=True)
        ttk.Label(labels, text=name, style="Section.TLabel").pack(anchor="w")
        low, drop = (profile["hp_feedback"][key] for key in ("low", "drop"))
        low_label = "低血量持续" if low["enabled"] else "低血量关闭"
        drop_label = f"掉血短提示 {drop['duration']:g} 秒" if drop["enabled"] else "掉血提示关闭"
        ttk.Label(labels, text=f"{low_label} · {drop_label}", style="Muted.TLabel").pack(anchor="w")
        if not built_in:
            ttk.Button(line, text="删除", style="Quiet.TButton", command=lambda: self.remove(name)).pack(side="right")
            ttk.Button(line, text="导出…", command=lambda: self.export_file(name)).pack(side="right", padx=6)
        ttk.Button(line, text="载入草稿", command=lambda: self.load(name, profile)).pack(side="right")
        ttk.Separator(self.rows).pack(fill="x")

    def load(self, name, profile):
        if self.app.guide_running:
            return
        if self.app.hp_page.dirty and not messagebox.askyesno(
                "载入预设", "用选中的预设替换当前未保存的 HP 草稿？", parent=self):
            return
        self.app.hp_page.set_preset(profile)
        self.app.show_page("rules")
        self.app.hp_page.notice.set(f"已载入「{name}」草稿，保存后下次读取生效。")

    def _store(self, name, profile):
        name = native_settings.preset_name(name.strip())
        settings = copy.deepcopy(self.app.settings)
        existing = settings["hp_presets"]
        if name in existing and not messagebox.askyesno("替换预设", f"替换「{name}」？", parent=self):
            return
        existing[name] = profile
        self.app.save_settings(settings)
        self.refresh()
        self.feedback.set(f"已保存「{name}」。")

    def store_draft(self):
        if self.app.guide_running:
            return
        try:
            name = self.name.get()
            if not name.strip():
                raise ValueError("请输入预设名称。")
            self._store(name, native_settings.hp_preset(self.app.hp_page.configured()))
        except (OSError, ValueError, KeyError) as exc:
            self.feedback.set(str(exc))

    def import_file(self):
        if self.app.guide_running:
            return
        path = filedialog.askopenfilename(parent=self, title="导入 HP 预设", filetypes=[("JSON", "*.json")])
        if path:
            try:
                self._store(*native_settings.load_hp_preset(Path(path), self.app.settings))
            except (OSError, ValueError, RecursionError) as exc:
                self.feedback.set(str(exc))

    def export_file(self, name):
        path = filedialog.asksaveasfilename(parent=self, title="导出 HP 预设",
                                           initialfile="hp-preset.json", defaultextension=".json",
                                           filetypes=[("JSON", "*.json")])
        if path:
            try:
                destination = Path(path)
                if destination.resolve() == self.app.settings_path.resolve():
                    raise ValueError("请选择与程序设置不同的文件名。")
                native_settings.export_hp_preset(destination, name, self.app.settings["hp_presets"][name],
                                                 self.app.settings)
                self.feedback.set(f"已导出「{name}」。")
            except (OSError, ValueError) as exc:
                self.feedback.set(str(exc))

    def remove(self, name):
        if self.app.guide_running or not messagebox.askyesno("删除预设", f"删除「{name}」？", parent=self):
            return
        settings = copy.deepcopy(self.app.settings)
        del settings["hp_presets"][name]
        try:
            self.app.save_settings(settings)
            self.refresh()
            self.feedback.set(f"已删除「{name}」。")
        except (OSError, ValueError) as exc:
            self.feedback.set(str(exc))

"""HELLDIVER desktop feedback, data and device controls."""
from __future__ import annotations

import argparse
import copy
import json
import logging
import os
from pathlib import Path
import queue
import sys
import threading
import time

HERE = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
PROJECT = HERE.parents[1]
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from custom_data_source import load_manifest
import native_settings
from src.playback_priority import BUILTIN_RULES


_GUIDE_STEPS = (
    ("overview", "查看运行总览", "HP、体力、针数和 A/B 输出都在这里。下方记录近期的触发与停止。"),
    ("feedback", "找到各类反馈", "在这里打开 HP、治疗针、肢体和死亡设置，也可以按数据创建规则。"),
    ("presets", "选择预设", "「HP 演示」可载入一套规则草稿。自己的 HP 配置也能保存为预设。"),
    ("rules", "编辑掉血规则", "在「掉血短提示」里选择触发门槛和播放时长，再设定 A/B 的强度和波形。"),
    ("custom", "新建自定义规则", "选择信号、条件和触发方式，再设置输出通道。"),
    ("priority", "设置播放优先级", "规则同时生效时，可分别设置 A/B 播哪条波形、如何合成强度。"),
    ("sources", "连接数据和设备", "先选择网卡并扫码，等任务中有新读数后再按 F8 开始反馈。"),
)


_REASONS = {
    "waiting": "等待任务内的新读数",
    "stale": "读数已过期",
    "not_in_mission": "尚未进入任务",
    "avatar_missing": "暂无角色读数",
    "log_reset": "采样日志已重置",
    "invalid": "原生读数无效",
    "no_observation": "等待原生读数",
    "connection_changed": "配对状态已变化",
    "not_paired": "等待手机配对",
    "paused": "等待开启反馈",
    "running": "采样正常",
    "game_not_foreground": "游戏不在前台",
    "foreground_changed_during_capture": "捕获时切换了窗口",
    "unsupported_capture_size": "捕获分辨率不受支持",
}

_ICON_INACTIVE = "图标读取已关闭"
_ICON_PENDING = "启动读取时检查本机 HUD 模板"
_ICON_READY = "图标模板已加载"
_ICON_UNAVAILABLE = "HUD 模板缺失或无效，图标不可用"


def _set_text(variable, value):
    if variable.get() != value:
        variable.set(value)


class SessionWorker(threading.Thread):
    def __init__(self, settings: dict, hardware: bool, messages: queue.Queue, *,
                 gateway=None, log_folder=None) -> None:
        super().__init__(name="HD2-native-reader", daemon=True)
        self.settings = copy.deepcopy(settings)
        self.hardware = hardware
        # Preview can only construct the in-process mixer, even if a caller
        # accidentally passes the host connection.
        self.gateway = gateway if hardware else None
        self.log_folder = log_folder if log_folder is not None else HERE / "logs"
        self.messages = messages
        self.commands = queue.Queue()
        self.cancelled = threading.Event()
        self.session = None
        self.backend = None

    def post(self, kind: str, data) -> None:
        try:
            self.messages.put_nowait((kind, data))
        except queue.Full:
            if kind != "snapshot":
                try:
                    self.messages.get_nowait()
                except queue.Empty:
                    pass
                try:
                    self.messages.put_nowait((kind, data))
                except queue.Full:
                    pass

    def run(self) -> None:
        bridge = None
        reader = None
        icon_asset_status = _ICON_INACTIVE
        try:
            from native_output import HardwareFeedbackBridge, NativeMockFeedbackBridge
            from native_session import NativeSession
            config = native_settings.output_config(self.settings)
            if self.gateway is not None:
                from dghub_native.bridge import DGHubFeedbackBridge
                bridge = DGHubFeedbackBridge(config, self.gateway)
            elif self.hardware:
                from src.desktop_runtime import OfficialBackend
                self.backend = OfficialBackend(HERE, log=lambda line: self.post("notice", line))
                port = self.backend.start(cancelled=self.cancelled)
                config["sender"].update(ws_host="127.0.0.1", ws_port=port, qr_host=self.settings["qr_host"])
                bridge = HardwareFeedbackBridge(config, hardware_enabled=True, qr_callback=self.post_qr)
            else:
                bridge = NativeMockFeedbackBridge(config)
            if self.cancelled.is_set():
                return
            if self.settings["icons"]:
                try:
                    from icon_live import LiveIconReader, load_templates
                    local = self.log_folder.parent / "icon_cnn" / "templates"
                    use_local = (self.log_folder != HERE / "logs" and local.is_dir()
                                 and not os.environ.get("HELLDIVER_HUD_TEMPLATE_DIR"))
                    templates = load_templates(local if use_local else None)
                    reader = LiveIconReader(monitor_index=self.settings["monitor_index"], templates=templates)
                except (ImportError, OSError, ValueError) as exc:
                    logging.warning("%s (%s)", _ICON_UNAVAILABLE, exc)
                    icon_asset_status = _ICON_UNAVAILABLE
                else:
                    icon_asset_status = _ICON_READY
            log_name = time.strftime("native_test_%Y%m%d_%H%M%S.jsonl")
            mode = "dghub" if self.gateway is not None else "live" if self.hardware else "mock"
            self.session = NativeSession(self.settings, bridge, self.log_folder / log_name,
                                         icon_reader=reader, mode=mode)
            self.post("notice", "读取已启动，反馈暂停。进入任务后按 F8 开始。")
            last_frame = None
            while not self.cancelled.wait(0.05):
                if self.backend is not None and self.backend.process.poll() is not None:
                    raise RuntimeError("内置连接后端已退出，请重新连接 APP。")
                while not self.cancelled.is_set():
                    try:
                        command = self.commands.get_nowait()
                    except queue.Empty:
                        break
                    if command == "toggle":
                        if bridge.enabled:
                            self.session.set_enabled(False)
                            self.post("notice", "反馈已暂停。")
                        else:
                            accepted = self.session.set_enabled(True)
                            waiting = ("等待新读数和 DGHub 设备连接。" if self.gateway is not None
                                       else "等待新鲜读数和手机配对。")
                            self.post("notice", "反馈已开始。" if accepted else waiting)
                    elif command == "pause":
                        self.session.set_enabled(False)
                if self.cancelled.is_set():
                    break
                self.session.poll()
                state = self.session.state
                if self.gateway is not None:
                    self.gateway.report_source(state.valid)
                    bridge.flush()
                frame = state.session, state.generation, state.seq
                if last_frame != frame and self.session.last_commands:
                    self.post("commands", list(self.session.last_commands))
                last_frame = frame
                source = self.session.custom_source
                self.post("snapshot", {"state": state, "outputs": self.session.last_outputs,
                                       "bridge": bridge.status(),
                                       "active_rules": self.session.active_rules,
                                       "icon_asset_status": icon_asset_status,
                                       "custom_source": (source.manifest, source.sample) if source else None,
                                       "log": log_name})
        except Exception as exc:
            logging.exception("Native test session failed")
            self.post("error", str(exc))
        finally:
            try:
                if self.session is not None:
                    self.session.close()
                else:
                    if bridge is not None:
                        bridge.close()
                    if reader is not None:
                        reader.close()
            finally:
                if self.gateway is not None:
                    self.gateway.report_source(False)
                if self.backend is not None:
                    self.backend.close()
                self.post("stopped", None)

    def post_qr(self, url) -> None:
        import qrcode

        if not self.cancelled.is_set():
            self.post("qr", qrcode.make(url).resize((240, 240)))

    def stop(self) -> None:
        self.cancelled.set()


class FeedbackStore:
    """Use the existing feedback editor with this application's saved settings."""
    def __init__(self, app) -> None:
        self.app = app
        self.values = copy.deepcopy(app.settings["sender"])
        self.trigger_values = copy.deepcopy(app.settings["trigger"])
        self.hp_rules_configured = app.settings["hp_feedback"] is not None
        self.error = ""

    def save(self, values, *, running=False, trigger_settings=None):
        if running:
            raise ValueError("请先停止读取再修改设置")
        result = copy.deepcopy(self.app.settings)
        result.update(sender=values, trigger=trigger_settings)
        self.app.save_settings(result)
        self.values = self.app.settings["sender"]
        self.trigger_values = self.app.settings["trigger"]


class NativeApp:
    def __init__(self, root, settings_path: Path, *, autodetect: bool = True, demo: bool = False,
                 dghub: bool = False, gateway=None, on_closed=None) -> None:
        import tkinter as tk
        from tkinter import ttk
        from dghub_plugin.hotkey import RegisteredF8Hotkey
        from native_overlay import NativeOverlay, OVERLAY_MODE_LABELS
        from src.ui_theme import fit_window_to_work_area
        import native_ui

        self.root = root
        self.settings_path = settings_path
        self.dghub = dghub
        self.gateway = gateway
        self.on_closed = on_closed
        self.log_folder = (settings_path.parent if dghub else HERE) / "logs"
        self.window_title = "HELLDIVER DG-LAB · DGHub" if dghub else "HELLDIVER DG-LAB"
        self.stop_label = "停止读取" if dghub else "停止全部"
        self.settings = native_settings.load(settings_path)
        self.messages = queue.Queue(maxsize=40)
        self.worker = None
        self.closing = False
        self.stopping = False
        self.overlay = NativeOverlay(root)
        self.overlay_modes = OVERLAY_MODE_LABELS
        self.qr_image = None
        self.current_state = None
        self.networks = []
        self.network_busy = False
        self.permissions_busy = False
        self.permissions_dialog = None
        self.active_page = None
        self.guide_index = None
        self._guide_return = "overview"
        self._bridge_status = {}
        self._status_key = None
        self._session_ui_key = None
        self._editors_key = None
        self.hotkey = RegisteredF8Hotkey()
        if not dghub or gateway is not None:
            self.hotkey.start()
        root.title(self.window_title)
        root.geometry("1152x768")
        root.minsize(780, 570)
        native_ui.install(root)
        self.notice = tk.StringVar(master=root, value="等待任务内的新读数")
        self.path = tk.StringVar(value=self.settings["log_path"])
        self.custom_path = tk.StringVar(value=self.settings["custom_source_path"])
        self.icons_enabled = tk.BooleanVar(value=self.settings["icons"])
        self.icon_asset_status = tk.StringVar(value=_ICON_PENDING if self.settings["icons"] else _ICON_INACTIVE)
        self.icons_enabled.trace_add("write", self.reset_icon_status)
        self.status = tk.StringVar(value="反馈未启动")
        self.data = tk.StringVar(value="等待任务内的新读数")
        self.custom_data = tk.StringVar()
        self.session_text = tk.StringVar(value="反馈未启动")
        self.session_detail = tk.StringVar(value="")
        self.device_text = tk.StringVar(value="设备未连接")
        self.overlay_button_text = tk.StringVar(value="悬浮窗 · " + self.overlay_modes[self.settings["overlay_mode"]])
        self._build_shell(tk, ttk, native_ui)
        self.show_page("feedback" if demo else "overview")
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.after_idle(lambda: fit_window_to_work_area(root))
        root.after(100, self.poll)
        self.update_connection_controls()
        if autodetect:
            if not dghub:
                root.after(100, self.refresh_networks)
            if not self.settings["guide_seen"]:
                root.after_idle(self.begin_guide)

    def _build_shell(self, tk, ttk, ui):
        from native_feedback_page import FeedbackPage
        from native_hp_page import HpPage
        from native_priority_page import PlaybackPriorityPage
        from native_presets import PresetPage
        from native_rules_page import CustomRulesPage

        header = ttk.Frame(self.root, padding=(18, 11), style="Header.TFrame")
        header.pack(fill="x")
        ui.mark(header).pack(side="left")
        ttk.Label(header, text=self.window_title, style="Brand.TLabel").pack(side="left", padx=10)
        self.stop_button = ttk.Button(header, text=self.stop_label, style="Danger.TButton", command=self.stop)
        self.stop_button.pack(side="right")
        self.toggle_button = ttk.Button(header, text="开始反馈   F8", style="Accent.TButton", command=self.toggle)
        self.toggle_button.pack(side="right", padx=(10, 8))
        self.session_label = ttk.Label(header, textvariable=self.session_text, style="Status.TLabel")
        self.session_label.pack(side="right")
        ttk.Separator(self.root).pack(fill="x")

        shell = ttk.Frame(self.root, style="Page.TFrame")
        shell.pack(fill="both", expand=True)
        rail = ttk.Frame(shell, style="Rail.TFrame", padding=(10, 16, 10, 12), width=150)
        rail.pack(side="left", fill="y")
        rail.pack_propagate(False)
        self.nav_buttons = {}
        for key, title in (("overview", "总览"), ("feedback", "反馈规则"), ("custom", "自定义规则"),
                           ("priority", "播放优先级"),
                           ("presets", "HP 预设"), ("sources", "数据与设备")):
            button = ttk.Button(rail, text=title, style="Nav.TButton", command=lambda page=key: self.navigate(page))
            button.pack(fill="x", pady=(0, 4))
            self.nav_buttons[key] = button
        ttk.Button(rail, text="使用导航", style="Nav.TButton", command=self.begin_guide).pack(side="bottom", fill="x")
        overlay_button = ttk.Menubutton(rail, textvariable=self.overlay_button_text, direction="above")
        overlay_menu = tk.Menu(overlay_button, tearoff=False, bg=ui.PANEL, fg=ui.TEXT,
                               activebackground=ui.SELECTED, activeforeground=ui.YELLOW)
        for value, title in self.overlay_modes.items():
            overlay_menu.add_command(label=title, command=lambda mode=value: self.set_overlay_mode(mode))
        overlay_button.configure(menu=overlay_menu)
        overlay_button.pack(side="bottom", fill="x", pady=(0, 4))
        ttk.Separator(shell, orient="vertical").pack(side="left", fill="y")

        self.viewport = ui.PageViewport(shell)
        self.viewport.pack(fill="both", expand=True)
        page = self.viewport.body
        self._build_guide(page, tk, ttk)
        self.hp_page = HpPage(page, self)
        self.presets_page = PresetPage(page, self)
        self.feedback_page = FeedbackPage(page, self)
        self.custom_rules_page = CustomRulesPage(page, self)
        self.priority_page = PlaybackPriorityPage(page, self)
        self.pages = {"overview": self._build_overview(page, tk, ttk, ui), "rules": self.hp_page,
                      "feedback": self.feedback_page, "custom": self.custom_rules_page, "priority": self.priority_page,
                      "presets": self.presets_page, "sources": self._build_sources(page, ttk, ui)}

    def _build_overview(self, parent, tk, ttk, ui):
        page = ttk.Frame(parent, style="Page.TFrame")
        header = ui.page_heading(page, self.window_title, "运行总览")
        ttk.Button(header, text="反馈规则", style="Accent.TButton",
                   command=lambda: self.navigate("feedback")).pack(side="right", anchor="s")
        panels = ui.SplitPanels(page)
        panels.pack(fill="x")
        signals = ttk.Frame(panels.left, padding=16)
        signals.pack(fill="x")
        ttk.Label(signals, text="游戏读数", style="Section.TLabel").pack(anchor="w")
        ttk.Label(signals, textvariable=self.status, style="Muted.TLabel", wraplength=440).pack(
            anchor="w", pady=(4, 0))
        stats = ttk.Frame(signals)
        stats.pack(fill="x", pady=(12, 8))
        self.readouts = {}
        for column, (name, label) in enumerate((("hp", "当前血量"), ("stamina", "体力"), ("stims", "治疗针"))):
            group = ttk.Frame(stats)
            group.grid(row=0, column=column, sticky="w")
            stats.columnconfigure(column, weight=1)
            variable = self.readouts[name] = tk.StringVar(value="—")
            ttk.Label(group, text=label, style="Muted.TLabel").pack(anchor="w")
            ttk.Label(group, textvariable=variable, style="Stat.TLabel").pack(anchor="w")
        ttk.Separator(signals).pack(fill="x", pady=(0, 9))
        ttk.Label(signals, textvariable=self.data, wraplength=395, justify="left").pack(anchor="w")

        output = ttk.Frame(panels.right, padding=16)
        output.pack(fill="x")
        output_title = "A/B 请求" if self.dghub else "A/B 输出"
        ttk.Label(output, text=output_title, style="Section.TLabel").pack(anchor="w")
        self.output_mode = tk.StringVar(value="等待读取")
        ttk.Label(output, textvariable=self.output_mode, style="Muted.TLabel").pack(anchor="w", pady=(4, 4))
        self.output_values = {}
        for channel in ("A", "B"):
            row = ttk.Frame(output)
            row.pack(fill="x", pady=5)
            ttk.Label(row, text=channel, style="Port.TLabel").pack(side="left", padx=(0, 8))
            strength, waveform = tk.StringVar(value="0"), tk.StringVar(value="静默")
            self.output_values[channel] = (strength, waveform)
            ttk.Label(row, textvariable=strength, style="Output.TLabel").pack(side="right")
            ttk.Label(row, textvariable=waveform, style="Muted.TLabel", wraplength=240,
                      justify="left").pack(side="left", fill="x", expand=True)
            ttk.Separator(output).pack(fill="x")
        self.active_feedback = tk.StringVar(value="")
        ttk.Label(output, textvariable=self.active_feedback, style="Muted.TLabel", wraplength=350,
                  justify="left").pack(anchor="w", pady=(6, 0))

        recent = ttk.Frame(page, style="Panel.TFrame", padding=16)
        recent.pack(fill="x", pady=(12, 0))
        actions = ttk.Frame(recent)
        actions.pack(fill="x", pady=(0, 7))
        ttk.Label(actions, text="最近事件", style="Section.TLabel").pack(side="left")
        ttk.Button(actions, text="打开日志", style="Quiet.TButton", command=self.open_logs).pack(side="right")
        ttk.Button(actions, text="详细调试", style="Quiet.TButton", command=self.open_debug).pack(side="right", padx=5)
        self.history = tk.Text(recent, height=7, width=1, wrap="word", state="disabled", takefocus=True,
                               font=(ui.FONT, 10), background=ui.RAIL, foreground=ui.TEXT, relief="flat",
                               selectbackground=ui.YELLOW, selectforeground=ui.YELLOW_TEXT, padx=9, pady=7,
                               highlightthickness=1, highlightbackground=ui.EDGE, highlightcolor=ui.YELLOW)
        self.history.pack(fill="x")
        return page

    def _build_sources(self, parent, ttk, ui):
        page = ttk.Frame(parent, style="Page.TFrame")
        header = ui.page_heading(page, "反馈配置", "数据与设备")
        ttk.Button(header, text="显示与强度表", command=self.display_settings).pack(side="right", anchor="s")
        ttk.Button(header, text="治疗与死亡设置", command=self.feedback_settings).pack(
            side="right", anchor="s", padx=8)
        panels = ui.SplitPanels(page)
        panels.pack(fill="x")
        sources = ttk.Frame(panels.left, padding=16)
        sources.pack(fill="x")
        ttk.Label(sources, text="原生读数", style="Section.TLabel").pack(anchor="w")
        ttk.Label(sources, text="Chef 日志", style="Muted.TLabel").pack(anchor="w", pady=(7, 4))
        log = ttk.Frame(sources)
        log.pack(fill="x")
        self.log_field = ttk.Entry(log, textvariable=self.path, width=12)
        self.log_field.pack(side="left", fill="x", expand=True)
        self.log_button = ttk.Button(log, text="选择…", command=self.choose_log)
        self.log_button.pack(side="right", padx=(6, 0))
        ttk.Separator(sources).pack(fill="x", pady=13)
        ttk.Label(sources, text="DEBUFF 图标", style="Section.TLabel").pack(anchor="w")
        self.icons_check = ttk.Checkbutton(sources, text="读取画面中的部位图标", variable=self.icons_enabled)
        self.icons_check.pack(anchor="w", pady=(5, 0))
        ttk.Label(sources, textvariable=self.icon_asset_status, style="Muted.TLabel",
                  wraplength=380).pack(anchor="w")
        ttk.Label(sources, text="前台显示器 · 1920 × 1080", style="Muted.TLabel").pack(anchor="w")
        ttk.Separator(sources).pack(fill="x", pady=13)
        ttk.Label(sources, text="自定义数据源", style="Section.TLabel").pack(anchor="w", pady=(0, 6))
        ttk.Entry(sources, textvariable=self.custom_path, state="readonly", width=12).pack(fill="x")
        actions = ttk.Frame(sources)
        actions.pack(fill="x", pady=(6, 4))
        self.custom_select = ttk.Button(actions, text="选择配置…", command=self.choose_custom_source)
        self.custom_select.pack(side="left")
        self.custom_clear = ttk.Button(actions, text="清除", style="Quiet.TButton",
                                       command=lambda: self.set_custom_source(""))
        self.custom_clear.pack(side="left", padx=5)
        ttk.Button(actions, text="开发指南", style="Quiet.TButton", command=self.open_source_guide).pack(side="right")
        ttk.Button(sources, text="使用自定义字段建规则", command=lambda: self.open_custom_rules("external")).pack(
            anchor="w", pady=4)
        ttk.Label(sources, textvariable=self.custom_data, style="Muted.TLabel", wraplength=380).pack(anchor="w")

        device = ttk.Frame(panels.right, padding=16)
        device.pack(fill="x")
        heading = ttk.Frame(device)
        heading.pack(fill="x")
        device_title = "DGHub 设备" if self.dghub else "DG-LAB 设备"
        ttk.Label(heading, text=device_title, style="Section.TLabel").pack(side="left")
        ttk.Label(heading, textvariable=self.device_text, style="Muted.TLabel").pack(side="right")
        if self.dghub:
            ttk.Label(device, text="「开始读取」使用 DGHub 设备。「仅测试识别」只在本机模拟反馈。",
                      style="Muted.TLabel", wraplength=360).pack(anchor="w", pady=(8, 5))
            actions = ttk.Frame(device)
            actions.pack(fill="x")
            self.connect_button = ttk.Button(actions, text="开始读取", style="Accent.TButton",
                                             command=lambda: self.start("dghub"))
            self.connect_button.pack(side="left", padx=(0, 6))
            self.preview_button = ttk.Button(actions, text="仅测试识别", command=lambda: self.start("mock"))
            self.preview_button.pack(side="left")
            ttk.Button(device, text="实测顺序", style="Quiet.TButton",
                       command=self.test_steps).pack(anchor="w", pady=(6, 0))
            ttk.Label(page, textvariable=self.notice, style="PageNote.TLabel",
                      wraplength=690, justify="left").pack(fill="x", pady=(10, 2))
            return page
        ttk.Label(device, text="连接网卡", style="Muted.TLabel").pack(anchor="w", pady=(8, 5))
        self.network = ttk.Combobox(device, state="readonly", width=22)
        self.network.pack(fill="x")
        import tkinter as tk
        self.network_hint = tk.StringVar(value="选择与手机同一局域网的网卡。")
        ttk.Label(device, textvariable=self.network_hint, style="Muted.TLabel", wraplength=360).pack(
            anchor="w", pady=7)
        tools = ttk.Frame(device)
        tools.pack(fill="x")
        self.refresh_button = ttk.Button(tools, text="刷新网卡", command=self.refresh_networks)
        self.refresh_button.pack(side="left", padx=(0, 5))
        self.permissions_button = ttk.Button(tools, text="配置网络 / 防火墙", command=self.connection_permissions)
        self.permissions_button.pack(side="left")
        ttk.Separator(device).pack(fill="x", pady=11)
        connect = ttk.Frame(device)
        connect.pack(fill="x")
        self.connect_button = ttk.Button(connect, text="连接 APP", style="Accent.TButton",
                                         command=lambda: self.start("dglab"))
        self.connect_button.pack(side="left", padx=(0, 6))
        self.preview_button = ttk.Button(connect, text="仅测试识别", command=lambda: self.start("mock"))
        self.preview_button.pack(side="left")
        self.qr_label = ttk.Label(device, text="连接后显示配对码", anchor="center", style="Muted.TLabel")
        self.qr_label.pack(fill="x", pady=(12, 0))
        ttk.Label(page, textvariable=self.notice, style="PageNote.TLabel", wraplength=690, justify="left").pack(
            fill="x", pady=(10, 2))
        ttk.Button(page, text="实测顺序", style="Quiet.TButton", command=self.test_steps).pack(anchor="w")
        return page

    @property
    def guide_running(self):
        return self.guide_index is not None

    def _build_guide(self, parent, tk, ttk):
        self.guide = ttk.Frame(parent, style="Briefing.TFrame", padding=(12, 9))
        self.guide_title, self.guide_text = tk.StringVar(), tk.StringVar()
        ttk.Label(self.guide, textvariable=self.guide_title, style="Briefing.TLabel").pack(anchor="w")
        ttk.Label(self.guide, textvariable=self.guide_text, style="BriefingNote.TLabel",
                  wraplength=600, justify="left").pack(fill="x", pady=(4, 7))
        buttons = ttk.Frame(self.guide, style="Briefing.TFrame")
        buttons.pack(fill="x")
        self.guide_next = ttk.Button(buttons, style="Accent.TButton", command=lambda: self.step_guide(1))
        self.guide_next.pack(side="right")
        self.guide_back = ttk.Button(buttons, text="上一步", command=lambda: self.step_guide(-1))
        self.guide_back.pack(side="right", padx=6)
        ttk.Button(buttons, text="跳过", command=self.finish_guide).pack(side="right")

    def show_page(self, page):
        if self.active_page == page:
            return
        if self.active_page is not None:
            self.pages[self.active_page].pack_forget()
            if self.active_page in ("rules", "custom"):
                self.pages[self.active_page].deactivate()
        self.active_page = page
        self.pages[page].pack(fill="x")
        nav = "feedback" if page == "rules" else page
        for name, button in self.nav_buttons.items():
            button.configure(style="Selected.Nav.TButton" if name == nav else "Nav.TButton")
        if page in ("rules", "custom", "priority"):
            self.pages[page].activate()
        if page == "feedback":
            self.feedback_page.update_controls()
        self.viewport.top()
        self.refresh_controls()

    def navigate(self, page):
        if self.guide_running:
            self.step_guide(0, page=page)
        else:
            self.show_page(page)

    def open_custom_rules(self, category):
        self.navigate("custom")
        if not self.guide_running:
            self.custom_rules_page.focus_category(category)
            self.custom_rules_page.new_rule()

    def begin_guide(self):
        if self.guide_running:
            return
        self._guide_return = self.active_page
        self.guide_index = 0
        self.guide.pack(fill="x", pady=(0, 12), before=self.pages[self.active_page])
        self.presets_page.update_controls()
        self.step_guide(0)
        self.refresh_controls()

    def step_guide(self, delta, *, page=None):
        if not self.guide_running:
            return
        index = (self.guide_index + delta if page is None else
                 next(i for i, (name, *_text) in enumerate(_GUIDE_STEPS) if name == page))
        if index == len(_GUIDE_STEPS):
            self.finish_guide()
            return
        self.guide_index = max(0, index)
        page, title, text = _GUIDE_STEPS[self.guide_index]
        if self.dghub and page == "sources":
            text = "在 DGHub 连接设备。在本页点「开始读取」，进入任务并等到新读数后，按 F8 开启反馈。"
        if page == "rules":
            self.hp_page.begin_guide()
        self.show_page(page)
        self.guide_title.set(f"使用导航 {self.guide_index + 1}/{len(_GUIDE_STEPS)}   {title}")
        self.guide_text.set(text)
        self.guide_back.configure(state="disabled" if self.guide_index == 0 else "normal")
        self.guide_next.configure(text="完成" if self.guide_index == len(_GUIDE_STEPS) - 1 else "下一步")

    def finish_guide(self):
        self.guide_index = None
        self.guide.pack_forget()
        self.hp_page.end_guide()
        self.presets_page.update_controls()
        if not self.settings["guide_seen"]:
            try:
                self.save_settings(dict(self.settings, guide_seen=True))
            except (OSError, ValueError) as exc:
                self.notice.set(f"使用导航记录未保存：{exc}")
        self.show_page(self._guide_return)
        self.refresh_controls()

    def save_settings(self, values: dict) -> None:
        native_settings.save(self.settings_path, values)
        self.settings = native_settings.validate(values)

    def set_overlay_mode(self, mode: str) -> None:
        from tkinter import messagebox

        if self.closing or mode == self.settings["overlay_mode"]:
            return
        try:
            self.save_settings(dict(self.settings, overlay_mode=mode))
        except (OSError, ValueError) as exc:
            messagebox.showerror("未能保存悬浮窗设置", str(exc), parent=self.root)
            return
        self.overlay_button_text.set("悬浮窗 · " + self.overlay_modes[mode])
        self.show_overlay()

    def choose_log(self) -> None:
        from tkinter import filedialog
        path = filedialog.askopenfilename(parent=self.root, title="选择 Chef 原生采样日志", filetypes=[("Log", "*.log"), ("All", "*.*")])
        if path:
            self.path.set(path)

    def choose_custom_source(self) -> None:
        from tkinter import filedialog

        path = filedialog.askopenfilename(parent=self.root, title="选择自定义数据源配置",
                                          filetypes=[("JSON", "*.json")])
        if path:
            self.set_custom_source(path)

    def set_custom_source(self, path: str) -> None:
        from tkinter import messagebox

        if self.is_running() or self.closing:
            return
        try:
            if path:
                load_manifest(Path(path))
            self.save_settings(dict(self.settings, custom_source_path=path))
        except (OSError, ValueError, RecursionError) as exc:
            messagebox.showerror("未保存自定义数据源", str(exc), parent=self.root)
            return
        self.custom_path.set(path)

    def is_running(self) -> bool:
        return self.stopping or self.worker is not None

    def update_connection_controls(self) -> None:
        busy = self.is_running() or self.closing or self.permissions_busy
        if self.dghub:
            ready = self.gateway is not None and not self.gateway.finished.is_set()
            for button in (self.connect_button, self.preview_button):
                button.configure(state="normal" if ready and not busy else "disabled")
        else:
            self.connect_button.configure(
                state="normal" if not busy and not self.network_busy and self.networks else "disabled")
            self.preview_button.configure(state="disabled" if busy else "normal")
            self.network.configure(state="disabled" if busy or self.network_busy else "readonly")
            self.refresh_button.configure(state="disabled" if busy or self.network_busy else "normal")
            self.permissions_button.configure(state="disabled" if busy else "normal")
        self.custom_select.configure(state="disabled" if busy else "normal")
        self.custom_clear.configure(state="disabled" if busy else "normal")
        self.log_field.configure(state="disabled" if busy else "normal")
        self.log_button.configure(state="disabled" if busy else "normal")
        self.icons_check.configure(state="disabled" if busy else "normal")
        self.refresh_controls()

    def refresh_controls(self):
        busy = self.is_running()
        editors_key = busy, self.guide_running
        if editors_key != self._editors_key:
            self._editors_key = editors_key
            self.hp_page.update_controls()
            self.feedback_page.update_controls()
            self.custom_rules_page.update_controls()
            self.priority_page.update_controls()
        running = bool(self._bridge_status.get("enabled")) and not self.stopping
        paired = bool(self._bridge_status.get("paired"))
        state = self.current_state
        readable = bool(state and state.valid and not state.dead)
        worker_mode = self.worker.hardware if self.worker is not None else None
        key = self.stopping, worker_mode, paired, readable, running, self.hotkey.ready
        if key == self._session_ui_key:
            return
        self._session_ui_key = key
        if self.stopping:
            hint = ("正在结束读取并申请 A/B 归零。" if self.dghub else
                    "正在结束读取与连接，并清除 A/B 输出。")
            text = "正在停止"
        elif self.worker is None:
            hint = ("到「数据与设备」点「开始读取」，或选「仅测试识别」。" if self.dghub else
                    "到「数据与设备」连接 APP，或选择「仅测试识别」。")
            text = "反馈未启动"
        elif worker_mode and not paired:
            if self.dghub:
                text, hint = "等待 DGHub 设备", "在 DGHub 连接设备后即可启用反馈。"
            else:
                text, hint = "等待 APP 配对", "用 DG-LAB APP 扫描「数据与设备」中的配对码。"
        elif running:
            text = "反馈已开启" if worker_mode else "模拟反馈已开启"
            hint = ("已启用的规则在条件满足时输出。" if worker_mode else "当前是识别预览，输出仅在本机模拟。")
        elif readable:
            text = "反馈已暂停" if worker_mode else "模拟反馈已暂停"
            hint = "读数已就绪，点右上角「开始反馈」启用本次会话。"
        else:
            text, hint = "等待读数", "进入任务并等待读数更新，随后就可以开始反馈。"
        _set_text(self.session_text, text)
        _set_text(self.session_detail, hint)
        self.session_label.configure(style="Running.TLabel" if running else "Status.TLabel")
        label = "暂停反馈" if running else "开始反馈"
        suffix = "   F8" if self.hotkey.ready else ""
        can_toggle = not self.stopping and self.worker is not None and (running or (readable and (paired or not worker_mode)))
        self.toggle_button.configure(text=label + suffix, state="normal" if can_toggle else "disabled")
        self.stop_button.configure(state="normal" if self.worker is not None and not self.stopping else "disabled")

    def refresh_networks(self) -> None:
        if self.network_busy or self.is_running() or self.permissions_busy:
            return
        selected = self.network.current()
        previous = ((self.networks[selected].interface_index, self.networks[selected].address)
                    if 0 <= selected < len(self.networks) else None)
        self.network_busy = True
        self.network_hint.set("正在自动读取本机网卡，无需手动填写 IP…")
        self.update_connection_controls()
        def detect():
            try:
                from src.network_addresses import discover_network_addresses
                choices = discover_network_addresses()
                self.messages.put(("networks", (choices, previous, None)))
            except Exception as exc:
                self.messages.put(("networks", ([], previous, str(exc))))
        threading.Thread(target=detect, name="HD2-network-address", daemon=True).start()

    def connection_permissions(self) -> None:
        if self.is_running() or self.permissions_busy:
            return
        from src.firewall_dialog import FirewallDialog
        if self.permissions_dialog is not None and not self.permissions_dialog.closed:
            self.permissions_dialog.window.lift()
            return
        def on_busy(value):
            self.permissions_busy = value
            self.update_connection_controls()
        self.permissions_dialog = FirewallDialog(self.root, self.is_running, on_busy)

    def start(self, mode: str) -> None:
        from tkinter import messagebox
        if mode not in (("dghub", "mock") if self.dghub else ("dglab", "mock")):
            raise ValueError("连接模式无效")
        if self.dghub and (self.gateway is None or self.gateway.finished.is_set()):
            return
        if self.is_running() or self.permissions_busy or self.closing:
            self.notice.set("已有读取会话。修改设置前请先停止读取。")
            return
        try:
            settings = copy.deepcopy(self.settings)
            custom_path = self.custom_path.get()
            if custom_path:
                load_manifest(Path(custom_path))
            settings.update(log_path=self.path.get().strip(), icons=self.icons_enabled.get(),
                            custom_source_path=custom_path, qr_host=self.settings["qr_host"])
            if mode == "dglab":
                from src.network_addresses import validate_advertised_ipv4
                selected = self.network.current()
                if self.network_busy or not 0 <= selected < len(self.networks):
                    raise ValueError("请等待网卡检测完成，选择与手机同一局域网的网卡。")
                settings["qr_host"] = validate_advertised_ipv4(self.networks[selected].address)
            self.save_settings(settings)
        except (ValueError, OSError, RecursionError) as exc:
            messagebox.showerror("无法开始", str(exc), parent=self.root)
            return
        if not self.dghub:
            self.qr_image = None
            self.qr_label.configure(image="", text="正在生成连接…" if mode == "dglab" else "仅测试识别，无需扫码")
            self.device_text.set("等待配对" if mode == "dglab" else "识别预览")
        self._bridge_status = {}
        self._status_key = None
        if self.dghub:
            self.worker = SessionWorker(self.settings, mode == "dghub", self.messages,
                                        gateway=self.gateway if mode == "dghub" else None,
                                        log_folder=self.log_folder)
        else:
            self.worker = SessionWorker(self.settings, mode == "dglab", self.messages)
        self.stopping = False
        self.worker.start()
        self.update_connection_controls()
        if self.dghub:
            self.notice.set("正在开始读取，反馈保持暂停。" if mode == "dghub" else
                            "识别预览已启动。F8 只控制本机模拟，不会向 DGHub 请求反馈。")
        else:
            self.notice.set("正在启动内置后端，等待扫码，反馈保持暂停…" if mode == "dglab" else "正在启动只读预览…")

    def toggle(self) -> None:
        if not self.closing and not self.stopping and self.worker is not None and self.worker.is_alive():
            if self.toggle_button.instate(("disabled",)):
                self.notice.set(self.session_detail.get())
                return
            self.worker.commands.put("toggle")

    def stop(self) -> None:
        self.stopping = self.worker is not None
        self.overlay.close()
        if self.worker is not None:
            self.worker.stop()
            self.notice.set("正在停止并清除输出…")
            if not self.dghub:
                self.qr_image = None
                self.qr_label.configure(image="", text="连接已结束，二维码已失效")
        self.update_connection_controls()

    def feedback_settings(self) -> None:
        from src.settings_dialog import FeedbackSettingsDialog
        dialog = FeedbackSettingsDialog(self.root, FeedbackStore(self),
                                        self.is_running)
        dialog.window.geometry(f"820x670+{max(0, self.root.winfo_x())}+{max(0, self.root.winfo_y())}")

    def display_settings(self) -> None:
        import tkinter as tk
        from tkinter import messagebox, ttk
        if self.is_running():
            messagebox.showinfo("显示与强度表", "请先点顶部的停止按钮，再修改设置。", parent=self.root)
            return
        window = tk.Toplevel(self.root)
        window.title("显示与原生反馈强度表")
        window.transient(self.root)
        form = ttk.Frame(window, padding=14)
        form.pack(fill="both", expand=True)
        entries = {}
        rows = (("opacity", "悬浮窗透明度 0.02–1", self.settings["opacity"]),
                ("scale", "HUD 字号缩放 0.1–3", self.settings["scale"]),
                ("monitor_index", "图标所在显示器编号", self.settings["monitor_index"]),
                ("icon_strengths", "0–5 个图标的强度", ",".join(map(str, self.settings["icon_strengths"]))),
                ("stim_strength_4", "针数 4/4 到 0/4", ",".join(map(str, self.settings["stim_strength_4"]))),
                ("stim_strength_6", "针数 6/6 到 0/6", ",".join(map(str, self.settings["stim_strength_6"]))))
        for index, (key, title, initial) in enumerate(rows):
            ttk.Label(form, text=title).grid(row=index, column=0, sticky="w", padx=5, pady=6)
            variable = entries[key] = tk.StringVar(value=str(initial))
            ttk.Entry(form, textvariable=variable, width=30).grid(row=index, column=1)
        def persist():
            try:
                if self.is_running():
                    raise ValueError("请先停止读取，再修改显示设置。")
                settings = copy.deepcopy(self.settings)
                for key, variable in entries.items():
                    value = variable.get().strip()
                    if key in ("opacity", "scale"):
                        settings[key] = float(value)
                    elif key == "monitor_index":
                        settings[key] = int(value)
                    elif key.endswith("strengths") or key.startswith("stim_strength_"):
                        settings[key] = [int(number.strip()) for number in value.split(",")]
                self.save_settings(settings)
                self.show_overlay()
                window.destroy()
            except (ValueError, OSError) as exc:
                messagebox.showerror("设置未保存", str(exc), parent=window)
        ttk.Button(form, text="保存", command=persist).grid(row=len(rows), column=1, sticky="e", pady=8)

    def reset_icon_status(self, *_):
        _set_text(self.icon_asset_status, _ICON_PENDING if self.icons_enabled.get() else _ICON_INACTIVE)

    def show_state(self, snapshot: dict) -> None:
        from monitor import format_weapon

        if self.stopping:
            return
        state = self.current_state = snapshot["state"]
        for key, value in (("hp", state.hp_pct), ("stamina", state.stamina_pct), ("stims", state.stim_current)):
            suffix = " 针" if key == "stims" else "%"
            _set_text(self.readouts[key], "—" if value is None else f"{value:g}{suffix}")
        parts = {"chest": "胸", "arm_left": "左臂", "arm_right": "右臂", "leg_left": "左腿", "leg_right": "右腿"}
        icons = state.icon_observation or {}
        icon_asset_status = snapshot.get("icon_asset_status")
        if icon_asset_status is not None:
            _set_text(self.icon_asset_status, icon_asset_status)
        icon_text = "缺少可用模板" if icon_asset_status == _ICON_UNAVAILABLE else "未读取"
        if icons.get("readable"):
            icon_text = "、".join(parts[part] for part in (state.icon_parts or ()) if part in parts)
            icon_text = icon_text or ("无" if icons.get("red_boxes_present") is False else "未确认")
        weapon = format_weapon(state.weapon)
        held = f"\n{state.retained_weapon_text}" if state.retained_weapon_text else ""
        injuries = f"\n{state.injury_signal_text}" if state.injury_signal_text else ""
        _set_text(self.data, f"当前武器   {weapon or '—'}{held}{injuries}\n画面图标   {icon_text}")
        custom = snapshot.get("custom_source")
        if custom is None:
            _set_text(self.custom_data, "")
        else:
            manifest, sample = custom
            status = {"waiting": "等待新读数", "stale": "读数已过期",
                      "invalid": "读数格式无效", "unavailable": "读数文件不可用"}
            if sample.status != "ready":
                _set_text(self.custom_data, f"{manifest.name} · {status[sample.status]}")
            else:
                shown = []
                for key, value in list(sample.values.items())[:5]:
                    field = manifest.fields[key]
                    display = "未知" if value is None else str(value)
                    unit = f" {field.unit}" if value is not None and field.unit else ""
                    shown.append(f"{field.label} {display}{unit}")
                if len(sample.values) > 5:
                    shown.append(f"另有 {len(sample.values) - 5} 项")
                _set_text(self.custom_data, " · ".join([manifest.name, *shown]))
        bridge = self._bridge_status = snapshot["bridge"]
        hardware = bool(self.worker and self.worker.hardware)
        mode = "DGHub" if self.dghub and hardware else "真机" if hardware else "识别预览"
        if hardware and not self.dghub:
            _set_text(self.device_text, "已配对" if bridge.get("paired") else "等待配对")
        reason = bridge.get("last_error") or state.reason or bridge.get("reason") or "running"
        if self.dghub and hardware and reason in ("connection_changed", "not_paired"):
            info = "DGHub 设备连接已变化" if reason == "connection_changed" else "等待 DGHub 连接设备"
        else:
            info = _REASONS.get(reason, reason)
        key = (state.valid, state.dead, reason, bridge.get("enabled"), bridge.get("paired"))
        if key != self._status_key:
            self._status_key = key
            self.add_history(f"{mode} · {info}")
        if not self.hotkey.ready:
            info += " · F8 不可用，请用顶部按钮"
        if icons and not icons.get("readable"):
            vision_reason = icons.get("reason") or "画面不可读"
            info += " · " + _REASONS.get(vision_reason, vision_reason)
        _set_text(self.status, info)
        self.show_output(snapshot["outputs"] or {}, hardware=hardware)
        active_rules = snapshot.get("active_rules") or ()
        _set_text(self.active_feedback, "自定义规则已触发 · " + "、".join(active_rules[:5]) if active_rules else "")
        self.refresh_controls()
        self.show_overlay()

    def show_output(self, outputs, *, hardware=False):
        from src.waveforms import WAVEFORM_NAMES

        mode = ("请求强度 %" if self.dghub and hardware and outputs else "已发送强度" if hardware
                else "模拟输出" if outputs else "等待读取")
        _set_text(self.output_mode, mode)
        for channel, (strength, wave) in self.output_values.items():
            value = outputs.get(channel, {})
            level = value.get("strength", 0)
            _set_text(strength, "—" if level is None else str(level))
            label = WAVEFORM_NAMES.get(value.get("waveform"))
            identity = value.get("rule_id")
            if identity:
                title = BUILTIN_RULES.get(identity) or next((rule["name"] for rule in self.settings["feedback_rules"]
                                                            if rule["id"] == identity), identity)
                label = f"波形由「{title}」控制" + (f" · {label}" if label else "")
            _set_text(wave, label or ("等待发送记录" if level is None else "DG-LAB" if hardware and level else "静默"))

    def show_overlay(self) -> None:
        state = None if self.closing or self.stopping else self.current_state
        text = self.session_text.get()
        if self.hotkey.ready and not self.toggle_button.instate(("disabled",)):
            text += " · F8 暂停" if self._bridge_status.get("enabled") else " · F8 开始"
        self.overlay.update(self.settings, state, text)

    def add_history(self, *entries: str) -> None:
        if not entries:
            return
        prefix = time.strftime("%H:%M:%S ")
        self.history.configure(state="normal")
        self.history.insert("end", "".join(prefix + text + "\n" for text in entries))
        lines = int(self.history.index("end-1c").split(".")[0])
        if lines > 150:
            self.history.delete("1.0", f"{lines - 150}.0")
        self.history.see("end")
        self.history.configure(state="disabled")

    def add_commands(self, commands):
        names = {"hp_drop": "掉血短提示", "stim_pulse": "自扎针", "heal_pulse": "治疗",
                 "death_pulse": "死亡", "sustain_start": "肢体持续", "sustain_stop": "肢体反馈结束"}
        entries = []
        for command in commands:
            if command.kind == "rule":
                entries.append(f"自定义反馈 · {command.reason}")
                continue
            label = names.get(command.reason, names.get(command.kind, command.kind))
            detail = f" · {command.duration:g} 秒" if command.duration else ""
            entries.append(label + detail)
        self.add_history(*entries)

    def poll(self) -> None:
        if self.gateway is not None and not self.closing:
            if self.gateway.finished.is_set():
                self.close()
            else:
                preview = self.worker is not None and not self.worker.hardware
                _set_text(self.device_text, "仅模拟" if preview else "已连接" if self.gateway.paired else "等待设备连接")
        if self.hotkey.consume():
            self.toggle()
        snapshot = None
        for _ in range(40):
            try:
                kind, data = self.messages.get_nowait()
            except queue.Empty:
                break
            if kind == "snapshot":
                snapshot = data
            elif kind in ("notice", "error"):
                self.notice.set(data)
                self.add_history(data)
            elif kind == "commands" and not self.stopping:
                self.add_commands(data)
            elif kind == "networks":
                self.networks, previous, error = data
                self.network_busy = False
                self.network["values"] = [item.label for item in self.networks]
                if self.networks:
                    index = next((i for i, item in enumerate(self.networks)
                                  if (item.interface_index, item.address) == previous), None)
                    if index is None:
                        index = next((i for i, item in enumerate(self.networks)
                                      if item.address == self.settings["qr_host"]), 0)
                    self.network.current(index)
                    self.network_hint.set("选择与手机同一局域网的网卡；换网后点重新检测。")
                else:
                    self.network.set("")
                    self.network_hint.set(error or "未检测到可用局域网 IPv4，请检查电脑网络后重新检测。")
                self.update_connection_controls()
            elif kind == "qr":
                if self.stopping or self.worker is None:
                    continue
                from PIL import ImageTk
                self.qr_image = ImageTk.PhotoImage(data, master=self.root)
                self.qr_label.configure(image=self.qr_image, text="")
                self.notice.set("用 DG-LAB APP 扫码配对。配对后进入任务，按 F8 开始。")
            elif kind == "stopped":
                snapshot = None
                self.current_state = None
                self.worker = None
                self.stopping = False
                self._bridge_status = {}
                self._status_key = None
                if not self.dghub:
                    self.qr_image = None
                    self.qr_label.configure(image="", text="连接已结束，二维码已失效")
                    self.device_text.set("设备未连接")
                self.update_connection_controls()
                self.status.set("已停止")
                self.data.set("等待任务内的新读数")
                self.reset_icon_status()
                for variable in self.readouts.values():
                    variable.set("—")
                self.show_output({})
                self.active_feedback.set("")
                self.add_history("已停止读取和反馈")
                self.custom_data.set("")
                self.notice.set("已停止。可修改设置，再点「开始读取」。" if self.dghub else
                                "已停止。可以修改设置，或点“连接 APP”重新扫码。")
                self.overlay.close()
        if snapshot is not None:
            self.show_state(snapshot)
        if self.closing and (self.worker is None or not self.worker.is_alive()):
            self.hotkey.close()
            try:
                if self.on_closed is not None:
                    self.on_closed()
            finally:
                self.root.destroy()
            return
        self.root.after(100, self.poll)

    def open_logs(self) -> None:
        folder = self.log_folder
        folder.mkdir(parents=True, exist_ok=True)
        os.startfile(str(folder))

    def open_source_guide(self):
        from tkinter import messagebox

        path = Path(__file__).resolve().parent / "custom_source_example" / "自定义数据源指南.txt"
        try:
            os.startfile(str(path))
        except OSError as exc:
            messagebox.showerror("无法打开开发指南", str(exc), parent=self.root)

    def open_debug(self) -> None:
        import tkinter as tk
        from native_debug_gui import DebugApp
        files = sorted(self.log_folder.glob("native_test_*.jsonl"), key=lambda item: item.stat().st_mtime)
        path = files[-1] if files else self.log_folder / "native_feedback.jsonl"
        DebugApp(tk.Toplevel(self.root), path, 50)

    def test_steps(self) -> None:
        from tkinter import messagebox
        if self.dghub:
            messagebox.showinfo("实测顺序", "1. 在舰桥按 F9，开启 native state monitor 的 Diagnostics。\n"
                                "2. 选择「仅测试识别」，进入任务核对部位状态。按 F8 可模拟反馈。\n"
                                "3. 点「停止读取」，设置反馈规则和 A/B 播放优先级。\n"
                                "4. 需要实际输出时，在 DGHub 确认设备与波形，选择「开始读取」。\n"
                                "5. 在有效任务读数下按 F8 启停。断流或重新连接后需再次手动启动。",
                                parent=self.root)
            return
        messagebox.showinfo("实测顺序", "1. 选择手机所在局域网的网卡，点“连接 APP”，用 DG-LAB APP 扫码。\n"
                            "2. 进入任务，确认 HP、体力和针数更新，按 F8 开始反馈。\n"
                            "3. R-36 开枪、切枪、切回、拉栓；最后通牒打空再装填。\n"
                            "4. 制造一次部位图标，观察数量及对应反馈，再做多图标组合。\n"
                            "5. 受伤后扎针，再测试死亡和复活。\n"
                            "6. 手机无法连接时，停止全部后打开“配置网络 / 防火墙”检查连接设置。\n"
                            "7. 随时用 F8 暂停或“停止全部”退出。\n"
                            "支援武器显示 EXPERIMENTAL 时请用 Ctrl+Shift+F8 保存原始快照。", parent=self.root)

    def close(self) -> None:
        self.closing = True
        self.stop()
        self.hp_page.deactivate()


def check_environment() -> int:
    import importlib
    from src.desktop_runtime import backend_modules, backend_paths
    missing = []
    for name in ("tkinter", "mss", "numpy", "cv2", "websocket", "qrcode", "PIL"):
        try:
            importlib.import_module(name)
        except ImportError:
            missing.append(name)
    icon_templates = "ready"
    try:
        import icon_live
        icon_live.load_templates()
    except (ImportError, OSError, ValueError) as exc:
        icon_templates = str(exc)
    try:
        node, backend = backend_paths()
    except RuntimeError as exc:
        missing.append(str(exc))
    else:
        if not node.is_file() or not backend.is_file() or backend_modules(backend) is None:
            missing.append("official backend runtime")
    print(json.dumps({"ready": not missing, "missing": missing,
                      "optional": {"hud_templates": icon_templates}}, ensure_ascii=False))
    return 2 if missing else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--smoke", action="store_true", help="Open and close the UI without starting a session")
    parser.add_argument("--preview", action="store_true", help="Open the feedback settings without starting a reader")
    parser.add_argument("--settings", type=Path, default=HERE / "native_settings.json")
    parser.add_argument("--firewall-helper", choices=("configure", "remove"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.firewall_helper:
        from src.firewall_access import run_helper
        return run_helper(args.firewall_helper)
    if args.check:
        return check_environment()
    logs = HERE / "logs"
    logs.mkdir(exist_ok=True)
    logging.basicConfig(filename=logs / "native_app.log", encoding="utf-8", level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    mutex = None
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
        kernel.CreateMutexW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        mutex = kernel.CreateMutexW(None, False, "Local\\HELLDIVER.NativeTest")
        already_running = ctypes.get_last_error() == 183
        if not mutex:
            raise OSError("无法创建程序实例锁")
        if already_running:
            kernel.CloseHandle(mutex)
            from tkinter import messagebox
            messagebox.showinfo("HELLDIVER", "原生实测窗口已经打开，请查看任务栏。")
            return 2
    import tkinter as tk
    from tkinter import messagebox
    root = tk.Tk()
    try:
        app = NativeApp(root, args.settings, autodetect=not (args.smoke or args.preview), demo=args.preview)
        def callback_error(kind, value, traceback):
            logging.error("Native UI callback failed", exc_info=(kind, value, traceback))
            app.stop()
            app.notice.set("界面发生错误，输出已停止。请查看 logs/native_app.log。")
        root.report_callback_exception = callback_error
        if args.smoke:
            root.after(600, app.close)
        root.mainloop()
        return 0
    except (OSError, ValueError) as exc:
        messagebox.showerror("HELLDIVER 启动失败", str(exc), parent=root)
        root.destroy()
        return 2
    finally:
        if mutex is not None:
            kernel.CloseHandle(mutex)


if __name__ == "__main__":
    raise SystemExit(main())

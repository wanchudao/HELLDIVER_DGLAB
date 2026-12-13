"""The app's optional click-through HUD, driven by the current snapshot."""
from __future__ import annotations

import tkinter as tk

from native_hud import HudState, _apply_clickthrough, render
from native_settings import OVERLAY_MODE_LABELS as OVERLAY_MODE_LABELS
from native_ui import EDGE, FONT, RAIL, YELLOW


def _compact_text(state: HudState) -> str:
    def percent(value: float | None) -> str:
        return "—" if value is None or not state.valid else f"{value:.0f}%"

    stims = "—" if state.stim_current is None or not state.valid else str(state.stim_current)
    prefix = "阵亡 · " if state.valid and state.dead else ""
    return (f"{prefix}HP {percent(state.hp_pct)}   "
            f"体力 {percent(state.stamina_pct)}   治疗针 {stims}")


class NativeOverlay:
    def __init__(self, root) -> None:
        self.root = root
        self._window = None
        self._label = None
        self._appearance = None
        self._text = None

    def update(self, settings: dict, state: HudState | None, feedback_status: str) -> None:
        mode = settings["overlay_mode"]
        if mode == "off" or state is None:
            self.close()
            return

        compact = mode == "compact"
        if compact:
            body = _compact_text(state)
        elif not state.valid:
            body = {"not_in_mission": "等待进入任务", "stale": "读数已过期",
                    "waiting": "等待游戏数据"}.get(state.reason, "等待有效的角色读数")
        else:
            detail_mode = "streamer" if settings["mode"] == "streamer" else "standard"
            body = render(state, detail_mode, show_estimates=False)
        text = f"{feedback_status}\n{body}" if feedback_status else body
        font_size = max(9, round((12 if compact else 18) * settings["scale"]))
        appearance = (mode, font_size, settings["opacity"])
        if self._appearance == appearance and self._text == text:
            return

        created = self._window is None
        if created:
            self._window = tk.Toplevel(self.root)
            self._window.overrideredirect(True)
            self._window.attributes("-topmost", True)
            self._window.configure(bg=RAIL, highlightbackground=EDGE, highlightthickness=1)
            self._window.geometry("+12+12")
            self._label = tk.Label(self._window, justify="left", bg=RAIL, fg=YELLOW)
            self._label.pack()
        if self._appearance != appearance:
            self._window.attributes("-alpha", settings["opacity"])
            self._label.configure(font=(FONT, font_size, "bold"), padx=9, pady=5 if compact else 7,
                                  wraplength=520 if compact else 800)
            self._appearance = appearance
        if self._text != text:
            self._label.configure(text=text)
            self._text = text
        if created:
            _apply_clickthrough(self._window)

    def close(self) -> None:
        if self._window is None:
            return
        self._window.destroy()
        self._window = None
        self._label = None
        self._appearance = None
        self._text = None

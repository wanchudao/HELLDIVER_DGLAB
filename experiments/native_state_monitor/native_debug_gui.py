"""Rough graphical debug view for native_feedback.jsonl.

Read-only Tk dashboard: current HP/stamina/limbs/stim plus the matching
feedback log rows.  No game, no device, no game-memory access.
"""
from __future__ import annotations

import argparse
from collections import deque
import json
import sys
from pathlib import Path
import tkinter as tk
from tkinter import ttk

try:
    from monitor import TailReader, format_weapon
except ImportError:  # pragma: no cover - package-style import
    from .monitor import TailReader, format_weapon

DEFAULT_LOG = Path(__file__).with_name("logs") / "native_feedback.jsonl"

BG = "#15171c"
PANEL = "#1e222a"
FG = "#e6e6e6"
DIM = "#8d95a3"
GREEN = "#57d68d"
YELLOW = "#ffd166"
ORANGE = "#ff9f43"
RED = "#ff5c5c"
CYAN = "#5fd7ff"


def _pct(value) -> str:
    return "--" if value is None else f"{value:.0f}%"


def _hp_text(record: dict) -> str:
    return "0% DEAD" if record.get("dead") else _pct(record.get("hp_pct"))


def _limb_style(value, code: str = "") -> tuple[str, str]:
    if value is None:
        return "?", DIM
    color = {3: GREEN, 2: YELLOW, 1: ORANGE, 0: RED}.get(value, DIM)
    if code in ("!", "~"):
        color = RED if code == "!" else ORANGE
    return str(value) + code, color


def _event_text(record: dict) -> str:
    bits = []
    for command in record.get("commands") or []:
        kind = command.get("kind", "?")
        strength = command.get("strength", 0)
        reason = command.get("reason", "")
        label = {
            "stim_pulse": "STIM",
            "heal_pulse": "HEAL",
            "injury_pulse": "HIT",
            "sustain_start": "ZERO+",
            "sustain_stop": "ZERO-",
        }.get(kind, kind)
        bits.append(f"{label} {strength}" + (f" ({reason})" if reason else ""))
    return " | ".join(bits) if bits else ""


def _debuff_text(record: dict) -> str:
    count = record.get("icon_count")
    if count is None:
        return "--"
    parts = record.get("icon_parts") or []
    if not parts:
        return str(count)
    return f"{count} " + " ".join(str(p) for p in parts)


def _output_text(record: dict) -> str:
    outputs = record.get("outputs") or {}
    bits = []
    for channel in ("A", "B"):
        value = outputs.get(channel) or {}
        strength = value.get("strength", 0)
        if strength:
            bits.append(f"{channel}={strength}")
    return " ".join(bits)


class JsonlTail:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.reader = TailReader(path, read_limit=64 * 1024)

    def reset_to_end(self) -> None:
        self.reader = TailReader(self.path, read_limit=64 * 1024)

    def read_new(self) -> list[dict]:
        records = []
        for line in self.reader.poll():
            if not line.strip():
                continue
            try:
                record = json.loads(line.decode("utf-8", "replace"))
                if isinstance(record, dict):
                    records.append(record)
            except json.JSONDecodeError:
                continue
        return records


class DebugApp:
    def __init__(self, root: tk.Tk, log_path: Path, last: int) -> None:
        self.root = root
        self.log_path = log_path
        self.tail = JsonlTail(log_path)
        self.paused = False
        self.show_all = tk.BooleanVar(value=True)
        self.root.title("HD2 Native Feedback Debug")
        self.root.geometry("1180x640")
        self.root.configure(bg=BG)

        style = ttk.Style(root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Treeview", background=PANEL, fieldbackground=PANEL,
                        foreground=FG, rowheight=22, borderwidth=0)
        style.configure("Treeview.Heading", background=PANEL, foreground=DIM)
        style.configure("TButton", background=PANEL, foreground=FG)

        self._build_header()
        self._build_table()
        self._build_footer()
        self._load_initial(last)
        self.root.after(200, self._poll)

    def _build_header(self) -> None:
        top = tk.Frame(self.root, bg=BG, padx=12, pady=8)
        top.pack(fill="x")
        self.hp_label = tk.Label(top, text="HP --", bg=BG, fg=FG,
                                 font=("Consolas", 26, "bold"))
        self.hp_label.pack(side="left")
        self.sta_label = tk.Label(top, text="STA --", bg=BG, fg=CYAN,
                                  font=("Consolas", 20, "bold"))
        self.sta_label.pack(side="left", padx=(24, 0))
        self.stim_label = tk.Label(top, text="STIM --", bg=BG, fg=FG,
                                   font=("Consolas", 20, "bold"))
        self.stim_label.pack(side="left", padx=(24, 0))
        right = tk.Frame(top, bg=BG)
        right.pack(side="right")
        self.gen_label = tk.Label(right, text="gen --", bg=BG, fg=DIM,
                                  font=("Consolas", 10))
        self.gen_label.pack(anchor="e")
        self.t_label = tk.Label(right, text="t --", bg=BG, fg=DIM,
                                font=("Consolas", 10))
        self.t_label.pack(anchor="e")
        self.weapon_label = tk.Label(right, text="WEAPON --", bg=BG, fg=CYAN,
                                     font=("Consolas", 11, "bold"))
        self.weapon_label.pack(anchor="e")
        self.icon_label = tk.Label(right, text="DEBUFF --", bg=BG, fg=YELLOW,
                                   font=("Consolas", 11, "bold"))
        self.icon_label.pack(anchor="e")
        self.posture_label = tk.Label(right, text="STANCE -- MOTION --", bg=BG,
                                      fg=DIM, font=("Consolas", 10))
        self.posture_label.pack(anchor="e")

        limbs = tk.Frame(self.root, bg=BG, padx=12, pady=2)
        limbs.pack(fill="x")
        self.limb_labels = {}
        for key, name in (("chest", "CHEST"), ("arm_left", "L ARM"),
                          ("arm_right", "R ARM"), ("leg_left", "L LEG"),
                          ("leg_right", "R LEG")):
            box = tk.Frame(limbs, bg=PANEL, padx=10, pady=4)
            box.pack(side="left", padx=(0, 10))
            tk.Label(box, text=name, bg=PANEL, fg=DIM,
                     font=("Consolas", 9)).pack(anchor="w")
            value = tk.Label(box, text="?", bg=PANEL, fg=DIM,
                             font=("Consolas", 24, "bold"))
            value.pack(anchor="w")
            self.limb_labels[key] = value

        controls = tk.Frame(self.root, bg=BG, padx=12, pady=6)
        controls.pack(fill="x")
        self.pause_button = ttk.Button(controls, text="Pause", command=self._toggle_pause)
        self.pause_button.pack(side="left")
        ttk.Button(controls, text="Clear", command=self._clear).pack(side="left", padx=6)
        ttk.Checkbutton(controls, text="显示全部行（不只命令）",
                        variable=self.show_all).pack(side="left", padx=6)
        self.status = tk.Label(controls, text=str(self.log_path), bg=BG, fg=DIM,
                               font=("Consolas", 9))
        self.status.pack(side="right")

    def _build_table(self) -> None:
        frame = tk.Frame(self.root, bg=BG, padx=12, pady=4)
        frame.pack(fill="both", expand=True)
        columns = ("time", "t", "gen", "hp", "sta", "limbs", "stim", "debuff", "ab", "events")
        self.tree = ttk.Treeview(frame, columns=columns, show="headings")
        widths = {"time": 100, "t": 75, "gen": 45, "hp": 85, "sta": 55,
                  "limbs": 115, "stim": 65, "debuff": 150, "ab": 60, "events": 360}
        for column in columns:
            self.tree.heading(column, text=column.upper())
            self.tree.column(column, width=widths[column], anchor="w")
        scroll = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.tree.tag_configure("command", foreground=CYAN)
        self.tree.tag_configure("severe", foreground=RED)
        self.tree.tag_configure("normal", foreground=FG)

    def _build_footer(self) -> None:
        self.footer = tk.Label(self.root, text="waiting for log...", bg=BG, fg=DIM,
                               anchor="w", padx=12, pady=4,
                               font=("Consolas", 9))
        self.footer.pack(fill="x")

    def _load_initial(self, last: int) -> None:
        try:
            with self.log_path.open("rb") as stream:
                stream.seek(0, 2)
                start = max(0, stream.tell() - 256 * 1024)
                stream.seek(start)
                if start:
                    stream.readline()
                lines = deque(stream, maxlen=max(1, min(last, 400)))
        except OSError:
            return
        for line in lines:
            try:
                record = json.loads(line)
                if isinstance(record, dict):
                    self._add_record(record)
            except json.JSONDecodeError:
                continue
        self.tail.reset_to_end()

    def _add_record(self, record: dict) -> None:
        self._update_state(record)
        levels = record.get("levels") or []
        codes = record.get("limb_est") or ""
        limbs = " ".join(
            str(v) + (codes[i] if i < len(codes) and codes[i] != "n" else "")
            for i, v in enumerate(levels[:5])) if levels else "?"
        stim = record.get("stim")
        cap = record.get("stim_capacity")
        stim_text = "--" if stim is None else str(stim)
        if stim is not None and cap:
            stim_text += f"/{cap}"
        when = str(record.get("ts", ""))[11:23]
        t = record.get("t")
        t_text = "" if t is None else f"{t:.2f}"
        gen = record.get("generation")
        events = _event_text(record)
        tags = ("command",) if events else ("normal",)
        if record.get("dead") or (levels and min(levels) == 0):
            tags = ("severe",)
        if record.get("reason"):
            events = " ".join(filter(None, [record["reason"], events]))
        self.tree.insert("", "end", values=(
            when, t_text, "" if gen is None else gen,
            _hp_text(record), _pct(record.get("stamina_pct")),
            limbs, stim_text, _debuff_text(record), _output_text(record), events), tags=tags)
        children = self.tree.get_children()
        if len(children) > 400:
            self.tree.delete(*children[:len(children) - 400])
        if self.tree.yview()[1] > 0.98:
            self.tree.see(self.tree.get_children()[-1])

    def _update_state(self, record: dict) -> None:
        self.footer.configure(
            text=f"seq={record.get('seq')}  mode={record.get('mode')}  "
                 f"hp_raw={record.get('hp_raw')}  raw_zone={record.get('zone_raw')}  "
                 f"{record.get('reason') or ''}  log={self.log_path.name}")
        hp = record.get("hp_pct")
        hp_color = RED if hp is not None and hp <= 25 else (
            YELLOW if hp is not None and hp < 75 else FG)
        self.hp_label.configure(text=f"HP {_hp_text(record)}", fg=hp_color)
        self.sta_label.configure(text=f"STA {_pct(record.get('stamina_pct'))}")
        stim = record.get("stim")
        cap = record.get("stim_capacity")
        self.stim_label.configure(
            text=f"STIM {stim if stim is not None else '--'}"
                 + (f"/{cap}" if cap else ""))
        levels = record.get("levels") or []
        codes = record.get("limb_est") or ""
        for index, key in enumerate(("chest", "arm_left", "arm_right",
                                     "leg_left", "leg_right")):
            value = levels[index] if index < len(levels) else None
            code = codes[index] if index < len(codes) else ""
            text, color = _limb_style(value, code)
            self.limb_labels[key].configure(text=text, fg=color)
        self.gen_label.configure(text=f"gen {record.get('generation')}")
        t = record.get("t")
        self.t_label.configure(text="t --" if t is None else f"t {t:.2f}")
        self.weapon_label.configure(text=format_weapon(record.get("weapon")) or "WEAPON --")
        count = record.get("icon_count")
        parts = record.get("icon_parts") or []
        if count is None:
            self.icon_label.configure(text="DEBUFF --")
        else:
            text = f"DEBUFF {count}"
            if parts:
                text += " " + " ".join(str(p).upper() for p in parts)
            self.icon_label.configure(text=text)
        posture = record.get("posture") or {}
        self.posture_label.configure(
            text=f"STANCE {posture.get('stance', '?')} "
                 f"MOTION {posture.get('motion_mode', '?')}")

    def _toggle_pause(self) -> None:
        self.paused = not self.paused
        self.pause_button.configure(text="Resume" if self.paused else "Pause")

    def _clear(self) -> None:
        self.tree.delete(*self.tree.get_children())

    def _poll(self) -> None:
        records = self.tail.read_new()
        if not self.paused:
            # Bound widget updates even after a burst of game records.
            for record in records[-100:]:
                self._add_record(record)
        self.root.after(200, self._poll)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log", default=str(DEFAULT_LOG))
    parser.add_argument("--last", type=int, default=100)
    parser.add_argument("--smoke", action="store_true",
                        help="open then close after 500 ms (startup check)")
    args = parser.parse_args(argv)
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        print(f"cannot open Tk window: {exc}", file=sys.stderr)
        return 2
    DebugApp(root, Path(args.log), args.last)
    if args.smoke:
        root.after(500, root.destroy)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

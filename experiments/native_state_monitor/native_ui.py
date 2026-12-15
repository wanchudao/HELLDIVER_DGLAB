"""Tk styles and layout shared by the native desktop pages."""
from __future__ import annotations

from pathlib import Path
import os
import sys
import tkinter as tk
from tkinter import ttk

from PIL import Image, ImageDraw, ImageOps, ImageTk


BACKGROUND = "#191b20"
PANEL = "#23262c"
RAIL = "#1d2026"
FIELD = "#2d3139"
TEXT = "#f3f1eb"
MUTED = "#b8bbc3"
EDGE = "#3a3e46"
FIELD_EDGE = "#515763"
YELLOW = "#f1d889"
YELLOW_TEXT = "#252117"
SELECTED = "#40392b"
GREEN = "#98caa8"
RED = "#efada7"
FONT = "Microsoft YaHei UI"
SUPPORT_CODE = Path(__file__).resolve().with_name("wechat_support.png")
NUMERIC = "Bahnschrift"
_DISABLED = "#989da8"
_FIELD_HOVER = "#383d47"
_GOLD_HOVER = "#f6e4ab"
_GOLD_PRESSED = "#dcc477"


def install(root):
    root.configure(background=BACKGROUND)
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure(".", background=PANEL, foreground=TEXT, font=(FONT, 10),
                    bordercolor=EDGE, lightcolor=EDGE, darkcolor=EDGE, focuscolor=YELLOW,
                    selectbackground=YELLOW, selectforeground=YELLOW_TEXT)
    style.configure("Page.TFrame", background=BACKGROUND)
    style.configure("Rail.TFrame", background=RAIL)
    style.configure("Header.TFrame", background=PANEL)
    style.configure("Panel.TFrame", background=PANEL, borderwidth=0, relief="flat")
    style.configure("Briefing.TFrame", background=SELECTED)
    style.configure("Title.TLabel", background=BACKGROUND, font=(FONT, 22, "bold"))
    style.configure("Crumb.TLabel", background=BACKGROUND, foreground=MUTED, font=(FONT, 9))
    style.configure("PageNote.TLabel", background=BACKGROUND, foreground=MUTED, font=(FONT, 9))
    style.configure("PageError.TLabel", background=BACKGROUND, foreground=RED, font=(FONT, 9))
    style.configure("Section.TLabel", font=(FONT, 12, "bold"))
    style.configure("Briefing.TLabel", background=SELECTED, font=(FONT, 11, "bold"))
    style.configure("BriefingNote.TLabel", background=SELECTED, foreground=TEXT, font=(FONT, 9))
    style.configure("Brand.TLabel", font=(NUMERIC, 13, "bold"))
    style.configure("Muted.TLabel", foreground=MUTED, font=(FONT, 9))
    style.configure("Focus.TLabel", foreground=YELLOW, font=(FONT, 10, "bold"))
    style.configure("Status.TLabel", foreground=MUTED, font=(FONT, 9))
    style.configure("Running.TLabel", foreground=GREEN, font=(FONT, 9))
    style.configure("Error.TLabel", foreground=RED, font=(FONT, 9))
    style.configure("Stat.TLabel", font=(NUMERIC, 24, "bold"))
    style.configure("Output.TLabel", foreground=YELLOW, font=(NUMERIC, 21, "bold"))
    style.configure("Port.TLabel", background=FIELD, font=(NUMERIC, 11, "bold"), padding=(6, 3))
    _style_buttons(style)
    _style_fields(style)
    _style_checks(style)
    style.configure("TLabelframe", background=PANEL, bordercolor=EDGE)
    style.configure("TLabelframe.Label", background=PANEL, foreground=TEXT, font=(FONT, 10, "bold"))
    for name in ("Horizontal.TSeparator", "Vertical.TSeparator"):
        style.configure(name, background=EDGE)
    style.configure("TScrollbar", background=FIELD_EDGE, troughcolor=PANEL,
                    bordercolor=PANEL, arrowsize=10, gripcount=0)
    style.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=TEXT,
                    borderwidth=0, rowheight=32)
    style.configure("Treeview.Heading", background=FIELD, foreground=MUTED, padding=(8, 6), relief="flat")
    style.map("Treeview", background=[("selected", SELECTED)], foreground=[("selected", YELLOW)])
    brand_path = brand_image_path()
    try:
        brand = brand_image(256, brand_path)
    except (OSError, ValueError):
        brand = brand_image(256)
    root._native_mark = ImageTk.PhotoImage(brand.resize((38, 38), Image.Resampling.LANCZOS), master=root)
    root.iconphoto(True, *(ImageTk.PhotoImage(brand.resize((size, size), Image.Resampling.LANCZOS), master=root)
                           for size in (16, 32, 64)))
    root.option_add("*TCombobox*Listbox.background", FIELD)
    root.option_add("*TCombobox*Listbox.foreground", TEXT)
    root.option_add("*TCombobox*Listbox.selectBackground", YELLOW)
    root.option_add("*TCombobox*Listbox.selectForeground", YELLOW_TEXT)
    return style


def _style_buttons(style):
    palettes = (
        ("TButton", PANEL, FIELD, _FIELD_HOVER, "#333842", TEXT),
        ("Accent.TButton", PANEL, YELLOW, _GOLD_HOVER, _GOLD_PRESSED, YELLOW_TEXT),
        ("Danger.TButton", PANEL, "#382d30", "#473438", "#4b3438", RED),
        ("Quiet.TButton", PANEL, None, FIELD, "#333842", MUTED),
        ("Details.TButton", PANEL, None, FIELD, "#333842", MUTED),
        ("Nav.TButton", RAIL, None, FIELD, SELECTED, TEXT),
        ("Selected.Nav.TButton", RAIL, SELECTED, "#4a4130", "#4e4432", YELLOW),
        ("Tab.TButton", BACKGROUND, None, FIELD, SELECTED, MUTED),
        ("Selected.Tab.TButton", BACKGROUND, SELECTED, "#4a4130", "#4e4432", YELLOW),
    )
    for name, surface, fill, hover, pressed, ink in palettes:
        # Native solid fills avoid tiling a translucent raster for each redraw.
        background = fill or surface
        states = [("disabled", FIELD if fill else surface), ("pressed", pressed), ("active", hover), ("!disabled", background)]
        style.configure(name, background=background, foreground=ink, padding=(12, 7),
                        relief="flat", borderwidth=1, focuscolor=YELLOW)
        style.map(name, background=states, bordercolor=states, darkcolor=states, lightcolor=states,
                  foreground=[("disabled", _DISABLED), ("!disabled", ink)])
    style.configure("Accent.TButton", font=(FONT, 10, "bold"))
    for name in ("Nav.TButton", "Selected.Nav.TButton"):
        style.configure(name, anchor="w", padding=(13, 10))
    style.configure("Details.TButton", anchor="w", padding=(4, 5))
    for name in ("Tab.TButton", "Selected.Tab.TButton"):
        style.configure(name, padding=(11, 7))


def _style_fields(style):
    for kind in ("TEntry", "Focus.TEntry", "TCombobox", "TSpinbox"):
        edge = "#9d8b55" if kind == "Focus.TEntry" else FIELD_EDGE
        style.configure(kind, fieldbackground=FIELD, background=FIELD, foreground=TEXT,
                        insertcolor=TEXT, arrowcolor=MUTED, bordercolor=edge, lightcolor=FIELD,
                        darkcolor=FIELD, padding=(8, 6))
        style.map(kind, fieldbackground=[("disabled", RAIL), ("readonly", FIELD)],
                  bordercolor=[("disabled", EDGE), ("focus", YELLOW)],
                  foreground=[("disabled", _DISABLED), ("readonly", TEXT)],
                  selectbackground=[("!disabled", SELECTED)], selectforeground=[("!disabled", TEXT)])


def _style_checks(style):
    style.configure("TCheckbutton", indicatorbackground=FIELD, indicatorforeground=YELLOW_TEXT,
                    upperbordercolor=FIELD_EDGE, lowerbordercolor=FIELD_EDGE, indicatormargin=(0, 0, 6, 0))
    style.map("TCheckbutton", background=[("active", PANEL)], foreground=[("disabled", _DISABLED)],
              indicatorbackground=[("selected", YELLOW)])


class PageViewport(ttk.Frame):
    """Keep page headers reachable at smaller window sizes."""

    def __init__(self, parent):
        super().__init__(parent, style="Page.TFrame")
        self.canvas = tk.Canvas(self, background=BACKGROUND, highlightthickness=0, yscrollincrement=18)
        self.bar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.bar.set)
        # Reserve the scrollbar width. Changing it when content overflows can
        # change text wrapping and make the page alternate between two layouts.
        self.bar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.body = ttk.Frame(self.canvas, style="Page.TFrame", padding=(20, 18))
        self._item = self.canvas.create_window(0, 0, window=self.body, anchor="nw")
        self._width = None
        self._region = None
        self._wheel_remainder = 0
        self.body.bind("<Configure>", self._content_size)
        self.canvas.bind("<Configure>", self._viewport_size)
        self.winfo_toplevel().bind("<MouseWheel>", self._wheel, add="+")

    def top(self):
        self._wheel_remainder = 0
        self.canvas.yview_moveto(0)

    def _viewport_size(self, event):
        if self._width != event.width:
            self._width = event.width
            self.canvas.itemconfigure(self._item, width=event.width)

    def _content_size(self, _event=None):
        region = self.canvas.bbox(self._item)
        if region != self._region:
            self._region = region
            self.canvas.configure(scrollregion=region)

    def _wheel(self, event):
        widget = event.widget
        if not isinstance(widget, tk.Misc) or widget.winfo_class() in ("Text", "TCombobox", "TSpinbox", "Listbox", "Treeview"):
            return
        while widget is not None:
            if widget is self:
                self._wheel_remainder += event.delta * 3
                steps = int(self._wheel_remainder / 120)
                if steps:
                    self._wheel_remainder -= steps * 120
                    self.canvas.yview_scroll(-steps, "units")
                return "break"
            widget = widget.master


class SplitPanels(ttk.Frame):
    def __init__(self, parent, *, breakpoint=790):
        super().__init__(parent, style="Page.TFrame")
        self.breakpoint = breakpoint
        self.left = ttk.Frame(self, style="Panel.TFrame")
        self.right = ttk.Frame(self, style="Panel.TFrame")
        self._stacked = None
        self.bind("<Configure>", self._layout)
        self._layout()

    def _layout(self, event=None):
        stacked = event is not None and event.width < self.breakpoint
        if stacked == self._stacked:
            return
        self._stacked = stacked
        self.columnconfigure(0, weight=1 if stacked else 11, uniform="" if stacked else "panels")
        self.columnconfigure(1, weight=0 if stacked else 10, uniform="" if stacked else "panels")
        self.left.grid(row=0, column=0, sticky="new", padx=(0, 0 if stacked else 6))
        self.right.grid(row=int(stacked), column=int(not stacked), sticky="new",
                        padx=(0 if stacked else 6, 0), pady=(12 if stacked else 0, 0))


class Details(ttk.Frame):
    def __init__(self, parent, title, *, opened=False):
        super().__init__(parent)
        self.title = title
        self.button = ttk.Button(self, style="Details.TButton", command=self.toggle)
        self.button.pack(anchor="w")
        self.content = ttk.Frame(self)
        self.set_open(opened)

    def set_open(self, value):
        self.opened = value
        self.button.configure(text=("▾  " if value else "▸  ") + self.title)
        if value:
            self.content.pack(fill="x", pady=(3, 5))
        else:
            self.content.pack_forget()

    def toggle(self):
        self.set_open(not self.opened)


def support_image(parent):
    """Use only the local square QR asset. A missing image disables the optional page."""
    try:
        with Image.open(SUPPORT_CODE, formats=["PNG"]) as image:
            if image.width != image.height:
                return None
            code = image.convert("RGB").resize((190, 190), Image.Resampling.LANCZOS)
    except (OSError, ValueError, Image.DecompressionBombError):
        return None
    return ImageTk.PhotoImage(code, master=parent)


def brand_image_path() -> Path | None:
    override = os.environ.get("HELLDIVER_BRANDING_FILE")
    if override:
        return Path(override).expanduser()
    if getattr(sys, "frozen", False):
        local = Path(sys.executable).resolve().with_name("branding.png")
        if local.is_file():
            return local
    bundled = Path(__file__).resolve().with_name("branding.png")
    return bundled if bundled.is_file() else None


def brand_image(size, path=None):
    if path is not None:
        with Image.open(path, formats=["PNG"]) as source:
            image = source.convert("RGBA")
    else:
        image = Image.new("RGBA", (256, 256))
        draw = ImageDraw.Draw(image)
        draw.rounded_rectangle((12, 12, 244, 244), radius=54, fill=YELLOW)
        draw.line(((48, 131), (82, 131), (104, 100), (128, 159),
                   (155, 78), (179, 131), (208, 131)),
                  fill=YELLOW_TEXT, width=16, joint="curve")
    return ImageOps.pad(image, (size, size), Image.Resampling.LANCZOS, color=(0, 0, 0, 0))


def mark(parent):
    root = parent.winfo_toplevel()
    return tk.Label(parent, image=root._native_mark, background=PANEL, borderwidth=0, highlightthickness=0)


def page_heading(parent, section, title):
    row = ttk.Frame(parent, style="Page.TFrame")
    row.pack(fill="x", pady=(0, 14))
    heading = ttk.Frame(row, style="Page.TFrame")
    heading.pack(side="left")
    if section:
        ttk.Label(heading, text=section, style="Crumb.TLabel").pack(anchor="w")
    ttk.Label(heading, text=title, style="Title.TLabel").pack(anchor="w")
    return row

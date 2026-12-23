"""Shared UI theme for the Drive Manager Tkinter GUI (light + dark).

One design system for every panel: apply_theme() configures the ttk
styles (clam-based, so colours are fully ours on Windows/Linux/macOS)
for regular widget classes plus Accent/Danger/Segment button variants.
Default mode is light; the unified app's toggle re-applies dark.
"""

from __future__ import annotations

import sys
import tkinter as tk
from tkinter import ttk

if sys.platform.startswith("win"):
    FONT_FAMILY, FONT_MONO = "Segoe UI", "Consolas"
elif sys.platform == "darwin":
    FONT_FAMILY, FONT_MONO = "Helvetica Neue", "Menlo"
else:
    FONT_FAMILY, FONT_MONO = "DejaVu Sans", "DejaVu Sans Mono"

FONT = (FONT_FAMILY, 10)
FONT_BOLD = (FONT_FAMILY, 10, "bold")
FONT_TITLE = (FONT_FAMILY, 15, "bold")
FONT_CAPTION = (FONT_FAMILY, 9)
FONT_MONO = (FONT_MONO, 9)

# Fixed dark console colours for log Text widgets (readable in both modes).
CONSOLE_BG, CONSOLE_FG = "#111418", "#d8dee9"

LIGHT = {
    "bg": "#f3f4f6", "surface": "#ffffff", "surface_alt": "#e9ebef",
    "border": "#d3d8e0", "text": "#1c2430", "muted": "#6b7482",
    "accent": "#2563eb", "accent_hover": "#1d4ed8", "accent_text": "#ffffff",
    "danger": "#dc2626", "danger_hover": "#b91c1c",
    "field": "#ffffff", "field_text": "#1c2430",
    "progress_trough": "#e2e5ea",
}

DARK = {
    "bg": "#14171c", "surface": "#1c2027", "surface_alt": "#262c36",
    "border": "#313844", "text": "#e7ebf0", "muted": "#9aa5b5",
    "accent": "#3b82f6", "accent_hover": "#2563eb", "accent_text": "#ffffff",
    "danger": "#ef4444", "danger_hover": "#dc2626",
    "field": "#1a1e24", "field_text": "#e7ebf0",
    "progress_trough": "#262c36",
}


def palette(dark: bool) -> dict:
    return DARK if dark else LIGHT


def human_bytes(n) -> str:
    n = float(n or 0)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TiB"


def labeled_entry(parent, row: int, text: str, var, browse_command=None,
                  columnspan: int = 1) -> int:
    """Modern form field: muted label above a full-width entry (+ Browse).

    Grids the label at ``row`` and entry row at ``row+1`` (parent needs
    column 0 weighted). Returns the next free row.
    """
    ttk.Label(parent, text=text, style="Muted.TLabel").grid(
        row=row, column=0, columnspan=columnspan, sticky="w",
        padx=6, pady=(6, 1))
    entry_row = ttk.Frame(parent)
    entry_row.grid(row=row + 1, column=0, columnspan=columnspan,
                   sticky="ew", padx=6, pady=(0, 4))
    entry_row.columnconfigure(0, weight=1)
    ttk.Entry(entry_row, textvariable=var).grid(row=0, column=0, sticky="ew")
    if browse_command is not None:
        ttk.Button(entry_row, text="Browse…",
                   command=browse_command).grid(row=0, column=1, padx=(6, 0))
    return row + 2


_WHEEL_BOUND = False


def _scroll_wheel(event):
    if isinstance(event.widget, tk.Text):
        return  # let log/console widgets scroll themselves
    canvas = None
    node = event.widget
    while node is not None:
        canvas = getattr(node, "_scroll_canvas", None)
        if canvas is not None:
            break
        node = node.master
    if canvas is None:
        return
    delta = getattr(event, "delta", 0) or 0
    num = getattr(event, "num", 0) or 0
    if delta > 0 or num == 4:
        canvas.yview_scroll(-3, "units")
    elif delta < 0 or num == 5:
        canvas.yview_scroll(3, "units")


def make_scrollable(parent, padding=0):
    """Wrap a panel in a vertically scrollable frame.

    Returns the inner frame to grid/pack widgets into. Mouse-wheel
    scrolling is bound once globally and resolves the canvas from the
    event widget's ancestry, so multiple panels coexist.
    """
    global _WHEEL_BOUND
    container = ttk.Frame(parent)
    container.pack(fill="both", expand=True)
    try:
        bg = parent.cget("background")
    except Exception:
        bg = "#f3f4f6"
    canvas = tk.Canvas(container, highlightthickness=0, bg=bg)
    scrollbar = ttk.Scrollbar(container, orient="vertical",
                              command=canvas.yview)
    canvas.configure(yscrollcommand=scrollbar.set)
    canvas.pack(side="left", fill="both", expand=True)
    scrollbar.pack(side="right", fill="y")
    inner = ttk.Frame(canvas, padding=padding)
    inner._scroll_canvas = canvas
    window = canvas.create_window((0, 0), window=inner, anchor="nw")

    def _on_resize(event):
        canvas.itemconfig(window, width=event.width,
                          height=max(event.height, inner.winfo_reqheight()))
        canvas.configure(scrollregion=canvas.bbox("all"))

    canvas.bind("<Configure>", _on_resize)
    inner.bind("<Configure>",
               lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
    if not _WHEEL_BOUND:
        canvas.bind_all("<MouseWheel>", _scroll_wheel)
        canvas.bind_all("<Button-4>", _scroll_wheel)
        canvas.bind_all("<Button-5>", _scroll_wheel)
        _WHEEL_BOUND = True
    return inner


def apply_theme(root, dark: bool = False) -> dict:
    """(Re)configure all ttk styles for the given mode. Returns palette."""
    p = palette(dark)
    style = ttk.Style(root)
    style.theme_use("clam")

    style.configure(".", background=p["bg"], foreground=p["text"], font=FONT)
    style.configure("TFrame", background=p["bg"])
    style.configure("Surface.TFrame", background=p["surface"])
    style.configure("TLabel", background=p["bg"], foreground=p["text"])
    style.configure("Surface.TLabel", background=p["surface"],
                    foreground=p["text"])
    style.configure("Muted.TLabel", background=p["bg"], foreground=p["muted"],
                    font=FONT_CAPTION)
    style.configure("MutedSurface.TLabel", background=p["surface"],
                    foreground=p["muted"], font=FONT_CAPTION)
    style.configure("Accent.TLabel", background=p["bg"],
                    foreground=p["accent"], font=FONT_BOLD)
    style.configure("Title.TLabel", background=p["bg"], foreground=p["text"],
                    font=FONT_TITLE)

    def _button(name, bg, fg, hover):
        style.configure(name, background=bg, foreground=fg, font=FONT,
                        borderwidth=1, relief="flat", padding=(10, 5),
                        bordercolor=p["border"])
        style.map(name, background=[("active", hover),
                                    ("disabled", p["surface_alt"])],
                  foreground=[("disabled", p["muted"])])

    _button("TButton", p["surface"], p["text"], p["surface_alt"])
    _button("Accent.TButton", p["accent"], p["accent_text"], p["accent_hover"])
    _button("Danger.TButton", p["danger"], "#ffffff", p["danger_hover"])
    _button("Segment.TButton", p["surface_alt"], p["muted"], p["surface"])
    _button("SegmentSelected.TButton", p["surface"], p["text"], p["surface"])

    style.configure("TEntry", fieldbackground=p["field"],
                    foreground=p["field_text"], insertcolor=p["field_text"],
                    bordercolor=p["border"], lightcolor=p["border"],
                    darkcolor=p["border"], padding=4)
    style.configure("TCombobox", fieldbackground=p["field"],
                    background=p["surface_alt"], foreground=p["text"],
                    bordercolor=p["border"], padding=4)
    style.map("TCombobox", fieldbackground=[("readonly", p["field"])],
              foreground=[("readonly", p["field_text"])])

    for cls in ("TCheckbutton", "TRadiobutton"):
        style.configure(cls, background=p["bg"], foreground=p["text"],
                        font=FONT)
        style.map(cls, background=[("active", p["bg"])])

    style.configure("TLabelframe", background=p["bg"],
                    bordercolor=p["border"], padding=8)
    style.configure("TLabelframe.Label", background=p["bg"],
                    foreground=p["muted"], font=FONT_BOLD)
    style.configure("TSeparator", background=p["border"])

    style.configure("TNotebook", background=p["bg"], borderwidth=0)
    style.configure("TNotebook.Tab", background=p["surface_alt"],
                    foreground=p["muted"], font=FONT, padding=(14, 7),
                    borderwidth=0)
    style.map("TNotebook.Tab",
              background=[("selected", p["surface"]), ("active", p["surface"])],
              foreground=[("selected", p["text"]), ("active", p["text"])])

    style.configure("Treeview", background=p["field"],
                    foreground=p["field_text"], fieldbackground=p["field"],
                    borderwidth=0, font=FONT)
    style.configure("Treeview.Heading", background=p["surface_alt"],
                    foreground=p["text"], font=FONT_BOLD)
    style.map("Treeview", background=[("selected", p["accent"])],
              foreground=[("selected", "#ffffff")])

    style.configure("TProgressbar", troughcolor=p["progress_trough"],
                    background=p["accent"], bordercolor=p["progress_trough"],
                    borderwidth=0, thickness=8)
    style.configure("TScrollbar", troughcolor=p["bg"],
                    background=p["surface_alt"], bordercolor=p["border"],
                    arrowcolor=p["muted"])
    try:
        root.configure(bg=p["bg"])
    except Exception:
        pass  # embedded root may be a plain Frame
    return p

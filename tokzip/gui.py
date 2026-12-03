from __future__ import annotations

import logging
import os
import platform
import queue
import re
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path
from shutil import copyfileobj
from typing import Optional

from .clipboard import copy_file_to_clipboard
from .config import (APP_NAME, DEFAULT_MODE, MODES, OUTPUT_DIRECTORY, SPINNER_DELAY, SPINNER_FRAMES,
                     SPINNER_INTERVAL, Options, Result, Source, fmt_change)
from .deps import get_dnd
from .dictionary import tag_pattern
from .logging_setup import UiLogHandler, setup_logging
from .pathguard import normalize_fs_path, output_writer, write_output
from .runner import _DICT, run_job
from .streaming import STREAM_TEXT, STREAM_V3

class P:
    BG = "#141519"
    SURFACE = "#1b1c22"
    SURFACE2 = "#242630"
    HOVER = "#30323e"
    BORDER = "#333541"
    TEXT = "#e5e7eb"
    MUTED = "#a6aab4"
    DIM = "#777b88"
    ACCENT = "#a9b0e5"
    ACCENT_H = "#c2c5ef"
    ACCENT_D = "#30334b"
    ON_ACCENT = "#141519"
    WARN = "#d1b168"
    ERR = "#df9292"
    PREVIEW = "#111216"


UI_SCALE = 1.0


def px(v: float) -> int:
    return int(round(v * UI_SCALE))


def fmt_size(n: float, russian: bool) -> str:
    byte, kb, mb = ("Б", "КБ", "МБ") if russian else ("B", "KB", "MB")
    if n < 1024:
        return f"{int(n)} {byte}"
    if n < 1024 ** 2:
        return f"{n / 1024:.1f} {kb}"
    return f"{n / 1024 ** 2:.2f} {mb}"


def fmt_tokens(n: int, exact: bool, russian: bool) -> str:
    if n >= 10_000:
        unit = " тыс. ток." if russian else "K tokens"
        return f"≈ {n / 1000:.0f}{unit}"
    count = f"{n:,}"
    if russian:
        return f"{'' if exact else '≈ '}{count.replace(',', ' ')} ток."
    return f"{'' if exact else '≈ '}{count} tokens"


def run_gui(initial: Optional[str] = None, *, lang: Optional[str] = None,
            tokenizer: str = "o200k", skeleton: bool = False, fix_typos: bool = False,
            prose: bool = False, synonyms: bool = False, ai: bool = False,
            ai_url: Optional[str] = None, ai_model: Optional[str] = None,
            ai_key: Optional[str] = None, ai_mode: str = "telegraphic") -> None:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    from tkinter import font as tkfont

    russian = lang != "en"

    def tr(ru, en):
        return ru if russian else en

    def count(n):
        formatted = f"{n:,}"
        return formatted.replace(",", " ") if russian else formatted

    global UI_SCALE
    if platform.system() == "Windows":
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:  # noqa: BLE001
            pass

    dnd = None
    root = None
    if extension := get_dnd():
        dnd_tk, file_type = extension
        try:
            root = dnd_tk.Tk()
            dnd = file_type
        except (RuntimeError, tk.TclError):
            pass
    if root is None:
        try:
            root = tk.Tk()
        except tk.TclError as error:
            raise RuntimeError(str(error)) from error

    UI_SCALE = max(1.0, min(2.5, root.winfo_fpixels("1i") / 96.0))
    root.title(APP_NAME)
    assets = Path(__file__).parent / "assets"
    if bundle := getattr(sys, "_MEIPASS", None):
        try:
            if not assets.is_dir():
                assets = Path(bundle) / "tokzip" / "assets"
        except OSError:
            assets = Path(bundle) / "tokzip" / "assets"
    try:
        root.iconphoto(True, tk.PhotoImage(master=root, file=str(assets / "icon.png")))
    except (OSError, RuntimeError, tk.TclError):
        pass
    if sys.platform == "win32":
        try:
            root.iconbitmap(str(assets / "icon.ico"))
        except (OSError, RuntimeError, tk.TclError):
            pass
    root.configure(bg=P.BG)
    root.geometry(f"{px(1120)}x{px(790)}")
    root.minsize(px(980), px(700))

    fams = set(tkfont.families(root))

    def pick(cands, default):
        return next((c for c in cands if c in fams), default)

    UI = pick(["Segoe UI", "SF Pro Text", "Inter", "Helvetica Neue", "Ubuntu", "DejaVu Sans"], "TkDefaultFont")
    MONO = pick(["Cascadia Mono", "Consolas", "JetBrains Mono", "Menlo", "DejaVu Sans Mono"], "TkFixedFont")
    F = lambda size, bold=False: (UI, size, "bold" if bold else "normal")  # noqa: E731

    st = ttk.Style(root)
    st.theme_use("clam")
    st.layout("Slim.Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {
        "children": [("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})], "sticky": "ns"})])
    st.configure("Slim.Vertical.TScrollbar", background=P.SURFACE2, troughcolor=P.PREVIEW,
                 bordercolor=P.PREVIEW, lightcolor=P.SURFACE2, darkcolor=P.SURFACE2, width=px(10))
    st.map("Slim.Vertical.TScrollbar", background=[("active", P.HOVER), ("pressed", P.DIM)])
    st.configure("Accent.Horizontal.TProgressbar", troughcolor=P.SURFACE2, background=P.ACCENT,
                 bordercolor=P.SURFACE, lightcolor=P.ACCENT, darkcolor=P.ACCENT, thickness=px(6))

    class Card(tk.Frame):
        def __init__(self, parent, title=None):
            super().__init__(parent, bg=P.BORDER, padx=1, pady=1)
            self.body = tk.Frame(self, bg=P.SURFACE)
            self.body.pack(fill="both", expand=True)
            if title:
                tk.Label(self.body, text=title.upper(), font=F(8, True), fg=P.MUTED, bg=P.SURFACE
                         ).pack(anchor="w", padx=px(14), pady=(px(11), px(5)))

    class Btn(tk.Label):
        KINDS = {"primary": (P.ACCENT, P.ACCENT_H, P.ON_ACCENT), "ghost": (P.SURFACE2, P.HOVER, P.TEXT)}

        def __init__(self, parent, text, command, kind="ghost", font=None, pady=7, padx=14):
            self.bg, self.hv, self.fg = self.KINDS[kind]
            super().__init__(parent, text=text, bg=self.bg, fg=self.fg, font=font or F(9),
                             padx=px(padx), pady=px(pady), cursor="hand2")
            self.cmd, self.enabled, self.kind = command, True, kind
            self.bind("<Enter>", lambda e: self.enabled and self.config(bg=self.hv))
            self.bind("<Leave>", lambda e: self.config(bg=self.bg if self.enabled else P.SURFACE2))
            self.bind("<Button-1>", lambda e: self.enabled and self.cmd())

        def set_enabled(self, on: bool, text: Optional[str] = None):
            self.enabled = on
            if text:
                self.config(text=text)
            if on:
                self.config(bg=self.bg, fg=self.fg, cursor="hand2")
            else:
                self.config(bg=P.SURFACE2, fg=P.DIM, cursor="arrow")

    class Segmented(tk.Frame):
        def __init__(self, parent, options, var):
            super().__init__(parent, bg=P.SURFACE2)
            self.var, self.labels = var, {}
            for c, (val, text) in enumerate(options):
                self.columnconfigure(c, weight=1, uniform="seg")
                lb = tk.Label(self, text=text, font=F(9), bg=P.SURFACE2, fg=P.MUTED,
                              padx=px(6), pady=px(6), cursor="hand2")
                lb.grid(row=0, column=c, sticky="nsew", padx=px(2), pady=px(2))
                lb.bind("<Button-1>", lambda e, v=val: var.set(v))
                lb.bind("<Enter>", lambda e, v=val: v != var.get() and self.labels[v].config(bg=P.HOVER))
                lb.bind("<Leave>", lambda e: self.refresh())
                self.labels[val] = lb
            var.trace_add("write", lambda *a: self.refresh())
            self.refresh()

        def refresh(self):
            for v, lb in self.labels.items():
                on = v == self.var.get()
                lb.config(bg=P.ACCENT_D if on else P.SURFACE2, fg=P.ACCENT if on else P.MUTED,
                          font=F(9, on))

    class Switch(tk.Canvas):
        def __init__(self, parent, var):
            w, h = px(38), px(22)
            super().__init__(parent, width=w, height=h, bg=P.SURFACE, highlightthickness=0, cursor="hand2")
            self.var, self.w, self.h = var, w, h
            self.bind("<Button-1>", lambda e: var.set(not var.get()))
            var.trace_add("write", lambda *a: self.draw())
            self.draw()

        def draw(self):
            self.delete("all")
            on = self.var.get()
            col = P.ACCENT if on else P.BORDER
            w, h = self.w - 2, self.h - 2
            self.create_oval(1, 1, 1 + h, 1 + h, fill=col, outline="")
            self.create_oval(w - h + 1, 1, w + 1, 1 + h, fill=col, outline="")
            self.create_rectangle(1 + h / 2, 1, w + 1 - h / 2, 1 + h, fill=col, outline="")
            r = h / 2 - px(3)
            cx = (w + 1 - h / 2) if on else (1 + h / 2)
            cy = 1 + h / 2
            self.create_oval(cx - r, cy - r, cx + r, cy + r, fill=P.ON_ACCENT if on else P.MUTED, outline="")

    def toggle_row(parent, text, sub, var):
        row = tk.Frame(parent, bg=P.SURFACE)
        row.pack(fill="x", padx=px(14), pady=px(4))
        col = tk.Frame(row, bg=P.SURFACE)
        col.pack(side="left", fill="x", expand=True)
        a = tk.Label(col, text=text, font=F(10), fg=P.TEXT, bg=P.SURFACE, anchor="w", cursor="hand2")
        a.pack(anchor="w")
        b = tk.Label(col, text=sub, font=F(8), fg=P.MUTED, bg=P.SURFACE, anchor="w", cursor="hand2")
        b.pack(anchor="w")
        for w in (a, b):
            w.bind("<Button-1>", lambda e: var.set(not var.get()))
        Switch(row, var).pack(side="right")
        return row

    class Tile(tk.Frame):
        def __init__(self, parent, caption):
            super().__init__(parent, bg=P.BORDER, padx=1, pady=1)
            inner = tk.Frame(self, bg=P.SURFACE)
            inner.pack(fill="both", expand=True)
            tk.Label(inner, text=caption, font=F(8, True), fg=P.MUTED, bg=P.SURFACE
                     ).pack(anchor="w", padx=px(12), pady=(px(9), 0))
            self.val = tk.Label(inner, text="—", font=F(16, True), fg=P.TEXT, bg=P.SURFACE)
            self.val.pack(anchor="w", padx=px(12))
            self.sub = tk.Label(inner, text=" ", font=F(8), fg=P.MUTED, bg=P.SURFACE)
            self.sub.pack(anchor="w", padx=px(12), pady=(0, px(9)))

        def set(self, val, sub, accent=False):
            self.val.config(text=val, fg=P.ACCENT if accent else P.TEXT)
            self.sub.config(text=sub)

    q: "queue.Queue" = queue.Queue()
    logger = setup_logging(extra=UiLogHandler(q))
    mode_v = tk.StringVar(value=DEFAULT_MODE)
    tokenizer_v = tk.StringVar(value=tokenizer)
    skeleton_v = tk.BooleanVar(value=skeleton)
    typos_v = tk.BooleanVar(value=fix_typos)
    prose_v = tk.BooleanVar(value=prose)
    synonyms_v = tk.BooleanVar(value=synonyms)
    ai_v = tk.BooleanVar(value=ai or ai_url is not None or ai_model is not None)
    url_v = tk.StringVar(value=ai_url or "")
    model_v = tk.StringVar(value=ai_model or "")
    type_v = tk.StringVar(value="auto")
    dict_v = tk.BooleanVar(value=True)
    hint_v = tk.BooleanVar(value=False)
    clip_v = tk.BooleanVar(value=True)
    path_v = tk.StringVar(value=initial or "")
    state = {"busy_since": None, "result": None, "inline": None, "view": "result"}

    top = tk.Frame(root, bg=P.BG)
    top.pack(fill="x", padx=px(18), pady=(px(14), px(8)))
    logo = tk.Canvas(top, width=px(32), height=px(32), bg=P.BG, highlightthickness=0)
    logo.pack(side="left")
    logo.create_polygon(px(4), px(4), px(28), px(4), px(28), px(28), px(4), px(28), smooth=False,
                        fill=P.ACCENT_D, outline=P.ACCENT)
    for i, wd in enumerate((18, 13, 8)):
        y = px(10 + i * 6)
        logo.create_line(px(16 - wd / 2), y, px(16 + wd / 2), y, fill=P.ACCENT, width=px(2))
    tb = tk.Frame(top, bg=P.BG)
    tb.pack(side="left", padx=px(10))
    tk.Label(tb, text=APP_NAME, font=F(14, True), fg=P.TEXT, bg=P.BG).pack(anchor="w")
    tk.Label(tb, text=tr("Сжатие контекста для нейросетей", "Context compression for AI"), font=F(9), fg=P.MUTED, bg=P.BG).pack(anchor="w")

    main = tk.Frame(root, bg=P.BG)
    main.pack(fill="both", expand=True, padx=px(18), pady=(0, px(16)))
    main.columnconfigure(0, minsize=px(370))
    main.columnconfigure(1, weight=1)
    main.rowconfigure(0, weight=1)
    left = tk.Frame(main, bg=P.BG)
    left.grid(row=0, column=0, sticky="nsew", padx=(0, px(14)))
    right = tk.Frame(main, bg=P.BG)
    right.grid(row=0, column=1, sticky="nsew")

    run_box = tk.Frame(left, bg=P.BG)
    run_box.pack(side="bottom", fill="x", pady=(px(12), 0))
    controls = tk.Canvas(left, bg=P.BG, highlightthickness=0, width=px(350), height=1)
    control_scroll = ttk.Scrollbar(left, style="Slim.Vertical.TScrollbar", orient="vertical", command=controls.yview)
    control_scroll.pack(side="right", fill="y")
    controls.configure(yscrollcommand=control_scroll.set)
    controls.pack(side="left", fill="both", expand=True)
    cards = tk.Frame(controls, bg=P.BG)
    card_window = controls.create_window((0, 0), window=cards, anchor="nw")
    controls.bind("<Configure>", lambda event: controls.itemconfigure(card_window, width=event.width))
    cards.bind("<Configure>", lambda _: controls.configure(scrollregion=controls.bbox(card_window)))

    def scroll_controls(event):
        if event.widget in (controls, cards) or str(event.widget).startswith(f"{cards}."):
            direction = -1 if event.num == 4 or event.delta > 0 else 1
            controls.yview_scroll(direction, "units")

    for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
        root.bind(sequence, scroll_controls, add=True)

    src_card = Card(cards, tr("Источник", "Source"))
    src_card.pack(fill="x")
    zone = tk.Canvas(src_card.body, height=px(76), bg=P.SURFACE, highlightthickness=0, cursor="hand2")
    zone.pack(fill="x", padx=px(14))
    drop_title = tr("Перетащите файл или папку", "Drop a file or folder")
    drop_hint = (tr("или выберите кнопками ниже", "or use the buttons below") if dnd else
                 tr("выберите файл или папку кнопками ниже", "use the buttons below"))
    zone_txt = {"t": drop_title, "s": drop_hint, "ok": False}

    def draw_zone(_e=None):
        zone.delete("all")
        w, h, r, m = zone.winfo_width(), zone.winfo_height(), px(10), px(2)
        pts = [m + r, m, w - m - r, m, w - m, m, w - m, m + r, w - m, h - m - r, w - m, h - m, w - m - r, h - m,
               m + r, h - m, m, h - m, m, h - m - r, m, m + r, m, m]
        col = P.ACCENT if zone_txt["ok"] else P.DIM
        zone.create_polygon(pts, smooth=True, fill=P.SURFACE2 if zone_txt["ok"] else "", outline=col, dash=(5, 4))
        zone.create_text(w / 2, h / 2 - px(9), text=zone_txt["t"], fill=P.TEXT, font=F(10, True), width=w - px(24))
        zone.create_text(w / 2, h / 2 + px(13), text=zone_txt["s"], fill=P.MUTED, font=F(8), width=w - px(24))

    zone.bind("<Configure>", draw_zone)

    def set_zone(title, sub, ok):
        zone_txt.update(t=title, s=sub, ok=ok)
        draw_zone()

    entry_wrap = tk.Frame(src_card.body, bg=P.BORDER, padx=1, pady=1)
    entry_wrap.pack(fill="x", padx=px(14), pady=(px(10), px(8)))
    entry = tk.Entry(entry_wrap, textvariable=path_v, font=F(9), bg=P.SURFACE2, fg=P.TEXT, relief="flat",
                     insertbackground=P.TEXT, highlightthickness=0, selectbackground=P.ACCENT_D)
    entry.pack(fill="x", ipady=px(6), padx=px(2))
    brow = tk.Frame(src_card.body, bg=P.SURFACE)
    brow.pack(fill="x", padx=px(14), pady=(0, px(14)))

    def update_source_info(*_):
        if state["inline"] is not None:
            characters = count(len(state["inline"]))
            set_zone(tr("Текст из буфера обмена", "Text from clipboard"),
                     tr("{} символов", "{} characters").format(characters), True)
            return
        p = path_v.get().strip()
        if not p:
            set_zone(drop_title, drop_hint, False)
            return
        fp = normalize_fs_path(p)
        if fp.is_file():
            set_zone(fp.name, tr("Файл · {}", "File · {}").format(fmt_size(fp.stat().st_size, russian)), True)
        elif fp.is_dir():
            set_zone(fp.name or str(fp), tr("Папка · все текстовые файлы внутри", "Folder · all text files inside"), True)
        else:
            set_zone(tr("Путь не найден", "Path not found"), p, False)

    def set_path(p):
        state["inline"] = None
        path_v.set(p)
        update_source_info()

    def pick_file():
        p = filedialog.askopenfilename(title=tr("Выберите файл", "Choose a file"))
        if p:
            set_path(p)

    def pick_dir():
        p = filedialog.askdirectory(title=tr("Выберите папку", "Choose a folder"))
        if p:
            set_path(p)

    def from_clip():
        try:
            t = root.clipboard_get()
        except tk.TclError:
            messagebox.showinfo(APP_NAME, tr("В буфере обмена нет текста.", "The clipboard has no text."))
            return
        state["inline"] = t
        path_v.set("")
        update_source_info()

    path_v.trace_add("write", lambda *a: (state.__setitem__("inline", None) if path_v.get() else None,
                                          update_source_info()))
    for txt, cmd in ((tr("Файл…", "File…"), pick_file), (tr("Папка…", "Folder…"), pick_dir), (tr("Из буфера", "Clipboard"), from_clip)):
        Btn(brow, txt, cmd).pack(side="left", padx=(0, px(6)))
    zone.bind("<Button-1>", lambda e: pick_file())

    set_card = Card(cards, tr("Сжатие", "Compression"))
    set_card.pack(fill="x", pady=(px(12), 0))
    mode_labels = {
        "high": tr(MODES["high"].label, "Gentle"),
        "max": tr(MODES["max"].label, "Strong"),
        "brutal": tr("Жёсткий", MODES["brutal"].label),
    }
    descriptions = {key: mode.desc for key, mode in MODES.items()} if russian else {
        "high": "Cleans whitespace and formatting. Keeps comments and markup. Uses the dictionary for clear savings.",
        "max": "Removes comments, docstrings, and Markdown emphasis. Keeps Markdown headings and collapses repeated lines.",
        "brutal": "Packs directory trees and repeated blocks. Strips Markdown heading markers, emoji, and message times.",
    }
    Segmented(set_card.body, mode_labels.items(), mode_v).pack(fill="x", padx=px(14))
    mode_desc = tk.Label(set_card.body, text=descriptions[DEFAULT_MODE], font=F(8), fg=P.MUTED, bg=P.SURFACE,
                         justify="left", anchor="w", wraplength=px(310))
    mode_desc.pack(fill="x", padx=px(14), pady=(px(6), px(8)))
    mode_v.trace_add("write", lambda *a: mode_desc.config(text=descriptions[mode_v.get()]))
    tk.Label(set_card.body, text=tr("ТИП СОДЕРЖИМОГО", "CONTENT TYPE"), font=F(8, True), fg=P.MUTED, bg=P.SURFACE
             ).pack(anchor="w", padx=px(14), pady=(px(2), px(5)))
    Segmented(set_card.body, [("auto", tr("Авто", "Auto")), ("chat", tr("Чат", "Chat")), ("code", tr("Код", "Code")), ("json", "JSON"),
                              ("text", tr("Текст", "Text"))], type_v).pack(fill="x", padx=px(14), pady=(0, px(8)))
    tk.Label(set_card.body, text=tr("ТОКЕНИЗАТОР", "TOKENIZER"), font=F(8, True), fg=P.MUTED, bg=P.SURFACE
             ).pack(anchor="w", padx=px(14), pady=(px(2), px(5)))
    Segmented(set_card.body, [("o200k", "o200k"), ("gemini", "Gemini")], tokenizer_v).pack(fill="x", padx=px(14))
    tk.Frame(set_card.body, bg=P.BORDER, height=1).pack(fill="x", padx=px(14), pady=px(4))
    toggle_row(set_card.body, tr("Словарь повторов", "Repeat dictionary"), tr("Короткие метки вместо длинных повторов", "Short tags for repeated text"), dict_v)
    toggle_row(set_card.body, tr("Пометка про словарь", "Dictionary hint"), tr("Одна нейтральная строка в начале файла", "One explanatory line at the top of the file"), hint_v)
    toggle_row(set_card.body, tr("Каркас Python", "Python skeleton"), tr("Заменяет тела функций на ...", "Replace function bodies with ..."), skeleton_v)
    toggle_row(set_card.body, tr("Исправление опечаток", "Typo & key-repeat repair"),
               tr("Перестановки, повторы и раскладка", "Transpositions, repeated keys, and layout"), typos_v)
    toggle_row(set_card.body, tr("Сжатие прозы", "Prose compression"),
               tr("Сокращает клише и реплики", "Shorten clichés and recurring dialogue"), prose_v)
    toggle_row(set_card.body, tr("Замена синонимов", "Synonym unification"),
               tr("Подбирает более короткие слова", "Use shorter words where context permits"), synonyms_v)
    toggle_row(set_card.body, tr("Сжатие с ИИ", "AI compression"),
               tr("Отправляет прозу на выбранный сервер", "Send eligible prose to the selected server"), ai_v)
    ai_fields = tk.Frame(set_card.body, bg=P.SURFACE)
    for label, variable in ((tr("Адрес сервера", "Server URL"), url_v), (tr("Модель", "Model"), model_v)):
        tk.Label(ai_fields, text=label, font=F(8), fg=P.MUTED, bg=P.SURFACE).pack(anchor="w")
        tk.Entry(ai_fields, textvariable=variable, font=F(9), bg=P.SURFACE2, fg=P.TEXT,
                 insertbackground=P.TEXT, relief="flat").pack(fill="x", pady=(0, px(5)), ipady=px(3))

    def show_ai_fields(*_):
        if ai_v.get():
            ai_fields.pack(fill="x", padx=px(14), pady=px(4), before=clip_row)
        else:
            ai_fields.pack_forget()

    clip_row = toggle_row(set_card.body, tr("Файл в буфер обмена", "Copy file to clipboard"),
                          tr("Готов к вставке Ctrl+V после сжатия", "Paste the file with Ctrl+V after compression"), clip_v)
    ai_v.trace_add("write", show_ai_fields)
    show_ai_fields()
    tk.Frame(set_card.body, bg=P.SURFACE, height=px(8)).pack()

    run_btn = Btn(run_box, tr("Сжать", "Compress"), lambda: start(), kind="primary", font=F(11, True), pady=11)
    run_btn.pack(fill="x")
    pbar = ttk.Progressbar(run_box, style="Accent.Horizontal.TProgressbar", maximum=100)
    pbar.pack(fill="x", pady=(px(10), px(4)))
    status = tk.Label(run_box, text=tr("Готов к работе", "Ready"), font=F(9), fg=P.MUTED, bg=P.BG, anchor="w")
    status.pack(fill="x")

    tabs = tk.Frame(right, bg=P.BG)
    tabs.pack(fill="x")
    tab_lbl: dict = {}

    def make_tab(key, text):
        box = tk.Frame(tabs, bg=P.BG)
        box.pack(side="left", padx=(0, px(18)))
        lb = tk.Label(box, text=text, font=F(10, True), bg=P.BG, cursor="hand2")
        lb.pack()
        ul = tk.Frame(box, height=px(2), bg=P.BG)
        ul.pack(fill="x", pady=(px(4), 0))
        lb.bind("<Button-1>", lambda e: show_view(key))
        tab_lbl[key] = (lb, ul)

    make_tab("result", tr("Результат", "Result"))
    make_tab("log", tr("Журнал", "Log"))
    chip = tk.Label(tabs, text=tr("Ожидание", "Waiting"), font=F(8, True), fg=P.MUTED, bg=P.SURFACE2, padx=px(10), pady=px(3))
    chip.pack(side="right")

    view_card = Card(right)
    view_card.pack(fill="both", expand=True, pady=(px(6), px(10)))
    view_card.body.configure(bg=P.PREVIEW)

    def make_text(parent):
        fr = tk.Frame(parent, bg=P.PREVIEW)
        sb = ttk.Scrollbar(fr, style="Slim.Vertical.TScrollbar", orient="vertical")
        tx = tk.Text(fr, bg=P.PREVIEW, fg=P.TEXT, insertbackground=P.TEXT, relief="flat", wrap="word",
                     font=(MONO, 9), padx=px(14), pady=px(12), highlightthickness=0, borderwidth=0,
                     selectbackground=P.ACCENT_D, yscrollcommand=sb.set, spacing1=1, spacing3=1)
        sb.config(command=tx.yview)
        sb.pack(side="right", fill="y")
        tx.pack(side="left", fill="both", expand=True)
        return fr, tx

    prev_fr, prev = make_text(view_card.body)
    log_fr, logt = make_text(view_card.body)
    prev.tag_config("tag", foreground=P.ACCENT)
    prev.tag_config("head", foreground=P.MUTED)
    prev.tag_config("note", foreground=P.WARN)
    logt.tag_config("INFO", foreground=P.TEXT)
    logt.tag_config("OK", foreground=P.ACCENT)
    logt.tag_config("WARN", foreground=P.WARN)
    logt.tag_config("ERR", foreground=P.ERR)
    prev.insert("1.0", tr("Здесь появится результат сжатия.\n\nВыберите файл или папку, режим — и нажмите «Сжать».", "The compressed text will appear here.\n\nChoose a file or folder and a mode, then click Compress."))
    prev.config(state="disabled")
    logt.config(state="disabled")

    def show_view(key):
        state["view"] = key
        prev_fr.pack_forget()
        log_fr.pack_forget()
        (prev_fr if key == "result" else log_fr).pack(fill="both", expand=True)
        for k, (lb, ul) in tab_lbl.items():
            lb.config(fg=P.ACCENT if k == key else P.MUTED)
            ul.config(bg=P.ACCENT if k == key else P.BG)

    show_view("result")

    stats = tk.Frame(right, bg=P.BG)
    stats.pack(fill="x")
    tiles = []
    for c, cap in enumerate((tr("ОРИГИНАЛ", "ORIGINAL"), tr("РЕЗУЛЬТАТ", "RESULT"), tr("ЭКОНОМИЯ", "SAVINGS"), tr("СЛОВАРЬ", "DICTIONARY"))):
        stats.columnconfigure(c, weight=1, uniform="tile")
        t = Tile(stats, cap)
        t.grid(row=0, column=c, sticky="ew", padx=(0 if c == 0 else px(8), 0))
        tiles.append(t)
    bar = tk.Canvas(right, height=px(6), bg=P.BG, highlightthickness=0)
    bar.pack(fill="x", pady=(px(10), px(10)))
    bar_ratio = {"v": None}

    def draw_bar(_e=None):
        bar.delete("all")
        w, h = bar.winfo_width(), bar.winfo_height()
        bar.create_rectangle(0, 0, w, h, fill=P.SURFACE2, outline="")
        if bar_ratio["v"] is not None:
            bar.create_rectangle(0, 0, max(px(3), w * min(1.0, bar_ratio["v"])), h, fill=P.ACCENT, outline="")

    bar.bind("<Configure>", draw_bar)

    acts = tk.Frame(right, bg=P.BG)
    acts.pack(fill="x")

    def copy_text():
        r = state["result"]
        if r and (r.text or not r.new_bytes):
            root.clipboard_clear()
            root.clipboard_append(r.text)
            set_status(tr("Текст скопирован в буфер обмена", "Text copied to clipboard"), P.ACCENT)

    def copy_file():
        r = state["result"]
        if r:
            ok = copy_file_to_clipboard(r.output_path, logger)
            message = (tr("Файл скопирован — вставляйте через Ctrl+V", "File copied. Press Ctrl+V to paste") if ok else
                       tr("Автокопирование файла недоступно", "Could not copy the file to the clipboard"))
            set_status(message, P.ACCENT if ok else P.WARN)

    def open_folder():
        r = state["result"]
        d = Path(r.output_path).parent if r else Path.cwd() / OUTPUT_DIRECTORY
        try:
            d.mkdir(parents=True, exist_ok=True)
            if platform.system() == "Windows":
                os.startfile(d)  # type: ignore[attr-defined]
            elif platform.system() == "Darwin":
                subprocess.Popen(["open", d])
            else:
                subprocess.Popen(["xdg-open", d])
        except Exception as e:  # noqa: BLE001
            messagebox.showerror(APP_NAME, str(e))

    def save_as():
        r = state["result"]
        if not r:
            return
        saved = Path(r.output_path)
        p = filedialog.asksaveasfilename(initialfile=saved.name, defaultextension=saved.suffix)
        if p:
            try:
                if r.streamed:
                    if saved.resolve() != Path(p).resolve():
                        with saved.open(encoding="utf-8", newline="") as source, \
                                output_writer(Path(p), r.source_paths) as destination:
                            copyfileobj(source, destination, 256 * 1024)
                else:
                    write_output(Path(p), r.text, r.source_paths)
                set_status(tr("Сохранено: {}", "Saved: {}").format(p), P.ACCENT)
            except (OSError, ValueError) as error:
                messagebox.showerror(APP_NAME, str(error))

    action_btns = []
    for txt, cmd in ((tr("Копировать текст", "Copy text"), copy_text), (tr("Файл в буфер", "Copy file"), copy_file),
                     (tr("Открыть папку", "Open folder"), open_folder), (tr("Сохранить как…", "Save as…"), save_as)):
        b = Btn(acts, txt, cmd)
        b.pack(side="left", padx=(0, px(6)))
        action_btns.append(b)
    for b in action_btns[:2] + action_btns[3:]:
        b.set_enabled(False)

    def set_status(text, color=P.MUTED):
        status.config(text=text, fg=color)

    def set_chip(text, fg, bg):
        chip.config(text=text, fg=fg, bg=bg)

    def append_log(level, msg):
        tag = "ERR" if level >= logging.ERROR else "WARN" if level >= logging.WARNING else \
            "OK" if msg.startswith("[+]") else "INFO"
        logt.config(state="normal")
        logt.insert("end", msg + "\n", tag)
        logt.see("end")
        logt.config(state="disabled")

    def show_result(r: Result):
        limit = 150_000
        prev.config(state="normal")
        prev.delete("1.0", "end")
        shown = r.text[:limit]
        if r.streamed and r.new_bytes and not r.text:
            with Path(r.output_path).open(encoding="utf-8") as source:
                shown = source.read(limit)
        prev.insert("1.0", shown)
        if r.streamed and r.new_bytes and not r.text:
            prev.insert("end", tr("\n\nПолный текст — в файле.", "\n\nSee the output file for the full text."), "note")
        elif len(r.text) > limit:
            note = tr("Показаны первые {} символов из {}. Полный текст — в файле.",
                      "Showing the first {} of {} characters. See the output file for the full text.")
            prev.insert("end", "\n\n" + note.format(count(limit), count(len(r.text))), "note")
        if r.dict_marker:
            rx = None
            in_header = False
            for ln_no, line in enumerate(shown.split("\n")[:4000], 1):
                if (r.streamed or ln_no == 1) and (match := _DICT.fullmatch(line)):
                    marker = re.escape(match[1])
                    if match[2] or not r.streamed:
                        rx = re.compile(marker + tag_pattern(int(match[2] or 0)))
                    else:
                        rx = re.compile("^" + marker + r"[0-9]{2}")
                    in_header = True
                elif r.streamed and line in {STREAM_TEXT, STREAM_V3}:
                    if not in_header:
                        rx = None
                    in_header = False
                if rx is not None:
                    for m in rx.finditer(line):
                        prev.tag_add("tag", f"{ln_no}.{m.start()}", f"{ln_no}.{m.end()}")
        prev.config(state="disabled")
        prev.yview_moveto(0)
        tiles[0].set(fmt_size(r.orig_bytes, russian), fmt_tokens(r.tok_before, r.exact_tokens, russian))
        tiles[1].set(fmt_size(r.new_bytes, russian), fmt_tokens(r.tok_after, r.exact_tokens, russian))
        tiles[2].set(fmt_change(r.saved_pct), tr("токены {}", "tokens {}").format(fmt_change(r.token_saved_pct)), True)
        tiles[3].set(str(r.dict_entries), tr("{} замен", "{} replacements").format(count(r.dict_uses)))
        bar_ratio["v"] = r.new_bytes / max(r.orig_bytes, 1)
        draw_bar()
        for b in action_btns:
            b.set_enabled(True)
        action_btns[0].set_enabled(bool(r.text) or not r.new_bytes)

    def finish_ui():
        state["busy_since"] = None
        run_btn.set_enabled(True, tr("Сжать", "Compress"))

    def poll():
        try:
            while True:
                kind, *a = q.get_nowait()
                if kind == "log":
                    append_log(a[0], a[1])
                elif kind == "progress":
                    pbar["value"] = a[0] * 100
                    set_status(a[1])
                elif kind == "done":
                    r = a[0]
                    state["result"] = r
                    show_result(r)
                    show_view("result")
                    finish_ui()
                    note = ""
                    if r.dict_fallback:
                        note = tr(" · словарь отключён (проверка не прошла)", " · dictionary disabled (verification failed)")
                    elapsed = tr("Готово за {:.1f} с", "Done in {:.1f} s").format(r.seconds)
                    set_status(f"{elapsed} · {os.path.basename(r.output_path)}{note}", P.ACCENT)
                    set_chip(tr("Готово", "Done"), P.ACCENT, P.ACCENT_D)
                    pbar["value"] = 100
                elif kind == "error":
                    finish_ui()
                    set_status(tr("Ошибка: ", "Error: ") + a[0], P.ERR)
                    set_chip(tr("Ошибка", "Error"), P.ERR, P.SURFACE2)
                    append_log(logging.ERROR, a[1])
                    show_view("log")
        except queue.Empty:
            pass
        if state["busy_since"] is not None:
            elapsed = time.monotonic() - state["busy_since"] - SPINNER_DELAY
            if elapsed >= 0:
                frame = SPINNER_FRAMES[int(elapsed / SPINNER_INTERVAL) % len(SPINNER_FRAMES)]
                text = f"{tr('В работе', 'Working')}  {frame}"
                if chip.cget("text") != text:
                    set_chip(text, P.WARN, P.SURFACE2)
        root.after(60, poll)

    def worker(src, opts, clip):
        try:
            res = run_job(src, opts, logger, lambda p, m: q.put(("progress", p, m)))
            if clip:
                copy_file_to_clipboard(res.output_path, logger)
            q.put(("done", res))
        except Exception as e:  # noqa: BLE001
            logger.error(f"[!] {e}")
            q.put(("error", str(e), traceback.format_exc()))

    def start():
        if state["busy_since"] is not None:
            return
        if state["inline"] is not None:
            src = Source(text=state["inline"], name="clipboard")
        else:
            p = path_v.get().strip()
            if not p:
                set_status(tr("Сначала выберите файл, папку или вставьте текст", "Choose a file or folder, or paste text first"), P.WARN)
                return
            fp = normalize_fs_path(p)
            if not fp.exists():
                set_status(tr("Путь не найден", "Path not found"), P.ERR)
                return
            src = Source(path=fp)
        opts = Options(mode=mode_v.get(), ctype=type_v.get(), use_dict=dict_v.get(), hint=hint_v.get(),
                       lang=lang or "en", tokenizer=tokenizer_v.get(), skeleton=skeleton_v.get(),
                       fix_typos=typos_v.get(), prose=prose_v.get(), synonyms=synonyms_v.get(), ai=ai_v.get(),
                       ai_url=(url_v.get().strip() or None) if ai_v.get() else None,
                       ai_model=(model_v.get().strip() or None) if ai_v.get() else None, ai_key=ai_key, ai_mode=ai_mode)
        state["busy_since"] = time.monotonic()
        run_btn.set_enabled(False, tr("Сжимаю…", "Compressing…"))
        set_chip(tr("В работе", "Working"), P.WARN, P.SURFACE2)
        pbar["value"] = 0
        logger.info("=" * 40)
        logger.info("%s %s", tr(">>> Старт:", ">>> Start:"), src.path or tr("буфер обмена", "clipboard"))
        threading.Thread(target=worker, args=(src, opts, clip_v.get()), daemon=True).start()

    if dnd:
        def on_drop(ev):
            items = root.tk.splitlist(ev.data)
            if items:
                set_path(items[0])
        root.drop_target_register(dnd)
        root.dnd_bind("<<Drop>>", on_drop)

    root.bind("<Control-Return>", lambda e: start())
    update_source_info()
    root.after(60, poll)
    root.mainloop()

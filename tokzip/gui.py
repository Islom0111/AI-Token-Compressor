from __future__ import annotations

import logging
import os
import platform
import queue
import re
import subprocess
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
from .logging_setup import UiLogHandler, setup_logging
from .pathguard import normalize_fs_path, output_writer, write_output
from .runner import run_job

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


def fmt_size(n: float) -> str:
    if n < 1024:
        return f"{int(n)} Б"
    if n < 1024 ** 2:
        return f"{n / 1024:.1f} КБ"
    return f"{n / 1024 ** 2:.2f} МБ"


def fmt_tokens(n: int, exact: bool) -> str:
    if n >= 10_000:
        return f"≈ {n / 1000:.0f} тыс. ток."
    return f"{'' if exact else '≈ '}{n:,} ток.".replace(",", " ")


def run_gui(initial: Optional[str] = None) -> None:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    from tkinter import font as tkfont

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
    tk.Label(tb, text="Сжатие контекста для нейросетей", font=F(9), fg=P.MUTED, bg=P.BG).pack(anchor="w")

    main = tk.Frame(root, bg=P.BG)
    main.pack(fill="both", expand=True, padx=px(18), pady=(0, px(16)))
    main.columnconfigure(0, minsize=px(370))
    main.columnconfigure(1, weight=1)
    main.rowconfigure(0, weight=1)
    left = tk.Frame(main, bg=P.BG)
    left.grid(row=0, column=0, sticky="nsew", padx=(0, px(14)))
    right = tk.Frame(main, bg=P.BG)
    right.grid(row=0, column=1, sticky="nsew")

    src_card = Card(left, "Источник")
    src_card.pack(fill="x")
    zone = tk.Canvas(src_card.body, height=px(76), bg=P.SURFACE, highlightthickness=0, cursor="hand2")
    zone.pack(fill="x", padx=px(14))
    zone_txt = {"t": "Перетащите файл или папку", "s": "или выберите кнопками ниже" if dnd else "выберите файл или папку кнопками ниже",
                "ok": False}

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
            set_zone("Текст из буфера обмена", f"{len(state['inline']):,} символов".replace(",", " "), True)
            return
        p = path_v.get().strip()
        if not p:
            set_zone("Перетащите файл или папку", "или выберите кнопками ниже" if dnd else
                     "выберите файл или папку кнопками ниже", False)
            return
        fp = normalize_fs_path(p)
        if fp.is_file():
            set_zone(fp.name, f"Файл · {fmt_size(fp.stat().st_size)}", True)
        elif fp.is_dir():
            set_zone(fp.name or str(fp), "Папка · все текстовые файлы внутри", True)
        else:
            set_zone("Путь не найден", p, False)

    def set_path(p):
        state["inline"] = None
        path_v.set(p)
        update_source_info()

    def pick_file():
        p = filedialog.askopenfilename(title="Выберите файл")
        if p:
            set_path(p)

    def pick_dir():
        p = filedialog.askdirectory(title="Выберите папку")
        if p:
            set_path(p)

    def from_clip():
        try:
            t = root.clipboard_get()
        except tk.TclError:
            messagebox.showinfo(APP_NAME, "В буфере обмена нет текста.")
            return
        state["inline"] = t
        path_v.set("")
        update_source_info()

    path_v.trace_add("write", lambda *a: (state.__setitem__("inline", None) if path_v.get() else None,
                                          update_source_info()))
    for txt, cmd in (("Файл…", pick_file), ("Папка…", pick_dir), ("Из буфера", from_clip)):
        Btn(brow, txt, cmd).pack(side="left", padx=(0, px(6)))
    zone.bind("<Button-1>", lambda e: pick_file())

    set_card = Card(left, "Сжатие")
    set_card.pack(fill="x", pady=(px(12), 0))
    Segmented(set_card.body, [(k, v.label) for k, v in MODES.items()], mode_v).pack(fill="x", padx=px(14))
    mode_desc = tk.Label(set_card.body, text=MODES[DEFAULT_MODE].desc, font=F(8), fg=P.MUTED, bg=P.SURFACE,
                         justify="left", anchor="w", wraplength=px(310))
    mode_desc.pack(fill="x", padx=px(14), pady=(px(6), px(8)))
    mode_v.trace_add("write", lambda *a: mode_desc.config(text=MODES[mode_v.get()].desc))
    tk.Label(set_card.body, text="ТИП СОДЕРЖИМОГО", font=F(8, True), fg=P.MUTED, bg=P.SURFACE
             ).pack(anchor="w", padx=px(14), pady=(px(2), px(5)))
    Segmented(set_card.body, [("auto", "Авто"), ("chat", "Чат"), ("code", "Код"), ("json", "JSON"),
                              ("text", "Текст")], type_v).pack(fill="x", padx=px(14), pady=(0, px(8)))
    tk.Frame(set_card.body, bg=P.BORDER, height=1).pack(fill="x", padx=px(14), pady=px(4))
    toggle_row(set_card.body, "Словарь повторов", "Короткие метки вместо длинных повторов", dict_v)
    toggle_row(set_card.body, "Пометка про словарь", "Одна нейтральная строка в начале файла", hint_v)
    toggle_row(set_card.body, "Файл в буфер обмена", "Готов к вставке Ctrl+V после сжатия", clip_v)
    tk.Frame(set_card.body, bg=P.SURFACE, height=px(8)).pack()

    run_box = tk.Frame(left, bg=P.BG)
    run_box.pack(fill="x", pady=(px(12), 0))
    run_btn = Btn(run_box, "Сжать", lambda: start(), kind="primary", font=F(11, True), pady=11)
    run_btn.pack(fill="x")
    pbar = ttk.Progressbar(run_box, style="Accent.Horizontal.TProgressbar", maximum=100)
    pbar.pack(fill="x", pady=(px(10), px(4)))
    status = tk.Label(run_box, text="Готов к работе", font=F(9), fg=P.MUTED, bg=P.BG, anchor="w")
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

    make_tab("result", "Результат")
    make_tab("log", "Журнал")
    chip = tk.Label(tabs, text="Ожидание", font=F(8, True), fg=P.MUTED, bg=P.SURFACE2, padx=px(10), pady=px(3))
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
    prev.insert("1.0", "Здесь появится результат сжатия.\n\nВыберите файл или папку, режим — и нажмите «Сжать».")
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
    for c, cap in enumerate(("ОРИГИНАЛ", "РЕЗУЛЬТАТ", "ЭКОНОМИЯ", "СЛОВАРЬ")):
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
            set_status("Текст скопирован в буфер обмена", P.ACCENT)

    def copy_file():
        r = state["result"]
        if r:
            ok = copy_file_to_clipboard(r.output_path, logger)
            set_status("Файл скопирован — вставляйте через Ctrl+V" if ok else "Автокопирование файла недоступно",
                       P.ACCENT if ok else P.WARN)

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
                set_status(f"Сохранено: {p}", P.ACCENT)
            except (OSError, ValueError) as error:
                messagebox.showerror(APP_NAME, str(error))

    action_btns = []
    for txt, cmd in (("Копировать текст", copy_text), ("Файл в буфер", copy_file),
                     ("Открыть папку", open_folder), ("Сохранить как…", save_as)):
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
            prev.insert("end", "\n\nПолный текст — в файле.", "note")
        elif len(r.text) > limit:
            prev.insert("end", f"\n\n… показаны первые {limit:,} символов из {len(r.text):,}. "
                               f"Полный текст — в файле.".replace(",", " "), "note")
        if r.dict_marker:
            rx = re.compile(re.escape(r.dict_marker) + r"[0-9a-z]+")
            for ln_no, line in enumerate(shown.split("\n")[:4000], 1):
                for m in rx.finditer(line):
                    prev.tag_add("tag", f"{ln_no}.{m.start()}", f"{ln_no}.{m.end()}")
        prev.config(state="disabled")
        prev.yview_moveto(0)
        tiles[0].set(fmt_size(r.orig_bytes), fmt_tokens(r.tok_before, r.exact_tokens))
        tiles[1].set(fmt_size(r.new_bytes), fmt_tokens(r.tok_after, r.exact_tokens))
        tiles[2].set(fmt_change(r.saved_pct), f"токены {fmt_change(r.token_saved_pct)}", True)
        tiles[3].set(str(r.dict_entries), f"{r.dict_uses:,} замен".replace(",", " "))
        bar_ratio["v"] = r.new_bytes / max(r.orig_bytes, 1)
        draw_bar()
        for b in action_btns:
            b.set_enabled(True)
        action_btns[0].set_enabled(bool(r.text) or not r.new_bytes)

    def finish_ui():
        state["busy_since"] = None
        run_btn.set_enabled(True, "Сжать")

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
                    note = " · словарь отключён (проверка не прошла)" if r.dict_fallback else ""
                    set_status(f"Готово за {r.seconds:.1f} с · {os.path.basename(r.output_path)}{note}", P.ACCENT)
                    set_chip("Готово", P.ACCENT, P.ACCENT_D)
                    pbar["value"] = 100
                elif kind == "error":
                    finish_ui()
                    set_status("Ошибка: " + a[0], P.ERR)
                    set_chip("Ошибка", P.ERR, P.SURFACE2)
                    append_log(logging.ERROR, a[1])
                    show_view("log")
        except queue.Empty:
            pass
        if state["busy_since"] is not None:
            elapsed = time.monotonic() - state["busy_since"] - SPINNER_DELAY
            if elapsed >= 0:
                frame = SPINNER_FRAMES[int(elapsed / SPINNER_INTERVAL) % len(SPINNER_FRAMES)]
                text = f"В работе  {frame}"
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
                set_status("Сначала выберите файл, папку или вставьте текст", P.WARN)
                return
            fp = normalize_fs_path(p)
            if not fp.exists():
                set_status("Путь не найден", P.ERR)
                return
            src = Source(path=fp)
        opts = Options(mode=mode_v.get(), ctype=type_v.get(), use_dict=dict_v.get(), hint=hint_v.get())
        state["busy_since"] = time.monotonic()
        run_btn.set_enabled(False, "Сжимаю…")
        set_chip("В работе", P.WARN, P.SURFACE2)
        pbar["value"] = 0
        logger.info("=" * 40)
        logger.info(f">>> Старт: {src.path or 'буфер обмена'}")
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

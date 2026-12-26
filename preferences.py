"""按用户保存界面偏好和命名字段。"""
import json
import os
from pathlib import Path
import re
import tempfile
import tkinter as tk
from tkinter import ttk, filedialog

from app_paths import desktop_directory
from ui_theme import FONT

LABELS = {"date": "开票日期", "buyer": "购买方", "amount": "价税合计", "invoice_no": "发票号码"}
DEFAULT = dict(fields=list(LABELS), sep="_", full=False, auto=True, preview=True, width=1280,
               height=820, maximized=False, output="", text_dir="", csv_dir="")
SETTINGS = Path(os.getenv("APPDATA") or Path.home()) / "InvoiceDocumentAssistant" / "settings.json"


def load(path):
    prefs = DEFAULT.copy()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return prefs
    if isinstance(data, dict):
        for key, value in DEFAULT.items():
            if type(data.get(key)) is type(value):
                prefs[key] = data[key]
    if prefs["sep"] not in ("_", "-", " ", ""):
        prefs["sep"] = "_"
    fields = prefs["fields"]
    if not fields or not all(isinstance(k, str) and k in LABELS for k in fields) or len(set(fields)) != len(fields):
        prefs["fields"] = list(LABELS)
    return prefs


def save(path, prefs):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
        json.dump(prefs, tmp, ensure_ascii=False, indent=2)
    os.replace(tmp.name, path)


def folder(prefs, key):
    path = prefs.get(key)
    return Path(path) if path and Path(path).is_dir() else desktop_directory()


def make_name(prefs, sanitize, buyer, amount, date="", invoice_no=""):
    values = dict(buyer=buyer, amount=amount, date=date,
                  invoice_no=invoice_no if prefs["full"] else invoice_no[-8:])
    stem = prefs["sep"].join(sanitize(values[k]) for k in prefs["fields"] if values[k])[:180].rstrip(". ")
    if not stem:
        raise ValueError("请补齐命名所需字段，或调整命名规则")
    if re.match(r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(\.|$)", stem, re.I):
        stem = "_" + stem
    return stem + ".pdf"


def settings_dialog(app):
    p = app.prefs.copy()
    converter = app.tool_pages.get("converter")
    if converter and converter.window.winfo_exists() and converter.output.get().strip():
        p["output"] = converter.output.get().strip()
    win = tk.Toplevel(app.root)
    win.title("设置与命名规则")
    win.transient(app.root)
    win.resizable(False, False)
    win.grab_set()
    body = ttk.Frame(win, padding=(22, 16))
    body.pack()
    ttk.Label(body, text="命名规则", style="PageTitle.TLabel").pack(anchor="w")
    ttk.Label(body, text="按从左到右的顺序组合字段，空白项自动省略。", style="Muted.TLabel").pack(anchor="w", pady=(4, 12))
    row = ttk.Frame(body)
    row.pack(fill="x")
    order = [tk.StringVar(win, LABELS[k]) for k in p["fields"]]
    order.extend(tk.StringVar(win, "省略") for _ in range(4-len(order)))
    for var in order:
        ttk.Combobox(row, textvariable=var, state="readonly", values=[*LABELS.values(), "省略"],
                     width=10).pack(side="left", padx=(0, 8))
    options = ttk.Frame(body)
    options.pack(fill="x", pady=10)
    ttk.Label(options, text="分隔符").pack(side="left")
    separators = {"下划线  _": "_", "短横线  -": "-", "空格": " ", "直接连接": ""}
    sep = tk.StringVar(win, next(k for k,v in separators.items() if v == p["sep"]))
    ttk.Combobox(options, textvariable=sep, state="readonly", values=list(separators),
                 width=12).pack(side="left", padx=10)
    full = tk.BooleanVar(win, p["full"])
    ttk.Checkbutton(options, text="使用完整票号（默认末 8 位）", variable=full).pack(side="left", padx=8)
    sample = ttk.Label(body, style="Badge.TLabel", wraplength=490)
    sample.pack(fill="x")
    chosen = app.tree.selection()
    example = dict(date="20261226", buyer="示例商贸有限公司", amount="128.50", invoice_no="12345678901234567890")
    actual = app.items[int(chosen[0])] if chosen else {}
    if not actual.get("buyer") or not actual.get("amount"):
        actual = None
    def refresh(*args):
        p["fields"] = [next(k for k,v in LABELS.items() if v == var.get()) for var in order if var.get() != "省略"]
        p.update(sep=separators[sep.get()], full=full.get())
        valid = bool(p["fields"]) and len(set(p["fields"])) == len(p["fields"])
        submit.configure(state="normal" if valid else "disabled")
        text = "请选择至少一个字段，每个字段限用一次"
        if valid:
            src = actual or example
            try:
                text = ("选中发票    " if actual else "示例    ") + app.filename(**{k:src[k] for k in LABELS}, prefs=p)
            except ValueError as exc:
                text = str(exc)
        sample.config(text=text)
    ttk.Label(body, text="使用偏好", font=(FONT, 12, "bold")).pack(anchor="w", pady=(16, 4))
    auto = tk.BooleanVar(win, p["auto"])
    preview = tk.BooleanVar(win, p["preview"])
    ttk.Checkbutton(body, text="导入后自动识别新增发票和照片", variable=auto).pack(anchor="w")
    ttk.Checkbutton(body, text="选中发票时显示原件预览", variable=preview).pack(anchor="w")
    ttk.Label(body, text="格式转换保存位置", style="Muted.TLabel").pack(anchor="w", pady=(8, 4))
    line = ttk.Frame(body)
    line.pack(fill="x")
    out = tk.StringVar(win, p["output"] or str(desktop_directory()))
    def browse():
        path = filedialog.askdirectory(parent=win, initialdir=out.get())
        if path:
            out.set(path)
    ttk.Button(line, text="选择", command=browse, style="Compact.TButton").pack(side="right")
    ttk.Entry(line, textvariable=out, state="readonly").pack(side="left", fill="x", expand=True, padx=(0, 8))
    ttk.Label(body, text="窗口大小、文字和记录导出目录会自动记住。", style="Small.TLabel").pack(anchor="w", pady=8)
    actions = ttk.Frame(body)
    actions.pack(fill="x", pady=(8, 0))
    def reset():
        for var, label in zip(order, LABELS.values()):
            var.set(label)
        sep.set(next(iter(separators)))
        full.set(False)
        auto.set(True)
        preview.set(True)
        out.set(str(desktop_directory()))
    def commit():
        p.update(auto=auto.get(), preview=preview.get(), output=out.get())
        app.prefs.update(p)
        converter = app.tool_pages.get("converter")
        if converter and converter.window.winfo_exists():
            converter.output.set(out.get())
        app.preview_enabled.set(preview.get())
        app.save_preferences()
        app._show_selection()
        win.destroy()
    ttk.Button(actions, text="恢复默认", command=reset).pack(side="left")
    submit = ttk.Button(actions, text="保存设置", style="Primary.TButton", command=commit)
    submit.pack(side="right")
    ttk.Button(actions, text="取消", command=win.destroy).pack(side="right", padx=8)
    for var in [*order, full, sep]:
        var.trace_add("write", refresh)
    refresh()
    win.update_idletasks()
    win.geometry("+%d+%d" % (max(0, app.root.winfo_rootx()+(app.root.winfo_width()-win.winfo_width())//2),
                             max(0, app.root.winfo_rooty()+(app.root.winfo_height()-win.winfo_height())//2)))
    win.bind("<Escape>", lambda e:win.destroy())

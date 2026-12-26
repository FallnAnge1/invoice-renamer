#!/usr/bin/env python3
"""发票识别与重命名 - Windows 图形界面

双击表格单元格可手动修正识别结果。
"""

from __future__ import annotations

import datetime
from collections import Counter
import preferences
from pdf_panel import PDFPanel
from tkinterdnd2 import TkinterDnD, DND_FILES, COPY, REFUSE_DROP
import csv
import logging
import os
import queue
import re
import shutil
import sys
import threading
import tempfile
import tkinter as tk
import zipfile
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from ocr_engine import prepare_ocr
from ui_theme import apply_theme, FONT
from app_version import VERSION
from app_branding import apply_branding, set_windows_app_id
from invoice_validation import validate_invoice, update_validation
from rename_preview import build_rename_plan, RenamePreviewDialog, file_signature, path_key, rename_no_replace

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger(__name__)

MAX_TEXT_PAGES = 20
MAX_OCR_PAGES = 10
MAX_FILENAME_LENGTH = 180


# ======================================================================
# PDF 文本提取与发票信息识别
# ======================================================================

def extract_text_from_pdf(pdf_path: str) -> str:
    """用 pdfplumber 提取 PDF 文本，按页拼接返回。"""
    import pdfplumber

    full_text = []
    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages[:MAX_TEXT_PAGES]:
            text = page.extract_text()
            if text:
                full_text.append(text)
    return "\n".join(full_text)


def extract_text_via_ocr(pdf_path: str) -> str:
    """将扫描 PDF 渲染为图片后，通过内置或系统 Tesseract 识别。"""
    import pypdfium2 as pdfium
    import pytesseract

    ocr_config = prepare_ocr()

    full_text = []
    document = pdfium.PdfDocument(pdf_path)
    try:
        for page_index in range(min(len(document), MAX_OCR_PAGES)):
            page = document[page_index]
            bitmap = page.render(scale=2.5)
            image = bitmap.to_pil()
            try:
                full_text.append(pytesseract.image_to_string(
                    image, lang="chi_sim+eng", config=ocr_config,
                ))
            finally:
                image.close()
                bitmap.close()
                page.close()
    finally:
        document.close()
    return "\n".join(full_text)


def find_buyer_name(text: str) -> str | None:
    """从发票文本中提取购买方名称。"""
    patterns = [
        r"购买方名称[：:]\s*(.+?)(?:\n|$)",
        r"购\s+名称[：:]\s*(.+?)\s+销",
        r"买\s+名称[：:]\s*(\S+?)\s+售",
        r"纳税人名称[：:]\s*([^\n]{4,40})",
        r"购.{0,50}?名称[：:]\s*([^\n]{2,40})",
    ]

    for pattern in patterns:
        match = re.search(pattern, text, re.DOTALL)
        if match:
            name = match.group(1).strip()
            if name and len(name) >= 2 and not any(
                keyword in name
                for keyword in ["地址", "电话", "开户", "账号", "密码", "填写", "售", "销"]
            ):
                return name
    return None


def find_amount(text: str) -> str | None:
    """从发票文本中提取价税合计金额。"""
    patterns = [
        r"价税合计.*?[¥￥]\s*([-+]?[0-9A-Za-z][0-9A-Za-z,.]*)",
        r"小写.*?[¥￥]\s*([-+]?[0-9A-Za-z][0-9A-Za-z,.]*)",
        r"合计.*?[¥￥]\s*([-+]?[0-9A-Za-z][0-9A-Za-z,.]*)",
        r"[¥￥]\s*([-+]?[0-9A-Za-z][0-9A-Za-z,.]*)",
    ]

    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            raw = match.group(1)
            values, errors, _ = validate_invoice({"buyer": "校验", "amount": raw})
            return raw if "amount" in errors else values["amount"]
    return None


def find_invoice_date(text: str) -> str | None:
    """提取开票日期，统一返回 YYYYMMDD，便于按日期排序。"""
    patterns = [
        r"开票日期[：:]?\s*(\d{4})\s*[年./-]\s*(\d{1,2})\s*[月./-]\s*(\d{1,2})(?![0-9A-Za-z])",
        r"开票日期[：:]?\s*(\d{4})(\d{2})(\d{2})(?![0-9A-Za-z])",
    ]
    for pattern in patterns:
        match = re.search(pattern, text)
        if not match:
            continue
        try:
            date = datetime.date(*(int(value) for value in match.groups()))
            return date.strftime("%Y%m%d")
        except ValueError:
            continue
    return None


def find_invoice_number(text: str) -> str | None:
    """提取发票号码；仅保留数字，避免误把校验码写入文件名。"""
    patterns = [
        r"发票号码[：:]?[ \t]*([^\r\n]+)",
        r"发票号[：:]?[ \t]*([^\r\n]+)",
    ]
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            raw = re.split(r"\s+(?=[\u4e00-\u9fff])", match.group(1).strip(), maxsplit=1)[0]
            number = re.sub(r"\s+", "", raw)
            if re.fullmatch(r"[0-9]{8,20}", number):
                return number
    return None


def sanitize_filename(name: str) -> str:
    """清理文件名中的非法字符。"""
    illegal_chars = r'[<>:"/\\|?*]'
    name = re.sub(illegal_chars, "", name)
    name = re.sub(r"\s+", "", name).strip(". ")
    return name or "未命名"


def build_filename(buyer: str, amount: str, invoice_date: str = "", invoice_no: str = "") -> str:
    """生成便于检索且在 Windows 中可用的发票文件名。"""
    parts = []
    if invoice_date:
        parts.append(sanitize_filename(invoice_date))
    parts.extend([sanitize_filename(buyer), sanitize_filename(amount)])
    if invoice_no:
        parts.append(sanitize_filename(invoice_no)[-8:])

    stem = "_".join(parts)
    # 给扩展名和 Windows 完整路径留出余量，避免过长导致重命名失败。
    return f"{stem[:MAX_FILENAME_LENGTH]}.pdf"


def make_unique_path(original_path: str, filename: str) -> str:
    """生成不冲突的目标路径；原文件名相同时不额外加序号。"""
    source = Path(original_path)
    candidate = source.with_name(filename)
    if candidate == source or not candidate.exists():
        return str(candidate)

    for counter in range(2, 10_000):
        candidate = source.with_name(f"{Path(filename).stem}_{counter}.pdf")
        if not candidate.exists():
            return str(candidate)
    raise RuntimeError("同名文件过多，无法生成可用文件名")


def _safe_archive_path(dest_dir: str, member_name: str) -> Path:
    """防止压缩包内的 ../ 路径覆盖目标目录之外的文件。"""
    root = Path(dest_dir).resolve()
    member = Path(member_name)
    if member.is_absolute() or ".." in member.parts:
        raise ValueError(f"压缩包含不安全路径: {member_name}")
    target = (root / member).resolve()
    if os.path.commonpath([str(root), str(target)]) != str(root):
        raise ValueError(f"压缩包含不安全路径: {member_name}")
    return target


class InvoiceApp:
    def __init__(self, root: tk.Tk, settings_path=None):
        self.root = root
        self.root.title(f"发票与文档助手 {VERSION}")
        self.settings_path = settings_path
        self.prefs = preferences.load(settings_path) if settings_path else dict(preferences.DEFAULT, auto=False)
        self.preview_enabled = tk.BooleanVar(root, self.prefs["preview"])
        self.auto_queue = []
        self.duplicates = set()
        width = min(max(1020, self.prefs["width"]), root.winfo_screenwidth()-40)
        height = min(max(650, self.prefs["height"]), root.winfo_screenheight()-100)
        self.root.geometry(f"{width}x{height}")
        if self.prefs["maximized"] and sys.platform == "win32":
            root.state("zoomed")
        self.root.minsize(1020, 650)
        apply_theme(root)
        apply_branding(root)

        # 数据存储：每项为 {path, filename, buyer, date, amount, invoice_no, status}
        self.items: list[dict] = []
        self.rename_history: list[dict] = []
        self.processing = False
        self._editor = None
        self._after_id = None
        self.tool_pages = {}
        self.current_page = "invoice"
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.ui_events: queue.Queue = queue.Queue()

        self._build_toolbar()
        self.dnd_ready = False
        try:
            TkinterDnD.require(root)
            self.workspace.drop_target_register(DND_FILES)
            self.workspace.dnd_bind("<<Drop>>", self.drop_files)
            self.dnd_ready = True
        except (RuntimeError, tk.TclError):
            logger.exception("拖放组件加载异常")
        self._build_table()
        self._build_statusbar()
        if not self.dnd_ready:
            self.status_label.configure(text="拖放组件加载异常，请用上方按钮导入")
        self._refresh_table()
        self._update_navigation()
        self._after_id = self.root.after(50, self._drain_ui_events)

    # ------------------------------------------------------------------
    # UI 构建
    # ------------------------------------------------------------------

    def _build_toolbar(self):
        header = ttk.Frame(self.root, style="Nav.TFrame", padding=(24, 11))
        header.pack(fill=tk.X)
        ttk.Label(header, image=self.root._brand_images[2], style="Brand.TLabel").pack(side=tk.LEFT)
        ttk.Label(header, text="发票与文档助手", style="Brand.TLabel").pack(side=tk.LEFT, padx=(10, 40))
        self.invoice_button = ttk.Button(header, text="发票重命名", command=lambda: self.show_page("invoice"))
        self.convert_button = ttk.Button(header, text="格式转换", command=self.open_converter)
        self.image_ocr_button = ttk.Button(header, text="图片识字", command=self.open_image_ocr)
        for button in (self.invoice_button, self.convert_button, self.image_ocr_button):
            button.pack(side=tk.LEFT, padx=3)
        self.settings_button = ttk.Button(header, text="⚙  设置", style="Nav.TButton", command=self.settings)
        self.settings_button.pack(side=tk.RIGHT, padx=(10,0))
        ttk.Label(header, text=f"本机处理    ·    v{VERSION}", style="Local.TLabel").pack(side=tk.RIGHT)
        self.workspace = ttk.Frame(self.root)
        self.workspace.pack(fill=tk.BOTH, expand=True)
        self.invoice_page = ttk.Frame(self.workspace)
        self.invoice_page.pack(fill=tk.BOTH, expand=True)
        title = ttk.Frame(self.invoice_page, padding=(24, 18, 24, 14))
        title.pack(fill=tk.X)
        ttk.Label(title, text="发票重命名", style="PageTitle.TLabel").pack(side=tk.LEFT)
        self.guide = ttk.Label(title, style="Muted.TLabel")
        self.guide.pack(side=tk.LEFT, padx=18)
        self.rule_button = ttk.Button(title, text="命名规则", command=self.settings, style="Compact.TButton")
        self.rule_button.pack(side=tk.RIGHT, padx=(8,0))
        self.undo_button = ttk.Button(title, text="撤销上次命名", command=self.undo_last_rename, style="Compact.TButton")
        self.undo_button.pack(side=tk.RIGHT)
        self.export_button = ttk.Button(title, text="导出当前列表", command=self.export_results, style="Compact.TButton")
        self.export_button.pack(side=tk.RIGHT, padx=8)

        toolbar = ttk.Frame(self.invoice_page, style="Panel.TFrame", padding=(14, 10))
        toolbar.pack(fill=tk.X, padx=24)
        self.add_files_button = ttk.Button(toolbar, text="＋ 添加 PDF", command=self.add_files)
        self.add_folder_button = ttk.Button(toolbar, text="导入文件夹", command=self.add_folder)
        self.add_archive_button = ttk.Button(toolbar, text="导入压缩包", command=self.add_archive)
        for button in (self.add_files_button, self.add_folder_button, self.add_archive_button):
            button.pack(side=tk.LEFT, padx=(0, 8))
        self.preview_check = ttk.Checkbutton(toolbar, text="原件预览", variable=self.preview_enabled,
                                             command=self.toggle_preview, style="Card.TCheckbutton")
        self.preview_check.pack(side=tk.LEFT, padx=8)
        self.rename_button = ttk.Button(toolbar, text="预览重命名", command=self.start_rename)
        self.rename_button.pack(side=tk.RIGHT)
        self.preview_button = ttk.Button(toolbar, command=self.start_preview)
        self.preview_button.pack(side=tk.RIGHT, padx=8)

        self.filter_key = None
        self.filters = {}
        stats = ttk.Frame(self.invoice_page, style="Card.TFrame", padding=(12, 9))
        stats.pack(fill=tk.X, padx=24, pady=(16, 0))
        for key, label in ((None, "全部"), ("待处理", "待识别"), ("成功", "可命名"),
                           ("失败", "需复核"), ("已重命名", "已完成"), ("重复", "重复票号")):
            button = ttk.Button(stats, command=lambda k=key: self._filter(k))
            button.pack(side=tk.LEFT, padx=(0, 4))
            self.filters[key] = (button, label)
        self.clear_button = ttk.Button(stats, text="清空全部", command=self.clear_list, style="Link.TButton")
        self.clear_button.pack(side=tk.RIGHT, padx=8)
        self.remove_button = ttk.Button(stats, text="移除所选", command=self.remove_selected, style="Link.TButton")
        self.remove_button.pack(side=tk.RIGHT, padx=8)

    def settings(self):
        if self.processing:
            return
        if self._editor is not None:
            self._editor.event_generate("<FocusOut>")
        preferences.settings_dialog(self)

    def toggle_preview(self):
        self.prefs["preview"] = self.preview_enabled.get()
        self._show_selection()

    def save_preferences(self):
        if not self.settings_path:
            return
        self.prefs["maximized"] = self.root.state() == "zoomed"
        if self.root.state() == "normal":
            self.prefs.update(width=self.root.winfo_width(), height=self.root.winfo_height())
        converter = self.tool_pages.get("converter")
        if converter and converter.window.winfo_exists() and converter.output.get().strip():
            self.prefs["output"] = converter.output.get().strip()
        ocr = self.tool_pages.get("ocr")
        if ocr and ocr.window.winfo_exists():
            self.prefs["text_dir"] = str(ocr.save_folder)
        try:
            preferences.save(self.settings_path, self.prefs)
        except OSError as exc:
            messagebox.showwarning("保存设置", str(exc), parent=self.root)

    def filename(self, buyer, amount, date="", invoice_no="", prefs=None):
        return preferences.make_name(prefs or self.prefs, sanitize_filename, buyer, amount, date, invoice_no)

    def drop_files(self, event):
        if self.processing or self.root.grab_current() is not None or self._editor is not None:
            return REFUSE_DROP
        paths = self.root.tk.splitlist(event.data)
        key = self.current_page
        if not paths:
            return REFUSE_DROP
        self._start_worker(lambda: self._collect_drop(paths, key))
        return COPY

    def _collect_drop(self, paths, key):
        files, archives = [], []
        try:
            for raw in paths:
                path = Path(raw)
                if path.is_dir():
                    files.extend(str(p) for p in sorted(path.rglob("*")) if p.is_file())
                elif key == "invoice" and path.suffix.lower() in (".zip", ".rar", ".7z"):
                    archives.append(str(path))
                elif path.is_file():
                    files.append(str(path))
            if key == "invoice":
                added = sum(self._insert_item(p) for p in files)
                self._post_ui(self._refresh_table)
                self._set_status(f"拖入新增 {added} 份 PDF，支持文件夹和 ZIP / RAR / 7Z 压缩包。")
            else:
                self._post_ui(self._accept_drop, key, files)
        except OSError as exc:
            self._set_status(f"导入提示：{exc}")
        finally:
            if archives:
                self._run_archives(archives)
            else:
                self._finish_worker()

    def _accept_drop(self, key, files):
        page = self.tool_pages[key]
        if key == "ocr":
            page.add_photos(files)
        else:
            page.add_paths(files)

    def run_auto(self):
        if self.processing:
            return
        jobs, self.auto_queue = self.auto_queue, []
        if not jobs or not self.prefs["auto"]:
            return
        if jobs[0][0] == "invoice":
            active = {id(item) for item in self.items}
            pending = [item for _,item in jobs if item["status"] == "待处理" and id(item) in active]
            if pending:
                self.show_page("invoice")
                self._start_worker(lambda:self._run_preview(pending))
        else:
            page = self.tool_pages.get("ocr")
            if page and page.window.winfo_exists():
                page.run_indices([index for _,index in jobs])

    def _reset_filter(self):
        self._filter(None)

    def _filter(self, key):
        if self.processing:
            return
        if self._editor is not None:
            self._editor.event_generate("<FocusOut>")
        self.filter_key = key
        self._refresh_table()
        self.tree.yview_moveto(0)

    def _visible_items(self):
        return [(i, item) for i, item in enumerate(self.items)
                if self.filter_key is None or item["status"] == self.filter_key
                or (self.filter_key == "重复" and i in self.duplicates)]

    def open_image_ocr(self):
        return self.show_page("ocr")

    def open_converter(self):
        return self.show_page("converter")

    def _update_navigation(self):
        for key, button in (("invoice", self.invoice_button), ("converter", self.convert_button),
                            ("ocr", self.image_ocr_button)):
            button.config(style="Selected.TButton" if key == self.current_page else "Nav.TButton",
                          state=tk.DISABLED if self.processing else tk.NORMAL)

    def show_page(self, key):
        if self.processing:
            return
        if key not in {"invoice", "converter", "ocr"}:
            raise ValueError("Unknown page")
        if self._editor is not None:
            self._editor.event_generate("<FocusOut>")
        if key != "invoice":
            page = self.tool_pages.get(key)
            if page is None or not page.window.winfo_exists():
                if key == "converter":
                    from converter_dialog import ConverterDialog
                    page = ConverterDialog(self)
                else:
                    from image_ocr_dialog import ImageOCRDialog
                    page = ImageOCRDialog(self)
                self.tool_pages[key] = page
        if self.current_page == "ocr" and "ocr" in self.tool_pages:
            self.tool_pages["ocr"].store_current()
        for child in self.workspace.winfo_children():
            child.pack_forget()
        target = self.invoice_page if key == "invoice" else self.tool_pages[key].window
        target.pack(fill=tk.BOTH, expand=True)
        self.current_page = key
        self._update_navigation()
        if key == "invoice":
            self._show_selection()
        return self.tool_pages.get(key)

    def _build_table(self):
        frame = ttk.Frame(self.invoice_page, padding=(24, 0, 24, 0))
        self.table_frame = frame
        frame.pack(fill=tk.BOTH, expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(1, weight=1)
        columns = ("filename", "buyer", "date", "amount", "invoice_no", "status")
        self.tree = ttk.Treeview(frame, columns=columns, show="headings", selectmode="extended")
        for name, title, width, minimum in (
            ("filename", "当前文件名", 255, 160), ("buyer", "购买方名称", 235, 150),
            ("date", "开票日期", 105, 90), ("amount", "价税合计", 100, 85),
            ("invoice_no", "发票号码", 185, 170), ("status", "处理状态", 115, 95),
        ):
            self.tree.heading(name, text=title)
            self.tree.column(name, width=width, minwidth=minimum, anchor=tk.W if name in ("filename", "buyer") else tk.CENTER)
        scrollbar = ttk.Scrollbar(frame, orient=tk.VERTICAL, style="Slim.Vertical.TScrollbar", command=self.tree.yview)
        horizontal = ttk.Scrollbar(frame, orient=tk.HORIZONTAL, style="Slim.Horizontal.TScrollbar", command=self.tree.xview)
        self.tree.configure(yscrollcommand=scrollbar.set, xscrollcommand=horizontal.set)
        self.tree.grid(row=1, column=0, sticky="nsew")
        scrollbar.grid(row=1, column=1, sticky="ns")
        horizontal.grid(row=2, column=0, sticky="ew")
        self.empty_label = ttk.Frame(self.tree, style="Card.TFrame")
        ttk.Label(self.empty_label, image=self.root.brand_logo, style="Card.TLabel").pack()
        self.empty_title = ttk.Label(self.empty_label, style="Heading.TLabel")
        self.empty_title.pack(pady=(8, 4))
        self.empty_hint = ttk.Label(self.empty_label, style="CardMuted.TLabel")
        self.empty_hint.pack()
        self.empty_action = ttk.Button(self.empty_label, style="Compact.Primary.TButton")
        self.empty_action.pack(pady=(14, 0))
        self.pdf_panel = PDFPanel(self, frame)
        frame.bind("<Configure>", self.pdf_panel.resize)
        self.tree.bind("<Double-1>", self._on_double_click)
        self.tree.bind("<<TreeviewSelect>>", self._show_selection)
        self.tree.bind("<Delete>", lambda _event: self.remove_selected())
        self.tree.bind("<Button-2>" if sys.platform == "darwin" else "<Button-3>", self._on_right_click)

    def _build_statusbar(self):
        bottom = ttk.Frame(self.invoice_page, padding=(24, 10, 24, 14))
        bottom.pack(side=tk.BOTTOM, fill=tk.X)
        self.progress = ttk.Progressbar(bottom, mode="determinate")
        self.progress.pack(fill=tk.X, pady=(0, 8))
        status_row = ttk.Frame(bottom)
        status_row.pack(fill=tk.X)
        ttk.Label(status_row, image=self.root.brand_small).pack(side=tk.LEFT, padx=(0, 8))
        self.status_label = ttk.Label(status_row, text="支持 PDF、文件夹及 ZIP / RAR / 7Z 压缩包", style="Muted.TLabel", wraplength=900)
        self.status_label.pack(side=tk.LEFT)
        detail = ttk.Frame(self.invoice_page, style="Card.TFrame", padding=(18, 12))
        self.detail_panel = detail
        fields = ttk.Frame(detail, style="Card.TFrame")
        fields.pack(fill="x", pady=(0, 5))
        self.field_links = {}
        for i,key in enumerate(("buyer","amount","date","invoice_no")):
            fields.columnconfigure(i, weight=(30,19,20,31)[i], uniform="fields")
            button = ttk.Button(fields, style="Field.TButton", command=lambda k=key:self.edit_field(k))
            button.grid(row=0, column=i, sticky="ew", padx=(0,4))
            self.field_links[key] = button
        self.compact = False
        self.detail_label = ttk.Label(detail, text="选中发票查看目标文件名和路径，双击表格中的识别字段即可校对。",
                                      style="CardMuted.TLabel", wraplength=880, justify=tk.LEFT)
        self.detail_label.pack(anchor=tk.W)
        detail.bind("<Configure>", lambda event: self.detail_label.config(wraplength=max(300, event.width - 36)))
        self.table_frame.pack_forget()
        self.table_frame.pack(fill=tk.BOTH, expand=True)

    def close(self):
        if self.processing:
            messagebox.showinfo("任务进行中", "请等待当前任务结束后关闭，避免中断文件处理。", parent=self.root)
            return
        ocr = self.tool_pages.get("ocr")
        if ocr is not None and ocr.window.winfo_exists() and not ocr.confirm_discard(range(len(ocr.records))):
            self.show_page("ocr")
            return
        self.save_preferences()
        if self._after_id:
            self.root.after_cancel(self._after_id)
        self.root.destroy()

    def _sync_actions(self):
        self._update_navigation()
        ready = not self.processing
        visible = self._visible_items()
        has_files = bool(visible)
        pending = sum(it["status"] == "待处理" for _, it in visible)
        failed = sum(it["status"] == "失败" for _, it in visible)
        valid = sum(it["status"] == "成功" for _, it in visible)
        self.preview_button.config(text=f"开始识别  {pending}" if pending else
                                   (f"重新识别  {failed}" if failed else "开始识别"))
        self.rename_button.config(text=f"预览重命名  {valid}" if valid else "预览重命名")
        self.guide.config(text="拖入文件即可开始整理" if not self.items else
                          "点击「全部」查看其他发票" if not visible else
                          "识别待处理文件，已有结果保留" if pending else
                          "双击字段校对，确认预览后执行" if valid else
                          "双击字段修正，或重新识别" if failed else "本页发票已完成命名")
        primary = self.add_files_button if not visible else self.preview_button if pending or (failed and not valid) else self.rename_button
        for button in (self.add_files_button, self.preview_button, self.rename_button):
            button.config(style="Primary.TButton" if button == primary else "TButton")
        for button, _ in self.filters.values():
            button.config(state=tk.NORMAL if ready else tk.DISABLED)
        self.remove_button.config(state=tk.NORMAL if ready and self.tree.selection() else tk.DISABLED)
        self.empty_action.config(state=tk.NORMAL if ready else tk.DISABLED)
        states = {
            self.settings_button: ready,
            self.rule_button: ready,
            self.preview_check: ready,
            self.preview_button: ready and (pending or failed),
            self.rename_button: ready and has_files,
            self.export_button: ready and has_files,
            self.clear_button: ready and bool(self.items),
            self.undo_button: ready and bool(self.rename_history),
        }
        for button, enabled in states.items():
            button.config(state=tk.NORMAL if enabled else tk.DISABLED)

    def _show_selection(self, _event=None):
        selected = self.tree.selection()
        self.remove_button.config(state=tk.NORMAL if selected and not self.processing else tk.DISABLED)
        preview = bool(selected and self.preview_enabled.get() and int(selected[0]) < len(self.items)
                       and not self.processing)
        if preview != self.compact:
            self.compact = preview
            self.tree.configure(displaycolumns=("filename", "buyer", "amount", "status") if preview else "#all")
            for col, width, minimum in (("filename", 255, 110), ("buyer", 235, 110), ("amount",100,80), ("status",115,102)):
                self.tree.column(col, width=minimum if preview else width, minwidth=minimum)
            self.tree.xview_moveto(0)
        self.pdf_panel.show(self.items[int(selected[0])]["path"] if preview else None)
        if not selected:
            self.detail_panel.pack_forget()
            self.detail_label.config(text="选中发票查看目标文件名和路径，双击表格中的识别字段即可校对。")
            return
        index = int(selected[0])
        if index >= len(self.items):
            return
        if not self.detail_panel.winfo_manager():
            self.detail_panel.pack(side=tk.BOTTOM, fill=tk.X, padx=24, pady=(10, 0), before=self.table_frame)
        item = self.items[index]
        values, errors, warnings = validate_invoice(item)
        for key,button in self.field_links.items():
            value = item[key] or "点击填写"
            button.configure(text=f"{preferences.LABELS[key]}   {value}", state="disabled" if self.processing else "normal",
                             style="Error.Field.TButton" if key in errors and item["status"] != "待处理" else "Field.TButton")
        try:
            name = self.filename(**values) if not errors else "先校对发票字段"
        except ValueError as exc:
            name = str(exc)
        text = f"目标文件名：{name}\n当前位置：{item['path']}"
        messages = list(errors.values()) if item["status"] != "待处理" else []
        if item.get("error") and item["error"] not in "；".join(messages):
            messages.insert(0, item["error"])
        if messages:
            text += "\n需处理：" + "；".join(messages)
        elif warnings and item["status"] != "待处理":
            text += "\n命名提醒：" + "；".join(warnings.values())
        if index in self.duplicates:
            text = "重复票号，请核对原件    |    " + text
        self.detail_label.config(text=text)

    # ------------------------------------------------------------------
    # 表格数据操作
    # ------------------------------------------------------------------

    def _insert_item(self, filepath: str):
        """添加一个 PDF 文件到列表（去重）。"""
        filepath = os.path.abspath(filepath)
        if not Path(filepath).is_file() or Path(filepath).suffix.lower() != ".pdf":
            return False
        if any(os.path.normcase(it["path"]) == os.path.normcase(filepath) for it in self.items):
            return False
        self.filter_key = None
        self.items.append({
            "path": filepath,
            "filename": os.path.basename(filepath),
            "buyer": "",
            "date": "",
            "amount": "",
            "invoice_no": "",
            "status": "待处理",
            "error": "",
        })
        if self.prefs["auto"]:
            self.auto_queue.append(("invoice", self.items[-1]))
        return True

    def _refresh_table(self):
        """用 self.items 刷新 Treeview。"""
        selected_paths = {self.items[int(row)]["path"] for row in self.tree.selection()
                          if int(row) < len(self.items)}
        view = self.tree.yview()
        for row in self.tree.get_children():
            self.tree.delete(row)

        numbers = []
        for item in self.items:
            values, errors, _ = validate_invoice(item)
            numbers.append(values["invoice_no"] if "invoice_no" not in errors else "")
        counts = Counter(numbers)
        self.duplicates = {i for i,n in enumerate(numbers) if n and counts[n] > 1}
        visible = self._visible_items()
        for pos, (i, item) in enumerate(visible):
            tags = ("even" if pos % 2 == 0 else "odd",)
            status_text = {"成功": "可预览命名", "失败": "需复核", "待处理": "待识别"}.get(item["status"], item["status"])
            _, validation_errors, _ = validate_invoice(item)
            mark = lambda field: item[field] + (" [异常]" if field in validation_errors and item[field] else "")
            if item["status"] in ("成功", "已重命名"):
                tags += ("success",)
            elif item["status"] == "失败":
                tags += ("fail",)
            if i in self.duplicates:
                tags = ("duplicate",)
                status_text = "重复 · " + {"成功":"可命名","失败":"复核","已重命名":"完成"}.get(item["status"], "待核")
            self.tree.insert(
                "",
                tk.END,
                iid=str(i),
                values=(
                    item["filename"],
                    mark("buyer"),
                    mark("date"),
                    mark("amount"),
                    mark("invoice_no"),
                    status_text,
                ),
                tags=tags,
            )

            if item["path"] in selected_paths:
                self.tree.selection_add(str(i))
        self.tree.tag_configure("duplicate", foreground="#AE343E", background="#FFF0F1")
        self.tree.tag_configure("even", background="#FFFFFF")
        self.tree.tag_configure("odd", background="#F7F9FD")
        self.tree.tag_configure("success", foreground="#147D59")
        self.tree.tag_configure("fail", foreground="#B35313")
        if view:
            self.tree.yview_moveto(view[0])
        if visible:
            self.empty_label.place_forget()
        else:
            self.empty_title.config(text="当前分类已空" if self.items else "添加发票开始整理")
            self.empty_hint.config(text="切换分类查看其他处理状态" if self.items else "拖入 PDF、文件夹或压缩包，识别后核对并预览新文件名")
            self.empty_action.config(text="查看全部" if self.items else "选择 PDF 文件",
                                     command=self._reset_filter if self.items else self.add_files)
            self.empty_label.place(relx=.5, rely=.56, anchor=tk.CENTER)
        for key, (button, label) in self.filters.items():
            count = sum(item["status"] == key for item in self.items) if key else len(self.items)
            if key == "重复":
                count = len(self.duplicates)
            style = "Active.TButton" if key == self.filter_key else "Alert.TButton" if key == "重复" and count else "Filter.TButton"
            button.config(text=f"{label}   {count}", style=style)
        self._sync_actions()
        self._show_selection()

    # ------------------------------------------------------------------
    # 事件处理
    # ------------------------------------------------------------------

    def add_files(self):
        paths = filedialog.askopenfilenames(
            title="选择 PDF 发票文件",
            filetypes=[("PDF 文件", "*.pdf")],
        )
        if not paths:
            return
        count = sum(self._insert_item(p) for p in paths)
        self._refresh_table()
        self._set_status(f"新增 {count} 份 PDF，跳过 {len(paths) - count} 份。")
        self.run_auto()

    def add_folder(self):
        folder = filedialog.askdirectory(title="选择包含 PDF 发票的文件夹")
        if not folder:
            return
        self._start_worker(lambda: self._run_folder(folder))

    def _run_folder(self, folder):
        try:
            count = 0
            for pdf_path in sorted(Path(folder).rglob("*")):
                if pdf_path.is_file() and pdf_path.suffix.lower() == ".pdf":
                    count += int(self._insert_item(str(pdf_path)))
            self._set_status(f"从文件夹（含子文件夹）新增 {count} 个 PDF，重复文件已跳过。")
        except OSError as error:
            self._set_status(f"导入文件夹失败：{error}")
        finally:
            self._post_ui(self._refresh_table)
            self._finish_worker()

    def add_archive(self):
        """添加压缩包，自动解压到桌面并导入 PDF。"""
        paths = filedialog.askopenfilenames(
            title="选择压缩包",
            filetypes=[
                ("压缩文件", "*.zip;*.rar;*.7z"),
                ("ZIP 文件", "*.zip"),
                ("RAR 文件", "*.rar"),
                ("7Z 文件", "*.7z"),
                ("所有文件", "*.*"),
            ],
        )
        if not paths:
            return

        self._start_worker(lambda: self._run_archives(paths))

    def _run_archives(self, paths):
        try:
            timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            desktop = Path.home() / "Desktop"
            desktop.mkdir(parents=True, exist_ok=True)
            extract_root = Path(tempfile.mkdtemp(prefix=f"发票提取_{timestamp}_", dir=desktop))
            failed = []
            self._set_progress(0, len(paths))
            for index, archive_path in enumerate(paths):
                name = Path(archive_path).name
                self._set_status(f"正在解压：{name} ({index + 1}/{len(paths)})")
                sub_dir = extract_root / f"{index + 1:02d}_{Path(name).stem}"
                sub_dir.mkdir(parents=True)
                try:
                    self._extract_archive(archive_path, str(sub_dir))
                except Exception as error:
                    failed.append(f"{name}: {error}")
                self._set_progress(index + 1)
            imported = sum(int(self._insert_item(str(path))) for path in sorted(extract_root.rglob("*"))
                           if path.is_file() and path.suffix.lower() == ".pdf")
            self._set_status(f"从压缩包新增 {imported} 个 PDF，输出位置：{extract_root}")
            if failed:
                self._post_ui(messagebox.showwarning, "解压问题", "以下压缩包未完整解压：\n\n" + "\n".join(failed))
        except OSError as error:
            self._set_status(f"导入压缩包失败：{error}")
        finally:
            self._post_ui(self._refresh_table)
            self._finish_worker()

    def _extract_archive(self, archive_path: str, dest_dir: str) -> int:
        """解压压缩包到目标目录，返回解压出的 PDF 数量。"""
        ext = os.path.splitext(archive_path)[1].lower()

        if ext == ".zip":
            with zipfile.ZipFile(archive_path, "r") as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    target = _safe_archive_path(dest_dir, info.filename)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info) as source, target.open("wb") as destination:
                        shutil.copyfileobj(source, destination)

        elif ext == ".rar":
            import rarfile
            with rarfile.RarFile(archive_path, "r") as rf:
                for info in rf.infolist():
                    if info.isdir():
                        continue
                    target = _safe_archive_path(dest_dir, info.filename)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with rf.open(info) as source, target.open("wb") as destination:
                        shutil.copyfileobj(source, destination)

        elif ext == ".7z":
            import py7zr
            with py7zr.SevenZipFile(archive_path, "r") as szf:
                for member_name in szf.getnames():
                    _safe_archive_path(dest_dir, member_name)
                szf.extractall(dest_dir)

        else:
            raise ValueError(f"不支持的压缩格式: {ext}")

        return sum(
            1 for path in Path(dest_dir).rglob("*")
            if path.is_file() and path.suffix.lower() == ".pdf"
        )

    def clear_list(self):
        if self.processing:
            return
        if self.items and not messagebox.askyesno("清空列表", "仅移除列表记录，原文件会保留。是否清空？", parent=self.root):
            return
        if self._editor is not None:
            editor, self._editor = self._editor, None
            editor.destroy()
        self.filter_key = None
        self.items.clear()
        self._refresh_table()
        self.progress["value"] = 0
        self._set_status("已清空")

    def _on_double_click(self, event):
        """双击单元格进入编辑模式。"""
        if self.processing or self._editor is not None:
            return
        region = self.tree.identify_region(event.x, event.y)
        if region != "cell":
            return

        column = self.tree.identify_column(event.x)
        item_id = self.tree.identify_row(event.y)
        if not item_id:
            return

        col_name = self.tree.column(column, "id")
        if col_name not in self.field_links:
            return
        bbox = self.tree.bbox(item_id, column)
        if bbox:
            self._edit_entry(item_id, col_name, self.tree, bbox)

    def edit_field(self, key):
        if self.processing or not self.tree.selection():
            return
        if self._editor is not None:
            self._editor.event_generate("<FocusOut>")
        if not self.tree.selection():
            return
        button = self.field_links[key]
        self._edit_entry(self.tree.selection()[0], key, button.master,
                         (button.winfo_x(),button.winfo_y(),button.winfo_width(),button.winfo_height()))

    def _edit_entry(self, item_id, col_name, parent, bbox):
        current = self.items[int(item_id)].get(col_name, "")
        entry = ttk.Entry(parent)
        self._editor = entry
        entry.place(x=bbox[0], y=bbox[1], width=bbox[2], height=bbox[3])
        entry.insert(0, current)
        entry.select_range(0, tk.END)
        entry.focus_set()

        def save_edit(*_):
            if self._editor is not entry:
                return
            self._editor = None
            new_val = entry.get().strip()
            entry.destroy()
            if new_val != current:
                self._apply_edit(int(item_id), col_name, new_val)

        def cancel_edit(_event=None):
            if self._editor is entry:
                self._editor = None
                entry.destroy()

        entry.bind("<Return>", save_edit)
        entry.bind("<FocusOut>", save_edit)
        entry.bind("<Escape>", cancel_edit)

    def _apply_edit(self, index, field, value):
        item = self.items[index]
        item[field] = value
        update_validation(item)
        self._refresh_table()

    def _on_right_click(self, event):
        """右键菜单仅从列表移除，不删除磁盘文件。"""
        if self.processing:
            return
        item_id = self.tree.identify_row(event.y)
        if item_id:
            if item_id not in self.tree.selection():
                self.tree.selection_set(item_id)
            menu = tk.Menu(self.root, tearoff=False)
            menu.add_command(label="从列表移除所选（保留原文件）", command=self.remove_selected)
            try:
                menu.tk_popup(event.x_root, event.y_root)
            finally:
                menu.grab_release()

    def remove_selected(self):
        if self.processing or self._editor is not None:
            return
        selected = sorted((int(row) for row in self.tree.selection()), reverse=True)
        self.tree.selection_remove(self.tree.selection())
        for index in selected:
            del self.items[index]
        if not self.items:
            self.filter_key = None
        self._refresh_table()
        if selected:
            self._set_status(f"已从列表移除 {len(selected)} 个文件，原文件保留。")

    # ------------------------------------------------------------------
    # 识别与重命名（线程执行）
    # ------------------------------------------------------------------

    def _post_ui(self, callback, *args, **kwargs):
        """从工作线程投递界面任务，不直接调用任何 Tk 方法。"""
        self.ui_events.put((callback, args, kwargs))

    def _drain_ui_events(self):
        """仅由 Tk 主线程执行队列中的界面更新。"""
        try:
            while True:
                callback, args, kwargs = self.ui_events.get_nowait()
                callback(*args, **kwargs)
        except queue.Empty:
            pass
        finally:
            self._after_id = self.root.after(50, self._drain_ui_events)

    def _set_status(self, text: str):
        self._post_ui(self.status_label.config, text=text)

    def _set_progress(self, value: int, maximum: int | None = None):
        def update():
            if maximum is not None:
                self.progress["maximum"] = maximum
            self.progress["value"] = value
        self._post_ui(update)

    def _set_processing(self, processing: bool):
        self.processing = processing
        state = tk.DISABLED if processing else tk.NORMAL
        for button in (
            self.add_files_button, self.add_folder_button, self.add_archive_button,
            self.preview_button, self.rename_button, self.export_button,
            self.undo_button, self.clear_button, self.convert_button, self.image_ocr_button,
        ):
            button.config(state=state)
        self._sync_actions()
        if processing:
            for button in self.field_links.values():
                button.config(state=tk.DISABLED)
            self.pdf_panel.show(None)
        if not processing:
            self._show_selection()
            self.run_auto()

    def _start_worker(self, target):
        if self._editor is not None:
            self._editor.event_generate("<FocusOut>")
        if self.processing:
            messagebox.showinfo("提示", "当前任务尚未完成，请稍候。")
            return False
        self._set_processing(True)
        threading.Thread(target=target, daemon=True).start()
        return True

    def _finish_worker(self):
        self._post_ui(self._set_processing, False)

    def _recognize_one(self, item: dict) -> bool:
        """识别单个 PDF，结果写回 item。"""
        item["error"] = ""
        for field in ("buyer", "amount", "date", "invoice_no"):
            item[field] = ""
        try:
            text = extract_text_from_pdf(item["path"])

            if not text or len(text.strip()) < 10:
                item["error"] = "PDF 无文字（可能是扫描件）"
                try:
                    text = extract_text_via_ocr(item["path"])
                except Exception as e:
                    item["error"] = f"OCR 失败: {e}"
                    item["status"] = "失败"
                    return False

            buyer = find_buyer_name(text)
            amount = find_amount(text)
            invoice_date = find_invoice_date(text)
            invoice_no = find_invoice_number(text)
            # 有标签但格式无法识别时保留原值，交由校验提示，避免把异常当成可选字段缺失。
            if not invoice_date:
                raw = re.search(r"开票日期[：:]?[ \t]*([^\r\n]{1,40})", text)
                invoice_date = raw.group(1).strip() if raw else None
            if not invoice_no:
                raw = re.search(r"(?:发票号码|发票号)[：:]?[ \t]*([^\r\n]{1,40})", text)
                invoice_no = raw.group(1).strip() if raw else None

            if buyer:
                item["buyer"] = buyer
            if amount:
                item["amount"] = amount
            if invoice_date:
                item["date"] = invoice_date
            if invoice_no:
                item["invoice_no"] = invoice_no

            return update_validation(item)
        except ImportError as e:
            item["status"] = "失败"
            item["error"] = f"缺少依赖库: {e}"
            return False
        except Exception as e:
            item["status"] = "失败"
            item["error"] = str(e)[:80]
            return False

    def start_preview(self):
        if self.processing:
            return
        if not self.items:
            messagebox.showinfo("提示", "请先添加 PDF 文件。")
            return
        if self._editor is not None:
            self._editor.event_generate("<FocusOut>")
        visible = self._visible_items()
        if not any(it["status"] in ("待处理", "失败") for _, it in visible):
            return
        if not any(it["status"] == "待处理" for _, it in visible):
            if not messagebox.askyesno("重新识别", "将重新提取当前列表中需复核发票的字段，替换这些发票的手工修改。继续吗？", parent=self.root):
                return
        self._start_worker(self._run_preview)

    def _select_first(self):
        rows = self.tree.get_children()
        if rows and not self.tree.selection():
            self.tree.selection_set(rows[0])
            self.tree.see(rows[0])

    def _run_preview(self, pending=None):
        if pending is None:
            visible = self._visible_items()
            pending = [it for _, it in visible if it["status"] == "待处理"]
            if not pending:
                pending = [it for _, it in visible if it["status"] == "失败"]
        total = len(pending)
        self._set_progress(0, total)
        try:
            for i, item in enumerate(pending):
                self._set_status(f"正在识别: {item['filename']} ({i + 1}/{total})")
                self._recognize_one(item)
                self._set_progress(i + 1)
                if i == total - 1 or i % 10 == 0:
                    self._post_ui(self._refresh_table)

            self._post_ui(self._select_first)
            ok = sum(1 for it in pending if it["status"] == "成功")
            self._set_status(f"识别完成  ·  通过 {ok} 份，需复核 {total - ok} 份" +
                             ("    点击「需复核」查看详情" if total > ok else ""))
        finally:
            self._finish_worker()

    def start_rename(self):
        if self.processing:
            return
        if self._editor is not None:
            self._editor.event_generate("<FocusOut>")
        if not self.items:
            messagebox.showinfo("提示", "请先添加 PDF 文件。")
            return
        visible = self._visible_items()
        plan = build_rename_plan([it for _, it in visible], self.filename)
        for entry, (index, _) in zip(plan, visible):
            entry["index"] = index
            if index in self.duplicates:
                entry["duplicate"] = True
                entry["reason"] = "重复票号，请核对  ·  " + entry["reason"]
        RenamePreviewDialog(self, plan)

    def _run_rename(self, plan=None):
        # 界面始终传入用户确认过的计划；无参数路径供内部流程和回归测试使用。
        if plan is None:
            plan = build_rename_plan(self.items, self.filename)
        pending = [entry for entry in plan if entry["action"] == "rename"]
        total = len(pending)
        skipped = len(plan) - total
        self._set_progress(0, total)
        renamed, failed, history = 0, [], []
        try:
            for position, entry in enumerate(pending, 1):
                item = self.items[entry["index"]]
                old_path, new_path = entry["source"], entry["target"]
                self._set_status(f"正在重命名：{Path(old_path).name} ({position}/{total})")
                try:
                    values, errors, _ = validate_invoice(item)
                    if errors or values != entry["fields"] or path_key(item["path"]) != path_key(old_path):
                        raise RuntimeError("预览后记录已改变，请重新预览")
                    if file_signature(old_path) != entry["signature"]:
                        raise RuntimeError("预览后源文件已改变，请重新核对")
                    rename_no_replace(old_path, new_path)
                    item.update(entry["fields"])
                    item.update(path=new_path, filename=Path(new_path).name, status="已重命名", error="")
                    history.append({"old_path": old_path, "new_path": new_path})
                    renamed += 1
                except (OSError, RuntimeError) as error:
                    item["status"] = "失败"
                    item["error"] = f"重命名未执行：{error}"
                    failed.append(f"{Path(old_path).name}：{error}")
                self._set_progress(position)
                if position == total or position % 10 == 0:
                    self._post_ui(self._refresh_table)
            if history:
                self.rename_history = history
            summary = f"修改 {renamed} 项，跳过 {skipped} 项，执行失败 {len(failed)} 项。"
            self._set_status("重命名完成：" + summary)
            self._post_ui(messagebox.showinfo, "重命名完成", summary +
                ("\n\n" + "\n".join(failed) if failed else "\n可在本次打开软件期间撤销上次修改。"))
        finally:
            self._finish_worker()

    def export_results(self):
        """导出识别与处理记录，便于复核、留档或交接。"""
        if not self.items:
            messagebox.showinfo("提示", "没有可导出的结果。")
            return

        default_name = f"发票识别结果_{datetime.datetime.now():%Y%m%d_%H%M%S}.csv"
        target = filedialog.asksaveasfilename(
            title="导出识别结果",
            defaultextension=".csv",
            initialdir=str(preferences.folder(self.prefs, "csv_dir")),
            initialfile=default_name,
            filetypes=[("CSV 文件", "*.csv")],
        )
        if not target:
            return

        try:
            with open(target, "w", newline="", encoding="utf-8-sig") as fp:
                writer = csv.DictWriter(
                    fp,
                    fieldnames=[
                        "当前路径", "当前文件名", "购买方名称", "开票日期", "价税合计",
                        "发票号码", "状态", "错误说明",
                    ],
                )
                writer.writeheader()
                for _, item in self._visible_items():
                    writer.writerow({
                        "当前路径": item["path"],
                        "当前文件名": item["filename"],
                        "购买方名称": item["buyer"],
                        "开票日期": item["date"],
                        "价税合计": item["amount"],
                        "发票号码": item["invoice_no"],
                        "状态": item["status"],
                        "错误说明": item.get("error", ""),
                    })
            self.prefs["csv_dir"] = str(Path(target).parent)
            self._set_status(f"已导出结果：{target}")
            messagebox.showinfo("导出完成", f"识别结果已导出到：\n{target}")
        except OSError as exc:
            messagebox.showerror("导出失败", f"无法保存文件：\n{exc}")

    def undo_last_rename(self):
        """撤销本次运行中最近一次批量重命名。"""
        if self.processing:
            return
        if not self.rename_history:
            messagebox.showinfo("提示", "本次打开软件后还没有可撤销的重命名操作。")
            return
        if not messagebox.askokcancel(
            "确认撤销", f"将尝试恢复 {len(self.rename_history)} 个文件的原文件名，是否继续？"
        ):
            return
        self._start_worker(self._run_undo)

    def _run_undo(self):
        history = list(self.rename_history)
        restored = 0
        failed = []
        failed_records = []
        self._set_progress(0, len(history))
        try:
            for index, record in enumerate(reversed(history), start=1):
                old_path = record["old_path"]
                new_path = record["new_path"]
                try:
                    if not os.path.exists(new_path):
                        raise FileNotFoundError("找不到已重命名文件")
                    if os.path.exists(old_path):
                        raise FileExistsError("原文件名已被其他文件占用")
                    os.rename(new_path, old_path)
                    for item in self.items:
                        if item["path"] == new_path:
                            item["path"] = old_path
                            item["filename"] = os.path.basename(old_path)
                            item["status"] = "成功"
                            item["error"] = ""
                            break
                    restored += 1
                except OSError as exc:
                    failed.append(f"{os.path.basename(new_path)}: {exc}")
                    failed_records.append(record)
                self._set_progress(index)
                self._post_ui(self._refresh_table)

            self.rename_history = failed_records
            self._set_status(f"撤销完成：{restored}/{len(history)} 个文件已恢复")
            details = "" if not failed else "\n\n未恢复：\n" + "\n".join(failed)
            self._post_ui(
                messagebox.showinfo, "撤销完成", f"已恢复 {restored}/{len(history)} 个文件。{details}"
            )
        finally:
            self._finish_worker()


def main():
    set_windows_app_id()
    root = tk.Tk()
    app = InvoiceApp(root, preferences.SETTINGS)
    root.mainloop()


if __name__ == "__main__":
    import sys
    if len(sys.argv) == 3 and sys.argv[1] == "--self-test":
        from release_smoke import run_smoke_test
        raise SystemExit(run_smoke_test(sys.argv[2]))
    main()

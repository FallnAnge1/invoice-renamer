import gc
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import time
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import patch
import zipfile
from PIL import Image
import preferences
from invoice_app import InvoiceApp


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        # 在主线程释放上一轮 Tk 控件，避免工作线程触发 Tcl 析构。
        gc.collect()
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.file = self.folder / "设置.json"
        self.root = tk.Tk()
        self.root.attributes("-alpha",0)
        self.app = InvoiceApp(self.root, self.file)
        self.root.update()
        self.addCleanup(self.shutdown)
        self.pdf = self.folder / "发票 样张.pdf"
        self.pdf.touch()

    def shutdown(self):
        if self.app._after_id:
            self.root.after_cancel(self.app._after_id)
        self.app.pdf_panel.show(None)
        self.root.update_idletasks()
        self.root.destroy()
        gc.collect()

    def wait(self):
        deadline = time.monotonic()+10
        while self.app.processing and time.monotonic()<deadline:
            self.root.update()
            time.sleep(.02)
        self.root.update()
        self.assertFalse(self.app.processing)

    def drop(self, *paths):
        data = self.root.tk.call("list", *(str(p) for p in paths))
        self.assertEqual(self.app.drop_files(SimpleNamespace(data=data)), "copy")
        self.wait()

    def test_drop_zip_directory_and_pdf_new_only(self):
        sub = self.folder / "文件 目录"
        sub.mkdir()
        (sub / "文档.PDF").touch()
        archive = self.folder / "文件 包.zip"
        with zipfile.ZipFile(archive,"w") as z:
            z.writestr("子目录/电子票.pdf",b"test")
        with patch("invoice_app.Path.home", return_value=self.folder), patch.object(self.app,"_recognize_one") as one:
            self.drop(self.pdf, sub, archive)
            self.assertEqual(len(self.app.items),3)
            self.assertEqual(one.call_count,3)
            self.drop(self.pdf,sub)
            self.assertEqual(one.call_count,3)

    def test_drop_photos_then_convert(self):
        image = self.folder / "样张 图片.png"
        Image.new("RGB",(200,100),"white").save(image)
        page = self.app.open_image_ocr()
        with patch("image_ocr_dialog.extract_text_from_image", return_value="内容") as extract:
            self.drop(image)
            self.assertEqual(page.get_text(),"内容")
            self.drop(image)
            self.assertEqual(extract.call_count,1)
        page.saved_text = page.get_text()
        converter = self.app.open_converter()
        self.drop(image)
        self.assertEqual(len(converter.paths),1)
        for tile in converter.mode_box.tiles:
            tile.event_generate("<Button-1>")
            self.root.update()
            self.assertEqual(converter.mode.get(),tile.key)

    def test_duplicates_complete_number_and_manual_correction(self):
        a = self.app
        a.prefs["auto"] = False
        for i,number in enumerate(["12345678901234567890","12345678901234567890","92345678901234567890","","","12","12"]):
            path=self.folder / f"{i}.pdf"
            path.touch()
            a._insert_item(str(path))
            a.items[-1].update(status="成功", buyer="公司",amount="8.00",invoice_no=number)
        a._filter("重复")
        self.assertEqual(a.tree.get_children(),("0","1"))
        with patch("invoice_app.RenamePreviewDialog") as dialog:
            a.start_rename()
            self.assertTrue(all(e["duplicate"] for e in dialog.call_args.args[1]))
        a.tree.selection_set("0")
        self.root.update()
        a.field_links["invoice_no"].invoke()
        a._editor.delete(0,"end")
        a._editor.insert(0,"22222222")
        a._editor.event_generate("<FocusOut>")
        self.assertFalse(a.duplicates)
        self.assertEqual(a.tree.get_children(),())

    def test_rule_and_restart(self):
        a=self.app
        a.prefs.update(auto=False,fields=["invoice_no","amount","buyer"],sep="-",full=True)
        a._insert_item(str(self.pdf))
        a.items[0].update(status="成功",buyer="示例",amount="88.00",invoice_no="12345678901234567890")
        a._refresh_table()
        with patch("invoice_app.RenamePreviewDialog") as dialog:
            a.start_rename()
        plan=dialog.call_args.args[1]
        self.assertEqual(Path(plan[0]["target"]).name,"12345678901234567890-88.00-示例.pdf")
        with patch("invoice_app.messagebox.showinfo"):
            a._start_worker(lambda:a._run_rename(plan))
            self.wait()
            self.assertTrue(Path(plan[0]["target"]).is_file())
            a._start_worker(a._run_undo)
            self.wait()
            self.assertTrue(self.pdf.is_file())
        a.open_converter().output.set(str(self.folder))
        a.open_image_ocr().save_folder=self.folder
        self.root.geometry("1100x700")
        self.root.update()
        actual_width = self.root.winfo_width()
        a.save_preferences()
        self.assertEqual(preferences.load(self.file)['width'], actual_width)
        r = tk.Tk()
        r.attributes("-alpha",0)
        try:
            b=InvoiceApp(r,self.file)
            r.update()
            self.assertEqual(b.prefs["fields"],a.prefs["fields"])
            self.assertEqual(b.filename("商店","5.00","","1234567890"),"1234567890-5.00-商店.pdf")
            # A smaller Windows display constrains the restored client area.
            expected = max(r.minsize()[0], min(actual_width, r.winfo_screenwidth() - 40))
            self.assertEqual(r.winfo_width(), expected)
            self.assertFalse(b.prefs["auto"])
            self.assertEqual(Path(b.open_converter().output.get()),self.folder)
            self.assertEqual(b.open_image_ocr().save_folder,self.folder)
            r.after_cancel(b._after_id)
        finally:
            r.destroy()

    def test_no_fields_and_invalid_settings(self):
        a=self.app
        a.prefs.update(fields=["invoice_no"])
        with self.assertRaises(ValueError):
            a.filename("公司","2.00")
        self.file.write_text('{"fields":[1],"sep":"/","width":"big"}')
        self.assertEqual(preferences.load(self.file),preferences.DEFAULT)
        self.file.write_text("broken")
        self.assertEqual(preferences.load(self.file),preferences.DEFAULT)

    def test_settings_live_sample_and_commit(self):
        a=self.app
        a.settings()
        self.root.update()
        win=self.root.grab_current()
        def children(w):
            for c in w.winfo_children():
                yield c
                yield from children(c)
        widgets=list(children(win))
        boxes=[w for w in widgets if isinstance(w,ttk.Combobox)]
        submit=next(w for w in widgets if isinstance(w,ttk.Button) and w["text"]=="保存设置")
        boxes[0].set("购买方")
        self.assertTrue(submit.instate(["disabled"]))
        boxes[1].set("省略")
        boxes[4].current(1)
        self.assertTrue(any(isinstance(w,ttk.Label) and "示例商贸有限公司-128.50-34567890" in w["text"] for w in widgets))
        submit.invoke()
        self.assertEqual(preferences.load(self.file)["fields"],["buyer","amount","invoice_no"])

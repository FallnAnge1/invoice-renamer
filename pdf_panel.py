"""原件预览只保留当前页的像素，渲染完释放 PDF 句柄。"""
import tkinter as tk
from tkinter import ttk
from PIL import ImageTk
from ui_theme import FONT


class PDFPanel:
    def __init__(self, app, parent):
        self.app = app
        self.path = None
        self.page = 0
        self.pages = 1
        self.zoom = 1
        self.job = None
        self.image = None
        box = self.box = ttk.Frame(parent, style="Panel.TFrame", padding=8)
        bar = ttk.Frame(box, style="Card.TFrame")
        bar.pack(fill="x", pady=(0, 6))
        ttk.Label(bar, text="发票原件", style="Card.TLabel", font=(FONT, 10, "bold")).pack(side="left")
        self.count = ttk.Label(bar, style="CardSmall.TLabel")
        for name, cmd in (("‹", lambda:self.turn(-1)), ("›", lambda:self.turn(1)),
                          ("−", lambda:self.scale(.8)), ("适应", lambda:self.scale(0)), ("＋", lambda:self.scale(1.25))):
            ttk.Button(bar, text=name, style="Link.TButton", command=cmd).pack(side="left", padx=5)
            if name == "‹":
                self.count.pack(side="left")
        canvas = self.canvas = tk.Canvas(box, width=1, height=1, bg="#E9EFF7", highlightthickness=0)
        canvas.pack(fill="both", expand=True)
        canvas.bind("<Configure>", self.schedule)
        canvas.bind("<MouseWheel>", lambda e:self.scale(1.25 if e.delta>0 else .8))
        canvas.bind("<ButtonPress-1>", lambda e:canvas.scan_mark(e.x,e.y))
        canvas.bind("<B1-Motion>", lambda e:canvas.scan_dragto(e.x,e.y,gain=1))
        ttk.Label(box, text="滚轮缩放   ·   按住拖动   ·   点击下方字段校对", style="CardSmall.TLabel").pack(pady=(5,0))

    def turn(self, step):
        self.page = max(0, min(self.pages-1, self.page+step))
        self.schedule()

    def scale(self, factor):
        self.zoom = max(1, min(6, self.zoom*factor)) if factor else 1
        self.schedule()

    def resize(self, event):
        if self.path:
            self.box.master.columnconfigure(2, minsize=max(350, int(event.width*.43)))

    def show(self, path):
        if self.path != path:
            self.page, self.zoom, self.pages = 0, 1, 1
            self.path = path
            self.canvas.delete("all")
            self.image = None
            self.count.config(text="…")
        if path:
            width = max(350, int(self.box.master.winfo_width()*.43))
            self.box.master.columnconfigure(2, minsize=width)
            self.box.grid(row=1, column=2, rowspan=2, sticky="nsew", padx=(10,0))
            self.schedule()
        else:
            self.box.grid_remove()
            self.box.master.columnconfigure(2, minsize=0)
            if self.job:
                self.canvas.after_cancel(self.job)
                self.job = None

    def schedule(self, event=None):
        if self.job:
            self.canvas.after_cancel(self.job)
        self.job = self.canvas.after(100, self.render)

    def render(self):
        self.job = None
        c = self.canvas
        if not self.path or self.app.processing or not c.winfo_ismapped():
            return
        w,h = c.winfo_width(), c.winfo_height()
        c.delete("all")
        try:
            import pypdfium2 as pdf
            with pdf.PdfDocument(self.path) as doc:
                self.pages = len(doc)
                self.page = min(self.page, self.pages-1)
                page = doc[self.page]
                x,y = page.get_size()
                scale = min(max(1,w-10)/x*self.zoom, max(1,h-10)/y*self.zoom, 3600/max(x,y))
                bitmap = page.render(scale=scale)
                self.image = ImageTk.PhotoImage(bitmap.to_pil(), master=c)
                bitmap.close()
                page.close()
            self.count.config(text=f"{self.page+1} / {self.pages}")
            iw,ih = max(w,self.image.width()),max(h,self.image.height())
            c.create_image(iw//2,ih//2,image=self.image)
            c.configure(scrollregion=(0,0,iw,ih))
            c.xview_moveto(max(0,(iw-w)/2/iw))
            c.yview_moveto(max(0,(ih-h)/2/ih))
        except Exception:
            self.count.config(text="—")
            c.configure(scrollregion=(0,0,w,h))
            c.create_text(w//2,h//2,text="请检查 PDF 是否完整或已加密",fill="#935018",font=(FONT,10))

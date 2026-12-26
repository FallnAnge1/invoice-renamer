"""带键盘操作和悬停反馈的格式选择卡片。"""
import tkinter as tk
from PIL import Image, ImageDraw, ImageTk
from ui_theme import FONT

TITLES = {
    "image_pdf":"图片转 PDF", "images_pdf":"多图合成 PDF", "merge_pdf":"合并 PDF",
    "split_pdf":"拆分 PDF", "pdf_png":"PDF 转 PNG", "pdf_jpg":"PDF 转 JPG",
    "image_jpg":"图片转 JPG", "image_png":"图片转 PNG", "image_webp":"图片转 WebP",
    "image_bmp":"图片转 BMP",
}


def icon(master, code):
    image = Image.new("RGBA", (96,96))
    d = ImageDraw.Draw(image)
    color = "#345ED5" if code.startswith("image") else "#CB5054"
    if code in ("merge_pdf", "images_pdf", "split_pdf"):
        d.rounded_rectangle((5,18,68,91),10,outline=color,width=6)
    d.rounded_rectangle((20,5,88,80),10,fill=color)
    if code.startswith("image"):
        d.ellipse((34,19,46,31), fill="white")
        d.polygon([(28,65),(44,43),(52,51),(67,32),(81,65)], fill="white")
    else:
        for y, x in ((24,73),(39,73),(54,58)):
            d.line((34,y,x,y), fill="white", width=6)
    return ImageTk.PhotoImage(image.resize((24,24), Image.Resampling.LANCZOS), master=master)


class ModeTiles(tk.Frame):
    def __init__(self, parent, modes, variable, change):
        super().__init__(parent, bg="#F3F6FB")
        self.variable, self.change = variable, change
        self.tiles = []
        self.disabled = False
        for i,(key,code) in enumerate(modes.items()):
            self.columnconfigure(i%5, weight=1, uniform="tile")
            tile = tk.Canvas(self, height=42, width=1, highlightthickness=0, bg="#F3F6FB",
                             cursor="hand2", takefocus=True)
            tile.grid(row=i//5, column=i%5, sticky="ew", padx=(0, 6 if i%5!=4 else 0), pady=(0,5))
            tile.icon = icon(tile,code)
            tile.code, tile.key, tile.hover = code,key,False
            self.tiles.append(tile)
            for event in ("<Configure>", "<FocusIn>", "<FocusOut>", "<Enter>", "<Leave>"):
                tile.bind(event, self.redraw)
            for event in ("<Button-1>", "<Return>", "<space>"):
                tile.bind(event, self.select)
        variable.trace_add("write", lambda *_:self.refresh())

    def select(self, event):
        if self.disabled or self.variable.get() == event.widget.key:
            return
        self.variable.set(event.widget.key)
        self.change()

    def redraw(self, event):
        tile = event.widget
        if event.type in (tk.EventType.Enter, tk.EventType.Leave):
            tile.hover = event.type == tk.EventType.Enter
        self.paint(tile)

    def paint(self, tile):
        selected = self.variable.get() == tile.key
        hover = (tile.hover or tile.focus_get() == tile) and not self.disabled
        bg = "#DFEBFF" if selected else "#EDF4FF" if hover else "#FFFFFF"
        border = "#3375EC" if selected else "#8BB3FC" if hover else "#DBE3EF"
        fg = "#8192AB" if self.disabled else "#164DBD" if selected else "#243655"
        w,h = tile.winfo_width()-2,40
        if w < 30:
            return
        tile.delete("all")
        tile.create_polygon(10,1,w-9,1,w,1,w,10,w,h-9,w,h,w-9,h,10,h,1,h,1,h-9,1,10,1,1,
                            smooth=True,fill=bg,outline=border,width=2 if selected else 1)
        tile.create_image(23,21,image=tile.icon)
        tile.create_text(44,21,text=TITLES[tile.code],anchor="w",fill=fg,
                         font=(FONT,10,"bold" if selected else "normal"))

    def refresh(self):
        for tile in self.tiles:
            self.paint(tile)

    def lock(self, busy):
        self.disabled = busy
        self.refresh()

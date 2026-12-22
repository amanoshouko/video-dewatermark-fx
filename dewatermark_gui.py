# -*- coding: utf-8 -*-
"""
视频去水印 · 图形界面

底层是 ProPainter（flow-guided video inpainting）。界面上做一件事：
在预览画面里拖一个框把水印框住，点开始，剩下的交给它。
可以框多处水印：距离近/重叠的框合并成一个窗口，远的分成各自独立的小窗口
依次处理（千万别合成一个大外接矩形，那等于整帧推理、速度优势全没了）。
每个框还带一个生效时间段 [t0, t1]（默认全片）：拖动时间轴选帧 →「起点/终点 = 当前帧」
就能把框限定在某个时段（前 5 秒左上、后 5 秒右下这种）；只把该时段裁出来送 ProPainter，
其余时间原帧直通，贴回时用 setpts 平移 + overlay enable 时间窗。
输出会把原声无损合回去（-c:a copy；封不进 MP4 时自动降级 aac 192k，没音轨则直接输出）。
点框内可选中任意旧框（橙黄粗框）再改时段或删除；显存档位三档（高画质/平衡/省显存，
大窗口自动降 subvideo_length）；状态栏有剩余时间，取消按钮当场杀进程树。
「试修 2 秒」只修当前时间轴位置前后 2 秒（裁片段后走同一流程），结果自动用播放器打开。

为什么用 ProPainter 而不是 ffmpeg delogo：delogo 是把周围像素往中间抹，
水印压在主体上时会留一片糊痕；ProPainter 是按时间序列重建被遮挡的区域，
看起来就是背景，不是补丁。

实测（RTX 4060 8GB，1364x780 素材）：
  · 全分辨率 + fp16：43.6 秒/块，2 秒素材要 7 分钟 → 4 分钟视频要 14 小时，不可用
  · resize_ratio 0.5：4.6 秒处理 1 秒素材 → 4 分钟视频约 18 分钟，画面几乎无差别
所以默认就走 0.5，除非水印区域特别大。

启动：双击同目录的「视频去水印.bat」，或者 python dewatermark_gui.py
"""
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import traceback
from tkinter import ttk, filedialog, messagebox

from PIL import Image, ImageTk

HERE = os.path.dirname(os.path.abspath(__file__))
PROPAINTER = os.path.join(HERE, "ProPainter")
FFMPEG_CANDIDATES = [
    os.path.join(HERE, "ffmpeg.exe"),
    r"F:\UVR5\Ultimate Vocal Remover\ffmpeg.exe",
    r"C:\ffmpeg\bin\ffmpeg.exe",
]
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def find_ffmpeg():
    p = os.environ.get("FFMPEG")
    if p and os.path.exists(p):
        return p
    for c in FFMPEG_CANDIDATES:
        if os.path.exists(c):
            return c
    w = shutil.which("ffmpeg")
    return w


def probe(ffmpeg, path):
    import re as _re
    r = subprocess.run([ffmpeg, "-hide_banner", "-i", path],
                       capture_output=True, text=True, errors="replace",
                       creationflags=CREATE_NO_WINDOW)
    txt = r.stderr
    dur = 0.0
    m = _re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", txt)
    if m:
        dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    w = h = 0
    for line in txt.splitlines():
        if "Video:" not in line:
            continue
        mm = _re.search(r"[,\s](\d{2,5})x(\d{2,5})", line)
        if mm:
            w, h = int(mm.group(1)), int(mm.group(2))
        break
    return w, h, dur


def _make_feather(w, h, path, edge=20):
    """生成羽化用的灰度图：中间全白、四周 edge 像素线性衰减到黑。

    贴回时用它做 alpha，修复块的边缘就不会有硬接缝。
    """
    from PIL import Image, ImageDraw, ImageFilter
    im = Image.new("L", (w, h), 255)
    d = ImageDraw.Draw(im)
    for i in range(edge):
        v = int(255 * i / edge)
        d.rectangle([i, i, w - 1 - i, h - 1 - i], outline=v, width=1)
    im = im.filter(ImageFilter.GaussianBlur(edge / 3))
    im.save(path)


def _expand_window(box, iw, ih):
    """水印框 → 实际送 ProPainter 的裁剪窗口（四周留上下文）。"""
    x1, y1, x2, y2 = box
    ww, wh = x2 - x1, y2 - y1
    pad = int(max(32, min(160, max(ww, wh) * 0.4)))
    cx = max(0, x1 - pad); cy = max(0, y1 - pad)
    cw = min(iw - cx, ww + pad * 2); ch = min(ih - cy, wh + pad * 2)
    cw -= cw % 2
    ch -= ch % 2
    return (cx, cy, cx + cw, cy + ch)


def cluster_boxes(boxes, iw, ih):
    """多个水印框按处理窗口是否重叠聚类，返回 [[box, ...], ...]。

    近邻或重叠的框合到同一个窗口；远距离的框必须拆成独立窗口分别送 ProPainter
    —— 把所有框的并集当成一个大窗口，就等于退回整帧推理，速度优势直接没了。
    这里反复合并，直到没有任何两组的裁剪窗口相交。
    """
    def union(bs):
        return (min(b[0] for b in bs), min(b[1] for b in bs),
                max(b[2] for b in bs), max(b[3] for b in bs))

    clusters = [[b] for b in boxes]
    merged = True
    while merged and len(clusters) > 1:
        merged = False
        for i in range(len(clusters)):
            for j in range(i + 1, len(clusters)):
                a = _expand_window(union(clusters[i]), iw, ih)
                b = _expand_window(union(clusters[j]), iw, ih)
                if a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]:
                    clusters[i] = clusters[i] + clusters[j]
                    del clusters[j]
                    merged = True
                    break
            if merged:
                break
    return clusters


def plan_jobs(boxes, iw, ih):
    """带时间段的框 → 任务列表 [(t0, t1, [cluster boxes]), ...]。

    时间轴按所有框的起止点切成区间；区间内活跃（覆盖整段）的框照
    cluster_boxes 聚类；相邻且同一组的区间合并，避免把同一个窗口切成很多段。
    """
    if not boxes:
        return []
    pts = sorted(set([float(b[4]) for b in boxes] + [float(b[5]) for b in boxes]))
    jobs = []   # [t0, t1, key, cluster]
    for k in range(len(pts) - 1):
        a, b = pts[k], pts[k + 1]
        if b - a <= 1e-6:
            continue
        active = [bx for bx in boxes
                  if float(bx[4]) <= a + 1e-9 and float(bx[5]) >= b - 1e-9]
        if not active:
            continue
        for cl in cluster_boxes(active, iw, ih):
            key = tuple(sorted(tuple(x[:4]) for x in cl))
            if jobs and jobs[-1][2] == key and abs(jobs[-1][1] - a) < 1e-6:
                jobs[-1][1] = b
            else:
                jobs.append([a, b, key, cl])
    return [(t0, t1, cl) for (t0, t1, _k, cl) in jobs]


def has_audio(ffmpeg, path):
    """原视频有没有音轨（读 ffmpeg -i 的 stderr）。"""
    r = subprocess.run([ffmpeg, "-hide_banner", "-i", path],
                       capture_output=True, text=True, errors="replace",
                       creationflags=CREATE_NO_WINDOW)
    return "Audio:" in r.stderr


# 显存档位：resize_ratio 越小越省显存（质量也略降）；subvideo_length 是分段长度
PRESETS = {
    "高画质": dict(resize=1.0, subvideo=80),
    "平衡":   dict(resize=1.0, subvideo=40),
    "省显存": dict(resize=0.75, subvideo=24),
}
BIG_WINDOW_PX = 600_000   # 裁剪窗口面积超过就自动降 subvideo_length


def preset_params(name, cw, ch):
    """显存档位 + 窗口尺寸 → (resize_ratio, subvideo_length)。

    窗口太大（比如 4K 片子里一大块水印）时自动把 subvideo_length 压到 30 以下防 OOM。
    """
    p = PRESETS.get(name, PRESETS["高画质"])
    sub = int(p["subvideo"])
    if cw * ch > BIG_WINDOW_PX:
        sub = min(sub, 30)
    return float(p["resize"]), sub


def preview_plan(cur_time, dur, boxes, vw, vh, pad=8):
    """2 秒试修的窗口 + 裁到窗口内的框（时间相对窗口起点）。

    窗口：[cur_time-1, cur_time+1]，夹在 [0, dur]；片长短于 2 秒就整段。
    返回 (t0, t1, [(x1,y1,x2,y2,a,b), …])；窗口内没框就是空列表。
    """
    dur = float(dur or 0.0)
    if dur <= 2.0:
        t0, t1 = 0.0, dur
    else:
        t0 = max(0.0, min(float(cur_time) - 1.0, dur - 2.0))
        t1 = min(dur, t0 + 2.0)
    pb = []
    for (x1, y1, x2, y2, bt0, bt1) in boxes:
        a = max(float(bt0), t0) - t0
        b = min(float(bt1), t1) - t0
        if b - a < 0.04:
            continue
        pb.append((max(0, x1 - pad), max(0, y1 - pad),
                   min(vw, x2 + pad), min(vh, y2 + pad), a, b))
    return t0, t1, pb


def _fmt_sec(sec):
    """秒数 → “1 分 23 秒” 这种好读的格式。"""
    sec = int(max(0, round(sec)))
    if sec < 60:
        return f"{sec} 秒"
    m, s = divmod(sec, 60)
    if m < 60:
        return f"{m} 分 {s:02d} 秒"
    h, m = divmod(m, 60)
    return f"{h} 小时 {m:02d} 分"


class App(tk.Tk):
    def __init__(self):
        # DPI 感知必须在建窗口之前设。只放在 __main__ 里的话，
        # 被别的脚本 import 后 new App() 就不生效，窗口会被系统拉伸、内容溢出。
        try:
            from ctypes import windll
            windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
        super().__init__()
        self.title("视频去水印 · ProPainter")
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        self.geometry(f"{min(1180, int(sw*0.8))}x{min(900, int(sh*0.8))}")
        self.minsize(900, 640)

        self.video = tk.StringVar()
        self.info_txt = tk.StringVar(value="未选视频")
        self.region_txt = tk.StringVar(value="在画面上拖框把水印圈住（可框多处）")
        self.status = tk.StringVar(value="就绪")
        self.sel_txt = tk.StringVar(value="选中框：无（在画面上点框可选中）")
        self.preset = tk.StringVar(value="高画质")

        self.vw = self.vh = 0
        self.dur = 0.0
        self.frame_img = None       # 原始尺寸的预览帧
        self._photo = None
        self.scale = 1.0
        self.boxes = []             # [(x1,y1,x2,y2,t0,t1), …] 原图坐标 + 生效时间段
        self.sel = None             # 选中的框下标（改时段/删除作用于它；默认最新那个）
        self.cur_time = 0.0         # 时间轴当前定位（秒）
        self._seek_job = None
        self._drag = None
        self._rect_id = None
        self._proc = None
        self._running = False
        self._cancel = False
        self._got_real = False
        self._fake_pct = 0
        self._t0 = 0.0
        self._q = queue.Queue()

        self._build()
        self.after(80, self._pump)

    # ---------------------------------------------------------- 界面
    def _build(self):
        root = ttk.Frame(self, padding=12)
        root.pack(fill="both", expand=True)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(2, weight=1)

        # 视频
        top = ttk.Frame(root)
        top.grid(row=0, column=0, sticky="ew")
        top.columnconfigure(1, weight=1)
        ttk.Label(top, text="视频").grid(row=0, column=0, padx=(0, 6))
        ttk.Entry(top, textvariable=self.video).grid(row=0, column=1, sticky="ew")
        ttk.Button(top, text="选择…", command=self.pick_video, width=8).grid(row=0, column=2, padx=6)
        ttk.Label(top, textvariable=self.info_txt, foreground="#666").grid(row=0, column=3, sticky="w")

        # 预览
        pv = ttk.Frame(root)
        pv.grid(row=2, column=0, sticky="nsew", pady=(10, 0))
        pv.rowconfigure(0, weight=1)
        pv.columnconfigure(0, weight=1)
        self.canvas = tk.Canvas(pv, bg="#101014", highlightthickness=0, cursor="crosshair")
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.canvas.bind("<Button-1>", self._drag_start)
        self.canvas.bind("<B1-Motion>", self._drag_move)
        self.canvas.bind("<ButtonRelease-1>", self._drag_end)

        # 时间轴：拖动跳帧，看哪一帧的构图
        tbar = ttk.Frame(pv)
        tbar.grid(row=1, column=0, sticky="ew", pady=(4, 0))
        tbar.columnconfigure(0, weight=1)
        self.time_var = tk.DoubleVar(value=0.0)
        self.time_scale = ttk.Scale(tbar, from_=0.0, to=1.0, variable=self.time_var,
                                    command=self._on_time_slide)
        self.time_scale.grid(row=0, column=0, sticky="ew")
        self.time_txt = tk.StringVar(value="0.00 s")
        ttk.Label(tbar, textvariable=self.time_txt, width=8).grid(row=0, column=1, padx=(8, 0))

        # 区域 + 选项
        cfg = ttk.LabelFrame(root, text="水印区域", padding=8)
        cfg.grid(row=3, column=0, sticky="ew", pady=(10, 0))
        cfg.columnconfigure(1, weight=1)
        ttk.Label(cfg, textvariable=self.region_txt).grid(row=0, column=0, columnspan=4, sticky="w")
        ttk.Button(cfg, text="撤销上一个", command=self.undo_box, width=11).grid(
            row=0, column=4, sticky="e")
        ttk.Button(cfg, text="删除选中", command=self.del_box, width=9).grid(
            row=0, column=5, sticky="e", padx=(6, 0))
        ttk.Button(cfg, text="清除全部", command=self.clear_box, width=10).grid(
            row=0, column=6, sticky="e", padx=(6, 0))

        # 选中框的生效时段（默认全片；用时间轴定位后一键改成 从/到 当前帧）
        tbox = ttk.Frame(cfg)
        tbox.grid(row=1, column=0, columnspan=7, sticky="w", pady=(8, 0))
        ttk.Label(tbox, textvariable=self.sel_txt, foreground="#666").pack(side="left")
        ttk.Button(tbox, text="起点 = 当前帧", command=self._box_start_here, width=13).pack(
            side="left", padx=(6, 0))
        ttk.Button(tbox, text="终点 = 当前帧", command=self._box_end_here, width=13).pack(
            side="left", padx=(6, 0))
        ttk.Button(tbox, text="恢复全片", command=self._box_full_range, width=10).pack(
            side="left", padx=(6, 0))
        ttk.Label(tbox, text="  显存档位：", foreground="#666").pack(side="left")
        self.preset_box = ttk.Combobox(tbox, textvariable=self.preset, values=list(PRESETS),
                                       width=7, state="readonly")
        self.preset_box.pack(side="left")

        ttk.Label(cfg, text="半分辨率重建 · 处理速度约 1.4 秒/帧",
                  foreground="#666").grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))

        self.btn_go = ttk.Button(cfg, text="开始处理", command=self.start, width=13)
        self.btn_go.grid(row=2, column=4, sticky="e", pady=(8, 0))
        self.btn_cancel = ttk.Button(cfg, text="取消", command=self.cancel_run, width=8,
                                     state="disabled")
        self.btn_cancel.grid(row=2, column=5, sticky="e", pady=(8, 0), padx=(6, 0))
        self.btn_preview = ttk.Button(cfg, text="试修 2 秒", command=self.preview_fix, width=11)
        self.btn_preview.grid(row=2, column=3, sticky="e", pady=(8, 0), padx=(0, 6))
        self.pbar = ttk.Progressbar(cfg, mode="determinate", maximum=100)
        self.pbar.grid(row=3, column=0, columnspan=4, sticky="ew", pady=(10, 0), padx=(0, 8))
        ttk.Label(cfg, textvariable=self.status, foreground="#666").grid(
            row=3, column=4, sticky="e", pady=(10, 0))

        # 日志
        lf = ttk.LabelFrame(root, text="日志", padding=6)
        lf.grid(row=4, column=0, sticky="ew", pady=(10, 0))
        self.logbox = tk.Text(lf, height=7, font=("Consolas", 9), state="disabled",
                              bg="#1b1b21", fg="#b8b8c4", relief="flat",
                              insertbackground="#fff", wrap="word")
        self.logbox.pack(fill="both", expand=True)

    def log(self, s):
        self.logbox.configure(state="normal")
        self.logbox.insert("end", s.rstrip() + "\n")
        self.logbox.see("end")
        self.logbox.configure(state="disabled")

    # ---------------------------------------------------------- 视频
    def pick_video(self):
        p = filedialog.askopenfilename(
            title="选视频",
            filetypes=[("视频", "*.mp4 *.mov *.mkv *.avi *.webm"), ("全部", "*.*")])
        if not p:
            return
        ff = find_ffmpeg()
        if not ff:
            messagebox.showerror("没 ffmpeg", "找不到 ffmpeg.exe")
            return
        self.video.set(p)
        self.vw, self.vh, self.dur = probe(ff, p)
        if not self.vw:
            messagebox.showerror("读不了", "这个文件读不出画面尺寸")
            return
        self.info_txt.set(f"{self.vw}×{self.vh}  {self.dur:.1f} 秒")
        self.boxes = []
        self.region_txt.set("在画面上拖框把水印圈住（可框多处）")
        self.time_scale.configure(to=max(0.01, self.dur or 1.0))
        self._load_preview()

    def _load_preview(self):
        # 取 1/3 处的帧，避开片头黑场
        t = max(0.5, self.dur / 3) if self.dur else 0.0
        if self.dur:
            t = min(t, max(0.0, self.dur - 0.05))
        self.time_var.set(t)
        self._load_frame(t)

    def _on_time_slide(self, value=None):
        if self.frame_img is None or not self.video.get():
            return
        try:
            t = float(self.time_var.get())
        except Exception:
            return
        self.time_txt.set(f"{t:.2f} s")
        if self._seek_job:
            try:
                self.after_cancel(self._seek_job)
            except Exception:
                pass
        # 拖动时 120ms 防抖，避免一拖动就发十几条 ffmpeg
        self._seek_job = self.after(120, lambda: self._load_frame(t))

    def _load_frame(self, t):
        self._seek_job = None
        ff = find_ffmpeg()
        v = self.video.get()
        if not ff or not v:
            return
        tmp = os.path.join(tempfile.gettempdir(), "dw_preview.png")
        subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y",
                        "-ss", f"{t:.3f}", "-i", v, "-frames:v", "1", tmp],
                       creationflags=CREATE_NO_WINDOW)
        if not os.path.exists(tmp):
            return
        self.frame_img = Image.open(tmp).convert("RGB")
        try:
            os.remove(tmp)
        except OSError:
            pass
        self.cur_time = t
        self.time_txt.set(f"{t:.2f} s")
        self._redraw()

    def _redraw(self):
        if self.frame_img is None:
            return
        cw = max(200, self.canvas.winfo_width())
        ch = max(150, self.canvas.winfo_height())
        iw, ih = self.frame_img.size
        self.scale = min(cw / iw, ch / ih)
        disp = self.frame_img.resize((max(1, int(iw * self.scale)),
                                      max(1, int(ih * self.scale))), Image.LANCZOS)
        self._photo = ImageTk.PhotoImage(disp)
        self.canvas.delete("all")
        ox = (cw - disp.width) // 2
        oy = (ch - disp.height) // 2
        self._ox, self._oy = ox, oy
        self.canvas.create_image(ox, oy, image=self._photo, anchor="nw")
        self._rect_id = None
        for n, (x1, y1, x2, y2, t0, t1) in enumerate(self.boxes, 1):
            active = t0 - 1e-6 <= self.cur_time <= t1 + 1e-6
            if self.sel == n - 1:
                col, wd = "#fbbf24", 3          # 选中：橙黄粗框
            else:
                col, wd = (("#4ade80" if active else "#8b93a1"), 2)
            self.canvas.create_rectangle(
                ox + x1 * self.scale, oy + y1 * self.scale,
                ox + x2 * self.scale, oy + y2 * self.scale,
                outline=col, width=wd)
            self.canvas.create_text(
                ox + x1 * self.scale + 4, oy + y1 * self.scale + 3, anchor="nw",
                text=str(n), fill=col, font=("Consolas", 10, "bold"))

    # ---------------------------------------------------------- 框选
    def _to_img(self, ev):
        x = (ev.x - self._ox) / self.scale
        y = (ev.y - self._oy) / self.scale
        return (max(0, min(self.vw, x)), max(0, min(self.vh, y)))

    def _drag_start(self, ev):
        if self.frame_img is None:
            return
        self._drag = self._to_img(ev)
        self.canvas.delete("sel")

    def _drag_move(self, ev):
        if not self._drag or self.frame_img is None:
            return
        x, y = self._to_img(ev)
        self.canvas.delete("sel")
        self.canvas.create_rectangle(
            self._ox + self._drag[0] * self.scale, self._oy + self._drag[1] * self.scale,
            self._ox + x * self.scale, self._oy + y * self.scale,
            outline="#4ade80", width=2, tags="sel")

    def _drag_end(self, ev):
        if not self._drag or self.frame_img is None:
            return
        x, y = self._to_img(ev)
        x1, x2 = sorted((self._drag[0], x))
        y1, y2 = sorted((self._drag[1], y))
        if x2 - x1 < 4 or y2 - y1 < 4:
            # 点了一下（没拖动）：如果点在某框里 → 选中它（供改时段/删除）
            px, py = self._drag
            for i in range(len(self.boxes) - 1, -1, -1):
                bx1, by1, bx2, by2 = self.boxes[i][:4]
                if bx1 <= px <= bx2 and by1 <= py <= by2:
                    self.sel = i
                    break
            self._drag = None
            self._update_region_text()
            self._redraw()
            return
        self.boxes.append((int(x1), int(y1), int(x2), int(y2),
                           0.0, float(self.dur or 0.0)))
        self.sel = len(self.boxes) - 1
        self._drag = None
        self._update_region_text()
        self._redraw()

    def _update_region_text(self):
        if not self.boxes:
            self.sel = None
            self.region_txt.set("在画面上拖框把水印圈住（可框多处）")
            self.sel_txt.set("选中框：无（在画面上点框可选中）")
            return
        if self.sel is None or not (0 <= self.sel < len(self.boxes)):
            self.sel = len(self.boxes) - 1
        parts = []
        for i, (x1, y1, x2, y2, t0, t1) in enumerate(self.boxes, 1):
            mark = "▶" if i - 1 == self.sel else ""
            parts.append(f"{mark}#{i} {x2-x1}×{y2-y1} @({x1},{y1}) {t0:.1f}–{t1:.1f}s")
        self.region_txt.set(f"已框 {len(self.boxes)} 处：" + "   ".join(parts))
        self.sel_txt.set(f"选中 #{self.sel + 1} 的生效时段：")

    def _sel_index(self):
        if not self.boxes:
            self.sel = None
            return None
        if self.sel is None or not (0 <= self.sel < len(self.boxes)):
            self.sel = len(self.boxes) - 1
        return self.sel

    # ---- 选中框的生效时段：从/到 当前时间轴位置
    def _box_start_here(self):
        i = self._sel_index()
        if i is None:
            return
        x1, y1, x2, y2, t0, t1 = self.boxes[i]
        t = min(max(0.0, self.cur_time), self.dur or 0.0)
        if t >= t1 - 1e-3:
            t1 = float(self.dur or 0.0)
        self.boxes[i] = (x1, y1, x2, y2, t, t1)
        self._update_region_text()
        self._redraw()

    def _box_end_here(self):
        i = self._sel_index()
        if i is None:
            return
        x1, y1, x2, y2, t0, t1 = self.boxes[i]
        t = min(max(0.0, self.cur_time), self.dur or 0.0)
        if t <= t0 + 1e-3:
            t0 = 0.0
        self.boxes[i] = (x1, y1, x2, y2, t0, t)
        self._update_region_text()
        self._redraw()

    def _box_full_range(self):
        i = self._sel_index()
        if i is None:
            return
        x1, y1, x2, y2, t0, t1 = self.boxes[i]
        self.boxes[i] = (x1, y1, x2, y2, 0.0, float(self.dur or 0.0))
        self._update_region_text()
        self._redraw()

    def undo_box(self):
        if self.boxes:
            self.boxes.pop()
            self.sel = len(self.boxes) - 1 if self.boxes else None
            self._update_region_text()
            self._redraw()

    def del_box(self):
        i = self._sel_index()
        if i is None:
            return
        self.boxes.pop(i)
        self.sel = min(i, len(self.boxes) - 1) if self.boxes else None
        self._update_region_text()
        self._redraw()

    def clear_box(self):
        self.boxes = []
        self.sel = None
        self._update_region_text()
        self._redraw()

    # ---------------------------------------------------------- 处理
    def start(self):
        if self._running:
            return
        v = self.video.get()
        if not v or not os.path.exists(v):
            messagebox.showwarning("先选视频", "选一个视频文件")
            return
        if not self.boxes:
            messagebox.showwarning("先框选", "在预览画面上拖框，把水印圈住（可框多处）")
            return
        if not os.path.isdir(PROPAINTER):
            messagebox.showerror("缺 ProPainter", f"找不到 {PROPAINTER}")
            return

        pad = 8
        boxes = []
        for (x1, y1, x2, y2, t0, t1) in self.boxes:
            t0 = min(max(0.0, float(t0)), self.dur)
            t1 = min(max(0.0, float(t1)), self.dur)
            if t1 - t0 < 0.04:                     # 时段退化就按全片算
                t1 = float(self.dur)
                t0 = 0.0
            boxes.append((max(0, x1 - pad), max(0, y1 - pad),
                          min(self.vw, x2 + pad), min(self.vh, y2 + pad), t0, t1))

        # 先看有没有别的任务在跑 —— 两个一起抢显存是最常见的卡死原因
        others = self._other_running()
        if others:
            if messagebox.askyesno(
                    "已经有任务在跑",
                    f"检测到 {len(others)} 个 ProPainter 进程还在运行"
                    f"（PID {', '.join(map(str, others))}）。" + chr(10) + chr(10)
                    + "两个任务各占 3~4 GB 显存，8 GB 显卡会被挤爆，"
                    + "两边都会卡在「加载模型」不动。" + chr(10) + chr(10)
                    + "要把它们杀掉、用这次的参数重新开始吗？"):
                for pid in others:
                    try:
                        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                                       capture_output=True, creationflags=CREATE_NO_WINDOW,
                                       timeout=10)
                    except Exception:
                        pass
                time.sleep(2)
                self.log(f"已清掉 {len(others)} 个残留任务")
            else:
                return

        # 显存不够会让 ProPainter 退到内存交换，慢十倍且看起来像卡死，
        # 先查一下，不藏着
        free_mb = self._gpu_free_mb()
        if free_mb is not None and free_mb < 2500:
            if not messagebox.askyesno(
                    "显存不太够",
                    f"当前只剩 {free_mb} MB 可用显存，ProPainter 大约需要 3 GB。" + chr(10) + chr(10)
                    + "显存不够时会退到内存交换，处理会慢十倍以上，看起来像卡死。" + chr(10) + chr(10)
                    + "建议先关掉占显存的程序（NVIDIA Broadcast、动态壁纸、游戏）。" + chr(10) + chr(10)
                    + "仍然继续？"):
                return

        # 工作目录放在工具目录的 _tmp 下：ProPainter 处理时会往这里写拆帧的 PNG，
        # 4 分钟素材能吃到 6~12 GB。F 盘空间够，而 C 盘经常很紧。
        base_dir = os.path.join(HERE, "_tmp")
        os.makedirs(base_dir, exist_ok=True)
        work = tempfile.mkdtemp(prefix="dw_", dir=base_dir)

        outdir = os.path.dirname(v)
        base = os.path.splitext(os.path.basename(v))[0]
        final = self._resolve_output(os.path.join(outdir, base + "_clean.mp4"))
        if final is None:
            self.status.set("已取消")
            return

        self._running = True
        self._cancel = False
        self._got_real = False
        self.btn_go.configure(state="disabled")
        self.btn_cancel.configure(state="normal")
        # 前 30~60 秒在加载 189 MB 模型，没有任何输出，必须给点反馈。
        # 注意不能用 pbar.start()（不确定模式）：它的动画回调和主循环抢 CPU，
        # 实测把整个处理拖慢一倍，而且会干扰后面的真实进度值。
        # 这里改成自己每 300ms 往上爬 1%，爬到 45% 就停住等真实进度。
        self.pbar.configure(mode="determinate", value=0)
        self._fake_pct = 0
        self._t0 = time.time()
        self.status.set("加载模型中…")
        self._fake_tick()
        self.log(f"共框 {len(boxes)} 处水印")
        self.log("首次运行要加载 ProPainter 模型（189 MB），约 30~60 秒没有进度输出，属正常")
        self.log("之后处理每帧约 1.4 秒，5 秒素材总共 40~80 秒")
        self.log(f"工作目录 {work}")

        def work_fn():
            try:
                self._run_propainter(v, work, final, boxes)
            except Exception:
                self._q.put(("err", traceback.format_exc()))
            finally:
                shutil.rmtree(work, ignore_errors=True)

        threading.Thread(target=work_fn, daemon=True).start()

    def _resolve_output(self, path):
        """同名文件不静默覆盖。

        shutil.copy2 默认直接盖掉，改个参数重跑一次就把上次的成果吃了，
        而且没有任何提示 —— 和字幕工具那边踩过的是同一个坑。
        """
        if not os.path.exists(path):
            return path
        ans = messagebox.askyesnocancel(
            "已经有同名文件",
            os.path.basename(path) + chr(10) + chr(10)
            + "「是」覆盖它" + chr(10)
            + "「否」自动改个名（加 _2、_3），旧的不动" + chr(10)
            + "「取消」先不处理")
        if ans is None:
            return None
        if ans:
            self.log(f"[提示] 将覆盖 {os.path.basename(path)}")
            return path
        base, ext = os.path.splitext(path)
        n = 2
        while os.path.exists(f"{base}_{n}{ext}"):
            n += 1
        new = f"{base}_{n}{ext}"
        self.log(f"[提示] 改名输出 {os.path.basename(new)}")
        return new

    def _other_running(self):
        """找有没有别的 ProPainter 进程在跑。

        这个必须查：用户关掉窗口重开时，旧任务不会自己死，
        两个任务各占 3~4 GB 显存，直接把 8 GB 卡挤爆，
        表现是两边都卡成"加载模型中"不动。
        """
        pids = []
        try:
            r = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "Get-CimInstance Win32_Process -Filter \"Name='python.exe' or Name='pythonw.exe'\" "
                 "| Where-Object { $_.CommandLine -like '*inference_propainter*' } "
                 "| Select-Object -ExpandProperty ProcessId"],
                capture_output=True, text=True, timeout=15,
                creationflags=CREATE_NO_WINDOW)
            for line in (r.stdout or "").splitlines():
                line = line.strip()
                if line.isdigit():
                    pids.append(int(line))
        except Exception:
            pass
        return pids

    def _gpu_free_mb(self):
        """查可用显存（MB）。查不到返回 None。"""
        try:
            r = subprocess.run(
                ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=8,
                creationflags=CREATE_NO_WINDOW)
            if r.returncode == 0:
                return int(r.stdout.strip().splitlines()[0])
        except Exception:
            pass
        return None

    def _fake_tick(self):
        """加载阶段的占位进度。真实进度一出现就让它退休。"""
        if not self._running or self._got_real:
            return
        self._fake_pct = min(45, self._fake_pct + 1)
        self.pbar.configure(value=self._fake_pct)
        el = int(time.time() - self._t0)
        self.status.set(f"加载模型中… 已等 {el} 秒")
        self.after(300, self._fake_tick)

    def _run_propainter(self, video, work, final, boxes, done_tag="done"):
        """只把水印周围一小块送去修复，处理完贴回原片。

        ProPainter 是整帧处理：水印才 270×97，却要为它算 1920×1102，
        96% 的算力白费，而且 8 GB 显存扛不住整帧，会退到内存交换 ——
        实测 1920×1102 的 5.9 秒素材跑 30 分钟。裁窗后面积缩到 1/25，
        速度快 10~20 倍。

        多个框：按「裁剪窗口是否相交」聚类 —— 近的合一个窗，远的各自独立
        开窗依次处理；千万别合成一个大外接矩形（等于整帧推理）。
        """
        py = sys.executable
        if py.lower().endswith("pythonw.exe"):
            alt = py[:-len("pythonw.exe")] + "python.exe"
            if os.path.exists(alt):
                py = alt

        local = os.path.join(work, "input.mp4")
        self._q.put(("log", "正在复制素材到工作目录…"))
        shutil.copy2(video, local)

        iw, ih = self.vw, self.vh
        jobs = plan_jobs(boxes, iw, ih)
        n = len(jobs)
        self._q.put(("log", f"共 {len(boxes)} 个框 → {n} 个任务（按时间段 + 窗口聚类）"))

        cur = local
        for ji, (t0, t1, cluster) in enumerate(jobs):
            cur = self._process_cluster(py, cur, work, cluster, ji, n, t0, t1)
            if cur is None:
                return

        ff = find_ffmpeg()
        if has_audio(ff, video):
            self._q.put(("log", "合回原声（无损 copy）…"))
            base = [ff, "-hide_banner", "-loglevel", "error", "-y",
                    "-i", cur, "-i", video,
                    "-map", "0:v:0", "-map", "1:a:0?",
                    "-c:v", "copy", "-shortest"]
            r = subprocess.run(base + ["-c:a", "copy", final],
                               capture_output=True, creationflags=CREATE_NO_WINDOW)
            if r.returncode != 0:
                self._q.put(("log", "原音轨封装不进 MP4，改成 aac 192k 重编码"))
                r = subprocess.run(base + ["-c:a", "aac", "-b:a", "192k", final],
                                   capture_output=True, creationflags=CREATE_NO_WINDOW)
                if r.returncode != 0:
                    self._q.put(("err", "合回原声失败：" +
                                 (r.stderr or b"").decode("utf-8", "replace")[-400:]))
                    return
        else:
            self._q.put(("log", "原视频没有音轨，直接输出画面"))
            shutil.copy2(cur, final)

        self._q.put((done_tag, final))

    def _process_cluster(self, py, cur, work, cluster, ci, n, t0=0.0, t1=None):
        """处理一个时间段 + 裁剪窗口（可含多个近邻框），返回贴回后的视频路径。"""
        if t1 is None:
            t1 = float(self.dur or 0.0)
        full = (t0 <= 1e-6 and t1 >= float(self.dur or 0.0) - 1e-3)
        x1 = min(b[0] for b in cluster); y1 = min(b[1] for b in cluster)
        x2 = max(b[2] for b in cluster); y2 = max(b[3] for b in cluster)
        ww, wh = x2 - x1, y2 - y1
        pad = int(max(32, min(160, max(ww, wh) * 0.4)))
        cx = max(0, x1 - pad); cy = max(0, y1 - pad)
        cw = min(self.vw - cx, ww + pad * 2); ch = min(self.vh - cy, wh + pad * 2)
        cw -= cw % 2
        ch -= ch % 2

        cropped = os.path.join(work, f"crop_{ci}.mp4")
        cut = [find_ffmpeg(), "-hide_banner", "-loglevel", "error", "-y"]
        if not full:
            cut += ["-ss", f"{t0:.3f}", "-t", f"{max(0.04, t1 - t0):.3f}"]
        cut += ["-i", cur, "-vf", f"crop={cw}:{ch}:{cx}:{cy}", "-an", cropped]
        r = subprocess.run(cut, capture_output=True, creationflags=CREATE_NO_WINDOW)
        if r.returncode != 0:
            self._q.put(("err", "裁剪失败：" + (r.stderr or b"").decode("utf-8", "replace")[-300:]))
            return None
        span = "" if full else f" · 只处理 {t0:.1f}–{t1:.1f}s"
        self._q.put(("log", f"[窗口 {ci+1}/{n}] 只处理水印周围 {cw}×{ch}（原画面 {self.vw}×{self.vh}）{span}"))

        # 小图里的 mask：窗口内的每个水印框都涂白
        m = Image.new("L", (cw, ch), 0)
        from PIL import ImageDraw
        d = ImageDraw.Draw(m)
        for b in cluster:
            bx1, by1, bx2, by2 = b[:4]
            d.rectangle([max(0, bx1 - cx), max(0, by1 - cy),
                         min(cw, bx2 - cx) - 1, min(ch, by2 - cy) - 1], fill=255)
        small_mask = os.path.join(work, f"mask_{ci}.png")
        m.save(small_mask)

        name = os.path.splitext(os.path.basename(cropped))[0]
        shutil.rmtree(os.path.join(PROPAINTER, "results", name), ignore_errors=True)

        resize, sub = preset_params(self.preset.get(), cw, ch)
        if cw * ch > BIG_WINDOW_PX:
            self._q.put(("log", f"窗口 {cw}×{ch} 较大 → subvideo_length 自动压到 {sub}"))
        cmd = [py, "-u", "inference_propainter.py",
               "--video", cropped, "--mask", small_mask, "--fp16",
               "--resize_ratio", f"{resize}", "--subvideo_length", str(sub)]
        self._q.put(("log", f"命令（{self.preset.get()}）: " + " ".join(cmd)))

        env = dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        ff = find_ffmpeg()
        if ff:
            env["PATH"] = os.path.dirname(ff) + os.pathsep + env.get("PATH", "")

        self._proc = subprocess.Popen(
            cmd, cwd=PROPAINTER, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=False, env=env, creationflags=CREATE_NO_WINDOW)

        buf = ""
        pct_re = re.compile(r"(\d+)%\|")
        blk_re = re.compile(r"\| (\d+)/(\d+) \[")
        last = -1
        while True:
            if self._cancel:
                self._kill_proc()
                break
            ch_ = self._proc.stdout.read(1)
            if not ch_:
                break
            c = ch_.decode("utf-8", "replace")
            if c == chr(13) or c == chr(10):
                if buf.strip():
                    mb = blk_re.search(buf)
                    mp = pct_re.search(buf)
                    pct = None
                    if mb:
                        pct = int(mb.group(1)) / max(1, int(mb.group(2))) * 100
                    elif mp:
                        pct = float(mp.group(1))
                    if pct is not None:
                        overall = (ci + pct / 100.0) / n * 100.0
                        if abs(overall - last) >= 1:
                            last = overall
                            self._q.put(("prog", overall))
                buf = ""
            else:
                buf += c

        proc = self._proc
        rc = proc.wait() if proc is not None else -1
        self._proc = None
        if self._cancel:
            self._q.put(("done", None))
            return None
        if rc != 0:
            self._q.put(("err", f"ProPainter 退出码 {rc}"))
            return None

        res = os.path.join(PROPAINTER, "results", name, "inpaint_out.mp4")
        if not os.path.exists(res):
            self._q.put(("err", f"找不到输出 {res}"))
            return None

        # 贴回当前视频：小图叠回 (cx, cy)，边缘 20px 羽化防接缝
        self._q.put(("log", "贴回原画面（边缘羽化）…"))
        feather = os.path.join(work, f"feather_{ci}.png")
        _make_feather(cw, ch, feather, edge=20)

        step = os.path.join(work, f"step_{ci}.mp4")
        # 只在该任务的时间窗内叠（setpts 把结果流平移到 t0，enable 到 t1 截止）；
        # 中间步骤用 crf 14 近无损，多窗口连续贴回不至于越贴越糊。
        fc = (f"[1:v]scale={cw}:{ch},setsar=1,setpts=PTS+{t0:.3f}/TB[fg];"
              f"[2:v]format=gray,scale={cw}:{ch}[ma];"
              f"[fg][ma]alphamerge[al];"
              f"[0:v][al]overlay={cx}:{cy}:format=auto:enable='between(t,{t0:.3f},{t1:.3f})':eof_action=pass[v]")
        r = subprocess.run(
            [find_ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
             "-i", cur, "-i", res, "-loop", "1", "-i", feather,
             "-filter_complex", fc, "-map", "[v]",
             "-c:v", "libx264", "-crf", "14", "-preset", "medium",
             "-pix_fmt", "yuv420p", "-an", step],
            capture_output=True, creationflags=CREATE_NO_WINDOW)
        if r.returncode != 0:
            self._q.put(("err", "贴回失败：" + (r.stderr or b"").decode("utf-8", "replace")[-400:]))
            return None
        return step

    def _pump(self):
        try:
            while True:
                item = self._q.get_nowait()
                k = item[0]
                if k == "log":
                    self.log(item[1])
                elif k == "prog":
                    self._got_real = True
                    self.pbar.configure(value=item[1])
                    el = time.time() - self._t0
                    eta = el / item[1] * (100 - item[1]) if item[1] >= 1 else 0.0
                    self.status.set(f"处理中 {item[1]:.0f}% · 剩约 {_fmt_sec(eta)}")
                elif k == "done":
                    self._running = False
                    self.btn_go.configure(state="normal")
                    self.btn_cancel.configure(state="disabled")
                    if item[1]:
                        self.pbar.configure(value=100)
                        self.status.set("完成")
                        self.log(f"输出: {item[1]}")
                        if messagebox.askyesno("完成", f"{os.path.basename(item[1])}\n\n打开所在文件夹？"):
                            os.startfile(os.path.dirname(item[1]))
                    else:
                        self.status.set("已取消")
                elif k == "preview_done":
                    self._running = False
                    self.btn_go.configure(state="normal")
                    self.btn_cancel.configure(state="disabled")
                    self.pbar.configure(value=100)
                    self.status.set("试修完成（已打开预览）")
                    self.log(f"试修输出: {item[1]}")
                    try:
                        os.startfile(item[1])
                    except Exception:
                        pass
                elif k == "err":
                    self._running = False
                    self.btn_go.configure(state="normal")
                    self.btn_cancel.configure(state="disabled")
                    self.pbar.configure(mode="determinate", value=0)
                    self.status.set("出错")
                    self.log(item[1])
                    messagebox.showerror("失败", item[1].strip().splitlines()[-1][:300])
        except queue.Empty:
            pass
        self.after(100, self._pump)

    def cancel_run(self):
        """取消按钮：立马上 _cancel + 杀进程树（不等输出队列，否则读阻塞时要等很久）。"""
        if not self._running:
            return
        self._cancel = True
        self.status.set("正在取消…")
        self._kill_proc()

    def preview_fix(self):
        """试修 2 秒：只修当前时间轴位置前后 2 秒，确认效果后再跑全片。"""
        if self._running:
            return
        v = self.video.get()
        if not v or not os.path.exists(v):
            messagebox.showwarning("先选视频", "选一个视频文件")
            return
        if not self.boxes:
            messagebox.showwarning("先框选", "在预览画面上拖框，把水印圈住（可框多处）")
            return
        if not os.path.isdir(PROPAINTER):
            messagebox.showerror("缺 ProPainter", f"找不到 {PROPAINTER}")
            return

        t0, t1, pb = preview_plan(self.cur_time, self.dur, self.boxes, self.vw, self.vh)
        if not pb:
            messagebox.showwarning(
                "这 2 秒内没有水印框",
                "把时间轴拖到有水印的位置，或者检查框的生效时段（灰色框表示此刻不生效）")
            return

        base = os.path.join(HERE, "_tmp")
        os.makedirs(base, exist_ok=True)
        work = tempfile.mkdtemp(prefix="prev_", dir=base)
        clip = os.path.join(work, "clip.mp4")
        ff = find_ffmpeg()
        r = subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y",
                            "-ss", f"{t0:.3f}", "-t", f"{max(0.04, t1 - t0):.3f}", "-i", v,
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", "16",
                            "-c:a", "aac", clip],
                           capture_output=True, creationflags=CREATE_NO_WINDOW)
        if r.returncode != 0:
            messagebox.showerror("裁 2 秒片段失败",
                                 (r.stderr or b"").decode("utf-8", "replace")[-300:])
            return

        out = os.path.join(base, time.strftime("preview_%H%M%S.mp4"))
        self._running = True
        self._cancel = False
        self._got_real = False
        self.btn_go.configure(state="disabled")
        self.btn_cancel.configure(state="normal")
        self.pbar.configure(mode="determinate", value=0)
        self._fake_pct = 0
        self._t0 = time.time()
        self.status.set("试修中…")
        self.log(f"2 秒试修: {t0:.1f}–{t1:.1f}s，{len(pb)} 个框")
        self._fake_tick()

        def work_fn():
            try:
                self._run_propainter(clip, work, out, pb, done_tag="preview_done")
            except Exception:
                self._q.put(("err", traceback.format_exc()))
            finally:
                shutil.rmtree(work, ignore_errors=True)

        threading.Thread(target=work_fn, daemon=True).start()

    def _kill_proc(self):
        """杀干净：只 kill 父进程的话，子进程可能活下来继续占显存。

        实测过代价：强杀一次留下的僵尸进程占着 6.4 GB 显存，之后每次处理都
        只剩 1.2 GB 可用，从 34 秒变成卡死。所以这里用 taskkill /T 杀整棵树，
        然后再 wait 确认回收。
        """
        p = self._proc
        if not p:
            return
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)],
                               capture_output=True,
                               creationflags=CREATE_NO_WINDOW, timeout=10)
            else:
                p.kill()
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
        try:
            p.wait(timeout=10)
        except Exception:
            pass
        self._proc = None

    def on_close(self):
        self._cancel = True
        self._kill_proc()
        self.destroy()


if __name__ == "__main__":
    try:
        from ctypes import windll
        windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    App().mainloop()

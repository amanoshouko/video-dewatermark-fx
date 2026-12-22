# -*- coding: utf-8 -*-
"""视频去水印 · 自检。改完代码必跑：python selftest.py（--e2e 额外真跑一次 ProPainter）

不信代码，只信实际结果：
算出来的窗口坐标、真跑 ffmpeg 得到的音轨、真建出来的界面控件。
"""
import os
import shutil
import subprocess
import sys
import tempfile
import importlib.util

HERE = os.path.dirname(os.path.abspath(__file__))

PASSES, FAILS, SKIPS = [], [], []


def ok(name, detail=""):
    PASSES.append(name)
    print(f"  [OK] {name}" + (f"  ({detail})" if detail else ""))


def fail(name, detail=""):
    FAILS.append((name, detail))
    print(f"  [FAIL] {name}" + (f"  —— {detail}" if detail else ""))


def check(name, cond, detail=""):
    (ok if cond else fail)(name, detail)
    return bool(cond)


def skip(name, why=""):
    SKIPS.append(name)
    print(f"  [SKIP] {name}" + (f"  ({why})" if why else ""))


def load_dw():
    spec = importlib.util.spec_from_file_location(
        "dewatermark_gui", os.path.join(HERE, "dewatermark_gui.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, **kw)


def verify_env(dw):
    print("\n[1/5] 环境")
    check("Python >= 3.10", sys.version_info >= (3, 10), sys.version.split()[0])

    ff = dw.find_ffmpeg()
    check("找到 ffmpeg", bool(ff), str(ff))
    if ff:
        r = _run([ff, "-hide_banner", "-h", "encoder=libx264"], text=True, errors="replace")
        check("ffmpeg 带 libx264", r.returncode == 0 and "libx264" in (r.stdout + r.stderr))
        r = _run([ff, "-hide_banner", "-h", "encoder=aac"], text=True, errors="replace")
        check("ffmpeg 带 aac", r.returncode == 0 and "aac" in (r.stdout + r.stderr))

    check("ProPainter 目录存在", os.path.isdir(dw.PROPAINTER), dw.PROPAINTER)
    check("inference_propainter.py 在", os.path.exists(
        os.path.join(dw.PROPAINTER, "inference_propainter.py")))
    for w in ("ProPainter.pth", "raft-things.pth", "recurrent_flow_completion.pth"):
        p = os.path.join(dw.PROPAINTER, "weights", w)
        if os.path.exists(p):
            ok("权重 " + w)
        else:
            skip("权重 " + w, "缺（CI 不下载权重）")

    if os.path.exists(os.path.join(HERE, "ffmpeg.exe")):
        ok("自带 ffmpeg.exe 在工具目录")
    else:
        skip("自带 ffmpeg.exe", "不在仓库里（CI 用 PATH 里的）")


def verify_cluster(dw):
    print("\n[2/5] 多框聚类与裁剪窗口")
    W, H = 1920, 1080
    a = (100, 100, 200, 200)
    b = (250, 120, 320, 210)
    far = (1500, 800, 1700, 900)

    g = dw.cluster_boxes([a, b], W, H)
    check("近邻两框合并成 1 组", len(g) == 1 and len(g[0]) == 2, str([len(x) for x in g]))
    g = dw.cluster_boxes([a, far], W, H)
    check("远距离两框分成 2 组", len(g) == 2, str([len(x) for x in g]))
    g = dw.cluster_boxes([a, b, far], W, H)
    check("3 框（两近一远）→ 2 组", sorted(len(x) for x in g) == [1, 2], str(sorted(len(x) for x in g)))
    check("单框 → 1 组", len(dw.cluster_boxes([a], W, H)) == 1)

    w = dw._expand_window(a, W, H)
    check("窗口按 pad 公式扩（100 框 pad=40）", w == (60, 60, 240, 240), str(w))
    w = dw._expand_window((0, 0, 20, 20), W, H)
    check("小框 pad 至少 32", (w[0], w[1], w[2], w[3]) == (0, 0, 84, 84), str(w))
    w = dw._expand_window((1900, 1060, 1920, 1080), W, H)
    check("贴边不越界", w[2] <= W and w[3] <= H, str(w))
    check("窗口宽高是偶数", w[2] % 2 == 0 and w[3] % 2 == 0, str(w))

    g = dw.cluster_boxes([a, far], W, H)
    ws = [dw._expand_window(c[0], W, H) for c in g]
    check("远框窗口不是整帧", all((x[2] - x[0]) < W // 2 for x in ws), str(ws))


def verify_media(dw, ff):
    print("\n[3/5] 媒体：probe / 音轨判定 / 原声合回")
    tmp = tempfile.mkdtemp(prefix="dw_selftest_")
    try:
        src = os.path.join(tmp, "a.mp4")
        r = _run([ff, "-hide_banner", "-loglevel", "error", "-y",
                  "-f", "lavfi", "-i", "color=c=blue:s=320x180:d=1:r=25",
                  "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                  "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                  "-shortest", src])
        check("合成带音轨测试片", r.returncode == 0)

        w, h, dur = dw.probe(ff, src)
        check("probe 尺寸 320x180", (w, h) == (320, 180), f"{w}x{h}")
        check("probe 时长约 1 秒", abs(dur - 1.0) < 0.3, f"{dur:.2f}")
        check("带音轨 has_audio=True", dw.has_audio(ff, src))

        silent = os.path.join(tmp, "s.mp4")
        r = _run([ff, "-hide_banner", "-loglevel", "error", "-y",
                  "-f", "lavfi", "-i", "color=c=green:s=320x180:d=1:r=25",
                  "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an", silent])
        check("合成静音测试片", r.returncode == 0)
        check("静音视频 has_audio=False", not dw.has_audio(ff, silent))

        # 合原声：-c:a copy 路径
        out1 = os.path.join(tmp, "out_copy.mp4")
        base = [ff, "-hide_banner", "-loglevel", "error", "-y",
                "-i", silent, "-i", src, "-map", "0:v:0", "-map", "1:a:0?",
                "-c:v", "copy", "-shortest"]
        r = _run(base + ["-c:a", "copy", out1])
        check("原声 copy 合回成功且带着音轨", r.returncode == 0 and dw.has_audio(ff, out1))

        # 不兼容音轨（PCM in mkv）：copy 进 mp4 失败 → 降级 aac 成功
        pcm = os.path.join(tmp, "p.mkv")
        r = _run([ff, "-hide_banner", "-loglevel", "error", "-y", "-i", silent,
                  "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                  "-c:v", "copy", "-c:a", "pcm_s16le", pcm])
        check("合成 PCM mkv", r.returncode == 0)
        check("PCM mkv has_audio=True", dw.has_audio(ff, pcm))

        base2 = [ff, "-hide_banner", "-loglevel", "error", "-y",
                 "-i", silent, "-i", pcm, "-map", "0:v:0", "-map", "1:a:0?",
                 "-c:v", "copy", "-shortest"]
        bad = os.path.join(tmp, "bad.mp4")
        r = _run(base2 + ["-c:a", "copy", bad])
        # 新版 ffmpeg 已支持 PCM 直接进 mp4（CI 上的就是）；旧版会失败并触发降级。
        # 两种都算过：重点是下面验证降级命令真能成功。
        if r.returncode == 0:
            ok("此 ffmpeg 支持 PCM 直接进 mp4（无需降级）")
        else:
            ok("PCM 直接 copy 进 mp4 失败（会触发降级）")
        good = os.path.join(tmp, "good.mp4")
        r = _run(base2 + ["-c:a", "aac", "-b:a", "192k", good])
        check("降级 aac 192k 成功", r.returncode == 0 and dw.has_audio(ff, good))

        # 没音轨的源：1:a:0? 可选项不报错
        none = os.path.join(tmp, "none.mp4")
        r = _run([ff, "-hide_banner", "-loglevel", "error", "-y",
                  "-i", silent, "-i", silent, "-map", "0:v:0", "-map", "1:a:0?",
                  "-c:v", "copy", "-shortest", "-c:a", "copy", none])
        check("无音轨时 -map 1:a:0? 不报错", r.returncode == 0)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def verify_ui(dw):
    print("\n[4/5] 界面控件")
    app = dw.App()
    try:
        app.withdraw()
        app.update()
        check("App 建得起来", bool(app.winfo_exists()))
        check("初始没有框", app.boxes == [])
        app.boxes = [(10, 10, 50, 50), (100, 100, 160, 140)]
        app._update_region_text()
        check("区域文字显示「已框 2 处」", "已框 2 处" in app.region_txt.get(), app.region_txt.get())
        app.undo_box()
        check("撤销上一个框", app.boxes == [(10, 10, 50, 50)], str(app.boxes))
        app.clear_box()
        check("清除全部", app.boxes == [])
        check("开始按钮 btn_go 在", hasattr(app, "btn_go"))
        check("进度条 pbar 在", hasattr(app, "pbar"))
    finally:
        app.destroy()


def verify_e2e(dw, ff):
    print("\n[5/5] 真跑一次 ProPainter（--e2e）")
    for w in ("ProPainter.pth", "raft-things.pth", "recurrent_flow_completion.pth"):
        if not os.path.exists(os.path.join(dw.PROPAINTER, "weights", w)):
            skip("e2e（缺权重）", w)
            return
    tmp = tempfile.mkdtemp(prefix="dw_selftest_e2e_")
    try:
        src = os.path.join(tmp, "in.mp4")
        r = _run([ff, "-hide_banner", "-loglevel", "error", "-y",
                  "-f", "lavfi", "-i", "color=c=0x2a6bd4:s=320x180:d=0.6:r=25",
                  "-f", "lavfi", "-i", "sine=frequency=440:duration=0.6",
                  "-vf", "drawbox=x=10:y=10:w=24:h=24:c=yellow:t=fill",
                  "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                  "-shortest", src])
        check("合成 e2e 测试片", r.returncode == 0)

        app = dw.App()
        app.withdraw()
        app.vw, app.vh, app.dur = dw.probe(ff, src)
        app._cancel = False
        app._running = True
        work = os.path.join(tmp, "work")
        os.makedirs(work, exist_ok=True)
        final = os.path.join(tmp, "out.mp4")

        # 直接在主线程调（_run_propainter 只往队列里写，不需要另开线程；
        # 开线程的话旧 App 的 Tk 变量会在非主线程被 GC → Tcl_AsyncDelete）
        app._run_propainter(src, work, final, [(8, 8, 40, 40)])
        events = []
        while True:
            try:
                events.append(app._q.get_nowait())
            except Exception:
                break
        check("e2e 有 done 事件", any(k == "done" for k, _ in events),
              str([k for k, _ in events][-3:]))
        check("e2e 有输出文件", os.path.exists(final))
        if os.path.exists(final):
            check("e2e 输出带原声", dw.has_audio(ff, final))
            w, h, _ = dw.probe(ff, final)
            check("e2e 输出尺寸不变", (w, h) == (320, 180), f"{w}x{h}")
        app.destroy()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass
    print("视频去水印 · 自检")
    dw = load_dw()
    verify_env(dw)
    verify_cluster(dw)
    ff = dw.find_ffmpeg()
    if ff:
        verify_media(dw, ff)
    else:
        fail("媒体测试", "没有 ffmpeg")
    verify_ui(dw)
    if "--e2e" in sys.argv:
        if ff:
            verify_e2e(dw, ff)
        else:
            fail("e2e", "没有 ffmpeg")

    print()
    print(f"通过 {len(PASSES)} 项，失败 {len(FAILS)} 项，跳过 {len(SKIPS)} 项")
    if FAILS:
        print("\n失败清单：")
        for name, detail in FAILS:
            print(f"  ✗ {name}" + (f"  —— {detail}" if detail else ""))
        return 1
    print("全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())

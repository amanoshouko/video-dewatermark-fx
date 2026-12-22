# AGENTS.md · 视频去水印协作规范（多 Agent 通用）

> 更新于 2026-12-22。作者是 Cherry Agent 里的 PC。
> 目标读者：任何接手开发这个项目的 Agent。
> **改代码前先读完本文件**：铁律、硬性约定、代码地图、已知坑都在这里。

---

## 0. 三十秒认识它

一个 **Windows 本地工具**：给视频去水印。在预览画面上拖框圈住水印 → 只裁水印周围
的小窗口送 ProPainter 修复 → 20px 羽化贴回原画面 → 合回原声。

**它不做的事**：不整帧跑、不合成大外接矩形、不静默覆盖同名输出。

**谁在用**：用户 max33，做日摇 Cover 视频，素材会带「AI生成」角标、B 站水印之类。

---

## 1. 五分钟上手

```powershell
cd F:\视频去水印
.\..\python\python.exe dewatermark_gui.py   # 开界面（本机是 E:\python\python.exe）
E:\python\python.exe selftest.py            # 改完代码必跑
E:\python\python.exe selftest.py --e2e      # 额外跑一次真 ProPainter（慢，40~90 秒）
```

**运行环境**：本机固定用 `E:\python\python.exe`（3.11.5 + torch 2.5.1+cu124，CUDA 可用）。
`视频去水印.bat` 会优先找它，找不到再退回 PATH 里的 pythonw。

---

## 2. 代码地图

```
F:\视频去水印\
├─ dewatermark_gui.py   GUI + ProPainter 调用 + 合回原声（单文件，~800 行）
├─ selftest.py          自检
├─ 视频去水印.bat        启动器
├─ ffmpeg.exe           自带（带 libx264 / aac）
├─ ProPainter\          第三方仓库（S-Lab License 1.0，非商用）+ weights\
└─ _tmp\                运行时临时目录（可删）
```

`dewatermark_gui.py` 关键部分：

| 符号 | 作用 |
|---|---|
| `HERE` | 本文件所在目录（相对路径都靠它）|
| `PROPAINTER` | `HERE/ProPainter` |
| `FFMPEG_CANDIDATES` | 自带 ffmpeg 优先，再兜底 F:\UVR5、C:\ffmpeg |
| `find_ffmpeg()` / `probe()` / `has_audio()` | ffmpeg 定位、读尺寸时长、判音轨 |
| `_expand_window(box, iw, ih)` | 水印框 → 裁剪窗口（`pad = max(32, min(160, max(w,h)*0.4))`）|
| `cluster_boxes(boxes, iw, ih)` | 多框按「窗口是否相交」聚类；近的合组、远的拆开 |
| `plan_jobs(boxes, iw, ih)` | 带时间段的框 → 任务列表 `[(t0,t1,[cluster,…]), …]`：时间轴按所有起止点切区间 → 区间内活跃框聚类 → 相邻同组区间合并 |
| `_make_feather(w, h, path, edge=20)` | 贴回用的羽化 alpha |
| `App` | tkinter 主窗；`boxes` 是 `[(x1,y1,x2,y2,t0,t1), …]`；`cur_time` 是时间轴当前秒数 |
| `App._on_time_slide` / `_load_frame` | 时间轴滑块跳帧（120ms 防抖）；`cur_time` 随之更新 |
| `App._box_start_here` / `_box_end_here` / `_box_full_range` | 把最新框的 t0 / t1 改成当前帧 / 恢复全片 |
| `App._run_propainter(video, work, final, boxes)` | `plan_jobs` → 逐任务 `_process_cluster` → 合原声 |
| `App._process_cluster(py, cur, work, cluster, ci, n, t0, t1)` | 裁剪（按时段 `-ss/-t`）→mask→ProPainter→时间窗羽化贴回，返回下一步视频路径 |
| `PRESETS` / `preset_params(name, cw, ch)` | 显存档位：高画质 1.0/80、平衡 1.0/40、省显存 0.75/24；窗口面积 > 600000 px 自动把 subvideo 压到 ≤ 30 |
| `_fmt_sec(sec)` | 秒数 → “1 分 23 秒” |
| `preview_plan(cur_time, dur, boxes, vw, vh)` | 2 秒试修窗口 `[cur_time-1, cur_time+1]`（夹到 [0,dur]；片短于 2s 就整段）+ 裁到窗口内的框（时间相对窗口起点）|
| `App.preview_fix()` | 试修按钮：裁 2 秒片段→走 `_run_propainter(..., done_tag="preview_done")`→`_pump` 收到后 `os.startfile` 打开结果；输出在 `_tmp/preview_HHMMSS.mp4` |
| `App.sel` / `_sel_index()` / `del_box()` | 选中的框下标（默认最新那个）；`_drag_end` 里拖动 < 4px 当点击→点中哪个框就选中它；`del_box` 删选中 |
| `App.cancel_run()` | 取消按钮：`_cancel=True` + 当场 `_kill_proc()`（不靠 worker 轮询，否则读输出阻塞时等很久）|

流程：`start()` → `_run_propainter()` → `jobs = plan_jobs(...)`，每个 job `(t0, t1, cluster)`：
`crop_<i>.mp4`（`-ss t0 -t (t1-t0)`，全片则不加）→ `inference_propainter.py --video … --mask … --fp16 --resize_ratio 1.0`
→ `results/crop_<i>/inpaint_out.mp4` → 贴回 `cur`（`step_<i>.mp4`）：
filter 用 `[1:v]scale,setpts=PTS+t0/TB[fg]` + `[0:v][al]overlay=…:enable='between(t,t0,t1)':eof_action=pass[v]`，crf 14
→ 下一任务 → 最后 `-map 0:v:0 -map 1:a:0? -c:v copy -c:a copy -shortest` 合原声（失败降级 aac 192k）。

---

## 3. 三条铁律

1. **只裁水印窗口送 ProPainter，不整帧跑。** 整帧 1920×1102 的 5.9 秒素材要跑 30 分钟，8 GB 显存扛不住。
2. **多框绝不合成一个大外接矩形。** 近/重叠的才合并窗口，远的各自独立窗口——否则退回整帧。
3. **不接管用户的鼠标键盘。** 需要他点界面时写清点哪里，让他自己点。

---

## 4. 改代码的硬性约定

### 4.1 改完必须跑 selftest

```powershell
E:\python\python.exe selftest.py
```

必须全绿（0 失败）。**不要跳过，也不要因为改测试让它变绿。**

### 4.2 别改 ProPainter 的代码

`ProPainter\` 是第三方仓库（S-Lab License 1.0）。要调参数走命令行（`--fp16`、`--resize_ratio`、
`--mask_dilation`、`--subvideo_length`），不要改 `inference_propainter.py`。

### 4.3 唯一实体

```
F:\视频去水印\   ← 唯一实体，改这里
```

**不要在别处另存一份**（之前 `F:\tools\dewatermark_gui.py` 已搬进来；桌面快捷方式也改指这边）。

### 4.4 输出文件名不静默覆盖

`_resolve_output()`：同名时弹窗问 —— 是=覆盖 / 否=自动 `_2`、`_3` / 取消。别绕过它。

---

## 5. 已知坑（都是踩过的，别再踩）

| 坑 | 现象 | 现状 / 修法 |
|---|---|---|
| **整帧跑** | 5.9 秒素材要 30 分钟；8 GB 显存不够 | 只裁 `_expand_window` 的小窗口 |
| **多框合成大框** | 拼接区域涨回整帧，速度优势没了 | `cluster_boxes()` 按窗口相交聚类 |
| **分段水印** | 前 5 秒左上、后 5 秒右下；整片框着跑白修干净画面 | 框带 `[t0,t1]`；`plan_jobs()` 切时段；贴回用 `setpts` 位移 + `overlay enable` 只在该窗生效 |
| **时间窗贴回别用 `-shortest`** | 加 `-shortest` 可能把输出截短；filter 不加也能在 main 结段时自然结束 | 用 `-map [v]` + `eof_action=pass`；e2e 验证过输出仍是原时长 |
| **中间步骤越贴越糊** | 多窗口连续 re-encode | `step_<i>.mp4` 用 `-crf 14`（不是 16）|
| **取消后 `_proc` 为 None** | `_kill_proc()` 会把 `self._proc = None`，之后 `self._proc.wait()` 会 AttributeError | 用 `proc = self._proc; rc = proc.wait() if proc else -1`，再判 `if self._cancel: done(None)` |
| **输出没声音** | 旧版合成用 `-an`，成品无声 | 已合回原声（copy→aac 降级→无音轨直接出）|
| **封不进 MP4 的音轨** | MKV 里 PCM/Opus 直接 copy 进 mp4 会失败 | 自动降级 `-c:a aac -b:a 192k` |
| **strong kill 留僵尸** | 只 kill 父进程，ProPainter 子进程占着 6.4 GB 显存不放 | `taskkill /F /T` 杀整棵进程树 |
| **两个任务抢显存** | 两边都卡在「加载模型中」 | `_other_running()` 检测 + 询问杀掉 |
| **同名覆盖** | `shutil.copy2` 直接把上次成果吃了 | `_resolve_output()` 三选弹窗 |
| **窗口太小/合成素材** | 纯色、testsrc2 这种假素材 ProPainter 会修出黑块（没纹理、光流学不动）| 正常现象，真实素材没问题 |
| **工作目录放 C 盘** | 4 分钟素材拆帧吃 6~12 GB | `_tmp/` 放工具目录（F 盘）|
| **`-shortest` + `-loop 1` 图片输入** | 羽化层是 1 帧 png 循环 | 沿用老写法，别改成不循环 |
| **CI 上没有权重** | selftest 的权重量检查在 Actions 里没有 | 权重缺了自动 SKIP；CI 只 clone 仓库不下载权重 |

---

## 6. 一句话总结

**只裁水印窗口、多框按距离分窗、输出不覆盖、改完必须给 selftest 全绿。**

# 视频去水印 · video-dewatermark-fx

用 **ProPainter**（ICCV 2023，flow-guided video inpainting）抹掉视频上的水印：
在画面上拖框圈住水印 → **只把水印周围的小窗口**送进 ProPainter → 20px 羽化贴回 → 合回原声。

不整帧跑：水印才 200×70，却要算整帧 1920×1102，96% 算力白费还爆显存。
只裁水印周围一小块，实测 5.9 秒 1080p 素材 **77 秒**出片（整帧要 30 分钟）。

## 功能

- **图形界面**：选视频 → 预览里拖框（**可框多处**）→ 开始 → 进度条
- **多框按距离聚类**：近/重叠的框合并成一个窗口，远的各自独立窗口依次处理
  （绝不合成大外接矩形——那等于整帧推理，速度优势全没）
- **20px 羽化贴回**：修复块边缘做 alpha 衰减，无硬接缝
- **原声合回**：`-c:a copy` 无损；封不进 MP4 自动降级 `aac 192k`；原视频没音轨不报错
- **同名不静默覆盖**：是=覆盖 / 否=改名 `_2` / 取消
- **显存检查**（< 2500 MB 会提醒）和**残留 ProPainter 进程检测**（一键杀）
- 取消 = `taskkill /T` 杀整棵进程树（防显存僵尸）

## 目录

```
F:\视频去水印\
├─ dewatermark_gui.py   图形界面（tkinter）
├─ 视频去水印.bat          启动器（优先用 E:\python\pythonw.exe）
├─ ffmpeg.exe           自带，66 MB，带 libx264（裁窗/合成/合音轨都靠它）
├─ icon.ico             快捷方式图标
├─ ProPainter\          第三方仓库 + 权重（191 MB）— 不在 git 里，见下
├─ selftest.py          自检（改完必跑）
├─ README.md / AGENTS.md / LICENSE
└─ _tmp\                运行时临时目录（不在 git 里）
```

## 运行

双击 `视频去水印.bat`（或 `python dewatermark_gui.py`）。
需要装好依赖的 Python（本机 `E:\python\python.exe`：Python 3.11.5 + torch 2.5.1+cu124，CUDA 可用）。

| 依赖 | 说明 |
|---|---|
| Python 3.11 + tkinter | GUI 本体 |
| `pillow` `numpy` | GUI 自身（见 `requirements.txt`）|
| torch / torchvision (CUDA) + ProPainter 依赖 | 跑 ProPainter 用，见 `ProPainter/requirements.txt` |
| `ProPainter\` 目录 + 3 个权重文件 | 见下 |

**ProPainter 不在 git 里**（309 MB，含 191 MB 权重，第三方，S-Lab License 1.0 非商用）：

```bash
git clone --depth 1 https://github.com/sczhou/ProPainter.git ProPainter
# 权重要放进 ProPainter/weights/：ProPainter.pth、raft-things.pth、recurrent_flow_completion.pth
```

## 已知限制

- 需要 NVIDIA 显卡（8 GB 显存的 RTX 4060 Laptop 实测可用，显存不够会退回内存交换，慢十倍）
- 只支持 Windows（tkinter + `taskkill` / `nvidia-smi`）
- 动态/分段水印（不同时间段在不同位置）还没做——现在是一个框管全片

## 自检

```bash
python selftest.py          # 改完代码必跑
python selftest.py --e2e    # 额外跑一次真 ProPainter（约 40~90 秒）
```

## 许可

本项目代码以 [MIT License](LICENSE) 发布。
`ProPainter/` 是第三方仓库，遵循 **S-Lab License 1.0**（仅非商业用途，见 `ProPainter/LICENSE`）。

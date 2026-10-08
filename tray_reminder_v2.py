# -*- coding: utf-8 -*-
"""
每日喝水提醒 · 托盘常驻版
=================================
设计目标：
  1. 常驻右下角系统托盘，不占任务栏
  2. 内存占用最小 —— 全程不加载 tkinter（GUI 框架是内存大头）
  3. 开机自动启动
  4. 工作时段 9:00-18:30 分散提醒（午休 12:00-13:30 跳过），目标 2000ml

依赖：pystray + Pillow（都已包含在打包内）
"""

import ctypes
import datetime as dt
import io
import json
import os
import queue
import sys
import threading
import time
import traceback
import types
from ctypes import wintypes
from pathlib import Path

import pystray
from PIL import Image, ImageDraw, ImageOps

# --windowed 打包后没有控制台，sys.stdout/stderr 会变成 None，
# 这里兜底为 devnull，避免任何 print 抛 AttributeError 导致进程静默崩溃
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w")


def _setup_dpi_awareness():
    """
    必须在创建任何窗口之前调用。

    任务栏的几何（GetWindowRect）是物理像素。进程若不声明 DPI 感知，
    Windows 会按缩放比（本机 150%）对坐标做一次虚拟化，于是 Tk 算出来的
    位置和系统实际渲染的位置对不上，表现为「窗口位置偏了 / 点不到」。
    """
    try:
        # Windows 10 1703+：PER_MONITOR_AWARE_V2
        if ctypes.windll.user32.SetProcessDpiAwarenessContext(-4):
            return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


_setup_dpi_awareness()

# ============ 配置 ============
TOTAL_WATER_ML = 2000        # 每日目标水量
WORK_START = (9, 0)          # 上班时间 9:00
WORK_END = (18, 30)          # 下班时间 18:30
LUNCH_START = (12, 0)        # 午休开始 12:00（此时段不提醒）
LUNCH_END = (13, 30)         # 午休结束 13:30
BASE_INTERVAL_MIN = 55       # 基准提醒间隔（分钟）
MIN_INTERVAL_MIN = 20        # 最小间隔
MAX_INTERVAL_MIN = 75        # 最大间隔

# 快捷记录档位：分「小口」和「整杯」两组，菜单里用分隔线隔开。
# 小口 = 日常抿几口；整杯 = 端起杯子认真喝一次。
QUICK_SIPS = [("喝几口（约 50 ml）", 50), ("喝小半杯（约 100 ml）", 100)]
QUICK_CUPS = [150, 200, 250, 300, 500]

# ============ 悬浮窗（Tom 常驻）============
# 显示一只可拖动的 Tom，单击在左侧弹出「喝 30 / 喝 50 / 自定义」。
# 与任务栏模式**互不干扰**：悬浮窗是顶层窗口（WS_POPUP + topmost），
# 不挂任务栏 —— 挂任务栏的子窗口会被父窗口裁掉，只能在任务栏里活动。
FLOAT_W, FLOAT_H = 96, 96        # 悬浮窗尺寸（默认 2 倍头像）
FLOAT_AV_PX = 64                 # 悬浮窗里 Tom 的边长
FLOAT_PAD = 16                   # 悬浮窗内边距
FLOAT_SAVE_MS = 6000             # 拖完多久后记住位置（毫秒）
FLOAT_MENU_W = 132               # 左侧选项面板宽
FLOAT_MENU_ROW = 34              # 选项行高
FLOAT_ITEMS = [("喝 30 ml", 30), ("喝 50 ml", 50), ("自定义…", 0)]
FLOAT_CHART_DAYS = 7             # 曲线窗口最多能看几天（含今天）

# ---- 倒水交互 ----
# 手势三分（互不冲突）：单击=选项菜单 / 拖拽=挪位置 / 长按=倒水。
#   * 长按判定：按住不动超过 POUR_HOLD_MS 才进入倒水（否则可能是单击手抖）
#   * 倒水速率：1.0 秒 = 50 ml（用户拍板），上限 POUR_MAX_ML
#   * 松手时才按 POUR_STEP_ML 取整入账，过程中只画水位（避免刷出一堆 1ml 日志）
POUR_HOLD_MS = 400               # 按住多久算"长按"进入倒水模式
POUR_ML_PER_SEC = 50.0           # 倒水速率：1 秒 50 ml
POUR_MAX_ML = 500                # 单次倒水上限
POUR_STEP_ML = 10                # 入账取整粒度
POUR_STAGE_W = 320               # 舞台面板宽
POUR_STAGE_H = 430               # 舞台面板高
POUR_STAGE_GAP = 10              # 舞台面板与悬浮窗的间距
# ★ Tom 边长要**按面板高度反推**，不能凭感觉给。
#   踩过：给 200 逻辑像素（150% DPI 下 = 300 物理），而面板才 360 高，
#   Tom 一个人占了 83%，杯子被挤出面板底、文字压在图上。
#   正确做法（面板高 - 提示行 - 文字区 - 边距）再除以屏幕缩放：
#       (430 - 34 - 70 - 40) / 1.5 ≈ 190
POUR_TOM_PX = 150                # 舞台上 Tom 的边长（逻辑像素）
POUR_HINT_H = 34                 # 顶部提示行高度
POUR_TEXT_H = 70                 # 底部两行文字区高度
POUR_CUP_W = 76                  # 杯子宽
POUR_CUP_H = 96                  # 杯子高
POUR_FRAME_MS = 110              # 逐帧动画每帧停留（毫秒）
# 各帧停留权重：仰头喝的两帧停久一点，收尾的满足帧最久
POUR_FRAME_HOLD = {1: 2, 2: 3, 3: 5, 4: 5, 5: 7}
# 水壶光标（贴图窗，不用真 .cur —— Windows 下 tkinter 换 .cur 很折腾）
KETTLE_PX = 36                   # 水壶光标显示边长（逻辑像素）

# ---- 悬浮窗「原地喝水动画」（v2，取代舞台面板那套）----
# 用户要求：**不要弹面板、不要放大**，就让悬浮窗里那只 Tom 本人在原地喝。
# 素材 `tom_assets/pkg2/drink_1..8.png`（512²，已按「粉色内耳」地标对齐，
# 见 _anim2_clean.py），播放时和悬浮窗头像一样渲到 FLOAT_AV_PX。
#
# ★ 与旧「舞台倒水」的分工：
#   旧的那套（POUR_STAGE_* / POUR_TOM_PX）已废弃不用，常量先留着不删，
#   免得 `_pour_draw_pouring` 之类的老方法引用时报错。新链路一律走
#   `_anim_inplace_*` 这一组方法。
INPLACE_FRAME_MS = 130           # 每帧基础停留（毫秒）
# 各帧停留权重（帧号 -> 重复次数）。8 帧语义：
#   1 站立 / 2 低头看杯 / 3 举杯 / 4 举到嘴边
#   5 仰头喝 / 6 豪饮 / 7 放下 / 8 满足大笑
# 起手和收尾各停久一点、喝的动作快一些 —— 节奏像真人喝水。
INPLACE_HOLD = {1: 2, 2: 2, 3: 2, 4: 2, 5: 3, 6: 4, 7: 2, 8: 5}
# 「按住倒水」期间循环播放的帧（低着头的准备动作），营造"正等着接水"的感觉
INPLACE_HOLD_FRAMES = (2, 3)

# ---- 聊天气泡（Tom 头顶常驻）----
# 把「当前状态」做成 Tom 头顶的气泡，不用点开菜单也能一眼看到进度。
# 气泡画在悬浮窗**上方**，所以窗口整体高度 = 气泡高 + Tom 高。
#
# 版面（自顶向下，坐标都含在内边距内）：
#     MARGIN .. MARGIN+BUBBLE_H            气泡本体（两侧 MARGIN 留白）
#                                          气泡内底部嵌一条细进度条
#     气泡底 .. 气泡底+GAP                  指向 Tom 的小三角
#     余下                                   Tom 头像（居中，无独立进度条）
#
# ★ 进度条从"独立元素"改为"嵌进气泡底部"：
#   原先它孤零零浮在 Tom 脚下，用户反馈"突兀"（像一根悬空的横线）。
#   嵌进气泡后，气泡本身就是"信息卡"——上面是文案、底边是进度，
#   Tom 脚下干干净净，整体不再有孤立元素。
#
# ★ 内边距存在的意义：Tk 在 bbox 边缘描边时会向外溢 1px，贴边画的话
#   圆角会被窗口边界切掉一截（踩过：圆角看着方头方脑、还缺一角）。
BUBBLE_MARGIN = 3                # 气泡与窗口左/右/上的留白
BUBBLE_R = 9                     # 圆角半径
BUBBLE_GAP = 7                   # 气泡与 Tom 之间的空隙（放小三角）
BUBBLE_TAIL = 6                  # 小三角高度
BUBBLE_TAIL_W = 7                # 小三角半宽
BUBBLE_R = 9                     # 圆角半径
BUBBLE_FONT_SIZE = 10            # 气泡字号
BUBBLE_PAD_X = 12                # 气泡左右内边距（文字到气泡边）
BUBBLE_SHADOW = 2                # 气泡下方浮起阴影层数（做出悬浮感）
# 气泡内部垂直分区（自上而下），改这几个数就能整体调排版：
#   BUBBLE_PAD_TOP         气泡顶边 -> 文字区顶
#   TEXT_H                 文字区（行高）
#   BUBBLE_TEXT_BAR_GAP    文字区底 -> 进度条顶   ← 关键留白，太小会"糊在一起"
#   BAR_H                  进度条
#   BUBBLE_BAR_BOTTOM      进度条底 -> 气泡底边
# ★ 踩过：把 BUBBLE_PAD_TOP 与 BUBBLE_BAR_BOTTOM 当"上下对称内边距"用、
#   文字垂直居中于整块 BUBBLE_H，结果字号 10 时文字下沿只离进度条 2px，
#   长文案直接压在进度条上，看着像文字被进度条划掉。
BUBBLE_PAD_TOP = 4               # 气泡顶边 -> 文字区顶
BUBBLE_TEXT_H = 15               # 文字区行高（字号 10 实测约 15px）
BUBBLE_TEXT_BAR_GAP = 4          # ★ 文字区底 -> 进度条顶（留白，别贴死）
# 内嵌进度条：贴在气泡内底部，两端各留 BUBBLE_BAR_INSET
BUBBLE_BAR_INSET = 10            # 进度条距气泡左右各内缩
BUBBLE_BAR_BOTTOM = 4            # 进度条底 -> 气泡底边
# ★ 窗口宽度是**动态**的：气泡文案有长有短（「还差 1500 ml，过半了」实测
#   要 135px，而 Tom 只有 96px）。所以宽度取「Tom 宽」与「气泡所需宽」的
#   较大者，由 _bubble_text_width() 量出来后调 _resize_float_win()。
#   固定成 96 的话长文案会被裁掉（踩过：截图里「还差 1820 m」少了尾巴）。
BUBBLE_MAX_W = 220               # 气泡本体最大宽度（超了自动缩字号）
BUBBLE_MIN_W = FLOAT_W           # 窗口最小宽度（至少容纳 Tom）
# ★ 窗口最大宽度要**在气泡最大宽度之外再加两侧留白**，否则窗口被 220 卡住、
#   气泡却想画到 220，两者贴死、左右没有留白（踩过：圆角紧贴窗口边缘）。
FLOAT_WIN_MAX_W = BUBBLE_MAX_W + BUBBLE_MARGIN * 2 + 2
BUBBLE_BG = "#FFFFFF"            # 气泡底色（浅色，像聊天气泡）
BUBBLE_FG = "#1F2328"            # 气泡文字
BUBBLE_EDGE = "#D8DEE4"          # 气泡描边（比原先更淡，显精致）
BUBBLE_SHADOW_C = "#E9EDF1"      # 气泡投影色（很淡的一圈，做出浮起感）

# ---- 内嵌进度条（气泡内底部，胶囊形）----
BAR_H = 5                        # 进度条高度（嵌在气泡里，细一点更精致）
BAR_R = BAR_H // 2               # 圆角半径 = 半高（胶囊）
BAR_TRACK = "#EDF1F5"            # 轨道底色（比气泡白略深一档，看得出是"槽"）
BAR_TIP = "#C3CCD6"              # 0% 时露出的极小圆点色（避免空轨道突兀）

# ★ 气泡本体高度 = 各分区之和（不要手写死数，改上面任一内边距就会不同步）。
#   实测：4 + 15 + 4 + 5 + 4 = 32。
BUBBLE_H = (BUBBLE_PAD_TOP + BUBBLE_TEXT_H + BUBBLE_TEXT_BAR_GAP
            + BAR_H + BUBBLE_BAR_BOTTOM)
# ★ 窗口总高同理派生：上留白 + 气泡 + 三角空隙 + Tom 槽位。
FLOAT_WIN_H = BUBBLE_MARGIN + BUBBLE_H + BUBBLE_GAP + FLOAT_H

# 进度条随百分比变色：蓝(少) -> 青(约半) -> 绿(够) -> 金(超标)
BAR_COLORS = [
    (0,   "#62A8F0"),   # 刚开始，蓝
    (35,  "#4FC8B8"),   # 三分之一，青
    (60,  "#3FB950"),   # 过半，绿
    (90,  "#E3B341"),   # 快满，金
]

# 曲线窗口配色（深色，与任务栏进度条风格一致）
CHART_BG = "#0D1117"
CHART_CARD = "#161B22"
CHART_CARD_HI = "#21262D"
CHART_FG = "#E6EDF3"
CHART_MUTED = "#8B949E"
CHART_ACCENT = "#58A6FF"
CHART_OK = "#3FB950"
CHART_WARN = "#F0883E"
CHART_GRID = "#21262D"
CHART_FILL = "#1F3A5F"
CHART_W, CHART_H = 620, 260
CHART_PAD_L, CHART_PAD_R = 52, 18
CHART_PAD_T, CHART_PAD_B = 18, 34

# ============ Tom 表情素材（头像随喝水进度切换） ============
# 四阶段分界：0-24% 口渴 / 25-49% 想喝了 / 50-74% 过半了 / 75%+ 喝美了
# 另有午休专用「睡觉」一张；暂停时在当前阶段基础上整体转灰。
TOM_STAGE_FILES = {
    "s1": "stage1_thirsty.png",
    "s2": "stage2_want.png",
    "s3": "stage3_half.png",
    "s4": "stage4_bliss.png",
    "sleep": "sleep.png",
}


def _tom_asset_dir():
    """Tom 素材目录：打包后在 _MEIPASS/tom_assets，开发时在源码目录。"""
    if getattr(sys, "frozen", False):
        base = Path(getattr(sys, "_MEIPASS", "") or Path(sys.executable).parent)
        return base / "tom_assets"
    return Path(__file__).resolve().parent / "tom_assets" / "pkg"


# 倒水动画帧 / 水壶贴图 都从这个目录取（与 Tom 表情同目录，spec 的
# datas 通配 *.png 会自动带上，不用改打包脚本）。
TOM_PKG_DIR = _tom_asset_dir()


def _tom_pkg2_dir():
    """
    「悬浮窗原地喝水」8 帧的素材目录（与表情素材分开放，免得 drink_1..5
    和 drink_1..8 撞名）。

    开发时：源码目录/tom_assets/pkg2
    打包后：_MEIPASS/tom_assets2（spec 里单独映射这一条）
    """
    if getattr(sys, "frozen", False):
        base = Path(getattr(sys, "_MEIPASS", "") or Path(sys.executable).parent)
        return base / "tom_assets2"
    return Path(__file__).resolve().parent / "tom_assets" / "pkg2"


TOM_PKG2_DIR = _tom_pkg2_dir()


def _draw_kettle_pil(px):
    """
    没有 kettle.png 时用 PIL 现画一个简笔水壶（和 Tom 的粗黑描边风格一致）。

    只做"示意光标"用，尺寸很小，不必太精细：
    壶身（圆角矩形）+ 壶嘴（三角）+ 盖钮 + 提手（弧）。
    """
    s = px
    im = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    lw = max(2, s // 18)
    edge = "#1F2328"
    body = "#D9DEE4"
    # 壶身
    bx0, by0 = int(s * 0.18), int(s * 0.38)
    bx1, by1 = int(s * 0.82), int(s * 0.92)
    d.rounded_rectangle([bx0, by0, bx1, by1], radius=max(3, s // 10),
                        fill=body, outline=edge, width=lw)
    # 壶嘴（右上斜出）
    d.polygon([(int(s * 0.62), int(s * 0.44)),
               (int(s * 0.98), int(s * 0.20)),
               (int(s * 0.96), int(s * 0.34)),
               (int(s * 0.72), int(s * 0.52))],
              fill=body, outline=edge)
    # 盖钮
    d.ellipse([int(s * 0.34), int(s * 0.26),
               int(s * 0.62), int(s * 0.44)],
              fill=body, outline=edge, width=lw)
    d.ellipse([int(s * 0.42), int(s * 0.28),
               int(s * 0.54), int(s * 0.38)],
              fill=edge)
    # 提手（左弧）
    d.arc([int(s * 0.02), int(s * 0.46), int(s * 0.34), int(s * 0.86)],
          start=90, end=270, fill=edge, width=lw)
    return im


_TOM_SRC_CACHE = {"loaded": False, "imgs": None}


def tom_source_images():
    """
    一次性加载 Tom 素材原图（RGBA），结果缓存。

    任何一张缺失/损坏都**整体放弃**返回 None —— 表情是锦上添花，
    绝不能因为它加载失败拖垮提醒主功能，调用方据此退回纯文字显示。
    """
    if _TOM_SRC_CACHE["loaded"]:
        return _TOM_SRC_CACHE["imgs"]
    imgs = None
    try:
        d = _tom_asset_dir()
        cand = {}
        for key, fn in TOM_STAGE_FILES.items():
            img = Image.open(d / fn)
            img.load()
            cand[key] = img.convert("RGBA")
        imgs = cand
    except Exception as e:
        try:
            log_error(f"Tom 素材加载失败，回退纯文字显示: {e}")
        except Exception:
            pass
        imgs = None
    _TOM_SRC_CACHE["loaded"] = True
    _TOM_SRC_CACHE["imgs"] = imgs
    return imgs


def tom_gray(img):
    """暂停态：彩色转灰度，保留透明通道（纯 PIL 实现，不引额外依赖）。"""
    alpha = img.getchannel("A")
    g = ImageOps.grayscale(img).convert("RGB")
    g.putalpha(alpha)
    return g


def _screen_scale():
    """
    取当前主屏的缩放比（1.0 / 1.25 / 1.5 / 2.0 …）。

    进程已声明 per-monitor DPI aware，所以 Tk 里的 1 逻辑像素 = 1 物理像素
    的 1/scale。头像要按**物理像素**渲染才不糊（150% 下 64 逻辑 = 96 物理）。
    """
    try:
        u32 = ctypes.windll.user32
        dc = u32.GetDC(0)
        try:
            dpi = ctypes.windll.gdi32.GetDeviceCaps(dc, 88)   # LOGPIXELSX
        finally:
            u32.ReleaseDC(0, dc)
        if dpi:
            return max(1.0, dpi / 96.0)
    except Exception:
        pass
    return 1.0


def tom_photo_bytes(img, px, feather=1.0):
    """
    把 Tom 素材压到 px×px 并输出 PNG 字节（给 tk.PhotoImage 用）。

    两个让图**不糊、不毛边**的关键动作：

    1. **超采样降采样**：先把源图用 BICUBIC 升/降到 4 倍目标尺寸，再用
       LANCZOS 降回目标。单次 LANCZOS 从 256→64（4 倍）会丢高频细节、
       边缘发糊；"留一手"的多步降采样能明显保留笔触。
    2. **alpha 羽化（抗锯齿）**：抠图产物的 alpha 是硬阈值（边缘一刀切），
       贴到键色背景上就是一排锯齿 = 用户说的「黑边」。这里对 alpha 做
       半径 `feather` 的模糊，再用 **颜色回填 + 去污** 处理边缘 RGB：

       - 先把 alpha 模糊后的"半透明像素" RGB 换成邻近**高不透明**像素的
         颜色（否则它们带着黑/白垃圾色，模糊后会渗出暗边）；
       - 这一步必须在模糊**之后**做，模糊本身会把脏色摊开。
    """
    from PIL import ImageFilter

    src = img.convert("RGBA")
    # ---- 1) 多步超采样降采样 ----
    big = max(px * 4, 256)
    if src.width < big:
        up = src.resize((big, big), Image.BICUBIC)
    else:
        up = src
    im = up.resize((px, px), Image.LANCZOS)

    # ---- 2) alpha 羽化 ----
    if feather > 0:
        a = im.getchannel("A").filter(ImageFilter.GaussianBlur(feather))
        # 边缘脏色回填：对每个半透明像素，取周围"高不透明"像素的颜色
        rgb = _decontaminate_edge(im, a)
        rgb.putalpha(a)
        im = rgb

    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def _decontaminate_edge(im, alpha, trust=200, radius=2):
    """
    把边缘（半）透明像素的 RGB 换成邻近可信像素的颜色，消除黑边/白边。

    抠图边缘的像素往往 RGB 是垃圾（黑或白），alpha 却是 1~254。这些像素
    一旦被缩放/模糊，垃圾色就会与邻居插值、在边界渗出暗边或亮边。

    做法：逐像素判断 `alpha < trust` 就认为"颜色不可信"，用 radius 邻域内
    `alpha >= trust` 的像素做**距离加权平均**替换。没有任何可信邻居时
    保持原样（避免把整块透明区染成别的颜色）。

    纯 PIL 实现（getdata/putdata），不引 numpy；只在换头像时跑一次。
    """
    w, h = im.size
    px = list(im.getdata())
    ap = list(alpha.getdata())

    # 可信像素索引集合
    out = list(px)
    for y in range(h):
        for x in range(w):
            i = y * w + x
            if ap[i] >= trust:
                continue                      # 颜色本身可信，跳过
            if ap[i] == 0:
                continue                      # 完全透明，颜色无所谓
            sr = sg = sb = 0.0
            sw = 0.0
            for dy in range(-radius, radius + 1):
                yy = y + dy
                if yy < 0 or yy >= h:
                    continue
                for dx in range(-radius, radius + 1):
                    xx = x + dx
                    if xx < 0 or xx >= w:
                        continue
                    j = yy * w + xx
                    if ap[j] < trust:
                        continue              # 只信高不透明的邻居
                    d2 = dx * dx + dy * dy
                    wgt = 1.0 / (1.0 + d2)    # 距离越近权重越大
                    r, g, b = px[j][0], px[j][1], px[j][2]
                    sr += r * wgt
                    sg += g * wgt
                    sb += b * wgt
                    sw += wgt
            if sw > 0:
                out[i] = (int(sr / sw), int(sg / sw), int(sb / sw), px[i][3])

    res = Image.new("RGBA", (w, h))
    res.putdata(out)
    return res


TICK_SECONDS = 5             # 心跳间隔（秒），越小越精确但越费 CPU
TRIM_EVERY_SECONDS = 60      # 每隔多久把不活跃内存交还系统（秒）
TOP_KEEP_MS = 250            # 每隔多久把窗口重新钉到最顶层（毫秒）

APP_NAME = "WaterReminderFloat"   # 注册表自启项名称（与经典版区分）
MUTEX_NAME = "Global\\WaterReminderFloat_SingleInstance_v1"

# ============ 数据持久化 ============
# ★ 悬浮版用**独立数据目录**，和经典版（.water_reminder）完全隔离：
#   两版可以同时运行、互不覆写，各自记各自的账。
DATA_DIR = Path(os.environ.get("USERPROFILE", str(Path.home()))) / ".water_reminder_float"
DATA_FILE = DATA_DIR / "today.json"
HISTORY_DIR = DATA_DIR / "history"      # 每日存档（跨天时把昨天整份搬进来）
ERROR_LOG = DATA_DIR / "error.log"


CONFIG_FILE = DATA_DIR / "config.json"


def _atomic_write(path, text):
    """
    原子写文件：先写同目录临时文件，再 os.replace 顶替。

    为什么必须这样：直接 write_text 覆盖时，若写到一半断电/崩溃/被强杀，
    原文件就变成半截 JSON —— 下次启动读失败会被当成「没有数据」，
    用户的饮水记录就无声无息丢了。os.replace 在同一分区上是原子的：
    要么旧文件完整、要么新文件完整，不存在中间态。
    """
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def archive_day(data):
    """
    把一份「昨天的数据」存进 history/YYYY-MM-DD.json。

    跨天重置前调用。存不下（磁盘满/权限）也不影响主流程 —— 记日志即可。
    """
    try:
        day = data.get("date")
        if not day:
            return
        HISTORY_DIR.mkdir(parents=True, exist_ok=True)
        _atomic_write(HISTORY_DIR / f"{day}.json",
                      json.dumps(data, ensure_ascii=False, indent=2))
    except Exception as e:
        log_error(f"archive_day failed: {e}")


def load_history(limit=30):
    """
    读回最近 limit 天的历史存档，按日期升序返回 [data, ...]。

    只读 history/ 目录，不影响 today.json。
    """
    out = []
    try:
        if not HISTORY_DIR.exists():
            return out
        files = sorted(HISTORY_DIR.glob("*.json"))[-limit:]
        for f in files:
            try:
                out.append(json.loads(f.read_text(encoding="utf-8")))
            except Exception:
                continue
    except Exception as e:
        log_error(f"load_history failed: {e}")
    return out


def load_config():
    try:
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_config(cfg):
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        _atomic_write(CONFIG_FILE,
                      json.dumps(cfg, ensure_ascii=False, indent=2))
    except Exception as e:
        log_error(f"save_config failed: {e}")


def log_error(msg):
    """打包后没有控制台，日志文件是唯一的排查手段"""
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        # 超过 64KB 就清空，避免无限增长
        if ERROR_LOG.exists() and ERROR_LOG.stat().st_size > 64 * 1024:
            ERROR_LOG.unlink()
        with open(ERROR_LOG, "a", encoding="utf-8") as f:
            f.write(f"[{dt.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}\n")
    except Exception:
        pass


def today_str():
    return dt.date.today().isoformat()


def load_data():
    """
    加载今日数据，跨天自动归档 + 重置。

    读文件失败时**不能直接丢掉**：先把坏文件改名存证（today.broken.json），
    再重建 —— 否则一次写盘中断就会让用户的记录无声消失，且无从追查。
    """
    t = today_str()
    if DATA_FILE.exists():
        try:
            data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
            if data.get("date") == t:
                return data
            # 跨天：把昨天那份整份存进 history/，再重新开始
            archive_day(data)
        except Exception as e:
            log_error(f"today.json 读取失败，保留坏文件后重建: {e}")
            try:
                DATA_FILE.replace(DATA_FILE.with_name("today.broken.json"))
            except Exception:
                pass
    data = {
        "date": t,
        "total": TOTAL_WATER_ML,
        "drunk": 0,
        "logs": [],
        "next_remind": None,
        "paused": False,
    }
    save_data(data)
    return data


def save_data(data):
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        _atomic_write(DATA_FILE,
                      json.dumps(data, ensure_ascii=False, indent=2))
    except Exception as e:
        log_error(f"save_data failed: {e}")


def trim_memory():
    """
    把进程的不活跃内存页交还系统（EmptyWorkingSet）。
    本程序绝大多数时间处于空闲，Python 运行时的大量代码页其实可以换出，
    修剪后任务管理器里显示的内存会从 ~40MB 降到个位数 MB。
    注意：必须用「真实进程句柄」，伪句柄会失败（GetLastError=6）。
    """
    try:
        k32 = ctypes.windll.kernel32
        # PROCESS_QUERY_INFORMATION | PROCESS_SET_QUOTA
        h = k32.OpenProcess(0x0500, False, os.getpid())
        if not h:
            h = k32.OpenProcess(0x1F0FFF, False, os.getpid())
        if h:
            ctypes.windll.psapi.EmptyWorkingSet(h)
            k32.CloseHandle(h)
    except Exception as e:
        log_error(f"trim_memory failed: {e}")


def work_window(now=None):
    """返回今天的 (上班时间, 下班时间)"""
    now = now or dt.datetime.now()
    ws = now.replace(hour=WORK_START[0], minute=WORK_START[1], second=0, microsecond=0)
    we = now.replace(hour=WORK_END[0], minute=WORK_END[1], second=0, microsecond=0)
    return ws, we


def lunch_window(now=None):
    """返回今天的 (午休开始, 午休结束)。午休时段不提醒，也不计入喝水进度。"""
    now = now or dt.datetime.now()
    ls = now.replace(hour=LUNCH_START[0], minute=LUNCH_START[1], second=0, microsecond=0)
    le = now.replace(hour=LUNCH_END[0], minute=LUNCH_END[1], second=0, microsecond=0)
    return ls, le


def is_lunch(now=None):
    """当前是否处于午休时段"""
    now = now or dt.datetime.now()
    ls, le = lunch_window(now)
    return ls <= now < le


def effective_elapsed_min(now, ws):
    """
    从上班到现在，扣掉午休已经过去的那一段，得到「有效工作时间」（分钟）。

    这是让进度计算正确的关键：9:00-18:30 共 570 分钟，减去 90 分钟午休
    只剩 480 分钟有效时间。如果不扣，「该喝多少」会被高估 19%，
    导致一到下午就误判为「落后」，白白催得比该催的频率更急。
    """
    now = now or dt.datetime.now()
    ls, le = lunch_window(now)
    elapsed = (now - ws).total_seconds() / 60
    if elapsed <= 0:
        return 0.0
    # 与 [上班, 现在] 重叠的午休时长
    overlap_s = max(0.0, (min(now, le) - ls).total_seconds() / 60)
    return max(0.0, elapsed - overlap_s)


def effective_total_min(now=None):
    """一整天扣掉午休后的有效工作分钟数（默认 570 - 90 = 480）"""
    now = now or dt.datetime.now()
    ws, we = work_window(now)
    ls, le = lunch_window(now)
    lunch = max(0.0, (le - ls).total_seconds() / 60)
    return max(1.0, (we - ws).total_seconds() / 60 - lunch)


def next_work_instant(now):
    """
    返回「下一个允许提醒的时刻」。
    只在午休期间有意义：进入午休时把提醒推到午休结束（13:30）。
    """
    now = now or dt.datetime.now()
    ls, le = lunch_window(now)
    if ls <= now < le:
        return le
    return now


def schedule_next(data, now=None):
    """
    按「已喝量 vs 期望进度」的偏差动态排下一次提醒：
      落后 -> 压缩间隔；超前 -> 拉长间隔；临近下班 -> 摊平剩余量
    午休时段整段跳过，且进度按「有效工时」算（不含午休 90 分钟）。
    """
    now = now or dt.datetime.now()
    ws, we = work_window(now)
    ls, le = lunch_window(now)

    # 有效工时：总时长扣掉午休；已过时长同样扣掉已发生的午休
    total_min = effective_total_min(now)
    elapsed_min = effective_elapsed_min(now, ws)

    drunk, total = data["drunk"], data["total"]
    expected = min(total, (elapsed_min / total_min) * total)
    deviation = drunk - expected

    interval = BASE_INTERVAL_MIN
    if deviation <= -100:
        interval = MIN_INTERVAL_MIN
    elif deviation <= -30:
        interval = 35
    elif deviation >= 150:
        interval = MAX_INTERVAL_MIN
    elif deviation >= 60:
        interval = 70

    # 刚上班还一口没喝：15 分钟后先提醒一次，别让人干等到快中午
    if drunk == 0 and elapsed_min < 30:
        interval = 15

    # 临近下班：剩余时间可能喝不完，把节奏压缩到剩余时间里
    # 注意：剩余时间要扣掉还没发生的午休，否则会误判「还有时间」而不加速
    remaining = total - drunk
    rem_s, rem_e = now, we
    overlap_s = max(0.0, (min(rem_e, le) - max(rem_s, ls)).total_seconds() / 60)
    remaining_min = (we - now).total_seconds() / 60 - overlap_s
    if remaining > 0 and remaining_min <= interval * 3:
        n = max(1, int(remaining_min / interval))
        new_interval = remaining_min / n
        # 摊平只用来加速，不允许比正常间隔更慢
        new_interval = max(MIN_INTERVAL_MIN, min(new_interval, interval))
        next_time = now + dt.timedelta(minutes=new_interval)
    else:
        next_time = now + dt.timedelta(minutes=interval)

    # 如果下一次提醒正好落进午休，推迟到午休结束
    if ls <= next_time < le:
        next_time = le

    if next_time >= we:
        next_time = we - dt.timedelta(minutes=1)

    data["next_remind"] = next_time.isoformat()
    save_data(data)
    return next_time


# ============ 图标绘制 ============
def draw_tray_icon(percent, size=64):
    """托盘图标：外圈进度环 + 中心水滴"""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    pad, ring_w = 4, 7
    box = [pad, pad, size - pad - 1, size - pad - 1]

    # 背景圆环
    d.arc(box, 0, 360, fill=(205, 222, 240, 255), width=ring_w)
    # 进度弧（12 点方向起，顺时针）
    pct = max(0, min(100, percent))
    if pct > 0:
        end_angle = -90 + 360 * pct / 100.0
        d.arc(box, -90, end_angle, fill=(33, 150, 243, 255), width=ring_w)

    # 中心水滴
    cx, cy = size / 2.0, size * 0.56
    r = size * 0.155
    fill = (33, 150, 243, 255)
    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=fill)
    d.polygon([(cx, cy - r * 2.15), (cx - r * 1.02, cy - r * 0.12),
               (cx + r * 1.02, cy - r * 0.12)], fill=fill)
    # 高光（细长椭圆，贴着水滴左上）
    d.ellipse([cx - r * 0.55, cy - r * 0.52, cx - r * 0.16, cy + r * 0.16],
              fill=(255, 255, 255, 120))
    return img


def draw_app_icon(size=256):
    """程序图标（exe 用）：纯水滴，不带进度环，放大后更清晰"""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    s = size / 256.0

    def sc(v):
        return v * s

    # 背景圆角方块
    d.rounded_rectangle([0, 0, size - 1, size - 1], radius=sc(56),
                        fill=(33, 150, 243, 255))
    # 水滴
    cx, cy = size / 2.0, size * 0.60
    r = size * 0.20
    white = (255, 255, 255, 255)
    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=white)
    d.polygon([(cx, cy - r * 2.35), (cx - r * 1.05, cy - r * 0.10),
               (cx + r * 1.05, cy - r * 0.10)], fill=white)
    # 高光
    d.ellipse([cx - r * 0.62, cy - r * 0.50, cx - r * 0.02, cy + r * 0.22],
              fill=(190, 225, 255, 190))
    return img


# ============ 开机自启 ============
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
# 用户主动关闭自启后留下的标记（存在则不再自动开启，尊重用户选择）
AUTOSTART_OPT_OUT = DATA_DIR / "no_autostart"


def autostart_exe_path():
    """打包后返回 exe 路径；未打包返回 None"""
    if getattr(sys, "frozen", False):
        return sys.executable
    return None


def ensure_autostart():
    """
    打包运行时：
      - 首次运行 -> 默认开启开机自启
      - exe 被移动过 -> 自动修正注册表里的路径
      - 用户曾主动关闭 -> 不打扰
    """
    if not getattr(sys, "frozen", False):
        return
    if AUTOSTART_OPT_OUT.exists():
        return
    try:
        import winreg
        exe = sys.executable
        desired = f'"{exe}" --autostart'
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
                current, _ = winreg.QueryValueEx(k, APP_NAME)
            if current == desired:
                return                 # 已正确，无需改动
            if current:
                log_error(f"autostart path changed: {current} -> {desired}")
        except FileNotFoundError:
            pass                       # 首次运行
        set_autostart(True)
    except Exception as e:
        log_error(f"ensure_autostart failed: {e}")


def is_autostart_enabled():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, APP_NAME)
            return True
    except Exception:
        return False


def set_autostart(enable):
    """写入/删除 HKCU 自启项。返回 (成功?, 提示)"""
    exe = autostart_exe_path()
    if enable and not exe:
        return False, "未打包为 exe，暂不支持开机自启"
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                            winreg.KEY_SET_VALUE) as k:
            if enable:
                winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ,
                                  f'"{exe}" --autostart')
            else:
                try:
                    winreg.DeleteValue(k, APP_NAME)
                except FileNotFoundError:
                    pass
        return True, ""
    except Exception as e:
        return False, str(e)


# ============ 首次运行引导 ============
FIRST_RUN_FLAG = DATA_DIR / ".welcomed"

WELCOME_TEXT = (
    "喝水提醒已启动。\n"
    "\n"
    "进度会常驻显示在任务栏右下角（像网速监控那样）：\n"
    "   点一下     —— 弹出菜单，选「喝 xx ml」记录喝水\n"
    "   按住拖动   —— 挪到你喜欢的位置（会自动记住）\n"
    "   右键       —— 同一个菜单\n"
    "\n"
    "提醒：工作日 9:00-18:30 之间，系统每隔一段时间\n"
    "会自动提醒你喝水（右下角弹通知 + 提示音）。\n"
    "午休 12:00-13:30 不打扰，下班后和周末也静默。\n"
    "喝得慢会催得勤一些，喝得够会少打扰你。\n"
    "\n"
    "托盘里也有一个水滴图标（可能藏在 ▲ 展开箭头里），\n"
    "右键它可以做同样的操作。\n"
    "\n"
    "目标 2000ml，已自动开启开机自启。"
)


def _popup(text, title, flags=0x40):
    """在线程里弹原生对话框，避免阻塞托盘消息循环"""
    threading.Thread(
        target=lambda: ctypes.windll.user32.MessageBoxW(None, text, title, flags),
        daemon=True,
    ).start()


def show_welcome_tip():
    """首次运行引导（只弹一次）"""
    if FIRST_RUN_FLAG.exists():
        return
    try:
        FIRST_RUN_FLAG.parent.mkdir(parents=True, exist_ok=True)
        FIRST_RUN_FLAG.write_text("ok\n", encoding="utf-8")
    except Exception:
        pass
    _popup(WELCOME_TEXT, "喝水提醒 · 首次运行")


# ============ 全局鼠标监听 ============
class MouseWatcher:
    """
    全局低级鼠标钩子（WH_MOUSE_LL）。

    为什么非要用它：

    任务栏（Shell_TrayWnd）本身是置顶窗口，而且会在被点到时把自己重新
    提到最前。任何"悬浮在任务栏上"的小窗口都会被它反复压下去 —— 被压下去
    的那一刻点击就落到任务栏上，表现就是「点了没反应」。实测靠高频置顶也
    追不上（成功率只有两成）。

    所以这里干脆不让窗口自己接鼠标，改成在系统层面监听全局点击：
    只要落点在我们的显示矩形内就接管，窗口被谁盖住都不影响。

    钩子回调运行在独立线程，只做「坐标入队」这一件事，具体处理交给主线程，
    避免拖慢系统的鼠标响应。
    """

    WH_MOUSE_LL = 14
    WM_LBUTTONDOWN = 0x0201
    WM_LBUTTONUP = 0x0202
    WM_RBUTTONDOWN = 0x0204

    # 只放行这三类。鼠标移动每秒上百次，全部入队会把 Python 队列撑爆，
    # 白白吃掉 CPU —— 拖动时改用主线程轮询光标位置来跟（见 _track_drag）。
    WANTED = (WM_LBUTTONDOWN, WM_LBUTTONUP, WM_RBUTTONDOWN)

    def __init__(self):
        self.events = queue.Queue()
        self.installed = False
        self._hook = None
        self._proc = None
        self._thread = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="mouse-watcher")
        self._thread.start()

    def stop(self):
        try:
            if self._hook:
                ctypes.windll.user32.UnhookWindowsHookEx(self._hook)
        except Exception:
            pass
        self._hook = None
        self.installed = False

    def _run(self):
        u32 = ctypes.windll.user32
        k32 = ctypes.windll.kernel32
        wanted = self.WANTED

        class MSLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [("pt", wintypes.POINT),
                        ("mouseData", wintypes.DWORD),
                        ("flags", wintypes.DWORD),
                        ("time", wintypes.DWORD),
                        ("dwExtraInfo", ctypes.c_void_p)]

        HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int,
                                      wintypes.WPARAM, wintypes.LPARAM)

        # 必须显式声明参数类型：lparam 在 64 位下是 64 位整数，
        # 不声明的话 ctypes 会按 c_int（32 位）去传，指针值一超范围就
        # 抛 OverflowError —— 钩子会静默失效，很难查。
        u32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC,
                                          ctypes.c_void_p, wintypes.DWORD]
        u32.SetWindowsHookExW.restype = ctypes.c_void_p
        u32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                       wintypes.WPARAM, wintypes.LPARAM]
        u32.CallNextHookEx.restype = ctypes.c_ssize_t
        u32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]

        def _proc(ncode, wparam, lparam):
            # 这个回调跑在系统的鼠标输入路径上，必须极快返回，
            # 所以这里只做「坐标入队」，一切判断留给主线程。
            if ncode == 0 and wparam in wanted:
                try:
                    info = ctypes.cast(
                        lparam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                    self.events.put((wparam, info.pt.x, info.pt.y))
                except Exception:
                    pass
            return u32.CallNextHookEx(None, ncode, wparam, lparam)

        self._proc = HOOKPROC(_proc)
        self._hook = u32.SetWindowsHookExW(self.WH_MOUSE_LL, self._proc,
                                           None, 0)
        if not self._hook:
            log_error(f"mouse hook install failed: {k32.GetLastError()}")
            return
        self.installed = True
        log_error("mouse hook installed")
        msg = wintypes.MSG()
        while u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            u32.TranslateMessage(ctypes.byref(msg))
            u32.DispatchMessageW(ctypes.byref(msg))
        try:
            u32.UnhookWindowsHookEx(self._hook)
        except Exception:
            pass


# ============ 任务栏常驻显示 ============
class TaskbarDisplay:
    """
    在任务栏上常驻一行进度（类似 TrafficMonitor 的网速显示）。

    实现要点：
      - tkinter 无边框窗口 overrideredirect(True)
      - **挂成任务栏（Shell_TrayWnd）的子窗口**，而不是做置顶的浮动窗口。
        任务栏自己是置顶窗口，而且会同步把自己重新提到置顶带最前面 ——
        实测连续 20 次 SetWindowPos(HWND_TOPMOST) 都压不过它，浮动窗口
        会被整个盖住（详见 _build_windows 的说明）。
      - 用 -transparentcolor 抠掉背景，只留文字，视觉上"长"在任务栏里。
        注意：抠图必须在「挂上任务栏之后」设，顺序颠倒就永远画不出来。
      - 鼠标交互走全局鼠标钩子（见 MouseWatcher）：抠掉的透明区点击会
        穿透，而钩子只按坐标判定，跟谁在 Z 序上面无关。
      - tkinter 必须跑在主线程，pystray 跑在子线程（见 main()）
    """

    TRANSPARENT_KEY = "#010203"      # 抠图用键色，几乎不可能与文字撞色
    PAD_X = 6
    # 按下后移动超过这么多像素才算「拖动」。阈值太小的话，在任务栏上
    # 单击时的手抖会被误判成拖动：菜单不弹，窗口还跟着光标挪走 ——
    # 一旦跑到别处并被记住，用户就会觉得「程序在运行但任务栏上找不到」。
    # 实测真手单击时抖动常有 5~8px，所以留到 10px。
    DRAG_THRESHOLD = 10
    WINDOW_TITLE = "喝水进度"        # 显示窗口标题，用于挂靠校验与残留清扫
    # ★ 悬浮版的显示窗口另起一个标题：经典版启动时会按标题清扫「残留窗口」，
    #   若两版同名，经典版会把悬浮版的窗口当成垃圾杀掉。
    FLOAT_TITLE = "喝水进度-F"       # 仅悬浮版使用（见 _build_float_window）
    # 窗口几何的合法区间。子窗口的几何一旦被写坏（实测见过 32767，正是
    # 16 位有符号整数的上限，说明值溢出/未初始化），窗口会占满整个显示区
    # 却什么都画不出来 —— 表现就是「任务栏上什么都没有」。这里上下都夹住。
    MIN_W, MAX_W = 40, 900
    MIN_H, MAX_H = 14, 80
    # 挂靠任务栏失败后的重试次数上限。_tick 每秒会调一次 _retry_attach，
    # 所以这个数字大致等于「最多坚持多少秒」。任务栏重建期间它会短暂消失，
    # 等个几十秒是正常的，给足余量。
    MAX_ATTACH_RETRIES = 120

    def __init__(self, app):
        import tkinter as tk
        from tkinter import font as tkfont
        self.tk = tk
        self.tkfont = tkfont
        self.app = app

        # ★ 常驻解释器宿主：整个进程唯一、永不销毁的 Tk root。
        #   它只当事件泵 + 解释器挂载点（withdraw 隐藏，不可见）。
        #   真正显示的窗口用 Toplevel（见 _build_windows）——任务栏重建时
        #   被 explorer 连坐销毁的只是 Toplevel，解释器和消息泵毫发无损。
        #   为什么必须这样：实测重建路径「destroy 唯一 root 再 tk.Tk()」
        #   会让新窗口永远 unmapped（Tk 内部 map 状态死锁：deiconify
        #   每秒调用都无效、几何请求与真实矩形脱节、DWM 不合成），
        #   表现正是「一切状态正常、屏幕上却什么都没有」。
        self.tk_root = tk.Tk()
        self.tk_root.title("喝水提醒内核")
        self.tk_root.withdraw()

        self.cfg = load_config()
        # 用户拖动过的位置 [x, y]，用的是**任务栏客户区坐标**；
        # 为空表示用默认位置。
        self._manual_pos = self.cfg.get("display_pos")
        self._drag = None

        # 这些状态位要在 _build_windows() 之前备好，那儿会用到
        self.FONT_SIZE = 12
        self.PAD_X = 6
        self._fg, self._outline = self._pick_colors()
        self._font = None
        self._last_text = None
        self._last_geom = None       # (屏幕x, 屏幕y, w, h)：给钩子判定落点用
        self._last_pos = None        # (客户区x, 客户区y, w, h)：避免重复摆放
        self._size = (140, 28)
        self._panel_open = False
        self._menu_open = False      # 原生菜单打开期间不响应钩子
        self._hook_drag = None       # 拖动中的按下点 / 原始位置
        self._watch_pending = False  # 轮询调度去重（防嵌套循环下越滚越多）
        self._tick_pending = False
        self._top_pending = False
        self._theme_tick = 0
        self._attach_retries = 0     # 挂靠任务栏的已重试次数
        self._geom_bad_strikes = 0   # 几何异常连续次数
        self._child_mode = False     # 是否成功挂成任务栏的子窗口
        self._tray_hwnd = 0          # 挂靠的任务栏窗口
        self._client_origin = (0, 0)  # 任务栏客户区原点（屏幕坐标）
        self._root_lost_logged = False
        self.root = None
        self.hot = None
        # Tom 头像：PhotoImage 必须挂在 root 上，root 重建后要整体重做，
        # 所以这里只放初始占位，真正的加载在 _build_windows -> _init_avatars
        self._avatars = None
        self._avatar_px = 0
        # 窗口状态转储（诊断用）：WR_DUMP_WIN=1 时，启动后 25 秒内每秒转储
        self._dump_on = bool(os.environ.get("WR_DUMP_WIN"))
        self._dump_until = (dt.datetime.now().timestamp() + 25
                            if self._dump_on else 0)
        # 命中诊断：WR_DBG_HIT=1 时打印每次点击的坐标与判定（平时零开销）
        self._dbg_hit = bool(os.environ.get("WR_DBG_HIT"))

        # ---- 悬浮窗（Tom）状态 ----
        # 开关来自配置；位置独立保存（屏幕坐标，不受任务栏重建影响）
        self._float_enabled = bool(self.cfg.get("float_enabled", False))
        self._float_pos = self.cfg.get("float_pos")      # [x, y] 屏幕坐标
        self._float_win = None            # Toplevel
        self._float_canvas = None
        self._float_av = None             # 悬浮窗自己的 PhotoImage（重新渲染）
        self._float_menu = None           # 左侧选项面板 Toplevel
        self._float_menu_rows = []        # [(y0, y1, idx)] 命中判定
        self._float_last_key = None       # 头像缓存签名
        self._float_drag = None           # 拖动状态
        self._float_save_job = None       # 位置保存的 after id
        self._float_anim_job = None       # 动画的 after id

        # ---- 倒水交互（长按 Tom → 舞台面板 → 倒水 → 一饮而尽）----
        self._pour_stage = None           # 舞台面板 Toplevel
        self._pour_canvas = None
        self._pour_job = None             # 舞台动画/计时的 after id
        self._pour_t0 = None              # 进入倒水模式的时刻
        self._pour_armed = False          # 是否已进入倒水模式
        self._pour_ml = 0                 # 当前累计（实时显示用）
        self._pour_frames = None          # PhotoImage 帧缓存 {1..5}
        self._pour_cur_frame = 0
        self._pour_on_done = None         # 动画播完的回调
        self._pour_deferred_hit = False   # 倒水途中是否达标（动画完再提示）
        # ---- 悬浮窗「原地喝水动画」（v2，不走舞台面板）----
        self._inplace_frames = None       # PhotoImage 帧缓存 {1..8}
        self._inplace_frames_root = None
        self._inplace_job = None          # 逐帧动画的 after id
        self._inplace_playing = False     # 是否正在播（播期间禁止重入）
        self._inplace_saved_bubble = None # 播完要还原的气泡状态
        self._inplace_asset_dir = None    # 覆盖素材目录（自检用）
        # 悬停水壶光标
        self._kettle_win = None           # 跟着鼠标跑的水壶小窗
        self._kettle_photo = None
        self._kettle_job = None
        self._kettle_inside = False

        # 位置一旦存到任务栏之外（误拖动、换分辨率、任务栏换边），窗口就再也
        # 看不见了 —— 现象正是「程序在运行，但屏幕上找不到」。所以加载时必须
        # 校验一次，不可信就丢掉、回到默认位置。
        if self._manual_pos and not self._pos_ok(self._manual_pos):
            log_error(f"丢弃无效的显示位置 {self._manual_pos}")
            self._manual_pos = None
            self.cfg["display_pos"] = None
            save_config(self.cfg)

        # 启动前先清扫上一次运行意外留下的残留窗口（崩溃、强杀、任务栏重建
        # 之后没清干净等）。残留窗口会挂在任务栏上占住一片显示区，还常常
        # 带着垃圾几何（实测 60x32767），把新窗口盖住、挡住 —— 表现就是
        # 「程序在跑但任务栏上什么都没有」。必须在建窗之前扫。
        self._sweep_orphans()

        self._build_windows()

        # ---- 输入后端：全局鼠标钩子 ----
        self.watcher = MouseWatcher()
        self.watcher.start()

        self.refresh()
        # 扩展样式改过之后 DWM 的窗口表面是空的，必须主动重绘一次，
        # 否则屏幕上就是一片透明 —— 状态全对却「看不见」。
        self.root.after(120, lambda: self._repaint("init"))
        self.root.after(1500, lambda: self._repaint("init-late"))
        # 启动 8 秒后按「任务栏实际底色」校正一次配色
        # （这时候窗口位置已经稳定，采样才准）
        self.root.after(8000, self._apply_theme)
        self.root.after(20000, self._redraw_loop)
        self.root.after(500, self._tick)
        # 已经挂成任务栏的子窗口了，就不再需要跟谁抢置顶
        if not self._child_mode:
            self.root.after(TOP_KEEP_MS, self._keep_top)
        self.root.after(30, self._watch_loop)
        # 钩子是异步安装的，等它稳定下来再决定用哪套输入方案
        self.root.after(1200, self._decide_input_backend)

    # ---------- 建窗（可重复调用：任务栏重建时会再来一次）----------
    def _build_windows(self):
        """
        建显示窗口，并**把它挂到任务栏上**。

        为什么必须挂上去：任务栏（Shell_TrayWnd）自己是置顶窗口，而且会同步
        把自己重新提到置顶带的最前面。实测连续 20 次 SetWindowPos(HWND_TOPMOST)
        （间隔 50ms）都压不过它 —— 所以「浮动窗口 + 抢置顶」这条路是死的：
        窗口坐标、显隐、置顶位全都正常，屏幕上却什么都没有，因为它被任务栏
        整个盖住了。挂成任务栏的子窗口之后就变成任务栏的一部分，永远画在它
        的背景之上。

        建窗顺序不能改（顺序错了就永远画不出来）：
          1. 建窗、改扩展样式、SetParent 到 Shell_TrayWnd
          2. 最后才设 -transparentcolor

        原因：只要在挂到任务栏之前碰过 -transparentcolor，窗口就变成分层窗口，
        此后即使 SetParent 成功、样式位和颜色键都还在，DWM 也再不会合成它，
        而且补救不回来。实测同一份代码，先设后挂 = 0 像素，先挂后设 = 1509 像素。
        """
        tk = self.tk
        tkfont = self.tkfont

        # ---- 窗口 1：显示。抠掉背景只留文字，看起来像长在任务栏里 ----
        # ★ Toplevel 而非 tk.Tk()：master 是常驻的 tk_root（见 __init__）。
        #   任务栏重建时只重建这个 Toplevel，解释器/事件泵不重建，
        #   从根上避开「重建后永不 map」的死锁。
        self.root = tk.Toplevel(self.tk_root)
        self.root.title(self.WINDOW_TITLE)
        self.root.overrideredirect(True)             # 去掉边框和标题栏
        self.root.configure(bg=self.TRANSPARENT_KEY)
        # 注意：这里故意不设 -topmost、不设 -transparentcolor，见上面的顺序说明

        # 文字用 Canvas 自绘：外面套一圈描边，颜色按任务栏深浅自动选。
        #
        # 为什么要描边：窗口背景被 -transparentcolor 抠掉了，文字直接叠在
        # 任务栏上。一色浅蓝在「深色任务栏」上很清楚，可一旦用户的系统换了
        # 浅色主题（浅蓝压浅灰），对比度只剩 1.4:1 —— 就变成「程序在跑但看
        # 不见」。加一圈相反明度的描边后，两种任务栏上都清晰。
        try:
            self._font = tkfont.Font(family="微软雅黑", size=self.FONT_SIZE,
                                     weight="bold")
        except Exception:
            self._font = tkfont.Font(size=self.FONT_SIZE, weight="bold")
        self.canvas = tk.Canvas(self.root, bg=self.TRANSPARENT_KEY,
                                highlightthickness=0, bd=0,
                                width=self._size[0], height=self._size[1])
        self.canvas.pack(fill="both", expand=True)
        self.root.update_idletasks()

        # ---- Tom 头像：root 建好才能建 PhotoImage；失败自动退回纯文字 ----
        self._init_avatars()

        # 点击不要抢走当前窗口的焦点（在挂到任务栏之前设好）
        self._no_activate(self.root, topmost=False)

        # ---- 挂到任务栏 ----
        # ★ 任务栏重建的瞬间 Shell_TrayWnd 是**不存在**的（要等资源管理器把
        # 它拉起来）。实测日志：重建后立刻挂靠 → 找不到 Shell_TrayWnd →
        # 退回 topmost 模式 → 而 topmost 在任务栏区域必然被压住 → 屏幕上
        # 什么都没有，而且程序认为自己已经「修好了」，再也不重试。
        # 所以这里先等任务栏回来（最多约 6 秒），再动手。
        if not self._wait_for_taskbar():
            log_error("等待任务栏超时，先按降级模式建窗，稍后重试挂靠")
        self._child_mode = self._reparent_to_taskbar(self.root)
        if not self._child_mode:
            log_error("attach to taskbar FAILED, fallback to topmost")
            try:
                self.root.attributes("-topmost", True)
            except Exception:
                pass
            self._no_activate(self.root, topmost=True)
            # 降级不代表放弃：安排一次「重新挂靠」的机会（见 _retry_attach）
            self._schedule_attach_retry()

        # ---- 抠图：必须在挂上任务栏之后（顺序颠倒 = 永远画不出来）----
        try:
            self.root.attributes("-transparentcolor", self.TRANSPARENT_KEY)
        except Exception as e:
            log_error(f"transparentcolor failed: {e}")

        # ---- 窗口 2：兜底热区 ----
        # 抠掉的透明区域点击会穿透，所以叠一层 alpha=0.01 的窗口接鼠标事件。
        # 正常情况下由全局钩子接管（装不上才用它）。
        try:
            self.hot = tk.Toplevel(self.root)
            self.hot.overrideredirect(True)
            self.hot.configure(bg="#000000", cursor="hand2")
            self.hot.bind("<ButtonPress-1>", self._on_press)
            self.hot.bind("<B1-Motion>", self._on_motion)
            self.hot.bind("<ButtonRelease-1>", self._on_release)
            self.hot.bind("<Button-3>", self._on_right_click)
            try:
                self.hot.attributes("-toolwindow", True)
            except Exception:
                pass
            self.hot.update_idletasks()
            self._no_activate(self.hot, topmost=False)
            if self._child_mode:
                # 和显示窗口一起挂进任务栏，才能真的接到点击
                self._reparent_to_taskbar(self.hot)
            else:
                try:
                    self.hot.attributes("-topmost", True)
                except Exception:
                    pass
            # alpha 放在最后：半透明让它肉眼不可见，但照样能接收点击
            self.hot.attributes("-alpha", 0.01)
        except Exception as e:
            log_error(f"hot window failed: {e}")
            self.hot = None

        self._last_pos = None
        self._last_geom = None
        self.place(force=True)

        # ★ 挂靠完成后立刻把 map「做实」：显式 deiconify + update 同步
        #   泵光事件队列。实测重建场景下窗口可能停在 withdrawn（见
        #   _remap_check 的注释），在挂靠现场先拉一把，比事后巡检快。
        try:
            self.root.deiconify()
            self.root.update()
            if not self.root.winfo_ismapped():
                log_error(f"挂靠后 map 异常 wm_state={self.root.wm_state()}")
        except Exception as e:
            log_error(f"post-attach map failed: {e}")

        # ---- 悬浮窗（可选）：等主窗站稳再建，避免和挂靠抢事件队列 ----
        if self._float_enabled:
            self.root.after(300, self._build_float_window)

    # ---------- 挂靠任务栏 ----------
    def _wait_for_taskbar(self, timeout=6.0):
        """
        等任务栏完整就绪（Shell_TrayWnd + TrayNotifyWnd 双确认）。

        任务栏重建时它会消失一小会儿（资源管理器需要时间把它拉起来）。
        在这期间挂靠必然失败，而失败后如果退回 topmost 模式，窗口就会被
        任务栏盖住 —— 正是「程序在跑但任务栏上看不到」。

        ★ 只等 Shell_TrayWnd 出现还不够：那只是外壳刚建出来，explorer
        还在往里填结构（托盘区、任务按钮区……）。实测过早挂靠会让新窗口
        掉进 Tk 的 withdrawn 死锁（wm_state 卡 withdrawn、deiconify/
        update 全部无效、表面空白、DWM 不合成，屏幕上什么都没有），且
        是否踩中是随机的——赶在 explorer 结构初始化完成前挂靠就容易中招。
        所以除了 Shell_TrayWnd，还要等 TrayNotifyWnd（托盘区，任务栏
        最后一批就绪的部件之一）出现，再额外稳 300ms 才动手。
        """
        try:
            u32 = ctypes.windll.user32
            deadline = time.time() + timeout
            while time.time() < deadline:
                tray = u32.FindWindowW("Shell_TrayWnd", None)
                if tray and u32.FindWindowExW(tray, 0, "TrayNotifyWnd", None):
                    time.sleep(0.3)         # 结构齐了再稳一手
                    return True
                time.sleep(0.2)
            return False
        except Exception as e:
            log_error(f"wait taskbar failed: {e}")
            return False

    def _schedule_attach_retry(self, delay=2000):
        """
        挂靠失败后的重试。

        降级到 topmost 模式只是「先让窗口存在」，并不是终态 ——
        topmost 在任务栏区域必然被压住，用户还是看不见。所以过一会儿
        再试着挂一次，成功就把窗口从降级状态拉回来。
        """
        if self._child_mode:
            return
        # 计数与上限统一由 _retry_attach 管（_tick 也会直接调它）
        try:
            self.root.after(delay, self._retry_attach)
        except Exception as e:
            log_error(f"schedule attach retry failed: {e}")

    def _retry_attach(self):
        """重新尝试把窗口挂到任务栏（仅在当前处于降级模式时有效）"""
        try:
            if self.root is None or self._child_mode:
                return
            # 上限保护放在这里：_tick 每秒都会直接调这个方法，
            # 只在 _schedule_attach_retry 里计数是拦不住的。
            if self._attach_retries >= self.MAX_ATTACH_RETRIES:
                return
            self._attach_retries += 1
            u32 = ctypes.windll.user32
            if not u32.FindWindowW("Shell_TrayWnd", None):
                return                              # 任务栏还没起来，下次再说
            log_error(f"重试挂靠任务栏（第 {self._attach_retries} 次）")
            if self._reparent_to_taskbar(self.root):
                self._child_mode = True
                self._attach_retries = 0      # 挂上了，下次重建重新给足余量
                # 挂上之后要摘掉降级模式留下的置顶属性与样式
                try:
                    self.root.attributes("-topmost", False)
                except Exception:
                    pass
                if self.hot is not None:
                    try:
                        self._reparent_to_taskbar(self.hot)
                        self.hot.attributes("-topmost", False)
                    except Exception:
                        pass
                self._last_pos = None
                self._last_geom = None
                self.place(force=True)
                self._repaint("attach-retry")
                log_error("挂靠任务栏成功（重试）")
        except Exception as e:
            log_error(f"retry attach failed: {e}")

    def _reparent_to_taskbar(self, win):
        """
        把窗口挂成任务栏（Shell_TrayWnd）的子窗口。

        调用者必须保证这个窗口**此前从未设置过 -transparentcolor**：
        分层窗口一旦挂到别的进程下，DWM 就再也不合成它，而且补救不回来
        （见 _build_windows 顶部的实测数据）。

        顺带说明样式处理：SetParent 不会自动改样式，必须自己把 WS_POPUP
        换成 WS_CHILD，否则跨进程挂靠会连同桌面的裁剪规则一起出错。
        """
        try:
            u32 = ctypes.windll.user32
            self._bind_win32()
            tray = u32.FindWindowW("Shell_TrayWnd", None)
            if not tray:
                log_error("找不到 Shell_TrayWnd")
                return False
            hwnd = int(win.frame(), 16)
            GWL_STYLE, GWL_EXSTYLE = -16, -20
            WS_CHILD, WS_POPUP = 0x40000000, 0x80000000
            WS_EX_NOACTIVATE, WS_EX_TOPMOST = 0x08000000, 0x00000008
            st = u32.GetWindowLongW(hwnd, GWL_STYLE)
            u32.SetWindowLongW(hwnd, GWL_STYLE, (st & ~WS_POPUP) | WS_CHILD)
            ex = u32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            u32.SetWindowLongW(hwnd, GWL_EXSTYLE,
                               (ex | WS_EX_NOACTIVATE) & ~WS_EX_TOPMOST)
            u32.SetParent(hwnd, tray)
            if u32.GetParent(hwnd) != tray:
                log_error(f"SetParent 失败 err={ctypes.windll.kernel32.GetLastError()}")
                return False
            # ★ 立刻抬到任务栏兄弟窗口的最上层。为什么要显式抬：
            # 全新启动时我们恰好是最后挂靠的，天然在 Z 序顶端；但任务栏
            # 重建场景下 explorer 往往还在继续创建它自己的子窗口 ——
            # 任务按钮区（MSTaskListWClass）横跨大半条任务栏且底色不透明，
            # 后创建的兄弟排在我们上面，把我们盖住。表现是「挂靠成功、
            # 几何健康、IsWindowVisible=True，屏幕上却什么都没有」。
            u32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0013)   # HWND_TOP
            self._tray_hwnd = tray
            self._refresh_client_origin()
            return True
        except Exception as e:
            log_error(f"reparent failed: {e}")
            return False

    @staticmethod
    def _bind_win32():
        """给要传负数（样式位）的 API 声明类型，否则 ctypes 会直接抛溢出"""
        u32 = ctypes.windll.user32
        u32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        u32.GetWindowLongW.restype = ctypes.c_long
        u32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int,
                                       ctypes.c_long]
        u32.SetWindowLongW.restype = ctypes.c_long
        u32.SetParent.argtypes = [wintypes.HWND, wintypes.HWND]
        u32.SetParent.restype = wintypes.HWND
        u32.GetParent.argtypes = [wintypes.HWND]
        u32.GetParent.restype = wintypes.HWND
        # Z 序巡检要用：查「谁在我们上面」
        u32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
        u32.GetWindow.restype = wintypes.HWND
        u32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND,
                                     ctypes.c_int, ctypes.c_int,
                                     ctypes.c_int, ctypes.c_int, wintypes.UINT]
        u32.SetWindowPos.restype = wintypes.BOOL
        # 清扫残留窗口要用的几个（64 位下 HWND 不声明会被截成 32 位）
        u32.EnumChildWindows.argtypes = [wintypes.HWND, ctypes.c_void_p,
                                         wintypes.LPARAM]
        u32.EnumChildWindows.restype = wintypes.BOOL
        u32.EnumWindows.argtypes = [ctypes.c_void_p, wintypes.LPARAM]
        u32.EnumWindows.restype = wintypes.BOOL
        u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND,
                                                 ctypes.POINTER(wintypes.DWORD)]
        u32.GetWindowThreadProcessId.restype = wintypes.DWORD
        u32.DestroyWindow.argtypes = [wintypes.HWND]
        u32.DestroyWindow.restype = wintypes.BOOL
        u32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u32.GetWindowRect.restype = wintypes.BOOL
        u32.IsWindowVisible.argtypes = [wintypes.HWND]
        u32.IsWindowVisible.restype = wintypes.BOOL

    def _refresh_client_origin(self):
        """记下任务栏客户区原点在屏幕上的位置（子窗口坐标 = 屏幕坐标 - 原点）"""
        try:
            u32 = ctypes.windll.user32
            pt = wintypes.POINT(0, 0)
            u32.ClientToScreen(self._tray_hwnd, ctypes.byref(pt))
            self._client_origin = (pt.x, pt.y)
        except Exception as e:
            log_error(f"client origin failed: {e}")
            self._client_origin = (0, 0)

    def _taskbar_rect(self):
        """任务栏客户区的屏幕矩形 (left, top, right, bottom)；拿不到返回 None"""
        try:
            u32 = ctypes.windll.user32
            tray = self._tray_hwnd or u32.FindWindowW("Shell_TrayWnd", None)
            if not tray:
                return None
            self._tray_hwnd = tray
            r = wintypes.RECT()
            u32.GetClientRect(tray, ctypes.byref(r))
            pt = wintypes.POINT(0, 0)
            u32.ClientToScreen(tray, ctypes.byref(pt))
            self._client_origin = (pt.x, pt.y)
            return (pt.x, pt.y, pt.x + r.right, pt.y + r.bottom)
        except Exception as e:
            log_error(f"taskbar rect failed: {e}")
            return None

    def _parent_alive(self):
        """
        挂靠关系还在吗？任务栏被重建（重启资源管理器等）就没了。

        ★ 必须和**当前**任务栏句柄比对，不能只判断 GetParent 非 0：
        任务栏重建后旧 Shell_TrayWnd 的句柄已经作废，但子窗口的 GetParent
        仍可能返回一个非 0 的陈旧句柄（指向已死的父窗口），于是被误判成
        「还活着」→ 永远不重建 → 屏幕上什么都没有，日志还一片正常。
        实测就是这么漏掉的：15:03 任务栏重建后程序认为无事发生。
        """
        if not self._child_mode:
            return True
        try:
            u32 = ctypes.windll.user32
            cur = u32.FindWindowW("Shell_TrayWnd", None)
            if not cur or not self._tray_hwnd or self._tray_hwnd != cur:
                return False          # 任务栏换了一个（或已不存在）
            hwnd = int(self.root.frame(), 16)
            if not u32.IsWindow(hwnd):
                return False
            # 父窗口必须**就是**当前任务栏，光非 0 不够
            return u32.GetParent(hwnd) == cur
        except Exception:
            return False

    def _cancel_afters(self):
        """
        取消挂在当前 root 上的所有定时任务。

        为什么必须做：重建窗口时旧 root 会被销毁，但它队列里已经排好的
        after 回调仍会在**旧解释器**上到点触发，而对应的 Tcl 命令已经被
        删掉了 —— 控制台就会冒一堆 `invalid command name "..._watch_loop"`。
        先取消干净，再由 _rebuild 在新 root 上重新点火。
        """
        try:
            for i in self.root.tk.call("after", "info"):
                try:
                    self.root.after_cancel(str(i))
                except Exception:
                    pass
        except Exception as e:
            log_error(f"cancel afters failed: {e}")

    def _rebuild(self):
        """
        任务栏被重建后重建整套窗口。

        注意：真实的场景里，挂在任务栏下面的窗口会被 Windows 一并销毁，
        这时**不能再让 Tk 去 destroy 它**（对已销毁窗口操作会让 Tcl 崩），
        所以先用 IsWindow 确认一下，没了就直接丢引用。

        ★ 但不能因此「跳过清理」：
        窗口一旦随任务栏销毁，Tk 侧的 frame() 会变成空串，int("", 16) 抛异常
        被吞掉 → 既没 destroy、Tcl 内部也没释放 → 旧窗口对象泄漏，
        和新建的窗口叠在一起（实测泄漏出两个 60x32767 的坏窗口，
        尺寸是 16 位整数溢出后的垃圾值，把整个显示区占满，字自然画不出来）。
        所以这里改成：句柄取不到也要照常 destroy（Tk 自己会处理已死窗口），
        最后再按标题把任务栏下所有残留清一遍。
        """
        try:
            log_error("任务栏已重建，重新挂靠显示窗口")
            u32 = ctypes.windll.user32
            self._cancel_afters()          # 旧链子必须断掉，否则会重复跑

            for w in (self.hot, self.root):
                if w is None:
                    continue
                # 先尽力 destroy —— 即便窗口已死，Tk 也能安全地把它从
                # 内部窗口表里摘掉。失败不影响后续清扫。
                try:
                    hw = None
                    try:
                        hw = int(w.frame(), 16)
                    except Exception:
                        pass
                    log_error(f"destroy 旧窗口 frame={hw}")
                    w.destroy()
                except Exception as e:
                    log_error(f"destroy 旧窗口失败（多半已随任务栏销毁）：{e}")

            self.root = None
            self.hot = None
            self._child_mode = False
            self._tray_hwnd = 0
            self._last_text = None
            self._last_pos = None
            self._last_geom = None
            self._size = (140, 28)
            self._watch_pending = False
            self._tick_pending = False
            self._top_pending = False
            self._hook_drag = None
            self._menu_open = False
            self._panel_open = False

            self._geom_bad_strikes = 0
            self._attach_retries = 0          # 新一轮重建，重试计数从头来
            if self._dump_on:
                self._dump_until = dt.datetime.now().timestamp() + 40
                self._dump_seq = 0
            self._sweep_orphans()          # 清扫任何残留的旧窗口（见该方法说明）

            self._build_windows()
            self.refresh()
            self._repaint("rebuild")
            # ★ 重建后的这一次即时 repaint 常常画进一个还没就绪的表面：
            # 资源管理器刚拉起时 DWM 对新任务栏的合成链路未必备好了，
            # 表现是「自愈成功、几何健康，但屏幕上 0 像素」，要等 20 秒
            # 后的 _redraw_loop 才恢复。和 __init__ 一样补两轮延迟重绘，
            # 把这个空窗压到 1.5 秒内。
            self.root.after(120, lambda: self._repaint("rebuild-early"))
            self.root.after(1500, lambda: self._repaint("rebuild-late"))
            # 重建后窗口可能短暂处于 withdrawn，由 _tick 的 deiconify 分支
            # 拉回；那条路径自己会 repaint，但为覆盖「拉回较晚」的情形，
            # 再补一道 3 秒兜底重绘。
            self.root.after(3000, lambda: self._repaint("rebuild-final"))
            # ★ 重建会再建一个热区窗口，必须重新决策一次输入后端 ——
            # 钩子是好的就用钩子、把热区窗口扔掉。漏了这一步的话，热区
            # 窗口会一直留在任务栏上（它是 TkTopLevel、和显示窗口同名，
            # 于是看起来就是「两个窗口叠着」）。
            self._decide_input_backend()

            # 悬浮窗挂在旧 root 下，随之一并没了 —— 按配置重建
            self._float_win = None
            self._float_canvas = None
            self._float_av = None
            self._float_last_key = None
            self._float_menu = None
            self._float_drag = None
            if self._float_enabled:
                self.root.after(300, self._build_float_window)

            # 在新 root 上重新点火（旧链子已被 _cancel_afters 断掉）
            self.root.after(30, self._watch_loop)
            self.root.after(1000, self._tick)
            self.root.after(20000, self._redraw_loop)
            # ★ 重建后 map 状态自愈探针：实测重建后 Tk 内部可能停在
            #   unmapped 状态（deiconify 无效、几何不提交、表面空，
            #   表现是「一切正常但屏幕上什么都没有」）。这里定期检查
            #   winfo_ismapped，发现没 map 就用「state normal +
            #   deiconify + update() 强驱事件队列」拉回来。
            self.root.after(500, lambda: self._remap_check(0))
            if not self._child_mode:
                self.root.after(TOP_KEEP_MS, self._keep_top)
        except Exception as e:
            log_error(f"rebuild failed: {e}")

    def _sweep_orphans(self):
        """
        把本进程遗留的显示窗口全部销毁（无论它现在挂在哪）。

        ★ 为什么不能只扫「任务栏的子窗口」：
        任务栏重建时，挂在它下面的窗口**不会立刻消失，而是先脱挂变成顶层
        窗口**（实测：parent 从 Shell_TrayWnd 变成 None，还带着 TOPMOST 位）。
        这时如果只 EnumChildWindows(Shell_TrayWnd) 去扫，什么都扫不到，
        于是旧窗口活了下来；等任务栏回来、新窗口挂上去，就变成两个窗口叠
        在任务栏上（实测重建后一直有 2 个）。所以两个地方都要扫：
          1. 当前任务栏下的子窗口
          2. 顶层窗口（脱挂后的落点）
        判定标准统一为「本进程 + 窗口类 TkTopLevel + 标题是我们的」，
        既不会误伤别的程序，也不会漏掉脱挂的那一个。
        """
        try:
            u32 = ctypes.windll.user32
            my_pid = ctypes.windll.kernel32.GetCurrentProcessId()
            killed = []

            def walker(parent):
                def cb(hwnd, lparam):
                    try:
                        cbuf = ctypes.create_unicode_buffer(64)
                        u32.GetClassNameW(hwnd, cbuf, 64)
                        if cbuf.value != "TkTopLevel":
                            return True
                        tbuf = ctypes.create_unicode_buffer(128)
                        u32.GetWindowTextW(hwnd, tbuf, 128)
                        if tbuf.value != self.WINDOW_TITLE:
                            return True
                        pid = wintypes.DWORD()
                        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                        if pid.value == my_pid:
                            r = wintypes.RECT()
                            u32.GetWindowRect(hwnd, ctypes.byref(r))
                            log_error(f"清扫残留窗口 hwnd={hwnd} "
                                      f"size={r.right-r.left}x{r.bottom-r.top} "
                                      f"parent={u32.GetParent(hwnd)}")
                            u32.DestroyWindow(hwnd)
                            killed.append(hwnd)
                    except Exception:
                        pass
                    return True
                return ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND,
                                          wintypes.LPARAM)(cb)

            tray = u32.FindWindowW("Shell_TrayWnd", None)
            if tray:
                u32.EnumChildWindows(tray, walker(tray), 0)
            # 脱挂后变成顶层窗口的那些也要扫
            u32.EnumWindows(walker(None), 0)
            if killed:
                log_error(f"共清扫残留窗口 {len(killed)} 个: {killed}")
        except Exception as e:
            log_error(f"sweep orphans failed: {e}")

    # ---------- 输入后端选择 ----------
    def _decide_input_backend(self):
        """
        钩子装上了就扔掉热区窗口（否则会「点一下弹两次菜单」）；
        装不上（被安全软件拦、权限异常等）就退回热区窗口，聊胜于无。

        可重复调用（重建后会再调一次）：每次重建都会新建一个热区窗口，
        不重新决策的话它会一直留在任务栏上 —— 它是 TkTopLevel 且与显示
        窗口同名，看起来就是「两个窗口叠着」。
        """
        if self.watcher and self.watcher.installed:
            if self.hot is not None:
                try:
                    self.hot.destroy()
                except Exception as e:
                    log_error(f"hot destroy failed: {e}")
                self.hot = None
            log_error("input backend: global mouse hook")
            return
        log_error("input backend: fallback hot window")
        if self.hot is None:
            return
        try:
            self.hot.bind("<ButtonPress-1>", self._on_press)
            self.hot.bind("<B1-Motion>", self._on_motion)
            self.hot.bind("<ButtonRelease-1>", self._on_release)
            self.hot.bind("<Button-3>", self._on_right_click)
        except Exception as e:
            log_error(f"hot bind failed: {e}")

    # ---------- 全局钩子轮询 ----------
    def _watch_loop(self):
        """
        30ms 一次的轮询。

        注意重入：弹出菜单时 tk_popup 会跑一个嵌套事件循环，里面会再次
        触发本函数。若不加保护，每次弹菜单都会多出一条 after 链，越滚越多。
        所以「下一次调度」用 _watch_pending 去重。
        """
        self._watch_pending = False
        try:
            self._poll_mouse()
            self._track_drag()
        except Exception as e:
            log_error(f"mouse watch failed: {e}")
        try:
            if not self._watch_pending:
                self._watch_pending = True
                self.root.after(30, self._watch_loop)
        except Exception:
            pass

    def _accepting_input(self):
        """当前是否应该响应任务栏上的点击"""
        if self._panel_open or self._menu_open:
            return False
        if not getattr(self.app, "display_wanted", True):
            return False
        if not self._last_geom:
            return False
        try:
            return bool(self.root.winfo_viewable())
        except Exception:
            return False

    def _hit(self, x, y):
        """判断屏幕坐标是否落在进度显示上（放宽 2px，别让人戳不准）"""
        g = self._last_geom
        if not g:
            return False
        gx, gy, gw, gh = g
        return (gx - 2 <= x <= gx + gw + 2) and (gy - 2 <= y <= gy + gh + 2)

    def _pos_ok(self, pos):
        """
        校验「记住的位置」是否还落在任务栏里。

        位置是拖动后存的，用的是任务栏客户区坐标。一旦存到任务栏之外
        （误拖动、换分辨率、任务栏换边），窗口就永远看不见了，用户只会
        觉得「程序在跑但找不到」。这里要求整个窗口都在任务栏客户区内。

        找不到任务栏时退回「至少在屏幕里」，保证不会因为取不到任务栏而
        把用户的位置丢掉。
        """
        try:
            x, y = int(pos[0]), int(pos[1])
            w, h = self._measure()
            tray = self._taskbar_rect()
            if tray is None:
                u32 = ctypes.windll.user32
                vx, vy = u32.GetSystemMetrics(76), u32.GetSystemMetrics(77)
                vw, vh = u32.GetSystemMetrics(78), u32.GetSystemMetrics(79)
                return (vx <= x and x + w <= vx + vw
                        and vy <= y and y + h <= vy + vh)
            tl, tt, trr, tb = tray
            cw, ch = trr - tl, tb - tt
            return 0 <= x and x + w <= cw and 0 <= y and y + h <= ch
        except Exception:
            return False

    def _clamp_pos(self, x, y):
        """
        把位置夹进任务栏客户区。

        挂成任务栏子窗口后，超出客户区的部分会被直接裁掉 —— 也就是说
        根本不可能再「拖到屏幕角落弄丢」，顺手把这个老毛病永久解决了。
        """
        try:
            w, h = self._measure()
            tray = self._taskbar_rect()
            if tray is None:
                return int(x), int(y)
            tl, tt, trr, tb = tray
            cw, ch = trr - tl, tb - tt
            x = max(0, min(int(x), max(0, cw - w)))
            y = max(0, min(int(y), max(0, ch - h)))
        except Exception:
            pass
        return int(x), int(y)

    def _poll_mouse(self):
        w = self.watcher
        if w is None:
            return
        while True:
            try:
                kind, x, y = w.events.get_nowait()
            except queue.Empty:
                return
            if kind == MouseWatcher.WM_LBUTTONDOWN:
                # 选项面板优先：点面板某一行的按下要记住行号，抬起时执行
                row = self._float_menu_hit(x, y)
                if row is not None:
                    self._float_menu_press = row
                    continue
                # 点面板之外的地方 -> 收起面板
                if (self._float_menu is not None
                        and not self._hit_float(x, y)):
                    self._close_float_menu()
                # 悬浮窗优先：它有自己的命中区与拖动语义
                if self._float_win is not None and not self._menu_open:
                    if self._hit_float(x, y):
                        self._float_on_press(x, y)
                        continue
                if self._accepting_input() and self._hit(x, y):
                    gx, gy = self._display_xy()
                    now_ts = time.time()
                    self._hook_drag = {"sx": x, "sy": y, "ox": gx, "oy": gy,
                                       "moved": False,
                                       "start": now_ts, "seen": now_ts}
            elif kind == MouseWatcher.WM_LBUTTONUP:
                # 面板选项：按下和抬起都落在同一行才算选中（防误触）
                press = getattr(self, "_float_menu_press", None)
                self._float_menu_press = None
                if press is not None:
                    if self._float_menu_hit(x, y) == press:
                        self._float_choose(press)
                    continue
                # 悬浮窗拖动收尾
                if self._float_drag is not None:
                    self._float_on_release(x, y)
                    continue
                drag = self._hook_drag
                self._hook_drag = None
                if drag is None:
                    continue
                if drag["moved"]:
                    self._save_manual_pos()
                elif self._accepting_input():
                    self.show_quick_menu(x, y)
            elif kind == MouseWatcher.WM_RBUTTONDOWN:
                # 悬浮窗右键：弹出**和任务栏完全相同**的那套菜单
                # （用户要求两处功能一致），只是定位策略不同。
                if self._float_win is not None and self._hit_float(x, y):
                    self._close_float_menu()
                    self._menu_point = (x, y)
                    self.show_quick_menu(x, y, anchor="float")
                    continue
                if self._accepting_input() and self._hit(x, y):
                    self.show_quick_menu(x, y)

    def _track_float_drag(self):
        """
        悬浮窗拖动：和任务栏拖动同一套路（轮询光标 + 左键状态）。

        差别只有一个：悬浮窗用的是**屏幕坐标**（它是顶层窗口，坐标不再
        相对任务栏），所以直接 GetCursorPos 的位移加原位置即可，不需要
        再换算客户区原点。
        """
        d = self._float_drag
        if not d:
            return
        u32 = ctypes.windll.user32
        if u32.GetAsyncKeyState(0x01) & 0x8000:
            d["seen"] = time.time()
            pt = wintypes.POINT()
            u32.GetCursorPos(ctypes.byref(pt))
            dx, dy = pt.x - d["sx"], pt.y - d["sy"]
            if (not d["moved"]
                    and abs(dx) <= self.DRAG_THRESHOLD
                    and abs(dy) <= self.DRAG_THRESHOLD):
                return                      # 手抖不算拖动
            d["moved"] = True
            self._close_float_menu()        # 拖走时收起面板
            self._float_pos = [d["ox"] + dx, d["oy"] + dy]
            self.place_float()
            return
        # 松手：正常由抬起事件收尾（它会带上坐标兜底判定位移）。
        # 只在事件真的丢了（2 秒还没到）时才自行清空，避免把状态卡死。
        if time.time() - d.get("seen", 0) > 2.0:
            self._float_drag = None
            self._schedule_float_save()

    def _track_drag(self):
        """
        按住拖动时跟住光标。

        钩子只放行点击事件，移动事件一律丢弃（否则每秒上百条会拖慢系统），
        所以这里主动轮询光标位置和左键状态来补。

        这里有个坑：左键的物理状态是「立刻」变化的，而抬起事件要排队等
        下一轮轮询才拿得到。如果在两者之间抢先判断「已经松手」就把拖动
        状态清掉，那个抬起事件到达时就会因为状态为空而被直接丢弃 ——
        表现为「点了没反应」，而且是随机复现。所以松手后不立刻收尾，
        留给抬起事件去处理，只在事件真的丢了（1 秒还没到）时才兜底。
        """
        if self._float_drag is not None:
            self._track_float_drag()
            return
        drag = self._hook_drag
        if not drag:
            return
        u32 = ctypes.windll.user32

        if u32.GetAsyncKeyState(0x01) & 0x8000:
            drag["seen"] = time.time()
            pt = wintypes.POINT()
            u32.GetCursorPos(ctypes.byref(pt))
            dx, dy = pt.x - drag["sx"], pt.y - drag["sy"]
            if (not drag["moved"]
                    and abs(dx) <= self.DRAG_THRESHOLD
                    and abs(dy) <= self.DRAG_THRESHOLD):
                return                  # 手抖不算拖动
            drag["moved"] = True
            # drag 的原点也是客户区坐标，而 dx/dy 是屏幕位移，两者可直接相加
            nx, ny = self._clamp_pos(drag["ox"] + dx, drag["oy"] + dy)
            self._manual_pos = (nx, ny)
            w, h = self._measure()
            self._last_pos = (nx, ny, w, h)
            ox, oy = self._client_origin
            self._last_geom = (ox + nx, oy + ny, w, h)
            self._apply_geometry(nx, ny, w, h)
            return

        # 已松手。正常情况下抬起事件马上就到，由 _poll_mouse 收尾；
        # 万一事件丢了（钩子被卸掉之类），1 秒后自己兜底，别让点击石沉大海。
        if time.time() - drag.get("seen", drag.get("start", 0)) > 1.0:
            self._hook_drag = None
            if drag["moved"]:
                self._save_manual_pos()
            elif self._accepting_input():
                self.show_quick_menu(drag["sx"], drag["sy"])

    def _save_manual_pos(self):
        """拖动结束：记住位置，下次原地起来"""
        if not self._manual_pos:
            return
        if not self._pos_ok(self._manual_pos):
            log_error(f"位置不合理，拒绝保存 {self._manual_pos}")
            return
        try:
            self.cfg["display_pos"] = [int(self._manual_pos[0]),
                                       int(self._manual_pos[1])]
            save_config(self.cfg)
        except Exception as e:
            log_error(f"save pos failed: {e}")

    # ---------- 持续置顶（仅在没挂上任务栏的降级模式下才需要）----------
    def _keep_top(self):
        """
        高频把窗口钉回最上层。

        注意：这个方法对「和任务栏重叠」是无效的 —— 任务栏会同步把自己
        提到置顶带最前面，实测连打 20 次 SetWindowPos(HWND_TOPMOST) 都压不过
        它。所以正常路径已经改成挂成任务栏的子窗口，只有挂靠失败时才退回
        这里兜着（那时窗口在任务栏之外，置顶还是有用的）。
        """
        self._top_pending = False
        try:
            if (not self._child_mode
                    and getattr(self.app, "display_wanted", True)
                    and not self._panel_open
                    and self.root is not None
                    and self.root.winfo_viewable()):
                self._force_topmost(self.root)
                if self.hot is not None:
                    self._force_topmost(self.hot)
        except Exception as e:
            log_error(f"keep_top failed: {e}")
        try:
            if not self._top_pending and not self._child_mode:
                self._top_pending = True
                self.root.after(TOP_KEEP_MS, self._keep_top)
        except Exception:
            pass

    @staticmethod
    def _no_activate(win, topmost=False):
        """
        给窗口加 WS_EX_NOACTIVATE（点击不抢焦点）。

        两个坑：
        1. SetWindowLongW 会整体改写扩展样式，如果本来需要 WS_EX_TOPMOST
           就必须显式带上，否则「置顶」这一位会被抹掉，窗口随即被别的程序
           窗口盖住。但挂成任务栏子窗口之后不能再带 TOPMOST（子窗口没有
           置顶的概念），所以这里做成参数。
        2. 千万不能带 SWP_FRAMECHANGED。它会让 DWM 把窗口表面丢掉并要求
           重绘，而 tkinter 的 overrideredirect + -transparentcolor 窗口
           自己不会重绘 —— 表面就一直是空的，等于整块透明：
           窗口状态、矩形、可见性全都正常，屏幕上却什么都没有。
        """
        try:
            u32 = ctypes.windll.user32
            TaskbarDisplay._bind_win32()
            hwnd = int(win.frame(), 16)
            GWL_EXSTYLE = -20
            WS_EX_NOACTIVATE = 0x08000000
            WS_EX_TOPMOST = 0x00000008
            ex = u32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            want = ex | WS_EX_NOACTIVATE
            want = want | WS_EX_TOPMOST if topmost else want & ~WS_EX_TOPMOST
            u32.SetWindowLongW(hwnd, GWL_EXSTYLE, want)
            # SWP_NOSIZE|NOMOVE|NOZORDER|NOACTIVATE（不含 FRAMECHANGED）
            u32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0017)
        except Exception as e:
            log_error(f"no_activate failed: {e}")

    def _repaint(self, why=""):
        """
        强制窗口重新绘制一次。

        为什么需要：layered + color key 的窗口靠 DWM 的表面显示，
        而这个表面在几种情况下会被清空而 Tk 不知情 ——
        改扩展样式、锁屏/解锁切换、切换用户、显示设置变更。
        表现就是「状态全对但屏幕上空的」。InvalidateRect + UpdateWindow
        能让 Tk 老老实实重画一遍，把表面填回去。
        """
        try:
            u32 = ctypes.windll.user32
            hwnd = int(self.root.frame(), 16)
            self.root.update_idletasks()
            u32.InvalidateRect(hwnd, None, True)
            u32.UpdateWindow(hwnd)
            self.canvas.update_idletasks()
            if why != "periodic":
                log_error(f"repaint done ({why})")
        except Exception as e:
            log_error(f"repaint failed: {e}")

    def _redraw_loop(self):
        """
        低频兜底重绘（20 秒一次）。

        锁屏解锁、切换用户、显示器热插拔之后，窗口表面可能被 DWM 清空，
        而 Tk 不会自己重画 —— 表现就是「解锁回来发现任务栏上的字没了」。
        这里低频补一次，开销可以忽略。
        """
        try:
            if (getattr(self.app, "display_wanted", True)
                    and self.root.winfo_viewable()):
                self._repaint("periodic")
                # 顺手看看用户有没有改过任务栏深浅（约每 5 分钟查一次）
                self._theme_tick = getattr(self, "_theme_tick", 0) + 1
                if self._theme_tick >= 15:
                    self._theme_tick = 0
                    fg, outline = self._resolved_colors()
                    if (fg, outline) != (self._fg, self._outline):
                        self._fg, self._outline = fg, outline
                        self._last_text = None
                        self.refresh()
                        self._repaint("theme-change")
                        log_error(f"taskbar theme -> fg={fg} outline={outline}")
        except Exception as e:
            log_error(f"redraw loop failed: {e}")
        try:
            self.root.after(20000, self._redraw_loop)
        except Exception:
            pass

    def _check_geometry(self):
        """
        量一下窗口真实矩形，发现坏几何就复位。

        为什么需要：窗口可能「挂着、可见、LAYERED 都对」，但几何是垃圾值
        （实测 60x32767，正是 16 位有符号整数上限，说明值溢出/未初始化）。
        这时它撑满整个显示区却什么都不画，且不会有任何异常日志 ——
        只有直接量矩形才能发现。连续两次异常才动手，避免误伤正常过渡态。
        """
        try:
            u32 = ctypes.windll.user32
            hwnd = int(self.root.frame(), 16)
            r = wintypes.RECT()
            if not u32.GetWindowRect(hwnd, ctypes.byref(r)):
                return
            w, h = r.right - r.left, r.bottom - r.top
            bad = not (self.MIN_W <= w <= self.MAX_W
                       and self.MIN_H <= h <= self.MAX_H)
            if bad:
                self._geom_bad_strikes = getattr(self, "_geom_bad_strikes", 0) + 1
                log_error(f"几何异常 {w}x{h} (第 {self._geom_bad_strikes} 次)")
            else:
                self._geom_bad_strikes = 0
                return
            if self._geom_bad_strikes < 2:
                return
            # 复位：丢掉记住的位置，重画内容，重新摆放并重绘
            self._geom_bad_strikes = 0
            self._manual_pos = None
            self.cfg["display_pos"] = None
            save_config(self.cfg)
            log_error("几何连续异常，复位位置并重绘")
            self._last_text = None
            self._last_pos = None
            self._last_geom = None
            self.refresh()
            self.place(force=True)
            self._repaint("geom-reset")
        except Exception as e:
            log_error(f"check geometry failed: {e}")

    def _assert_on_top(self):
        """
        确认显示窗口仍在任务栏兄弟窗口的最上层，被盖住就抬回来。

        为什么每秒查一次：挂靠瞬间的 HWND_TOP 不保险 —— explorer 在任务栏
        重建后的好几秒内还会持续创建/抬升它自己的子窗口（任务按钮区底色
        不透明，横跨大半条任务栏），任何一次都能把我们压下去。这里的检查
        只读一次 Z 序（GetWindow GW_HWNDPREV），只有真被盖住才动手。
        """
        try:
            if not self._child_mode or self.root is None:
                return
            u32 = ctypes.windll.user32
            hwnd = int(self.root.frame(), 16)
            if not hwnd:
                return
            GW_HWNDPREV = 3          # Z 序里紧挨着我们上方的窗口
            prev = u32.GetWindow(hwnd, GW_HWNDPREV)
            hot_h = 0
            if self.hot is not None:
                try:
                    hot_h = int(self.hot.frame(), 16)
                except Exception:
                    hot_h = 0
            if prev and prev == hot_h:
                prev = u32.GetWindow(hot_h, GW_HWNDPREV)   # 热区本来就贴着，跳过
            if prev:
                # 真被 explorer 的兄弟窗口盖住了：抬回最上层；
                # 兜底热区模式下还要保持热区贴在显示窗口之上
                u32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0013)   # HWND_TOP
                if hot_h:
                    u32.SetWindowPos(hot_h, hwnd, 0, 0, 0, 0, 0x0013)
                log_error(f"检测到被兄弟窗口 hwnd={prev} 遮挡，已抬回最上层")
        except Exception as e:
            log_error(f"assert on top failed: {e}")

    def _debug_dump(self, why=""):
        """
        窗口状态全量转储（仅当环境变量 WR_DUMP_WIN=1 时启用）。

        为什么要它：有一种故障「进程内一切正常、屏幕上却什么都没有」，
        进程外只能看到抓屏全空，无法区分到底是 ——
          a) Tk 根本没把内容画到窗口表面（内容层问题）
          b) 内容画了但 DWM 不合成这个窗口（合成层问题）
        这里的杀手锏是 _surface_stats：用 GetDC(hwnd)+BitBlt 直接读窗口
        自己的 GDI 表面（不走 DWM 合成），再存成 PNG。若表面有内容而
        屏幕上没有 → 是 b；表面全键色 → 是 a。
        """
        if not getattr(self, "_dump_on", False):
            return
        now = dt.datetime.now().timestamp()
        if now > getattr(self, "_dump_until", 0):
            return
        try:
            u32 = ctypes.windll.user32
            hwnd = int(self.root.frame(), 16)
            r = wintypes.RECT()
            u32.GetWindowRect(hwnd, ctypes.byref(r))
            st = u32.GetWindowLongW(hwnd, -16)
            ex = u32.GetWindowLongW(hwnd, -20)
            key = wintypes.DWORD(0)
            alpha = ctypes.c_ubyte(0)
            lflags = wintypes.DWORD(0)
            has_lwa = u32.GetLayeredWindowAttributes(
                hwnd, ctypes.byref(key), ctypes.byref(alpha),
                ctypes.byref(lflags))
            cloak = ctypes.c_uint(0)
            try:
                ctypes.windll.dwmapi.DwmGetWindowAttribute(
                    hwnd, 14, ctypes.byref(cloak), 4)   # DWMWA_CLOAKED
            except Exception:
                pass
            items = []
            try:
                for it in self.canvas.find_all():
                    items.append(f"{self.canvas.type(it)}"
                                 f"@{tuple(round(v) for v in self.canvas.coords(it))}")
            except Exception as e:
                items.append(f"<canvas err: {e}>")
            # GDI 表面读图（关键证据）
            surf = self._surface_stats()
            self._dump_seq = getattr(self, "_dump_seq", 0) + 1
            state = "?"
            try:
                state = self.root.wm_state()
            except Exception:
                pass
            lines = [
                f"dump#{self._dump_seq} t={dt.datetime.now():%H:%M:%S} why={why}",
                f"  hwnd={hwnd} parent={u32.GetParent(hwnd)} "
                f"rect={r.right-r.left}x{r.bottom-r.top}"
                f"@({r.left},{r.top}) visible={u32.IsWindowVisible(hwnd)}",
                f"  style=0x{st & 0xFFFFFFFF:08X} exstyle=0x{ex & 0xFFFFFFFF:08X} "
                f"LAYERED={bool(ex & 0x80000)} CHILD={bool(st & 0x40000000)} "
                f"POPUP={bool(st & 0x80000000)}",
                f"  lwa: ok={has_lwa} key=#{key.value:06X} alpha={alpha.value} "
                f"flags={lflags.value} cloak={cloak.value}",
                f"  tk: wm_state={state} mapped={self.root.winfo_ismapped()} "
                f"viewable={self.root.winfo_viewable()} "
                f"geom={self.root.winfo_width()}x{self.root.winfo_height()}"
                f"+{self.root.winfo_rootx()}+{self.root.winfo_rooty()}",
                f"  canvas: {self.canvas.winfo_width()}x"
                f"{self.canvas.winfo_height()} "
                f"items={len(items)} [{' '.join(items[:6])}]",
                f"  avatars={'有' if self._avatars else '无'} px={self._avatar_px}",
            ]
            if surf:
                w, h, key_px, total, png_path = surf
                lines.append(f"  GDI表面: {w}x{h} 键色={key_px}/{total} "
                             f"内容像素={total-key_px} -> {png_path}")
            else:
                lines.append("  GDI表面: 读取失败")
            with open(DATA_DIR / "dump.log", "a", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
        except Exception as e:
            try:
                with open(DATA_DIR / "dump.log", "a", encoding="utf-8") as f:
                    f.write(f"dump failed: {e}\n")
            except Exception:
                pass

    def _surface_stats(self):
        """
        从窗口自己的 GDI 表面读整幅像素（不走 DWM 合成），统计键色占比，
        并把表面存成 PNG 供人工查验。返回 (w, h, 键色像素数, 总数, png路径)。
        """
        u32 = ctypes.windll.user32
        g32 = ctypes.windll.gdi32
        hwnd = int(self.root.frame(), 16)
        w = self.root.winfo_width()
        h = self.root.winfo_height()
        if w <= 0 or h <= 0 or not u32.IsWindow(hwnd):
            return None

        class BIH(ctypes.Structure):
            _fields_ = [("s", wintypes.DWORD), ("w", ctypes.c_long),
                        ("h", ctypes.c_long), ("p", wintypes.WORD),
                        ("bc", wintypes.WORD), ("comp", wintypes.DWORD),
                        ("si", wintypes.DWORD), ("x", ctypes.c_long),
                        ("y", ctypes.c_long), ("cu", wintypes.DWORD),
                        ("ci", wintypes.DWORD)]

        wdc = u32.GetDC(hwnd)
        sdc = u32.GetDC(0)
        try:
            mdc = g32.CreateCompatibleDC(sdc)
            bmp = g32.CreateCompatibleBitmap(sdc, w, h)
            g32.SelectObject(mdc, bmp)
            g32.BitBlt(mdc, 0, 0, w, h, wdc, 0, 0, 0x00CC0020)
            bi = BIH()
            bi.s = ctypes.sizeof(BIH)
            bi.w, bi.h, bi.p, bi.bc, bi.comp = w, -h, 1, 32, 0
            buf = ctypes.create_string_buffer(w * h * 4)
            g32.GetDIBits(mdc, bmp, 0, h, buf, ctypes.byref(bi), 0)
            g32.DeleteObject(bmp)
            g32.DeleteDC(mdc)
            im = Image.frombuffer("RGB", (w, h), buf, "raw", "BGRX", 0, 1)
            px = im.load()
            key_px = sum(1 for y in range(h) for x in range(w)
                         if px[x, y] <= (4, 4, 4))
            out = DATA_DIR / "surf"
            out.mkdir(parents=True, exist_ok=True)
            self._dump_seq = getattr(self, "_dump_seq", 0) + 1
            png = out / f"surf_{self._dump_seq:03d}.png"
            im.save(png)
            return w, h, key_px, w * h, png
        finally:
            u32.ReleaseDC(hwnd, wdc)
            u32.ReleaseDC(0, sdc)

    def _remap_check(self, n=0):
        """
        重建后 map 状态自愈。

        故障画像（2026-09-29 实测）：任务栏重建后，新窗口在 Win32 层
        visible/几何/挂靠全部健康，但 Tk 内部停在 unmapped ——
        winfo_ismapped()=0、deiconify 每秒调用都无效、geometry 的宽高
        不提交（Win32 rect 却是对的）、Canvas 不渲染、GDI 表面读到的是
        父窗口底色，DWM 自然不合成，屏幕上就是空的。

        恢复手段：wm_state 显式设 normal + deiconify + update()。
        update() 与 mainloop 的区别是它同步泵光当前所有 pending 事件
        （含窗口事件），能绕过「事件在队列里没被取出」的卡点。
        """
        if self.root is None:
            return
        try:
            if self.root.winfo_ismapped():
                if n:
                    log_error(f"map 已恢复（第 {n} 轮检查后）")
                    self._repaint("remap-ok")
                return
            state = "?"
            try:
                state = self.root.wm_state()
            except Exception:
                pass
            log_error(f"窗口未 map（第 {n} 轮），wm_state={state}，尝试拉回")
            try:
                self.root.wm_state("normal")
            except Exception as e:
                log_error(f"wm_state normal 失败: {e}")
            try:
                self.root.deiconify()
            except Exception as e:
                log_error(f"deiconify 失败: {e}")
            try:
                # 强驱事件队列：同步处理所有 pending 窗口/idle 事件
                self.root.update()
            except Exception as e:
                log_error(f"update 强驱失败: {e}")
            if n < 20:
                self.root.after(400, lambda: self._remap_check(n + 1))
            else:
                # 终极兜底：软退出事件泵。mainloop 返回后 main() 的泵循环
                # 会调 hard_revive() 把解释器、消息泵、全部窗口整个换新。
                log_error("map 自愈 20 轮未果，软退出事件泵触发 Tk 硬重启")
                try:
                    self.tk_root.quit()
                except Exception as e:
                    log_error(f"quit pump failed: {e}")
        except Exception as e:
            log_error(f"remap check failed: {e}")

    def _force_topmost(self, win):
        """
        强制把窗口钉在最顶层（降级路径用）。

        挂成任务栏子窗口后调用它是没意义的（子窗口没有置顶的概念），
        所以直接跳过。
        """
        if self._child_mode:
            return
        try:
            u32 = ctypes.windll.user32
            hwnd = int(win.frame(), 16)
            HWND_TOPMOST = -1
            # SWP_NOSIZE|SWP_NOMOVE|SWP_NOACTIVATE
            u32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, 0x0013)
        except Exception as e:
            log_error(f"force_topmost failed: {e}")

    # ---------- 主线程心跳 ----------
    def _tick(self):
        self._tick_pending = False
        try:
            # 任务栏被重建（重启资源管理器、切换任务栏设置等）时，挂在它下面的
            # 窗口会跟着一起销毁，必须重建 —— 否则就变成「进程还在、任务栏上
            # 什么都没有」。
            if not self._parent_alive():
                self._rebuild()
            if self.root is None:
                return
            # 降级模式（没挂上任务栏）下 topmost 会被任务栏压住，用户看不见。
            # _parent_alive 在这种状态下恒为 True，所以得单独兜一把：
            # 只要还没挂上，就持续尝试重新挂靠。
            if not self._child_mode:
                self._retry_attach()
            # 几何健康度巡检：窗口可能还在、挂靠也正常，但几何被写坏
            # （实测出现过 32767 这种溢出值，窗口撑满显示区却什么都不画）。
            # 这种情况 _parent_alive 抓不到，只能直接量窗口矩形。
            self._check_geometry()
            # Z 序巡检：重建后 explorer 新建的兄弟窗口（任务按钮区）可能
            # 把我们压到下面 —— 挂靠、几何、可见性全都正常，屏幕上却
            # 什么都没有。被盖住就抬回最上层。
            self._assert_on_top()
            self._debug_dump("tick")
            # 响应托盘菜单里的显隐开关
            want = getattr(self.app, "display_wanted", True)
            if want != bool(self.root.winfo_viewable()):
                if want:
                    self.root.deiconify()
                    if self.hot is not None:
                        self.hot.deiconify()
                    # 从隐藏回到显示，位置和表面都要重新来一次
                    self.place(force=True)
                    self.root.after(120, lambda: self._repaint("deiconify"))
                else:
                    self.root.withdraw()
                    if self.hot is not None:
                        self.hot.withdraw()
            if want:
                self.place()
                self.refresh()
                if self._float_win is not None:
                    self.refresh_float()
                # 降级模式（没挂上任务栏）下，root 的重绘会把 hot 压到下面，
                # 而显示窗口的透明区域是穿透点击的 —— 一旦 hot 掉到下面，
                # 点击就落不到热区上，所以要把它钉回最顶层。
                if (not self._child_mode and not self._panel_open
                        and self.hot is not None):
                    self.hot.lift()
                    self._force_topmost(self.hot)
            # 响应退出请求
            if getattr(self.app, "_stop", None) and self.app._stop.is_set():
                self.destroy()
                return
        except Exception as e:
            log_error(f"display tick failed: {e}")
        try:
            if not self._tick_pending and self.root is not None:
                self._tick_pending = True
                self.root.after(1000, self._tick)
        except Exception:
            pass

    # ---------- 显示：配色与绘制 ----------
    def _pick_colors(self):
        """
        按任务栏深浅选文字色与描边色。

        Windows 把「任务栏用浅色还是深色」记在 SystemUsesLightTheme：
          1 = 浅色任务栏（白底） -> 深蓝字 + 白描边
          0 = 深色任务栏（黑底） -> 亮蓝字 + 黑描边
        读不到就按深色处理（Win11 默认深色任务栏）。
        """
        light = False
        try:
            import winreg
            with winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER,
                    r"Software\Microsoft\Windows\CurrentVersion\Themes"
                    r"\Personalize") as k:
                light = bool(winreg.QueryValueEx(k, "SystemUsesLightTheme")[0])
        except Exception as e:
            log_error(f"read theme failed: {e}")
        if light:
            return "#0B4A8F", "#FFFFFF"
        return "#8FD3FF", "#000000"

    def _taskbar_on_screen(self):
        """
        任务栏那块地方当前是不是真的归任务栏（而不是被全屏窗口盖着）。

        用 WindowFromPoint 问系统「这一点属于谁」：返回任务栏本身或它的
        子窗口才算数。锁屏（LockApp 全屏）、全屏视频、全屏游戏时这里会
        返回别的窗口，于是采样结果不可信 —— 必须能区分，否则会把锁屏
        壁纸误当成任务栏底色。
        """
        try:
            u32 = ctypes.windll.user32
            tray = u32.FindWindowW("Shell_TrayWnd", None)
            if not tray:
                return False
            tr = wintypes.RECT()
            u32.GetWindowRect(tray, ctypes.byref(tr))
            px = tr.left + 4
            py = tr.top + (tr.bottom - tr.top) // 2
            h = u32.WindowFromPoint(wintypes.POINT(px, py))
            if not h:
                return False
            root = u32.GetAncestor(h, 2) or h
            return root == tray or bool(u32.IsChild(tray, h))
        except Exception as e:
            log_error(f"taskbar check failed: {e}")
            return False

    def _detect_dark_from_screen(self):
        """
        直接在屏幕上采样「我们窗口背后」的底色，比读注册表可靠。

        为什么可行：窗口背景被 -transparentcolor 抠掉了，所以在窗口最
        左边的 padding 区采样，拿到的就是任务栏的真实底色。

        前置校验：先确认任务栏真的在屏幕上（没被锁屏/全屏窗口盖住），
        再看几个采样点颜色是否接近 —— 纯色任务栏色差很小，壁纸之类会
        有明显起伏，那就放弃、回退注册表设置。
        """
        try:
            if not self._last_geom:
                return None
            if not self._taskbar_on_screen():
                return None
            x, y, _w, h = self._last_geom
            u32 = ctypes.windll.user32
            g32 = ctypes.windll.gdi32
            dc = u32.GetDC(0)
            vals = []
            for dy in (3, h // 2, h - 4):
                c = g32.GetPixel(dc, x + 1, y + dy)
                vals.append((c & 0xFF, (c >> 8) & 0xFF, (c >> 16) & 0xFF))
            u32.ReleaseDC(0, dc)
            spread = max(max(abs(a[i] - b[i]) for i in range(3))
                         for a in vals for b in vals)
            if spread > 20:
                return None          # 不是纯色底，多半被别的窗口盖着
            avg = sum(sum(v) for v in vals) / (len(vals) * 3)
            return avg < 128
        except Exception as e:
            log_error(f"sample taskbar failed: {e}")
            return None

    def _resolved_colors(self):
        """优先按屏幕实测的任务栏底色选色，测不准再回退到注册表设置。"""
        dark = self._detect_dark_from_screen()
        if dark is None:
            return self._pick_colors()
        if dark:
            return "#8FD3FF", "#000000"
        return "#0B4A8F", "#FFFFFF"

    def _apply_theme(self):
        """按实测/注册表结果更新配色。启动后跑一次，之后由 _redraw_loop 兜底。"""
        try:
            fg, outline = self._resolved_colors()
            if (fg, outline) != (self._fg, self._outline):
                self._fg, self._outline = fg, outline
                self._last_text = None
                self.refresh()
                self._repaint("theme-init")
                log_error(f"initial theme -> fg={fg} outline={outline}")
        except Exception as e:
            log_error(f"apply theme failed: {e}")

    # ---------- Tom 头像 ----------
    def _init_avatars(self):
        """
        预渲染任务栏头像（tk.PhotoImage）。

        PhotoImage 绑定在创建它的 Tk 解释器上 —— 任务栏重建后旧 root 销毁，
        旧 PhotoImage 全部作废，所以每次建窗都重新渲染一遍（素材原图有
        模块级缓存，重复渲染的开销只有缩放+PNG 编码，毫秒级）。
        尺寸跟随字体行高（20~30px），保证头像和文字视觉等高。
        """
        self._avatars = None
        self._avatar_px = 0
        try:
            srcs = tom_source_images()
            if not srcs:
                return
            try:
                ls = self._font.metrics("linespace")
            except Exception:
                ls = 24
            px = max(20, min(30, ls))
            av = {}
            for key, img in srcs.items():
                # master 显式绑到当前显示窗口：不依赖「默认 root」语义，
                # 保证 PhotoImage 一定与 Canvas 同解释器
                av[key] = self.tk.PhotoImage(data=tom_photo_bytes(img, px),
                                             master=self.root)
                av[key + "-gray"] = self.tk.PhotoImage(
                    data=tom_photo_bytes(tom_gray(img), px), master=self.root)
            self._avatars = av
            self._avatar_px = px
            log_error(f"Tom 头像就绪: {px}px x {len(av)} 张")
        except Exception as e:
            self._avatars = None
            log_error(f"avatar init failed: {e}")

    def _stage_key(self, pct):
        """进度百分比 -> 四阶段表情 key（分界 25/50/75）"""
        if pct >= 75:
            return "s4"
        if pct >= 50:
            return "s3"
        if pct >= 25:
            return "s2"
        return "s1"

    def _avatar_key(self):
        """
        当前该显示哪个表情：
          暂停 -> 当前阶段转灰（暂停优先级最高，灰化最直观）
          午休 -> 睡觉 Zzz
          其余 -> 按进度四档
        """
        try:
            _, _, _, pct = self._status()
            if self.app.data.get("paused"):
                return self._stage_key(pct) + "-gray"
            if is_lunch(dt.datetime.now()):
                return "sleep"
            return self._stage_key(pct)
        except Exception:
            return None

    def _avatar_pil(self, key):
        """按 key 取对应的 PIL 原图（含灰度版换算），取不到返回 None。"""
        srcs = tom_source_images()
        if not srcs or not key:
            return None
        if key.endswith("-gray"):
            return tom_gray(srcs.get(key[:-5]))
        return srcs.get(key)

    def _draw_text(self, text):
        """
        在 Canvas 上画「Tom 头像 + 带描边文字」，返回需要的 (宽, 高)。

        描边 = 同一串字在 8 个方向各画一遍反色，中间再压一遍主色。
        这样底下是白任务栏还是黑任务栏，字都能看清。
        头像加载失败时 av 为 None，退回原来的纯文字布局。
        """
        c = self.canvas
        c.delete("all")
        f = self._font
        try:
            tw = f.measure(text)
            th = f.metrics("linespace")
        except Exception:
            tw, th = 120, 20
        pad = self.PAD_X
        av = None
        av_px = 0
        if self._avatars:
            av = self._avatars.get(self._avatar_key() or "")
            if av is not None:
                av_px = self._avatar_px
        gap = 6 if av is not None else 0
        w = pad * 2 + av_px + gap + tw + 2
        h = max(th + 4, av_px + 6) if av is not None else th + 4
        cy = h // 2
        x = pad
        if av is not None:
            # 头像 PNG 自带透明通道，透明处正是键色 -> 被抠掉，
            # 视觉上就是猫头直接「长」在任务栏上
            c.create_image(x, cy, image=av, anchor="w")
            x += av_px + gap
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                if dx or dy:
                    c.create_text(x + dx, cy + dy, text=text, anchor="w",
                                  font=f, fill=self._outline)
        c.create_text(x, cy, text=text, anchor="w", font=f, fill=self._fg)
        return w, h

    # ---------- 尺寸 & 定位 ----------
    def _measure(self):
        """返回上一次绘制时的文字尺寸（由 _draw_text 算好）"""
        w, h = getattr(self, "_size", (140, 28))
        return max(w, 60), max(h, 18)

    def _default_pos(self, w, h, tray):
        """
        默认位置（任务栏客户区坐标）：贴着托盘区左缘、垂直居中。

        托盘区左边界就是 ^ 按钮所在 TrayNotifyWnd 的最左侧。任务列表区
        （MSTaskListWClass）虽然横跨整个任务栏，但按钮图标是居中排布的，
        所以这一带通常正好是空的 —— 贴着托盘放最不容易压到图标。
        """
        tl, tt, trr, tb = tray
        cw, ch = trr - tl, tb - tt
        right_limit = cw - 200
        try:
            u32 = ctypes.windll.user32
            tray_h = self._tray_hwnd or u32.FindWindowW("Shell_TrayWnd", None)
            notify = u32.FindWindowExW(tray_h, 0, "TrayNotifyWnd", None)
            if notify:
                nr = wintypes.RECT()
                u32.GetWindowRect(notify, ctypes.byref(nr))
                right_limit = nr.left - tl          # 换成客户区坐标
        except Exception:
            pass
        x = right_limit - w - 12
        y = (ch - h) // 2
        return x, y

    def place(self, force=False):
        """
        把窗口摆到该在的地方。

        坐标一律用**任务栏客户区坐标**：窗口已经是任务栏的子窗口，Windows
        会把几何值解释成相对父窗口客户区的位置。同时把「屏幕坐标」记进
        _last_geom，那是给全局钩子判定落点用的（钩子给的是屏幕坐标）。
        """
        try:
            if self.root is None:
                return
            w, h = self._measure()
            tray = self._taskbar_rect()
            if tray is None:
                return
            tl, tt, trr, tb = tray
            cw, ch = trr - tl, tb - tt

            if self._manual_pos and self._pos_ok(self._manual_pos):
                x, y = int(self._manual_pos[0]), int(self._manual_pos[1])
            else:
                x, y = self._default_pos(w, h, tray)
            x, y = self._clamp_pos(x, y)

            pos = (x, y, w, h)
            if not force and pos == self._last_pos:
                return
            self._last_pos = pos
            self._last_geom = (tl + x, tt + y, w, h)
            self._apply_geometry(x, y, w, h)
        except Exception as e:
            log_error(f"place failed: {e}")

    def _apply_geometry(self, x, y, w, h):
        """
        真正把两个窗口摆过去（x/y 是任务栏客户区坐标）。

        尺寸在这里**最后夹一道**：几何值一旦是垃圾（比如 32767），
        窗口会撑满整个显示区但文字画不出来，而且看不出任何异常日志。
        宁可尺寸略不精确，也不能让窗口变成一个看不见的巨块。
        """
        try:
            w = max(self.MIN_W, min(int(w), self.MAX_W))
            h = max(self.MIN_H, min(int(h), self.MAX_H))
            x, y = int(x), int(y)
            if w != self._size[0] or h != self._size[1]:
                log_error(f"几何尺寸异常已夹紧: {self._size} -> {(w, h)}")
                self._size = (w, h)
            g = f"{w}x{h}+{x}+{y}"
            self.root.geometry(g)
            if self.hot is not None:
                self.hot.geometry(g)
                self.hot.lift()      # 热区必须在显示窗口之上才能接到点击
        except Exception as e:
            log_error(f"apply geometry failed: {e}")
        if not self._child_mode:
            self._force_topmost(self.root)
            if self.hot is not None:
                self._force_topmost(self.hot)

    # ---------- 内容 ----------
    def refresh(self):
        d = self.app.data
        pct = min(100, int(d["drunk"] / d["total"] * 100))
        text = f"{d['drunk']}/{d['total']} ml  {pct}%"
        # 缓存签名必须带上表情 key：午休开始/结束、暂停/恢复时文字不变，
        # 但头像要换 —— 只比对文字会漏掉这次重绘
        sig = f"{text}|{self._avatar_key() or ''}"
        if sig != self._last_text:
            self._last_text = sig
            self._size = self._draw_text(text)
            self._last_geom = None      # 文字宽度变了 -> 强制重新定位
            self._last_pos = None
            self.place()

    # ---------- 兜底路径：热区窗口的鼠标事件 ----------
    # 只在全局钩子装不上时才会被绑定（见 _decide_input_backend）。
    def _on_press(self, event):
        ox, oy = self._display_xy()          # 客户区坐标（和 _manual_pos 同口径）
        self._drag = {"sx": event.x_root, "sy": event.y_root,
                      "ox": ox, "oy": oy, "moved": False}

    def _on_motion(self, event):
        if not self._drag:
            return
        dx = event.x_root - self._drag["sx"]
        dy = event.y_root - self._drag["sy"]
        if not self._drag["moved"] and abs(dx) + abs(dy) < self.DRAG_THRESHOLD:
            return                      # 抖动不算拖动
        self._drag["moved"] = True
        nx, ny = self._clamp_pos(self._drag["ox"] + dx, self._drag["oy"] + dy)
        self._manual_pos = (nx, ny)
        w, h = self._measure()
        self._last_pos = (nx, ny, w, h)
        ox0, oy0 = self._client_origin
        self._last_geom = (ox0 + nx, oy0 + ny, w, h)
        self._apply_geometry(nx, ny, w, h)

    def _on_release(self, event):
        moved = bool(self._drag and self._drag["moved"])
        self._drag = None
        if moved:
            self._save_manual_pos()
        else:
            # 单击：弹出快捷菜单（记录喝水 / 撤销 / 暂停 / 退出）
            self.show_quick_menu(event.x_root, event.y_root)

    def _on_right_click(self, event):
        """右键弹出同一个快捷菜单"""
        self.show_quick_menu(event.x_root, event.y_root)

    # ---------- 快捷菜单 ----------
    def _status(self):
        d = self.app.data
        total = d.get("total", TOTAL_WATER_ML) or TOTAL_WATER_ML
        drunk = d.get("drunk", 0)
        remain = max(0, total - drunk)
        pct = min(100, int(drunk / total * 100))
        # ★ 零鼠标自检用：WR_FAKE_DRUNK=<ml> 时用假进度渲染（会与假 total 配对）
        _fk = os.environ.get("WR_FAKE_DRUNK")
        if _fk is not None:
            try:
                drunk = int(_fk)
                total = int(os.environ.get("WR_FAKE_TOTAL", total) or total)
                remain = max(0, total - drunk)
                pct = min(100, int(drunk / total * 100))
            except Exception:
                pass
        _fp = os.environ.get("WR_FAKE_PAUSED")
        if _fp is not None:
            d["paused"] = (_fp == "1")
        return drunk, total, remain, pct

    def _next_remind_text(self):
        d = self.app.data
        if d.get("paused"):
            return "提醒已暂停"
        if d.get("drunk", 0) >= d.get("total", TOTAL_WATER_ML):
            return "今日已达目标"
        nr = d.get("next_remind")
        if not nr:
            return "正在排程…"
        try:
            ntd = dt.datetime.fromisoformat(nr)
            delta = (ntd - dt.datetime.now()).total_seconds()
        except Exception:
            return "正在排程…"
        # 午休中且待办指向午休结束：直接说明，别让用户以为坏了
        if is_lunch(dt.datetime.now()) and ntd >= lunch_window()[1]:
            return f"午休中 {LUNCH_START[0]}:{LUNCH_START[1]:02d}-" \
                   f"{LUNCH_END[0]}:{LUNCH_END[1]:02d} 不提醒"
        if delta <= 0:
            return "现在就该喝了"
        mins = int(delta // 60)
        if mins >= 60:
            return f"下次提醒 {mins // 60} 时 {mins % 60} 分后"
        return f"下次提醒 {mins} 分钟后"

    def _reset_pos(self):
        """
        把显示复位到任务栏默认位置。

        拖丢了、换过分辨率、或者不小心拖到屏幕角落之后，用它一键回来。
        """
        try:
            self._manual_pos = None
            self.cfg["display_pos"] = None
            save_config(self.cfg)
            self._last_pos = None
            self._last_geom = None
            self.place(force=True)
            self._force_topmost(self.root)
            self._repaint("reset-pos")
            self.app.notify("已复位", "进度显示已回到任务栏默认位置")
        except Exception as e:
            log_error(f"reset pos failed: {e}")

    def _reset_float_pos(self):
        """
        把悬浮窗复位到主屏右下角。

        拖出屏幕、换分辨率、拔过显示器之后用它一键拉回来。
        """
        try:
            if self._float_win is None:
                return
            sw = self._float_win.winfo_screenwidth()
            sh = self._float_win.winfo_screenheight()
            # 按最大可能宽度预留，免得气泡一长就顶出屏幕右缘
            self._float_pos = [sw - FLOAT_WIN_MAX_W - 16,
                               sh - FLOAT_WIN_H - 140]
            self.place_float(force=True)
            self._schedule_float_save()
            self.refresh_float(force=True)
            self.app.notify("已复位", "Tom 已回到右下角")
        except Exception as e:
            log_error(f"reset float pos failed: {e}")

    def _selfcheck(self):
        """
        临时把显示放大到 22pt、黑白描边拉满，钉在最顶 3 秒。

        用途：一眼确认程序到底在哪儿、能不能显示。
        - 能看见 -> 位置/显示链路正常，只是平时字偏小；
        - 看不见 -> 不是字号和配色的问题，而是窗口压根没被合成出来。
        """
        try:
            saved = (self._font, self._fg, self._outline, self.PAD_X)
            self._font = self.tkfont.Font(family="微软雅黑", size=22,
                                          weight="bold")
            self._fg = "#FFFFFF"
            self._outline = "#000000"
            self.PAD_X = 16
            self._last_text = None
            self._last_pos = None
            self._last_geom = None
            self.refresh()
            self._force_topmost(self.root)
            self._repaint("selfcheck")

            def restore():
                (self._font, self._fg, self._outline, self.PAD_X) = saved
                self._last_text = None
                self._last_pos = None
                self._last_geom = None
                try:
                    self.refresh()
                    self._repaint("selfcheck-restore")
                except Exception as e:
                    log_error(f"selfcheck restore failed: {e}")

            self.root.after(3000, restore)
        except Exception as e:
            log_error(f"selfcheck failed: {e}")

    def show_quick_menu(self, x=None, y=None, anchor="tray"):
        """
        弹出可操作的快捷菜单。

        任务栏右键 / 悬浮窗右键**共用同一套菜单**（用户要求两处功能一致），
        差别只在定位策略（anchor 参数）与「任务栏专属项」的措辞。
        """
        try:
            drunk, total, remain, pct = self._status()
            d = self.app.data
            on_float = anchor == "float"

            m = self.tk.Menu(self.root, tearoff=0)
            try:
                m.configure(font=("微软雅黑", 10))
            except Exception:
                pass

            # ---- 顶部：当前状态（只读） ----
            m.add_command(label=f"已喝 {drunk} / {total} ml     {pct}%",
                          state="disabled")
            m.add_command(label=f"还差 {remain} ml · {self._next_remind_text()}",
                          state="disabled")
            m.add_separator()

            # ---- 记录喝水：小口档（日常随手喝几口）----
            for label, amt in QUICK_SIPS:
                m.add_command(label=label,
                              command=lambda a=amt: self._defer(self._record, a))
            m.add_separator()
            # ---- 记录喝水：整杯档（一杯/一瓶）----
            for amt in QUICK_CUPS:
                m.add_command(label=f"喝 {amt} ml",
                              command=lambda a=amt: self._defer(self._record, a))
            m.add_command(label="自定义水量…",
                          command=lambda: self._defer(self._ask_amount))
            m.add_separator()

            # ---- 撤销上一次 ----
            logs = d.get("logs") or []
            if logs:
                last = logs[-1]
                m.add_command(
                    label=f"撤销上次（+{last['amount']} ml {last['time']}）",
                    command=lambda: self._defer(self._undo))
            else:
                m.add_command(label="撤销上次（暂无记录）", state="disabled")
            m.add_separator()

            # 曲线窗口也跑在主线程（TaskbarDisplay 自己的方法），
            # 这里必须用 _defer 转交，且直接调 _show_chart —— 之前接的是
            # app.show_log（文字对话框），用户点了看不到图，就是这个漏接。
            m.add_command(label="查看今日记录（曲线）",
                          command=lambda: self._defer(self._show_chart))
            m.add_command(label="继续提醒" if d.get("paused") else "暂停提醒",
                          command=lambda: self._defer(self.app.toggle_pause))
            # ---- 显示相关：两处入口给的措辞不同，能力一致 ----
            if on_float:
                # 悬浮窗上右键：指向「任务栏显示」和「悬浮窗自己」两个开关
                m.add_command(
                    label="在任务栏显示进度",
                    command=lambda: self._defer(self.app.toggle_display))
                m.add_command(
                    label="关闭桌面悬浮窗",
                    command=lambda: self._defer(self._toggle_float))
                m.add_command(label="复位悬浮窗到右下角",
                              command=lambda: self._defer(
                                  self._reset_float_pos))
            else:
                m.add_command(label="隐藏任务栏显示",
                              command=lambda: self._defer(self._hide_self))
                m.add_command(label="复位到任务栏",
                              command=lambda: self._defer(self._reset_pos))
                m.add_command(label="显示自检（放大 3 秒）",
                              command=lambda: self._defer(self._selfcheck))
            m.add_separator()
            m.add_command(label="退出",
                          command=lambda: self._defer(self.app.quit))

            self._popup_menu(m, x, y, anchor=anchor)
        except Exception as e:
            log_error(f"quick menu failed: {e}")

    def _popup_menu(self, m, x=None, y=None, anchor="tray"):
        """
        菜单定位。

        anchor="tray"：任务栏用。任务栏在屏幕底部，所以菜单必须整体落在
        任务栏上方。注意：Windows 的原生弹出菜单在「给定位置放不下」时，
        会自己再往上翻一次；如果我们已经算到任务栏上沿、又让它顶到工作区
        之外，就会被二次上移，菜单飞到屏幕中间。所以这里的 y 要保证
        y + 菜单高度 <= 任务栏上沿，让系统不需要再做调整。

        anchor="float"：悬浮窗用。悬浮窗在屏幕任意位置，菜单应该贴着
        点击点弹出（右下展开），而不是硬往屏幕上方甩。
        """
        try:
            m.update_idletasks()
            mw, mh = m.winfo_reqwidth(), m.winfo_reqheight()
        except Exception:
            mw, mh = 240, 420

        if x is None or y is None:
            x, y = self._display_screen_xy()   # 菜单要的是屏幕坐标
            x += 20

        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()

        if anchor == "float":
            # 悬浮窗：贴着点击点右下展开；贴边时自动翻转，别飞出屏幕
            x = int(x)
            y = int(y)
            if x + mw + 4 > sw:
                x = x - mw
            if y + mh + 4 > sh:
                y = y - mh
            x = max(4, min(x, sw - mw - 4))
            y = max(4, min(y, sh - mh - 4))
        else:
            # 下边界 = 任务栏上沿（拿不到就用屏幕高度）
            bottom = sh
            try:
                u32 = ctypes.windll.user32
                tray = u32.FindWindowW("Shell_TrayWnd", None)
                if tray:
                    tr = wintypes.RECT()
                    u32.GetWindowRect(tray, ctypes.byref(tr))
                    if 0 < tr.top < sh:
                        bottom = tr.top
            except Exception:
                pass

            x = max(4, min(int(x), sw - mw - 4))
            # 优先向上展开，且保证「不越出任务栏上沿」
            y = min(int(y) - mh, bottom - mh - 4)
            y = max(4, y)

        # 菜单打开期间屏蔽钩子，否则「点一下关掉菜单」会立刻又弹出来
        self._menu_open = True
        try:
            m.tk_popup(x, y)
        finally:
            try:
                m.grab_release()
            except Exception:
                pass
            # 丢掉菜单交互期间产生的残留点击，避免关掉菜单马上又弹一次
            self._discard_pending_mouse()
            self._menu_open = False
        # 弹菜单会重新载入不少界面页面，关掉后顺手交还一次，
        # 让常驻内存在交互结束后尽快落回去
        try:
            self.root.after(2500, trim_memory)
        except Exception:
            pass

    def _discard_pending_mouse(self):
        w = self.watcher
        if w is None:
            return
        while True:
            try:
                w.events.get_nowait()
            except queue.Empty:
                return

    def _display_xy(self):
        """显示窗口左上角（任务栏客户区坐标）—— _manual_pos 用的就是这套坐标"""
        if self._last_pos:
            return int(self._last_pos[0]), int(self._last_pos[1])
        return 0, 0

    def _display_screen_xy(self):
        """显示窗口左上角（屏幕坐标）—— 给菜单定位用"""
        if self._last_geom:
            return int(self._last_geom[0]), int(self._last_geom[1])
        try:
            return self.root.winfo_rootx(), self.root.winfo_rooty()
        except Exception:
            return 0, 0

    # ---------- 记录 / 撤销 / 自定义输入 ----------
    def _defer(self, fn, *args):
        """
        菜单项的动作延后到菜单完全关闭后再执行。

        tk_popup 是阻塞的模态循环，直接在它的命令回调里创建新窗口
        （尤其是带 grab 的输入面板）容易和菜单的 grab 打架，
        延后一小会儿最稳。
        """
        try:
            self.root.after(60, lambda: fn(*args))
        except Exception:
            try:
                fn(*args)
            except Exception as e:
                log_error(f"defer exec failed: {e}")

    def _record(self, amount):
        self.app.add(amount)
        self.refresh()

    def _undo(self):
        last = self.app.undo_last()
        self.refresh()
        if last:
            self.app.notify("已撤销",
                            f"减去 {last['amount']} ml（{last['time']} 的记录）")

    def _ask_amount(self):
        """自定义水量输入面板：贴在任务栏上方，Enter 确认 / Esc 取消"""
        tk = self.tk
        _, _, remain, _ = self._status()

        win = tk.Toplevel(self.root)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.configure(bg="#0D1117")

        body = tk.Frame(win, bg="#161B22", highlightthickness=1,
                        highlightbackground="#2D333B")
        body.pack(fill="both", expand=True, padx=1, pady=1)

        tk.Label(body, text="记录喝水量", bg="#161B22", fg="#E6EDF3",
                 font=("微软雅黑", 10, "bold")).pack(anchor="w", padx=14,
                                                     pady=(12, 1))
        tk.Label(body, text=f"今日还差 {remain} ml", bg="#161B22", fg="#8B949E",
                 font=("微软雅黑", 8)).pack(anchor="w", padx=14)

        var = tk.StringVar(value="200")
        entry = tk.Entry(body, textvariable=var, width=12, justify="center",
                         font=("微软雅黑", 15, "bold"), relief="flat",
                         bg="#0D1117", fg="#6FC3FF", insertbackground="#6FC3FF")
        entry.pack(padx=14, pady=(8, 0), ipady=5, fill="x")

        tip = tk.Label(body, text="", bg="#161B22", fg="#FF7B72",
                       font=("微软雅黑", 8))
        tip.pack(anchor="w", padx=14, pady=(4, 0))

        row = tk.Frame(body, bg="#161B22")
        row.pack(fill="x", padx=14, pady=(8, 12))

        def close(_e=None):
            self._panel_open = False
            try:
                win.grab_release()
            except Exception:
                pass
            try:
                win.destroy()
            except Exception:
                pass
            # 面板关掉后把热区还回来
            if self.hot is not None:
                try:
                    self.hot.deiconify()
                    self.hot.lift()
                except Exception:
                    pass
            try:
                self.root.after(2500, trim_memory)
            except Exception:
                pass

        def confirm(_e=None):
            raw = (var.get() or "").strip()
            try:
                v = int(float(raw))
            except Exception:
                tip.config(text="请输入数字，例如 200")
                return
            if v < 10 or v > 3000:
                tip.config(text="请输入 10 ~ 3000 之间的数值")
                return
            close()
            self._record(v)

        tk.Button(row, text="取消", command=close, width=8, relief="flat",
                  font=("微软雅黑", 9), bg="#21262D", fg="#C9D1D9",
                  activebackground="#30363D", activeforeground="#FFFFFF",
                  cursor="hand2").pack(side="right", padx=(0, 8))
        tk.Button(row, text="确定", command=confirm, width=8, relief="flat",
                  font=("微软雅黑", 9, "bold"), bg="#1F6FEB", fg="#FFFFFF",
                  activebackground="#388BFD", activeforeground="#FFFFFF",
                  cursor="hand2").pack(side="right")

        for w in (win, entry):
            w.bind("<Return>", confirm)
            w.bind("<KP_Enter>", confirm)
            w.bind("<Escape>", close)

        # 输入面板弹出期间先让出热区，避免热区压在上面；
        # 同时丢掉残留点击，免得面板刚出现就被下一次点击弄乱
        self._panel_open = True
        self._discard_pending_mouse()
        if self.hot is not None:
            try:
                self.hot.withdraw()
            except Exception:
                pass

        # 定位：贴在任务栏进度显示的正上方（面板是独立顶层窗口，用屏幕坐标）
        win.update_idletasks()
        w_, h_ = win.winfo_reqwidth(), win.winfo_reqheight()
        gx, gy = self._display_screen_xy()
        dw = self._last_geom[2] if self._last_geom else 120
        sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
        x = max(4, min(gx + dw // 2 - w_ // 2, sw - w_ - 4))
        y = max(4, gy - h_ - 10)
        win.geometry(f"+{x}+{y}")

        try:
            win.wait_visibility()
            win.grab_set()
        except Exception as e:
            log_error(f"ask_amount grab failed: {e}")
        entry.focus_force()
        entry.select_range(0, "end")
        entry.icursor("end")

    def _hide_self(self):
        self.app.display_wanted = False

    # ---------- 悬浮窗（Tom 常驻，桌面任意位置）----------
    def _float_geom(self):
        """
        悬浮窗当前的屏幕矩形 (x, y, w, h)，取不到返回 None。

        ★ 用 Win32 GetWindowRect 而不是 Tk 的 winfo_rootx/width：钩子给的是
        屏幕物理坐标，Tk 那套在 overrideredirect + 多显示器/高 DPI 下偶尔
        和物理坐标差一截，导致「明明点在窗口上却判定 miss」。
        """
        w = self._float_win
        if w is None:
            return None
        try:
            hwnd = int(w.winfo_id())
            r = wintypes.RECT()
            if ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(r)):
                return (r.left, r.top, r.right - r.left, r.bottom - r.top)
        except Exception:
            pass
        try:
            return (w.winfo_rootx(), w.winfo_rooty(),
                    w.winfo_width(), w.winfo_height())
        except Exception:
            return None

    def _hit_float(self, x, y):
        """屏幕坐标是否落在悬浮窗上（含左侧展开的选项面板）"""
        r = self._float_geom()
        if r:
            fx, fy, fw, fh = r
            if fx - 2 <= x <= fx + fw + 2 and fy - 2 <= y <= fy + fh + 2:
                return True
        if self._float_menu is not None:
            try:
                m = self._float_menu
                if m.winfo_viewable():
                    mx, my = m.winfo_rootx(), m.winfo_rooty()
                    mw, mh = m.winfo_width(), m.winfo_height()
                    if mx - 2 <= x <= mx + mw + 2 and my - 2 <= y <= my + mh + 2:
                        return True
            except Exception:
                pass
        return False

    def _float_menu_hit(self, x, y):
        """
        屏幕坐标落在选项面板的第几行（不在面板上返回 None）。

        和 _float_geom 同理：用 Win32 矩形，别用 Tk 的 winfo_*。
        """
        m = self._float_menu
        if m is None:
            return None
        try:
            hwnd = int(m.winfo_id())
            u32 = ctypes.windll.user32
            if not u32.IsWindowVisible(hwnd):
                return None
            r = wintypes.RECT()
            if not u32.GetWindowRect(hwnd, ctypes.byref(r)):
                return None
            mx, my = r.left, r.top
            mw, mh = r.right - r.left, r.bottom - r.top
            if not (mx <= x <= mx + mw and my <= y <= my + mh):
                if self._dbg_hit:
                    log_error(f"[hit] miss pt=({x},{y}) menu=({mx},{my},"
                              f"{mw}x{mh})")
                return None
            idx = int((y - my) // FLOAT_MENU_ROW)
            if 0 <= idx < len(FLOAT_ITEMS):
                return idx
        except Exception as e:
            log_error(f"float menu hit failed: {e}")
        return None

    def _build_float_window(self):
        """
        建悬浮窗：顶层无边框 + 键色抠图 + 常驻最前。

        与任务栏窗口的关键差别：**不挂任务栏**。挂成任务栏子窗口会被父窗口
        裁剪，出不了任务栏那一行 —— 而悬浮窗要能在桌面任意位置拖。
        顶层 + topmost 在桌面区域不会被任务栏盖住（它俩不在同一块地方抢）。
        """
        if not self._float_enabled or self._float_win is not None:
            return
        try:
            tk = self.tk
            win = tk.Toplevel(self.root)
            win.title(self.FLOAT_TITLE)
            win.overrideredirect(True)
            win.configure(bg=self.TRANSPARENT_KEY)
            win.attributes("-topmost", True)
            # 点击不抢焦点（否则会把用户正在打字的窗口踢到后台）
            self._no_activate(win, topmost=True)

            c = tk.Canvas(win, bg=self.TRANSPARENT_KEY,
                          width=FLOAT_W, height=FLOAT_WIN_H,
                          highlightthickness=0, bd=0)
            # 窗口宽度是动态的（见 _resize_float_win），Canvas 要跟着铺满，
            # 否则加宽后右侧会露出未绘制的键色区块。
            c.pack(fill="both", expand=True)
            win.geometry(f"{FLOAT_W}x{FLOAT_WIN_H}"
                         f"+{(self._float_pos or [0, 0])[0]}"
                         f"+{(self._float_pos or [0, 0])[1]}")
            win.deiconify()

            # 抠图必须放在最末（和任务栏窗口同一条铁律：先建窗、后抠图）
            win.attributes("-transparentcolor", self.TRANSPARENT_KEY)
            win.update()

            self._float_win = win
            self._float_canvas = c
            self._float_win_w = FLOAT_W       # 初始宽度，refresh 里会按文案调
            # ---- 悬停水壶光标 ----
            # 用 <Enter>/<Leave> 而不是全局钩子：这是**本地窗口事件**，
            # 不经过 MouseWatcher（钩子只放行点击、丢弃移动），代价为零。
            try:
                c.bind("<Enter>", self._on_float_enter)
                c.bind("<Leave>", self._on_float_leave)
                win.bind("<Enter>", self._on_float_enter)
                win.bind("<Leave>", self._on_float_leave)
            except Exception as e:
                log_error(f"bind float enter/leave failed: {e}")
            # 位置兜底：没存过、或存到屏幕外，就放到主屏右下角往上一点
            if not self._float_pos_ok(self._float_pos):
                sw = win.winfo_screenwidth()
                sh = win.winfo_screenheight()
                # 按最大可能宽度预留（气泡加宽时不会溢出屏幕）
                self._float_pos = [sw - FLOAT_WIN_MAX_W - 16,
                                   sh - FLOAT_WIN_H - 120]
            self.place_float(force=True)
            self.refresh_float(force=True)
            log_error(f"悬浮窗已建: {self._float_pos}")
        except Exception as e:
            log_error(f"build float window failed: {e}")
            self._float_win = None

    def _float_pos_ok(self, pos):
        """位置是否可信：必须有一部分落在某块屏幕内（换分辨率/拔显示器后失效）"""
        if not pos or len(pos) != 2:
            return False
        try:
            x, y = int(pos[0]), int(pos[1])
        except Exception:
            return False
        u32 = ctypes.windll.user32
        vx = u32.GetSystemMetrics(76)        # SM_XVIRTUALSCREEN
        vy = u32.GetSystemMetrics(77)
        vw = u32.GetSystemMetrics(78)
        vh = u32.GetSystemMetrics(79)
        if vw <= 0 or vh <= 0:
            return True
        # 至少要留 24px 在可见区域内，否则用户根本够不着
        ww = getattr(self, "_float_win_w", FLOAT_W)
        return (x + ww > vx + 24 and x < vx + vw - 24
                and y + FLOAT_WIN_H > vy + 24 and y < vy + vh - 24)

    def place_float(self, force=False):
        """把悬浮窗摆到 _float_pos（屏幕坐标）"""
        if self._float_win is None:
            return
        if not self._float_pos_ok(self._float_pos):
            return
        try:
            x, y = int(self._float_pos[0]), int(self._float_pos[1])
            ww = getattr(self, "_float_win_w", FLOAT_W)
            self._float_win.geometry(f"{ww}x{FLOAT_WIN_H}+{x}+{y}")
            if force:
                self._float_win.update_idletasks()
        except Exception as e:
            log_error(f"place float failed: {e}")

    def _float_avatar(self):
        """
        悬浮窗用的 PhotoImage：按当前阶段现渲染一张（尺寸独立于任务栏）。

        ★ 按**物理像素**渲染：150% 缩放下 64 逻辑像素 = 96 物理像素，
          直接按 64 出图再被系统放大就会糊。这里把渲染尺寸乘上屏幕缩放，
          并用超采样 + alpha 羽化（见 tom_photo_bytes），得到锐利且无锯齿
          的边缘。Tk 的 PhotoImage 按像素存放，放大到物理尺寸后由系统
          1:1 呈现，不会再被插值。
        """
        key = self._avatar_key()
        if self._float_last_key == key and self._float_av is not None:
            return self._float_av
        try:
            src = self._avatar_pil(key)
            if src is None:
                self._float_av = None
                self._float_last_key = key
                return None
            px = int(round(FLOAT_AV_PX * _screen_scale()))
            self._float_av = self.tk.PhotoImage(
                data=tom_photo_bytes(src, px), master=self._float_win)
            self._float_last_key = key
            return self._float_av
        except Exception as e:
            log_error(f"float avatar failed: {e}")
            self._float_av = None
            return None

    def _bubble_text(self, drunk, total, remain, pct):
        """
        聊天气泡里显示的那句话。

        设计原则：
          - **永远先给"还差多少"**，进度是可行动的信息，放最前；
          - 语气跟着进度走：催 -> 平 -> 肯定 -> 夸，不油腻；
          - 特殊态（暂停 / 达标 / 未开始）单独一句话，不用报数字。
        文案长度都控制在 12 个全角字以内，气泡不会撑成一条横幅。
        """
        d = self.app.data
        if d.get("paused"):
            return "先歇会儿～"
        if drunk >= total:
            return "今天喝够啦！"
        if drunk == 0:
            return "该喝水啦"
        if pct >= 90:
            return f"还差 {remain} ml，就快了"
        if pct >= 75:
            return f"还差 {remain} ml，加把劲"
        if pct >= 50:
            return f"还差 {remain} ml，过半了"
        if pct >= 25:
            return f"还差 {remain} ml，继续"
        return f"还差 {remain} ml"

    def _bubble_metrics(self, text, c):
        """
        量出气泡需要多宽、用多大字号。

        返回 (文字宽, 字号, 实际字号字体)。宽度超上限就逐级缩字号，
        缩到 7pt 还超就按 7pt 截断（实际不会发生：最长文案在 10pt 才 135px，
        上限 220 足够）。
        """
        fs = BUBBLE_FONT_SIZE
        tw = 0
        while fs >= 7:
            font = ("微软雅黑", fs)
            tid = c.create_text(0, -200, text=text, font=font, anchor="nw")
            bb = c.bbox(tid)
            c.delete(tid)
            tw = (bb[2] - bb[0]) if bb else 0
            if tw + BUBBLE_PAD_X * 2 <= BUBBLE_MAX_W:
                return tw, fs, font
            fs -= 1
        return tw, 7, ("微软雅黑", 7)

    def _bubble_text_width(self, text, c):
        """只要宽度（给窗口 resize 用）"""
        tw, _, _ = self._bubble_metrics(text, c)
        return tw

    def _resize_float_win(self, need_w):
        """
        按气泡所需宽度调整悬浮窗宽度。

        Tom 始终在窗口内**水平居中**，所以宽度变化只影响两侧留白，
        不会让 Tom 位移。

        ★ 关键：加宽后要重新夹回屏幕内 —— 否则右边缘会溢出屏幕，
          屏幕外的部分抓不到、也看不见，看起来就是「右侧一条黑边」。
          （踩过：窗口 146 宽放在 x=2424，右边界 2570 超出 2560 屏幕宽，
            右侧 10px 全是黑的。）溢出时把窗口整体左移，保持完全可见。
        """
        w = self._float_win
        if w is None:
            return
        new_w = max(BUBBLE_MIN_W, min(FLOAT_WIN_MAX_W, int(need_w)))
        if new_w == getattr(self, "_float_win_w", None):
            return
        self._float_win_w = new_w
        try:
            x, y = int(self._float_pos[0]), int(self._float_pos[1])
            # 夹回屏幕：横向不许溢出，纵向同理
            u32 = ctypes.windll.user32
            vx = u32.GetSystemMetrics(76)
            vy = u32.GetSystemMetrics(77)
            vw = u32.GetSystemMetrics(78)
            vh = u32.GetSystemMetrics(79)
            if vw > 0:
                if x + new_w > vx + vw:
                    x = vx + vw - new_w
                if x < vx:
                    x = vx
            if vh > 0:
                if y + FLOAT_WIN_H > vy + vh:
                    y = vy + vh - FLOAT_WIN_H
                if y < vy:
                    y = vy
            self._float_pos = [x, y]
            w.geometry(f"{new_w}x{FLOAT_WIN_H}+{x}+{y}")
            # ★ 改完几何必须 update 让它落到窗口管理器 —— 否则 Tk 只是
            #   记下了新值，Win32 那边的实际矩形还是旧的，
            #   GetWindowRect（以及抓屏、点击命中）全都会读到旧位置。
            w.update_idletasks()
            w.update()
        except Exception as e:
            log_error(f"resize float win failed: {e}")

    def _round_rect(self, c, x0, y0, x1, y1, r, fill, outline="", width=1,
                    tags=()):
        """
        在 Canvas 上画一个**圆角矩形**（Tk 没有原生圆角矩形）。

        画法：两扇形角 + 中间十字矩形填实 + 四段直线补描边。
        顺序很讲究：先把**填充**铺满（含四角扇形），再补描边 —— 描边
        用直线独立画，避免扇形 outline 在接缝处叠出深色小点。

        ★ 关于贴边裁切：Tk 描边以路径为中线向两侧各溢 width/2。所以
          outline 只画在「内缩 0.5px」的路径上、且调用方留出 ≥1px 边距，
          圆角才不会被窗口边界切掉一角（踩过：角看着是方的）。
        """
        rr = max(1, int(r))
        # ---- 填充：扇形负责四角，两个矩形拼出十字中段 ----
        c.create_arc(x0, y0, x0 + 2 * rr, y0 + 2 * rr,
                     start=90, extent=90, fill=fill, outline="",
                     style="pieslice", tags=tags)
        c.create_arc(x1 - 2 * rr, y0, x1, y0 + 2 * rr,
                     start=0, extent=90, fill=fill, outline="",
                     style="pieslice", tags=tags)
        c.create_arc(x0, y1 - 2 * rr, x0 + 2 * rr, y1,
                     start=180, extent=90, fill=fill, outline="",
                     style="pieslice", tags=tags)
        c.create_arc(x1 - 2 * rr, y1 - 2 * rr, x1, y1,
                     start=270, extent=90, fill=fill, outline="",
                     style="pieslice", tags=tags)
        c.create_rectangle(x0 + rr, y0, x1 - rr, y1,
                           fill=fill, outline="", tags=tags)
        c.create_rectangle(x0, y0 + rr, x1, y1 - rr,
                           fill=fill, outline="", tags=tags)
        if not outline:
            return
        # ---- 描边：四角扇形只描弧、四边用直线补齐，接缝无重叠 ----
        c.create_arc(x0, y0, x0 + 2 * rr, y0 + 2 * rr,
                     start=90, extent=90, style="arc",
                     outline=outline, width=width, tags=tags)
        c.create_arc(x1 - 2 * rr, y0, x1, y0 + 2 * rr,
                     start=0, extent=90, style="arc",
                     outline=outline, width=width, tags=tags)
        c.create_arc(x0, y1 - 2 * rr, x0 + 2 * rr, y1,
                     start=180, extent=90, style="arc",
                     outline=outline, width=width, tags=tags)
        c.create_arc(x1 - 2 * rr, y1 - 2 * rr, x1, y1,
                     start=270, extent=90, style="arc",
                     outline=outline, width=width, tags=tags)
        c.create_line(x0 + rr, y0, x1 - rr, y0,
                      fill=outline, width=width, tags=tags)
        c.create_line(x0 + rr, y1, x1 - rr, y1,
                      fill=outline, width=width, tags=tags)
        c.create_line(x0, y0 + rr, x0, y1 - rr,
                      fill=outline, width=width, tags=tags)
        c.create_line(x1, y0 + rr, x1, y1 - rr,
                      fill=outline, width=width, tags=tags)

    def _draw_bubble(self, c, text, pct):
        """
        在 Canvas 顶部画一个**精致的**聊天气泡（圆角矩形 + 指下的小三角）。

        三处做得比"能看"更进一步：
          1. **留白**：左右/上各留 BUBBLE_MARGIN，圆角不被窗口边界切；
          2. **投影**：气泡下方叠 1~2 层很淡的圆角矩形，做出"浮起"感，
             而不是一张贴在玻璃上的白纸；
          3. **三角融合**：小三角先画（带描边），再用气泡底色的直线盖掉
             它与气泡的接缝，看起来是从气泡"长"出来的。
        """
        win_w = getattr(self, "_float_win_w", FLOAT_W)
        tw, fs, font = self._bubble_metrics(text, c)
        # 气泡宽度 = 文字宽 + 左右内边距；上限跟着**窗口**走，
        # 永远留出 BUBBLE_MARGIN 的边距（否则圆角贴死在窗口边）。
        room = win_w - BUBBLE_MARGIN * 2
        bw = tw + BUBBLE_PAD_X * 2
        bw = max(min(BUBBLE_MIN_W - BUBBLE_MARGIN * 2 - 2, room),
                 min(BUBBLE_MAX_W, room, bw))
        cx = win_w // 2
        x0 = cx - bw // 2
        x1 = cx + bw // 2
        y0 = BUBBLE_MARGIN
        y1 = BUBBLE_MARGIN + BUBBLE_H
        r = BUBBLE_R

        # ---- 1) 投影：在气泡下方叠两层极淡圆角矩形，越靠下越淡 ----
        if BUBBLE_SHADOW > 0:
            shade = [BUBBLE_SHADOW_C, "#F2F5F8"]
            for k in range(BUBBLE_SHADOW, 0, -1):
                off = k
                self._round_rect(
                    c, x0 + 1, y0 + off + 1, x1 - 1, y1 + off + 1,
                    r, fill=shade[k - 1])

        # ---- 2) 指向 Tom 的小三角（先画，之后用底边直线盖住接缝）----
        tx = cx
        ty = y1
        tail = [
            (tx - BUBBLE_TAIL_W, ty - 1),
            (tx + BUBBLE_TAIL_W, ty - 1),
            (tx, ty + BUBBLE_TAIL),
        ]
        c.create_polygon(*[v for pt in tail for v in pt],
                         fill=BUBBLE_BG, outline=BUBBLE_EDGE, width=1)

        # ---- 3) 气泡本体（圆角矩形，细描边）----
        self._round_rect(c, x0, y0, x1, y1, r,
                         fill=BUBBLE_BG, outline=BUBBLE_EDGE, width=1)

        # ---- 4) 用气泡底色盖掉三角与气泡之间的那条内部接缝 ----
        c.create_line(tx - BUBBLE_TAIL_W + 1, ty,
                      tx + BUBBLE_TAIL_W - 1, ty,
                      fill=BUBBLE_BG, width=1)

        # ---- 5) 内嵌进度条：贴在气泡内底部，从"孤立元素"变成"信息卡底边" ----
        self._draw_bubble_bar(c, x0, x1, y1, pct)

        # ---- 6) 文字：水平居中；垂直居中于**文字区**
        #          （顶边往下 BUBBLE_PAD_TOP，高度 BUBBLE_TEXT_H）
        #          —— 文字区与进度条区之间有 BUBBLE_TEXT_BAR_GAP 留白，
        #          不再出现"文字压在进度条上"（踩过）。
        text_cy = y0 + BUBBLE_PAD_TOP + BUBBLE_TEXT_H // 2
        c.create_text(cx, text_cy, text=text, font=font, fill=BUBBLE_FG)

    def _draw_bubble_bar(self, c, bx0, bx1, by1, pct):
        """
        画嵌在气泡底部的细进度条（胶囊形）。

        轨道比气泡白略深一档（#EDF1F5），看得出是"槽"而不是脏点；
        填充色随进度由蓝转青转绿转金（和原先的语义一致）。
        0% 时左端点一个小圆点，避免"空槽"看着像没画。
        """
        y = by1 - BUBBLE_BAR_BOTTOM
        x0 = bx0 + BUBBLE_BAR_INSET
        x1 = bx1 - BUBBLE_BAR_INSET
        if x1 - x0 < BAR_H * 3:
            return                       # 气泡太窄就不画了，免得挤成一坨
        r = BAR_R

        # 轨道
        self._round_rect(c, x0, y, x1, y + BAR_H, r, fill=BAR_TRACK)

        full = x1 - x0
        fill_w = int(full * pct / 100)
        if pct > 0:
            fill_w = max(fill_w, BAR_H)
            col = self._bar_color(pct)
            self._round_rect(c, x0, y, x0 + fill_w, y + BAR_H, r, fill=col)
        else:
            # 0%：左端一个小圆点，提示"从这里开始"
            c.create_oval(x0, y, x0 + 2 * r, y + BAR_H,
                          fill=BAR_TIP, outline="")

    def _bar_color(self, pct):
        """按百分比取进度条颜色（蓝→青→绿→金，越喝越"暖"）。"""
        color = BAR_COLORS[0][1]
        for th, col in BAR_COLORS:
            if pct >= th:
                color = col
        return color

    def refresh_float(self, force=False):
        """
        重画悬浮窗（气泡 + Tom + 进度条）。

        版面（自上而下，均含 BUBBLE_MARGIN 内边距）：
            MARGIN .. MARGIN+BUBBLE_H      聊天气泡
            .. +BUBBLE_GAP                 指下的小三角
            余下                            Tom 头像（居中）+ 底部胶囊进度条
        签名没变就跳过，避免无谓重绘。
        """
        w = self._float_win
        if w is None or self._float_canvas is None:
            return
        try:
            drunk, total, remain, pct = self._status()
            txt = self._bubble_text(drunk, total, remain, pct)
            sig = f"{self._avatar_key()}|{pct}|{txt}"
            if not force and sig == getattr(self, "_float_sig", None):
                return
            self._float_sig = sig
            c = self._float_canvas

            # 先按文案把窗口宽度撑够（Tom 居中，宽度变化不影响它位置）
            # 宽度 = 文字宽 + 左右内边距 + 两侧 MARGIN + 描边余量(2)
            tw = self._bubble_text_width(txt, c)
            self._resize_float_win(
                max(FLOAT_W, tw + BUBBLE_PAD_X * 2 + BUBBLE_MARGIN * 2 + 2))

            c.delete("all")
            cx = getattr(self, "_float_win_w", FLOAT_W) // 2

            # Tom 的垂直位置：在「气泡尾巴尖」与「窗口底」之间**真正居中**。
            # 进度条已移进气泡底部，Tom 脚下不再有独立元素，所以下边界
            # 直接用 FLOAT_WIN_H；不用 FLOAT_H 硬算 —— 头像实际只有
            # FLOAT_AV_PX 高，硬算会让 Tom 偏上、下巴离底部太远（看着悬空）。
            tail_bottom = BUBBLE_MARGIN + BUBBLE_H + BUBBLE_GAP
            cy = (tail_bottom + FLOAT_WIN_H) // 2

            # ---- 顶部聊天气泡（内含进度条）----
            self._draw_bubble(c, txt, pct)

            # ---- Tom 头像 ----
            av = self._float_avatar()
            if av is not None:
                # 记录 item id，动画时改坐标用
                self._float_av_item = c.create_image(cx, cy, image=av)
                self._float_av_item_xy = (cx, cy)
            else:
                # 素材缺失的兜底：画个圆 + 百分比，至少还有信息量
                self._float_av_item = c.create_oval(
                    cx - 28, cy - 28, cx + 28, cy + 28,
                    fill="#1F6FEB", outline="")
                self._float_av_item_xy = (cx, cy)
                c.create_text(cx, cy, text=f"{pct}%", fill="#FFFFFF",
                              font=("微软雅黑", 14, "bold"))

            # ---- 进度条已融进气泡底部（见 _draw_bubble_bar）----
            # 早先这里还有一条独立贴底的胶囊进度条，观感"突兀"，已移除；
            # 现在整窗只有「气泡（含进度条）+ Tom」两段，更干净。
            if force:
                w.update_idletasks()
        except Exception as e:
            log_error(f"refresh float failed: {e}")

    def _popup_float_menu(self):
        """在悬浮窗左侧弹出「喝 30 / 喝 50 / 自定义」三个选项"""
        if self._float_menu is not None or self._float_win is None:
            return
        try:
            tk = self.tk
            r = self._float_geom()
            if r is None:
                return
            fx, fy, fw, fh = r
            rows = len(FLOAT_ITEMS)
            mh = rows * FLOAT_MENU_ROW
            mx = fx - FLOAT_MENU_W - 6
            # 垂直对齐「Tom 区域」的中心，而不是含气泡的整窗中心
            av_top = fy + BUBBLE_MARGIN + BUBBLE_H + BUBBLE_GAP
            my = av_top + (FLOAT_H - mh) // 2
            # 贴左边缘时改到右边，别飞出屏幕
            if mx < 0:
                mx = fx + fw + 6

            m = tk.Toplevel(self.root)
            m.overrideredirect(True)
            m.attributes("-topmost", True)
            m.configure(bg="#0D1117")
            m.geometry(f"{FLOAT_MENU_W}x{mh}+{mx}+{my}")
            self._no_activate(m, topmost=True)

            c = tk.Canvas(m, bg="#161B22", width=FLOAT_MENU_W, height=mh,
                          highlightthickness=1, bd=0)
            c.configure(highlightbackground="#2D333B")
            c.pack(fill="both", expand=True)
            for i, (label, _amt) in enumerate(FLOAT_ITEMS):
                y0 = i * FLOAT_MENU_ROW
                c.create_rectangle(0, y0, FLOAT_MENU_W, y0 + FLOAT_MENU_ROW,
                                   fill="#161B22" if i % 2 == 0 else "#1C2128",
                                   outline="", tags=f"row{i}")
                c.create_text(14, y0 + FLOAT_MENU_ROW // 2, text=label,
                              fill="#E6EDF3", anchor="w",
                              font=("微软雅黑", 10), tags=f"row{i}")
            c.create_line(0, 0, 0, mh, fill="#2D333B")
            m.update()
            self._float_menu = m
            self._float_menu_rows = [i for i in range(rows)]
            log_error("悬浮窗选项面板已弹出")
        except Exception as e:
            log_error(f"popup float menu failed: {e}")
            self._close_float_menu()

    def _close_float_menu(self):
        m = self._float_menu
        self._float_menu = None
        self._float_menu_rows = []
        if m is not None:
            try:
                m.destroy()
            except Exception:
                pass

    def _float_choose(self, idx):
        """点了选项面板的第 idx 项"""
        self._close_float_menu()
        if idx is None or not (0 <= idx < len(FLOAT_ITEMS)):
            return
        label, amt = FLOAT_ITEMS[idx]
        if amt <= 0:
            self._ask_amount()          # 「自定义…」复用现有输入面板
            return
        self._record_with_anim(amt)

    def _record_with_anim(self, amount):
        """记账 + 播一帧喝水动作"""
        try:
            self._record(amount)
        except Exception as e:
            log_error(f"float record failed: {e}")
            return
        self._play_drink_anim()

    def _play_drink_anim(self):
        """
        喝水动作（无新素材）：Tom 快速「抬起—放下」两下，配一个向上小跳。

        用 canvas.coords 平移 create_image 的 item —— 只改坐标不重建
        PhotoImage，开销极小。做完一定复位到正中，避免累积漂移。

        ★ 基准坐标从 _float_av_item_xy 取，而不是重新算 FLOAT_H//2 ——
          因为窗口顶部多了聊天气泡，Tom 的中心已经不在窗口中心了。
        """
        c = self._float_canvas
        item = getattr(self, "_float_av_item", None)
        if c is None or item is None:
            return
        cx, cy = getattr(self, "_float_av_item_xy",
                         (FLOAT_W // 2, FLOAT_WIN_H // 2))
        # 先抬起来晃两下再落回
        frames = [0, -6, 0, -6, 0]

        def step(i):
            if i >= len(frames):
                try:
                    c.coords(item, cx, cy)
                except Exception:
                    pass
                self._float_anim_job = None
                return
            try:
                c.coords(item, cx, cy + frames[i])
            except Exception:
                return
            self._float_anim_job = self.root.after(90, lambda: step(i + 1))

        step(0)

    def _toggle_float(self):
        """托盘菜单里开关悬浮窗"""
        self._float_enabled = not self._float_enabled
        self.cfg["float_enabled"] = self._float_enabled
        save_config(self.cfg)
        if self._float_enabled:
            self._build_float_window()
        else:
            self._close_float_menu()
            w = self._float_win
            self._float_win = None
            self._float_canvas = None
            self._float_av = None
            self._float_last_key = None
            if w is not None:
                try:
                    w.destroy()
                except Exception:
                    pass
        self.app.notify("悬浮窗已开启" if self._float_enabled
                        else "悬浮窗已关闭",
                        "Tom 会浮在桌面上，单击它记录喝水"
                        if self._float_enabled else "")

    def _float_on_press(self, x, y):
        """悬浮窗上的按下：准备拖动，或（按住够久）进入倒水模式"""
        r = self._float_geom()
        if r is None:
            return
        now = time.time()
        self._float_drag = {"sx": x, "sy": y,
                            "ox": int(self._float_pos[0]),
                            "oy": int(self._float_pos[1]), "moved": False,
                            "seen": now, "start": now}
        # 长按起跑：DRAG 判定与倒水判定**并行计时** ——
        #   按住不动满 POUR_HOLD_MS  -> 进倒水
        #   中途移动超阈值            -> 取消倒水，转为拖动
        self._pour_armed = False
        self._pour_t0 = None
        self._cancel_pour_hold()
        self._pour_hold_job = self.root.after(
            POUR_HOLD_MS, lambda: self._pour_begin(x, y))

    def _cancel_pour_hold(self):
        """取消"长按等待"（移动了、松手了、或已在倒水中）"""
        job = getattr(self, "_pour_hold_job", None)
        if job is not None:
            try:
                self.root.after_cancel(job)
            except Exception:
                pass
        self._pour_hold_job = None

    def _close_pour_stage(self):
        """收起舞台面板，并清掉相关计时/动画"""
        self._cancel_pour_hold()
        job = self._pour_job
        self._pour_job = None
        if job is not None:
            try:
                self.root.after_cancel(job)
            except Exception:
                pass
        w = self._pour_stage
        self._pour_stage = None
        self._pour_canvas = None
        if w is not None:
            try:
                w.destroy()
            except Exception:
                pass
        self._pour_armed = False
        self._pour_t0 = None
        self._pour_ml = 0

    def _float_on_motion(self, x, y):
        """拖动中"""
        d = self._float_drag
        if d is None:
            return
        dx, dy = x - d["sx"], y - d["sy"]
        if not d["moved"] and max(abs(dx), abs(dy)) < self.DRAG_THRESHOLD:
            return
        # 一旦真的移动了就**取消倒水**（移到倒水区就是拖位置了）
        if not d["moved"]:
            self._cancel_pour_hold()
            if self._pour_stage is not None:
                self._close_pour_stage()
        d["moved"] = True
        self._close_float_menu()        # 拖走时收起面板，免得跟跑
        self._float_pos = [d["ox"] + dx, d["oy"] + dy]
        self.place_float()

    def _float_on_release(self, x=None, y=None):
        """
        松手分三种去向（手势三分，互不冲突）：
          * 倒水中（已进倒水模式）-> 结算水量 + 播一饮而尽动画
          * 拖动过                 -> 记住位置
          * 都没发生               -> 单击，开/关选项面板

        ★ 双保险：轮询（_track_float_drag）是主路径，能实时跟手；但它依赖
        GetAsyncKeyState，而**外部进程用 mouse_event 注入的点击不一定更新
        该状态**（实测：程序自己测时能跟手，脚本注入时读不到按下）。
        所以这里再用「抬起坐标 - 按下坐标」兜一次：只要位移过阈值就认定
        是拖动，并按抬起点落位。两条路径互补，任何一条可用都能拖。
        """
        self._cancel_pour_hold()
        d = self._float_drag
        self._float_drag = None

        # ---- 倒水优先：已在倒水模式，直接结算 ----
        if self._pour_armed or self._pour_stage is not None:
            self._pour_finish()
            return
        if d is None:
            return
        if not d["moved"] and x is not None and y is not None:
            dx, dy = x - d["sx"], y - d["sy"]
            if max(abs(dx), abs(dy)) >= self.DRAG_THRESHOLD:
                d["moved"] = True
                self._float_pos = [d["ox"] + dx, d["oy"] + dy]
                self.place_float(force=True)
        if d["moved"]:
            self._schedule_float_save()
        else:
            if self._float_menu is not None:
                self._close_float_menu()
            else:
                self._popup_float_menu()

    def _schedule_float_save(self):
        """拖完稍等再存盘，避免拖动过程中疯狂写文件"""
        if self._float_save_job is not None:
            try:
                self.root.after_cancel(self._float_save_job)
            except Exception:
                pass
        self._float_save_job = self.root.after(
            FLOAT_SAVE_MS, self._save_float_pos)

    def _save_float_pos(self):
        self._float_save_job = None
        try:
            self.cfg["float_pos"] = [int(self._float_pos[0]),
                                     int(self._float_pos[1])]
            save_config(self.cfg)
        except Exception as e:
            log_error(f"save float pos failed: {e}")

    # ============ 倒水交互（长按 Tom → 舞台面板 → 倒水 → 一饮而尽）============
    # 设计要点（都来自实际约束）：
    #   * **不在悬浮窗里演这出戏** —— 悬浮窗要同时容纳气泡+Tom，太挤。
    #     正确做法是弹一块「舞台面板」（复用曲线面板那套定位/置顶/点外面收起）。
    #   * **不用真 .cur 光标** —— Windows 下 tkinter 换自定义光标很折腾；
    #     改为"藏掉系统光标 + 贴图小窗跟随"，复用 GetCursorPos。
    #   * **手势三分**：单击=菜单 / 拖拽=挪位置 / 长按=倒水，
    #     用「是否移动 + 按住时长」就能干净地分开。
    #   * 倒水途中达标**只记数不提示**，等动画放完再统一提示
    #     （否则系统通知会和动画叠在一起）。

    def _pour_frames_load(self):
        """加载倒水动画帧（PhotoImage 必须绑当前 root，root 重建要重做）"""
        if self._pour_frames and getattr(self, "_pour_frames_root", None) is self.root:
            return self._pour_frames
        frames = {}
        px = int(round(POUR_TOM_PX * _screen_scale()))
        try:
            for i in range(1, 6):
                p = TOM_PKG_DIR / f"drink_{i}.png"
                if not p.exists():
                    continue
                im = Image.open(p).convert("RGBA")
                frames[i] = self.tk.PhotoImage(
                    data=tom_photo_bytes(im, px, feather=1.0),
                    master=self.root)
            self._pour_frames = frames
            self._pour_frames_root = self.root
            log_error(f"倒水动画帧就绪: {sorted(frames)} @{px}px")
        except Exception as e:
            log_error(f"pour frames load failed: {e}")
            self._pour_frames = frames or None
        return self._pour_frames

    def _inplace_frames_load(self):
        """
        加载「悬浮窗原地喝水」的 8 帧（tom_assets/pkg2/drink_1..8.png）。

        ★ 关键：按 **FLOAT_AV_PX**（和悬浮窗头像同一个边长）渲染，
          复用同一条 `tom_photo_bytes` 高清管线 —— 这样动画里的 Tom
          和静止时的 Tom **像素级同尺寸**，不会有"变大一下"的跳变。

        PhotoImage 必须绑当前 root，root 重建（任务栏自愈）后要重做，
        所以同样用 `_inplace_frames_root` 记签名。
        """
        if (self._inplace_frames
                and getattr(self, "_inplace_frames_root", None) is self.root):
            return self._inplace_frames
        frames = {}
        px = int(round(FLOAT_AV_PX * _screen_scale()))
        # 新素材在 pkg2/；打包后是 _MEIPASS/tom_assets2（spec 里映射）
        d = getattr(self, "_inplace_asset_dir", None) or TOM_PKG2_DIR
        try:
            for i in range(1, 9):
                p = Path(d) / f"drink_{i}.png"
                if not p.exists():
                    continue
                im = Image.open(p).convert("RGBA")
                frames[i] = self.tk.PhotoImage(
                    data=tom_photo_bytes(im, px, feather=1.0),
                    master=self.root)
            self._inplace_frames = frames
            self._inplace_frames_root = self.root
            log_error(f"原地喝水帧就绪: {sorted(frames)} @{px}px dir={d}")
        except Exception as e:
            log_error(f"inplace frames load failed: {e}")
            self._inplace_frames = frames or None
        return self._inplace_frames

    # ---- 悬浮窗「原地喝水动画」（v2）------------------------------------
    # 设计要点（用户明确要求）：
    #   * **不弹面板、不放大**：动画就在悬浮窗原位演，Tom 始终
    #     FLOAT_AV_PX 那么大 —— 和静止时是同一只、同一个位置。
    #   * 动画期间**藏掉气泡**，演完带新进度再出现（用户拍板）。
    #   * 首帧(站立)接近悬浮窗原姿态、尾帧(满足)接近 stage4，
    #     两头都能顺滑接回静止状态。
    #
    # ★ 为什么逐帧换的是 `itemconfigure(image=...)` 而不是重建 item：
    #   重建 item 会让它在 z 序里跑到最上面，且闪烁；改 image 是原地替换，
    #   位置由原来的 (cx, cy) 保持不变，天然"不跳"。

    def _inplace_show_frame(self, idx):
        """把悬浮窗里 Tom 的图换成第 idx 帧（不改坐标，所以不会跳）"""
        c = self._float_canvas
        item = getattr(self, "_float_av_item", None)
        fr = self._inplace_frames_load()
        if c is None or item is None or not fr or idx not in fr:
            return False
        try:
            c.itemconfigure(item, image=fr[idx])
            return True
        except Exception as e:
            log_error(f"inplace show frame {idx} failed: {e}")
            return False

    def _inplace_hide_bubble(self):
        """动画期间藏气泡：把气泡相关的 canvas item 全部隐藏，并把窗口收成
        只有 Tom 那么宽（否则藏了气泡会留下一片空档）。"""
        c = self._float_canvas
        if c is None:
            return
        try:
            # 记下当前气泡状态，播完还原
            self._inplace_saved_bubble = {
                "win_w": getattr(self, "_float_win_w", FLOAT_W),
            }
            # 隐藏除 Tom 头像外的所有 item（气泡/三角/进度条/文字）
            ai = getattr(self, "_float_av_item", None)
            for it in c.find_all():
                if it != ai:
                    c.itemconfigure(it, state="hidden")
            # 窗口收窄到只容纳 Tom
            self._resize_float_win(FLOAT_W)
        except Exception as e:
            log_error(f"inplace hide bubble failed: {e}")

    def _inplace_restore_bubble(self):
        """动画结束：还原气泡（用最新进度重画）"""
        try:
            self._inplace_saved_bubble = None
            self.refresh_float(force=True)
        except Exception as e:
            log_error(f"inplace restore bubble failed: {e}")

    def _inplace_play(self, ml=0, on_done=None):
        """
        在悬浮窗原地播放一次「一饮而尽」8 帧动画。

        ★ 与旧 `_pour_play_drink` 的区别：旧的在**舞台面板**上放**放大版**；
          这里在**悬浮窗**上放**同尺寸**版，从头到尾都是同一只 Tom。
        """
        fr = self._inplace_frames_load()
        if not fr:
            log_error("原地喝水：没有可用帧，跳过动画")
            if on_done:
                on_done()
            return
        self._inplace_playing = True
        self._inplace_hide_bubble()

        # 按权重展开帧序
        seq = []
        for i in sorted(fr):
            seq.extend([i] * INPLACE_HOLD.get(i, 2))

        def step(k):
            if not self._inplace_playing:
                return
            if k >= len(seq):
                self._inplace_playing = False
                self._inplace_job = None
                if on_done:
                    on_done()
                return
            self._inplace_show_frame(seq[k])
            self._inplace_job = self.root.after(
                INPLACE_FRAME_MS, lambda: step(k + 1))

        step(0)

    def _inplace_stop(self):
        """中断动画（关悬浮窗/退出时调用），回到静止态"""
        self._inplace_playing = False
        if self._inplace_job is not None:
            try:
                self.root.after_cancel(self._inplace_job)
            except Exception:
                pass
            self._inplace_job = None

    def _pour_ml_now(self):
        """按住期间实时折算水量（只用于显示，不落库）"""
        if self._pour_t0 is None:
            return 0
        el = max(0.0, time.time() - self._pour_t0)
        return min(POUR_MAX_ML, int(el * POUR_ML_PER_SEC / POUR_STEP_ML)
                   * POUR_STEP_ML)

    def _pour_begin(self, x, y):
        """
        按住满 POUR_HOLD_MS -> 进入倒水模式。

        ★ v2 改法（用户要求）：**不弹舞台面板、不放大**。
          进入倒水后，悬浮窗里那只 Tom 原地循环播"低头准备接水"的两帧，
          头顶气泡临时换成"倒水中 +N ml"的提示 —— 全程同一只、同样大。

        这条 after 只有在"按住不动"时才会被触发（一移动就 after_cancel）。
        """
        # 期间已经松手/开始拖动 -> 不进倒水
        u32 = ctypes.windll.user32
        if not (u32.GetAsyncKeyState(0x01) & 0x8000):
            return
        if self._float_drag is None or self._float_drag.get("moved"):
            return
        self._pour_armed = True
        self._pour_t0 = time.time()
        self._pour_ml = 0
        self._close_float_menu()
        self._inplace_begin_hold()

    def _inplace_begin_hold(self):
        """
        倒水模式启动：悬浮窗里 Tom 原地循环"准备"帧 + 气泡显示实时水量。

        没有舞台面板 —— 就是同一只 Tom 在原位低头等着，气泡数字往上跳。
        """
        fr = self._inplace_frames_load()
        if not fr:
            return
        self._inplace_playing = True
        # 气泡保持显示，但内容改成"倒水中"（在 _pour_tick 里刷新）
        self._pour_hold_seq = list(INPLACE_HOLD_FRAMES)

        def loop(k):
            if not self._inplace_playing or not self._pour_armed:
                return
            seq = getattr(self, "_pour_hold_seq", None)
            if not seq:
                return
            self._inplace_show_frame(seq[k % len(seq)])
            self._inplace_job = self.root.after(
                INPLACE_FRAME_MS, lambda: loop(k + 1))

        self._pour_tick()
        loop(0)

    def _pour_stage_geom(self):
        """舞台面板该摆在哪：悬浮窗正上方，越界则夹回屏幕内"""
        r = self._float_geom()
        if r is None:
            return None
        fx, fy, fw, fh = r
        sx = fx + fw // 2 - POUR_STAGE_W // 2
        sy = fy - POUR_STAGE_H - POUR_STAGE_GAP
        u32 = ctypes.windll.user32
        vx, vy = u32.GetSystemMetrics(76), u32.GetSystemMetrics(77)
        vw, vh = u32.GetSystemMetrics(78), u32.GetSystemMetrics(79)
        if vw <= 0:
            vw, vh = 1920, 1080
        # 上方放不下就改到下方
        if sy < vy + 8:
            sy = fy + fh + POUR_STAGE_GAP
        sx = max(vx + 8, min(sx, vx + vw - POUR_STAGE_W - 8))
        sy = max(vy + 8, min(sy, vy + vh - POUR_STAGE_H - 8))
        return sx, sy

    def _pour_show_stage(self):
        """升起舞台面板（带 ~180ms 滑入过渡）"""
        g = self._pour_stage_geom()
        if g is None:
            return
        try:
            tk = self.tk
            w = tk.Toplevel(self.root)
            w.title("喝水进度-Pour")
            w.overrideredirect(True)
            w.attributes("-topmost", True)
            w.configure(bg="#FFFFFF")
            self._no_activate(w, topmost=True)
            c = tk.Canvas(w, bg="#FFFFFF", width=POUR_STAGE_W,
                          height=POUR_STAGE_H, highlightthickness=0, bd=0)
            c.pack(fill="both", expand=True)
            self._pour_stage = w
            self._pour_canvas = c
            self._pour_stage_target = g
            # 滑入：从目标位置下方 24px 起，逐步落到目标（after 驱动）
            sx, sy = g
            w.geometry(f"{POUR_STAGE_W}x{POUR_STAGE_H}+{sx}+{sy + 24}")
            w.update()
            self._pour_slide(0)
            log_error(f"舞台面板升起 @{g}")
        except Exception as e:
            log_error(f"pour show stage failed: {e}")
            self._close_pour_stage()

    def _pour_slide(self, step, total=6):
        """面板滑入过渡：分 total 步从 +24px 收到 0"""
        w = self._pour_stage
        if w is None:
            return
        g = getattr(self, "_pour_stage_target", None)
        if g is None:
            return
        try:
            sx, sy = g
            off = int(24 * (1 - (step + 1) / float(total)))
            w.geometry(f"{POUR_STAGE_W}x{POUR_STAGE_H}+{sx}+{sy + off}")
            if step + 1 < total:
                self._pour_job = self.root.after(
                    30, lambda: self._pour_slide(step + 1, total))
        except Exception:
            pass

    def _pour_tick(self):
        """
        按住期间持续刷新。v2：不再画舞台，改成**更新悬浮窗气泡**上的
        "倒水中 +N ml" 文案（同一只 Tom 在原位低头等着接水）。
        """
        if not self._pour_armed:
            return
        self._pour_ml = self._pour_ml_now()
        try:
            self._pour_refresh_hold_bubble()
        except Exception as e:
            log_error(f"pour tick bubble failed: {e}")
        self._pour_job = self.root.after(80, self._pour_tick)

    def _pour_refresh_hold_bubble(self):
        """
        倒水进行中：把气泡文案换成实时水量，同时保持 Tom 显示"准备"帧。

        ★ 这里不能用 refresh_float —— 它会按状态重画头像（把 Tom 打回静止
          帧），把正在播的"低头"帧冲掉。所以只重画气泡部分。
        """
        c = self._float_canvas
        if c is None:
            return
        ml = self._pour_ml
        txt = f"倒水中 +{ml} ml" if ml > 0 else "按住不放，继续倒水…"
        # 按文案撑窗宽
        tw = self._bubble_text_width(txt, c)
        self._resize_float_win(
            max(FLOAT_W, tw + BUBBLE_PAD_X * 2 + BUBBLE_MARGIN * 2 + 2))
        # 只删气泡相关 item（识别方式：除头像 item 之外的全部），
        # 然后重画气泡；头像 item 留着不动，动画帧不会被冲掉。
        ai = getattr(self, "_float_av_item", None)
        for it in c.find_all():
            if it != ai:
                c.delete(it)
        pct = 0
        try:
            d = self.app.data
            total = max(1, d.get("total", 2000))
            pct = min(100, int(round((d.get("drunk", 0) + ml) * 100.0 / total)))
        except Exception:
            pass
        self._draw_bubble(c, txt, pct)
        # 确保头像在最上层（重画气泡后可能被盖）
        if ai is not None:
            try:
                c.tag_raise(ai)
            except Exception:
                pass

    def _pour_draw_pouring(self, ml):
        """
        画"正在倒水"这一态：大 Tom（帧1）+ 水位 + 底部读数。

        ★ 关键认知：**帧1 的素材里本来就有一只杯子**（Tom 低头看着它）。
          早先这里又用 Canvas 画了第二只杯子，结果画面里两只杯子一上一下，
          非常怪。正确做法是**不画杯子**，只把"水位"叠在素材杯子所在处。

        ★ 版面必须**显式分区**（踩过：Tom 直接按面板高撑、文字压在图上）。
          自上而下：POUR_HINT_H 提示行 / 中段（Tom）/ POUR_TEXT_H 读数区。
        """
        c = self._pour_canvas
        if c is None:
            return
        try:
            c.delete("all")
            W, H = POUR_STAGE_W, POUR_STAGE_H
            mid_top = POUR_HINT_H
            mid_bot = H - POUR_TEXT_H

            # 顶部提示
            c.create_text(W // 2, POUR_HINT_H // 2 + 6,
                          text="按住不放，给 Tom 倒水…",
                          fill="#57606A", font=("微软雅黑", 10))

            # 大 Tom（帧1：低头看杯），中段内垂直居中
            fr = self._pour_frames_load()
            tom_cy = (mid_top + mid_bot) // 2
            if fr and 1 in fr:
                c.create_image(W // 2, tom_cy, image=fr[1])

            # 水位：叠在**素材里那只杯子**的位置上（不另画杯子）。
            # 坐标是**实测**出来的 —— 对 drink_1.png（512×512，已经过
            # _drink_align.py 归一化对齐）逐行扫"杯内白色空腔 + 杯壁暗描边"：
            #     y≈384~388  杯内空腔上沿出现（上面那些白是 Tom 的白嘴，别被骗）
            #     y>=474     暗像素只剩 x≈293~384 => **杯身**（左壁≈294、右壁≈384）
            #     y≈508      杯底
            #   于是：杯身 x 中心 = 338/512 = 0.660 图片宽
            #         杯内空腔 y = 388/512 = 0.758 ~ 508/512 = 0.992 图片高
            #         杯内净宽 ≈ 99/512 = 0.193 图片宽
            # ★ 注意：这些比例**依赖 drink_1.png 的对齐结果**。若以后重跑
            #   _drink_align.py 改了缩放/锚点，必须回来重测这三个数！
            #
            # ★ 坐标换算是最容易错的一步（我连错两版）：
            #   create_image(x, y) 默认 anchor="center"，即 (x,y) 是**图片中心**；
            #   而上面的比例是相对**图片左上角**量的。
            #   所以必须先求出图片左上角：
            #       img_left = x_center - W/2
            #       img_top  = y_center - H/2
            #   再叠加"比例 × 图片尺寸"。直接把比例当绝对坐标用，
            #   水位就会跑到 Tom 脸上。
            lvl = max(0.0, min(1.0, ml / float(POUR_MAX_ML)))
            if fr and 1 in fr:
                fw, fh = fr[1].width(), fr[1].height()
                img_left = W // 2 - fw // 2
                img_top = tom_cy - fh // 2
                cup_x = img_left + int(fw * 0.660)
                cup_top = img_top + int(fh * 0.758)
                cup_bot = img_top + int(fh * 0.992)
                inner_w = int(fw * 0.193)            # 杯内净宽（两侧留杯壁）
                lh = int((cup_bot - cup_top) * lvl)
                if lh > 0:
                    c.create_rectangle(
                        cup_x - inner_w // 2, cup_bot - lh,
                        cup_x + inner_w // 2, cup_bot,
                        fill="#5CB8F0", outline="")

            # 底部读数
            c.create_text(W // 2, mid_bot + 22, text=f"已倒 {ml} ml",
                          fill="#1F2328", font=("微软雅黑", 15, "bold"))
            c.create_text(W // 2, mid_bot + 48,
                          text=f"上限 {POUR_MAX_ML} ml（1 秒 = "
                               f"{int(POUR_ML_PER_SEC)} ml）",
                          fill="#8B949E", font=("微软雅黑", 9))
        except Exception as e:
            log_error(f"pour draw failed: {e}")

    def _pour_finish(self):
        """
        松手：按按住时长结算水量并**静默入账**，然后在**悬浮窗原地**
        播「一饮而尽」8 帧动画，动画放完再统一提示达标
        （满足"倒水途中达标 -> 动画完再提示"）。

        ★ v2：动画走 `_inplace_play`（同尺寸、原位），不走舞台面板。
        """
        ml = self._pour_ml_now()
        self._pour_armed = False
        self._pour_t0 = None
        self._pour_ml = ml
        # 停掉"按住期间"的循环帧时钟，交给 _inplace_play 接管
        self._inplace_stop()

        reached = False
        if ml > 0:
            try:
                _, reached = self.app.add(ml, silent=True)
            except TypeError:
                # 兼容还没升级 add 的情况：直接调、不阻塞
                self.app.add(ml)
                reached = False
            except Exception as e:
                log_error(f"pour add failed: {e}")

        self._pour_deferred_hit = reached
        # 原地播动画；放完再收尾（补提示 + 把气泡还原成新进度）
        self._inplace_play(ml, on_done=self._pour_end)

    def _pour_play_drink(self, ml):
        """播「一饮而尽」逐帧动画（帧1→5），每帧按 POUR_FRAME_HOLD 停留"""
        fr = self._pour_frames_load()
        if not fr or not self._pour_canvas:
            self._pour_end()
            return
        seq = []
        for i in sorted(fr):
            seq.extend([i] * POUR_FRAME_HOLD.get(i, 2))

        def step(k):
            if self._pour_canvas is None:
                return
            if k >= len(seq):
                self._pour_end()
                return
            idx = seq[k]
            try:
                self._pour_canvas.delete("all")
                W, H = POUR_STAGE_W, POUR_STAGE_H
                # 动画帧也画在**中段**（避开底部文字带），与倒水态同一基准，
                # 这样从"倒水"切到"咕咚"时 Tom 不会跳。
                mid_top = POUR_HINT_H
                mid_bot = H - POUR_TEXT_H
                self._pour_canvas.create_image(
                    W // 2, (mid_top + mid_bot) // 2, image=fr[idx])
                if k < len(seq) - 1:
                    self._pour_canvas.create_text(
                        W // 2, mid_bot + 24, text=f"+{ml} ml",
                        fill="#1F6FEB", font=("微软雅黑", 16, "bold"))
            except Exception:
                pass
            self._pour_job = self.root.after(
                POUR_FRAME_MS, lambda: step(k + 1))

        step(0)

    def _pour_end(self):
        """动画结束：收起舞台、补提示、刷新悬浮窗"""
        hit = self._pour_deferred_hit
        self._pour_deferred_hit = False
        self._close_pour_stage()
        # ★ v2：收尾时把 Tail 帧（满足）切回"当前进度对应的表情"，
        #   并还原气泡（带新进度）—— 用户拍板"回到当前进度对应的表情"。
        self._inplace_playing = False
        try:
            self.refresh_float(force=True)
        except Exception:
            pass
        if hit:
            try:
                d = self.app.data
                self.app.notify("今日目标达成！",
                                f"共喝了 {d['drunk']} ml，很棒")
            except Exception as e:
                log_error(f"pour notify failed: {e}")

    # ---- 悬停水壶光标（藏系统光标 + 贴图窗跟随）----
    def _kettle_load(self):
        """加载水壶贴图（没有专门素材时用 PIL 画一个简笔水壶）"""
        if self._kettle_photo is not None:
            return self._kettle_photo
        try:
            p = TOM_PKG_DIR / "kettle.png"
            px = int(round(KETTLE_PX * _screen_scale()))
            if p.exists():
                im = Image.open(p).convert("RGBA")
            else:
                im = _draw_kettle_pil(px * 2)
            self._kettle_photo = self.tk.PhotoImage(
                data=tom_photo_bytes(im, px), master=self.root)
        except Exception as e:
            log_error(f"kettle load failed: {e}")
            self._kettle_photo = None
        return self._kettle_photo

    def _on_float_enter(self, _ev=None):
        """鼠标进悬浮窗：藏掉系统光标，用贴图小窗当水壶"""
        if self._kettle_inside:
            return
        self._kettle_inside = True
        photo = self._kettle_load()
        if photo is None or self._float_win is None:
            return
        try:
            w = self.tk.Toplevel(self.root)
            w.overrideredirect(True)
            w.attributes("-topmost", True)
            w.configure(bg=self.TRANSPARENT_KEY)
            c = self.tk.Canvas(w, bg=self.TRANSPARENT_KEY,
                               width=photo.width(), height=photo.height(),
                               highlightthickness=0, bd=0)
            c.create_image(0, 0, image=photo, anchor="nw")
            c.pack()
            # ★ 关键：让贴图窗**穿透鼠标事件**，否则它会挡住 <Leave>，
            #   光标离开悬浮窗后小窗还赖着不走、真光标也被它遮住。
            WS_EX_TRANSPARENT = 0x00000020
            WS_EX_TOOLWINDOW = 0x00000080
            WS_EX_NOACTIVATE = 0x08000000
            hwnd = ctypes.windll.user32.GetParent(w.winfo_id()) or w.winfo_id()
            GWL_EXSTYLE = -20
            cur = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            ctypes.windll.user32.SetWindowLongW(
                hwnd, GWL_EXSTYLE,
                cur | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE)
            w.attributes("-transparentcolor", self.TRANSPARENT_KEY)
            self._no_activate(w, topmost=True)
            w.update()
            self._kettle_win = w
            # 藏系统光标：tkinter 支持 cursor="none"，但只在本地窗口生效；
            # 离开时会恢复，所以这一招是安全的。
            try:
                self._float_canvas.configure(cursor="none")
            except Exception:
                pass
            self._kettle_follow()
            log_error("水壶光标已启用")
        except Exception as e:
            log_error(f"kettle show failed: {e}")
            self._kettle_win = None

    def _kettle_follow(self):
        """让水壶小窗跟着鼠标跑（after 轮询 GetCursorPos，约 16ms 一次）"""
        w = self._kettle_win
        if w is None or not self._kettle_inside:
            return
        try:
            u32 = ctypes.windll.user32
            pt = wintypes.POINT()
            u32.GetCursorPos(ctypes.byref(pt))
            pw = self._kettle_photo.width() if self._kettle_photo else 36
            ph = self._kettle_photo.height() if self._kettle_photo else 36
            w.geometry(f"+{pt.x - pw // 2}+{pt.y - ph + 6}")
        except Exception:
            pass
        self._kettle_job = self.root.after(16, self._kettle_follow)

    def _on_float_leave(self, _ev=None):
        """鼠标离开悬浮窗：销毁水壶窗、恢复系统光标"""
        self._kettle_inside = False
        job = self._kettle_job
        self._kettle_job = None
        if job is not None:
            try:
                self.root.after_cancel(job)
            except Exception:
                pass
        w = self._kettle_win
        self._kettle_win = None
        if w is not None:
            try:
                w.destroy()
            except Exception:
                pass
        try:
            if self._float_canvas is not None:
                self._float_canvas.configure(cursor="")
        except Exception:
            pass

    # ---------- 生命周期 ----------
    # ---------- 今日曲线窗口 ----------
    def _show_chart(self):
        """在主线程里打开/前置今日曲线窗口"""
        win = getattr(self, "_chart_win", None)
        if win is not None:
            try:
                win.deiconify()
                win.lift()
                win.focus_force()
                return
            except Exception:
                self._chart_win = None
        self._build_chart_window()

    def _build_chart_window(self):
        tk = self.tk
        d = self.app.data

        win = tk.Toplevel()
        win.title("今日喝水曲线")
        win.configure(bg=CHART_BG)
        win.attributes("-topmost", True)
        # 注意：不要用 resizable(False, False) —— 它会让 tkinter 按子控件的
        # "请求尺寸"锁死窗口，而 Canvas 的请求尺寸不参与传播，结果窗口会
        # 被撑大并留出一大片空白。改用固定尺寸 + 布局完成后再锁死。
        win.geometry(f"{CHART_W + 36}x{CHART_H + 168}")
        win.resizable(False, False)
        self._chart_win = win

        # 右上角关闭时清引用，避免下次拿到已销毁的窗口
        def _on_close():
            self._chart_win = None
            try:
                win.destroy()
            except Exception:
                pass

        win.protocol("WM_DELETE_WINDOW", _on_close)

        # ---- 顶部：概览 ----
        head = tk.Frame(win, bg=CHART_BG)
        head.pack(fill="x", padx=18, pady=(14, 6))

        # Tom 大头像（48px）：打开窗口那一刻的状态
        # （阶段 / 午休睡觉 / 暂停灰化）。窗口内点「＋记录」会整窗重建，
        # 头像随之刷新；素材没加载成功就不显示，不影响其他内容。
        try:
            self._chart_av = None
            av_key = self._avatar_key()
            av_img = self._avatar_pil(av_key or "")
            if av_img is not None:
                self._chart_av = self.tk.PhotoImage(
                    data=tom_photo_bytes(av_img, 48))
                tk.Label(head, image=self._chart_av, bg=CHART_BG).pack(
                    side="left", padx=(0, 12))
        except Exception as e:
            log_error(f"chart avatar failed: {e}")

        drunk = d.get("drunk", 0)
        total = d.get("total", TOTAL_WATER_ML)
        pct = min(100, int(drunk / total * 100)) if total else 0

        tk.Label(head, text=f"{drunk}", bg=CHART_BG, fg=CHART_FG,
                 font=("微软雅黑", 26, "bold")).pack(side="left")
        tk.Label(head, text=f" / {total} ml", bg=CHART_BG, fg=CHART_MUTED,
                 font=("微软雅黑", 11)).pack(side="left", pady=(12, 0))

        tk.Label(head, text=f"{pct}%", bg=CHART_BG,
                 fg=CHART_OK if pct >= 100 else CHART_ACCENT,
                 font=("微软雅黑", 18, "bold")).pack(side="right", pady=(4, 0))

        # ---- 图例 / 状态 ----
        ls, le = lunch_window()
        now = dt.datetime.now()
        ws, we = work_window(now)
        eff_elapsed = effective_elapsed_min(now, ws)
        eff_total = effective_total_min(now)
        expected = min(total, eff_elapsed / eff_total * total) if total else 0
        dev = drunk - expected

        if dev >= 30:
            tank, tcolor = f"超前 {dev:.0f} ml", CHART_OK
        elif dev <= -30:
            tank, tcolor = f"落后 {abs(dev):.0f} ml", CHART_WARN
        else:
            tank, tcolor = "进度正常", CHART_MUTED

        sub = tk.Frame(win, bg=CHART_BG)
        sub.pack(fill="x", padx=18)
        tk.Label(sub, text=f"此刻该喝 {expected:.0f} ml · {tank}",
                 bg=CHART_BG, fg=tcolor,
                 font=("微软雅黑", 9)).pack(side="left")
        tk.Label(sub, text=f"{len(d.get('logs') or [])} 笔记录",
                 bg=CHART_BG, fg=CHART_MUTED,
                 font=("微软雅黑", 9)).pack(side="right")

        # ---- 画布 ----
        # 显式指定 width/height 并禁用尺寸传播，避免被 pack 拉伸；
        # 否则 winfo_width() 会一直是 1，绘图坐标全错。
        self._chart_canvas = tk.Canvas(
            win, width=CHART_W, height=CHART_H,
            bg=CHART_BG, highlightthickness=0)
        self._chart_canvas.pack(padx=10, pady=(8, 4))
        self._chart_canvas.pack_propagate(False)

        # 悬停提示的浮层文字
        self._chart_tip = None
        self._chart_canvas.bind("<Motion>", self._chart_hover)
        self._chart_canvas.bind("<Leave>",
                                lambda e: self._chart_canvas.delete("tip"))

        # ---- 底部按钮 ----
        bar = tk.Frame(win, bg=CHART_BG)
        bar.pack(fill="x", padx=18, pady=(2, 14))

        def _mk(text, cmd):
            b = tk.Label(bar, text=text, bg=CHART_CARD, fg=CHART_FG,
                         font=("微软雅黑", 9), padx=14, pady=6, cursor="hand2")
            b.pack(side="left", padx=(0, 8))
            b.bind("<Button-1>", lambda e: cmd())
            b.bind("<Enter>", lambda e: b.configure(bg=CHART_CARD_HI))
            b.bind("<Leave>", lambda e: b.configure(bg=CHART_CARD))
            return b

        _mk("＋100 ml", lambda: self._chart_add(100))
        _mk("＋200 ml", lambda: self._chart_add(200))
        _mk("刷新", self._chart_redraw)
        _mk("关闭", _on_close)

        # 居中显示
        win.update_idletasks()
        sw = win.winfo_screenwidth()
        sh = win.winfo_screenheight()
        w = win.winfo_width()
        h = win.winfo_height()
        win.geometry(f"+{(sw - w) // 2}+{max(40, (sh - h) // 3)}")

        self._chart_redraw()

    def _chart_add(self, amount):
        self.app.add(amount)
        self._chart_redraw(rebuild_header=True)

    def _chart_redraw(self, rebuild_header=False):
        """重绘曲线。数据变了就整窗重建头部，简单可靠。"""
        cv = getattr(self, "_chart_canvas", None)
        if cv is None:
            return
        try:
            if rebuild_header:
                # 数值变了：最省事的做法是关掉重建，保证头部/图例同步
                win = self._chart_win
                self._chart_win = None
                try:
                    win.destroy()
                except Exception:
                    pass
                self._build_chart_window()
                return

            d = self.app.data
            cv.delete("all")
            self._draw_chart(cv, d)
        except Exception as e:
            log_error(f"chart redraw failed: {e}")

    # ---------- 曲线绘制 ----------
    def _chart_axes(self):
        """返回绘图区矩形 (x0, y0, x1, y1)"""
        return (CHART_PAD_L, CHART_PAD_T,
                CHART_W - CHART_PAD_R, CHART_H - CHART_PAD_B)

    def _time_to_x(self, mins, x0, x1, t0, t1):
        if t1 <= t0:
            return x0
        return x0 + (mins - t0) / (t1 - t0) * (x1 - x0)

    def _val_to_y(self, val, y0, y1, vmax):
        if vmax <= 0:
            return y1
        return y1 - (val / vmax) * (y1 - y0)

    def _draw_chart(self, cv, d):
        """在画布上画：午休底纹 + 网格 + 目标线 + 基准线 + 累计曲线 + 数据点"""
        x0, y0, x1, y1 = self._chart_axes()
        logd = d.get("logs") or []
        total = d.get("total", TOTAL_WATER_ML)

        now = dt.datetime.now()
        ws, we = work_window(now)
        t0 = ws.hour * 60 + ws.minute
        t1 = we.hour * 60 + we.minute

        # 纵轴上限：目标值和实际值取大，留一点头部空间
        vmax = max(total, d.get("drunk", 0)) * 1.08

        # ---- 午休区间底纹（必须最先画，否则会盖住曲线）----
        ls, le = lunch_window()
        lx0 = self._time_to_x(ls.hour * 60 + ls.minute, x0, x1, t0, t1)
        lx1 = self._time_to_x(le.hour * 60 + le.minute, x0, x1, t0, t1)
        if lx1 > lx0:
            cv.create_rectangle(lx0, y0, lx1, y1,
                                fill="#161B22", outline="")
            cv.create_text((lx0 + lx1) / 2, y0 + 10, text="午休",
                           fill=CHART_MUTED, font=("微软雅黑", 8))

        # ---- 横向网格 + 刻度（每 3 小时一条）----
        step = 180
        t = ((t0 + step - 1) // step) * step
        while t <= t1:
            x = self._time_to_x(t, x0, x1, t0, t1)
            cv.create_line(x, y0, x, y1, fill=CHART_GRID)
            cv.create_text(x, y1 + 14, text=f"{t // 60}:{t % 60:02d}",
                           fill=CHART_MUTED, font=("微软雅黑", 8))
            t += step

        # ---- 纵向网格 + 刻度（0 / 一半 / 目标）----
        for frac in (0.0, 0.5, 1.0):
            v = total * frac
            y = self._val_to_y(v, y0, y1, vmax)
            cv.create_line(x0, y, x1, y, fill=CHART_GRID)
            cv.create_text(x0 - 8, y, text=f"{int(v)}", anchor="e",
                           fill=CHART_MUTED, font=("微软雅黑", 8))

        # ---- 目标线（虚线）----
        y_goal = self._val_to_y(total, y0, y1, vmax)
        cv.create_line(x0, y_goal, x1, y_goal, fill=CHART_OK,
                       dash=(5, 3), width=1)

        # ---- 进度基准线：按有效工时（扣午休）线性推算该喝多少 ----
        eff_total = effective_total_min(now)
        ls, le = lunch_window()
        pts_base = []
        for mm in range(int(t0), int(t1) + 1, 10):
            hh, mi = divmod(mm, 60)
            tp = now.replace(hour=hh, minute=mi, second=0, microsecond=0)
            el = effective_elapsed_min(tp, ws)
            pts_base.append((mm, min(total, el / eff_total * total)))
        # 午休段不画基准线（用两段断开表达）
        seg, segs = [], []
        for mm, v in pts_base:
            if ls.hour * 60 + ls.minute <= mm < le.hour * 60 + le.minute:
                if seg:
                    segs.append(seg)
                    seg = []
            else:
                seg.append((mm, v))
        if seg:
            segs.append(seg)

        for s in segs:
            if len(s) < 2:
                continue
            flat = []
            for mm, v in s:
                flat += [self._time_to_x(mm, x0, x1, t0, t1),
                         self._val_to_y(v, y0, y1, vmax)]
            cv.create_line(*flat, fill=CHART_MUTED, dash=(2, 3), width=1)

        # ---- 累计曲线：从 0 开始，按每笔记录累加 ----
        pts = [(t0, 0)]
        acc = 0
        for lg in logd:
            try:
                hh, mi = lg["time"].split(":")
                mm = int(hh) * 60 + int(mi)
            except Exception:
                continue
            acc += int(lg.get("amount", 0))
            pts.append((mm, acc))

        # 曲线延伸到「现在」
        now_min = now.hour * 60 + now.minute
        if pts and now_min >= pts[-1][0]:
            pts.append((min(now_min, t1), acc))
        # 最后一个点也超出右边界的，夹住
        pts = [(min(mm, t1), v) for mm, v in pts]

        flat = []
        for mm, v in pts:
            flat += [self._time_to_x(mm, x0, x1, t0, t1),
                     self._val_to_y(v, y0, y1, vmax)]
        if len(flat) >= 4:
            # 填充：先铺一条闭合折线
            area = flat + [flat[-2], y1, flat[0], y1]
            cv.create_polygon(*area, fill=CHART_FILL, outline="")
            cv.create_line(*flat, fill=CHART_ACCENT, width=2.5,
                           capstyle="round", joinstyle="round")

        # ---- 数据点（每笔一个圆点）----
        acc = 0
        self._chart_points = []
        for lg in logd:
            try:
                hh, mi = lg["time"].split(":")
                mm = int(hh) * 60 + int(mi)
            except Exception:
                continue
            amt = int(lg.get("amount", 0))
            acc += amt
            px = self._time_to_x(min(mm, t1), x0, x1, t0, t1)
            py = self._val_to_y(acc, y0, y1, vmax)
            r = 4 if amt < 100 else 5
            cv.create_oval(px - r, py - r, px + r, py + r,
                           fill=CHART_BG, outline=CHART_ACCENT, width=2)
            self._chart_points.append((px, py, lg["time"], amt, acc))

    def _chart_hover(self, event):
        """鼠标靠近数据点时显示「时间 + 水量」提示"""
        cv = getattr(self, "_chart_canvas", None)
        pts = getattr(self, "_chart_points", None)
        if cv is None or not pts:
            return
        best = None
        bd = 18 * 18
        for px, py, tm, amt, acc in pts:
            dist = (px - event.x) ** 2 + (py - event.y) ** 2
            if dist < bd:
                bd = dist
                best = (px, py, tm, amt, acc)
        cv.delete("tip")
        if not best:
            return
        px, py, tm, amt, acc = best
        text = f"{tm}  +{amt} ml  (累计 {acc})"
        tx, ty = px, py - 26
        tid = cv.create_text(tx, ty, text=text, fill=CHART_FG,
                             font=("微软雅黑", 8), anchor="s")
        bx0, by0, bx1, by1 = cv.bbox(tid)
        box = cv.create_rectangle(bx0 - 6, by0 - 3, bx1 + 6, by1 + 3,
                                 fill=CHART_CARD, outline=CHART_CARD_HI)
        cv.tag_lower(box, tid)
        cv.addtag_withtag("tip", box)
        cv.addtag_withtag("tip", tid)

    def mainloop(self):
        # ★ 事件泵必须是常驻的 tk_root（永不销毁），不能是 self.root：
        #   显示窗口是 Toplevel，任务栏重建时会被连坐销毁——若 mainloop
        #   绑在它上面，重建瞬间事件泵就跟着死了。
        # mainloop 退出有三种情况：正常退出（_stop）、软退出（map 自愈
        # 失败后 quit()，等 main() 调 hard_revive 换新）、异常（包装掉）。
        try:
            self.tk_root.mainloop()
        except Exception as e:
            log_error(f"mainloop 退出: {e}")

    def hard_revive(self):
        """
        Tk 子系统硬重启：解释器、消息泵、全部窗口整个换新。

        触发条件：重建后窗口掉进 withdrawn 死锁且 _remap_check 20 轮
        （约 8 秒）拉不回来。此时唯一的可靠出路是把 Tk 从头再来——
        实测首次启动路径从未失手，那就每次都走「首次启动」。

        调用时机：必须在 mainloop 退出之后（main() 的泵循环里调），
        不能在 Tk 回调栈里调——那样会带着正在展开的 mainloop C 帧
        去销毁解释器，行为未定义。
        """
        for w in (getattr(self, "hot", None), getattr(self, "root", None)):
            try:
                if w is not None:
                    w.destroy()
            except Exception:
                pass
        self.hot = None
        self.root = None
        try:
            self.tk_root.destroy()
        except Exception:
            pass
        import tkinter as tk
        self.tk_root = tk.Tk()
        self.tk_root.title("喝水提醒内核")
        self.tk_root.withdraw()
        # 复位状态：与 _rebuild 同一套
        self._child_mode = False
        self._tray_hwnd = 0
        self._last_text = None
        self._last_pos = None
        self._last_geom = None
        self._size = (140, 28)
        self._watch_pending = False
        self._tick_pending = False
        self._top_pending = False
        self._hook_drag = None
        self._menu_open = False
        self._panel_open = False
        self._geom_bad_strikes = 0
        self._attach_retries = 0
        self._avatars = None
        self._avatar_px = 0
        if self._dump_on:
            self._dump_until = dt.datetime.now().timestamp() + 40
            self._dump_seq = 0
        self._build_windows()
        self.refresh()
        self._repaint("hard-revive")
        self.root.after(120, lambda: self._repaint("hard-early"))
        self.root.after(1500, lambda: self._repaint("hard-late"))
        self.root.after(30, self._watch_loop)
        self.root.after(1000, self._tick)
        self.root.after(20000, self._redraw_loop)
        # 恢复上次开启的悬浮窗（位置也在配置里）
        if self._float_enabled:
            self.root.after(300, self._build_float_window)
        self.root.after(500, lambda: self._remap_check(0))
        self._decide_input_backend()
        if not self._child_mode:
            self.root.after(TOP_KEEP_MS, self._keep_top)
        log_error("Tk 子系统硬重启完成")

    def destroy(self):
        try:
            if self.watcher is not None:
                self.watcher.stop()
        except Exception:
            pass
        try:
            if self.root is not None:
                self._cancel_afters()
        except Exception:
            pass
        for w in (getattr(self, "hot", None), getattr(self, "root", None)):
            try:
                if w is not None:
                    w.destroy()
            except Exception:
                pass
        # 销毁常驻宿主：mainloop 是跑在 tk_root 上的，不销毁它进程退不出
        try:
            self.tk_root.destroy()
        except Exception:
            pass


# ============ 托盘应用 ============
class TrayApp:
    def __init__(self, silent=False):
        self.data = load_data()
        self.silent = silent
        self.icon = None
        self._stop = threading.Event()
        self.display = None             # 任务栏显示窗口（主线程持有）
        self.display_wanted = True      # 是否显示在任务栏上

    # ---------- 菜单 ----------
    def build_menu(self):
        I, M = pystray.MenuItem, pystray.Menu

        def progress_label(item):
            d = self.data
            pct = min(100, int(d["drunk"] / d["total"] * 100))
            return f"今日  {d['drunk']} / {d['total']} ml   ({pct}%)"

        def next_label(item):
            d = self.data
            if d.get("paused"):
                return "提醒已暂停"
            if d["drunk"] >= d["total"]:
                return "今日目标已达成"
            nr = d.get("next_remind")
            if not nr:
                return "正在排程…"
            try:
                ntd = dt.datetime.fromisoformat(nr)
                delta = (ntd - dt.datetime.now()).total_seconds()
            except Exception:
                return "正在排程…"
            if is_lunch(dt.datetime.now()) and ntd >= lunch_window()[1]:
                return f"午休中  {LUNCH_END[0]}:{LUNCH_END[1]:02d} 后恢复"
            if delta <= 0:
                return "现在就该喝了"
            mins = int(delta // 60)
            if mins >= 60:
                return f"下次提醒  {mins // 60} 时 {mins % 60} 分后"
            return f"下次提醒  {mins} 分钟后"

        def undo_label(item):
            logs = self.data.get("logs") or []
            if not logs:
                return "撤销上次（暂无记录）"
            last = logs[-1]
            return f"撤销上次（+{last['amount']} ml {last['time']}）"

        def pause_label(item):
            return "继续提醒" if self.data.get("paused") else "暂停提醒"

        return M(
            I(progress_label, None, enabled=False),
            I(next_label, None, enabled=False),
            M.SEPARATOR,
            # 注意：pystray 调用 action 时会传 (icon, item) 两个参数，
            # 所以这里必须用带默认值的 lambda，不能用 lambda: ...
            # 小口档：随手喝几口，最常见的场景
            *[I(lbl, (lambda a: lambda icon=None, item=None: self.add(a))(amt))
              for lbl, amt in QUICK_SIPS],
            M.SEPARATOR,
            # 整杯档
            *[I(f"喝 {amt} ml", (lambda a: lambda icon=None, item=None: self.add(a))(amt))
              for amt in QUICK_CUPS],
            I("自定义水量…", self.ask_amount),
            I(undo_label, self.undo_last_menu),
            M.SEPARATOR,
            I("查看今日记录（曲线）", self.show_chart, default=True),

            I("托盘图标找不到？", self.show_tray_help),
            M.SEPARATOR,
            I(pause_label, self.toggle_pause,
              checked=lambda item: self.data.get("paused", False)),
            I("在任务栏显示进度", self.toggle_display,
              checked=lambda item: self.display_wanted),
            I("桌面悬浮窗（Tom）", self.toggle_float,
              checked=lambda item: bool(getattr(
                  getattr(self, "display", None), "_float_enabled", False))),
            I("开机自动启动", self.toggle_autostart,
              checked=lambda item: is_autostart_enabled()),
            I("重置今日数据", self.reset_today),
            M.SEPARATOR,
            I("退出", self.quit),
        )

    # ---------- 记录 ----------
    def add(self, amount, silent=False):
        """
        记录一次喝水，返回 (累计已喝量, 本次是否刚好达成目标)。

        silent=True：**不弹系统通知**，只改数据 + 记日志 + 重排提醒。
        倒水流程用它 —— 达标通知要等"一饮而尽"动画播完再统一弹，
        否则通知会盖在动画上（用户明确要求"动画放完再提示"）。
        """
        d = self.data
        try:
            amount = int(amount)
        except Exception:
            return d.get("drunk", 0), False
        if amount <= 0:
            return d.get("drunk", 0), False

        before = d.get("drunk", 0)
        d["drunk"] = before + amount
        d.setdefault("logs", []).append({
            "time": dt.datetime.now().strftime("%H:%M"),
            "amount": amount,
        })
        d["next_remind"] = None          # 按最新进度重排下一次提醒
        save_data(d)
        self.refresh_icon()
        # 只在「刚好达成」那一刻提示一次，避免重复打扰
        reached = before < d["total"] <= d["drunk"]
        if reached and not silent:
            self.notify("今日目标达成！", f"共喝了 {d['drunk']} ml，很棒")
        return d["drunk"], reached

    def undo_last(self):
        """撤销最近一次记录，返回被撤销的那条（没有则返回 None）"""
        d = self.data
        logs = d.get("logs") or []
        if not logs:
            return None
        last = logs.pop()
        d["drunk"] = max(0, d.get("drunk", 0) - int(last.get("amount", 0)))
        d["next_remind"] = None
        save_data(d)
        self.refresh_icon()
        return last

    def undo_last_menu(self, icon=None, item=None):
        """托盘菜单里的「撤销上次」入口"""
        last = self.undo_last()
        if last:
            self.notify("已撤销",
                        f"减去 {last['amount']} ml（{last['time']} 的记录）")

    def refresh_icon(self):
        if not self.icon:
            return
        d = self.data
        pct = min(100, int(d["drunk"] / d["total"] * 100))
        try:
            self.icon.icon = draw_tray_icon(pct)
            self.icon.title = f"{d['drunk']}/{d['total']} ml ({pct}%)"
        except Exception as e:
            log_error(f"refresh_icon failed: {e}")

    # ---------- 通知 ----------
    def notify(self, title, message):
        try:
            self.icon.notify(message, title)
        except Exception as e:
            log_error(f"notify failed: {e}")
        try:
            import winsound
            winsound.MessageBeep(winsound.MB_ICONASTERISK)
        except Exception:
            pass

    def show_tray_help(self, icon=None, item=None):
        """随时可查：怎么把图标固定到任务栏可见区"""
        _popup(WELCOME_TEXT, "如何把图标固定到任务栏")

    def ask_amount(self, icon=None, item=None):
        """托盘菜单里的「自定义水量…」入口，转交给任务栏显示窗口处理"""
        disp = getattr(self, "display", None)
        if disp is not None:
            try:
                disp._defer(disp._ask_amount)
                return
            except Exception as e:
                log_error(f"ask_amount forward failed: {e}")
        # 没有任务栏窗口（降级模式）时用原生输入框兜底
        self._ask_amount_fallback()

    def _ask_amount_fallback(self):
        """无任务栏窗口时的自定义水量输入（用 tkinter 简单弹窗）"""
        def _work():
            try:
                import tkinter as tk
                r = tk.Tk()
                r.withdraw()
                r.attributes("-topmost", True)
                var = tk.StringVar(value="200")
                box = tk.Toplevel(r)
                box.title("记录喝水量")
                box.configure(bg="#161B22")
                box.attributes("-topmost", True)
                tk.Label(box, text="喝水量（ml）", bg="#161B22", fg="#E6EDF3",
                         font=("微软雅黑", 10)).pack(padx=20, pady=(16, 6))
                e = tk.Entry(box, textvariable=var, justify="center",
                             font=("微软雅黑", 14, "bold"), width=10)
                e.pack(padx=20)
                e.focus_force()
                e.select_range(0, "end")

                def _ok(ev=None):
                    try:
                        amt = int(float(var.get()))
                    except Exception:
                        amt = 0
                    box.destroy()
                    r.destroy()
                    if amt > 0:
                        self.add(amt)

                def _cancel(ev=None):
                    box.destroy()
                    r.destroy()

                e.bind("<Return>", _ok)
                box.bind("<Escape>", _cancel)
                tk.Button(box, text="确定", command=_ok,
                          font=("微软雅黑", 10)).pack(padx=20, pady=(10, 16))
                box.update_idletasks()
                sw, sh = box.winfo_screenwidth(), box.winfo_screenheight()
                box.geometry(
                    f"+{(sw - box.winfo_width()) // 2}+{(sh - box.winfo_height()) // 2}")
                r.mainloop()
            except Exception as e:
                log_error(f"ask_amount fallback failed: {e}")

        threading.Thread(target=_work, daemon=True).start()

    # ---------- 今日曲线 ----------
    def show_chart(self, icon=None, item=None):
        """
        弹出一个独立的折线图窗口，直观展示今天的累计喝水进度。

        注意：托盘菜单回调跑在子线程，而 tkinter 只能在主线程操作，
        所以这里必须通过任务栏窗口的 `_defer`（内部是 root.after）把
        真正的建窗动作交给主线程执行。
        """
        disp = getattr(self, "display", None)
        if disp is None:
            # 降级模式：没有 tkinter 主循环，退回原生文本对话框
            self.show_log()
            return
        try:
            disp._defer(disp._show_chart)
        except Exception as e:
            log_error(f"show_chart forward failed: {e}")
            self.show_log()

    def show_log(self, icon=None, item=None):
        """用 Windows 原生对话框显示今日记录（零额外依赖、极轻量）"""
        d = self.data
        lines = [f"日期：{d['date']}",
                 f"目标：{d['total']} ml",
                 f"已喝：{d['drunk']} ml",
                 "-" * 30]
        logs = d.get("logs", [])
        if not logs:
            lines.append("今日还没有记录，记得喝水哦")
        else:
            for i, lg in enumerate(logs, 1):
                lines.append(f"{i:>3}.  {lg['time']}    +{lg['amount']} ml")

        def _show():
            ctypes.windll.user32.MessageBoxW(
                None, "\n".join(lines), "今日喝水记录", 0x40
            )

        threading.Thread(target=_show, daemon=True).start()

    # ---------- 操作 ----------
    def toggle_pause(self, icon=None, item=None):
        d = self.data
        d["paused"] = not d.get("paused", False)
        if not d["paused"]:
            d["next_remind"] = None
        save_data(d)

    def toggle_display(self, icon=None, item=None):
        """切换任务栏上的进度显示（主线程心跳里实际生效）"""
        self.display_wanted = not self.display_wanted

    def toggle_float(self, icon=None, item=None):
        """
        切换桌面悬浮窗（Tom）。

        托盘菜单回调跑在 pystray 的子线程，而 tkinter 只能在主线程操作，
        所以要转交给主线程执行。
        """
        disp = getattr(self, "display", None)
        if disp is None:
            return
        try:
            disp._defer(disp._toggle_float)
        except Exception as e:
            log_error(f"toggle float failed: {e}")

    def toggle_autostart(self, icon=None, item=None):
        target = not is_autostart_enabled()
        ok, msg = set_autostart(target)
        if ok:
            # 记录用户的选择，避免被「首次运行自动开启」逻辑覆盖
            try:
                if target:
                    if AUTOSTART_OPT_OUT.exists():
                        AUTOSTART_OPT_OUT.unlink()
                else:
                    AUTOSTART_OPT_OUT.parent.mkdir(parents=True, exist_ok=True)
                    AUTOSTART_OPT_OUT.write_text("user disabled\n", encoding="utf-8")
            except Exception as e:
                log_error(f"opt_out write failed: {e}")
            self.notify("已开启开机自启" if target else "已关闭开机自启",
                        "下次开机将自动运行" if target else "")
        else:
            self.notify("设置失败", msg)

    def reset_today(self, icon=None, item=None):
        d = self.data
        d["drunk"] = 0
        d["logs"] = []
        d["next_remind"] = None
        save_data(d)
        self.refresh_icon()

    def quit(self, icon=None, item=None):
        self._stop.set()
        try:
            if self.icon:
                self.icon.visible = False
                self.icon.stop()
        except Exception:
            pass

    # ---------- 提醒检查 ----------
    def check(self):
        now = dt.datetime.now()

        # 跨天自动重置
        if self.data.get("date") != today_str():
            self.data = load_data()
            self.refresh_icon()

        d = self.data
        ws, we = work_window(now)

        # 工作时间外不提醒
        if now < ws or now >= we:
            if d.get("next_remind"):
                d["next_remind"] = None
                save_data(d)
            return

        # 午休时段整段静默：把待办时间改到午休结束，返回后到点自然触发
        if is_lunch(now):
            ls, le = lunch_window(now)
            nt_raw = d.get("next_remind")
            if not nt_raw or dt.datetime.fromisoformat(nt_raw) < le:
                d["next_remind"] = le.isoformat()
                save_data(d)
            return

        if d.get("paused") or d["drunk"] >= d["total"]:
            return

        if not d.get("next_remind"):
            schedule_next(d, now)
            return

        try:
            nt = dt.datetime.fromisoformat(d["next_remind"])
        except Exception:
            d["next_remind"] = None
            save_data(d)
            return

        if now >= nt:
            self.remind()

    def remind(self):
        d = self.data
        remain = d["total"] - d["drunk"]
        self.notify(
            "该喝水啦",
            f"已喝 {d['drunk']} ml，还差 {remain} ml\n右键托盘图标可快速记录"
        )
        d["next_remind"] = None
        save_data(d)

    def tick_loop(self):
        elapsed = 0
        while not self._stop.is_set():
            try:
                self.check()
            except Exception as e:
                log_error(f"tick failed: {e}")

            # 空闲时把不活跃内存页交还系统，维持低占用
            elapsed += TICK_SECONDS
            if elapsed >= TRIM_EVERY_SECONDS:
                elapsed = 0
                trim_memory()

            for _ in range(TICK_SECONDS):
                if self._stop.is_set():
                    return
                time.sleep(1)

    # ---------- 启动 ----------
    def _on_setup(self, icon):
        icon.visible = True
        threading.Thread(target=self.tick_loop, daemon=True).start()
        if not self.silent:
            time.sleep(0.8)
            self.notify("喝水提醒已启动",
                        "已常驻右下角托盘，9:00 开始提醒")
            time.sleep(1.0)
            show_welcome_tip()      # 首次运行引导（非阻塞，只弹一次）
            time.sleep(1.5)
        # 启动稳定后立即修剪一次内存
        trim_memory()

    def run(self):
        # 注意：pystray 的 menu 参数只接受 Menu 对象（不接受 callable）。
        # 但 MenuItem.text 支持 callable，每次展开菜单时都会重新求值，
        # 所以「进度 / 倒计时」这类动态文字仍然是实时的，无需手动 update_menu。
        self.icon = pystray.Icon(
            "water_reminder",
            draw_tray_icon(0),
            "喝水提醒",
            menu=self.build_menu(),
        )
        self.icon.run(setup=self._on_setup)


# ============ 零鼠标自检（仅自动化验证用）============
def _dump_float(display, out_path):
    """抓悬浮窗当前内容（复用 _dump_selfshot）。用于验证原地动画各帧。"""
    return _dump_selfshot(display, out_path)


def _dump_selfshot(display, out_path):
    """用 PrintWindow(hwnd, dc, 2) 直读悬浮窗内容存 PNG；顺带写一份文字诊断。
    全程不碰鼠标、不抢焦点。"""
    import ctypes.wintypes as wt
    u = ctypes.windll.user32
    g = ctypes.windll.gdi32

    fw = getattr(display, "_float_win", None)
    if fw is None:
        raise RuntimeError("悬浮窗未创建（_float_win is None）")

    fw.update_idletasks()
    fw.update()
    hwnd = int(fw.winfo_id())
    # Tk 顶层窗口的 winfo_id 是内层 HWND，往上找到真正的顶层窗口
    top = u.GetAncestor(hwnd, 2)  # GA_ROOT
    if top:
        hwnd = top

    r = wt.RECT()
    u.GetWindowRect(hwnd, ctypes.byref(r))
    w, h = r.right - r.left, r.bottom - r.top
    if w <= 0 or h <= 0:
        raise RuntimeError(f"窗口尺寸异常 {w}x{h}")

    hdc = u.GetDC(hwnd)
    mdc = g.CreateCompatibleDC(hdc)
    bmp = g.CreateCompatibleBitmap(hdc, w, h)
    g.SelectObject(mdc, bmp)
    ok = u.PrintWindow(hwnd, mdc, 2)

    class BIH(ctypes.Structure):
        _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
                    ("biPlanes", wt.WORD), ("biBitCount", wt.WORD),
                    ("biCompression", wt.DWORD), ("biSizeImage", wt.DWORD),
                    ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG),
                    ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD)]

    class BI(ctypes.Structure):
        _fields_ = [("bmiHeader", BIH), ("bmiColors", wt.DWORD * 3)]

    bmi = BI()
    bmi.bmiHeader.biSize = ctypes.sizeof(BIH)
    bmi.bmiHeader.biWidth = w
    bmi.bmiHeader.biHeight = -h
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    buf = ctypes.create_string_buffer(w * h * 4)
    got = g.GetDIBits(mdc, bmp, 0, h, buf, ctypes.byref(bmi), 0)
    g.DeleteObject(bmp)
    g.DeleteDC(mdc)
    u.ReleaseDC(hwnd, hdc)

    px = buf.raw
    light = dark = 0
    for i in range(0, len(px), 4):
        b_, gg, rr = px[i], px[i + 1], px[i + 2]
        if b_ > 200 and gg > 200 and rr > 200:
            light += 1
        elif b_ < 90 and gg < 90 and rr < 90:
            dark += 1

    # 统计「顶部气泡区」与「Tom 区」的浅色像素，用于判定气泡真的画出来了
    top_rows = 0
    for y in range(min(30, h)):
        base = y * w * 4
        for x in range(w):
            i = base + x * 4
            if px[i] > 200 and px[i + 1] > 200 and px[i + 2] > 200:
                top_rows += 1

    info = (f"hwnd={hwnd} size={w}x{h} PrintWindow={ok} "
            f"light={light} dark={dark} top30_light={top_rows}\n")
    try:
        with open(out_path + ".txt", "w", encoding="utf-8") as f:
            f.write(info)
    except Exception:
        pass
    log_error("SELFSHOT " + info.strip())

    if not got:
        raise RuntimeError("GetDIBits 失败")

    try:
        from PIL import Image
        img = Image.frombuffer("RGBA", (w, h), px, "raw", "BGRA", 0, 1).convert("RGB")
        img = img.resize((w * 4, h * 4), Image.NEAREST)  # 放大 4 倍便于目视
        img.save(out_path)
        log_error(f"SELFSHOT 已保存 {out_path}")
    except Exception as e:
        raise RuntimeError(f"保存 PNG 失败: {e}")


def _dump_stage(display, out_path):
    """
    把**舞台面板**（倒水动画那块）PrintWindow 存图。

    与 _dump_selfshot 同一套路，只是目标窗口换成 _pour_stage；
    同样不碰鼠标、不抢焦点。找不到面板就静默跳过。
    """
    import ctypes.wintypes as wt
    u = ctypes.windll.user32
    g = ctypes.windll.gdi32

    w_obj = getattr(display, "_pour_stage", None)
    if w_obj is None:
        log_error("STAGESHOT 跳过：舞台面板未创建")
        return
    try:
        w_obj.update_idletasks()
        w_obj.update()
        hwnd = int(w_obj.winfo_id())
        top = u.GetAncestor(hwnd, 2)
        if top:
            hwnd = top
        r = wt.RECT()
        u.GetWindowRect(hwnd, ctypes.byref(r))
        w, h = r.right - r.left, r.bottom - r.top
        if w <= 0 or h <= 0:
            log_error(f"STAGESHOT 尺寸异常 {w}x{h}")
            return
        hdc = u.GetDC(hwnd)
        mdc = g.CreateCompatibleDC(hdc)
        bmp = g.CreateCompatibleBitmap(hdc, w, h)
        g.SelectObject(mdc, bmp)
        ok = u.PrintWindow(hwnd, mdc, 2)

        class BIH(ctypes.Structure):
            _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG),
                        ("biHeight", wt.LONG), ("biPlanes", wt.WORD),
                        ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                        ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG),
                        ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD),
                        ("biClrImportant", wt.DWORD)]

        class BI(ctypes.Structure):
            _fields_ = [("bmiHeader", BIH), ("bmiColors", wt.DWORD * 3)]

        bmi = BI()
        bmi.bmiHeader.biSize = ctypes.sizeof(BIH)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        buf = ctypes.create_string_buffer(w * h * 4)
        got = g.GetDIBits(mdc, bmp, 0, h, buf, ctypes.byref(bmi), 0)
        g.DeleteObject(bmp)
        g.DeleteDC(mdc)
        u.ReleaseDC(hwnd, hdc)
        log_error(f"STAGESHOT hwnd={hwnd} size={w}x{h} PrintWindow={ok}")
        if not got:
            log_error("STAGESHOT GetDIBits 失败")
            return
        from PIL import Image
        img = Image.frombuffer("RGBA", (w, h), buf.raw, "raw", "BGRA",
                               0, 1).convert("RGB")
        img.resize((w * 2, h * 2), Image.NEAREST).save(out_path)
        log_error(f"STAGESHOT 已保存 {out_path}")
    except Exception:
        log_error("STAGESHOT 失败:\n" + traceback.format_exc())


# ============ 入口 ============
def main():
    # 单实例：避免开机自启 + 手动双击造成重复运行
    h = ctypes.windll.kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        ctypes.windll.user32.MessageBoxW(
            None, "喝水提醒已经在运行了。\n请看右下角托盘图标。",
            "喝水提醒", 0x40
        )
        return

    silent = "--autostart" in sys.argv
    no_display = "--no-display" in sys.argv

    # 默认开机自启（首次运行开启；exe 被移动后自动修正路径）
    ensure_autostart()

    log_error(f"--- started frozen={getattr(sys, 'frozen', False)} "
              f"silent={silent} no_display={no_display} ---")

    app = TrayApp(silent=silent)
    if no_display:
        app.display_wanted = False

    # tkinter 要求跑在主线程，所以主线程留给任务栏显示；
    # pystray 的消息循环放子线程（Windows 上允许这么做）。
    try:
        display = TaskbarDisplay(app)
    except Exception:
        log_error("任务栏显示初始化失败，降级为纯托盘模式:\n"
                  + traceback.format_exc())
        app.run()
        log_error("--- exited ---")
        return

    app.display = display
    threading.Thread(target=app.run, daemon=True).start()

    # tkinter 的初始化会在窗口真正映射后才把页面加载进来，
    # 所以等界面稳定下来再修剪一次，能明显压低常驻内存。
    display.root.after(8000, trim_memory)

    # ★ 零鼠标自检：设 WR_SELFSHOT=<png路径> 时，等界面稳定后把悬浮窗
    #   用 PrintWindow 直读成 PNG 存盘，再自动退出。仅供自动化验证使用。
    _selfshot = os.environ.get("WR_SELFSHOT")
    if _selfshot:
        def _do_selfshot():
            try:
                _dump_selfshot(display, _selfshot)
            except Exception:
                log_error("SELFSHOT 失败:\n" + traceback.format_exc())
            finally:
                app._stop.set()
                try:
                    display.root.quit()
                except Exception:
                    pass
        display.root.after(2500, _do_selfshot)

    # ★ 零鼠标自检：设 WR_FAKE_POUR=<ml> 时，模拟一次完整的倒水流程
    #   （升舞台 → 画倒水态 → 播一饮而尽动画 → 静默入账 → 收面板），
    #   全程不碰鼠标。配合 WR_POUR_SHOT=<png> 还能把舞台面板抓下来。
    _fake_pour = os.environ.get("WR_FAKE_POUR")
    if _fake_pour:
        # ★ 注意对象归属：倒水这一整套状态与方法都挂在 **display**
        #   （TaskbarDisplay）上，不是 TrayApp —— TrayApp 通过 .display
        #   持有它。写自检钩子时踩过：调 app._pour_show_stage() 直接
        #   AttributeError，因为方法不在 TrayApp 上。
        def _do_fake_pour():
            dsp = getattr(app, "display", None)
            if dsp is None:
                log_error("FAKE_POUR 跳过：display 未就绪")
                _quit_after_pour()
                return
            try:
                ml = int(float(_fake_pour))
            except Exception:
                ml = 250
            try:
                # 确保悬浮窗开着，否则没地方演动画
                if not getattr(dsp, "_float_enabled", False):
                    dsp._float_enabled = True
                    dsp._build_float_window()
                    display.root.after(
                        400, lambda: dsp.refresh_float(force=True))
                dsp._pour_armed = True
                dsp._pour_t0 = time.time() - (ml / POUR_ML_PER_SEC)
                dsp._pour_ml = ml
                dsp._close_float_menu()
                # 进"按住倒水"态：原地循环准备帧 + 气泡显示实时水量
                dsp._inplace_begin_hold()
                shot = os.environ.get("WR_POUR_SHOT")
                if shot:
                    display.root.after(500, lambda: _dump_float(display, shot))
                # 松手 -> 原地播一饮而尽
                display.root.after(1100, dsp._pour_finish)
                # 抓动画中途一帧（帧序总时长约 22*130=2860ms；取 1200ms ≈ 帧4/5）
                _dshot = os.environ.get("WR_DRINK_SHOT")
                if _dshot:
                    display.root.after(
                        2300, lambda: _dump_float(display, _dshot))
                # 抓动画结束、气泡已还原的最终态
                _esh = os.environ.get("WR_END_SHOT")
                if _esh:
                    display.root.after(
                        5200, lambda: _dump_float(display, _esh))
                display.root.after(6500, _quit_after_pour)
            except Exception:
                log_error("FAKE_POUR 失败:\n" + traceback.format_exc())
                _quit_after_pour()

        def _quit_after_pour():
            app._stop.set()
            try:
                display.root.quit()
            except Exception:
                pass

        display.root.after(2500, _do_fake_pour)

    # ★ 事件泵循环：mainloop 正常退出（用户退出）就结束进程；
    #   如果是 map 自愈失败后的软退出（_stop 没设），就调 hard_revive
    #   把解释器和窗口整体换新，再重新进入事件泵。
    while not app._stop.is_set():
        display.mainloop()
        if app._stop.is_set():
            break
        log_error("事件泵退出（非用户退出），执行 Tk 硬重启")
        try:
            display.hard_revive()
        except Exception:
            log_error("Tk 硬重启失败:\n" + traceback.format_exc())
            break
        time.sleep(0.3)
    log_error("--- exited ---")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        import traceback
        log_error("FATAL:\n" + traceback.format_exc())
        try:
            ctypes.windll.user32.MessageBoxW(
                None,
                "喝水提醒启动失败。\n\n详细错误已写入：\n" + str(ERROR_LOG),
                "喝水提醒", 0x10,
            )
        except Exception:
            pass

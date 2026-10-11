# -*- coding: utf-8 -*-
"""
每日喝水提醒 · 托盘常驻版
=================================
设计目标：
  1. 常驻右下角：托盘图标 + 任务栏上的进度文字 + 可选的桌面悬浮 Tom
  2. 常驻占用尽量低（主线程跑 tkinter，用于任务栏显示 / 曲线 / 设置窗口）
  3. 开机自动启动
  4. 工作日的工作时段内分散提醒（午休跳过），目标、时段都可在「设置」里改

v2 主要改动：
  - 修复：下班前最后一分钟反复提醒、多线程同时写数据、周末仍提醒
  - 提醒通知带按钮，可直接点「喝了」（需 windows-toasts，没装则退回普通通知）
  - 离开电脑 / 全屏 / 演示时不提醒，回来后补一次
  - 提醒里给出「建议这次喝多少」，一小时内喝太多会自动放慢
  - 杯子容量、全局快捷键 Ctrl+Alt+W 记一杯、常用水量排前面
  - 设置面板（首次运行自动弹出）、今天休息、今天加量、茶/咖啡/牛奶
  - 连续达标天数、每周小结、本月日历、导出 CSV

依赖：pystray + Pillow（必需）；windows-toasts（可选，带按钮的通知）
"""

import ctypes
import datetime as dt
import io
import json
import math
import os
import queue
import random
import sys
import threading
import time
import traceback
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

# ============ 配置（以下是默认值；用户在「设置」里改过的存在 config.json）============
# 目标只算工作时段：全天建议量约 2000ml，但早餐、晚饭和在家喝的不在这里记，
# 所以工作时段默认 1500ml。用 2000ml 当工作时段目标，下午几乎必然「落后」被狂催。
TOTAL_WATER_ML = 1500        # 工作时段目标水量
WORK_START = (9, 0)          # 上班时间 9:00
WORK_END = (18, 30)          # 下班时间 18:30
LUNCH_START = (12, 0)        # 午休开始 12:00（此时段不提醒）
LUNCH_END = (13, 30)         # 午休结束 13:30
WORKDAYS = (0, 1, 2, 3, 4)   # 提醒的星期（周一 = 0）
CUP_ML = 300                 # 你的杯子容量
IDLE_MIN = 10                # 离开电脑超过多少分钟就先不提醒，回来再补
MAX_PER_HOUR_ML = 800        # 一小时内的建议上限，超过就放慢提醒
MAX_PER_REMIND_ML = 300      # 单次「建议喝」的上限
COUNT_OTHER_DRINKS = True    # 茶 / 咖啡 / 牛奶是否计入目标
HOTKEY_ENABLED = True        # 全局快捷键 Ctrl+Alt+W 记一杯（改了需重启）
BONUS_ML = 300               # 「今天运动/很热，加量」加多少
BASE_INTERVAL_MIN = 55       # 基准提醒间隔（分钟）
MIN_INTERVAL_MIN = 20        # 最小间隔
MAX_INTERVAL_MIN = 75        # 最大间隔
HISTORY_KEEP_DAYS = 400      # 历史存档保留天数

# 其他水量：不在「一杯 / 半杯 / 几口」里的固定档位（常用的会自动排到前面）
QUICK_CUPS = [100, 150, 200, 250, 500]
SIP_ML = 50

# 饮品种类：water 以外的是否计入目标，由 COUNT_OTHER_DRINKS 决定
KIND_NAMES = {"water": "水", "tea": "茶", "coffee": "咖啡", "milk": "牛奶"}

# 提醒文案：按 Tom 的进度阶段轮换，同一句看三天就会被习惯性忽略
REMIND_TITLES = {
    "s1": ["Tom 渴坏了", "嗓子要冒烟了", "先喝口水再干活"],
    "s2": ["该喝水啦", "Tom 想喝水了", "起来接杯水吧"],
    "s3": ["已经过半，继续", "喝口水，歇一下", "Tom 说再来一杯"],
    "s4": ["快到目标了", "最后几口", "再喝一点就达标"],
}

# ============ 悬浮窗（Tom 常驻）============
# 显示一只可拖动的 Tom：单击戳他、按住倒水、右键弹出「喝 30 / 喝 50 / 自定义」。
# 与任务栏模式**互不干扰**：悬浮窗是顶层窗口（WS_POPUP + topmost），
# 不挂任务栏 —— 挂任务栏的子窗口会被父窗口裁掉，只能在任务栏里活动。
FLOAT_W, FLOAT_H = 140, 128      # 悬浮窗尺寸（宽一点，放得下「1030 / 1500 ml」）
FLOAT_AV_PX = 72                 # 悬浮窗里 Tom 的边长
# 悬浮窗分三层，文字永远不压在 Tom 脸上：
#   顶部 0~20：飘字（+200 ml / 嗝~）和倒水计数
#   中间：Tom
#   底部：进度条 + 百分比（悬停显示毫升）
TOM_TOP = 20
TOM_CX = FLOAT_W // 2
TOM_CY = TOM_TOP + FLOAT_AV_PX // 2
TOM_BOTTOM = TOM_TOP + FLOAT_AV_PX
FLOAT_BAR_Y = TOM_BOTTOM + 5
FLOAT_LABEL_Y = FLOAT_BAR_Y + 18
FLOAT_PAD = 16                   # 悬浮窗内边距
FLOAT_SAVE_MS = 6000             # 拖完多久后记住位置（毫秒）
FLOAT_MENU_W = 132               # 左侧选项面板宽
FLOAT_MENU_ROW = 34              # 选项行高
FLOAT_ITEMS = [("喝 30 ml", 30), ("喝 50 ml", 50), ("自定义…", 0)]
FLOAT_CHART_DAYS = 7             # 曲线窗口最多能看几天（含今天）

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
    base = Path(__file__).resolve().parent / "tom_assets"
    # 开发时图片放 tom_assets\pkg 或直接放 tom_assets 都行
    return base / "pkg" if (base / "pkg").is_dir() else base


def apply_app_icon(root):
    """给 Tk 根窗口设 icon.ico（default= 会让它下面所有子窗口都继承）。
    打包后在 _MEIPASS 根目录，开发时在源码同级；找不到就保持默认，不报错。"""
    try:
        if getattr(sys, "frozen", False):
            base = Path(getattr(sys, "_MEIPASS", "") or Path(sys.executable).parent)
        else:
            base = Path(__file__).resolve().parent
        ico = base / "icon.ico"
        if ico.exists():
            root.iconbitmap(default=str(ico))
    except Exception:
        pass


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


KEY_ALPHA_CUT = 128     # 半透明像素的取舍线：>= 它就完全不透明，否则完全透明


def resize_rgba(img, size):
    """
    预乘 alpha 后再缩放。直接对 RGBA 缩放时，透明像素的 RGB（通常是黑色）
    会被插值进边缘，出来一圈脏黑边。
    """
    im = img.convert("RGBA")
    return im.convert("RGBa").resize(size, Image.LANCZOS).convert("RGBA")


def blend_rgba(a, b, t):
    """预乘 alpha 的叠化：避免「透明处的黑色」混进补间帧形成黑影/黑边"""
    return Image.blend(a.convert("RGBa"), b.convert("RGBa"), t).convert("RGBA")


def key_safe(img):
    """
    给「键色抠图」窗口用：把 alpha 二值化。

    悬浮窗 / 任务栏窗口是用 -transparentcolor 抠掉近黑色背景的，Tk 会把
    半透明像素先和这个近黑色背景混合 —— 混出来的颜色既不是键色（抠不掉）
    也不是原色，于是轮廓外面一圈发黑。只留全透明 / 全不透明就没有这圈了。
    """
    im = img.convert("RGBA")
    r, g, b, a = im.split()
    a = a.point(lambda v: 255 if v >= KEY_ALPHA_CUT else 0)
    return Image.merge("RGBA", (r, g, b, a))


def tom_photo_bytes(img, px, keyed=True):
    """缩放到 px x px 并输出 PNG 字节流（给 tk.PhotoImage 用）。
    keyed=True：用在键色抠图窗口上，做 alpha 二值化去黑边。"""
    im = resize_rgba(img, (px, px))
    if keyed:
        im = key_safe(im)
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


# ============ Tom 喝水动画（悬浮窗）============
# 8 张关键帧：drink_1 端杯 → drink_5/6 仰头喝 → drink_8 满足。
# 流畅的来源：① 相邻关键帧之间叠化出补间帧；② 每帧停留时间不同（缓动节奏）；
# ③ 起势/落地的挤压拉伸、跳一下；④ 全部预先渲染成 PhotoImage，播放时只切图；
# ⑤ 按真实时间取帧，Tk 偶尔卡一下就跳帧追上，不会「慢动作」。
DRINK_FRAME_FILES = [f"drink_{i}.png" for i in range(1, 9)]
ANIM_TICK_MS = 15                # 播放器心跳（≈60fps 取帧，实际按时间轴切图）
ANIM_TWEENS = 5                  # 相邻关键帧之间几张补间帧（有光流中间帧就用，没有就叠化）
ANIM_TWEEN_MS = 17               # 每张补间帧停留多久（≈60 fps）
IDLE_MIN_MS, IDLE_MAX_MS = 2800, 4600   # 待机小动作的间隔
# 按住 Tom 倒水：按住超过 POUR_HOLD_MS 开始倒，松手就记录
POUR_HOLD_MS = 700              # 按住多久才开始倒（短按不会误触）
POUR_KNEE_ML = 50               # 前 50 ml 用较快速度
POUR_FAST_RATE = 10.0           # 全程每秒 10 ml（用户要求，10 秒到 100）
POUR_SLOW_RATE = 10.0           # 同上
POUR_MAX_ML = 100
POUR_STEP_ML = 10
POUR_MIN_ML = 10                # 10 ml 起就记录；不到 10 ml 松手视为误触
TOM_REMIND_ESCALATE_S = 180     # Tom 提醒后多久没喝，才补发系统通知
# 悬浮 Tom 的「三段升级」提醒：
#   0 秒  轻提示：Tom 举杯晃一晃，进度条变橙并呼吸闪烁，头顶小「!」
#   60 秒 中提示：冒气泡说话，带「+建议量」「稍后 10 分钟」两个按钮
#   180 秒 强提示：Tom 跑到屏幕中间（全屏/开会/安静模式不跑），同时补系统通知
#   喝了：撒水花庆祝，Tom 回到原位；10 分钟一直没理就安静收起
REMIND_STAGE2_S = 60
REMIND_STAGE3_S = TOM_REMIND_ESCALATE_S
REMIND_GIVEUP_S = 600
REMIND_COLOR = "#F0883E"        # 提醒中的进度条 / 光晕颜色
REMIND_LINES_2 = ["渴了……", "喝一口嘛", "再不喝要变成咸鱼干了", "杯子在等你哦",
                  "Tom 嗓子干了", "停一下，喝口水"]
REMIND_LINES_3 = ["喂喂，真的该喝水啦！", "我都跑过来了……喝一口吧",
                  "就一口，好不好？", "三分钟没理我了……"]
BUSY_ALPHA = 0.35               # 全屏 / 开会时悬浮窗的透明度
ANIM_LEVELS = {"quiet": "安静", "normal": "正常", "lively": "活泼"}
# 进度条颜色跟着进度走：蓝 → 青 → 绿 → 金
BAR_COLORS = ((0, "#62A8F0"), (35, "#4FC8B8"), (60, "#3FB950"), (90, "#E3B341"))

_DRINK_SRC_CACHE = {"loaded": False, "imgs": None}


def _drink_asset_dirs():
    """喝水帧可能在的位置：打包后 tom_assets/drink；开发时 tom_assets/drink 或旁边的 tom_assets2。"""
    d = _tom_asset_dir()
    out = [d / "drink", d.parent / "drink"]
    if not getattr(sys, "frozen", False):
        here = Path(__file__).resolve().parent
        out += [here / "tom_assets" / "drink", here / "tom_assets2"]
    return out


_DRINK_MID_CACHE = {}


def tom_drink_mid(i, j, n):
    """光流补出来的真中间帧 mid_{i}_{j}_{n}.png（i、j 从 1 起）：画面是真的在动，
    不是两张图半透明叠在一起。没有这张图就返回 None，调用方退回叠化。"""
    k = (i, j, n)
    if k in _DRINK_MID_CACHE:
        return _DRINK_MID_CACHE[k]
    im = None
    for d in _drink_asset_dirs():
        f = d / f"mid_{i}_{j}_{n}.png"
        try:
            if f.exists():
                im = Image.open(f)
                im.load()
                im = im.convert("RGBA")
                break
        except Exception:
            im = None
    _DRINK_MID_CACHE[k] = im
    return im


def tom_drink_frames():
    """一次性加载 8 张喝水关键帧（RGBA，统一成正方形）。缺任何一张就返回 None，动画退回简易版。"""
    if _DRINK_SRC_CACHE["loaded"]:
        return _DRINK_SRC_CACHE["imgs"]
    imgs = None
    for d in _drink_asset_dirs():
        try:
            if not all((d / f).exists() for f in DRINK_FRAME_FILES):
                continue
            cand = []
            for f in DRINK_FRAME_FILES:
                im = Image.open(d / f)
                im.load()
                im = im.convert("RGBA")
                if im.width != im.height:
                    side = max(im.size)
                    sq = Image.new("RGBA", (side, side), (0, 0, 0, 0))
                    sq.paste(im, ((side - im.width) // 2, side - im.height))
                    im = sq
                cand.append(im)
            imgs = cand
            break
        except Exception as e:
            try:
                log_error(f"喝水帧加载失败({d}): {e}")
            except Exception:
                pass
    if imgs is None:
        try:
            log_error("没找到 tom_assets/drink/drink_1~8.png，喝水动画用简易版")
        except Exception:
            pass
    _DRINK_SRC_CACHE["loaded"] = True
    _DRINK_SRC_CACHE["imgs"] = imgs
    return imgs


def _ease_out(t):
    return 1 - (1 - t) ** 3


def _ease_in_out(t):
    return 0.5 - 0.5 * math.cos(math.pi * t)


def canvas_pill(c, x, y, text, fg="#E6EDF3", bg="#161B22", size=8, tag=None,
                max_w=None):
    """
    带深色圆角底的小字。悬浮窗是键色抠图窗口，文字直接画在透明处会和
    近黑键色混出一圈脏边；垫一块不透明的底，字的抗锯齿就落在底色上，干净。
    返回 (底, 字) 两个 item。
    """
    if max_w is None:
        try:
            max_w = int(c.cget("width")) - 4
        except Exception:
            max_w = 9999
    tid = c.create_text(x, y, text=text, fill=fg,
                        font=("微软雅黑", size, "bold"), tags=tag)
    x0, y0, x1, y1 = c.bbox(tid)
    # 高 DPI 下字会变大：放不下就逐级缩小字号，保证整段显示完整
    while x1 - x0 + 10 > max_w and size > 6:
        size -= 1
        c.itemconfigure(tid, font=("微软雅黑", size, "bold"))
        x0, y0, x1, y1 = c.bbox(tid)
    a0, b0, a1, b1 = x0 - 5, y0 - 1, x1 + 5, y1 + 1
    r = max(2, (b1 - b0) // 2)
    pts = (a0 + r, b0, a0 + r, b0, a1 - r, b0, a1 - r, b0, a1, b0,
           a1, b0 + r, a1, b0 + r, a1, b1 - r, a1, b1 - r, a1, b1,
           a1 - r, b1, a1 - r, b1, a0 + r, b1, a0 + r, b1, a0, b1,
           a0, b1 - r, a0, b1 - r, a0, b0 + r, a0, b0 + r, a0, b0)
    bid = c.create_polygon(*pts, smooth=True, fill=bg, outline="", tags=tag)
    c.tag_raise(tid, bid)
    return bid, tid


def _photo_from_pil(tk, im, master):
    buf = io.BytesIO()
    key_safe(im).save(buf, "PNG")       # 悬浮窗是键色抠图窗口，同样要去黑边
    return tk.PhotoImage(data=buf.getvalue(), master=master)


TICK_SECONDS = 5             # 心跳间隔（秒），越小越精确但越费 CPU
TRIM_EVERY_SECONDS = 60      # 每隔多久把不活跃内存交还系统（秒）
TOP_KEEP_MS = 250            # 每隔多久把窗口重新钉到最顶层（毫秒）

APP_NAME = "WaterReminder"   # 注册表自启项名称
APP_VERSION = "10.09-b"      # 托盘悬停提示里显示，方便确认跑的是不是新版
MUTEX_NAME = "Global\\WaterReminder_SingleInstance_v1"

# ============ 数据持久化 ============
DATA_DIR = Path(os.environ.get("USERPROFILE", str(Path.home()))) / ".water_reminder"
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
    # 临时文件名带上线程 id：托盘线程、心跳线程、Tk 主线程都可能写盘，
    # 共用一个 .tmp 会互相覆盖，甚至让 os.replace 拿到别人写了一半的文件
    tmp = path.with_name(f"{path.name}.{threading.get_ident()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


# 所有对「今日数据 / 配置」的读改写都要拿这把锁。
# 写入方有三个线程：pystray 菜单线程、提醒心跳线程、Tk 主线程（任务栏 / 悬浮窗），
# 外加快捷键线程和通知按钮回调。不加锁会出现「两次记录只算一次」之类的丢数据。
DATA_LOCK = threading.RLock()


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
        # 只保留最近 HISTORY_KEEP_DAYS 天，避免目录无限增长
        files = sorted(HISTORY_DIR.glob("*.json"))
        for f in files[:-HISTORY_KEEP_DAYS]:
            try:
                f.unlink()
            except Exception:
                pass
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
        with DATA_LOCK:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            _atomic_write(CONFIG_FILE,
                          json.dumps(cfg, ensure_ascii=False, indent=2))
    except Exception as e:
        log_error(f"save_config failed: {e}")


# ============ 用户设置 ============
def _hm_str(t):
    return f"{t[0]}:{t[1]:02d}"


def _parse_hm(v, default):
    try:
        h, m = str(v).strip().replace("：", ":").split(":")
        h, m = int(h), int(m)
        if 0 <= h < 24 and 0 <= m < 60:
            return (h, m)
    except Exception:
        pass
    return default


def current_settings():
    """把当前生效的设置导出成 dict（写 config.json / 填设置面板用）"""
    return {
        "goal_ml": TOTAL_WATER_ML,
        "work_start": _hm_str(WORK_START),
        "work_end": _hm_str(WORK_END),
        "lunch_start": _hm_str(LUNCH_START),
        "lunch_end": _hm_str(LUNCH_END),
        "workdays": list(WORKDAYS),
        "cup_ml": CUP_ML,
        "idle_min": IDLE_MIN,
        "max_per_hour_ml": MAX_PER_HOUR_ML,
        "max_per_remind_ml": MAX_PER_REMIND_ML,
        "count_other_drinks": COUNT_OTHER_DRINKS,
        "hotkey_enabled": HOTKEY_ENABLED,
        "bonus_ml": BONUS_ML,
        "weight_kg": None,
    }


DEFAULT_SETTINGS = current_settings()


def apply_settings(st):
    """
    把设置写进模块级常量。非法值一律回落到默认值，绝不让一个手误的
    config.json 把提醒主功能弄崩。
    """
    global TOTAL_WATER_ML, WORK_START, WORK_END, LUNCH_START, LUNCH_END
    global WORKDAYS, CUP_ML, IDLE_MIN, MAX_PER_HOUR_ML, MAX_PER_REMIND_ML
    global COUNT_OTHER_DRINKS, HOTKEY_ENABLED, BONUS_ML
    st = st or {}
    dflt = DEFAULT_SETTINGS

    def num(key, lo, hi):
        try:
            v = int(float(st.get(key, dflt[key])))
            if lo <= v <= hi:
                return v
        except Exception:
            pass
        return dflt[key]

    TOTAL_WATER_ML = num("goal_ml", 300, 5000)
    CUP_ML = num("cup_ml", 50, 2000)
    IDLE_MIN = num("idle_min", 1, 240)
    MAX_PER_HOUR_ML = num("max_per_hour_ml", 200, 2000)
    MAX_PER_REMIND_ML = num("max_per_remind_ml", 50, 1000)
    BONUS_ML = num("bonus_ml", 0, 2000)
    COUNT_OTHER_DRINKS = bool(st.get("count_other_drinks",
                                     dflt["count_other_drinks"]))
    HOTKEY_ENABLED = bool(st.get("hotkey_enabled", dflt["hotkey_enabled"]))

    ws = _parse_hm(st.get("work_start"), _parse_hm(dflt["work_start"], (9, 0)))
    we = _parse_hm(st.get("work_end"), _parse_hm(dflt["work_end"], (18, 30)))
    if we <= ws:                                   # 下班不能早于上班
        ws = _parse_hm(dflt["work_start"], (9, 0))
        we = _parse_hm(dflt["work_end"], (18, 30))
    ls = _parse_hm(st.get("lunch_start"), _parse_hm(dflt["lunch_start"], (12, 0)))
    le = _parse_hm(st.get("lunch_end"), _parse_hm(dflt["lunch_end"], (13, 30)))
    if not (ws <= ls <= le <= we):                 # 午休不在工作时段内 = 不午休
        ls = le = ws
    WORK_START, WORK_END, LUNCH_START, LUNCH_END = ws, we, ls, le

    try:
        days = tuple(sorted({int(x) for x in st.get("workdays", dflt["workdays"])
                             if 0 <= int(x) <= 6}))
    except Exception:
        days = tuple(dflt["workdays"])
    WORKDAYS = days


# 整个进程只有这一份配置字典。任务栏窗口、设置面板都改它，再整体写盘。
# （之前任务栏窗口自己 load 一份、托盘再 load 一份，后写的会把先写的键覆盖掉）
CFG = load_config()
apply_settings(CFG.get("settings"))


def save_settings(st):
    """保存设置并立即生效"""
    with DATA_LOCK:
        merged = dict(current_settings())
        merged.update(st or {})
        CFG["settings"] = merged
        apply_settings(merged)
        save_config(CFG)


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
        "day_off": False,      # 「今天休息」：请假 / 节假日调休时手动打开
        "bonus": 0,            # 「今天加量」：运动日 / 热天
    }
    save_data(data)
    return data


def save_data(data):
    try:
        with DATA_LOCK:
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


def is_workday(data=None, now=None):
    """今天是否需要提醒：在设置的星期里，且没有手动点「今天休息」"""
    now = now or dt.datetime.now()
    if data is not None and data.get("day_off"):
        return False
    return now.weekday() in WORKDAYS


def effective_remaining_min(now):
    """从现在到下班还剩多少「有效工作分钟」（扣掉还没发生的午休）"""
    ws, we = work_window(now)
    ls, le = lunch_window(now)
    start = max(now, ws)
    if start >= we:
        return 0.0
    overlap = max(0.0, (min(we, le) - max(start, ls)).total_seconds() / 60)
    return max(0.0, (we - start).total_seconds() / 60 - overlap)


def _log_dt(lg, now):
    """日志里只存了 HH:MM，按今天的日期还原成 datetime"""
    try:
        h, m = lg["time"].split(":")
        return now.replace(hour=int(h), minute=int(m), second=0, microsecond=0)
    except Exception:
        return None


def recent_hour_ml(data, now=None):
    """最近 60 分钟内计入目标的喝水量"""
    now = now or dt.datetime.now()
    cut = now - dt.timedelta(minutes=60)
    total = 0
    for lg in data.get("logs") or []:
        t = _log_dt(lg, now)
        if t is not None and cut <= t <= now:
            total += int(lg.get("amount", 0))
    return total


def suggest_amount(data, now=None):
    """
    这次建议喝多少（取整到 50ml）。

    思路：剩余量 ÷ 剩余还能提醒几次，再用「单次上限」和「一小时上限」夹住。
    宁可今天差一点没达标，也不要下午一口气灌 800ml。
    """
    now = now or dt.datetime.now()
    remain = data.get("total", TOTAL_WATER_ML) - data.get("drunk", 0)
    if remain <= 0:
        return 0
    rem_min = effective_remaining_min(now)
    n = max(1, int(rem_min // BASE_INTERVAL_MIN))
    sug = int(math.ceil(remain / n / 50.0) * 50)
    sug = max(100, min(sug, MAX_PER_REMIND_ML))
    sug = min(sug, int(math.ceil(remain / 50.0) * 50))
    headroom = MAX_PER_HOUR_ML - recent_hour_ml(data, now)
    if headroom < sug:
        sug = max(50, headroom // 50 * 50)
    return sug


def schedule_next(data, now=None):
    """
    按「已喝量 vs 期望进度」的偏差动态排下一次提醒：
      落后 -> 压缩间隔；超前 -> 拉长间隔；临近下班 -> 摊平剩余量
    午休时段整段跳过，且进度按「有效工时」算（不含午休）。

    返回下一次提醒时间；离下班已不足一个最短间隔时返回 None（今天不再提醒）。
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

    # 一小时内已经喝了不少：放慢，别催着人狂灌
    if recent_hour_ml(data, now) >= MAX_PER_HOUR_ML:
        interval = max(interval, 45)

    # 临近下班：剩余时间可能喝不完，把节奏压缩到剩余时间里
    # 注意：剩余时间要扣掉还没发生的午休，否则会误判「还有时间」而不加速
    remaining = total - drunk
    remaining_min = effective_remaining_min(now)
    if remaining > 0 and remaining_min <= interval * 3:
        n = max(1, int(remaining_min / interval))
        new_interval = remaining_min / n
        # 摊平只用来加速，不允许比正常间隔更慢，也不低于最短间隔
        new_interval = max(MIN_INTERVAL_MIN, min(new_interval, interval))
        next_time = now + dt.timedelta(minutes=new_interval)
    else:
        next_time = now + dt.timedelta(minutes=interval)

    # 如果下一次提醒正好落进午休，推迟到午休结束
    if ls <= next_time < le:
        next_time = le

    if next_time >= we:
        # ★ 修复：原来这里无条件钳到「下班前 1 分钟」。如果此刻已经过了
        #   18:29，钳出来的时间早于现在 -> 每次心跳都立刻触发 -> 通知刷屏。
        #   离下班不足一个最短间隔时，今天就不再提醒了。
        if (we - now).total_seconds() < MIN_INTERVAL_MIN * 60:
            if data.get("next_remind"):
                data["next_remind"] = None
                save_data(data)
            return None
        next_time = we - dt.timedelta(minutes=1)

    data["next_remind"] = next_time.isoformat()
    save_data(data)
    return next_time


def next_remind_text(d, now=None):
    """托盘菜单和任务栏菜单共用的「下次提醒」说明"""
    now = now or dt.datetime.now()
    if d.get("paused"):
        return "提醒已暂停"
    if d.get("drunk", 0) >= d.get("total", TOTAL_WATER_ML):
        return "今日目标已达成"
    if not is_workday(d, now):
        return "今天休息，不提醒"
    ws, we = work_window(now)
    if now < ws:
        return f"{_hm_str(WORK_START)} 开始提醒"
    if now >= we:
        return "已下班，不再提醒"
    if is_lunch(now):
        return f"午休中，{_hm_str(LUNCH_END)} 后恢复"
    nr = d.get("next_remind")
    if not nr:
        if (we - now).total_seconds() < MIN_INTERVAL_MIN * 60:
            return "快下班了，今天不再提醒"
        return "正在排程…"
    try:
        ntd = dt.datetime.fromisoformat(nr)
        delta = (ntd - now).total_seconds()
    except Exception:
        return "正在排程…"
    if delta <= 0:
        return "现在就该喝了"
    mins = int(delta // 60)
    if mins >= 60:
        return f"下次提醒 {mins // 60} 时 {mins % 60} 分后"
    return f"下次提醒 {mins} 分钟后"


def log_label(lg):
    """日志条目的显示文字：+300 ml 茶（不计入）"""
    raw = lg.get("raw", lg.get("amount", 0))
    kind = lg.get("kind", "water")
    txt = f"+{raw} ml"
    if kind != "water":
        txt += f" {KIND_NAMES.get(kind, kind)}"
        if not lg.get("amount"):
            txt += "（不计入）"
    return txt


def stage_of(data):
    total = data.get("total") or TOTAL_WATER_ML
    pct = data.get("drunk", 0) * 100 // max(1, total)
    return "s1" if pct < 25 else "s2" if pct < 50 else "s3" if pct < 75 else "s4"


# ============ 用户在不在 ============
def idle_seconds():
    """距离最后一次键盘/鼠标操作过了多少秒"""
    try:
        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]
        li = LASTINPUTINFO()
        li.cbSize = ctypes.sizeof(li)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(li)):
            return 0.0
        tick = ctypes.windll.kernel32.GetTickCount() & 0xFFFFFFFF
        return ((tick - li.dwTime) & 0xFFFFFFFF) / 1000.0
    except Exception:
        return 0.0


def user_busy():
    """
    全屏应用 / 全屏游戏 / 演示模式 / 锁屏时返回 True。
    用的是 SHQueryUserNotificationState —— 系统自己判断「现在适不适合弹通知」
    的同一个接口，PPT 放映、全屏视频会议都会命中。
    """
    try:
        state = ctypes.c_int(0)
        if ctypes.windll.shell32.SHQueryUserNotificationState(
                ctypes.byref(state)) == 0:
            # 1 不在/锁屏 2 全屏忙 3 D3D 全屏 4 演示模式 6 安静时间
            return state.value in (1, 2, 3, 4, 6)
    except Exception:
        pass
    return False


def away_reason():
    """不适合提醒的原因：'away'（离开电脑）/ 'busy'（开会、全屏）/ None"""
    if idle_seconds() >= IDLE_MIN * 60:
        return "away"
    if user_busy():
        return "busy"
    return None


# ============ 统计 ============
def streak_before_today():
    """今天之前连续达标的工作日天数（周末、点了「今天休息」的日子跳过）"""
    hist = {h.get("date"): h for h in load_history(HISTORY_KEEP_DAYS)}
    day = dt.date.today() - dt.timedelta(days=1)
    count = 0
    for _ in range(HISTORY_KEEP_DAYS):
        h = hist.get(day.isoformat())
        if day.weekday() not in WORKDAYS or (h and h.get("day_off")):
            day -= dt.timedelta(days=1)
            continue
        if not h or h.get("drunk", 0) < h.get("total", TOTAL_WATER_ML):
            break
        count += 1
        day -= dt.timedelta(days=1)
    return count


def frequent_amounts(exclude=(), days=14, k=3):
    """最近 days 天最常记的水量（排除已经单独列出的档位）"""
    from collections import Counter
    c = Counter()
    for h in load_history(days):
        for lg in h.get("logs") or []:
            if lg.get("kind", "water") == "water":
                c[int(lg.get("raw", lg.get("amount", 0)))] += 1
    return [a for a, _ in c.most_common() if a > 0 and a not in exclude][:k]


def week_summary(week_start):
    """某周（周一起）的小结：(达标天数, 记录工作日数, 日均 ml)"""
    hist = {h.get("date"): h for h in load_history(21)}
    met = days = ml = 0
    for i in range(7):
        day = week_start + dt.timedelta(days=i)
        h = hist.get(day.isoformat())
        if not h or day.weekday() not in WORKDAYS or h.get("day_off"):
            continue
        days += 1
        ml += h.get("drunk", 0)
        if h.get("drunk", 0) >= h.get("total", TOTAL_WATER_ML):
            met += 1
    return met, days, (ml // days if days else 0)


def export_csv(today_data):
    """导出全部记录为 CSV（Excel 直接能开），返回文件路径"""
    import csv
    rows = []
    days = load_history(HISTORY_KEEP_DAYS)
    if today_data:
        days = [h for h in days if h.get("date") != today_data.get("date")]
        days.append(today_data)
    for h in days:
        for lg in h.get("logs") or []:
            rows.append([h.get("date"), lg.get("time"),
                         KIND_NAMES.get(lg.get("kind", "water"), ""),
                         lg.get("raw", lg.get("amount", 0)),
                         lg.get("amount", 0), h.get("total")])
    desk = Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Desktop"
    out_dir = desk if desk.exists() else DATA_DIR
    path = out_dir / f"喝水记录_{dt.date.today():%Y%m%d}.csv"
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["日期", "时间", "饮品", "数量(ml)", "计入目标(ml)", "当日目标(ml)"])
        w.writerows(rows)
    return path


# ============ 带按钮的通知（可选依赖 windows-toasts）============
class ActionToaster:
    """
    Windows 原生 Toast，带「喝了 xx ml / 稍后」按钮，点了直接记录。
    pystray 自带的 notify 不支持按钮。没装 windows-toasts 时 ok=False，
    调用方退回普通通知。安装：pip install windows-toasts
    """

    def __init__(self, on_action):
        self.ok = False
        self.on_action = on_action
        try:
            from windows_toasts import (InteractableWindowsToaster, Toast,
                                        ToastButton)
            self._Toast, self._Button = Toast, ToastButton
            self._toaster = InteractableWindowsToaster("喝水提醒")
            self.ok = True
        except Exception as e:
            log_error(f"windows-toasts 不可用，退回普通通知: {e}")

    def show(self, title, body, buttons):
        if not self.ok:
            return False
        try:
            t = self._Toast([title, body])
            for label, arg in buttons:
                t.AddAction(self._Button(label, arg))

            def _activated(args):
                try:
                    self.on_action(getattr(args, "arguments", "") or "")
                except Exception as e:
                    log_error(f"toast action failed: {e}")

            t.on_activated = _activated
            self._toaster.show_toast(t)
            return True
        except Exception as e:
            log_error(f"toast show failed: {e}")
            return False


# ============ 全局快捷键 ============
def start_hotkey(on_hotkey):
    """Ctrl+Alt+W 记一杯。被别的程序占用时只记日志，不影响其他功能。"""
    if not HOTKEY_ENABLED:
        return

    def _run():
        u32 = ctypes.windll.user32
        MOD_ALT, MOD_CONTROL, MOD_NOREPEAT = 0x1, 0x2, 0x4000
        WM_HOTKEY = 0x0312
        if not u32.RegisterHotKey(None, 1, MOD_ALT | MOD_CONTROL | MOD_NOREPEAT,
                                  0x57):           # 'W'
            log_error("快捷键 Ctrl+Alt+W 注册失败（可能被其他程序占用）")
            return
        msg = wintypes.MSG()
        while u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == WM_HOTKEY:
                try:
                    on_hotkey()
                except Exception as e:
                    log_error(f"hotkey action failed: {e}")

    threading.Thread(target=_run, daemon=True, name="hotkey").start()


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

def welcome_text():
    days = "、".join("周" + "一二三四五六日"[i] for i in WORKDAYS) or "无"
    lunch = ("" if LUNCH_START == LUNCH_END else
             f"午休 {_hm_str(LUNCH_START)}-{_hm_str(LUNCH_END)} 不打扰，")
    return (
        "喝水提醒已启动。\n"
        "\n"
        "进度会常驻显示在任务栏右下角（像网速监控那样）：\n"
        "   点一下     —— 弹出菜单，记录喝水\n"
        "   按住拖动   —— 挪到你喜欢的位置（会自动记住）\n"
        "   右键       —— 同一个菜单\n"
        f"   Ctrl+Alt+W —— 任何时候一键记一杯（{CUP_ML} ml）\n"
        "\n"
        f"提醒：{days} {_hm_str(WORK_START)}-{_hm_str(WORK_END)} 之间，\n"
        "会按你的进度提醒喝水，通知里可以直接点「喝了」。\n"
        f"{lunch}下班后和休息日静默；离开电脑或全屏开会时先不打扰，\n"
        "回来后补一次。\n"
        "\n"
        "托盘里也有一个水滴图标（可能藏在 ▲ 展开箭头里），\n"
        "右键它可以做同样的操作，「设置」里能改目标和时间。\n"
        "\n"
        f"工作时段目标 {TOTAL_WATER_ML} ml，已自动开启开机自启。"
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
    _popup(welcome_text(), "喝水提醒 · 首次运行")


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
        apply_app_icon(self.tk_root)
        self.tk_root.title("喝水提醒内核")
        self.tk_root.withdraw()

        self.cfg = CFG               # 与托盘共用同一份配置（见 CFG 注释）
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
        self._rm = None                   # 进行中的 Tom 提醒（三段升级）
        self._rm_job = None
        self._rm_pulse_job = None
        self._slide_job = None
        self._float_save_job = None       # 位置保存的 after id
        self._float_anim_job = None       # 动画的 after id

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
            self._anim_forget()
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
                # Tom 的气泡：点一下就执行气泡上的动作（例如记一杯）
                if self._bubble_hit(x, y):
                    self._bubble_click(x, y)
                    continue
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
                if self._float_win is not None and self._hit_float(x, y):
                    # 右键 Tom：弹出和右下角托盘图标一模一样的菜单
                    if self._float_menu is not None:
                        self._close_float_menu()
                    self.show_tray_menu(x, y)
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
            if getattr(self, "_pour", None) is not None:
                return                      # 正在倒水：不拖动
            pt = wintypes.POINT()
            u32.GetCursorPos(ctypes.byref(pt))
            dx, dy = pt.x - d["sx"], pt.y - d["sy"]
            if (not d["moved"]
                    and abs(dx) <= self.DRAG_THRESHOLD
                    and abs(dy) <= self.DRAG_THRESHOLD):
                return                      # 手抖不算拖动
            if not d["moved"]:
                self._cancel_pour_hold()
            d["moved"] = True
            self._close_float_menu()        # 拖走时收起面板
            self._float_pos = [d["ox"] + dx, d["oy"] + dy]
            self.place_float()
            self._dangle(pt.x)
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
                    self._anim_watch_drunk()
                    self._check_tom_remind()
                    if not getattr(self, "_anim_running", False):
                        self._anim_prewarm_stage()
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
        return drunk, total, remain, pct

    def _next_remind_text(self):
        return next_remind_text(self.app.data)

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

    def show_quick_menu(self, x=None, y=None):
        """点击任务栏上的进度 -> 弹出可操作的快捷菜单"""
        try:
            drunk, total, remain, pct = self._status()
            d = self.app.data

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

            # ---- 最常用的三档：一杯 / 半杯 / 几口 ----
            half = max(SIP_ML, CUP_ML // 2 // 10 * 10)
            for label, amt in ((f"喝了一杯（{CUP_ML} ml）", CUP_ML),
                               (f"喝了半杯（{half} ml）", half),
                               (f"喝了几口（{SIP_ML} ml）", SIP_ML)):
                m.add_command(label=label,
                              command=lambda a=amt: self._defer(self._record, a))

            # ---- 其他水量：常用的排前面 ----
            more = self.tk.Menu(m, tearoff=0)
            fixed = {CUP_ML, half, SIP_ML}
            freq = self.app.freq_amounts(exclude=fixed)
            for amt in freq:
                more.add_command(label=f"喝 {amt} ml（常用）",
                                 command=lambda a=amt: self._defer(self._record, a))
            if freq:
                more.add_separator()
            for amt in QUICK_CUPS:
                if amt in fixed or amt in freq:
                    continue
                more.add_command(label=f"喝 {amt} ml",
                                 command=lambda a=amt: self._defer(self._record, a))
            more.add_command(label="自定义水量…",
                             command=lambda: self._defer(self._ask_amount))
            more.add_separator()
            for kind in ("tea", "coffee", "milk"):
                more.add_command(
                    label=f"喝了一杯{KIND_NAMES[kind]}（{CUP_ML} ml）",
                    command=lambda k=kind: self._defer(self._record, CUP_ML, k))
            m.add_cascade(label="其他水量 / 饮品", menu=more)

            # ---- 撤销上一次 ----
            logs = d.get("logs") or []
            if logs:
                last = logs[-1]
                m.add_command(
                    label=f"撤销上次（{log_label(last)} {last['time']}）",
                    command=lambda: self._defer(self._undo))
            else:
                m.add_command(label="撤销上次（暂无记录）", state="disabled")
            m.add_separator()

            # 曲线窗口也跑在主线程（TaskbarDisplay 自己的方法），
            # 这里必须用 _defer 转交，且直接调 _show_chart。
            m.add_command(label="查看今日记录（曲线）",
                          command=lambda: self._defer(self._show_chart))
            m.add_command(label="继续提醒" if d.get("paused") else "暂停提醒",
                          command=lambda: self._defer(self.app.toggle_pause))
            m.add_command(label="取消「今天休息」" if d.get("day_off")
                          else "今天休息（不提醒）",
                          command=lambda: self._defer(self.app.toggle_day_off))

            # ---- 不常用的收进「更多」 ----
            sub = self.tk.Menu(m, tearoff=0)
            sub.add_command(label="设置…",
                            command=lambda: self._defer(self._show_settings))
            sub.add_command(label="本月日历",
                            command=lambda: self._defer(self._show_month))
            sub.add_command(label="导出全部记录（CSV）",
                            command=lambda: self._defer(self.app.export))
            sub.add_command(
                label=("取消今天加量" if d.get("bonus") else
                       f"今天运动 / 很热：目标 +{BONUS_ML} ml"),
                command=lambda: self._defer(self.app.toggle_bonus))
            sub.add_separator()
            sub.add_command(label="隐藏任务栏显示",
                            command=lambda: self._defer(self._hide_self))
            sub.add_command(label="复位到任务栏",
                            command=lambda: self._defer(self._reset_pos))
            sub.add_command(label="显示自检（放大 3 秒）",
                            command=lambda: self._defer(self._selfcheck))
            sub.add_command(label="重置今日数据…",
                            command=lambda: self._defer(self.app.reset_today))
            m.add_cascade(label="更多", menu=sub)
            m.add_separator()
            m.add_command(label="退出",
                          command=lambda: self._defer(self.app.quit))

            self._popup_menu(m, x, y)
        except Exception as e:
            log_error(f"quick menu failed: {e}")

    def show_tray_menu(self, x=None, y=None):
        """把托盘的 pystray 菜单原样转成 Tk 菜单弹出（悬浮 Tom 右键用）。
        菜单内容只在 TrayApp.build_menu 维护一份，两处永远一致。"""
        try:
            menu = self.app.build_menu()
            icon = getattr(self.app, "icon", None)
            tk = self.tk

            def run(item):
                # pystray 的回调本来就在托盘线程里跑，这里也放到子线程，
                # 避免像「自定义水量…」这种等 Tk 结果的回调把主线程卡死
                threading.Thread(target=lambda: item(icon), daemon=True).start()

            def fill(tkm, pm):
                last_sep = True
                for it in pm.items:
                    if it is pystray.Menu.SEPARATOR or str(it.text).startswith("- "):
                        if not last_sep:
                            tkm.add_separator()
                            last_sep = True
                        continue
                    if not it.visible:
                        continue
                    label = str(it.text)
                    state = "normal" if it.enabled else "disabled"
                    if it.submenu:
                        sub = tk.Menu(tkm, tearoff=0)
                        try:
                            sub.configure(font=("微软雅黑", 10))
                        except Exception:
                            pass
                        fill(sub, it.submenu)
                        tkm.add_cascade(label=label, menu=sub, state=state)
                    elif it.checked is not None:
                        var = tk.BooleanVar(master=tkm, value=bool(it.checked))
                        tkm._vars = getattr(tkm, "_vars", []) + [var]
                        tkm.add_checkbutton(label=label, variable=var, state=state,
                                            command=lambda i=it: run(i))
                    else:
                        tkm.add_command(label=label, state=state,
                                        command=(lambda i=it: run(i)))
                    last_sep = False

            m = tk.Menu(self.root, tearoff=0)
            try:
                m.configure(font=("微软雅黑", 10))
            except Exception:
                pass
            fill(m, menu)
            self._popup_menu(m, x, y)
        except Exception as e:
            log_error(f"tray menu on float failed: {e}\n{traceback.format_exc()}")
            self.show_quick_menu(x, y)

    def _popup_menu(self, m, x=None, y=None):
        """
        菜单定位。

        任务栏在屏幕底部，所以菜单必须整体落在任务栏上方。
        注意：Windows 的原生弹出菜单在「给定位置放不下」时，会自己再往上
        翻一次；如果我们已经算到任务栏上沿、又让它顶到工作区之外，就会被
        二次上移，菜单飞到屏幕中间。所以这里的 y 要保证
        y + 菜单高度 <= 任务栏上沿，让系统不需要再做调整。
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

    def _record(self, amount, kind="water"):
        self.app.add(amount, kind)
        self.refresh()

    def _undo(self):
        last = self.app.undo_last()
        self.refresh()
        if last:
            self.app.notify("已撤销",
                            f"撤销了 {last['time']} 的 {log_label(last)}")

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

        var = tk.StringVar(value=str(CUP_ML))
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
            self._record_with_anim(v)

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
        sw = win.winfo_screenwidth()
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

    # ---------- 设置面板 ----------
    def _show_settings(self, first_run=False):
        """设置面板：目标、杯子、时段、星期、免打扰等。首次运行自动弹出。"""
        old = getattr(self, "_settings_win", None)
        if old is not None:
            try:
                old.deiconify()
                old.lift()
                old.focus_force()
                return
            except Exception:
                self._settings_win = None

        tk = self.tk
        st = current_settings()
        st["weight_kg"] = (CFG.get("settings") or {}).get("weight_kg")
        BG, CARD, FG, MUTED = CHART_BG, CHART_CARD, CHART_FG, CHART_MUTED
        font = ("微软雅黑", 10)

        win = tk.Toplevel()
        win.title("喝水提醒 · 设置" if not first_run else "欢迎！先花 10 秒设置一下")
        win.configure(bg=BG)
        win.attributes("-topmost", True)
        win.resizable(False, False)
        self._settings_win = win

        def _close():
            self._settings_win = None
            try:
                win.destroy()
            except Exception:
                pass
            try:
                self.root.after(2500, trim_memory)
            except Exception:
                pass

        win.protocol("WM_DELETE_WINDOW", _close)
        body = tk.Frame(win, bg=CARD)
        body.pack(fill="both", expand=True, padx=12, pady=12)

        if first_run:
            tk.Label(body, text="这些之后都能在菜单「更多 → 设置」里改。",
                     bg=CARD, fg=MUTED, font=("微软雅黑", 9)).grid(
                row=0, column=0, columnspan=4, sticky="w", padx=12, pady=(10, 0))

        vars_ = {}
        row = [1]

        def field(label, key, hint="", width=8):
            r = row[0]
            tk.Label(body, text=label, bg=CARD, fg=FG, font=font).grid(
                row=r, column=0, sticky="w", padx=(12, 8), pady=4)
            v = tk.StringVar(value="" if st.get(key) is None else str(st[key]))
            tk.Entry(body, textvariable=v, width=width, justify="center",
                     relief="flat", bg=BG, fg="#6FC3FF",
                     insertbackground="#6FC3FF", font=font).grid(
                row=r, column=1, sticky="w", pady=4)
            if hint:
                tk.Label(body, text=hint, bg=CARD, fg=MUTED,
                         font=("微软雅黑", 8)).grid(row=r, column=2, columnspan=2,
                                                  sticky="w", padx=8)
            vars_[key] = v
            row[0] += 1
            return v

        goal_v = field("工作时段目标（ml）", "goal_ml", "只算上班时间喝的")
        weight_v = field("体重（kg，可不填）", "weight_kg")
        est = tk.Label(body, text="", bg=CARD, fg=MUTED, font=("微软雅黑", 8))

        def _estimate():
            try:
                w = float(weight_v.get())
                assert 25 <= w <= 250
            except Exception:
                est.config(text="先填体重，例如 60")
                return
            day = int(round(w * 30 / 100.0) * 100)
            work = int(round(day * 0.6 / 100.0) * 100)
            goal_v.set(str(work))
            est.config(text=f"全天约 {day} ml，工作时段取六成 ≈ {work} ml")

        tk.Button(body, text="按体重估算", command=_estimate, relief="flat",
                  bg="#21262D", fg=FG, activebackground="#30363D",
                  font=("微软雅黑", 9), cursor="hand2").grid(
            row=row[0] - 1, column=2, sticky="w", padx=8)
        est.grid(row=row[0], column=0, columnspan=4, sticky="w", padx=12)
        row[0] += 1

        field("杯子容量（ml）", "cup_ml", "菜单和快捷键的「一杯」")
        field("上班时间", "work_start", "如 9:00")
        field("下班时间", "work_end", "如 18:30")
        field("午休开始", "lunch_start", "开始和结束相同 = 不午休")
        field("午休结束", "lunch_end")

        r = row[0]
        tk.Label(body, text="提醒的日子", bg=CARD, fg=FG, font=font).grid(
            row=r, column=0, sticky="w", padx=(12, 8), pady=4)
        days_f = tk.Frame(body, bg=CARD)
        days_f.grid(row=r, column=1, columnspan=3, sticky="w")
        day_vars = []
        for i, name in enumerate("一二三四五六日"):
            dv = tk.BooleanVar(value=i in st["workdays"])
            tk.Checkbutton(days_f, text=name, variable=dv, bg=CARD, fg=FG,
                           selectcolor=BG, activebackground=CARD,
                           activeforeground=FG, font=font).pack(side="left")
            day_vars.append(dv)
        row[0] += 1

        field("离开电脑多久不提醒（分钟）", "idle_min", "回来后补一次")
        field("每小时最多建议（ml）", "max_per_hour_ml", "超过就放慢提醒")
        field("单次最多建议（ml）", "max_per_remind_ml")
        field("「今天加量」加多少（ml）", "bonus_ml")

        other_v = tk.BooleanVar(value=st["count_other_drinks"])
        hot_v = tk.BooleanVar(value=st["hotkey_enabled"])
        for text, v in (("茶 / 咖啡 / 牛奶计入目标", other_v),
                        ("快捷键 Ctrl+Alt+W 记一杯（改动重启后生效）", hot_v)):
            tk.Checkbutton(body, text=text, variable=v, bg=CARD, fg=FG,
                           selectcolor=BG, activebackground=CARD,
                           activeforeground=FG, font=font).grid(
                row=row[0], column=0, columnspan=4, sticky="w", padx=8)
            row[0] += 1

        tip = tk.Label(body, text="", bg=CARD, fg=CHART_WARN, font=("微软雅黑", 9))
        tip.grid(row=row[0], column=0, columnspan=4, sticky="w", padx=12)
        row[0] += 1

        def _save():
            new = {k: v.get().strip() for k, v in vars_.items()}
            try:
                for k in ("goal_ml", "cup_ml", "idle_min", "max_per_hour_ml",
                          "max_per_remind_ml", "bonus_ml"):
                    new[k] = int(float(new[k]))
                new["weight_kg"] = float(new["weight_kg"]) if new["weight_kg"] else None
            except Exception:
                tip.config(text="数字格式不对，请检查一下")
                return
            for k in ("work_start", "work_end", "lunch_start", "lunch_end"):
                if _parse_hm(new[k], None) is None:
                    tip.config(text=f"时间格式应为 9:00 这样：{new[k]}")
                    return
            new["workdays"] = [i for i, dv in enumerate(day_vars) if dv.get()]
            new["count_other_drinks"] = bool(other_v.get())
            new["hotkey_enabled"] = bool(hot_v.get())
            save_settings(new)
            CFG["setup_done"] = True
            save_config(CFG)
            self.app.on_settings_changed()
            self._last_text = None
            self.refresh()
            _close()

        btns = tk.Frame(body, bg=CARD)
        btns.grid(row=row[0], column=0, columnspan=4, sticky="e", padx=12,
                  pady=(8, 12))
        tk.Button(btns, text="取消", command=_close, width=8, relief="flat",
                  bg="#21262D", fg="#C9D1D9", font=("微软雅黑", 9),
                  cursor="hand2").pack(side="right", padx=(8, 0))
        tk.Button(btns, text="保存", command=_save, width=8, relief="flat",
                  bg="#1F6FEB", fg="#FFFFFF", font=("微软雅黑", 9, "bold"),
                  cursor="hand2").pack(side="right")

        win.update_idletasks()
        w_, h_ = win.winfo_reqwidth(), win.winfo_reqheight()
        sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
        win.geometry(f"+{(sw - w_) // 2}+{max(20, (sh - h_) // 3)}")
        win.focus_force()

    # ---------- 本月日历 ----------
    def _show_month(self):
        """按月看每天的达标情况：绿 = 达标，蓝 = 过半，橙 = 不到一半"""
        old = getattr(self, "_month_win", None)
        if old is not None:
            try:
                old.deiconify()
                old.lift()
                return
            except Exception:
                self._month_win = None

        tk = self.tk
        win = tk.Toplevel()
        win.title("本月喝水日历")
        win.configure(bg=CHART_BG)
        win.attributes("-topmost", True)
        win.resizable(False, False)
        self._month_win = win

        def _close():
            self._month_win = None
            try:
                win.destroy()
            except Exception:
                pass

        win.protocol("WM_DELETE_WINDOW", _close)
        today = dt.date.today()
        state = {"y": today.year, "m": today.month}
        CELL, PADC = 58, 12

        head = tk.Frame(win, bg=CHART_BG)
        head.pack(fill="x", padx=PADC, pady=(10, 4))
        title = tk.Label(head, text="", bg=CHART_BG, fg=CHART_FG,
                         font=("微软雅黑", 12, "bold"))
        cv = tk.Canvas(win, width=CELL * 7, height=CELL * 6 + 24, bg=CHART_BG,
                       highlightthickness=0)
        foot = tk.Label(win, text="", bg=CHART_BG, fg=CHART_MUTED,
                        font=("微软雅黑", 9))

        def draw():
            y, m = state["y"], state["m"]
            title.config(text=f"{y} 年 {m} 月")
            hist = {h.get("date"): h for h in load_history(HISTORY_KEEP_DAYS)}
            hist[self.app.data.get("date")] = self.app.data
            cv.delete("all")
            for i, n in enumerate("一二三四五六日"):
                cv.create_text(i * CELL + CELL // 2, 10, text=n,
                               fill=CHART_MUTED, font=("微软雅黑", 9))
            first = dt.date(y, m, 1)
            nxt = dt.date(y + (m == 12), m % 12 + 1, 1)
            met = days = 0
            day = first
            while day < nxt:
                idx = first.weekday() + day.day - 1
                cx, cy = (idx % 7) * CELL, (idx // 7) * CELL + 24
                h = hist.get(day.isoformat())
                fill, txt = CHART_CARD, ""
                if h and not h.get("day_off"):
                    pct = h.get("drunk", 0) * 100 // max(1, h.get("total") or 1)
                    txt = f"{min(pct, 999)}%"
                    if pct >= 100:
                        fill = "#1F5130"
                        met += 1
                    elif pct >= 50:
                        fill = CHART_FILL
                    else:
                        fill = "#5A3A1E"
                    if day.weekday() in WORKDAYS:
                        days += 1
                elif day.weekday() not in WORKDAYS or (h and h.get("day_off")):
                    fill = CHART_BG
                cv.create_rectangle(cx + 3, cy + 3, cx + CELL - 3, cy + CELL - 3,
                                    fill=fill,
                                    outline=CHART_ACCENT if day == today else CHART_GRID)
                cv.create_text(cx + 10, cy + 13, text=str(day.day), anchor="w",
                               fill=CHART_FG, font=("微软雅黑", 9))
                if txt:
                    cv.create_text(cx + CELL // 2, cy + CELL - 16, text=txt,
                                   fill=CHART_FG, font=("微软雅黑", 8))
                day += dt.timedelta(days=1)
            foot.config(text=f"本月达标 {met} 天 / 有记录的工作日 {days} 天    "
                             f"当前连续达标 {self.app.streak()} 天")

        def shift(k):
            m = state["m"] + k
            state["y"] += (m - 1) // 12
            state["m"] = (m - 1) % 12 + 1
            draw()

        for text, k, side in (("◀", -1, "left"), ("▶", 1, "right")):
            tk.Button(head, text=text, command=lambda k=k: shift(k), relief="flat",
                      bg=CHART_CARD, fg=CHART_FG, activebackground=CHART_CARD_HI,
                      width=3, cursor="hand2").pack(side=side)
        title.pack(side="left", expand=True)
        cv.pack(padx=PADC)
        foot.pack(pady=(4, 12))
        draw()
        win.update_idletasks()
        w_, h_ = win.winfo_reqwidth(), win.winfo_reqheight()
        sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
        win.geometry(f"+{(sw - w_) // 2}+{max(20, (sh - h_) // 3)}")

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
            win.overrideredirect(True)
            win.configure(bg=self.TRANSPARENT_KEY)
            win.attributes("-topmost", True)
            # 点击不抢焦点（否则会把用户正在打字的窗口踢到后台）
            self._no_activate(win, topmost=True)

            c = tk.Canvas(win, bg=self.TRANSPARENT_KEY,
                          width=FLOAT_W, height=FLOAT_H,
                          highlightthickness=0, bd=0)
            c.pack(fill="both", expand=True)
            win.geometry(f"{FLOAT_W}x{FLOAT_H}+{(self._float_pos or [0, 0])[0]}"
                         f"+{(self._float_pos or [0, 0])[1]}")
            win.deiconify()

            # 抠图必须放在最末（和任务栏窗口同一条铁律：先建窗、后抠图）
            win.attributes("-transparentcolor", self.TRANSPARENT_KEY)
            win.update()

            self._float_win = win
            self._float_canvas = c
            # 位置兜底：没存过、或存到屏幕外，就放到主屏右下角往上一点
            if not self._float_pos_ok(self._float_pos):
                sw = win.winfo_screenwidth()
                sh = win.winfo_screenheight()
                self._float_pos = [sw - FLOAT_W - 40, sh - FLOAT_H - 120]
            self.place_float(force=True)
            self.refresh_float(force=True)
            self._anim_seen_drunk = self.app.data.get("drunk", 0)
            self.root.after(600, self._anim_prewarm)
            self._idle_schedule()
            self.root.after(300, self._float_hover_loop)
            if not self.cfg.get("float_demo_done"):
                self.root.after(1500, self._float_demo)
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
        return (x + FLOAT_W > vx + 24 and x < vx + vw - 24
                and y + FLOAT_H > vy + 24 and y < vy + vh - 24)

    def place_float(self, force=False):
        """把悬浮窗摆到 _float_pos（屏幕坐标）"""
        if self._float_win is None:
            return
        if not self._float_pos_ok(self._float_pos):
            return
        try:
            x, y = int(self._float_pos[0]), int(self._float_pos[1])
            self._float_win.geometry(f"{FLOAT_W}x{FLOAT_H}+{x}+{y}")
            if force:
                self._float_win.update_idletasks()
            self._place_bubble()
        except Exception as e:
            log_error(f"place float failed: {e}")

    def _float_avatar(self):
        """悬浮窗用的 PhotoImage：按当前阶段现渲染一张（尺寸独立于任务栏）"""
        key = self._avatar_key()
        if self._float_last_key == key and self._float_av is not None:
            return self._float_av
        try:
            src = self._avatar_pil(key)
            if src is None:
                self._float_av = None
                self._float_last_key = key
                return None
            self._float_av = self.tk.PhotoImage(
                data=tom_photo_bytes(src, FLOAT_AV_PX), master=self._float_win)
            self._float_last_key = key
            return self._float_av
        except Exception as e:
            log_error(f"float avatar failed: {e}")
            self._float_av = None
            return None

    def refresh_float(self, force=False):
        """重画悬浮窗（Tom + 当前进度）。签名没变就跳过，避免无谓重绘。"""
        w = self._float_win
        if w is None or self._float_canvas is None:
            return
        if getattr(self, "_anim_running", False) or getattr(self, "_pour", None):
            return                      # 动画 / 倒水中不重画，结束会 force 一次
        try:
            drunk, total, remain, pct = self._status()
            hover = bool(getattr(self, "_float_hover", False))
            mood = self._float_mood(drunk, total, pct)
            rmd = self._remind_active()
            sig = f"{self._avatar_key()}|{pct}|{hover}|{mood}|{rmd}"
            if not force and sig == getattr(self, "_float_sig", None):
                return
            self._float_sig = sig
            c = self._float_canvas
            c.delete("all")
            av = self._float_avatar()
            cx, cy = TOM_CX, TOM_CY
            if av is not None:
                # 记录 item id，动画时改坐标用
                self._float_av_item = c.create_image(cx, cy, image=av)
            else:
                # 素材缺失的兜底：画个圆 + 百分比，至少还有信息量
                self._float_av_item = c.create_oval(
                    cx - 28, cy - 28, cx + 28, cy + 28,
                    fill="#1F6FEB", outline="")
                c.create_text(cx, cy, text=f"{pct}%", fill="#FFFFFF",
                              font=("微软雅黑", 14, "bold"))
            # Tom 下方：进度条
            bar_w = 68
            x0 = (FLOAT_W - bar_w) // 2
            y0 = FLOAT_BAR_Y
            c.create_rectangle(x0, y0, x0 + bar_w, y0 + 5,
                               fill="#30363D", outline="")
            fill_w = int(bar_w * pct / 100)
            if fill_w > 0:
                c.create_rectangle(x0, y0, x0 + fill_w, y0 + 5,
                                   fill=REMIND_COLOR if rmd else self._bar_color(pct),
                               outline="")
            # 进度条下方：百分比，悬停时换成具体毫升数（带底色，不压脸）
            label = f"{drunk} / {total} ml" if hover else f"{pct}%"
            canvas_pill(c, cx, FLOAT_LABEL_Y, label)
            top = TOM_TOP
            if mood == "behind" and self._avatar_key() != "s1":
                # 落后进度：头顶一滴汗
                sx, sy = cx + 22, top + 10
                c.create_polygon(sx, sy - 7, sx - 4, sy, sx + 4, sy,
                                 fill="#62A8F0", outline="")
                c.create_oval(sx - 4, sy - 3, sx + 4, sy + 5,
                              fill="#62A8F0", outline="")
            # （达标图本身带小爱心，不再额外画星星）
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
            my = fy + (fh - mh) // 2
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
        """记账 + 播完整喝水动作（表情按记账前后的进度过渡）"""
        try:
            before_key = self._avatar_key()
            _, _, _, pct_before = self._status()
            self._record(amount)
            drunk, _, _, pct_after = self._status()
            self._anim_seen_drunk = drunk
        except Exception as e:
            log_error(f"float record failed: {e}")
            return
        self._play_drink_anim(amount, before_key,
                              reached=pct_before < 100 <= pct_after)

    # ---------- 动画：素材缓存 ----------
    def _anim_reset_cache(self):
        self._anim_stop()
        self._anim_cache = {}
        self._anim_cache_owner = None
        self._anim_prewarm_q = []
        self._anim_warm_key = None

    def _anim_forget(self):
        """root 被销毁重建时调用：旧 after 已全部作废，只清状态不碰旧控件"""
        self._anim_running = False
        self._anim_job = None
        self._anim_item = None
        self._idle_job = None
        self._float_anim_job = None
        self._anim_cache = {}
        self._anim_cache_owner = None
        self._anim_prewarm_q = []
        self._anim_warm_key = None
        self._hires_timer(False)
        self._pour = None
        self._pour_job = None
        self._bubble = None
        self._bubble_job = None
        self._nag_job = None
        self._slide_job = None
        self._rm_job = None
        self._rm_pulse_job = None
        rm = getattr(self, "_rm", None)
        self._rm = None
        if rm is not None and rm.get("home") is not None:
            self._float_pos = list(rm["home"])   # 重建时直接回原位

    def _anim_ready(self):
        """缓存跟着悬浮窗走：窗口重建后旧 PhotoImage 作废，重新来"""
        w = self._float_win
        if w is None:
            return False
        owner = id(w)
        if getattr(self, "_anim_cache_owner", None) != owner:
            self._anim_cache = {}
            self._anim_cache_owner = owner
        return True

    def _anim_pil_key(self, i):
        """第 i 张关键帧缩放到悬浮窗尺寸后的 PIL 图（模块级原图只缩一次）"""
        cache = self.__dict__.setdefault("_anim_pil_cache", {})
        k = (i, FLOAT_AV_PX)
        if k not in cache:
            frames = tom_drink_frames()
            cache[k] = resize_rgba(frames[i], (FLOAT_AV_PX, FLOAT_AV_PX))
        return cache[k]

    def _anim_pil_stage(self, key):
        src = self._avatar_pil(key)
        if src is None:
            return None
        return resize_rgba(src, (FLOAT_AV_PX, FLOAT_AV_PX))

    def _anim_photo(self, ck, make):
        """取（或现做）一张 PhotoImage。ck 是缓存键，make() 返回 PIL 图"""
        if not self._anim_ready():
            return None
        ph = self._anim_cache.get(ck)
        if ph is None:
            im = make()
            if im is None:
                return None
            ph = _photo_from_pil(self.tk, im, self._float_win)
            self._anim_cache[ck] = ph
        return ph

    def _anim_key_photo(self, i):
        return self._anim_photo(("k", i), lambda: self._anim_pil_key(i))

    def _anim_tween_photo(self, i, j, n):
        """关键帧 i → j 的第 n 张补间（n 从 1 到 ANIM_TWEENS）。
        优先用光流中间帧（真动作），没有就叠化。"""
        t = n / (ANIM_TWEENS + 1)

        def make():
            mid = tom_drink_mid(i + 1, j + 1, n)
            if mid is not None:
                return resize_rgba(mid, (FLOAT_AV_PX, FLOAT_AV_PX))
            return blend_rgba(self._anim_pil_key(i), self._anim_pil_key(j),
                              _ease_in_out(t))
        return self._anim_photo(("x", i, j, n), make)

    def _anim_stage_photo(self, key, sx=1.0, sy=1.0):
        """当前表情的挤压/拉伸版（贴底缩放，脚不离地）"""
        def make():
            im = self._anim_pil_stage(key)
            if im is None:
                return None
            if sx == 1.0 and sy == 1.0:
                return im
            return resize_rgba(im, (max(1, round(FLOAT_AV_PX * sx)),
                                    max(1, round(FLOAT_AV_PX * sy))))
        return self._anim_photo(("s", key, sx, sy), make)

    def _anim_mix_photo(self, key, i, n, to_stage):
        """表情 ↔ 关键帧 i 之间的叠化（起手和收尾用）"""
        t = n / (ANIM_TWEENS + 1)

        def make():
            s = self._anim_pil_stage(key)
            if s is None:
                return None
            k = self._anim_pil_key(i)
            a, b = (k, s) if to_stage else (s, k)
            return blend_rgba(a, b, _ease_in_out(t))
        return self._anim_photo(("m", key, i, n, to_stage), make)

    def _anim_prewarm(self):
        """建窗后分批预渲染关键帧和补间，每批几张，不卡界面"""
        if self._float_win is None or tom_drink_frames() is None:
            return
        if not getattr(self, "_anim_prewarm_q", None):
            q = [("k", i) for i in range(8)]
            for i in range(7):
                for n in range(1, ANIM_TWEENS + 1):
                    q.append(("x", i, i + 1, n))
            q += [("x", 4, 5, n) for n in range(1, ANIM_TWEENS + 1)]
            q += [("x", 5, 4, n) for n in range(1, ANIM_TWEENS + 1)]
            q += self._anim_stage_jobs(self._avatar_key())
            self._anim_prewarm_q = q
        try:
            for _ in range(4):
                if not self._anim_prewarm_q:
                    log_error(f"喝水动画预渲染完成: {len(self._anim_cache)} 张")
                    return
                it = self._anim_prewarm_q.pop(0)
                if it[0] == "k":
                    self._anim_key_photo(it[1])
                elif it[0] == "s":
                    self._anim_stage_photo(it[1], it[2], it[3])
                elif it[0] == "m":
                    self._anim_mix_photo(it[1], it[2], it[3], it[4])
                else:
                    self._anim_tween_photo(it[1], it[2], it[3])
            self.root.after(20, self._anim_prewarm)
        except Exception as e:
            log_error(f"anim prewarm failed: {e}")

    def _anim_stage_jobs(self, key):
        """当前表情要用到的挤压/拉伸图和叠化图（表情变了就补一批）"""
        if not key or self._avatar_pil(key) is None:
            return []
        q = [("s", key, sx, sy) for sx, sy in (
            (1.0, 1.0), (1.03, 0.95), (1.06, 0.90), (0.97, 1.05), (1.06, 0.92),
            (0.98, 1.03), (1.05, 0.93), (0.97, 1.04), (1.04, 0.95),
            (1.05, 0.94), (1.07, 0.91))]
        for n in range(1, ANIM_TWEENS + 1):
            q.append(("m", key, 0, n, False))
            q.append(("m", key, 7, n, True))
        return q

    def _anim_prewarm_stage(self):
        """表情切换后（例如进度跨档），后台补渲染新表情的动画图"""
        key = self._avatar_key()
        if not key or key == getattr(self, "_anim_warm_key", None):
            return
        self._anim_warm_key = key
        q = getattr(self, "_anim_prewarm_q", None) or []
        idle = not q
        self._anim_prewarm_q = q + self._anim_stage_jobs(key)
        if idle and self._anim_prewarm_q:
            self.root.after(50, self._anim_prewarm)

    # ---------- 动画：时间轴 ----------
    def _anim_timeline(self, amount, before_key, after_key, reached):
        """
        生成整段表演：[(photo, 时长ms, dx, dy), ...]

        起势（缩一下→弹起）→ 叠化到端杯 → 看杯子 → 仰头喝（量大就多喝几口
        并晃一晃）→ 放杯满足 → 跳一下 → 叠化回新表情 → 落地挤压
        → 达标再蹦两下。
        """
        segs = []
        K = self._anim_key_photo
        S = self._anim_stage_photo

        def add(ph, ms, dx=0, dy=0):
            if ph is not None and ms > 0:
                segs.append((ph, int(ms), dx, dy))

        def cross(i, j, dy=0):
            for n in range(1, ANIM_TWEENS + 1):
                add(self._anim_tween_photo(i, j, n), ANIM_TWEEN_MS, 0, dy)

        sip = amount <= 50
        gulp = amount > 250
        speed = 0.8 if sip else 1.0

        # 1) 起势：先压扁蓄力，再拉长弹起一点
        add(S(before_key, 1.03, 0.95), 55)
        add(S(before_key, 1.06, 0.90), 65)
        # 弹起的半空中换成端杯画面：两套画风不同，放在动作中间换不显突兀
        add(S(before_key, 0.97, 1.05), 50, 0, -3)
        rise = [-4, -4, -3]
        for n in range(1, ANIM_TWEENS + 1):
            add(self._anim_mix_photo(before_key, 0, n, False), ANIM_TWEEN_MS,
                0, rise[min(n - 1, len(rise) - 1)])
        add(K(0), 40, 0, -2)
        add(K(0), 40, 0, -1)

        # 2) 端杯、看杯子
        rhythm = [90, 140, 100, 120]           # drink_1..4，第 2 帧多看一眼
        for i, ms in enumerate(rhythm):
            add(K(i), ms * speed)
            cross(i, i + 1)

        # 3) 仰头喝：drink_5 ↔ drink_6，量越大喝越多口
        gulps = 1 if sip else (3 if gulp else 2)
        for g in range(gulps):
            add(K(4), 120 if g else 160)
            cross(4, 5)
            if gulp:
                # 大口：仰着头晃两下
                for dx in (-1, 1, -1, 1):
                    add(K(5), 55, dx, 0)
            else:
                add(K(5), 200 if not sip else 140)
            if g < gulps - 1:
                cross(5, 4)
        cross(5, 6)

        # 4) 放杯、满足，跳一下
        add(K(6), 170)
        cross(6, 7)
        add(K(7), 260)

        # 5) 开心地跳起来，在空中叠化回新表情，落地挤压回弹
        add(K(7), 40, 0, -2)
        add(K(7), 40, 0, -4)
        peak = [-5, -6, -5]
        for n in range(1, ANIM_TWEENS + 1):
            add(self._anim_mix_photo(after_key, 7, n, True), ANIM_TWEEN_MS + 6,
                0, peak[min(n - 1, len(peak) - 1)])
        add(S(after_key), 40, 0, -4)
        add(S(after_key), 40, 0, -2)
        add(S(after_key, 1.06, 0.92), 60)
        add(S(after_key, 0.98, 1.03), 60)
        add(S(after_key), 40)

        # 6) 达标：连蹦两下
        if reached and self._anim_level() != "quiet":
            for _ in range(2):
                add(S(after_key, 1.05, 0.93), 55)
                for f in range(7):
                    dy = -round(9 * math.sin(math.pi * (f + 1) / 8))
                    add(S(after_key, 0.97, 1.04) if f < 2 else S(after_key), 38, 0, dy)
            add(S(after_key, 1.04, 0.95), 60)
            add(S(after_key), 80)
        return segs

    def _play_drink_anim(self, amount=200, before_key=None, reached=False):
        """播放喝水动作。素材不全时退回简易「上下晃」版"""
        c = self._float_canvas
        if c is None or self._float_win is None:
            return
        after_key = self._avatar_key()
        before_key = before_key or after_key
        try:
            if tom_drink_frames() is None or self._avatar_pil(after_key) is None:
                self._nudge([(0, -6, 90), (0, 0, 90), (0, -6, 90), (0, 0, 90)])
                return
            segs = self._anim_timeline(amount, before_key, after_key, reached)
        except Exception as e:
            log_error(f"build drink anim failed: {e}")
            return
        self._anim_float_text(f"+{int(amount)} ml" if not reached else "达标！",
                              delay=900)
        lvl = self._anim_level()
        burp = 0 if lvl == "quiet" or amount <= 50 else (1.0 if lvl == "lively" else 0.5)
        if random.random() < burp:
            total_ms = sum(sg[1] for sg in segs)
            self._anim_float_text("嗝~", delay=max(0, total_ms - 250),
                                  color="#8B949E")
        self._anim_play(segs)
        if self._remind_active():        # 提醒期间喝了：收起提醒、庆祝、回原位
            self._remind_end(drank=True)

    # ---------- 动画：播放器 ----------
    def _anim_play(self, segs):
        """按真实时间取帧播放 segs。播放期间隐藏常规头像，播完重画"""
        self._anim_stop()
        c = self._float_canvas
        if c is None or not segs:
            return
        try:
            item = getattr(self, "_float_av_item", None)
            if item is not None:
                c.itemconfigure(item, state="hidden")
            self._anim_item = c.create_image(0, 0, anchor="s",
                                             image=segs[0][0])
            ends, acc = [], 0
            for s in segs:
                acc += s[1]
                ends.append(acc)
            self._anim_segs = segs
            self._anim_ends = ends
            self._anim_last = None
            self._anim_t0 = time.perf_counter()
            self._anim_running = True
            self._hires_timer(True)
            self._anim_step()
        except Exception as e:
            log_error(f"anim play failed: {e}")
            self._anim_stop()

    def _anim_step(self):
        self._anim_job = None
        if not getattr(self, "_anim_running", False):
            return
        c = self._float_canvas
        if c is None:
            self._anim_stop()
            return
        el = (time.perf_counter() - self._anim_t0) * 1000
        ends = self._anim_ends
        if el >= ends[-1]:
            self._anim_stop()
            return
        # 二分找当前段：卡顿时自动跳过已过期的帧
        lo, hi = 0, len(ends) - 1
        while lo < hi:
            mid = (lo + hi) // 2
            if ends[mid] <= el:
                lo = mid + 1
            else:
                hi = mid
        ph, ms, dx, dy = self._anim_segs[lo]
        # 位移在相邻两段之间按时间线性过渡：蹦跳、晃动不再一格一格地跳，
        # 每个心跳（约 60 fps）都挪到当下该在的位置
        if lo + 1 < len(ends) and ms > 0:
            _p, _m, ndx, ndy = self._anim_segs[lo + 1]
            if (ndx, ndy) != (dx, dy):
                f = 1.0 - (ends[lo] - el) / ms
                f = min(1.0, max(0.0, f))
                dx = round(dx + (ndx - dx) * f)
                dy = round(dy + (ndy - dy) * f)
        sig = (lo, dx, dy)
        if sig != self._anim_last:
            self._anim_last = sig
            try:
                bx = TOM_CX + dx
                by = TOM_BOTTOM + dy
                c.itemconfigure(self._anim_item, image=ph)
                c.coords(self._anim_item, bx, by)
            except Exception:
                self._anim_stop()
                return
        try:
            self._anim_job = self.root.after(ANIM_TICK_MS, self._anim_step)
        except Exception:
            self._anim_stop()

    def _hires_timer(self, on):
        """
        播动画时把 Windows 计时器精度临时调到 1 ms。默认约 15.6 ms，
        after(15) 实际会在 15/31 ms 之间抖动，补间帧忽长忽短就显得一顿一顿。
        只在播放期间开启，播完立刻恢复，不影响待机耗电。
        """
        if bool(on) == bool(getattr(self, "_hires_on", False)):
            return
        try:
            wm = ctypes.windll.winmm
            (wm.timeBeginPeriod if on else wm.timeEndPeriod)(1)
            self._hires_on = bool(on)
        except Exception:
            self._hires_on = False

    def _anim_stop(self):
        """停止并复位（播完、关窗、被新动画打断都走这里）"""
        was = getattr(self, "_anim_running", False)
        self._anim_running = False
        self._hires_timer(False)
        job = getattr(self, "_anim_job", None)
        self._anim_job = None
        if job is not None:
            try:
                self.root.after_cancel(job)
            except Exception:
                pass
        c = self._float_canvas
        item = getattr(self, "_anim_item", None)
        self._anim_item = None
        if c is not None and item is not None:
            try:
                c.delete(item)
            except Exception:
                pass
        if was and self._float_win is not None:
            self.refresh_float(force=True)

    def _anim_float_text(self, text, delay=0, color="#58A6FF"):
        """「+200 ml」小字从 Tom 头顶缓缓飘起然后消失"""
        c = self._float_canvas
        if c is None:
            return
        dur, rise = 1100, 6
        y0 = TOM_TOP - 9               # 顶部那一条，在 Tom 头顶之上

        def start():
            if self._float_canvas is None:
                return
            tag = f"ft{id(text)}{time.perf_counter()}"
            try:
                canvas_pill(c, TOM_CX, y0, text, fg=color, size=8, tag=tag)
            except Exception:
                return
            t0 = time.perf_counter()
            state = {"y": 0}

            def step():
                if self._float_canvas is None:
                    return
                t = (time.perf_counter() - t0) * 1000 / dur
                try:
                    if t >= 1:
                        c.delete(tag)
                        return
                    off = -round(rise * _ease_out(t))
                    if off != state["y"]:
                        c.move(tag, 0, off - state["y"])
                        state["y"] = off
                    c.tag_raise(tag)
                    self.root.after(ANIM_TICK_MS, step)
                except Exception:
                    pass
            step()
        try:
            self.root.after(max(0, int(delay)), start)
        except Exception:
            pass

    def _nudge(self, steps):
        """只平移常规头像的轻量小动作：[(dx, dy, ms), ...]，结束一定回正中"""
        c = self._float_canvas
        item = getattr(self, "_float_av_item", None)
        if c is None or item is None:
            return
        cx, cy = TOM_CX, TOM_CY

        def run(i):
            self._float_anim_job = None
            if self._float_canvas is None or getattr(self, "_anim_running", False):
                return
            try:
                if i >= len(steps):
                    c.coords(item, cx, cy)
                    return
                dx, dy, ms = steps[i]
                c.coords(item, cx + dx, cy + dy)
                self._float_anim_job = self.root.after(ms, lambda: run(i + 1))
            except Exception:
                pass
        run(0)

    # ---------- 动画：待机 ----------
    def _idle_schedule(self):
        try:
            if getattr(self, "_idle_job", None) is not None:
                self.root.after_cancel(self._idle_job)
        except Exception:
            pass
        self._idle_job = None
        if self._float_win is None:
            return
        try:
            lo, hi = ((1600, 3000) if self._anim_level() == "lively"
                      else (IDLE_MIN_MS, IDLE_MAX_MS))
            self._idle_job = self.root.after(random.randint(lo, hi),
                                             self._idle_tick)
        except Exception:
            pass

    def _idle_tick(self):
        """待机小动作：呼吸起伏；口渴时偶尔摇头；午休慢慢打呼"""
        self._idle_job = None
        if self._float_win is None:
            return
        try:
            busy = (getattr(self, "_anim_running", False)
                    or getattr(self, "_pour", None) is not None
                    or self._float_drag is not None
                    or self._float_menu is not None
                    or self._anim_level() == "quiet")
            if not busy:
                key = self._avatar_key() or ""
                if key.endswith("-gray"):
                    pass                        # 暂停：安静不动
                elif key == "sleep":
                    self._nudge([(0, 1, 500), (0, 2, 700), (0, 1, 500)])
                elif key == "s1" and random.random() < 0.35:
                    self._nudge([(-2, 0, 60), (2, 0, 60), (-2, 0, 60),
                                 (2, 0, 60), (0, 0, 60)])
                elif key == "s4" and random.random() < 0.25:
                    self._nudge([(0, -2, 70), (0, -3, 70), (0, -2, 70),
                                 (0, 0, 70)])
                else:
                    self._nudge([(0, -1, 380), (0, 0, 420)])
        except Exception as e:
            log_error(f"idle tick failed: {e}")
        self._idle_schedule()

    def _anim_watch_drunk(self):
        """托盘菜单、快捷键、通知按钮记的水也让 Tom 喝一下（每秒巡检时调用）"""
        try:
            drunk = self.app.data.get("drunk", 0)
            seen = getattr(self, "_anim_seen_drunk", None)
            self._anim_seen_drunk = drunk
            if seen is None or drunk <= seen:
                return
            if getattr(self, "_anim_running", False):
                self._remind_end(drank=True)
                return
            pct = self._status()[3]
            total = self._status()[1]
            pct_before = min(100, int(seen / total * 100)) if total else 0
            self._play_drink_anim(drunk - seen, None,
                                  reached=pct_before < 100 <= pct)
        except Exception as e:
            log_error(f"anim watch failed: {e}")

    def _toggle_float(self):
        """托盘菜单里开关悬浮窗"""
        self._float_enabled = not self._float_enabled
        self.cfg["float_enabled"] = self._float_enabled
        save_config(self.cfg)
        if self._float_enabled:
            self._build_float_window()
        else:
            self._close_float_menu()
            rm = self._rm
            if rm is not None and rm.get("home") is not None:
                self._float_pos = list(rm["home"])
            self._remind_end(go_home=False)
            self._float_slide_stop()
            self._hide_bubble()
            self._pour = None
            self._anim_reset_cache()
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
                        "按住 Tom 倒水（最多 100 ml），右键打开菜单，单击戳戳他"
                        if self._float_enabled else "")

    def _float_on_press(self, x, y):
        """悬浮窗上的按下：准备拖动"""
        r = self._float_geom()
        if r is None:
            return
        self._float_drag = {"sx": x, "sy": y,
                            "ox": int(self._float_pos[0]),
                            "oy": int(self._float_pos[1]), "moved": False,
                            "seen": time.time()}
        # 按住不动超过 POUR_HOLD_MS 就开始倒水
        self._cancel_pour_hold()
        try:
            self._pour_job = self.root.after(POUR_HOLD_MS, self._pour_begin)
        except Exception:
            self._pour_job = None

    def _float_on_motion(self, x, y):
        """拖动中"""
        d = self._float_drag
        if d is None:
            return
        dx, dy = x - d["sx"], y - d["sy"]
        if not d["moved"] and max(abs(dx), abs(dy)) < self.DRAG_THRESHOLD:
            return
        d["moved"] = True
        self._close_float_menu()        # 拖走时收起面板，免得跟跑
        self._float_pos = [d["ox"] + dx, d["oy"] + dy]
        self.place_float()

    def _float_on_release(self, x=None, y=None):
        """
        松手：倒水中就收尾记录；没拖动是单击 -> 戳 Tom；拖动过就落地并记住位置。

        ★ 双保险：轮询（_track_float_drag）是主路径，能实时跟手；但它依赖
        GetAsyncKeyState，而**外部进程用 mouse_event 注入的点击不一定更新
        该状态**（实测：程序自己测时能跟手，脚本注入时读不到按下）。
        所以这里再用「抬起坐标 - 按下坐标」兜一次：只要位移过阈值就认定
        是拖动，并按抬起点落位。两条路径互补，任何一条可用都能拖。
        """
        self._cancel_pour_hold()
        d = self._float_drag
        self._float_drag = None
        if getattr(self, "_pour", None) is not None:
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
            self._anim_land()
        else:
            # 单击：有面板就收起，没有就「戳」一下 Tom
            if self._float_menu is not None:
                self._close_float_menu()
            else:
                self._poke()

    # ---------- Tom：动画强度 / 心情 ----------
    def _anim_level(self):
        lv = self.cfg.get("anim_level", "normal")
        return lv if lv in ANIM_LEVELS else "normal"

    @staticmethod
    def _bar_color(pct):
        col = BAR_COLORS[0][1]
        for th, c in BAR_COLORS:
            if pct >= th:
                col = c
        return col

    def _float_mood(self, drunk, total, pct):
        """'done' 已达标 / 'behind' 明显落后于该有的进度 / '' 正常"""
        try:
            if pct >= 100:
                return "done"
            now = dt.datetime.now()
            if not is_workday(self.app.data, now) or self.app.data.get("paused"):
                return ""
            ws, we = work_window(now)
            if not (ws <= now <= we) or is_lunch(now):
                return ""
            ratio = min(1.0, effective_elapsed_min(now, ws) / effective_total_min(now))
            expected = total * ratio
            if drunk < expected - max(200, total * 0.15):
                return "behind"
        except Exception:
            pass
        return ""

    # ---------- Tom：戳一下 / 拖拽 / 落地 ----------
    def _poke(self):
        """单击 Tom：随机一个小反应"""
        if getattr(self, "_anim_running", False):
            return
        key = self._avatar_key()
        if not key or self._avatar_pil(key) is None:
            self._nudge([(0, -5, 70), (0, 0, 70)])
            return
        S = self._anim_stage_photo
        lvl = self._anim_level()
        choices = ["hop", "wiggle"]
        if lvl != "quiet":
            choices += ["meow"]
            if tom_drink_frames() is not None:
                choices += ["happy"]
        kind = random.choice(choices)
        segs = []

        def add(ph, ms, dx=0, dy=0):
            if ph is not None:
                segs.append((ph, int(ms), dx, dy))
        try:
            if kind in ("hop", "meow"):
                h = 4 if lvl == "quiet" else 8
                add(S(key, 1.05, 0.93), 60)
                for f in range(7):
                    dy = -round(h * math.sin(math.pi * (f + 1) / 8))
                    add(S(key, 0.97, 1.04) if f < 2 else S(key), 36, 0, dy)
                add(S(key, 1.05, 0.94), 55)
                add(S(key), 60)
                if kind == "meow":
                    self._anim_float_text(random.choice(["喵？", "干嘛~", "喝水了吗"]),
                                          color="#E6EDF3")
            elif kind == "wiggle":
                for dx in (-3, 3, -3, 3, -2, 2, 0):
                    add(S(key), 45, dx, 0)
            else:   # happy：叠化成星星眼，再叠化回来
                for n in range(1, ANIM_TWEENS + 1):
                    add(self._anim_mix_photo(key, 7, n, False), ANIM_TWEEN_MS)
                add(self._anim_key_photo(7), 650)
                for n in range(1, ANIM_TWEENS + 1):
                    add(self._anim_mix_photo(key, 7, n, True), ANIM_TWEEN_MS)
                add(S(key), 40)
            self._anim_play(segs)
        except Exception as e:
            log_error(f"poke failed: {e}")

    def _dangle(self, cursor_x):
        """拖着走的时候 Tom 往反方向甩一点，像被拎起来"""
        c = self._float_canvas
        item = getattr(self, "_float_av_item", None)
        if c is None or item is None or getattr(self, "_anim_running", False):
            return
        d = self._float_drag or {}
        last = d.get("lx", cursor_x)
        d["lx"] = cursor_x
        v = cursor_x - last
        sw = d.get("sw", 0.0) * 0.6 + max(-5, min(5, -v / 3)) * 0.4
        d["sw"] = sw
        try:
            c.coords(item, TOM_CX + round(sw), TOM_CY + 2)
        except Exception:
            pass

    def _anim_land(self):
        """拖完松手：落地压一下再回弹"""
        key = self._avatar_key()
        if not key or self._avatar_pil(key) is None:
            self.refresh_float(force=True)
            return
        S = self._anim_stage_photo
        self._anim_play([(S(key), 40, 0, -3), (S(key, 1.07, 0.91), 70, 0, 0),
                         (S(key, 0.97, 1.04), 60, 0, -1), (S(key), 50, 0, 0)])

    # ---------- Tom：按住倒水 ----------
    def _cancel_pour_hold(self):
        job = getattr(self, "_pour_job", None)
        self._pour_job = None
        if job is not None:
            try:
                self.root.after_cancel(job)
            except Exception:
                pass

    def _pour_begin(self):
        """按住满 POUR_HOLD_MS 且没拖动：进入倒水，水量随按住时间上涨"""
        self._pour_job = None
        d = self._float_drag
        c = self._float_canvas
        if d is None or d.get("moved") or c is None:
            return
        try:
            if not (ctypes.windll.user32.GetAsyncKeyState(0x01) & 0x8000):
                return
        except Exception:
            pass
        self._close_float_menu()
        self._anim_stop()
        try:
            item = getattr(self, "_float_av_item", None)
            if item is not None:
                c.itemconfigure(item, state="hidden")
            if tom_drink_frames() is not None:
                ph = self._anim_key_photo(1)            # 双手捧杯看着
            else:
                ph = self._anim_stage_photo(self._avatar_key())
            bx = TOM_CX
            by = TOM_BOTTOM
            tom = c.create_image(bx, by, anchor="s", image=ph) if ph else None
            gx0, gy0, gx1, gy1 = TOM_CX + 42, TOM_TOP + 6, TOM_CX + 48, TOM_BOTTOM
            track = c.create_rectangle(gx0, gy0, gx1, gy1, fill="#30363D",
                                       outline="#58A6FF")
            fill = c.create_rectangle(gx0 + 1, gy1, gx1 - 1, gy1,
                                      fill="#58A6FF", outline="")
            pill_bg, txt = canvas_pill(c, TOM_CX, TOM_TOP - 9, "+0 ml",
                                       fg="#58A6FF", size=9)
            self._pour = {"t0": time.perf_counter(), "ml": 0, "tom": tom,
                          "items": [tom, track, fill, txt, pill_bg], "fill": fill,
                          "txt": txt, "pill": pill_bg, "track": track, "g": (gx0, gy0, gx1, gy1), "f": 1}
            self._pour_tick()
        except Exception as e:
            log_error(f"pour begin failed: {e}")
            self._pour_cleanup()

    def _pour_ml_now(self):
        p = self._pour
        if not p:
            return 0
        el = max(0.0, time.perf_counter() - p["t0"])
        knee_t = POUR_KNEE_ML / POUR_FAST_RATE
        if el <= knee_t:
            raw = el * POUR_FAST_RATE
        else:
            raw = POUR_KNEE_ML + (el - knee_t) * POUR_SLOW_RATE
        ml = int(raw / POUR_STEP_ML) * POUR_STEP_ML
        return min(POUR_MAX_ML, ml)

    def _pour_tick(self):
        p = self._pour
        c = self._float_canvas
        if not p or c is None:
            return
        try:
            ml = self._pour_ml_now()
            p["ml"] = ml
            # 抬起事件丢了的兜底：左键松开超过 1.5 秒还没收尾，就自己收尾
            try:
                down = ctypes.windll.user32.GetAsyncKeyState(0x01) & 0x8000
            except Exception:
                down = True
            if down:
                p["up"] = None
            elif p.get("up") is None:
                p["up"] = time.time()
            elif time.time() - p["up"] > 1.5:
                self._float_drag = None
                self._pour_finish()
                return
            gx0, gy0, gx1, gy1 = p["g"]
            top = gy1 - (gy1 - gy0) * ml / POUR_MAX_ML
            c.coords(p["fill"], gx0 + 1, top, gx1 - 1, gy1)
            full = ml >= POUR_MAX_ML
            small = ml < POUR_MIN_ML
            label = "满了！" if full else f"+{ml} ml"
            if label != p.get("label"):
                p["label"] = label
                for it in (p["txt"], p["pill"]):
                    try:
                        c.delete(it)
                    except Exception:
                        pass
                p["pill"], p["txt"] = canvas_pill(
                    c, TOM_CX, TOM_TOP - 9, label, size=9,
                    fg=("#E3B341" if full else
                        "#8B949E" if small else "#58A6FF"))
                p["items"] = [p["tom"], p["track"], p["fill"], p["txt"], p["pill"]]
            # Tom 跟着节奏轻轻点头：捧杯 ↔ 低头看杯，每 0.5 秒换一次
            if p["tom"] is not None and tom_drink_frames() is not None:
                f = 1 + int((time.perf_counter() - p["t0"]) * 2) % 2
                if f != p["f"]:
                    p["f"] = f
                    c.itemconfigure(p["tom"], image=self._anim_key_photo(f))
            self.root.after(30, self._pour_tick)
        except Exception as e:
            log_error(f"pour tick failed: {e}")

    def _pour_cleanup(self):
        p = self._pour
        self._pour = None
        c = self._float_canvas
        if p and c is not None:
            for it in list(p["items"]) + [p.get("txt"), p.get("pill")]:
                try:
                    if it is not None:
                        c.delete(it)
                except Exception:
                    pass

    def _pour_finish(self):
        ml = self._pour_ml_now()
        self._pour_cleanup()
        if ml >= POUR_MIN_ML:
            self._record_with_anim(ml)
        else:
            self.refresh_float(force=True)
            if ml > 0:
                self._anim_float_text("太少，没记", color="#8B949E")

    # ---------- Tom：气泡（提醒 / 提示）----------
    def _show_bubble(self, text, secs=8, on_click=None, tag="hint",
                     buttons=None, accent=None):
        """Tom 头顶的小气泡（独立小窗，跟着 Tom 走）。
        buttons=[(文字, 回调), ...] 时在下面排一行按钮，点哪个执行哪个。"""
        self._hide_bubble()
        if self._float_win is None:
            return
        try:
            tk = self.tk
            b = tk.Toplevel(self.root)
            b.overrideredirect(True)
            b.attributes("-topmost", True)
            b.configure(bg=accent or "#2D333B")
            self._no_activate(b, topmost=True)
            lab = tk.Label(b, text=text, bg="#161B22", fg="#E6EDF3",
                           font=("微软雅黑", 9), justify="center",
                           padx=10, pady=6, wraplength=200)
            lab.pack(padx=1, pady=1)
            btns = []
            if buttons:
                row = tk.Frame(b, bg="#161B22")
                row.pack(padx=1, pady=(0, 1), fill="x")
                for i, (bt, fn) in enumerate(buttons):
                    primary = i == 0
                    bl = tk.Label(row, text=bt,
                                  bg="#1F6FEB" if primary else "#30363D",
                                  fg="#FFFFFF" if primary else "#C9D1D9",
                                  font=("微软雅黑", 8, "bold" if primary else "normal"),
                                  padx=8, pady=3)
                    bl.pack(side="left", padx=(6 if i == 0 else 4, 0), pady=(0, 6))
                    btns.append((bl, fn))
            elif on_click:
                tk.Label(b, text="点这里记录", bg="#161B22", fg="#58A6FF",
                         font=("微软雅黑", 8)).pack(padx=1, pady=(0, 4), fill="x")
            b.update_idletasks()
            self._bubble = {"win": b, "click": on_click, "tag": tag,
                            "buttons": btns}
            self._place_bubble()
            if secs:
                self._bubble_job = self.root.after(int(secs * 1000),
                                                   self._hide_bubble)
        except Exception as e:
            log_error(f"show bubble failed: {e}")
            self._bubble = None

    def _place_bubble(self):
        b = getattr(self, "_bubble", None)
        if not b or self._float_pos is None:
            return
        try:
            w = b["win"]
            bw, bh = w.winfo_reqwidth(), w.winfo_reqheight()
            fx, fy = int(self._float_pos[0]), int(self._float_pos[1])
            x = fx + (FLOAT_W - bw) // 2
            y = fy - bh - 2
            if y < 0:
                y = fy + FLOAT_H + 2
            w.geometry(f"+{max(0, x)}+{y}")
        except Exception:
            pass

    def _hide_bubble(self, tag=None):
        b = getattr(self, "_bubble", None)
        if not b or (tag is not None and b.get("tag") != tag):
            return
        self._bubble = None
        names = ("_bubble_job",) if self._remind_active() else ("_bubble_job", "_nag_job")
        for name in names:
            job = getattr(self, name, None)
            setattr(self, name, None)
            if job is not None:
                try:
                    self.root.after_cancel(job)
                except Exception:
                    pass
        try:
            b["win"].destroy()
        except Exception:
            pass

    def _bubble_hit(self, x, y):
        b = getattr(self, "_bubble", None)
        if not b:
            return False
        try:
            r = wintypes.RECT()
            if ctypes.windll.user32.GetWindowRect(int(b["win"].winfo_id()),
                                                  ctypes.byref(r)):
                return r.left <= x <= r.right and r.top <= y <= r.bottom
        except Exception:
            pass
        return False

    def _bubble_click(self, x=None, y=None):
        b = getattr(self, "_bubble", None)
        fn = b.get("click") if b else None
        if b and b.get("buttons"):
            fn = None                       # 有按钮时只认按钮，点空白处不算
            for bl, bfn in b["buttons"]:
                try:
                    r = wintypes.RECT()
                    if (x is not None and ctypes.windll.user32.GetWindowRect(
                            int(bl.winfo_id()), ctypes.byref(r))
                            and r.left - 2 <= x <= r.right + 2
                            and r.top - 2 <= y <= r.bottom + 2):
                        fn = bfn
                        break
                except Exception:
                    pass
            if fn is None:
                return
        self._hide_bubble()
        if fn:
            try:
                fn()
            except Exception as e:
                log_error(f"bubble click failed: {e}")

    def _check_tom_remind(self):
        """取走托盘线程留下的提醒请求，由 Tom 自己来提醒（三段升级）"""
        req = getattr(self.app, "tom_remind_req", None)
        if not req:
            return
        self.app.tom_remind_req = None
        title, sug = req
        prev = getattr(self, "_rm", None)
        home = prev.get("home") if prev else None   # 还在中间没回去：记住原位
        self._remind_end(go_home=False)
        self._rm = {"t0": time.time(), "title": title, "sug": int(sug),
                    "stage": 1, "home": home}
        self._remind_pulse()
        self._nag()
        try:
            self._rm_job = self.root.after(1000, self._remind_loop)
        except Exception:
            self._rm_job = None

    def _remind_active(self):
        return getattr(self, "_rm", None) is not None

    def _remind_loop(self):
        """每秒看一眼：到时间就升一级"""
        self._rm_job = None
        rm = getattr(self, "_rm", None)
        if rm is None or self._float_win is None:
            return
        el = time.time() - rm["t0"]
        try:
            if el >= REMIND_GIVEUP_S:
                self._remind_end()          # 一直没理：安静收起，回原位
                return
            if rm["stage"] < 2 and el >= REMIND_STAGE2_S:
                rm["stage"] = 2
                self._remind_bubble(random.choice(REMIND_LINES_2))
            if rm["stage"] < 3 and el >= REMIND_STAGE3_S:
                rm["stage"] = 3
                self._remind_bubble(random.choice(REMIND_LINES_3),
                                    accent=REMIND_COLOR)
                self._remind_come_over()
            # 气泡被别的提示顶掉了：补回来
            b = getattr(self, "_bubble", None)
            if rm["stage"] >= 2 and (not b or b.get("tag") != "remind"):
                if not getattr(self, "_pour", None) and not self._menu_open:
                    self._remind_bubble(random.choice(
                        REMIND_LINES_3 if rm["stage"] >= 3 else REMIND_LINES_2),
                        accent=REMIND_COLOR if rm["stage"] >= 3 else None)
            self._rm_job = self.root.after(1000, self._remind_loop)
        except Exception as e:
            log_error(f"remind loop failed: {e}")

    def _remind_bubble(self, line, accent=None):
        rm = getattr(self, "_rm", None)
        if rm is None:
            return
        sug = rm["sug"]
        self._show_bubble(
            f"{line}\n建议喝 {sug} ml", secs=0, tag="remind", accent=accent,
            buttons=[(f"+{sug} ml", lambda: self._record_with_anim(sug)),
                     ("稍后 10 分钟", self._remind_snooze)])
        # _show_bubble 会顺手取消 nag，重新挂上
        if getattr(self, "_nag_job", None) is None:
            try:
                self._nag_job = self.root.after(800, self._nag)
            except Exception:
                pass

    def _remind_snooze(self):
        """气泡上的「稍后 10 分钟」：不补系统通知，10 分钟后重来"""
        try:
            self.app._tom_pending = None
            self.app.on_toast_action("snooze:10")
        except Exception as e:
            log_error(f"remind snooze failed: {e}")
        self._remind_end()
        self._anim_float_text("好，10 分钟后", color="#8B949E")

    def _remind_end(self, drank=False, go_home=True):
        """结束提醒：收气泡、停光晕；跑到中间的话回原位；喝了就撒水花"""
        rm = getattr(self, "_rm", None)
        self._rm = None
        for name in ("_rm_job", "_rm_pulse_job"):
            job = getattr(self, name, None)
            setattr(self, name, None)
            if job is not None:
                try:
                    self.root.after_cancel(job)
                except Exception:
                    pass
        self._hide_bubble("remind")
        c = self._float_canvas
        if c is not None:
            try:
                c.delete("rmglow")
                c.delete("rmmark")
            except Exception:
                pass
        if rm is None:
            return
        self._float_sig = None              # 进度条颜色恢复
        if not getattr(self, "_anim_running", False):
            self.refresh_float(force=True)
        if drank:
            self._remind_celebrate()
        if go_home and rm.get("home") is not None:
            home = rm["home"]
            delay = 2600 if drank else 300  # 喝完先在原地庆祝一下再回去
            try:
                self.root.after(delay, lambda: self._float_slide(home))
            except Exception:
                pass

    def _remind_pulse(self):
        """提醒中：进度条外圈橙色光晕呼吸 + 头顶小「!」闪"""
        self._rm_pulse_job = None
        rm = getattr(self, "_rm", None)
        c = self._float_canvas
        if rm is None or c is None:
            return
        try:
            busy = getattr(self, "_anim_running", False) or getattr(self, "_pour", None)
            ph = (math.sin((time.time() - rm["t0"]) * math.pi * 1.2) + 1) / 2
            bar_w = 68
            x0 = (FLOAT_W - bar_w) // 2
            y0 = FLOAT_BAR_Y
            if not c.find_withtag("rmglow"):
                c.create_rectangle(x0 - 2, y0 - 2, x0 + bar_w + 2, y0 + 7,
                                   outline=REMIND_COLOR, width=2, tags="rmglow")
            # 深橙 ↔ 亮橙（不能用透明：键色窗口只认那一个颜色）
            r = int(0x6E + (0xF0 - 0x6E) * ph)
            g = int(0x3A + (0x88 - 0x3A) * ph)
            b = int(0x14 + (0x3E - 0x14) * ph)
            c.itemconfigure("rmglow", outline=f"#{r:02X}{g:02X}{b:02X}")
            if not c.find_withtag("rmmark"):
                canvas_pill(c, TOM_CX + 34, TOM_TOP + 8, "!", fg="#FFFFFF",
                            bg=REMIND_COLOR, size=9, tag="rmmark")
            c.itemconfigure("rmmark",
                            state="hidden" if busy or ph < 0.35 else "normal")
            c.tag_raise("rmmark")
            self._rm_pulse_job = self.root.after(60, self._remind_pulse)
        except Exception as e:
            log_error(f"remind pulse failed: {e}")

    def _remind_come_over(self):
        """第三段：Tom 跑到屏幕中间。全屏 / 开会 / 安静模式 / 正在拖时不跑"""
        rm = getattr(self, "_rm", None)
        if (rm is None or self._float_win is None
                or self._anim_level() == "quiet" or user_busy()
                or self._float_drag is not None or getattr(self, "_pour", None)):
            return
        try:
            if self._float_save_job is not None:   # 刚拖过还没存，先存原位
                try:
                    self.root.after_cancel(self._float_save_job)
                except Exception:
                    pass
                self._save_float_pos()
            sw = self._float_win.winfo_screenwidth()
            sh = self._float_win.winfo_screenheight()
            to = [(sw - FLOAT_W) // 2, (sh - FLOAT_H) // 2 - 40]
            home = [int(self._float_pos[0]), int(self._float_pos[1])]
            if abs(home[0] - to[0]) + abs(home[1] - to[1]) < 80:
                return                      # 本来就在中间附近
            rm["home"] = home
            self._float_slide(to, ms=900, hop=True)
        except Exception as e:
            log_error(f"remind come over failed: {e}")

    def _float_slide(self, to, ms=700, hop=False):
        """悬浮窗平滑移动到 to（屏幕坐标）。用户一按住就停，并放弃回原位"""
        self._float_slide_stop()
        if self._float_win is None or self._float_pos is None:
            return
        fx, fy = float(self._float_pos[0]), float(self._float_pos[1])
        tx, ty = float(to[0]), float(to[1])
        t0 = time.perf_counter()
        self._hires_timer(True)

        def step():
            self._slide_job = None
            if self._float_win is None:
                self._hires_timer(False)
                return
            if self._float_drag is not None:          # 被用户抓住了
                rm = getattr(self, "_rm", None)
                if rm is not None:
                    rm["home"] = None
                self._hires_timer(getattr(self, "_anim_running", False))
                return
            t = min(1.0, (time.perf_counter() - t0) * 1000 / ms)
            e = _ease_in_out(t)
            # 跑过去的时候一蹦一蹦的，像在小跑
            dy = -abs(math.sin(t * math.pi * 4)) * 14 * (1 - t) if hop else 0
            self._float_pos = [int(round(fx + (tx - fx) * e)),
                               int(round(fy + (ty - fy) * e + dy))]
            self.place_float()
            if t < 1.0:
                self._slide_job = self.root.after(ANIM_TICK_MS, step)
            else:
                self._hires_timer(getattr(self, "_anim_running", False))
                if hop:
                    self._anim_land()
        step()

    def _float_slide_stop(self):
        job = getattr(self, "_slide_job", None)
        self._slide_job = None
        if job is not None:
            try:
                self.root.after_cancel(job)
            except Exception:
                pass

    def _remind_celebrate(self):
        """提醒后喝了水：等喝水动作播完，Tom 身边撒一圈水花和星星"""
        if self._anim_level() == "quiet":
            return
        c = self._float_canvas
        if c is None:
            return
        tries = {"n": 0}

        def wait():
            if self._float_canvas is None:
                return
            if getattr(self, "_anim_running", False) and tries["n"] < 80:
                tries["n"] += 1
                self.root.after(100, wait)
                return
            burst()

        def burst():
            n = 12 if self._anim_level() == "lively" else 9
            parts = []
            for k in range(n):
                ang = -math.pi / 2 + (k - (n - 1) / 2) * (math.pi * 1.4 / n)
                sp = random.uniform(1.6, 2.6)
                star = k % 3 == 0
                col = "#E3B341" if star else random.choice(
                    ("#62A8F0", "#79C0FF", "#A5D6FF"))
                parts.append({"x": TOM_CX, "y": TOM_CY, "vx": math.cos(ang) * sp,
                              "vy": math.sin(ang) * sp * 1.2, "star": star,
                              "col": col})
            t0 = time.perf_counter()
            dur = 900

            def frame():
                if self._float_canvas is None:
                    return
                t = (time.perf_counter() - t0) * 1000 / dur
                try:
                    c.delete("rmfx")
                    if t >= 1:
                        return
                    steps = t * dur / 16
                    for q in parts:
                        x = q["x"] + q["vx"] * steps
                        y = q["y"] + q["vy"] * steps + 0.035 * steps * steps
                        rr = 3.2 * (1 - t * 0.6)
                        if q["star"]:
                            pts = []
                            for m in range(10):
                                a = -math.pi / 2 + m * math.pi / 5
                                rad = rr * 1.5 if m % 2 == 0 else rr * 0.6
                                pts += [x + rad * math.cos(a), y + rad * math.sin(a)]
                            c.create_polygon(*pts, fill=q["col"], outline="",
                                             tags="rmfx")
                        else:
                            c.create_oval(x - rr, y - rr * 1.2, x + rr, y + rr,
                                          fill=q["col"], outline="", tags="rmfx")
                    c.tag_raise("rmfx")
                    self.root.after(16, frame)
                except Exception:
                    pass
            frame()
        wait()

    def _nag(self):
        """提醒期间 Tom 隔一会儿动一下：举杯左右晃（一段）/ 晃 + 蹦（二、三段）"""
        self._nag_job = None
        rm = getattr(self, "_rm", None)
        if rm is None or self._float_win is None:
            return
        stage = rm["stage"]
        quiet = self._anim_level() == "quiet"
        if (not getattr(self, "_anim_running", False) and not getattr(self, "_pour", None)
                and self._float_drag is None):
            key = self._avatar_key()
            if key and self._avatar_pil(key) is not None:
                S = self._anim_stage_photo
                segs = []
                amp = 5 if stage == 1 else 7
                for _ in range(1 if quiet else 2):
                    for f in range(12):
                        dx = round(amp * math.sin(math.pi * 2 * (f + 1) / 12))
                        segs.append((S(key), 32, dx, 0))
                if stage >= 2 and not quiet:
                    for _ in range(2 if stage >= 3 else 1):
                        segs.append((S(key, 1.05, 0.93), 55, 0, 0))
                        for f in range(7):
                            dy = -round(8 * math.sin(math.pi * (f + 1) / 8))
                            segs.append((S(key), 34, 0, dy))
                    segs.append((S(key, 1.04, 0.95), 55, 0, 0))
                segs.append((S(key), 40, 0, 0))
                self._anim_play(segs)
        gap = {1: 20000, 2: 15000}.get(stage, 10000)
        if quiet:
            gap = 60000
        try:
            self._nag_job = self.root.after(gap, self._nag)
        except Exception:
            pass

    def _float_demo(self):
        """第一次打开悬浮窗：Tom 自己演示一遍，再告诉你怎么玩"""
        if self._float_win is None:
            return
        try:
            self.cfg["float_demo_done"] = True
            save_config(self.cfg)
        except Exception:
            pass
        key = self._avatar_key()
        self._play_drink_anim(200, key, reached=False)
        self.root.after(3600, lambda: self._show_bubble(
            "单击戳我一下\n按住我倒水，松手就记录\n右键打开菜单", secs=10))

    # ---------- Tom：悬停 / 全屏时变淡 ----------
    def _float_hover_loop(self):
        if self._float_win is None:
            return
        try:
            u32 = ctypes.windll.user32
            pt = wintypes.POINT()
            u32.GetCursorPos(ctypes.byref(pt))
            over = self._hit_float(pt.x, pt.y)
            if over != getattr(self, "_float_hover", False):
                self._float_hover = over
                self.refresh_float()
            now = time.time()
            if now - getattr(self, "_busy_checked", 0) > 2:
                self._busy_checked = now
                self._busy_now = user_busy()
            alpha = BUSY_ALPHA if (getattr(self, "_busy_now", False)
                                   and not over) else 1.0
            if alpha != getattr(self, "_float_alpha", 1.0):
                self._float_alpha = alpha
                self._float_win.attributes("-alpha", alpha)
        except Exception as e:
            log_error(f"hover loop failed: {e}")
        try:
            self.root.after(150, self._float_hover_loop)
        except Exception:
            pass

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
                    data=tom_photo_bytes(av_img, 48, keyed=False))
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
        apply_app_icon(self.tk_root)
        self.tk_root.title("喝水提醒内核")
        self.tk_root.withdraw()
        # 复位状态：与 _rebuild 同一套
        # 悬浮窗随旧解释器一起没了，不清掉的话 _build_float_window 会以为
        # 它还在而直接返回，Tom 就此消失
        self._anim_forget()
        self._float_win = None
        self._float_canvas = None
        self._float_av = None
        self._float_last_key = None
        self._float_menu = None
        self._float_drag = None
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
        self.tom_remind_req = None      # 交给悬浮窗 Tom 的提醒（托盘线程写，Tk 线程取）
        self._tom_pending = None        # Tom 提醒后等待喝水，超时补发系统通知
        self._tom_escalating = False
        self.display_wanted = True      # 是否显示在任务栏上
        self._held = None               # 到点时人不在 / 在开会：先压着，回来补一次
        self._fallback_open = False     # 降级模式的输入框是否已打开
        self._day_cache = {}            # 每天算一次的统计（连续天数、常用水量）
        self.toaster = ActionToaster(self.on_toast_action)

    # ---------- 每天算一次的统计 ----------
    def _daily(self, key, fn):
        day = self.data.get("date")
        c = self._day_cache
        if c.get("_day") != day:
            c.clear()
            c["_day"] = day
        if key not in c:
            try:
                c[key] = fn()
            except Exception as e:
                log_error(f"stat {key} failed: {e}")
                c[key] = None
        return c[key]

    def streak(self):
        """连续达标天数（含今天，如果今天已达标）"""
        prev = self._daily("streak_prev", streak_before_today) or 0
        d = self.data
        return prev + (1 if d.get("drunk", 0) >= d.get("total", 1) else 0)

    def freq_amounts(self, exclude=()):
        allf = self._daily("freq", lambda: frequent_amounts(k=8)) or []
        return [a for a in allf if a not in exclude][:3]

    def _half(self):
        return max(SIP_ML, CUP_ML // 2 // 10 * 10)

    # ---------- 菜单 ----------
    def build_menu(self):
        I, M = pystray.MenuItem, pystray.Menu

        def progress_label(item):
            d = self.data
            pct = min(100, int(d["drunk"] / d["total"] * 100))
            s = self.streak()
            tail = f"   连续 {s} 天" if s >= 2 else ""
            return f"今日  {d['drunk']} / {d['total']} ml   ({pct}%){tail}"

        def next_label(item):
            return next_remind_text(self.data)

        def undo_label(item):
            logs = self.data.get("logs") or []
            if not logs:
                return "撤销上次（暂无记录）"
            last = logs[-1]
            return f"撤销上次（{log_label(last)} {last['time']}）"

        def pause_label(item):
            return "继续提醒" if self.data.get("paused") else "暂停提醒"

        def act(amount_fn, kind="water"):
            # pystray 调 action 时传 (icon, item)，所以要带默认参数
            return lambda icon=None, item=None: self.add(amount_fn(), kind)

        # 「常用」三个槽位：文字和可见性都是动态的
        def freq_item(i):
            def _amt():
                f = self.freq_amounts(exclude={CUP_ML, self._half(), SIP_ML})
                return f[i] if i < len(f) else 0
            return I(lambda item: f"喝 {_amt()} ml（常用）", act(_amt),
                     visible=lambda item: _amt() > 0)

        other_menu = M(
            freq_item(0), freq_item(1), freq_item(2),
            *[I(f"喝 {amt} ml", act(lambda a=amt: a)) for amt in QUICK_CUPS],
            I("自定义水量…", self.ask_amount),
            M.SEPARATOR,
            *[I((lambda k: lambda item: f"喝了一杯{KIND_NAMES[k]}（{CUP_ML} ml）")(k),
                act(lambda: CUP_ML, k)) for k in ("tea", "coffee", "milk")],
        )

        more_menu = M(
            I("设置…", self.show_settings),
            I("本月日历", self.show_month),
            I("导出全部记录（CSV）", self.export),
            I(lambda item: f"今天运动 / 很热：目标 +{BONUS_ML} ml", self.toggle_bonus,
              checked=lambda item: bool(self.data.get("bonus"))),
            M.SEPARATOR,
            I("在任务栏显示进度", self.toggle_display,
              checked=lambda item: self.display_wanted),
            I("Tom 动画", M(*[
                I(name, (lambda k: lambda icon=None, item=None:
                         self.set_anim_level(k))(k),
                  checked=(lambda k: lambda item:
                           CFG.get("anim_level", "normal") == k)(k),
                  radio=True)
                for k, name in ANIM_LEVELS.items()])),
            I("让 Tom 先提醒（3 分钟没喝再弹通知）", self.toggle_tom_remind,
              checked=lambda item: bool(CFG.get("tom_remind", True))),
            I("桌面悬浮窗（Tom）", self.toggle_float,
              checked=lambda item: bool(getattr(
                  getattr(self, "display", None), "_float_enabled", False))),
            I("开机自动启动", self.toggle_autostart,
              checked=lambda item: is_autostart_enabled()),
            I("托盘图标找不到？", self.show_tray_help),
            I("重置今日数据…", self.reset_today),
        )

        return M(
            I(progress_label, None, enabled=False),
            I(next_label, None, enabled=False),
            M.SEPARATOR,
            I(lambda item: f"喝了一杯（{CUP_ML} ml）", act(lambda: CUP_ML)),
            I(lambda item: f"喝了半杯（{self._half()} ml）", act(self._half)),
            I(lambda item: f"喝了几口（{SIP_ML} ml）", act(lambda: SIP_ML)),
            I("其他水量 / 饮品", other_menu),
            I(undo_label, self.undo_last_menu),
            M.SEPARATOR,
            I("查看今日记录（曲线）", self.show_chart, default=True),
            I(pause_label, self.toggle_pause,
              checked=lambda item: self.data.get("paused", False)),
            I("今天休息（不提醒）", self.toggle_day_off,
              checked=lambda item: bool(self.data.get("day_off"))),
            I("更多", more_menu),
            M.SEPARATOR,
            I("退出", self.quit),
        )

    # ---------- 记录 ----------
    def add(self, amount, kind="water"):
        """记录一次喝水（或其他饮品），返回累计已喝量"""
        try:
            amount = int(amount)
        except Exception:
            return self.data.get("drunk", 0)
        if amount <= 0:
            return self.data.get("drunk", 0)
        counted = amount if (kind == "water" or COUNT_OTHER_DRINKS) else 0

        with DATA_LOCK:
            d = self.data
            before = d.get("drunk", 0)
            d["drunk"] = before + counted
            d.setdefault("logs", []).append({
                "time": dt.datetime.now().strftime("%H:%M"),
                "amount": counted,          # 计入目标的量（曲线、撤销都用它）
                "raw": amount,              # 实际喝了多少
                "kind": kind,
            })
            d["next_remind"] = None         # 按最新进度重排下一次提醒
            self._held = None
            save_data(d)
            after, total = d["drunk"], d["total"]
        self.refresh_icon()
        # 只在「刚好达成」那一刻提示一次，避免重复打扰
        if before < total <= after:
            s = self.streak()
            tail = f"，已连续达标 {s} 天" if s >= 2 else ""
            self.notify("今日目标达成！", f"共喝了 {after} ml{tail}")
        return after

    def undo_last(self):
        """撤销最近一次记录，返回被撤销的那条（没有则返回 None）"""
        with DATA_LOCK:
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
            self.notify("已撤销", f"撤销了 {last['time']} 的 {log_label(last)}")

    def refresh_icon(self):
        if not self.icon:
            return
        d = self.data
        pct = min(100, int(d["drunk"] / d["total"] * 100))
        try:
            self.icon.icon = draw_tray_icon(pct)
            self.icon.title = f"{d['drunk']}/{d['total']} ml ({pct}%)  v{APP_VERSION}"
        except Exception as e:
            log_error(f"refresh_icon failed: {e}")

    def on_settings_changed(self):
        """设置保存后：今天的目标跟着改，提醒重新排"""
        with DATA_LOCK:
            d = self.data
            d["total"] = TOTAL_WATER_ML + int(d.get("bonus", 0) or 0)
            d["next_remind"] = None
            save_data(d)
        self._day_cache.clear()
        self.refresh_icon()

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

    def on_toast_action(self, arg):
        """通知按钮回调（跑在 WinRT 线程里，add 内部有锁）"""
        if arg.startswith("drink:"):
            self.add(int(arg.split(":", 1)[1]))
            self._redraw_display()
        elif arg.startswith("snooze:"):
            mins = int(arg.split(":", 1)[1])
            now = dt.datetime.now()
            _, we = work_window(now)
            nt = now + dt.timedelta(minutes=mins)
            with DATA_LOCK:
                self.data["next_remind"] = nt.isoformat() if nt < we else None
                save_data(self.data)

    def _redraw_display(self):
        disp = getattr(self, "display", None)
        if disp is not None:
            try:
                disp._defer(disp.refresh)
            except Exception:
                pass

    def show_tray_help(self, icon=None, item=None):
        """随时可查：怎么把图标固定到任务栏可见区"""
        _popup(welcome_text(), "如何把图标固定到任务栏")

    def _forward(self, method_name, fallback=None):
        """托盘回调在子线程，tkinter 只能在主线程 —— 转交给任务栏窗口"""
        disp = getattr(self, "display", None)
        if disp is not None:
            try:
                disp._defer(getattr(disp, method_name))
                return True
            except Exception as e:
                log_error(f"forward {method_name} failed: {e}")
        if fallback:
            fallback()
        return False

    def ask_amount(self, icon=None, item=None):
        """托盘菜单里的「自定义水量…」入口"""
        self._forward("_ask_amount", self._ask_amount_fallback)

    def _ask_amount_fallback(self):
        """
        无任务栏窗口（降级模式）时的自定义水量输入。
        只允许同时开一个：每点一次就新建一个 tk.Tk()，连点两下就是两个
        Tk 解释器在不同线程里并存，很容易直接崩掉。
        """
        if self._fallback_open:
            return
        self._fallback_open = True

        def _work():
            try:
                import tkinter as tk
                r = tk.Tk()
                apply_app_icon(r)
                r.withdraw()
                r.attributes("-topmost", True)
                var = tk.StringVar(value=str(CUP_ML))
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
                    r.destroy()
                    if 0 < amt <= 3000:
                        self.add(amt)

                def _cancel(ev=None):
                    r.destroy()

                e.bind("<Return>", _ok)
                box.bind("<Escape>", _cancel)
                box.protocol("WM_DELETE_WINDOW", _cancel)
                tk.Button(box, text="确定", command=_ok,
                          font=("微软雅黑", 10)).pack(padx=20, pady=(10, 16))
                box.update_idletasks()
                sw, sh = box.winfo_screenwidth(), box.winfo_screenheight()
                box.geometry(
                    f"+{(sw - box.winfo_width()) // 2}+{(sh - box.winfo_height()) // 2}")
                r.mainloop()
            except Exception as e:
                log_error(f"ask_amount fallback failed: {e}")
            finally:
                self._fallback_open = False

        threading.Thread(target=_work, daemon=True).start()

    # ---------- 窗口类功能（转交主线程）----------
    def show_chart(self, icon=None, item=None):
        """今日曲线；降级模式退回原生文本对话框"""
        self._forward("_show_chart", self.show_log)

    def show_month(self, icon=None, item=None):
        self._forward("_show_month", self.show_log)

    def show_settings(self, icon=None, item=None):
        self._forward("_show_settings", lambda: _popup(
            f"当前是纯托盘模式，设置面板不可用。\n可以直接编辑：\n{CONFIG_FILE}\n"
            "里的 settings 部分，重启后生效。", "设置"))

    def show_log(self, icon=None, item=None):
        """用 Windows 原生对话框显示今日记录（零额外依赖、极轻量）"""
        d = self.data
        lines = [f"日期：{d['date']}",
                 f"目标：{d['total']} ml",
                 f"已喝：{d['drunk']} ml",
                 f"连续达标：{self.streak()} 天",
                 "-" * 30]
        logs = d.get("logs", [])
        if not logs:
            lines.append("今日还没有记录，记得喝水哦")
        else:
            for i, lg in enumerate(logs, 1):
                lines.append(f"{i:>3}.  {lg['time']}    {log_label(lg)}")
        _popup("\n".join(lines), "今日喝水记录")

    def export(self, icon=None, item=None):
        try:
            with DATA_LOCK:
                snap = json.loads(json.dumps(self.data))
            path = export_csv(snap)
            self.notify("已导出", str(path))
            try:
                os.startfile(str(path.parent))
            except Exception:
                pass
        except Exception as e:
            log_error(f"export failed: {e}")
            self.notify("导出失败", str(e))

    # ---------- 操作 ----------
    def toggle_pause(self, icon=None, item=None):
        with DATA_LOCK:
            d = self.data
            d["paused"] = not d.get("paused", False)
            if not d["paused"]:
                d["next_remind"] = None
            save_data(d)

    def toggle_day_off(self, icon=None, item=None):
        """请假 / 调休 / 出差：今天整天不提醒，也不影响连续达标天数"""
        with DATA_LOCK:
            d = self.data
            d["day_off"] = not d.get("day_off", False)
            d["next_remind"] = None
            save_data(d)
        self._redraw_display()

    def toggle_bonus(self, icon=None, item=None):
        """运动日 / 热天：今天目标临时加量"""
        with DATA_LOCK:
            d = self.data
            base = d.get("total", TOTAL_WATER_ML) - int(d.get("bonus", 0) or 0)
            d["bonus"] = 0 if d.get("bonus") else BONUS_ML
            d["total"] = base + d["bonus"]
            d["next_remind"] = None
            save_data(d)
            total = d["total"]
        self.refresh_icon()
        self._redraw_display()
        self.notify("今天目标已调整", f"今天的目标是 {total} ml")

    def toggle_display(self, icon=None, item=None):
        """切换任务栏上的进度显示（主线程心跳里实际生效）"""
        self.display_wanted = not self.display_wanted

    def set_anim_level(self, level):
        with DATA_LOCK:
            CFG["anim_level"] = level
            save_config(CFG)

    def toggle_tom_remind(self, icon=None, item=None):
        with DATA_LOCK:
            CFG["tom_remind"] = not CFG.get("tom_remind", True)
            save_config(CFG)

    def toggle_float(self, icon=None, item=None):
        """切换桌面悬浮窗（Tom），转交主线程执行"""
        self._forward("_toggle_float")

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
        """先确认再清空（原来点一下就清了，误触就丢一整天的记录）"""
        def _ask():
            # MB_YESNO | MB_ICONQUESTION | MB_TOPMOST；IDYES = 6
            r = ctypes.windll.user32.MessageBoxW(
                None, "确定清空今天的所有喝水记录吗？", "重置今日", 0x4 | 0x20 | 0x40000)
            if r != 6:
                return
            with DATA_LOCK:
                d = self.data
                d["drunk"] = 0
                d["logs"] = []
                d["next_remind"] = None
                save_data(d)
            self.refresh_icon()
            self._redraw_display()

        threading.Thread(target=_ask, daemon=True).start()

    def quit(self, icon=None, item=None):
        self._stop.set()
        try:
            if self.icon:
                self.icon.visible = False
                self.icon.stop()
        except Exception:
            pass

    # ---------- 提醒检查 ----------
    def _tom_escalate(self):
        """Tom 提醒过了还没喝：补发一条正式通知（只补一次）"""
        p = getattr(self, "_tom_pending", None)
        if not p:
            return
        if self.data.get("drunk", 0) > p["drunk"]:
            self._tom_pending = None
            return
        if time.time() - p["t"] >= TOM_REMIND_ESCALATE_S:
            self._tom_pending = None
            self._tom_escalating = True
            try:
                self.remind(p.get("held"))
            finally:
                self._tom_escalating = False

    def check(self):
        try:
            self._tom_escalate()
        except Exception as e:
            log_error(f"tom escalate failed: {e}")
        held = None
        with DATA_LOCK:
            now = dt.datetime.now()

            # 跨天自动归档 + 重置
            if self.data.get("date") != today_str():
                self.data = load_data()
                self._held = None
                self._day_cache.clear()
                self.refresh_icon()

            d = self.data
            ws, we = work_window(now)

            # 休息日、工作时间外不提醒
            if not is_workday(d, now) or now < ws or now >= we:
                self._held = None
                if d.get("next_remind"):
                    d["next_remind"] = None
                    save_data(d)
                return

            # 午休整段静默。清掉待办，午休结束后按当时的进度重新排，
            # 而不是 13:30 一到不管刚喝没喝都响一次。
            if is_lunch(now):
                self._held = None
                if d.get("next_remind"):
                    d["next_remind"] = None
                    save_data(d)
                return

            if d.get("paused") or d["drunk"] >= d["total"]:
                return

            if not d.get("next_remind"):
                schedule_next(d, now)       # 返回 None = 今天不再提醒
                return

            try:
                nt = dt.datetime.fromisoformat(d["next_remind"])
            except Exception:
                d["next_remind"] = None
                save_data(d)
                return

            if now < nt:
                return

            # 到点了，但人不在电脑前 / 正在全屏开会：先压着，回来再提醒一次
            reason = away_reason()
            if reason:
                self._held = reason
                return
            held, self._held = self._held, None

        self.remind(held)

    def remind(self, held=None):
        with DATA_LOCK:
            d = self.data
            now = dt.datetime.now()
            remain = d["total"] - d["drunk"]
            sug = suggest_amount(d, now)
            d["next_remind"] = None
            save_data(d)
            title = random.choice(REMIND_TITLES[stage_of(d)])
        body = f"建议这次喝 {sug} ml（今天还差 {remain} ml）"
        if held == "away":
            body = "欢迎回来！" + body
        elif held == "busy":
            body = "忙完了？" + body
        # 悬浮窗开着：先让 Tom 自己举牌提醒，过 3 分钟还没喝再发系统通知
        disp = getattr(self, "display", None)
        if (disp is not None and getattr(disp, "_float_win", None) is not None
                and CFG.get("tom_remind", True) and not self._tom_escalating):
            self.tom_remind_req = (title, sug)
            self._tom_pending = {"t": time.time(), "drunk": d["drunk"],
                                 "held": held}
            return
        self._tom_escalating = False
        buttons = [(f"喝了 {sug} ml", f"drink:{sug}")]
        if CUP_ML != sug:
            buttons.append((f"喝了一杯 {CUP_ML} ml", f"drink:{CUP_ML}"))
        buttons.append(("10 分钟后", "snooze:10"))
        if self.toaster.show(title, body, buttons):
            try:
                import winsound
                winsound.MessageBeep(winsound.MB_ICONASTERISK)
            except Exception:
                pass
        else:
            self.notify(title, body + "\n右键托盘图标可快速记录")

    def weekly_report(self):
        """每周第一个工作日上班后，发一条上周小结（每周只发一次）"""
        now = dt.datetime.now()
        if not is_workday(self.data, now) or now < work_window(now)[0]:
            return
        this_monday = now.date() - dt.timedelta(days=now.weekday())
        key = this_monday.isoformat()
        if CFG.get("last_week_report") == key:
            return
        with DATA_LOCK:
            CFG["last_week_report"] = key
            save_config(CFG)
        met, days, avg = week_summary(this_monday - dt.timedelta(days=7))
        if days:
            self.notify("上周喝水小结",
                        f"{days} 个工作日里达标 {met} 天，日均 {avg} ml。"
                        f"当前连续达标 {self.streak()} 天")

    def tick_loop(self):
        elapsed = 0
        while not self._stop.is_set():
            try:
                self.check()
                self.weekly_report()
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

    def on_hotkey(self):
        total = self.add(CUP_ML)
        self._redraw_display()
        self.notify("已记录", f"+{CUP_ML} ml（Ctrl+Alt+W），今天共 {total} ml")

    # ---------- 启动 ----------
    def _on_setup(self, icon):
        icon.visible = True
        threading.Thread(target=self.tick_loop, daemon=True).start()
        start_hotkey(self.on_hotkey)
        if not self.silent:
            time.sleep(0.8)
            self.notify("喝水提醒已启动",
                        f"已常驻右下角托盘，{_hm_str(WORK_START)} 开始提醒")
            time.sleep(1.0)
            show_welcome_tip()      # 首次运行引导（非阻塞，只弹一次）
            time.sleep(1.5)
        # 首次运行：弹设置面板（只弹一次）
        if not CFG.get("setup_done"):
            CFG["setup_done"] = True
            save_config(CFG)
            disp = getattr(self, "display", None)
            if disp is not None:
                try:
                    disp._defer(disp._show_settings, True)
                except Exception as e:
                    log_error(f"first-run settings failed: {e}")
        # 启动稳定后立即修剪一次内存
        trim_memory()

    def run(self):
        # 注意：pystray 的 menu 参数只接受 Menu 对象（不接受 callable）。
        # 但 MenuItem.text / visible / checked 支持 callable，每次展开菜单时
        # 都会重新求值，所以动态文字仍然是实时的，无需手动 update_menu。
        self.icon = pystray.Icon(
            "water_reminder",
            draw_tray_icon(0),
            "喝水提醒",
            menu=self.build_menu(),
        )
        self.icon.run(setup=self._on_setup)


_MUTEX = None   # 单实例互斥量句柄：必须一直持有引用，进程结束时系统自动释放


def _kill_old_instances():
    """结束其它正在运行的喝水提醒（按窗口标题找进程，不碰自己和自己的父进程）。"""
    me = {os.getpid()}
    try:
        me.add(os.getppid())          # onefile 打包时父进程是引导程序
    except Exception:
        pass
    titles = {"喝水进度", "喝水提醒内核"}   # 不能加「喝水提醒」：会误杀同名的资源管理器窗口
    pids = set()
    user32 = ctypes.windll.user32
    proto = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def cb(hwnd, _l):
        n = user32.GetWindowTextLengthW(hwnd)
        if 0 < n < 64:
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            if buf.value in titles:
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value and pid.value not in me:
                    pids.add(pid.value)
        return True
    try:
        user32.EnumWindows(proto(cb), 0)
    except Exception as e:
        log_error(f"enum old windows failed: {e}")
    # 兜底：同名 exe（排除自己和父进程）
    try:
        import subprocess
        exe = os.path.basename(sys.executable)
        if getattr(sys, "frozen", False):
            out = subprocess.run(["tasklist", "/FO", "CSV", "/NH", "/FI", f"IMAGENAME eq {exe}"],
                                 capture_output=True, text=True, creationflags=0x08000000).stdout
            for line in out.splitlines():
                parts = [x.strip('"') for x in line.split('","')]
                if len(parts) > 1 and parts[1].isdigit() and int(parts[1]) not in me:
                    pids.add(int(parts[1]))
    except Exception as e:
        log_error(f"tasklist failed: {e}")
    k32 = ctypes.windll.kernel32
    for pid in pids:
        h = k32.OpenProcess(0x0001, False, pid)      # PROCESS_TERMINATE
        if h:
            k32.TerminateProcess(h, 0)
            k32.CloseHandle(h)
    return sorted(pids)


# ============ 入口 ============
def main():
    # 单实例：避免开机自启 + 手动双击造成重复运行
    global _MUTEX
    _MUTEX = ctypes.windll.kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        # 已有一份在跑（常见：旧版还挂在托盘里，新打包的 exe 一启动就退出，
        # 看起来就像「改了没生效」）。直接替换掉旧的，再接管单实例锁。
        killed = _kill_old_instances()
        ok = False
        for _ in range(30):
            time.sleep(0.2)
            ctypes.windll.kernel32.CloseHandle(_MUTEX)
            _MUTEX = ctypes.windll.kernel32.CreateMutexW(None, False, MUTEX_NAME)
            if ctypes.windll.kernel32.GetLastError() != 183:
                ok = True
                break
        if not ok:
            ctypes.windll.user32.MessageBoxW(
                None, "旧版喝水提醒关不掉，请在任务管理器里结束 WaterReminder 后再打开。",
                "喝水提醒", 0x30)
            return
        log_error(f"replaced old instance(s): {killed}")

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
        log_error("FATAL:\n" + traceback.format_exc())
        try:
            ctypes.windll.user32.MessageBoxW(
                None,
                "喝水提醒启动失败。\n\n详细错误已写入：\n" + str(ERROR_LOG),
                "喝水提醒", 0x10,
            )
        except Exception:
            pass

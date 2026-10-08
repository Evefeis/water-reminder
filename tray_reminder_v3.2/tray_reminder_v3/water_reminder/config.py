# -*- coding: utf-8 -*-
"""
全部可调参数集中在这里。

改数值只动这个文件，不用去业务代码里翻魔法数字。
"""
from pathlib import Path
import os

# ============ 喝水目标与提醒节奏 ============
TOTAL_WATER_ML = 2000        # 每日目标水量（默认；用户可在菜单里改，会存进 config）
GOAL_MIN_ML = 500            # 目标下限（防手滑）
GOAL_MAX_ML = 5000           # 目标上限
WORK_START = (9, 0)           # 上班时间 9:00
WORK_END = (18, 30)           # 下班时间 18:30
LUNCH_START = (12, 0)         # 午休开始 12:00（此时段不提醒）
LUNCH_END = (13, 30)          # 午休结束 13:30
BASE_INTERVAL_MIN = 55        # 基准提醒间隔（分钟）
MIN_INTERVAL_MIN = 20        # 最小间隔
MAX_INTERVAL_MIN = 75        # 最大间隔
# 按「已喝量 vs 期望进度」偏差微调时用的两档（原来是裸写的 35 / 70）
INTERVAL_SLIGHT_BEHIND = 35   # 轻微落后（差 30~100ml）
INTERVAL_SLIGHT_AHEAD = 70    # 轻微超前（多 60~150ml）
SNOOZE_MINUTES = 15           # 「推迟提醒」一次往后推多少分钟

# 快捷记录档位：分「小口」和「整杯」两组，菜单里用分隔线隔开。
QUICK_SIPS = [("喝几口（约 50 ml）", 50), ("喝小半杯（约 100 ml）", 100)]
QUICK_CUPS = [150, 200, 250, 300, 500]
# 自定义输入的合法区间（两个输入面板 + TrayApp.add 共用）
AMOUNT_MIN_ML = 10
AMOUNT_MAX_ML = 3000
# add() 的硬上限：超过这个数直接拒绝记账（防脚本误触/手滑多按零）
ADD_HARD_CAP_ML = 5000

# ============ 悬浮窗（Tom 常驻）============
FLOAT_W, FLOAT_H = 96, 96        # 悬浮窗尺寸
FLOAT_AV_PX = 64                 # 悬浮窗里 Tom 的边长
FLOAT_PAD = 16                   # 悬浮窗内边距
FLOAT_SAVE_MS = 6000             # 拖完多久后记住位置（毫秒）
FLOAT_MENU_W = 132               # 左侧选项面板宽
FLOAT_MENU_ROW = 34              # 选项行高
FLOAT_ITEMS = [("喝 30 ml", 30), ("喝 50 ml", 50), ("自定义…", 0)]
FLOAT_CHART_DAYS = 7             # 曲线窗口最多能往前看几天（含今天）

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

# ============ Tom 表情素材 ============
# 四阶段分界：0-24% 口渴 / 25-49% 想喝了 / 50-74% 过半了 / 75%+ 喝美了
# 另有午休专用「睡觉」一张；暂停时在当前阶段基础上整体转灰。
TOM_STAGE_FILES = {
    "s1": "stage1_thirsty.png",
    "s2": "stage2_want.png",
    "s3": "stage3_half.png",
    "s4": "stage4_bliss.png",
    "sleep": "sleep.png",
}

TICK_SECONDS = 5             # 心跳间隔（秒），越小越精确但越费 CPU
TRIM_EVERY_SECONDS = 60      # 每隔多久把不活跃内存交还系统（秒）
TOP_KEEP_MS = 250            # 每隔多久把窗口重新钉到最顶层（毫秒）

APP_NAME = "WaterReminder"   # 注册表自启项名称
MUTEX_NAME = "Global\\WaterReminder_SingleInstance_v1"

# ============ 数据目录 ============
DATA_DIR = Path(os.environ.get("USERPROFILE", str(Path.home()))) / ".water_reminder"
DATA_FILE = DATA_DIR / "today.json"
HISTORY_DIR = DATA_DIR / "history"      # 每日存档（跨天时把昨天整份搬进来）
ERROR_LOG = DATA_DIR / "error.log"
CONFIG_FILE = DATA_DIR / "config.json"

# 开机自启
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
# 用户主动关闭自启后留下的标记（存在则不再自动开启，尊重用户选择）
AUTOSTART_OPT_OUT = DATA_DIR / "no_autostart"
# 首次运行引导标记
FIRST_RUN_FLAG = DATA_DIR / ".welcomed"

# config.json 里用到的键（集中命名，避免各处手写字符串对不上）
CFG_DISPLAY_POS = "display_pos"      # 任务栏显示位置 [x, y]（任务栏客户区坐标）
CFG_FLOAT_ENABLED = "float_enabled"  # 悬浮窗开关
CFG_FLOAT_POS = "float_pos"          # 悬浮窗位置 [x, y]（屏幕坐标）
CFG_DAILY_GOAL = "daily_goal"        # 每日目标 ml
CFG_SOUND_ENABLED = "sound_enabled"  # 提醒提示音开关

WELCOME_TEXT = (
    "喝水提醒已启动。\n"
    "\n"
    "进度会常驻显示在任务栏右下角（像网速监控那样）：\n"
    "   点一下     —— 弹出菜单，选「喝 xx ml」记录喝水\n"
    "   按住拖动   —— 挪到你喜欢的位置（会自动记住）\n"
    "   右键       —— 同一个菜单\n"
    "\n"
    "桌面上还有一只 Tom（悬浮窗），单击它可以直接记一笔。\n"
    "\n"
    "提醒：工作日 9:00-18:30 之间，系统每隔一段时间\n"
    "会自动提醒你喝水（右下角弹通知 + 提示音）。\n"
    "午休 12:00-13:30 不打扰，下班后和周末也静默。\n"
    "喝得慢会催得勤一些，喝得够会少打扰你。\n"
    "这次不想喝？菜单里有「推迟 15 分钟」。\n"
    "\n"
    "托盘里也有一个水滴图标（可能藏在 ▲ 展开箭头里），\n"
    "右键它可以做同样的操作。\n"
    "\n"
    "目标 2000ml（可在菜单里改），已自动开启开机自启。"
)

TRAY_HELP_TEXT = (
    "托盘图标藏在 ▲ 里面了？\n"
    "\n"
    "Win11：\n"
    "   设置 → 个性化 → 任务栏 → 其他系统托盘图标\n"
    "   → 把「喝水提醒」打开\n"
    "\n"
    "Win10：\n"
    "   点任务栏右下角的 ▲，找到蓝色水滴图标\n"
    "   按住直接拖到任务栏上即可\n"
    "\n"
    "之后就能在任务栏上直接看到它了。"
)

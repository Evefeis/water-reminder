# -*- coding: utf-8 -*-
"""
每日喝水提醒小程序
工作时段：9:00 - 18:30
目标水量：2000ml
策略：分散提醒，根据实际进度动态调整下次提醒时间
"""

import tkinter as tk
from tkinter import ttk, messagebox
import datetime as dt
import json
import math                                # ★ 新增：画星星要用
import os
import sys
import threading
from pathlib import Path

# 尝试加载可选依赖（Pillow 用于生成图标，pystray 用于系统托盘）
try:
    from PIL import Image, ImageDraw, ImageTk   # ★ 新增 ImageTk
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

try:
    import pystray
    HAS_PYSTRAY = HAS_PIL
except ImportError:
    HAS_PYSTRAY = False

# ============ 配置 ============
TOTAL_WATER_ML = 2000        # 每日目标水量
WORK_START = (9, 0)          # 上班时间 9:00
WORK_END = (18, 30)          # 下班时间 18:30
BASE_INTERVAL_MIN = 55       # 基准提醒间隔（分钟）
MIN_INTERVAL_MIN = 20        # 最小间隔（防止过密）
MAX_INTERVAL_MIN = 75        # 最大间隔（防止过疏）

TOM_SIZE = 120               # ★ 新增：汤姆猫显示尺寸（像素）

# ============ 数据持久化 ============
DATA_DIR = Path(os.environ.get("USERPROFILE", str(Path.home()))) / ".water_reminder"
DATA_FILE = DATA_DIR / "today.json"


def today_str():
    return dt.date.today().isoformat()


def load_data():
    """加载今日数据，跨天自动重置"""
    t = today_str()
    if DATA_FILE.exists():
        try:
            data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
            if data.get("date") == t:
                return data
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
        DATA_FILE.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception as e:
        print(f"[warn] save failed: {e}", file=sys.stderr)


def build_water_icon(size=64):
    """用 Pillow 画一个水滴图标；不可用时返回 None"""
    if not HAS_PIL:
        return None
    from PIL import Image as _I, ImageDraw as _D
    scale = size / 64.0
    img = _I.new("RGBA", (size, size), (0, 0, 0, 0))
    d = _D.Draw(img)

    def s(v):
        return v * scale

    # 水滴主体：上方尖角 + 下方圆润
    d.ellipse([s(12), s(22), s(52), s(60)], fill=(30, 136, 229, 255))
    d.polygon([(s(32), s(4)), (s(14), s(34)), (s(50), s(34))],
              fill=(30, 136, 229, 255))
    # 高光
    d.ellipse([s(20), s(30), s(30), s(44)], fill=(255, 255, 255, 110))
    return img


# ==================== ★ 新增：汤姆猫绘制 ====================
def _star_points(cx, cy, r, inner_ratio=0.4):
    """五角星的 10 个顶点（内外交替）"""
    pts = []
    for i in range(10):
        rr = r if i % 2 == 0 else r * inner_ratio
        a = -math.pi / 2 + i * math.pi / 5
        pts.append((cx + rr * math.cos(a), cy + rr * math.sin(a)))
    return pts


def get_tom_pil(pct, size=TOM_SIZE):
    """
    按完成度绘制汤姆猫头像（参考你给的那张图）：
      <=20 : 干瘪流汗、闭眼、撇嘴
      <=50 : 半睁眼、平嘴
      <=80 : 正常睁眼、微笑
      <100 : 睁眼、露齿笑
      =100 : 星星眼、张嘴大笑 + 周围小星星
    """
    if not HAS_PIL:
        return None

    SS = 4                       # 超采样倍数，边缘更平滑
    W = H = int(size * SS)
    img = Image.new('RGBA', (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    s = W / 240.0

    def sc(v):
        return v * s

    fur       = '#7A7A7A'
    inner_ear = '#F4A7B9'
    muzzle    = '#E2E2E2'
    eye_yel   = '#FFE135'
    pupil     = '#1A1A1A'
    tongue    = '#FF7777'
    mouth     = '#CC3333'
    sweat     = '#7FD4FF'
    star      = '#FFD76A'
    hair      = '#4B4B4B'

    # 耳朵（先画，压在头下面）
    d.polygon([(sc(40), sc(95)), (sc(10), sc(20)), (sc(85), sc(55))], fill=fur)
    d.polygon([(sc(45), sc(90)), (sc(25), sc(35)), (sc(75), sc(60))], fill=inner_ear)
    d.polygon([(sc(200), sc(95)), (sc(230), sc(20)), (sc(155), sc(55))], fill=fur)
    d.polygon([(sc(195), sc(90)), (sc(215), sc(35)), (sc(165), sc(60))], fill=inner_ear)

    # 头
    d.ellipse([sc(25), sc(35), sc(215), sc(225)], fill=fur)

    # 额头三撮毛
    d.polygon([(sc(90), sc(60)), (sc(105), sc(15)), (sc(120), sc(55)),
               (sc(135), sc(15)), (sc(150), sc(60))], fill=hair)

    # 口鼻部
    d.ellipse([sc(55), sc(135), sc(185), sc(215)], fill=muzzle)

    # 鼻子
    d.ellipse([sc(108), sc(152), sc(132), sc(168)], fill=pupil)

    # ---- 表情分级 ----
    if pct <= 20:
        # 闭眼 + 撇嘴 + 流汗
        d.line([(sc(72), sc(128)), (sc(98), sc(128))],
               fill=pupil, width=int(5 * s))
        d.line([(sc(142), sc(128)), (sc(168), sc(128))],
               fill=pupil, width=int(5 * s))
        d.arc([sc(88), sc(185), sc(152), sc(215)],
              start=180, end=360, fill=mouth, width=int(5 * s))
        d.polygon([(sc(180), sc(55)), (sc(186), sc(78)), (sc(192), sc(55))], fill=sweat)
        d.polygon([(sc(198), sc(85)), (sc(203), sc(102)), (sc(208), sc(85))], fill=sweat)

    elif pct <= 50:
        # 半睁眼
        d.ellipse([sc(67), sc(100), sc(103), sc(150)], fill=eye_yel)
        d.ellipse([sc(137), sc(100), sc(173), sc(150)], fill=eye_yel)
        d.rectangle([sc(65), sc(98), sc(105), sc(122)], fill=fur)
        d.rectangle([sc(135), sc(98), sc(175), sc(122)], fill=fur)
        d.ellipse([sc(78), sc(122), sc(92), sc(144)], fill=pupil)
        d.ellipse([sc(148), sc(122), sc(162), sc(144)], fill=pupil)
        d.ellipse([sc(76), sc(118), sc(82), sc(126)], fill='#FFFFFF')
        d.ellipse([sc(146), sc(118), sc(152), sc(126)], fill='#FFFFFF')
        d.line([(sc(105), sc(190)), (sc(135), sc(190))],
               fill=pupil, width=int(4 * s))

    elif pct <= 80:
        # 正常睁眼 + 微笑
        d.ellipse([sc(67), sc(100), sc(103), sc(150)], fill=eye_yel)
        d.ellipse([sc(137), sc(100), sc(173), sc(150)], fill=eye_yel)
        d.ellipse([sc(78), sc(116), sc(92), sc(144)], fill=pupil)
        d.ellipse([sc(148), sc(116), sc(162), sc(144)], fill=pupil)
        d.ellipse([sc(76), sc(108), sc(83), sc(118)], fill='#FFFFFF')
        d.ellipse([sc(146), sc(108), sc(153), sc(118)], fill='#FFFFFF')
        d.arc([sc(90), sc(170), sc(150), sc(205)],
              start=0, end=180, fill=mouth, width=int(5 * s))

    elif pct < 100:
        # 露齿笑
        d.ellipse([sc(67), sc(100), sc(103), sc(150)], fill=eye_yel)
        d.ellipse([sc(137), sc(100), sc(173), sc(150)], fill=eye_yel)
        d.ellipse([sc(78), sc(116), sc(92), sc(144)], fill=pupil)
        d.ellipse([sc(148), sc(116), sc(162), sc(144)], fill=pupil)
        d.ellipse([sc(76), sc(108), sc(83), sc(118)], fill='#FFFFFF')
        d.ellipse([sc(146), sc(108), sc(153), sc(118)], fill='#FFFFFF')
        d.pieslice([sc(88), sc(165), sc(152), sc(210)],
                   start=0, end=180, fill=mouth)
        d.ellipse([sc(108), sc(190), sc(132), sc(206)], fill=tongue)

    else:
        # 星星眼 + 大笑 + 周围小星星
        for cx in (85, 155):
            pts = [(sc(px), sc(py)) for px, py in _star_points(cx, 125, 20, 0.4)]
            d.polygon(pts, fill=star, outline='#D4A800')
        d.pieslice([sc(82), sc(160), sc(158), sc(215)],
                   start=0, end=180, fill=mouth)
        d.ellipse([sc(105), sc(190), sc(135), sc(210)], fill=tongue)
        for (sx, sy, sr) in [(28, 60, 9), (212, 50, 11),
                             (24, 190, 7), (216, 178, 8),
                             (120, 12, 8)]:
            pts = [(sc(px), sc(py)) for px, py in _star_points(sx, sy, sr, 0.4)]
            d.polygon(pts, fill='#BFF0FF')

    # 胡须
    for dy in (0, 12):
        d.line([(sc(40), sc(160 + dy)), (sc(12), sc(152 + dy))],
               fill=fur, width=int(3 * s))
        d.line([(sc(200), sc(160 + dy)), (sc(228), sc(152 + dy))],
               fill=fur, width=int(3 * s))

    return img.resize((size, size), Image.LANCZOS)
# ==================== ★ 新增结束 ====================


def work_window(now=None):
    """返回今天的 (work_start, work_end) datetime"""
    now = now or dt.datetime.now()
    ws = now.replace(hour=WORK_START[0], minute=WORK_START[1], second=0, microsecond=0)
    we = now.replace(hour=WORK_END[0], minute=WORK_END[1], second=0, microsecond=0)
    return ws, we


def schedule_next(data, now=None):
    """
    根据已喝进度动态计算下次提醒时间。
    """
    now = now or dt.datetime.now()
    ws, we = work_window(now)
    total_min = max(1, (we - ws).total_seconds() / 60)
    elapsed_min = max(0, (now - ws).total_seconds() / 60)

    drunk = data["drunk"]
    total = data["total"]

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

    next_time = now + dt.timedelta(minutes=interval)

    remaining = total - drunk
    remaining_min = (we - now).total_seconds() / 60
    if remaining > 0 and remaining_min <= interval * 3:
        n_reminders = max(1, int(remaining_min / interval))
        new_interval = remaining_min / n_reminders
        new_interval = max(MIN_INTERVAL_MIN, min(new_interval, remaining_min))
        next_time = now + dt.timedelta(minutes=new_interval)

    if next_time >= we:
        next_time = we - dt.timedelta(minutes=1)

    if next_time <= now:
        # 已无可排时间（如下班前最后一分钟），今天不再提醒，
        # 避免 next_remind 落在过去导致每秒连弹提醒窗
        data["next_remind"] = None
        save_data(data)
        return None

    data["next_remind"] = next_time.isoformat()
    save_data(data)
    return next_time


class WaterReminderApp:
    def __init__(self):
        self.data = load_data()
        self.tray = None
        self._tray_ready = False

        # ★ 新增：汤姆猫相关状态
        self.tom_label = None
        self._tom_photo = None          # 保持 PhotoImage 引用，防止 GC 后图片消失
        self._last_tom_pct = None       # 只在百分比变化时重绘，省 CPU

        # 主窗口
        self.root = tk.Tk()
        self.root.title("💧 每日喝水提醒")
        self.root.geometry("420x660")
        self.root.resizable(False, False)
        self.root.configure(bg="#F7FAFC")

        self.setup_style()
        self.setup_window_icon()

        self.build_ui()
        self.refresh()

        self.root.protocol("WM_DELETE_WINDOW", self.hide_to_tray)

        if HAS_PYSTRAY:
            self.start_tray()

        self.root.after(1000, self.tick)

    # ============ UI ============
    def setup_style(self):
        """把 ttk 进度条改成蓝色水感样式"""
        try:
            self.style = ttk.Style(self.root)
            if "clam" in self.style.theme_names():
                self.style.theme_use("clam")
            self.style.configure(
                "Water.Horizontal.TProgressbar",
                troughcolor="#E8F1FB",
                background="#2196F3",
                bordercolor="#E8F1FB",
                lightcolor="#2196F3",
                darkcolor="#2196F3",
                thickness=14,
            )
        except Exception as e:
            print(f"[warn] style setup: {e}", file=sys.stderr)

    def setup_window_icon(self):
        """生成并设置窗口图标"""
        if not HAS_PIL:
            return
        try:
            ico_path = DATA_DIR / "water.ico"
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            if not ico_path.exists():
                base = build_water_icon(64)
                base.save(ico_path, format="ICO",
                          sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64)])
            self.root.iconbitmap(default=str(ico_path))
            self._ico_path = ico_path
        except Exception as e:
            print(f"[warn] icon setup: {e}", file=sys.stderr)

    def build_ui(self):
        pad = dict(padx=20, pady=4)

        # 顶部标题
        head = tk.Frame(self.root, bg="#F7FAFC")
        head.pack(fill="x", **pad)
        tk.Label(
            head, text="💧 每日喝水提醒", font=("微软雅黑", 18, "bold"),
            bg="#F7FAFC", fg="#1565C0"
        ).pack()

        ws, we = work_window()
        sub = tk.Label(
            head,
            text=f"{today_str()}   ·   {ws.strftime('%H:%M')} - {we.strftime('%H:%M')}",
            font=("微软雅黑", 10),
            bg="#F7FAFC", fg="#666"
        )
        sub.pack()

        # 已喝量卡片
        card = tk.Frame(self.root, bg="#FFFFFF", bd=0, highlightbackground="#E0E6ED",
                        highlightthickness=1)
        card.pack(fill="x", pady=(8, 10), padx=20)

        tk.Label(
            card, text="今日已喝", font=("微软雅黑", 11),
            bg="#FFFFFF", fg="#888"
        ).pack(pady=(12, 0))

        num_row = tk.Frame(card, bg="#FFFFFF")
        num_row.pack()
        self.drunk_label = tk.Label(
            num_row, text="0", font=("微软雅黑", 38, "bold"),
            bg="#FFFFFF", fg="#1E88E5"
        )
        self.drunk_label.pack(side="left")
        self.total_label = tk.Label(
            num_row, text=f"/ {TOTAL_WATER_ML} ml",
            font=("微软雅黑", 13), bg="#FFFFFF", fg="#AAA"
        )
        self.total_label.pack(side="left", anchor="s", padx=(4, 0), pady=(0, 14))

        # 进度条
        self.progress = ttk.Progressbar(
            card, length=340, mode="determinate", maximum=100,
            style="Water.Horizontal.TProgressbar"
        )
        self.progress.pack(pady=(2, 4))
        self.percent_label = tk.Label(
            card, text="0% 完成", font=("微软雅黑", 10),
            bg="#FFFFFF", fg="#888"
        )
        self.percent_label.pack(pady=(0, 12))

        # ★ 新增：汤姆猫显示区（就插在卡片下方，"下次提醒"上方）
        if HAS_PIL:
            tom_wrap = tk.Frame(self.root, bg="#F7FAFC")
            tom_wrap.pack(pady=(2, 0))
            self.tom_label = tk.Label(tom_wrap, bg="#F7FAFC")
            self.tom_label.pack()

        # 下次提醒
        self.next_label = tk.Label(
            self.root, text="计算下次提醒中...",
            font=("微软雅黑", 11), bg="#F7FAFC", fg="#1E88E5"
        )
        self.next_label.pack(pady=(4, 6))

        # 快捷喝水按钮
        btn_frame = tk.Frame(self.root, bg="#F7FAFC")
        btn_frame.pack(pady=6)
        self.quick_btns = {}
        colors = {50: "#E3F2FD", 100: "#BBDEFB", 150: "#90CAF9", 200: "#64B5F6"}
        for amount, color in colors.items():
            btn = tk.Button(
                btn_frame, text=f"+{amount}ml", width=7, height=2,
                font=("微软雅黑", 10, "bold"), bg=color, fg="#0D47A1",
                activebackground="#42A5F5", activeforeground="white",
                relief="flat", bd=0,
                command=lambda a=amount: self.log_water(a)
            )
            btn.pack(side="left", padx=4)
            self.quick_btns[amount] = btn

        tk.Button(
            btn_frame, text="自定义", width=7, height=2,
            font=("微软雅黑", 10), bg="#FFF3E0", fg="#E65100",
            activebackground="#FFB74D", activeforeground="white",
            relief="flat", bd=0,
            command=self.custom_drink
        ).pack(side="left", padx=4)

        # 今日记录列表
        log_frame = tk.LabelFrame(
            self.root, text="今日记录", font=("微软雅黑", 10, "bold"),
            bg="#FFFFFF", bd=1, padx=8, pady=6
        )
        log_frame.pack(fill="both", expand=True, pady=(10, 6), padx=20)
        self.log_text = tk.Text(
            log_frame, height=3, font=("微软雅黑", 9),
            state="disabled", bg="#FAFAFA", fg="#333", wrap="word"
        )
        self.log_text.pack(fill="both", expand=True)

        # 底部操作按钮
        action_frame = tk.Frame(self.root, bg="#F7FAFC")
        action_frame.pack(pady=(2, 4))

        tk.Button(
            action_frame, text="暂停/恢复", width=9, height=1,
            font=("微软雅黑", 9), bg="#E0F7FA", fg="#006064",
            relief="flat", command=self.toggle_pause
        ).pack(side="left", padx=2)
        tk.Button(
            action_frame, text="重置今日", width=9, height=1,
            font=("微软雅黑", 9), bg="#FFEBEE", fg="#B71C1C",
            relief="flat", command=self.reset_today
        ).pack(side="left", padx=2)
        tk.Button(
            action_frame, text="隐藏托盘", width=9, height=1,
            font=("微软雅黑", 9), bg="#F3E5F5", fg="#4A148C",
            relief="flat", command=self.hide_to_tray
        ).pack(side="left", padx=2)
        tk.Button(
            action_frame, text="退出", width=9, height=1,
            font=("微软雅黑", 9), bg="#ECEFF1", fg="#37474F",
            relief="flat", command=self.quit
        ).pack(side="left", padx=2)

        # 状态栏
        self.status_label = tk.Label(
            self.root, text="", font=("微软雅黑", 9),
            bg="#F7FAFC", fg="#666"
        )
        self.status_label.pack(pady=(0, 6))

        # 按实际内容自适应窗口高度
        self.root.update_idletasks()
        need_h = self.root.winfo_reqheight()
        max_h = self.root.winfo_screenheight() - 120
        self.root.geometry(f"420x{min(need_h, max_h)}")

    # ============ ★ 新增：汤姆猫刷新 ============
    def update_tom(self):
        """按当前完成度刷新汤姆猫（只在百分比变化时才重绘）"""
        if not HAS_PIL or self.tom_label is None:
            return
        total = self.data["total"] or TOTAL_WATER_ML
        pct = min(100, int(self.data["drunk"] / total * 100))
        if pct == self._last_tom_pct:
            return
        self._last_tom_pct = pct
        try:
            img = get_tom_pil(pct, TOM_SIZE)
            self._tom_photo = ImageTk.PhotoImage(img)
            self.tom_label.configure(image=self._tom_photo)
        except Exception as e:
            print(f"[warn] tom refresh: {e}", file=sys.stderr)
    # ============ ★ 新增结束 ============

    # ============ 刷新 & 定时 ============
    def refresh(self):
        """刷新所有显示"""
        drunk = self.data["drunk"]
        total = self.data["total"]
        percent = min(100, int(drunk / total * 100))

        self.drunk_label.config(text=str(drunk))
        self.progress["value"] = percent
        self.percent_label.config(text=f"{percent}% 完成")

        self.update_tom()        # ★ 新增：刷新汤姆猫

        # 下次提醒
        now = dt.datetime.now()
        if self.data.get("paused"):
            self.next_label.config(text="⏸ 提醒已暂停", fg="#999")
        elif drunk >= total:
            self.next_label.config(text="✅ 已达成今日目标！", fg="#388E3C")
        elif self.data.get("next_remind"):
            try:
                next_t = dt.datetime.fromisoformat(self.data["next_remind"])
                delta = (next_t - now).total_seconds()
                if delta > 0:
                    h = int(delta // 3600)
                    m = int(delta % 3600 // 60)
                    s = int(delta % 60)
                    if h > 0:
                        self.next_label.config(
                            text=f"⏰ 下次提醒：{h}时{m}分{s}秒后", fg="#1E88E5"
                        )
                    else:
                        self.next_label.config(
                            text=f"⏰ 下次提醒：{m}分{s}秒后", fg="#1E88E5"
                        )
                # 注：到期弹窗统一由 check_reminder() 触发，这里只负责倒计时显示
            except Exception:
                pass

        # 状态栏
        ws, we = work_window(now)
        if now < ws:
            self.status_label.config(
                text=f"未到工作时段，{ws.strftime('%H:%M')} 开始提醒", fg="#888"
            )
        elif now >= we:
            remaining = total - drunk
            if remaining <= 0:
                self.status_label.config(text="🎉 完美完成，可以收工啦！", fg="#2E7D32")
            else:
                self.status_label.config(
                    text=f"已过下班时间，还差 {remaining}ml", fg="#EF6C00"
                )
        else:
            self.status_label.config(
                text=f"当前时间：{now.strftime('%H:%M:%S')}", fg="#888"
            )

        self.update_log_text()

        if HAS_PYSTRAY and self.tray:
            try:
                self.tray.title = f"💧 {drunk}/{total}ml"
            except Exception:
                pass

    def tick(self):
        """每秒定时任务"""
        try:
            self.refresh()
            self.check_reminder()
        except Exception as e:
            print(f"[err] tick: {e}", file=sys.stderr)
        self.root.after(1000, self.tick)

    def update_log_text(self):
        """更新今日记录列表"""
        self.log_text.config(state="normal")
        self.log_text.delete("1.0", "end")
        logs = self.data.get("logs", [])
        if not logs:
            self.log_text.insert("end", "（今日暂无记录，喝第一口水试试吧！）")
        else:
            recent = logs[-3:]
            start_idx = len(logs) - len(recent) + 1
            for i, log in enumerate(recent, start=start_idx):
                self.log_text.insert("end",
                    f"  {i}. {log['time']}  +{log['amount']}ml\n")
        self.log_text.config(state="disabled")

    # ============ 提醒逻辑 ============
    def check_reminder(self):
        """检查是否需要弹出提醒"""
        now = dt.datetime.now()
        ws, we = work_window(now)

        if now < ws or now >= we:
            if now >= we and self.data.get("next_remind"):
                self.data["next_remind"] = None
                save_data(self.data)
            return

        if self.data.get("paused"):
            return

        if self.data["drunk"] >= self.data["total"]:
            self.data["next_remind"] = None
            save_data(self.data)
            return

        if not self.data.get("next_remind"):
            schedule_next(self.data, now)
            return

        try:
            next_t = dt.datetime.fromisoformat(self.data["next_remind"])
        except Exception:
            self.data["next_remind"] = None
            save_data(self.data)
            return

        if now >= next_t:
            self.show_reminder()

    def show_reminder(self):
        """弹出提醒对话框"""
        now = dt.datetime.now()
        remaining = self.data["total"] - self.data["drunk"]

        win = tk.Toplevel(self.root)
        win.title("💧 喝水时间到！")
        win.resizable(False, False)
        win.attributes("-topmost", True)
        win.transient(self.root)
        win.configure(bg="#FFFFFF")

        painted = False
        if HAS_PIL:
            try:
                _pil = build_water_icon(76)
                _img = ImageTk.PhotoImage(_pil)
                lab = tk.Label(win, image=_img, bg="#FFFFFF")
                lab.image = _img
                lab.pack(pady=(18, 4))
                painted = True
            except Exception:
                painted = False
        if not painted:
            tk.Label(
                win, text="💧", font=("微软雅黑", 44),
                bg="#FFFFFF", fg="#1E88E5"
            ).pack(pady=(18, 4))

        tk.Label(
            win, text="该喝水啦！", font=("微软雅黑", 20, "bold"),
            bg="#FFFFFF", fg="#1565C0"
        ).pack()

        info = tk.Label(
            win,
            text=f"当前：{self.data['drunk']}ml   剩余：{remaining}ml\n"
                 f"目标：{self.data['total']}ml",
            font=("微软雅黑", 11),
            bg="#FFFFFF", fg="#555", justify="center"
        )
        info.pack(pady=14)

        btn_frame = tk.Frame(win, bg="#FFFFFF")
        btn_frame.pack(pady=6)
        colors = [(50, "#E3F2FD"), (100, "#BBDEFB"),
                  (150, "#90CAF9"), (200, "#64B5F6")]
        for amount, color in colors:
            tk.Button(
                btn_frame, text=f"喝 {amount}ml", width=12, height=1,
                font=("微软雅黑", 10, "bold"), bg=color, fg="#0D47A1",
                relief="flat", bd=0,
                command=lambda a=amount, w=win: (self.log_water(a), w.destroy())
            ).pack(pady=3)

        tk.Button(
            win, text="稍后再说（延后 10 分钟）", width=20,
            font=("微软雅黑", 10), bg="#ECEFF1", fg="#546E7A",
            relief="flat",
            command=lambda w=win: (self.defer_reminder(10), w.destroy())
        ).pack(pady=(12, 4))

        def skip_reminder(w):
            self.data["next_remind"] = None
            save_data(self.data)
            w.destroy()

        tk.Button(
            win, text="跳过本次", width=20,
            font=("微软雅黑", 9), bg="#FFFFFF", fg="#999",
            relief="flat",
            command=lambda w=win: skip_reminder(w)
        ).pack(pady=2)

        win.update_idletasks()
        _w = 340
        _h = min(win.winfo_reqheight(), win.winfo_screenheight() - 120)
        _sw, _sh = win.winfo_screenwidth(), win.winfo_screenheight()
        win.geometry(f"{_w}x{_h}+{(_sw - _w) // 2}+{max(20, (_sh - _h) // 3)}")

        try:
            self.root.bell()
        except Exception:
            pass

        self.data["next_remind"] = None
        save_data(self.data)

    def defer_reminder(self, minutes):
        """延后提醒"""
        now = dt.datetime.now()
        next_t = now + dt.timedelta(minutes=minutes)
        _, we = work_window()
        if next_t >= we:
            next_t = we - dt.timedelta(minutes=1)
        # 延后后已无可排时间（如临近下班），则今天不再提醒
        self.data["next_remind"] = next_t.isoformat() if next_t > now else None
        save_data(self.data)

    # ============ 喝水记录 ============
    def log_water(self, amount):
        """记录一次喝水"""
        if amount <= 0:
            return
        before = self.data["drunk"]
        total = self.data["total"]
        self.data["drunk"] = before + amount
        now = dt.datetime.now()
        self.data.setdefault("logs", []).append({
            "time": now.strftime("%H:%M"),
            "amount": amount,
        })
        # 只在"刚跨过目标线"时庆祝一次，避免达标后每记一笔都弹窗
        just_reached = before < total <= self.data["drunk"]
        self.data["next_remind"] = None
        save_data(self.data)
        self.refresh()

        if just_reached:
            messagebox.showinfo(
                "🎉 恭喜！",
                f"今日喝水目标已达成！\n共 {self.data['drunk']}ml，"
                f"继续保持健康习惯 💧",
                parent=self.root,
            )

    def custom_drink(self):
        """自定义喝水量"""
        dialog = tk.Toplevel(self.root)
        dialog.title("自定义喝水量")
        dialog.geometry("280x180")
        dialog.resizable(False, False)
        dialog.transient(self.root)

        tk.Label(
            dialog, text="请输入喝水量（ml）：",
            font=("微软雅黑", 11)
        ).pack(pady=(16, 8))

        entry = tk.Entry(dialog, font=("微软雅黑", 16), width=10, justify="center")
        entry.pack(pady=6)
        entry.focus_set()
        entry.insert(0, "200")

        def confirm():
            try:
                amount = int(entry.get())
                if amount <= 0 or amount > 2000:
                    raise ValueError("请输入 1-2000 之间的数字")
                dialog.destroy()
                self.log_water(amount)
            except Exception as e:
                messagebox.showerror("输入无效", str(e), parent=dialog)

        entry.bind("<Return>", lambda e: confirm())
        btns = tk.Frame(dialog)
        btns.pack(pady=10)
        tk.Button(btns, text="确定", width=8, command=confirm).pack(side="left", padx=6)
        tk.Button(btns, text="取消", width=8, command=dialog.destroy).pack(side="left", padx=6)

    # ============ 操作 ============
    def toggle_pause(self):
        self.data["paused"] = not self.data["paused"]
        if not self.data["paused"]:
            self.data["next_remind"] = None
        save_data(self.data)
        self.refresh()

    def reset_today(self):
        if messagebox.askyesno("确认重置", "确定重置今日所有喝水记录吗？", parent=self.root):
            self.data["drunk"] = 0
            self.data["logs"] = []
            self.data["next_remind"] = None
            save_data(self.data)
            self._last_tom_pct = None      # ★ 新增：强制汤姆猫回到干瘪表情
            self.refresh()

    # ============ 托盘 ============
    def start_tray(self):
        img = build_water_icon(64)
        if img is None:
            return

        def show_window(item=None):
            self.root.after(0, self.show_main)

        def quick_100(item=None):
            self.root.after(0, lambda: self.log_water(100))

        def toggle_pause_tray(item=None):
            self.root.after(0, self.toggle_pause)

        def quit_tray(item=None):
            self.root.after(0, self.quit)

        menu = pystray.Menu(
            pystray.MenuItem("显示主窗口", show_window, default=True),
            pystray.MenuItem("快速记录 +100ml", quick_100),
            pystray.MenuItem("暂停 / 恢复", toggle_pause_tray),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出", quit_tray),
        )
        self.tray = pystray.Icon("water_reminder", img, "💧 喝水提醒", menu)

        def run_tray():
            self._tray_ready = True
            self.tray.run()

        threading.Thread(target=run_tray, daemon=True).start()

    def show_main(self):
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def hide_to_tray(self):
        """最小化到托盘；若托盘不可用则直接退出"""
        if HAS_PYSTRAY and self.tray:
            self.root.withdraw()
        else:
            self.quit()

    def quit(self):
        if messagebox.askyesno("退出", "确定要退出喝水提醒吗？", parent=self.root):
            if HAS_PYSTRAY and self.tray:
                try:
                    self.tray.stop()
                except Exception:
                    pass
            self.root.destroy()

    # ============ 入口 ============
    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    if not HAS_PYSTRAY:
        print("提示：未安装 pystray / Pillow，将不显示系统托盘。",
              file=sys.stderr)
        print("如需托盘：pip install pystray pillow", file=sys.stderr)

    app = WaterReminderApp()
    app.run()
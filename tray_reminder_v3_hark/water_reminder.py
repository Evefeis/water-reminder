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
import os
import sys
import threading
from pathlib import Path

# 尝试加载可选依赖（Pillow 用于生成图标，pystray 用于系统托盘）
import importlib.util
HAS_PIL = importlib.util.find_spec("PIL") is not None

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


def work_window(now=None):
    """返回今天的 (work_start, work_end) datetime"""
    now = now or dt.datetime.now()
    ws = now.replace(hour=WORK_START[0], minute=WORK_START[1], second=0, microsecond=0)
    we = now.replace(hour=WORK_END[0], minute=WORK_END[1], second=0, microsecond=0)
    return ws, we


def schedule_next(data, now=None):
    """
    根据已喝进度动态计算下次提醒时间。
    - 基础节奏：每 BASE_INTERVAL_MIN 分钟一次
    - 若实际进度落后于期望进度（喝得少），缩短间隔加速提醒
    - 若实际进度超前，适度延长间隔
    - 临近下班时会压缩剩余水量到剩余时间
    """
    now = now or dt.datetime.now()
    ws, we = work_window(now)
    total_min = max(1, (we - ws).total_seconds() / 60)
    elapsed_min = max(0, (now - ws).total_seconds() / 60)

    drunk = data["drunk"]
    total = data["total"]

    # 期望此时应喝下的量
    expected = min(total, (elapsed_min / total_min) * total)
    deviation = drunk - expected  # >0 喝多了, <0 喝少了

    interval = BASE_INTERVAL_MIN
    if deviation <= -100:
        # 落后较多，压缩到最短间隔
        interval = MIN_INTERVAL_MIN
    elif deviation <= -30:
        interval = 35
    elif deviation >= 150:
        interval = MAX_INTERVAL_MIN
    elif deviation >= 60:
        interval = 70

    next_time = now + dt.timedelta(minutes=interval)

    # 临近下班：若剩余时间不足以按当前节奏完成，则拉紧节奏
    remaining = total - drunk
    remaining_min = (we - now).total_seconds() / 60
    if remaining > 0 and remaining_min <= interval * 3:
        # 至少还要提醒几次，尽量平均分布
        n_reminders = max(1, int(remaining_min / interval))
        new_interval = remaining_min / n_reminders
        new_interval = max(MIN_INTERVAL_MIN, min(new_interval, remaining_min))
        next_time = now + dt.timedelta(minutes=new_interval)

    # 不允许超过下班时间
    if next_time >= we:
        # 修复：原来无条件钳到「下班前 1 分钟」。若此刻已过 18:29，钳出来的
        # 时间早于现在 -> 每秒都触发 -> 弹窗刷屏。离下班不足一个最短间隔就收工。
        if (we - now).total_seconds() < MIN_INTERVAL_MIN * 60:
            if data.get("next_remind"):
                data["next_remind"] = None
                save_data(data)
            return None
        next_time = we - dt.timedelta(minutes=1)

    data["next_remind"] = next_time.isoformat()
    save_data(data)
    return next_time


class WaterReminderApp:
    def __init__(self):
        self.data = load_data()
        self.tray = None
        self._tray_ready = False
        self._remind_win = None      # 同一时间只保留一个提醒窗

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

        # 关闭窗口时最小化到托盘
        self.root.protocol("WM_DELETE_WINDOW", self.hide_to_tray)

        # 启动托盘（如有）
        if HAS_PYSTRAY:
            self.start_tray()

        # 1 秒定时刷新
        self.root.after(1000, self.tick)

    # ============ UI ============
    def setup_style(self):
        """把 ttk 进度条改成蓝色水感样式"""
        try:
            self.style = ttk.Style(self.root)
            # clam 主题允许自定义进度条配色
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

        # 日期 + 工作时段
        ws, we = work_window()
        self.sub_label = sub = tk.Label(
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

        # 按实际内容自适应窗口高度，避免底部按钮被裁切
        self.root.update_idletasks()
        need_h = self.root.winfo_reqheight()
        max_h = self.root.winfo_screenheight() - 120
        self.root.geometry(f"420x{min(need_h, max_h)}")

    # ============ 刷新 & 定时 ============
    def refresh(self):
        """刷新所有显示"""
        drunk = self.data["drunk"]
        total = self.data["total"]
        percent = min(100, int(drunk / total * 100))

        self.drunk_label.config(text=str(drunk))
        self.progress["value"] = percent
        self.percent_label.config(text=f"{percent}% 完成")

        # 下次提醒（这里只负责显示；触发提醒统一由 check_reminder 负责，
        # 原来这里也会触发，和 check_reminder 形成两条路径）
        now = dt.datetime.now()
        ws, we = work_window(now)
        self.sub_label.config(
            text=f"{today_str()}   ·   {ws.strftime('%H:%M')} - {we.strftime('%H:%M')}")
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
                else:
                    self.next_label.config(text="⏰ 现在就该喝了", fg="#1E88E5")
            except Exception:
                pass
        elif ws <= now < we and (we - now).total_seconds() < MIN_INTERVAL_MIN * 60:
            self.next_label.config(text="快下班了，今天不再提醒", fg="#999")

        # 状态栏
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

        # 更新记录列表
        self.update_log_text()

        # 更新托盘标题
        if HAS_PYSTRAY and self.tray:
            try:
                self.tray.title = f"💧 {drunk}/{total}ml"
            except Exception:
                pass

    def tick(self):
        """每秒定时任务"""
        try:
            # 跨天：程序开着过夜时，第二天要重新开始计数
            if self.data.get("date") != today_str():
                self.data = load_data()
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
            recent = logs[-3:]                      # 显示最近 3 条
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

        # 未到工作时间或已下班：跳过提醒（但保持状态）
        if now < ws or now >= we:
            # 下班后清空待提醒，避免加班时打扰
            if now >= we and self.data.get("next_remind"):
                self.data["next_remind"] = None
                save_data(self.data)
            return

        if self.data.get("paused"):
            return

        # 目标已达成
        if self.data["drunk"] >= self.data["total"]:
            self.data["next_remind"] = None
            save_data(self.data)
            return

        # 首次或没有下次时间，计算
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
        """弹出提醒对话框（已有提醒窗时只把它提到最前，不再叠一个新的）"""
        self.data["next_remind"] = None
        save_data(self.data)
        old = self._remind_win
        if old is not None:
            try:
                if old.winfo_exists():
                    old.deiconify()
                    old.lift()
                    self.root.bell()
                    return
            except Exception:
                pass
        remaining = self.data["total"] - self.data["drunk"]

        win = tk.Toplevel(self.root)
        self._remind_win = win
        win.title("💧 喝水时间到！")
        win.resizable(False, False)
        win.attributes("-topmost", True)
        win.transient(self.root)
        win.configure(bg="#FFFFFF")

        # 顶部水滴图标：优先用图片（避免大号 emoji 被渲染成黑白）
        painted = False
        if HAS_PIL:
            try:
                from PIL import ImageTk
                _pil = build_water_icon(76)
                _img = ImageTk.PhotoImage(_pil)
                lab = tk.Label(win, image=_img, bg="#FFFFFF")
                lab.image = _img          # 保持引用，防止被回收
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

        # 按内容自适应高度并居中显示，避免按钮被裁切
        win.update_idletasks()
        _w = 340
        _h = min(win.winfo_reqheight(), win.winfo_screenheight() - 120)
        _sw, _sh = win.winfo_screenwidth(), win.winfo_screenheight()
        win.geometry(f"{_w}x{_h}+{(_sw - _w) // 2}+{max(20, (_sh - _h) // 3)}")

        # 播放提示音（Win10/11 内置系统提示）
        try:
            self.root.bell()
        except Exception:
            pass

    def defer_reminder(self, minutes):
        """延后提醒"""
        now = dt.datetime.now()
        next_t = now + dt.timedelta(minutes=minutes)
        _, we = work_window(now)
        if next_t >= we:
            next_t = we - dt.timedelta(minutes=1)
        self.data["next_remind"] = next_t.isoformat() if next_t > now else None
        save_data(self.data)

    # ============ 喝水记录 ============
    def log_water(self, amount):
        """记录一次喝水"""
        if amount <= 0:
            return
        self.data["drunk"] += amount
        now = dt.datetime.now()
        self.data.setdefault("logs", []).append({
            "time": now.strftime("%H:%M"),
            "amount": amount,
        })
        # 目标达成时提前庆祝
        reached = self.data["drunk"] >= self.data["total"]
        if reached:
            self.data["next_remind"] = None
        else:
            self.data["next_remind"] = None  # 让 check_reminder 重新计算
        save_data(self.data)
        self.refresh()

        if reached:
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
                if amount <= 0 or amount > 3000:
                    raise ValueError("请输入 1-3000 之间的数字")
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
            self.data["next_remind"] = None  # 恢复时重新计算
        save_data(self.data)
        self.refresh()

    def reset_today(self):
        if messagebox.askyesno("确认重置", "确定重置今日所有喝水记录吗？", parent=self.root):
            self.data["drunk"] = 0
            self.data["logs"] = []
            self.data["next_remind"] = None
            save_data(self.data)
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
        self.show_main()      # 从托盘退出时窗口是隐藏的，确认框会跟着看不见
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
    # 若 pystray 未安装，给出提示但不阻塞主功能
    if not HAS_PYSTRAY:
        print("提示：未安装 pystray / Pillow，将不显示系统托盘。",
              file=sys.stderr)
        print("如需托盘：pip install pystray pillow", file=sys.stderr)

    app = WaterReminderApp()
    app.run()

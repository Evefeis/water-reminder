# -*- coding: utf-8 -*-
"""
托盘应用：pystray 图标 + 菜单 + 提醒心跳。

线程模型（注意加锁）：
  - pystray 菜单回调跑在托盘线程
  - check()/tick_loop 跑在心跳线程
  - tkinter 回调跑在主线程（通过 display._defer 转交）
  三处都会读写 self.data，所以所有变更都包在 self._lock 里。
"""
import ctypes
import datetime as dt
import threading
import time

import pystray

from .assets import draw_tray_icon
from .autostart import (
    AUTOSTART_OPT_OUT,
    is_autostart_enabled,
    set_autostart,
)
from .config import (
    ADD_HARD_CAP_ML,
    AMOUNT_MAX_ML,
    AMOUNT_MIN_ML,
    FIRST_RUN_FLAG,
    QUICK_CUPS,
    QUICK_SIPS,
    SNOOZE_MINUTES,
    TICK_SECONDS,
    TRAY_HELP_TEXT,
    TRIM_EVERY_SECONDS,
    WELCOME_TEXT,
)
from .schedule import (
    is_lunch,
    is_weekend,
    lunch_window,
    schedule_next,
    snooze_to,
    work_window,
)
from .storage import (
    is_sound_enabled,
    load_data,
    log_error,
    save_data,
    set_daily_goal,
    set_sound_enabled,
    today_str,
    trim_memory,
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


class TrayApp:
    def __init__(self, silent=False):
        self.data = load_data()
        self.silent = silent
        self.icon = None
        self._stop = threading.Event()
        self.display = None             # 任务栏显示窗口（主线程持有）
        self.display_wanted = True      # 是否显示在任务栏上
        # 数据锁：add/undo/check 等跑在不同线程，读-改-写必须互斥
        self._lock = threading.Lock()

    # ---------- 菜单 ----------
    def build_menu(self):
        I, M = pystray.MenuItem, pystray.Menu

        def progress_label(item):
            d = self.data
            pct = min(100, int(d["drunk"] / d["total"] * 100))
            return f"今日  {d['drunk']} / {d['total']} ml   ({pct}%)"

        def next_label(item):
            d = self.data
            now = dt.datetime.now()
            if d.get("paused"):
                return "提醒已暂停"
            if is_weekend(now):
                return "周末不提醒"
            if d["drunk"] >= d["total"]:
                return "今日目标已达成"
            nr = d.get("next_remind")
            if not nr:
                return "正在排程…"
            try:
                ntd = dt.datetime.fromisoformat(nr)
                delta = (ntd - now).total_seconds()
            except Exception:
                return "正在排程…"
            if is_lunch(now) and ntd >= lunch_window(now)[1]:
                return "午休中  12:00-13:30 后恢复"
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
            I(f"推迟 {SNOOZE_MINUTES} 分钟",
              lambda icon=None, item=None: self.snooze()),
            I("在任务栏显示进度", self.toggle_display,
              checked=lambda item: self.display_wanted),
            I("桌面悬浮窗（Tom）", self.toggle_float,
              checked=lambda item: bool(
                  getattr(getattr(self, "display", None),
                          "float_enabled", False))),
            I("提示音", self.toggle_sound,
              checked=lambda item: is_sound_enabled()),
            I("开机自动启动", self.toggle_autostart,
              checked=lambda item: is_autostart_enabled()),
            I("修改今日目标…", self.ask_goal),
            I("重置今日数据", self.reset_today),
            M.SEPARATOR,
            I("退出", self.quit),
        )

    # ---------- 记录 ----------
    def add(self, amount):
        """记录一次喝水，返回累计已喝量"""
        try:
            amount = int(amount)
        except Exception:
            return self.data.get("drunk", 0)
        if amount <= 0:
            return self.data.get("drunk", 0)
        if amount > ADD_HARD_CAP_ML:
            # 硬上限：防脚本误触/手滑多按零，一次记 5 升以上肯定不对
            log_error(f"add 拒绝异常水量: {amount} ml")
            return self.data.get("drunk", 0)

        goal_hit = False
        with self._lock:
            d = self.data
            before = d.get("drunk", 0)
            d["drunk"] = before + amount
            d.setdefault("logs", []).append({
                "time": dt.datetime.now().strftime("%H:%M"),
                "amount": amount,
            })
            d["next_remind"] = None          # 按最新进度重排下一次提醒
            save_data(d)
            # 只在「刚好达成」那一刻提示一次，避免重复打扰
            if before < d["total"] <= d["drunk"]:
                goal_hit = True
            drunk = d["drunk"]
        self.refresh_icon()
        if goal_hit:
            self.notify("今日目标达成！", f"共喝了 {drunk} ml，很棒")
        return drunk

    def undo_last(self):
        """撤销最近一次记录，返回被撤销的那条（没有则返回 None）"""
        with self._lock:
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

    def snooze(self, minutes=SNOOZE_MINUTES, icon=None, item=None):
        """推迟提醒：把下一次提醒往后挪 minutes 分钟（不会挪到下班后）。"""
        with self._lock:
            nt = snooze_to(self.data, minutes)
        self.notify("已推迟", f"{minutes} 分钟后再提醒你喝水")
        return nt

    def set_goal(self, amount, icon=None, item=None):
        """修改今日目标（ml），同时记住偏好，明天沿用。"""
        try:
            amount = int(amount)
        except Exception:
            return
        if amount <= 0:
            return
        with self._lock:
            d = self.data
            d["total"] = set_daily_goal(amount)
            d["next_remind"] = None          # 目标变了，按新目标重排
            save_data(d)
            total = d["total"]
        self.refresh_icon()
        self.notify("目标已更新", f"今日目标 {total} ml，明天会沿用")

    def ask_goal(self, icon=None, item=None):
        """托盘菜单里的「修改今日目标…」入口，转交给任务栏显示窗口处理"""
        disp = getattr(self, "display", None)
        if disp is not None:
            try:
                disp._defer(disp._ask_goal)
                return
            except Exception as e:
                log_error(f"ask_goal forward failed: {e}")
        self.notify("修改今日目标", "请在任务栏进度菜单中修改")

    def toggle_sound(self, icon=None, item=None):
        """提示音开关"""
        target = not is_sound_enabled()
        set_sound_enabled(target)
        self.notify("提示音已开启" if target else "提示音已关闭",
                    "只关声音，弹窗提醒不受影响" if not target else "")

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
        if not is_sound_enabled():
            return
        try:
            import winsound
            winsound.MessageBeep(winsound.MB_ICONASTERISK)
        except Exception:
            pass

    def show_tray_help(self, icon=None, item=None):
        """随时可查：怎么把图标固定到任务栏可见区"""
        _popup(TRAY_HELP_TEXT, "如何把图标固定到任务栏")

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
                    if AMOUNT_MIN_ML <= amt <= AMOUNT_MAX_ML:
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
        弹出曲线窗口，直观展示喝水进度（可往前翻 7 天）。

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
        with self._lock:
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
        with self._lock:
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
        with self._lock:
            self._check_locked()

    def _check_locked(self):
        """check 的本体：调用者必须已持有 self._lock。"""
        now = dt.datetime.now()

        # 跨天自动重置
        if self.data.get("date") != today_str():
            self.data = load_data()
            self.refresh_icon()

        # 周末全天静默（欢迎文案里承诺过的行为）
        if is_weekend(now):
            return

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
            self._remind_locked()

    def _remind_locked(self):
        """发一次提醒：调用者必须已持有 self._lock。"""
        d = self.data
        remain = d["total"] - d["drunk"]
        # notify 可能弹系统通知，先把数据落盘再通知，避免通知卡住时锁太久
        d["next_remind"] = None
        save_data(d)
        # 注意：notify 在锁内调用 —— 它只读 icon，不碰 self.data，不会死锁
        self.notify(
            "该喝水啦",
            f"已喝 {d['drunk']} ml，还差 {remain} ml\n右键托盘图标可快速记录"
        )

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

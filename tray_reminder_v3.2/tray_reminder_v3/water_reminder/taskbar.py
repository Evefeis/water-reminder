# -*- coding: utf-8 -*-
"""
任务栏常驻显示：在任务栏上常驻一行进度（类似 TrafficMonitor 的网速显示）。

实现要点：
  - tkinter 无边框窗口 overrideredirect(True)
  - **挂成任务栏（Shell_TrayWnd）的子窗口**，而不是做置顶的浮动窗口。
    任务栏自己是置顶窗口，而且会同步把自己重新提到置顶带最前面 ——
    实测连续 20 次 SetWindowPos(HWND_TOPMOST) 都压不过它，浮动窗口
    会被整个盖住。
  - 用 -transparentcolor 抠掉背景，只留文字，视觉上"长"在任务栏里。
    注意：抠图必须在「挂上任务栏之后」设，顺序颠倒就永远画不出来。
  - 鼠标交互走全局鼠标钩子（见 mouse_hook.MouseWatcher）：抠掉的透明区
    点击会穿透，而钩子只按坐标判定，跟谁在 Z 序上面无关。
  - tkinter 必须跑在主线程，pystray 跑在子线程（见 main.py）

悬浮窗与曲线窗已抽成独立类（floatwin.FloatWindow / chart.ChartWindow），
这里只负责组装与委托。
"""
import ctypes
import datetime as dt
import os
import queue
import time
from ctypes import wintypes

from PIL import Image

from .assets import tom_gray, tom_photo_bytes, tom_source_images
from .chart import ChartWindow
from .config import (
    AMOUNT_MAX_ML,
    AMOUNT_MIN_ML,
    CFG_DISPLAY_POS,
    GOAL_MAX_ML,
    GOAL_MIN_ML,
    QUICK_CUPS,
    QUICK_SIPS,
    TOP_KEEP_MS,
    TOTAL_WATER_ML,
)
from .floatwin import FloatWindow
from .mouse_hook import MouseWatcher
from .schedule import (
    is_lunch,
    is_weekend,
    lunch_window,
)
from .storage import (
    DATA_DIR,
    is_sound_enabled,
    load_config,
    log_error,
    save_config,
    trim_memory,
)


class TaskbarDisplay:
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
        #   真正显示的窗口用 Toplevel ——任务栏重建时被 explorer 连坐销毁的
        #   只是 Toplevel，解释器和消息泵毫发无损。
        #   为什么必须这样：实测重建路径「destroy 唯一 root 再 tk.Tk()」
        #   会让新窗口永远 unmapped（Tk 内部 map 状态死锁），
        #   表现正是「一切状态正常、屏幕上却什么都没有」。
        self.tk_root = tk.Tk()
        self.tk_root.title("喝水提醒内核")
        self.tk_root.withdraw()

        self.cfg = load_config()
        # 用户拖动过的位置 [x, y]，用的是**任务栏客户区坐标**；
        # 为空表示用默认位置。
        self._manual_pos = self.cfg.get(CFG_DISPLAY_POS)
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

        # ---- 悬浮窗（Tom）与曲线窗：独立类，只在这里组装 ----
        self.float_win = FloatWindow(self)
        self.chart_win = ChartWindow(self)
        self._float_menu_press = None  # 悬浮窗选项面板按下时的行号（抬起时配对）

        # 位置一旦存到任务栏之外（误拖动、换分辨率、任务栏换边），窗口就再也
        # 看不见了 —— 现象正是「程序在运行，但屏幕上找不到」。所以加载时必须
        # 校验一次，不可信就丢掉、回到默认位置。
        if self._manual_pos and not self._pos_ok(self._manual_pos):
            log_error(f"丢弃无效的显示位置 {self._manual_pos}")
            self._manual_pos = None
            self.cfg[CFG_DISPLAY_POS] = None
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
        # ★ Toplevel 而非 tk.Tk()：master 是常驻的 tk_root。任务栏重建时
        #   只重建这个 Toplevel，解释器/事件泵不重建，从根上避开
        #   「重建后永不 map」的死锁。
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
        #   泵光事件队列。实测重建场景下窗口可能停在 withdrawn，
        #   在挂靠现场先拉一把，比事后巡检快。
        try:
            self.root.deiconify()
            self.root.update()
            if not self.root.winfo_ismapped():
                log_error(f"挂靠后 map 异常 wm_state={self.root.wm_state()}")
        except Exception as e:
            log_error(f"post-attach map failed: {e}")

        # ---- 悬浮窗：等主窗站稳再建，避免和挂靠抢事件队列 ----
        if self.float_win.enabled:
            self.root.after(300, self.float_win.build)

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
        是否踩中是随机的。所以除了 Shell_TrayWnd，还要等 TrayNotifyWnd
        （托盘区，任务栏最后一批就绪的部件之一）出现，再额外稳 300ms 才动手。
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
        分层窗口一旦挂到别的进程下，DWM 就再也不合成它，而且补救不回来。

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
        和新建的窗口叠在一起。所以这里：句柄取不到也要照常 destroy
        （Tk 自己会处理已死窗口），最后再按标题把任务栏下所有残留清一遍。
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

            # 悬浮窗挂在旧 root 下，随之一并没了 —— 建个新的，按配置恢复
            self.float_win = FloatWindow(self)
            if self.float_win.enabled:
                self.root.after(300, self.float_win.build)

            # 在新 root 上重新点火（旧链子已被 _cancel_afters 断掉）
            self.root.after(30, self._watch_loop)
            self.root.after(1000, self._tick)
            self.root.after(20000, self._redraw_loop)
            # ★ 重建后 map 状态自愈探针：实测重建后 Tk 内部可能停在
            #   unmapped 状态。这里定期检查 winfo_ismapped，发现没 map
            #   就用「state normal + deiconify + update() 强驱事件队列」拉回来。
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
        在任务栏上。所以两个地方都要扫：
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
        fw = self.float_win
        if w is None:
            return
        while True:
            try:
                kind, x, y = w.events.get_nowait()
            except queue.Empty:
                return
            if kind == MouseWatcher.WM_LBUTTONDOWN:
                # 悬浮窗选项面板优先：点面板某一行的按下要记住行号，抬起时执行
                row = fw.menu_hit(x, y) if fw else None
                if row is not None:
                    self._float_menu_press = row
                    continue
                # 点面板之外的地方 -> 收起面板
                if fw is not None and fw.menu_open and not fw.hit(x, y):
                    fw.close_menu()
                # 悬浮窗优先：它有自己的命中区与拖动语义
                if fw is not None and not self._menu_open:
                    if fw.hit(x, y):
                        fw.on_press(x, y)
                        continue
                if self._accepting_input() and self._hit(x, y):
                    gx, gy = self._display_xy()
                    now_ts = time.time()
                    self._hook_drag = {"sx": x, "sy": y, "ox": gx, "oy": gy,
                                       "moved": False,
                                       "start": now_ts, "seen": now_ts}
            elif kind == MouseWatcher.WM_LBUTTONUP:
                # 面板选项：按下和抬起都落在同一行才算选中（防误触）
                press = self._float_menu_press
                self._float_menu_press = None
                if press is not None:
                    if fw is not None and fw.menu_hit(x, y) == press:
                        fw.choose(press)
                    continue
                # 悬浮窗拖动收尾
                if fw is not None and fw.dragging:
                    fw.on_release(x, y)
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
                if fw is not None and fw.hit(x, y):
                    fw.close_menu()
                    continue
                if self._accepting_input() and self._hit(x, y):
                    self.show_quick_menu(x, y)

    def _track_drag(self):
        """
        按住拖动时跟住光标（任务栏显示窗口）。

        钩子只放行点击事件，移动事件一律丢弃（否则每秒上百条会拖慢系统），
        所以这里主动轮询光标位置和左键状态来补。

        这里有个坑：左键的物理状态是「立刻」变化的，而抬起事件要排队等
        下一轮轮询才拿得到。如果在两者之间抢先判断「已经松手」就把拖动
        状态清掉，那个抬起事件到达时就会因为状态为空而被直接丢弃 ——
        表现为「点了没反应」，而且是随机复现。所以松手后不立刻收尾，
        留给抬起事件去处理，只在事件真的丢了（1 秒还没到）时才兜底。
        """
        # 悬浮窗拖动优先：它有自己的轮询逻辑
        fw = self.float_win
        if fw is not None and fw.track_drag():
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
            self.cfg[CFG_DISPLAY_POS] = [int(self._manual_pos[0]),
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
            self.cfg[CFG_DISPLAY_POS] = None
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

        故障画像：任务栏重建后，新窗口在 Win32 层 visible/几何/挂靠全部健康，
        但 Tk 内部停在 unmapped —— winfo_ismapped()=0、deiconify 无效、
        几何不提交、Canvas 不渲染、GDI 表面读到的是父窗口底色，DWM 自然
        不合成，屏幕上就是空的。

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
                if self.float_win is not None:
                    self.float_win.refresh()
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
        return drunk, total, remain, pct

    def _next_remind_text(self):
        d = self.app.data
        if d.get("paused"):
            return "提醒已暂停"
        if is_weekend():
            return "周末不提醒"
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
            return "午休中 12:00-13:30 不提醒"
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
            self.cfg[CFG_DISPLAY_POS] = None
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

            m.add_command(label="查看今日记录（曲线）",
                          command=lambda: self._defer(self._show_chart))
            m.add_command(label="继续提醒" if d.get("paused") else "暂停提醒",
                          command=lambda: self._defer(self.app.toggle_pause))
            m.add_command(label="推迟 15 分钟",
                          command=lambda: self._defer(self.app.snooze))
            m.add_command(label=("关闭提示音" if is_sound_enabled()
                                 else "开启提示音"),
                          command=lambda: self._defer(self.app.toggle_sound))
            m.add_command(label="修改今日目标…",
                          command=lambda: self._defer(self._ask_goal))
            m.add_separator()
            m.add_command(label="隐藏任务栏显示",
                          command=lambda: self._defer(self._hide_self))
            m.add_command(label="复位到任务栏",
                          command=lambda: self._defer(self._reset_pos))
            m.add_command(label="显示自检（放大 3 秒）",
                          command=lambda: self._defer(self._selfcheck))
            m.add_separator()
            m.add_command(label="退出",
                          command=lambda: self._defer(self.app.quit))

            self._popup_menu(m, x, y)
        except Exception as e:
            log_error(f"quick menu failed: {e}")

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
            if v < AMOUNT_MIN_ML or v > AMOUNT_MAX_ML:
                tip.config(text=f"请输入 {AMOUNT_MIN_ML} ~ {AMOUNT_MAX_ML} 之间的数值")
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

        self._show_panel(win, entry)

    def _ask_goal(self):
        """修改今日目标：预设档位 + 自定义输入，Enter 确认 / Esc 取消"""
        tk = self.tk
        d = self.app.data
        cur = d.get("total", TOTAL_WATER_ML)

        win = tk.Toplevel(self.root)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.configure(bg="#0D1117")

        body = tk.Frame(win, bg="#161B22", highlightthickness=1,
                        highlightbackground="#2D333B")
        body.pack(fill="both", expand=True, padx=1, pady=1)

        tk.Label(body, text="今日目标（ml）", bg="#161B22", fg="#E6EDF3",
                 font=("微软雅黑", 10, "bold")).pack(anchor="w", padx=14,
                                                     pady=(12, 1))
        tk.Label(body, text=f"当前 {cur} ml · 已喝 {d.get('drunk', 0)} ml",
                 bg="#161B22", fg="#8B949E",
                 font=("微软雅黑", 8)).pack(anchor="w", padx=14)

        var = tk.StringVar(value=str(cur))
        prow = tk.Frame(body, bg="#161B22")
        prow.pack(fill="x", padx=14, pady=(8, 0))
        for amt in (1500, 2000, 2500, 3000):
            b = tk.Button(prow, text=str(amt), width=6, relief="flat",
                          font=("微软雅黑", 9), bg="#21262D", fg="#C9D1D9",
                          activebackground="#30363D", activeforeground="#FFFFFF",
                          cursor="hand2",
                          command=lambda a=amt: var.set(str(a)))
            b.pack(side="left", padx=(0, 6))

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
                tip.config(text="请输入数字，例如 2000")
                return
            if v < GOAL_MIN_ML or v > GOAL_MAX_ML:
                tip.config(text=f"请输入 {GOAL_MIN_ML} ~ {GOAL_MAX_ML} 之间的数值")
                return
            close()
            self.app.set_goal(v)
            self.refresh()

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

        self._show_panel(win, entry)

    def _show_panel(self, win, entry):
        """
        输入面板的通用收尾：抢热区、定位到任务栏上方、grab 焦点。

        _ask_amount / _ask_goal 共用。面板弹出期间先让出热区，避免热区压在
        上面；同时丢掉残留点击，免得面板刚出现就被下一次点击弄乱。
        """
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
            log_error(f"panel grab failed: {e}")
        entry.focus_force()
        entry.select_range(0, "end")
        entry.icursor("end")

    def _hide_self(self):
        self.app.display_wanted = False

    # ---------- 悬浮窗 / 曲线窗：委托 ----------
    def _toggle_float(self):
        """托盘菜单里开关悬浮窗（转交 FloatWindow）。"""
        if self.float_win is not None:
            self.float_win.toggle()

    @property
    def float_enabled(self):
        fw = self.float_win
        return bool(fw is not None and fw.enabled)

    def _show_chart(self):
        """在主线程里打开/前置曲线窗口（转交 ChartWindow）。"""
        if self.chart_win is not None:
            self.chart_win.show()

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
        self.float_win = FloatWindow(self)
        if self.float_win.enabled:
            self.root.after(300, self.float_win.build)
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

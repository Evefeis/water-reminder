# -*- coding: utf-8 -*-
"""
入口：单实例检查 -> 开机自启 -> 托盘 + 任务栏显示。

线程分工：
  - 主线程：tkinter（任务栏显示窗口），必须是它
  - 子线程：pystray 托盘消息循环（Windows 上允许这么做）
  - 心跳线程：提醒检查（TrayApp.tick_loop）
  - 钩子线程：全局鼠标监听（MouseWatcher）
"""
import ctypes
import sys
import threading
import time
import traceback

from .autostart import ensure_autostart
from .config import MUTEX_NAME
from .storage import log_error, stdout_to_devnull, trim_memory
from .taskbar import TaskbarDisplay
from .tray import TrayApp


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


def main():
    stdout_to_devnull()
    _setup_dpi_awareness()

    # 单实例：避免开机自启 + 手动双击造成重复运行
    k32 = ctypes.windll.kernel32
    h = k32.CreateMutexW(None, False, MUTEX_NAME)
    try:
        if k32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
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
    finally:
        try:
            k32.CloseHandle(h)
        except Exception:
            pass

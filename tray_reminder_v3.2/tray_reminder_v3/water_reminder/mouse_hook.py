# -*- coding: utf-8 -*-
"""
全局鼠标监听：低级鼠标钩子（WH_MOUSE_LL）。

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
import ctypes
import queue
import threading
from ctypes import wintypes

from .storage import log_error


class MouseWatcher:
    WH_MOUSE_LL = 14
    WM_LBUTTONDOWN = 0x0201
    WM_LBUTTONUP = 0x0202
    WM_RBUTTONDOWN = 0x0204

    # 只放行这三类。鼠标移动每秒上百次，全部入队会把 Python 队列撑爆，
    # 白白吃掉 CPU —— 拖动时改用主线程轮询光标位置来跟。
    WANTED = (WM_LBUTTONDOWN, WM_LBUTTONUP, WM_RBUTTONDOWN)

    def __init__(self):
        self.events = queue.Queue()
        self.installed = False
        self._hook = None
        self._proc = None
        self._thread = None
        self._stop_evt = threading.Event()
        self._tid = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="mouse-watcher")
        self._thread.start()

    def stop(self):
        """
        停掉监听并退出钩子线程。

        原来只调 UnhookWindowsHookEx，线程里的 GetMessageW 消息循环还在空转，
        线程永远不退出。这里补上：先发 WM_QUIT 让消息循环返回，再等线程收尾。
        """
        self._stop_evt.set()
        try:
            if self._hook:
                ctypes.windll.user32.UnhookWindowsHookEx(self._hook)
        except Exception:
            pass
        self._hook = None
        self.installed = False
        try:
            # 0x0012 = WM_QUIT：让 _run 里的 GetMessageW 返回 0，线程自然退出
            if self._tid:
                ctypes.windll.user32.PostThreadMessageW(self._tid, 0x0012, 0, 0)
        except Exception:
            pass
        try:
            if self._thread and self._thread.is_alive():
                self._thread.join(timeout=2.0)
        except Exception:
            pass

    def _run(self):
        u32 = ctypes.windll.user32
        k32 = ctypes.windll.kernel32
        wanted = self.WANTED
        try:
            self._tid = k32.GetCurrentThreadId()
        except Exception:
            self._tid = None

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
        while not self._stop_evt.is_set():
            ret = u32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if ret <= 0:
                break                      # WM_QUIT 或出错：退出线程
            u32.TranslateMessage(ctypes.byref(msg))
            u32.DispatchMessageW(ctypes.byref(msg))
        try:
            if self._hook:
                u32.UnhookWindowsHookEx(self._hook)
        except Exception:
            pass
        self._hook = None
        self.installed = False

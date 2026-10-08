# -*- coding: utf-8 -*-
"""
验证全局鼠标钩子（WH_MOUSE_LL）：
  1. 能否装上
  2. 能否收到注入的点击（SendInput 会走低级钩子链）
  3. 钩子里拿到的坐标是不是物理像素（和 GetCursorPos / Tk 几何一致）

本机 150% 缩放，坐标口径对不上就会「点到别处」，所以这一步必须过。
"""
import ctypes
import queue
import sys
import threading
import time
from ctypes import wintypes

sys.path.insert(0, ".")

from tray_reminder import MouseWatcher, _setup_dpi_awareness  # noqa: E402

_setup_dpi_awareness()

u32 = ctypes.windll.user32


def get_cursor():
    p = wintypes.POINT()
    u32.GetCursorPos(ctypes.byref(p))
    return p.x, p.y


def click(x, y):
    """把光标挪到 (x,y) 并注入一次左键按下/抬起"""
    u32.SetCursorPos(int(x), int(y))
    time.sleep(0.15)
    # 坐标这里是相对坐标，不用管；用绝对坐标的 SendInput 更稳妥
    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", wintypes.LONG),
                    ("dy", wintypes.LONG),
                    ("mouseData", wintypes.DWORD),
                    ("dwFlags", wintypes.DWORD),
                    ("time", wintypes.DWORD),
                    ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]

    class INPUT(ctypes.Structure):
        class _U(ctypes.Union):
            _fields_ = [("mi", MOUSEINPUT)]
        _anonymous_ = ("u",)
        _fields_ = [("type", wintypes.DWORD), ("u", _U)]

    def send(flags):
        inp = INPUT(type=0)
        inp.mi = MOUSEINPUT(0, 0, 0, flags, 0, None)
        u32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))

    LEFTDOWN, LEFTUP = 0x0002, 0x0004
    send(LEFTDOWN)
    time.sleep(0.08)
    send(LEFTUP)


def main():
    w = MouseWatcher()
    w.start()
    time.sleep(0.8)

    print("hook installed :", w.installed)
    print("cursor now     :", get_cursor())
    print("screen (GetSys):", u32.GetSystemMetrics(0), u32.GetSystemMetrics(1))
    try:
        print("dpi for system :", ctypes.windll.user32.GetDpiForSystem())
    except Exception as e:
        print("dpi query fail :", e)

    if not w.installed:
        print("!! 钩子没装上，后面的测试没有意义")
        return

    target = (800, 500)
    click(*target)
    time.sleep(0.4)

    got = []
    while True:
        try:
            got.append(w.events.get_nowait())
        except queue.Empty:
            break

    print("events captured:", got)
    ok = any(abs(e[1] - target[0]) <= 2 and abs(e[2] - target[1]) <= 2
             for e in got)
    print("坐标一致（物理像素）:", "✅" if ok else "❌")
    print("RESULT:", "PASS" if (w.installed and ok) else "FAIL")


if __name__ == "__main__":
    main()

# -*- coding: utf-8 -*-
"""重新截取效果图：任务栏上的进度 + 点击后的菜单。"""
import ctypes
import json
import os
import subprocess
import time
from ctypes import wintypes
from pathlib import Path

from PIL import ImageGrab

u32 = ctypes.windll.user32
EXE = Path(__file__).parent / "dist" / "喝水提醒.exe"
DATA = Path(os.environ["USERPROFILE"]) / ".water_reminder"

ctypes.windll.shcore.SetProcessDpiAwareness(2)   # 截图进程也要 DPI 感知


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]


class INPUT(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT)]
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


u32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
u32.SendInput.restype = wintypes.UINT
MOVE, ABS, LDOWN, LUP = 0x0001, 0x8000, 0x0002, 0x0004


def _send(items):
    arr = (INPUT * len(items))()
    for i, (dx, dy, f) in enumerate(items):
        arr[i].type = 0
        arr[i].mi = MOUSEINPUT(dx, dy, 0, f, 0, None)
    u32.SendInput(len(items), arr, ctypes.sizeof(INPUT))


def click(x, y):
    sw, sh = u32.GetSystemMetrics(0), u32.GetSystemMetrics(1)
    ax, ay = int(x * 65535 / (sw - 1)), int(y * 65535 / (sh - 1))
    _send([(ax, ay, MOVE | ABS), (0, 0, LDOWN)])
    time.sleep(0.08)
    _send([(0, 0, LUP)])


def main():
    subprocess.run(["taskkill", "/F", "/IM", EXE.name], capture_output=True)
    time.sleep(0.4)

    # 预置一份有内容的记录，截图里数字才好看
    DATA.mkdir(parents=True, exist_ok=True)
    (DATA / "today.json").write_text(json.dumps({
        "date": time.strftime("%Y-%m-%d"), "total": 2000, "drunk": 1250,
        "logs": [{"time": t, "amount": a} for t, a in
                 [("09:15", 200), ("10:25", 200), ("11:40", 150),
                  ("13:40", 200), ("14:50", 200), ("16:05", 300)]],
        "next_remind": None, "paused": False,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    (DATA / "config.json").unlink(missing_ok=True)

    p = subprocess.Popen([str(EXE)])
    time.sleep(8)

    # 显示窗口现在是任务栏的子窗口，不在顶层窗口列表里，要往任务栏里面找
    tray = u32.FindWindowW("Shell_TrayWnd", None)
    found = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def cb(hwnd, l):
        b = ctypes.create_unicode_buffer(64)
        u32.GetClassNameW(hwnd, b, 64)
        t = ctypes.create_unicode_buffer(64)
        u32.GetWindowTextW(hwnd, t, 64)
        if b.value == "TkTopLevel" and "喝水进度" in t.value:
            found.append(hwnd)
        return True

    u32.EnumChildWindows(tray, cb, 0)
    h = found[0] if found else 0
    if not h:
        print("找不到窗口")
        subprocess.run(["taskkill", "/F", "/IM", EXE.name], capture_output=True)
        return
    r = wintypes.RECT()
    u32.GetWindowRect(h, ctypes.byref(r))
    x0, y0, x1, y1 = r.left, r.top, r.right, r.bottom
    tr = wintypes.RECT()
    u32.GetWindowRect(tray, ctypes.byref(tr))
    print("显示窗口:", (x0, y0, x1, y1))

    # 1) 整条任务栏高、左右各留一点，一眼看出是「长在任务栏上」
    box = (max(0, x0 - 70), max(0, tr.top - 2),
           min(u32.GetSystemMetrics(0), x1 + 70), tr.bottom)
    ImageGrab.grab(bbox=box).save("taskbar_preview.png")
    print("已保存 taskbar_preview.png")
    time.sleep(0.5)

    # 2) 点开菜单（注入可能被系统丢掉、或被真鼠标抢走，重试几次）
    for attempt in range(4):
        click((x0 + x1) // 2, (y0 + y1) // 2)
        time.sleep(1.0)
        if u32.FindWindowW("#32768", None):
            break
        print(f"  第 {attempt + 1} 次点击没弹出，重试")
        time.sleep(0.4)
    if not u32.FindWindowW("#32768", None):
        print("菜单没弹出来")
        subprocess.run(["taskkill", "/F", "/IM", EXE.name], capture_output=True)
        return
    mh = u32.FindWindowW("#32768", None)
    mr = wintypes.RECT()
    u32.GetWindowRect(mh, ctypes.byref(mr))
    print("菜单窗口:", (mr.left, mr.top, mr.right, mr.bottom))
    box2 = (max(0, mr.left - 12), max(0, mr.top - 12),
            min(u32.GetSystemMetrics(0), mr.right + 12),
            min(u32.GetSystemMetrics(1), mr.bottom + 12))
    ImageGrab.grab(bbox=box2).save("menu_preview.png")
    print("已保存 menu_preview.png")

    u32.keybd_event(0x1B, 0, 0, 0)          # Esc 关菜单
    u32.keybd_event(0x1B, 0, 0x0002, 0)
    time.sleep(0.5)
    subprocess.run(["taskkill", "/F", "/IM", EXE.name], capture_output=True)
    print("done")


if __name__ == "__main__":
    main()

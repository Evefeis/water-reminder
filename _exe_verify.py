# -*- coding: utf-8 -*-
"""
对打包后的 exe 做真机验收：

  1. 起得来，且显示窗口真的挂成了任务栏（Shell_TrayWnd）的子窗口
  2. 屏幕上真的看得见那行字（抓屏数「非任务栏底色」像素，不看 PrintWindow）
  3. 点击进度条能弹出原生菜单（探测系统菜单窗口类 #32768）
  4. 常驻内存 / 空闲 CPU
  5. 退出干净、日志无异常

注意：显示窗口现在是任务栏的子窗口，**不在顶层窗口列表里**（EnumWindows
找不到它）。要按「任务栏的子窗口」去找 —— 顺带说明它也不会出现在 Alt+Tab。
"""
import ctypes
import os
import subprocess
import time
from ctypes import wintypes
from pathlib import Path

from PIL import Image

u32 = ctypes.windll.user32
g32 = ctypes.windll.gdi32
k32 = ctypes.windll.kernel32
u32.SetProcessDPIAware()

EXE = Path(__file__).with_name("dist") / "喝水提醒.exe"
TITLE = "喝水进度"


class BIH(ctypes.Structure):
    _fields_ = [("s", wintypes.DWORD), ("w", ctypes.c_long), ("h", ctypes.c_long),
                ("p", wintypes.WORD), ("bc", wintypes.WORD),
                ("comp", wintypes.DWORD), ("si", wintypes.DWORD),
                ("x", ctypes.c_long), ("y", ctypes.c_long),
                ("cu", wintypes.DWORD), ("ci", wintypes.DWORD)]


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


class FT(ctypes.Structure):
    _fields_ = [("lo", wintypes.DWORD), ("hi", wintypes.DWORD)]


class PMC(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t)]


u32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
u32.SendInput.restype = wintypes.UINT
u32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
u32.GetWindowLongW.restype = ctypes.c_long
u32.GetParent.argtypes = [wintypes.HWND]
u32.GetParent.restype = wintypes.HWND

LEFTDOWN, LEFTUP, MOVE_ABS = 0x0002, 0x0004, 0x0001 | 0x8000
WS_EX_NOACTIVATE, WS_EX_LAYERED = 0x08000000, 0x00080000
GWL_EXSTYLE = -20


def cls(h):
    b = ctypes.create_unicode_buffer(160)
    u32.GetClassNameW(h, b, 160)
    return b.value


def title(h):
    b = ctypes.create_unicode_buffer(300)
    u32.GetWindowTextW(h, b, 300)
    return b.value


def grab(x, y, w, h):
    dcs = u32.GetDC(0)
    dc = g32.CreateCompatibleDC(dcs)
    bmp = g32.CreateCompatibleBitmap(dcs, w, h)
    g32.SelectObject(dc, bmp)
    g32.BitBlt(dc, 0, 0, w, h, dcs, x, y, 0x00CC0020)
    bi = BIH()
    bi.s = ctypes.sizeof(BIH)
    bi.w, bi.h = w, -h
    bi.p, bi.bc, bi.comp = 1, 32, 0
    buf = ctypes.create_string_buffer(w * h * 4)
    g32.GetDIBits(dc, bmp, 0, h, buf, ctypes.byref(bi), 0)
    g32.DeleteObject(bmp)
    g32.DeleteDC(dc)
    u32.ReleaseDC(0, dcs)
    return Image.frombuffer("RGB", (w, h), buf, "raw", "BGRX", 0, 1)


def ink_pixels(im):
    """
    数「不是背景」的像素。

    背景取四个角（那里是窗口的 padding，抠图后透出的是任务栏底色），
    而不是「出现最多的颜色」—— 字号偏大时笔画本身就可能成为最常见的
    颜色，那样统计出来会是「几乎整窗都是字」，看着就荒谬。
    """
    px = im.load()
    w, h = im.size
    corners = [px[0, 0], px[w - 1, 0], px[0, h - 1], px[w - 1, h - 1]]
    bg = tuple(sum(c[i] for c in corners) // len(corners) for i in range(3))
    n = 0
    for y in range(h):
        for x in range(w):
            if max(abs(px[x, y][i] - bg[i]) for i in range(3)) > 60:
                n += 1
    return n, bg


def inject(x, y, flags):
    sw, sh = u32.GetSystemMetrics(0), u32.GetSystemMetrics(1)
    ax, ay = int(x * 65535 / (sw - 1)), int(y * 65535 / (sh - 1))
    arr = (INPUT * 2)()
    arr[0].type = 0
    arr[0].mi = MOUSEINPUT(ax, ay, 0, MOVE_ABS, 0, None)
    arr[1].type = 0
    arr[1].mi = MOUSEINPUT(0, 0, 0, flags, 0, None)
    for _ in range(20):
        if u32.SendInput(2, arr, ctypes.sizeof(INPUT)) == 2:
            return True
        time.sleep(0.02)
    return False


def find_display():
    """按「任务栏的子窗口」找显示窗口（它不在顶层窗口列表里）"""
    tray = u32.FindWindowW("Shell_TrayWnd", None)
    if not tray:
        return None, None
    found = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def cb(hwnd, l):
        if cls(hwnd) == "TkTopLevel" and TITLE in title(hwnd):
            found.append(hwnd)
        return True

    u32.EnumChildWindows(tray, cb, 0)
    return tray, (found[0] if found else None)


def native_menu_open():
    found = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def cb(hwnd, l):
        if cls(hwnd) == "#32768" and u32.IsWindowVisible(hwnd):
            found.append(hwnd)
        return True

    u32.EnumWindows(cb, 0)
    return bool(found)


def main():
    subprocess.run(["taskkill", "/F", "/IM", EXE.name], capture_output=True)
    time.sleep(0.6)

    log = Path(os.environ["USERPROFILE"]) / ".water_reminder" / "error.log"
    before_log = log.read_text(encoding="utf-8", errors="replace") if log.exists() else ""

    print("启动:", EXE)
    p = subprocess.Popen([str(EXE)])
    time.sleep(12)                       # 等它启动稳定 + 走完首轮重绘

    results = []
    tray, hwnd = find_display()
    results.append(("显示窗口挂成任务栏子窗口",
                    bool(hwnd) and u32.GetParent(hwnd) == tray))
    if not hwnd:
        print("!! 任务栏下找不到显示窗口，后续无法进行")
        subprocess.run(["taskkill", "/F", "/IM", EXE.name], capture_output=True)
        return 1

    r = wintypes.RECT()
    u32.GetWindowRect(hwnd, ctypes.byref(r))
    rect = (r.left, r.top, r.right, r.bottom)
    tr = wintypes.RECT()
    u32.GetWindowRect(tray, ctypes.byref(tr))
    inside = (tr.left <= r.left and r.right <= tr.right
              and tr.top <= r.top and r.bottom <= tr.bottom)
    ex = u32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    print(f"  hwnd={hwnd} rect={rect} 父窗口={u32.GetParent(hwnd)}")
    print(f"  exstyle={hex(ex)}  "
          f"[{'NOACTIVATE' if ex & WS_EX_NOACTIVATE else ''}"
          f"{' LAYERED' if ex & WS_EX_LAYERED else ''}]")
    print(f"  任务栏 rect={(tr.left, tr.top, tr.right, tr.bottom)}")
    results.append(("窗口落在任务栏范围内", bool(inside)))
    results.append(("抠图(LAYERED)生效", bool(ex & WS_EX_LAYERED)))

    w, h = rect[2] - rect[0], rect[3] - rect[1]
    im = grab(rect[0] - 2, rect[1] - 2, w + 4, h + 4)
    im.save("_exe_shot.png")
    ink, bg = ink_pixels(im)
    print(f"  抓屏：窗口尺寸 {w}x{h}，任务栏底色≈{bg}，非底色像素={ink}")
    results.append(("屏幕上看得见文字", ink > 80))

    # 点击 -> 原生菜单
    cx, cy = (rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2
    ok_click = False
    for _ in range(3):
        inject(cx, cy, LEFTDOWN)
        time.sleep(0.08)
        inject(cx, cy, LEFTUP)
        time.sleep(0.5)
        if native_menu_open():
            ok_click = True
            break
        time.sleep(0.3)
    print(f"  点击({cx},{cy}) -> 原生菜单出现 = {ok_click}")
    results.append(("点击弹出菜单", ok_click))
    if ok_click:
        u32.keybd_event(0x1B, 0, 0, 0)      # Esc 关掉菜单
        u32.keybd_event(0x1B, 0, 2, 0)
        time.sleep(0.5)

    # 内存 / CPU
    hproc = k32.OpenProcess(0x0400 | 0x0010, False, p.pid)

    def times(hp):
        c, e, k, u = FT(), FT(), FT(), FT()
        k32.GetProcessTimes(hp, ctypes.byref(c), ctypes.byref(e),
                            ctypes.byref(k), ctypes.byref(u))
        t = lambda x: (x.hi << 32) | x.lo          # noqa: E731
        return t(k) + t(u)

    t0 = times(hproc)
    time.sleep(10.0)
    cpu = (times(hproc) - t0) / 1e7 / 10.0 * 100
    pm = PMC()
    pm.cb = ctypes.sizeof(PMC)
    h2 = k32.OpenProcess(0x0410, False, p.pid)
    ctypes.windll.psapi.GetProcessMemoryInfo(h2, ctypes.byref(pm),
                                             ctypes.sizeof(PMC))
    print(f"  空闲 CPU={cpu:.2f}%   常驻内存={pm.WorkingSetSize / 1048576:.1f} MB")
    results.append(("空闲内存 < 60MB", pm.WorkingSetSize / 1048576 < 60))
    results.append(("空闲 CPU < 2%", cpu < 2.0))

    # 退出
    subprocess.run(["taskkill", "/F", "/IM", EXE.name], capture_output=True)
    time.sleep(1.0)
    still = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {EXE.name}"],
                           capture_output=True, text=True, encoding="gbk",
                           errors="replace").stdout
    gone = EXE.name not in still
    print(f"  退出后无残留进程 = {gone}")
    results.append(("退出干净", gone))

    after_log = log.read_text(encoding="utf-8", errors="replace") if log.exists() else ""
    new = after_log[len(before_log):].strip()
    print("\n本次运行新增日志：")
    for line in new.splitlines()[-8:]:
        print("   ", line)
    bad = [ln for ln in new.splitlines()
           if "failed" in ln.lower() or "traceback" in ln.lower()]
    results.append(("日志无异常", not bad))

    print("\n---- 汇总 ----")
    for name, ok in results:
        print(f"  {'OK  ' if ok else 'FAIL'}  {name}")
    passed = sum(1 for _, ok in results if ok)
    print(f"\n{passed}/{len(results)} 通过   RESULT: "
          f"{'PASS' if passed == len(results) else 'FAIL'}")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())

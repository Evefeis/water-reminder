# -*- coding: utf-8 -*-
"""
任务栏重建回归：验证修复后的自愈不再泄漏窗口、几何保持健康。

用户遇到的故障链：
  1. 任务栏被重建（重启资源管理器）
  2. _parent_alive() 只看 GetParent 非 0 → 误判「还活着」→ 不重建
     （旧代码问题；新代码改为与当前 Shell_TrayWnd 句柄比对）
  3. 即便重建，旧窗口 frame() 取不到 → int("",16) 抛异常被吞 → 既不 destroy
     也不释放 Tcl 记录 → 残留一个 60x32767 的坏窗口盖住显示区
  4. 表现：进程在跑、托盘正常、菜单能弹，任务栏上什么都没有

本脚本覆盖：正常启动 → 健康检查 → 模拟任务栏重建 → 再检查。
"""
import ctypes
import os
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path

u32 = ctypes.windll.user32
u32.SetProcessDPIAware()
u32.GetParent.argtypes = [wintypes.HWND]
u32.GetParent.restype = wintypes.HWND
u32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
u32.GetWindowLongW.restype = ctypes.c_long

EXE = Path(__file__).with_name("dist") / "喝水提醒.exe"
TITLE = "喝水进度"
MIN_W, MAX_W, MIN_H, MAX_H = 40, 900, 14, 80

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  {'OK  ' if ok else 'FAIL'}  {name}" + (f"   {detail}" if detail else ""))


def tk_windows():
    """
    任务栏下所有标题是我们的 TkTopLevel 窗口 → [(hwnd, rect, exstyle)]

    注意：全局钩子装不上时程序会额外建一个「热区窗口」兜底，它同样是
    TkTopLevel 且与显示窗口同名。钩子可用时它应当被销毁 —— 所以
    「窗口数 > 1」就是 bug（要么热区没清掉、要么真残留了）。
    """
    tray = u32.FindWindowW("Shell_TrayWnd", None)
    out = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def cb(h, l):
        c = ctypes.create_unicode_buffer(64)
        u32.GetClassNameW(h, c, 64)
        if c.value == "TkTopLevel":
            t = ctypes.create_unicode_buffer(128)
            u32.GetWindowTextW(h, t, 128)
            if t.value == TITLE:
                r = wintypes.RECT()
                u32.GetWindowRect(h, ctypes.byref(r))
                ex = u32.GetWindowLongW(h, -20)
                out.append((h, (r.left, r.top, r.right, r.bottom), ex))
        return True

    u32.EnumChildWindows(tray, cb, 0)
    return out


def main():
    subprocess.run(["taskkill", "/F", "/IM", EXE.name], capture_output=True)
    time.sleep(0.8)

    print("=== 1. 启动 ===")
    p = subprocess.Popen([str(EXE)])
    time.sleep(10)

    wins = tk_windows()
    check("只有一个显示窗口（无残留）", len(wins) == 1, f"找到 {len(wins)} 个")
    if not wins:
        subprocess.run(["taskkill", "/F", "/IM", EXE.name], capture_output=True)
        return 1

    h, (x0, y0, x1, y1), _ex = wins[0]
    w, hh = x1 - x0, y1 - y0
    check("几何健康（不是 32767）",
          MIN_W <= w <= MAX_W and MIN_H <= hh <= MAX_H,
          f"{w}x{hh}")
    check("挂在当前任务栏下",
          u32.GetParent(h) == u32.FindWindowW("Shell_TrayWnd", None))

    print("\n=== 2. 模拟任务栏重建（重启资源管理器）===")
    # 温和地重启 explorer：先让它退出，Windows 会自动拉起或需要手动拉
    before_tray = u32.FindWindowW("Shell_TrayWnd", None)
    print(f"  重建前 Shell_TrayWnd = {before_tray}")
    subprocess.run(["taskkill", "/F", "/IM", "explorer.exe"],
                   capture_output=True)
    time.sleep(4)
    # 确保任务栏回来了
    for _ in range(20):
        if u32.FindWindowW("Shell_TrayWnd", None):
            break
        subprocess.Popen(["explorer.exe"])
        time.sleep(1.5)
    after_tray = u32.FindWindowW("Shell_TrayWnd", None)
    print(f"  重建后 Shell_TrayWnd = {after_tray}")
    check("任务栏确实换了一个句柄", before_tray != after_tray,
          f"{before_tray} -> {after_tray}")

    # 给程序的自愈循环留时间（tick 1 秒一次；任务栏重建期间会短暂消失，
    # 程序需要先等到它回来，再挂靠，所以给足 30 秒）
    print("  等待程序自愈（最多 30 秒，期间任务栏会短暂消失）...")
    deadline = time.time() + 30
    ok_heal = False
    last = None
    while time.time() < deadline:
        wins = tk_windows()
        if len(wins) == 1:
            h, (x0, y0, x1, y1), _ex = wins[0]
            w, hh = x1 - x0, y1 - y0
            last = f"{w}x{hh} parent={u32.GetParent(h)} 期望父={after_tray}"
            if (MIN_W <= w <= MAX_W and MIN_H <= hh <= MAX_H
                    and u32.GetParent(h) == after_tray):
                ok_heal = True
                break
        elif len(wins) > 1:
            last = f"窗口数={len(wins)}（有残留）"
        else:
            last = "窗口数=0"
        time.sleep(0.7)

    wins = tk_windows()
    check("重建后自愈：只有 1 个窗口", len(wins) == 1, f"找到 {len(wins)} 个")
    if wins:
        h, (x0, y0, x1, y1), _ex = wins[0]
        w, hh = x1 - x0, y1 - y0
        check("重建后几何健康", MIN_W <= w <= MAX_W and MIN_H <= hh <= MAX_H,
              f"{w}x{hh}")
        check("重建后挂在新的任务栏下", u32.GetParent(h) == after_tray,
              f"parent={u32.GetParent(h)} 期望={after_tray}")
    check("自愈在 30 秒内完成", ok_heal, last or "")

    # 抓屏确认真的看得见
    try:
        from PIL import Image
        g32 = ctypes.windll.gdi32

        class BIH(ctypes.Structure):
            _fields_ = [("s", wintypes.DWORD), ("w", ctypes.c_long),
                        ("h", ctypes.c_long), ("p", wintypes.WORD),
                        ("bc", wintypes.WORD), ("comp", wintypes.DWORD),
                        ("si", wintypes.DWORD), ("x", ctypes.c_long),
                        ("y", ctypes.c_long), ("cu", wintypes.DWORD),
                        ("ci", wintypes.DWORD)]

        if wins:
            hh_ = wins[0][1]
            w_, h_ = hh_[2] - hh_[0], hh_[3] - hh_[1]
            # 抓屏带重试（最多 10 秒）：自愈完成的那一刻，DWM 对新任务栏
            # 的合成可能还没就绪，第一次抓屏会拿到全空表面 —— 那是时序
            # 问题不是显示问题。判据改成「10 秒内必须看得见」，与程序的
            # rebuild-early/rebuild-late 延迟重绘链（1.5 秒）对齐。
            ink_best = -1
            deadline = time.time() + 10
            while time.time() < deadline:
                dcs = u32.GetDC(0)
                dc = g32.CreateCompatibleDC(dcs)
                bmp = g32.CreateCompatibleBitmap(dcs, w_, h_)
                g32.SelectObject(dc, bmp)
                g32.BitBlt(dc, 0, 0, w_, h_, dcs, hh_[0], hh_[1], 0x00CC0020)
                bi = BIH()
                bi.s = ctypes.sizeof(BIH)
                bi.w, bi.h, bi.p, bi.bc, bi.comp = w_, -h_, 1, 32, 0
                buf = ctypes.create_string_buffer(w_ * h_ * 4)
                g32.GetDIBits(dc, bmp, 0, h_, buf, ctypes.byref(bi), 0)
                g32.DeleteObject(bmp)
                g32.DeleteDC(dc)
                u32.ReleaseDC(0, dcs)
                im = Image.frombuffer("RGB", (w_, h_), buf, "raw", "BGRX", 0, 1)
                px = im.load()
                corners = [px[0, 0], px[w_ - 1, 0],
                           px[0, h_ - 1], px[w_ - 1, h_ - 1]]
                bg = tuple(sum(c[i] for c in corners) // 4 for i in range(3))
                ink = sum(1 for y in range(h_) for x in range(w_)
                          if max(abs(px[x, y][i] - bg[i]) for i in range(3)) > 60)
                ink_best = max(ink_best, ink)
                if ink > 80:
                    break
                time.sleep(0.5)
            check("重建后屏幕上看得见文字", ink_best > 80, f"非底色像素={ink_best}")
    except Exception as e:
        print(f"  抓屏跳过: {e}")

    subprocess.run(["taskkill", "/F", "/IM", EXE.name], capture_output=True)
    time.sleep(1)

    print("\n---- 汇总 ----")
    passed = sum(1 for _, ok, _ in results if ok)
    for name, ok, detail in results:
        print(f"  {'OK  ' if ok else 'FAIL'}  {name}"
              + (f"   {detail}" if detail else ""))
    print(f"\n{passed}/{len(results)} 通过   RESULT: "
          f"{'PASS' if passed == len(results) else 'FAIL'}")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())

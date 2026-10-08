# -*- coding: utf-8 -*-
"""
验证真实菜单路径（地面真相版）。

难点：tk_popup 是阻塞的模态循环，一旦它跑起来，调用它的那条线程就出不来，
从外面看不到 _menu_open 的瞬态值。所以这里：
  - 用一个独立线程负责注入点击、探测菜单、按 Esc 关闭
  - 主线程只管跑 Tk 事件循环
  - 菜单是否存在，用 Windows 原生弹出菜单窗口类 "#32768" 来判定（真凭实据）

同时量一下弹菜单前后的轮询频率：菜单的嵌套事件循环如果让 after 链翻倍，
频率会明显上升，CPU 也会随之越来越高。
"""
import ctypes
import sys
import threading
import time
from ctypes import wintypes

sys.path.insert(0, ".")
from tray_reminder import TrayApp, TaskbarDisplay, _setup_dpi_awareness  # noqa: E402

_setup_dpi_awareness()
u32 = ctypes.windll.user32


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]


class INPUT(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


u32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
u32.SendInput.restype = wintypes.UINT

VK_ESCAPE, KEYUP = 0x1B, 0x0002
MOVE, ABS, LDOWN, LUP = 0x0001, 0x8000, 0x0002, 0x0004


def _send(items):
    arr = (INPUT * len(items))()
    for i, it in enumerate(items):
        kind, a, b, c, d = it
        if kind == "k":
            arr[i].type = 1
            arr[i].ki = KEYBDINPUT(a, b, c, 0, None)
        else:
            arr[i].type = 0
            arr[i].mi = MOUSEINPUT(a, b, c, d, 0, None)
    for _ in range(20):
        if u32.SendInput(len(items), arr, ctypes.sizeof(INPUT)) == len(items):
            return True
        time.sleep(0.02)
    return False


def abs_xy(x, y):
    sw, sh = u32.GetSystemMetrics(0), u32.GetSystemMetrics(1)
    return int(x * 65535 / (sw - 1)), int(y * 65535 / (sh - 1))


def click_at(x, y):
    ax, ay = abs_xy(x, y)
    _send([("m", ax, ay, 0, MOVE | ABS), ("m", 0, 0, 0, LDOWN)])
    time.sleep(0.06)
    _send([("m", 0, 0, 0, LUP)])


def menu_window_exists():
    """系统原生弹出菜单的窗口类固定是 #32768"""
    return bool(u32.FindWindowW("#32768", None))


def press_escape():
    _send([("k", VK_ESCAPE, 0, 0, 0), ("k", VK_ESCAPE, 0, KEYUP, 0)])


def main():
    app = TrayApp(silent=True)
    disp = TaskbarDisplay(app)
    app.display = disp

    counter = {"n": 0, "popup": 0}
    opm, opop = disp._poll_mouse, disp._popup_menu

    def pm():
        counter["n"] += 1
        opm()

    def pop(m, x=None, y=None):
        counter["popup"] += 1
        return opop(m, x, y)

    disp._poll_mouse = pm
    disp._popup_menu = pop

    def pump(sec):
        end = time.time() + sec
        while time.time() < end:
            try:
                disp.root.update()
            except Exception:
                return
            time.sleep(0.005)

    pump(1.6)
    g = disp._last_geom
    cx, cy = int(g[0] + g[2] // 2), int(g[1] + g[3] // 2)
    print("geom:", g, "click:", (cx, cy))

    counter["n"] = 0
    pump(1.5)
    base = counter["n"]
    print(f"基线轮询        : {base} 次 / 1.5s")

    # 独立线程负责注入 + 探测 + 关闭，主线程只管跑事件循环
    results = []
    for r in range(3):
        box = {}
        counter["popup"] = 0

        def worker(box=box, cx=cx, cy=cy):
            time.sleep(0.25)
            click_at(cx, cy)
            seen = False
            end = time.time() + 1.5
            while time.time() < end:
                if menu_window_exists():
                    seen = True
                    break
                time.sleep(0.02)
            box["seen"] = seen
            if seen:
                time.sleep(0.4)
                press_escape()
            box["done"] = True

        th = threading.Thread(target=worker, daemon=True)
        th.start()
        while not box.get("done") and th.is_alive():
            try:
                disp.root.update()
            except Exception:
                break
            time.sleep(0.005)
        th.join(timeout=2)
        results.append(box.get("seen", False))
        print(f"  第{r + 1}次  原生菜单窗口出现={box.get('seen')}  "
              f"_popup_menu 被调用 {counter['popup']} 次")
        # 关掉菜单后让状态稳定下来
        pump(0.6)

    counter["n"] = 0
    pump(1.5)
    after = counter["n"]
    ratio = after / base if base else 0
    print(f"弹过菜单后轮询  : {after} 次 / 1.5s  ->  {ratio:.2f}x 基线")

    ok = all(results) and ratio < 1.5
    print("RESULT:", "PASS" if ok else "FAIL")
    disp.destroy()


if __name__ == "__main__":
    main()

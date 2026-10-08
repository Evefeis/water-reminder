# -*- coding: utf-8 -*-
"""
端到端：把点击「注入」到任务栏进度显示上，验证全局钩子能接到并弹出菜单。

关键点：这里注入的是真实的 SendInput 事件，会走系统的低级钩子链，
和真人点击走的是同一条路径 —— 所以这个测试结果能代表实际体验。
"""
import ctypes
import sys
import time
from ctypes import wintypes
from pathlib import Path

sys.path.insert(0, ".")

import tray_reminder as T                                              # noqa: E402
from tray_reminder import TrayApp, TaskbarDisplay, _setup_dpi_awareness  # noqa: E402

_setup_dpi_awareness()

# 数据/配置落到临时目录：这个用例会反复拖动并保存位置，
# 直接用默认路径会把用户真实存好的位置覆盖掉（踩过这个坑）。
import tempfile                                                        # noqa: E402
_TMP = Path(tempfile.gettempdir()) / "_water_reminder_e2e_test"
_TMP.mkdir(parents=True, exist_ok=True)
T.DATA_FILE = _TMP / "today.json"
T.CONFIG_FILE = _TMP / "config.json"
u32 = ctypes.windll.user32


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


LEFTDOWN, LEFTUP, RIGHTDOWN, RIGHTUP = 0x0002, 0x0004, 0x0008, 0x0010

u32.SendInput.argtypes = [wintypes.UINT,
                          ctypes.POINTER(INPUT), ctypes.c_int]
u32.SendInput.restype = wintypes.UINT


def send_mouse(flags):
    """注入一次鼠标事件。返回系统是否真的收下了。

    SendInput 在输入队列被占用时会直接返回 0（事件被丢弃），
    这跟「程序没响应」是两码事，必须区分开，否则会误判成 bug。
    """
    inp = INPUT(type=0)
    inp.mi = MOUSEINPUT(0, 0, 0, flags, 0, None)
    for _ in range(20):
        n = u32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))
        if n == 1:
            return True
        time.sleep(0.02)
    return False


MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_ABSOLUTE = 0x8000


def send_move_click(x, y, down=LEFTDOWN):
    """
    把「移动到 (x,y)」和「按下某个键」打包成一次 SendInput 原子提交。

    分开调用的话，中间那几十毫秒里真鼠标（这台机器上有）可能把光标挪走，
    点击就会落在别处 —— 这是测试环境的干扰，不是程序的问题。打包后就
    不会再有这种插队。
    """
    sw = u32.GetSystemMetrics(0)
    sh = u32.GetSystemMetrics(1)
    ax = int(x * 65535 / (sw - 1))
    ay = int(y * 65535 / (sh - 1))
    arr = (INPUT * 2)()
    arr[0].type = 0
    arr[0].mi = MOUSEINPUT(ax, ay, 0,
                           MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE, 0, None)
    arr[1].type = 0
    arr[1].mi = MOUSEINPUT(0, 0, 0, down, 0, None)
    for _ in range(20):
        if u32.SendInput(2, arr, ctypes.sizeof(INPUT)) == 2:
            return True
        time.sleep(0.02)
    return False


def pump(disp, seconds):
    """跑 Tk 事件循环若干秒（代替 mainloop）"""
    end = time.time() + seconds
    while time.time() < end:
        disp.root.update()
        time.sleep(0.01)


def center_of(geom):
    x, y, w, h = geom
    return int(x + w // 2), int(y + h // 2)


def main():
    app = TrayApp(silent=True)
    disp = TaskbarDisplay(app)
    app.display = disp

    # 拦下菜单：只记录，不真的弹（真弹会阻塞在模态循环里）
    hits = []
    disp.show_quick_menu = lambda x=None, y=None: hits.append((x, y))

    pump(disp, 1.6)          # 等钩子装好、输入后端选定、位置算出来
    print("input backend  :", "hook" if disp.hot is None else "hot-window")
    print("hook installed :", disp.watcher.installed)
    print("display geom   :", disp._last_geom)
    if not disp._last_geom:
        print("RESULT: FAIL (没有定位信息)")
        return

    cx, cy = center_of(disp._last_geom)
    print("click at       :", (cx, cy))

    # ---- 1) 左键单击 ----
    send_move_click(cx, cy)
    pump(disp, 0.08)
    send_mouse(LEFTUP)
    pump(disp, 0.35)
    ok1 = len(hits) == 1
    print(f"单击弹菜单     : {'OK' if ok1 else 'FAIL'}  hits={len(hits)}")

    # ---- 2) 右键 ----
    hits.clear()
    send_move_click(cx, cy, RIGHTDOWN)
    pump(disp, 0.08)
    send_mouse(RIGHTUP)
    pump(disp, 0.35)
    ok2 = len(hits) == 1
    print(f"右键弹菜单     : {'OK' if ok2 else 'FAIL'}  hits={len(hits)}")

    # ---- 3) 拖动 ----
    hits.clear()
    origin_x = disp._last_geom[0]
    send_move_click(cx, cy)
    pump(disp, 0.12)
    for step in range(1, 11):          # 慢慢往左拖 100px
        u32.SetCursorPos(cx - step * 10, cy)
        pump(disp, 0.03)
    pump(disp, 0.1)
    send_mouse(LEFTUP)
    pump(disp, 0.4)
    after = tuple(disp._manual_pos) if disp._manual_pos else None
    # 窗口原点应跟着光标左移 100px
    moved = bool(after and abs(after[0] - (origin_x - 100)) < 30)
    print(f"拖动改位置     : {'OK' if moved else 'FAIL'}  "
          f"origin {origin_x} -> {after}")
    saved_ok = False
    try:
        from tray_reminder import load_config
        saved_ok = list(after) == list(load_config().get("display_pos", []))
    except Exception:
        pass
    print(f"拖动位置已存盘 : {'OK' if saved_ok else 'FAIL'}")
    print(f"拖动没误弹菜单 : {'OK' if not hits else 'FAIL'}  hits={len(hits)}")

    # ---- 4) 远离显示区点击不应触发 ----
    hits.clear()
    send_move_click(200, 200)
    pump(disp, 0.08)
    send_mouse(LEFTDOWN)
    pump(disp, 0.08)
    send_mouse(LEFTUP)
    pump(disp, 0.3)
    ok4 = not hits
    print(f"别处点击不误触 : {'OK' if ok4 else 'FAIL'}  hits={len(hits)}")

    # ---- 5) 连续 12 次单击：判定是否与事实一致 ----
    # 这台机器上还有一只真鼠标在动，光标会被抢走，所以不能简单地按
    # 「弹了菜单就算成功」来算成功率 —— 那样测的是「有没有人动鼠标」，
    # 不是程序。这里改成核对判定：按下点确实落在显示区内、且没被拖走，
    # 就应该弹菜单；否则就不该弹。两者一致才算对。
    cx, cy = center_of(disp._last_geom)
    print("click at (new) :", (cx, cy))

    state = {"down": None, "hit": None, "moved": False}
    _ohit = disp._hit

    def _hit2(x, y):
        r = _ohit(x, y)
        state["down"], state["hit"] = (x, y), r
        return r

    disp._hit = _hit2
    _otd = disp._track_drag

    def _td2():
        before = bool(disp._hook_drag and disp._hook_drag["moved"])
        _otd()
        after = bool(disp._hook_drag and disp._hook_drag["moved"])
        if not before and after:
            state["moved"] = True

    disp._track_drag = _td2

    correct = 0
    injected = 0
    misses = []
    for i in range(12):
        n0 = len(hits)
        state.update(down=None, hit=None, moved=False)
        if send_move_click(cx, cy):
            injected += 1
        pump(disp, 0.06)
        send_mouse(LEFTUP)
        pump(disp, 0.25)
        got = len(hits) > n0
        want = bool(state["hit"]) and not state["moved"]
        if got == want:
            correct += 1
        else:
            misses.append((i, state["down"], state["hit"], state["moved"], got))
    print(f"注入 12 次      : 系统收下 {injected}/12")
    print(f"判定一致        : {correct}/12   不一致明细: {misses}")
    print(f"（其中实际弹出菜单 {len(hits)} 次）")

    allok = (ok1 and ok2 and moved and saved_ok and ok4
             and injected >= 10 and correct >= 11)
    print("RESULT:", "PASS" if allok else "FAIL")
    try:
        disp.destroy()
    except Exception:
        pass


if __name__ == "__main__":
    main()

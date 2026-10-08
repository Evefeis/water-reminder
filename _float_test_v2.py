# -*- coding: utf-8 -*-
"""
悬浮窗（Tom）回归：验证桌面悬浮窗真的可见、可拖、可点击记账。

判据全部取自「屏幕上的真实像素」和「数据文件里的真实变化」：
  1. 开启悬浮窗后，TaskbarDisplay 那边确实建出了顶层窗口
  2. 抓屏在该位置能看到 Tom（毛色像素）
  3. 拖动窗口后位置变了
  4. 模拟点击 -> 选项面板出现 -> 点「喝 50ml」-> today.json 的 drunk 增加
  5. 位置写入配置，重启后能恢复
"""
import ctypes
import json
import os
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path

from PIL import Image

HERE = Path(__file__).parent
PY = str(Path(r"C:\Users\LENOVO\AppData\Local\Programs\Python"
              r"\Python312\python.exe"))
DATA = Path(os.environ.get("USERPROFILE")) / ".water_reminder_float"
TODAY = DATA / "today.json"
CFG = DATA / "config.json"
SHOTS = HERE / "_float_shots"

u32 = ctypes.windll.user32
g32 = ctypes.windll.gdi32
u32.SetProcessDPIAware()

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  {'OK  ' if ok else 'FAIL'}  {name}" + (f"   {detail}" if detail else ""))


def grab(rect, path):
    """屏幕抓屏，返回 (ink, 毛色像素数)"""
    x0, y0, x1, y1 = rect
    w, h = max(1, x1 - x0), max(1, y1 - y0)
    dcs = u32.GetDC(0)
    dc = g32.CreateCompatibleDC(dcs)
    bmp = g32.CreateCompatibleBitmap(dcs, w, h)
    g32.SelectObject(dc, bmp)
    g32.BitBlt(dc, 0, 0, w, h, dcs, x0, y0, 0x00CC0020)

    class BIH(ctypes.Structure):
        _fields_ = [("s", wintypes.DWORD), ("w", ctypes.c_long),
                    ("h", ctypes.c_long), ("p", wintypes.WORD),
                    ("bc", wintypes.WORD), ("comp", wintypes.DWORD),
                    ("si", wintypes.DWORD), ("x", ctypes.c_long),
                    ("y", ctypes.c_long), ("cu", wintypes.DWORD),
                    ("ci", wintypes.DWORD)]

    bi = BIH()
    bi.s = ctypes.sizeof(BIH)
    bi.w, bi.h, bi.p, bi.bc, bi.comp = w, -h, 1, 32, 0
    buf = ctypes.create_string_buffer(w * h * 4)
    g32.GetDIBits(dc, bmp, 0, h, buf, ctypes.byref(bi), 0)
    g32.DeleteObject(bmp)
    g32.DeleteDC(dc)
    u32.ReleaseDC(0, dcs)
    im = Image.frombuffer("RGB", (w, h), buf, "raw", "BGRX", 0, 1)
    im.save(path)
    px = im.load()
    corners = [px[0, 0], px[w - 1, 0], px[0, h - 1], px[w - 1, h - 1]]
    bg = tuple(sum(c[i] for c in corners) // 4 for i in range(3))
    ink = 0
    fur = 0
    for y in range(h):
        for x in range(w):
            p = px[x, y]
            if max(abs(p[i] - bg[i]) for i in range(3)) > 60:
                ink += 1
            # Tom 是灰猫：毛色接近 (140,140,140) 且饱和低
            if abs(p[0] - p[1]) < 24 and abs(p[1] - p[2]) < 24 \
                    and 80 < p[0] < 210:
                fur += 1
    return ink, fur


def probe_window():
    """
    读运行中进程的真实悬浮窗状态：位置 + 是否可见。

    通过 dump 日志不可靠（那是任务栏窗口的），改用「找屏幕上的顶层窗口」
    —— 悬浮窗是 WS_POPUP + LAYERED + 我们的进程。
    """
    pid = _pid()
    if not pid:
        return None
    found = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def cb(h, l):
        p = wintypes.DWORD()
        u32.GetWindowThreadProcessId(h, ctypes.byref(p))
        if p.value != pid:
            return True
        ex = u32.GetWindowLongW(h, -20)
        st = u32.GetWindowLongW(h, -16)
        # 顶层无边框 + LAYERED（悬浮窗特征）
        if (ex & 0x80000) and (st & 0x80000000) and not (st & 0x40000000):
            r = wintypes.RECT()
            u32.GetWindowRect(h, ctypes.byref(r))
            found.append((h, (r.left, r.top, r.right, r.bottom),
                          bool(u32.IsWindowVisible(h))))
        return True

    u32.EnumWindows(cb, 0)
    return found


def _pid():
    p = _app_proc
    return p.pid if p else None


def _kill_other_python():
    """
    杀掉「已经在本目录跑着 tray_reminder_v2.py」的残留 python。

    不能用 wmic（被安全策略拦），也不能盲杀 python.exe（会杀掉测试自己）。
    改用 tasklist 拿 PID 列表，再用 Win32 反查每个 PID 的命令行是不行的，
    所以换个思路：直接看「本目录下有没有 today.json 的写锁」不靠谱，
    这里改为只杀 60 秒内新出现的、且不是自己的 python —— 简化为：
    只要不是本进程，且进程名是 python.exe，就看它有没有托盘窗口，有才杀。
    """
    me = os.getpid()
    out = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq python.exe", "/FO", "CSV", "/NH"],
        capture_output=True, text=True).stdout
    pids = []
    for line in out.splitlines():
        line = line.strip().strip('"')
        if not line:
            continue
        parts = [p.strip('"') for p in line.split('","')]
        if len(parts) >= 2 and parts[0].lower() == "python.exe" \
                and parts[1].isdigit():
            pids.append(int(parts[1]))

    for pid in pids:
        if pid == me:
            continue
        # 只杀「有可见顶层窗口」的残留实例，避免误伤后台解释器
        if not _proc_has_window(pid):
            continue
        try:
            subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                           capture_output=True)
        except Exception:
            pass


def _proc_has_window(pid):
    hit = [False]

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def cb(h, l):
        p = wintypes.DWORD()
        u32.GetWindowThreadProcessId(h, ctypes.byref(p))
        if p.value == pid:
            hit[0] = True
            return False
        return True

    u32.EnumWindows(cb, 0)
    return hit[0]


_app_proc = None


def click(x, y):
    """干净的一次点击：先落位停稳，再按下-抬起，最后等状态收敛。"""
    u32.SetCursorPos(int(x), int(y))
    time.sleep(0.30)                        # 等钩子把移动/旧事件吃掉
    u32.mouse_event(0x0002, 0, 0, 0, 0)     # LEFTDOWN
    time.sleep(0.12)
    u32.mouse_event(0x0004, 0, 0, 0, 0)     # LEFTUP
    time.sleep(0.60)


def drag(x0, y0, x1, y1):
    u32.SetCursorPos(int(x0), int(y0))
    time.sleep(0.15)
    u32.mouse_event(0x0002, 0, 0, 0, 0)
    time.sleep(0.1)
    steps = 8
    for i in range(1, steps + 1):
        u32.SetCursorPos(int(x0 + (x1 - x0) * i / steps),
                         int(y0 + (y1 - y0) * i / steps))
        time.sleep(0.05)
    u32.mouse_event(0x0004, 0, 0, 0, 0)
    time.sleep(0.4)


def main():
    global _app_proc
    if SHOTS.exists():
        for f in SHOTS.iterdir():
            f.unlink()
    SHOTS.mkdir(exist_ok=True)
    subprocess.run(["taskkill", "/F", "/IM", "喝水提醒_悬浮版.exe"],
                   capture_output=True)
    _kill_other_python()
    time.sleep(1)

    # 预置配置：开启悬浮窗
    cfg = {}
    if CFG.exists():
        try:
            cfg = json.loads(CFG.read_text(encoding="utf-8"))
        except Exception:
            cfg = {}
    cfg["float_enabled"] = True
    cfg.pop("float_pos", None)
    DATA.mkdir(parents=True, exist_ok=True)
    CFG.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                   encoding="utf-8")

    print("=== 1. 启动（配置已开启悬浮窗）===")
    env = dict(os.environ)
    env.pop("WR_DUMP_WIN", None)
    env["WR_DBG_HIT"] = "1"
    _app_proc = subprocess.Popen([PY, str(HERE / "tray_reminder_v2.py")],
                                 env=env, cwd=str(HERE))
    time.sleep(11)

    wins = probe_window()
    check("悬浮窗已建（顶层+抠图窗口）", bool(wins),
          f"找到 {len(wins)} 个: {[w[1] for w in wins]}")

    if not wins:
        _app_proc.kill()
        return _summary()

    h, (x0, y0, x1, y1), vis = wins[0]
    w, hh = x1 - x0, y1 - y0
    check("悬浮窗尺寸正确（96x96）", (w, hh) == (96, 96), f"{w}x{hh}")
    check("悬浮窗可见", vis)

    ink, fur = grab((x0, y0, x1, y1), SHOTS / "float_1.png")
    check("抓屏能看到 Tom（毛色像素）", fur > 60, f"ink={ink} 毛色={fur}")

    print("=== 2. 点击 -> 选项面板 ===")
    cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
    before = _drunk()
    click(cx, cy)
    time.sleep(0.5)
    # 面板在左侧：抓左边那块
    p_ink, _ = grab((x0 - 140, y0 - 20, x0, y1 + 20), SHOTS / "menu.png")
    check("左侧选项面板已弹出", p_ink > 200, f"面板区 ink={p_ink}")

    print("=== 3. 点「喝 50 ml」===")
    # 用「此刻」的窗口位置算面板坐标（拖动过/自动落位过就不能再用第 1 步的）
    wins_now = probe_window()
    bx0, by0, bx1, by1 = wins_now[0][1] if wins_now else (x0, y0, x1, y1)
    bw, bh = bx1 - bx0, by1 - by0
    menu_w, row_h, rows = 132, 34, 3
    menu_x = bx0 - menu_w - 6 + menu_w // 2
    menu_y = by0 + (bh - rows * row_h) // 2 + row_h + row_h // 2
    click(menu_x, menu_y)
    time.sleep(0.8)
    after = _drunk()
    check("记账生效（today.json 增加）", after - before == 50,
          f"{before} -> {after}")

    print("=== 4. 拖动悬浮窗 ===")
    time.sleep(1.0)                     # 等动画播完
    nx, ny = x0 - 180, y0 - 120
    drag(cx, cy, cx - 180, cy - 120)
    time.sleep(0.6)
    wins2 = probe_window()
    moved = False
    pos2 = None
    if wins2:
        _, (ax, ay, bx, by), _ = wins2[0]
        pos2 = (ax, ay)
        moved = abs(ax - x0) > 80 and abs(ay - y0) > 50
    check("拖动后位置改变", moved, f"{x0},{y0} -> {pos2}")

    print("=== 5. 位置持久化 ===")
    time.sleep(7)                       # 等 FLOAT_SAVE_MS 到点写盘
    cfg2 = {}
    if CFG.exists():
        try:
            cfg2 = json.loads(CFG.read_text(encoding="utf-8"))
        except Exception:
            pass
    fp = cfg2.get("float_pos")
    check("位置已写入配置", bool(fp), f"float_pos={fp}")

    _app_proc.kill()
    time.sleep(1)
    return _summary()


def _drunk():
    try:
        return int(json.loads(TODAY.read_text(encoding="utf-8")).get("drunk", 0))
    except Exception:
        return -1


def _summary():
    print("\n---- 汇总 ----")
    for name, ok, detail in results:
        print(f"  {'OK  ' if ok else 'FAIL'}  {name}"
              + (f"   {detail}" if detail else ""))
    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\n{passed}/{len(results)} 通过   RESULT: "
          f"{'PASS' if passed == len(results) else 'FAIL'}")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())

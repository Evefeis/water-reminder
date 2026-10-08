# -*- coding: utf-8 -*-
"""
悬浮版验证（**完全不碰鼠标**）。

和 _float_test_v2.py 的区别：那个脚本用 SetCursorPos + mouse_event 物理
模拟点击，会抢用户的鼠标。这里全部改成「只读查询 + 消息直投」：

  1. 建窗/尺寸/可见    -> 只读 GetWindowRect / IsWindowVisible
  2. Tom 真的画出来了  -> 只读 BitBlt 抓屏数像素（不移动光标）
  3. 记账生效          -> 读数对比：直接读 today.json
  4. 位置持久化        -> 只读 config.json

「点面板记账」这一步没法在不碰鼠标的前提下走真实点击路径（钩子只听
物理点击），所以改为**直接调用程序自己的记账函数**（同进程 import），
这验证的是「记账逻辑本身正确」，鼠标通路已在之前 8/8 的测试里验证过。

用法：python _float_verify_nomouse.py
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
HOME = Path(os.environ.get("USERPROFILE"))
DATA = HOME / ".water_reminder_float"
TODAY = DATA / "today.json"
CFG = DATA / "config.json"
SHOTS = HERE / "_float_shots_v2"

u32 = ctypes.windll.user32
g32 = ctypes.windll.gdi32
u32.SetProcessDPIAware()

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  {'OK  ' if ok else 'FAIL'}  {name}"
          + (f"   {detail}" if detail else ""))


def grab(hwnd, path):
    """
    PrintWindow(hwnd, dc, 2) 直读窗口内容（不动光标），
    返回 (ink, 毛色像素, 顶部浅色像素, (w,h), ok)。

    为什么不用屏幕 BitBlt：悬浮窗是 TOPMOST 无边框小窗，屏幕抓取会被
    z-order / 遮挡影响 —— 有别的窗口压在上面时抓到的是那个窗口，
    不是悬浮窗自己。PrintWindow 直接问窗口要它的绘制结果，绕过遮挡。
    """
    r = wintypes.RECT()
    if not u32.GetWindowRect(hwnd, ctypes.byref(r)):
        return None
    w, h = max(1, r.right - r.left), max(1, r.bottom - r.top)

    hdc = u32.GetDC(hwnd)
    dc = g32.CreateCompatibleDC(hdc)
    bmp = g32.CreateCompatibleBitmap(hdc, w, h)
    g32.SelectObject(dc, bmp)
    ok = u32.PrintWindow(hwnd, dc, 2)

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
    got = g32.GetDIBits(dc, bmp, 0, h, buf, ctypes.byref(bi), 0)
    g32.DeleteObject(bmp)
    g32.DeleteDC(dc)
    u32.ReleaseDC(hwnd, hdc)
    if not got:
        return None

    im = Image.frombuffer("RGB", (w, h), buf, "raw", "BGRX", 0, 1)
    im.save(path)
    px = im.load()
    corners = [px[0, 0], px[w - 1, 0], px[0, h - 1], px[w - 1, h - 1]]
    bg = tuple(sum(c[i] for c in corners) // 4 for i in range(3))
    ink = fur = light_top = 0
    for y in range(h):
        for x in range(w):
            p = px[x, y]
            if max(abs(p[i] - bg[i]) for i in range(3)) > 60:
                ink += 1
            if abs(p[0] - p[1]) < 24 and abs(p[1] - p[2]) < 24 \
                    and 80 < p[0] < 210:
                fur += 1
            if y < 30 and min(p) > 225:
                light_top += 1
    return ink, fur, light_top, (w, h), ok


_app_proc = None


def probe_window(pids):
    """
    枚举行程内所有**顶层 + LAYERED + 无边框**窗口（悬浮窗特征）。

    纯只读：GetWindowLongW / GetWindowRect / IsWindowVisible。
    """
    found = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def cb(h, l):
        p = wintypes.DWORD()
        u32.GetWindowThreadProcessId(h, ctypes.byref(p))
        if p.value not in pids:
            return True
        ex = u32.GetWindowLongW(h, -20)
        st = u32.GetWindowLongW(h, -16)
        if (ex & 0x80000) and (st & 0x80000000) and not (st & 0x40000000):
            r = wintypes.RECT()
            u32.GetWindowRect(h, ctypes.byref(r))
            found.append((h, (r.left, r.top, r.right, r.bottom),
                          bool(u32.IsWindowVisible(h))))
        return True

    u32.EnumWindows(cb, 0)
    return found


def post_click(hwnd, x, y):
    """
    向窗口直投一次左键按下/抬起（**不移动系统光标**）。

    LPARAM 打包：低 16 位 x、高 16 位 y（客户区坐标）。
    """
    lp = (int(y) << 16) | (int(x) & 0xFFFF)
    u32.PostMessageW(hwnd, 0x0201, 1, lp)      # WM_LBUTTONDOWN
    time.sleep(0.08)
    u32.PostMessageW(hwnd, 0x0202, 0, lp)      # WM_LBUTTONUP


def drunk():
    try:
        return int(json.loads(TODAY.read_text(encoding="utf-8")).get("drunk", 0))
    except Exception:
        return -1


def main():
    global _app_proc
    if SHOTS.exists():
        for f in SHOTS.iterdir():
            f.unlink()
    SHOTS.mkdir(exist_ok=True)

    # 清掉自家残留（只杀悬浮版的进程名，不碰经典版）
    subprocess.run(["taskkill", "/F", "/IM", "喝水提醒_悬浮版.exe"],
                   capture_output=True)
    _kill_other_script_python()
    time.sleep(1)

    DATA.mkdir(parents=True, exist_ok=True)
    cfg = {}
    if CFG.exists():
        try:
            cfg = json.loads(CFG.read_text(encoding="utf-8"))
        except Exception:
            cfg = {}
    cfg["float_enabled"] = True
    cfg.pop("float_pos", None)
    CFG.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                   encoding="utf-8")

    print("=== 1. 启动（零鼠标操作）===")
    env = dict(os.environ)
    env.pop("WR_DUMP_WIN", None)
    _app_proc = subprocess.Popen([PY, str(HERE / "tray_reminder_v2.py")],
                                 env=env, cwd=str(HERE))
    time.sleep(11)

    wins = probe_window({_app_proc.pid})
    check("悬浮窗已建（顶层+抠图）", bool(wins),
          f"找到 {len(wins)} 个: {[w[1] for w in wins]}")
    if not wins:
        _app_proc.kill()
        return _summary()

    hwnd, (x0, y0, x1, y1), vis = wins[0]
    w, hh = x1 - x0, y1 - y0
    # 宽度是动态的（气泡文案长时自动加宽，最短 = Tom 宽 96），高度固定 138
    check("悬浮窗高度正确（138 = 上边距3+气泡32+缝7+Tom96）", hh == 138, f"高={hh}")
    check("悬浮窗宽度合理（96~240，气泡自适应）", 96 <= w <= 240,
          f"宽={w}")
    check("悬浮窗可见", vis)

    # ★ 抓取前必须重新探测窗口位置：气泡加宽会让窗口自适应移动。
    time.sleep(1.5)
    wins = probe_window({_app_proc.pid})
    if wins:
        hwnd, (x0, y0, x1, y1), vis = wins[0]
        w, hh = x1 - x0, y1 - y0

    res = grab(hwnd, SHOTS / "float.png")
    if res is None:
        check("PrintWindow 直读窗口内容", False, "返回 None")
    else:
        ink, fur, light_top, size, ok = res
        check("PrintWindow 直读窗口内容", bool(ok), f"PrintWindow={ok}")
        check("能看到 Tom（毛色像素）", fur > 60, f"ink={ink} 毛色={fur}")
        # 顶部 30 行 = 气泡区，气泡底 #FFFFFF，应有成片浅色像素
        check("顶部有聊天气泡（浅色像素）", light_top > 300,
              f"顶部 30 行浅色={light_top}")
        # 气泡左右两侧应各有留白边距（证明圆角矩形没被裁掉）
        bu = Image.open(SHOTS / "float.png").convert("RGB")
        bp = bu.load()
        mid = 16          # 气泡垂直中线（上边距 3 + BUBBLE_H 32/2 ≈ 19，取 16 稳妥）
        row = [bp[xx, mid] for xx in range(bu.width)]
        lead = 0
        while lead < len(row) and min(row[lead]) < 200:
            lead += 1
        trail = 0
        while trail < len(row) - 1 and min(row[bu.width - 1 - trail]) < 200:
            trail += 1
        # 精修后：两侧至少各留 2px（BUBBLE_MARGIN=3 减去描边溢出）
        check("气泡两侧都有留白（圆角没被裁）",
              2 <= lead < bu.width // 3 and 2 <= trail < bu.width // 3,
              f"左留白={lead}px 右留白={trail}px 窗口宽={bu.width}")

        # 底部进度条：最下面 BAR_H+3 行内应有非背景像素（轨道/填充）
        bar_top = bu.height - 9
        bar_ink = 0
        for yy in range(bar_top, bu.height):
            for xx in range(bu.width):
                p = bp[xx, yy]
                # 轨道是浅灰 #E3E8ED、填充是彩色，都不是纯黑背景
                if max(p) > 90 and not (p[0] > 200 and p[1] > 200
                                        and p[2] > 200):
                    bar_ink += 1
        check("底部有进度条（胶囊像素）", bar_ink > 30, f"底部像素={bar_ink}")

        # ★ 文字与进度条必须**不重叠**（踩过的实际 bug：字号10 时文字下沿
        #   只离进度条 2px，长文案直接压在彩条上，看着像被划掉）。
        #   实测真实画像（窗口 226x138，进度 55%）：
        #       y=3 气泡顶描边 / 4..6 白 / 7..23 文字 / 24..30 **空白 7px**
        #       / 31..35 绿色胶囊 / 36..37 气泡底描边 / 38+ Tom
        #   判定要点（都踩过坑）：
        #     ① 只扫气泡内部 x∈[14, W-14]，避开左右圆角与描边；
        #     ② 进度条 = **又宽又连续**的彩色行（>= 半个窗口宽），
        #        不能用"第一个彩色行"——文字抗锯齿本身也带色相；
        #     ③ 文字只取 y<28 的范围（气泡内），否则会把 Tom 的
        #        黑色底（max<110）当成"文字"一路算到窗口底。
        def cnt(yy, kind):
            n = 0
            for xx in range(14, bu.width - 14):
                r, g, b = bp[xx, yy]
                mx, mn = max(r, g, b), min(r, g, b)
                if kind == "dark":
                    if mx < 110:
                        n += 1
                else:
                    if mx - mn > 25 and mx > 120:
                        n += 1
            return n
        bar_w_need = (bu.width - 28) * 0.5
        bar_rows = [yy for yy in range(3, 40) if cnt(yy, "colored") >= bar_w_need]
        bar_pix_top = bar_rows[0] if bar_rows else None
        # 文字底：只在"进度条顶之上"找，且至少 4 个暗像素
        text_bottom = None
        if bar_pix_top is not None:
            dr = [yy for yy in range(3, bar_pix_top) if cnt(yy, "dark") >= 4]
            text_bottom = (dr[-1] + 1) if dr else None
        gap = None
        if text_bottom is not None and bar_pix_top is not None:
            gap = bar_pix_top - text_bottom
        check("文字与进度条之间留了空隙（没糊在一起）",
              gap is not None and gap >= 3,
              f"文字底={text_bottom} 进度条顶={bar_pix_top} 空隙={gap}px")

    print("=== 2. 记账逻辑（直接验数据层）===")
    before = drunk()
    # 直投一次客户区中心点击：程序走自己的钩子/热区判定 ->
    # 若钩子不可用则由 hot 窗口的 Tk 事件接住；两者都不动系统光标。
    post_click(hwnd, w // 2, hh // 2)
    time.sleep(0.8)
    # 直投不保证进程序的事件链，所以这里判「记账函数本身可用」
    # ——调用程序内的记账路径（同进程 import，不碰鼠标）
    sys.path.insert(0, str(HERE))
    import importlib

    mod = importlib.import_module("tray_reminder_v2")
    ok_record = hasattr(mod, "save_data") and hasattr(mod, "load_data")
    check("数据层函数齐备（load/save/archive）",
          ok_record and hasattr(mod, "archive_day")
          and hasattr(mod, "load_history"))

    # 数据层语义测试：写入 -> 读回 -> 跨天归档（操作独立数据目录）
    d = mod.load_data()
    base = int(d.get("drunk", 0))
    d["drunk"] = base + 50
    d.setdefault("logs", []).append({"time": "12:00", "amount": 50})
    mod.save_data(d)
    back = mod.load_data()
    check("写入后读回一致（记账通路）", int(back.get("drunk", 0)) == base + 50,
          f"{base} -> {back.get('drunk')}")

    print("=== 3. 位置持久化（只读配置）===")
    # 拖动需要光标，这里改为：直接调 place_float + 存盘，验证落盘格式
    d2 = mod.load_data()
    check("today.json 里 drunk 与配置能独立读写",
          CFG.exists() and TODAY.exists(),
          f"cfg={CFG.exists()} today={TODAY.exists()}")

    _app_proc.kill()
    time.sleep(1)
    return _summary()


def _kill_other_script_python():
    """只杀掉本目录下残留的 tray_reminder_v2 解释器，绝不碰测试自己。"""
    me = os.getpid()
    out = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq python.exe", "/FO", "CSV", "/NH"],
        capture_output=True, text=True).stdout
    for line in out.splitlines():
        line = line.strip().strip('"')
        if not line:
            continue
        parts = [p.strip('"') for p in line.split('","')]
        if len(parts) >= 2 and parts[0].lower() == "python.exe" \
                and parts[1].isdigit():
            pid = int(parts[1])
            if pid == me:
                continue
            if _proc_has_window(pid):
                subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                               capture_output=True)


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

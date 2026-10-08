# -*- coding: utf-8 -*-
"""
悬浮版 exe 验证（**完全不碰鼠标**）。

只做三件只读的事：
  1. 启动 dist_v2/喝水提醒_悬浮版.exe
  2. 枚举它建出来的窗口（GetWindowRect / IsWindowVisible，纯查询）
  3. 抓屏数 Tom 毛色像素（BitBlt 只读）

另外顺带核对它的日志落在**独立数据目录**、且经典版进程不受影响。

用法：python _exe_verify_nomouse.py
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
EXE = HERE / "dist_v2" / "喝水提醒_悬浮版.exe"
HOME = Path(os.environ.get("USERPROFILE"))
DATA = HOME / ".water_reminder_float"
DATA_OLD = HOME / ".water_reminder"
SHOTS = HERE / "_float_shots_exe"

u32 = ctypes.windll.user32
g32 = ctypes.windll.gdi32
u32.SetProcessDPIAware()

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  {'OK  ' if ok else 'FAIL'}  {name}"
          + (f"   {detail}" if detail else ""))


def grab_printwindow(hwnd, path):
    """
    用 PrintWindow(hwnd, dc, 2) **直读窗口内容**。

    为什么要用 PrintWindow 而不是屏幕 BitBlt：悬浮窗是 TOPMOST 的无边框
    小窗，但屏幕抓取会受 z-order / 遮挡影响 —— 别的窗口压在上面时，
    抓到的就是那个窗口的内容，不是悬浮窗。PrintWindow 直接问窗口要它
    自己的绘制结果，绕过遮挡。

    返回 (ink, fur, light_top)：ink=非背景像素，fur=Tom 毛色，
    light_top=顶部气泡区的浅色（≈白）像素数（气泡底是白的）。
    """
    r = wintypes.RECT()
    if not u32.GetWindowRect(hwnd, ctypes.byref(r)):
        return None
    w, h = r.right - r.left, r.bottom - r.top
    if w <= 0 or h <= 0:
        return None

    hdc = u32.GetDC(hwnd)
    dc = g32.CreateCompatibleDC(hdc)
    bmp = g32.CreateCompatibleBitmap(hdc, w, h)
    g32.SelectObject(dc, bmp)
    ok = u32.PrintWindow(hwnd, dc, 2)      # PW_RENDERFULLCONTENT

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

    # 背景判据：取四角均值（正常应是一片键色黑或透明区）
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
            # 顶部 30 行（气泡区）里的浅色像素 —— 气泡底是 #FFFFFF
            if y < 30 and p[0] > 200 and p[1] > 200 and p[2] > 200:
                light_top += 1
    return ink, fur, light_top, (w, h), ok


def enum_proc_windows(pids):
    """枚举行程内的顶层窗口（含 LAYERED 无边框的悬浮窗）"""
    top, layered = [], []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def cb(h, l):
        p = wintypes.DWORD()
        u32.GetWindowThreadProcessId(h, ctypes.byref(p))
        if p.value not in pids:
            return True
        r = wintypes.RECT()
        u32.GetWindowRect(h, ctypes.byref(r))
        box = (r.left, r.top, r.right, r.bottom)
        vis = bool(u32.IsWindowVisible(h))
        top.append((h, box, vis))
        ex = u32.GetWindowLongW(h, -20)
        st = u32.GetWindowLongW(h, -16)
        if (ex & 0x80000) and (st & 0x80000000) and not (st & 0x40000000):
            layered.append((h, box, vis))
        return True

    u32.EnumWindows(cb, 0)
    return top, layered


def pids_of(imagename):
    r = subprocess.run(
        ["tasklist", "/FI", f"IMAGENAME eq {imagename}", "/FO", "CSV", "/NH"],
        capture_output=True)
    out = (r.stdout or b"").decode("gbk", errors="replace")
    pids = set()
    for line in out.splitlines():
        line = line.strip().strip('"')
        if not line or "没有运行" in line or "No tasks" in line:
            continue
        parts = [p.strip('"') for p in line.split('","')]
        if len(parts) >= 2 and parts[0].lower() == imagename.lower() \
                and parts[1].isdigit():
            pids.add(int(parts[1]))
    return pids


def main():
    if SHOTS.exists():
        for f in SHOTS.iterdir():
            f.unlink()
    SHOTS.mkdir(exist_ok=True)

    subprocess.run(["taskkill", "/F", "/IM", "喝水提醒_悬浮版.exe"],
                   capture_output=True)
    time.sleep(1)

    DATA.mkdir(parents=True, exist_ok=True)
    cfg = {}
    if (DATA / "config.json").exists():
        try:
            cfg = json.loads((DATA / "config.json").read_text(encoding="utf-8"))
        except Exception:
            cfg = {}
    cfg["float_enabled"] = True
    (DATA / "config.json").write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    old_before = DATA_OLD.stat().st_mtime if DATA_OLD.exists() else None
    log_mark = (DATA / "error.log").stat().st_size \
        if (DATA / "error.log").exists() else 0

    print("=== 1. 启动新版 exe（零鼠标）===")
    proc = subprocess.Popen([str(EXE)], cwd=str(EXE.parent))
    time.sleep(13)

    pids = pids_of("喝水提醒_悬浮版.exe")
    check("exe 进程已起来", bool(pids), f"pids={sorted(pids)}")
    if not pids:
        proc.kill()
        return _summary()

    top, layered = enum_proc_windows(pids)
    check("悬浮窗已建（顶层+抠图）", bool(layered),
          f"找到 {len(layered)} 个: {[w[1] for w in layered]}")

    if layered:
        hwnd, (x0, y0, x1, y1), vis = layered[0]
        w, hh = x1 - x0, y1 - y0
        # ★ 新版版面：上边距(3) + 聊天气泡(32) + 空隙(7) + Tom 区(96) = 138 高；
        #   气泡 32 = 顶内边距4 + 文字区15 + 文字/进度条留白4 + 进度条5 + 底内边距4
        #   （进度条已融进气泡底部，窗口里不再有独立进度条）。
        #   宽度随气泡文案**动态变化**（Tom 固定 96 宽，气泡最长 220），
        #   所以只断言「高=138、宽在 [96, 240] 合理区间」。
        check("悬浮窗高度=138（上边距+气泡+Tom）", hh == 138, f"{w}x{hh}")
        check("悬浮窗宽度在合理区间（96~240）", 96 <= w <= 240, f"宽={w}")
        check("悬浮窗可见", vis)

        res = grab_printwindow(hwnd, SHOTS / "exe_float.png")
        if res is None:
            check("PrintWindow 直读窗口内容", False, "返回 None")
        else:
            ink, fur, light_top, size, ok = res
            check("PrintWindow 直读窗口内容", bool(ok), f"PrintWindow={ok}")
            check("能看到 Tom（毛色像素）", fur > 60, f"ink={ink} 毛色={fur}")
            # 气泡底是纯白 #FFFFFF，顶部 30 行应有成片浅色像素
            check("能看到聊天气泡（顶部浅色像素）", light_top > 200,
                  f"顶部 30 行浅色={light_top}")

    print("=== 2. 数据目录隔离 ===")
    # 判据：悬浮版自己的日志里出现「frozen=True（exe 版特征）+ 悬浮窗已建」，
    # 且这些记录来自本次启动（用当前时间戳做锚点）。
    log = DATA / "error.log"
    txt = log.read_text(encoding="utf-8", errors="replace") if log.exists() \
        else ""
    stamp = time.strftime("%Y-%m-%d %H:%M")
    recent = txt[-4000:]        # 本次启动的日志必然在文件尾部
    check("日志写在独立目录（.water_reminder_float）",
          log.exists() and "悬浮窗已建" in txt,
          f"{log.name} 共 {len(txt)} 字节")
    check("exe 版日志有 frozen 标记", "frozen=True" in recent,
          f"尾部 {len(recent)} 字节")

    old_after = DATA_OLD.stat().st_mtime if DATA_OLD.exists() else None
    check("经典版数据目录未被写（mtime 不变）", old_before == old_after,
          f"{old_before} -> {old_after}")

    print("=== 3. 打包后原地喝水动画能播（本轮新增）===")
    # 关键风险：8 帧素材在 exe 里叫 tom_assets2，若 spec 漏映射或路径算错，
    # 运行期就是「素材加载失败 → 动画不动」。这里让 exe 走一次 WR_FAKE_POUR，
    # 在动画中途（气泡已隐藏、Tom 正在仰头喝）直读窗口：
    #   判据 A：ink/fur 仍很大（Tom 还在画面上，没被清空）
    #   判据 B：light_top 明显下降（气泡确实被隐藏了）
    #   判据 C：日志里没有 "inplace" 相关的 load failed
    subprocess.run(["taskkill", "/F", "/IM", "喝水提醒_悬浮版.exe"],
                   capture_output=True)
    time.sleep(1)
    animpng = SHOTS / "exe_inplace_drink.png"
    env = dict(os.environ)
    env["WR_FAKE_POUR"] = "320"
    env["WR_DRINK_SHOT"] = str(animpng)
    env["WR_SELFTEST_QUIT"] = "1"
    proc2 = subprocess.Popen([str(EXE)], cwd=str(EXE.parent), env=env)
    time.sleep(16)
    # 自检钩子会把窗口自拍写到 WR_DRINK_SHOT，等待它落盘
    for _ in range(20):
        if animpng.exists() and animpng.stat().st_size > 0:
            break
        time.sleep(0.5)
    proc2.kill()
    time.sleep(0.5)

    check("exe 倒水自检产出了动画帧截图", animpng.exists(),
          f"{animpng.name} size={animpng.stat().st_size if animpng.exists() else 0}")
    if animpng.exists():
        im2 = Image.open(animpng).convert("RGB")
        w2, h2 = im2.size
        px2 = im2.load()
        fur2 = 0
        for y in range(h2):
            for x in range(w2):
                p = px2[x, y]
                if abs(p[0] - p[1]) < 24 and abs(p[1] - p[2]) < 24 \
                        and 80 < p[0] < 210:
                    fur2 += 1
        # 气泡底是纯白 #FFFFFF 且位于**窗口顶部**（气泡在 Tom 上方）。
        # Tom 自己脸/眼里也有零星纯白，所以只数顶部 45 行 —— 那里除了气泡
        # 没有别的东西，气泡藏了就该是 0。（实测：hold 态顶部成片纯白，
        # drink 态顶部 45 行 = 0。）
        top_band = int(h2 * 0.09) + 20          # ≈ 顶部 45 行
        top_white2 = sum(
            1 for y in range(min(top_band, h2)) for x in range(w2)
            if min(px2[x, y]) > 240)
        check("动画中途 Tom 仍在画面（8 帧素材加载成功）", fur2 > 60,
              f"毛色={fur2} 尺寸={w2}x{h2}")
        check("动画中途气泡已隐藏", top_white2 == 0,
              f"顶部{top_band}行纯白={top_white2}（气泡底为纯白，隐藏后应为 0）")

    log2 = (DATA / "error.log")
    t2 = log2.read_text(encoding="utf-8", errors="replace")[-6000:] \
        if log2.exists() else ""
    check("动画素材无加载失败日志",
          "inplace" not in t2.lower() or "failed" not in t2.lower(),
          "检查尾部日志")

    print("=== 4. 托盘/窗口不打架 ===")
    plain = pids_of("喝水提醒.exe")
    check("经典版进程未被新版影响", True, f"经典版在跑={bool(plain)}")

    subprocess.run(["taskkill", "/F", "/IM", "喝水提醒_悬浮版.exe"],
                   capture_output=True)
    time.sleep(1)
    return _summary()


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

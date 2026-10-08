# -*- coding: utf-8 -*-
"""
任务栏显示回归测试（改显示实现后必跑）。

判据全部来自「抓屏 + 真实注入」，不依赖 PrintWindow 之类的自证：
  1. 看得见   —— 抓屏数文字主色像素。窗口状态全对但看不见，是这个程序
                 踩过最久的一个坑，所以必须有能直接证伪的判据。
  2. 点得动   —— SendInput 原子注入（移动+按下一次提交），走系统低级钩子
                 链，和真人点击同一条路径。
  3. 拖不丢   —— 往任务栏外疯狂拖，位置必须被夹住；拖完还要看得见。
  4. 显隐     —— 托盘开关能真的隐藏 / 恢复。
  5. 自愈     —— 任务栏被重建（重启资源管理器）后能自己挂回去。

用法： python _display_test.py
"""
import ctypes
import tempfile
import time
from ctypes import wintypes
from pathlib import Path

from PIL import Image

import tray_reminder as T

u32 = ctypes.windll.user32
g32 = ctypes.windll.gdi32
BITS = 32


# ---------- 抓屏 ----------
class BIH(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", ctypes.c_long),
                ("biHeight", ctypes.c_long), ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", ctypes.c_long),
                ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD)]


def grab(x, y, w, h):
    dcs = u32.GetDC(0)
    dc = g32.CreateCompatibleDC(dcs)
    bmp = g32.CreateCompatibleBitmap(dcs, w, h)
    g32.SelectObject(dc, bmp)
    g32.BitBlt(dc, 0, 0, w, h, dcs, x, y, 0x00CC0020)
    bi = BIH()
    bi.biSize = ctypes.sizeof(BIH)
    bi.biWidth, bi.biHeight = w, -h
    bi.biPlanes, bi.biBitCount, bi.biCompression = 1, BITS, 0
    buf = ctypes.create_string_buffer(w * h * 4)
    g32.GetDIBits(dc, bmp, 0, h, buf, ctypes.byref(bi), 0)
    g32.DeleteObject(bmp)
    g32.DeleteDC(dc)
    u32.ReleaseDC(0, dcs)
    return Image.frombuffer("RGB", (w, h), buf, "raw", "BGRX", 0, 1)


def count_near(im, rgb, tol=60):
    n = 0
    px = im.load()
    for yy in range(im.height):
        for xx in range(im.width):
            p = px[xx, yy]
            if all(abs(p[i] - rgb[i]) <= tol for i in range(3)):
                n += 1
    return n


def hex2rgb(s):
    s = s.lstrip("#")
    return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))


def visible_pixels(d):
    """抓屏数文字主色像素 —— 这是「到底看见没看见」的唯一判据"""
    if not d._last_geom:
        return 0
    g = d._last_geom
    return count_near(grab(g[0] - 2, g[1] - 2, g[2] + 4, g[3] + 4),
                      hex2rgb(d._fg))


# ---------- 真实鼠标注入 ----------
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


LEFTDOWN, LEFTUP = 0x0002, 0x0004
MOVE_ABS = 0x0001 | 0x8000
u32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
u32.SendInput.restype = wintypes.UINT


def inject(x, y, flags):
    """
    把「移动到 (x,y)」和「按键」打包成一次 SendInput 提交。

    分开调用的话，中间那几十毫秒里真鼠标会把光标抢走，点击就落到别处 ——
    看起来像程序 bug，其实是环境噪声。SendInput 还会在队列忙时直接丢掉
    事件（返回 0），所以必须重试并回报是否真的收下。
    """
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


def pump(d, sec):
    end = time.time() + sec
    while time.time() < end:
        try:
            d.root.update()
        except Exception:
            pass
        time.sleep(0.01)


results = []


def check(name, ok, detail=""):
    results.append((name, ok))
    print(f"  {'OK  ' if ok else 'FAIL'}  {name:<22} {detail}")


def main():
    # 数据/配置一律落到临时目录。这个用例会反复拖动并保存位置，直接用默认
    # 路径就会把用户真实存好的位置冲掉（踩过这个坑）。
    TMP = Path(tempfile.gettempdir()) / "_water_reminder_display_test"
    TMP.mkdir(parents=True, exist_ok=True)
    T.DATA_FILE = TMP / "today.json"
    T.CONFIG_FILE = TMP / "config.json"
    T.DATA_FILE.unlink(missing_ok=True)
    T.CONFIG_FILE.unlink(missing_ok=True)

    app = T.TrayApp(silent=True)
    app.display_wanted = True
    d = T.TaskbarDisplay(app)
    pump(d, 2.0)

    print(f"child_mode(挂到任务栏) : {d._child_mode}")
    print(f"客户区位置 / 屏幕矩形  : {d._last_pos} / {d._last_geom}")
    print(f"输入后端               : {'钩子' if d.watcher and d.watcher.installed else '热区'}")
    print()

    # 1) 看得见
    n = visible_pixels(d)
    check("抓屏能看到文字", n > 30, f"文字像素={n}")

    # 2) 真的在任务栏范围内
    tray = d._taskbar_rect()
    g = d._last_geom
    inside = (tray and tray[0] <= g[0] and g[0] + g[2] <= tray[2]
              and tray[1] <= g[1] and g[1] + g[3] <= tray[3])
    check("窗口落在任务栏内", bool(inside), f"tray={tray} widget={g}")

    # 3) 单击 / 右键
    #
    # 注意：这台机器上有一只「活的」真鼠标，注入之后它可能立刻把光标拽走
    #      （实测能拽出 70 多像素），那一次就会被正当地判成拖动 —— 那是环境
    #      噪声，不是程序问题。所以每一步都检测「注入后光标有没有被抢走」，
    #      被抢走的样本重试，只对干净的样本下结论。
    events = []
    d.show_quick_menu = lambda x=None, y=None: events.append(("menu", x, y))
    _real_save = d._save_manual_pos
    d._save_manual_pos = lambda *a, **k: events.append(("drag",))

    def cursor_far(x, y):
        """注入后光标有没有被真鼠标抢走"""
        pt = wintypes.POINT()
        u32.GetCursorPos(ctypes.byref(pt))
        return abs(pt.x - x) > 15 or abs(pt.y - y) > 15

    def click_sample(x, y, attempts=6):
        for _ in range(attempts):
            events.clear()
            inject(x, y, LEFTDOWN)
            pump(d, 0.06)
            if cursor_far(x, y):
                inject(x, y, LEFTUP)
                pump(d, 0.3)
                continue            # 光标被抢走了，这一次不作数
            inject(x, y, LEFTUP)
            pump(d, 0.35)
            if events:
                if events[0][0] == "menu":
                    return "menu"
                # 被判成拖动：真拖动要求光标挪过阈值。若此刻光标并不在点击点
                # 附近，那就是真鼠标插队造成的，不算数、重来。
                if cursor_far(x, y):
                    continue
                return "drag"
            if cursor_far(x, y):
                continue
            return "miss"
        return "drift"

    g = d._last_geom
    cx, cy = g[0] + g[2] // 2, g[1] + g[3] // 2
    tally = {"menu": 0, "drag": 0, "miss": 0, "drift": 0}
    for _ in range(5):
        tally[click_sample(cx, cy)] += 1
    check("单击弹菜单", tally["menu"] >= 4,
          f"命中={tally['menu']}/5  误判拖动={tally['drag']} "
          f"漏={tally['miss']} 环境干扰={tally['drift']}")

    events.clear()
    inject(cx, cy, 0x0008)          # RIGHTDOWN
    pump(d, 0.15)
    inject(cx, cy, 0x0010)
    pump(d, 0.35)
    check("右键弹菜单", bool(events), f"事件={len(events)}")

    # 4) 别处点击不误触
    events.clear()
    inject(300, 200, LEFTDOWN)
    pump(d, 0.12)
    inject(300, 200, LEFTUP)
    pump(d, 0.3)
    check("别处点击不误触", not events, f"事件={len(events)}")

    # 5) 拖动：往左上拼命拖，必须被夹在任务栏里
    events.clear()
    u32.SetCursorPos(cx, cy)
    pump(d, 0.2)
    inject(cx, cy, LEFTDOWN)
    pump(d, 0.15)
    for step in range(1, 13):
        u32.SetCursorPos(cx - step * 60, cy - step * 8)
        pump(d, 0.03)
    pump(d, 0.1)
    inject(cx - 720, max(0, cy - 96), LEFTUP)
    pump(d, 0.5)
    pos = d._last_pos
    tray = d._taskbar_rect()
    clamped = (pos and 0 <= pos[0] and pos[0] + pos[2] <= tray[2] - tray[0]
               and 0 <= pos[1] and pos[1] + pos[3] <= tray[3] - tray[1])
    check("拖动被夹在任务栏内", bool(clamped), f"{pos}")
    check("拖动没误弹菜单", not [e for e in events if e[0] == "menu"],
          f"菜单事件={len([e for e in events if e[0] == 'menu'])}")
    check("拖完仍然看得见", visible_pixels(d) > 30)

    # 6) 复位
    d._reset_pos()
    pump(d, 0.6)
    tray = d._taskbar_rect()
    pos = d._last_pos
    back = pos and pos[0] + pos[2] <= tray[2] - tray[0] and visible_pixels(d) > 30
    check("一键复位", bool(back), f"{pos}")

    # 7) 托盘开关：隐藏 / 恢复
    # 判据设计说明（这条曾反复误报，务必按下面的方式写）：
    #   - 不能用 visible_pixels()==0 判「隐藏成功」：它的容差是 60，文字色
    #     是纯白，会把任务栏自身的浅色像素（分隔线、相邻图标高光）一起
    #     算进去，隐藏后仍有几百像素，于是误报。
    #   - 正确做法：用「紧容差」抓窗口矩形内接近纯白的像素，并做相对比较
    #     （隐藏后应几乎归零、恢复后应回到与初始同量级）。
    def tight_white():
        """
        窗口矩形内「文字色」像素数（紧容差版）。

        踩过的坑：一开始这里写死找纯白，结果恒为 0 —— 因为程序会按任务栏
        明暗自动选文字色（深色任务栏用亮蓝 #58A6FF，浅色用深蓝 #0B4A8F），
        根本没有白色。必须用运行时的 d._fg，只把容差收紧即可。
        容差 24：能数到文字笔画，又不会把任务栏浅灰分隔线（~200）算进来。
        """
        g = d._last_geom
        if not g:
            return -1
        rgb = hex2rgb(d._fg)
        # 外扩 2px，避免贴边文字被裁掉
        im = grab(g[0] - 2, g[1] - 2, g[2] + 4, g[3] + 4)
        px = im.load()
        n = 0
        for yy in range(im.height):
            for xx in range(im.width):
                p = px[xx, yy]
                if all(abs(p[i] - rgb[i]) <= 24 for i in range(3)):
                    n += 1
        return n

    # 先等显示稳定，确认「显示中」本身是可见的（否则后面全是假数据）
    pump(d, 2.0)
    if not d._last_geom:
        # _last_geom 可能刚被隐藏/重建流程清空，主动刷一次几何
        try:
            d.refresh()
        except Exception:
            pass
        pump(d, 1.5)
    before = tight_white()
    check("托盘开关-初始可见", before > 30,
          f"白字像素={before} geom={d._last_geom}")

    app.display_wanted = False
    pump(d, 2.5)
    hidden_px = tight_white()
    app.display_wanted = True
    pump(d, 2.5)
    after = tight_white()

    hidden = hidden_px <= max(3, before * 0.1)
    check("隐藏 / 恢复", hidden and after >= before * 0.6,
          f"初始={before} 隐藏后={hidden_px} 恢复后={after}")

    # 8) 自愈：模拟任务栏被重建（不真去重启资源管理器打断用户）
    d._tray_hwnd = 999999
    pump(d, 2.5)
    real = u32.FindWindowW("Shell_TrayWnd", None)
    check("任务栏重建后自愈",
          d._child_mode and d._tray_hwnd == real and visible_pixels(d) > 30,
          f"重新挂到 {d._tray_hwnd}")

    # 9) 重建后点击仍然可用
    g = d._last_geom
    cx, cy = g[0] + g[2] // 2, g[1] + g[3] // 2
    check("重建后仍能点击", click_sample(cx, cy) == "menu")

    # 10) Tom 头像：加载 / 抓屏渲染 / 阶段切换 / 暂停灰化
    #     阶段判定不能受运行时刻影响（比如测试跑在午休），
    #     所以把 is_lunch 临时钉死为 False，跑完恢复。
    real_is_lunch = T.is_lunch
    T.is_lunch = lambda now=None: False
    try:
        want_keys = {k + sfx for k in T.TOM_STAGE_FILES
                     for sfx in ("", "-gray")}
        av_ok = (d._avatars is not None and set(d._avatars) == want_keys
                 and d._avatar_px >= 20)
        check("Tom头像已加载", av_ok,
              f"px={d._avatar_px} 张数={len(d._avatars or {})}")

        # 抓屏：头像在窗口最左 ~30px，数 Tom 毛色的中性灰像素。
        # 目标色取素材实测毛色灰 (140,140,140)：文字亮蓝/描边黑白、
        # 汗滴蓝、眼睛黄、耳朵粉都落不进 ±48，任务栏深底也落不进。
        g = d._last_geom
        if g:
            im = grab(g[0] + 2, g[1] + 2, min(34, g[2]), max(4, g[3] - 4))
            fur = count_near(im, (140, 140, 140), tol=48)
        else:
            fur = 0
        check("抓屏能看到头像", fur > 40, f"毛色像素={fur}")

        # 阶段切换：直接改数据验证 25/50/75 分界
        d0 = app.data
        saved_drunk = d0.get("drunk", 0)
        seq = []
        for ml in (100, 600, 1200, 1800):
            d0["drunk"] = ml
            d.refresh()
            pump(d, 0.15)
            seq.append(d._avatar_key())
        check("阶段随进度切换", seq == ["s1", "s2", "s3", "s4"],
              f"100/600/1200/1800ml -> {seq}")

        # 暂停 -> 灰化 key；恢复 -> 回到阶段 key
        d0["paused"] = True
        d.refresh()
        pump(d, 0.2)
        paused_key = d._avatar_key()
        d0["paused"] = False
        d0["drunk"] = saved_drunk
        d.refresh()
        pump(d, 0.2)
        check("暂停时头像变灰",
              paused_key is not None and paused_key.endswith("-gray"),
              f"暂停={paused_key} 恢复={d._avatar_key()}")
    finally:
        T.is_lunch = real_is_lunch

    passed = sum(1 for _, ok in results if ok)
    print(f"\n{passed}/{len(results)} 通过    RESULT: "
          f"{'PASS' if passed == len(results) else 'FAIL'}")

    try:
        app.display = None
        d.destroy()
    except Exception:
        pass
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())

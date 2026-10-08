# -*- coding: utf-8 -*-
"""
零鼠标：用 PrintWindow(hwnd, dc, 2) 直读悬浮窗内容并保存 PNG，供目视确认气泡。
不移动鼠标、不点击、不抢焦点。
用法: python _float_shot.py [out.png]
"""
import ctypes
import ctypes.wintypes as wt
import os
import sys
import time

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

PW_RENDERFULLCONTENT = 0x00000002
SRCCOPY = 0x00CC0020
DIB_RGB_COLORS = 0

TARGET_TITLE = os.environ.get("WR_SHOT_TITLE", "喝水进度-F")


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG),
        ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]


def find_windows(title):
    """EnumWindows 找可见且标题匹配的窗口，返回 [(hwnd, title, rect)]。"""
    found = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def cb(hwnd, lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        n = user32.GetWindowTextLengthW(hwnd)
        if n <= 0:
            return True
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        t = buf.value
        if title in t:
            r = wt.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(r))
            found.append((hwnd, t, (r.left, r.top, r.right, r.bottom)))
        return True

    user32.EnumWindows(cb, 0)
    return found


def print_window_png(hwnd, path):
    """PrintWindow(...,PW_RENDERFULLCONTENT) 直读窗口内容 → PNG。返回 (w,h,统计)。"""
    r = wt.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(r)):
        return None
    w, h = r.right - r.left, r.bottom - r.top
    if w <= 0 or h <= 0:
        return None

    hdc = user32.GetDC(hwnd)
    mdc = gdi32.CreateCompatibleDC(hdc)
    bmp = gdi32.CreateCompatibleBitmap(hdc, w, h)
    gdi32.SelectObject(mdc, bmp)

    ok = user32.PrintWindow(hwnd, mdc, PW_RENDERFULLCONTENT)

    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = w
    bmi.bmiHeader.biHeight = -h          # 负=自顶向下
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = 0

    buf = ctypes.create_string_buffer(w * h * 4)
    got = gdi32.GetDIBits(mdc, bmp, 0, h, buf, ctypes.byref(bmi), DIB_RGB_COLORS)

    gdi32.DeleteObject(bmp)
    gdi32.DeleteDC(mdc)
    user32.ReleaseDC(hwnd, hdc)

    if not got:
        return None

    # 统计
    px = buf.raw
    light = dark = 0
    for i in range(0, len(px), 4):
        b, g, rr = px[i], px[i + 1], px[i + 2]
        if b > 200 and g > 200 and rr > 200:
            light += 1
        elif b < 90 and g < 90 and rr < 90:
            dark += 1

    # 写 PNG（用 PIL，若无则写 BMP 兜底）
    try:
        from PIL import Image
        img = Image.frombuffer("RGBA", (w, h), px, "raw", "BGRA", 0, 1)
        img = img.convert("RGB")
        img = img.resize((w * 3, h * 3), Image.NEAREST)   # 放大 3 倍便于目视
        img.save(path)
    except Exception as e:
        with open(path + ".bmp", "wb") as f:
            f.write(b"ERR:" + str(e).encode())
    return w, h, ok, light, dark


def main():
    out = sys.argv[1] if len(sys.argv) > 1 else "_float_shot.png"
    wins = find_windows(TARGET_TITLE)
    if not wins:
        print("NO WINDOW with title containing:", TARGET_TITLE)
        wins_all = find_windows("喝水")
        print("候选:", [(t, r) for _, t, r in wins_all])
        return 1
    for hwnd, t, rect in wins:
        x0, y0, x1, y1 = rect
        res = print_window_png(hwnd, out)
        if res is None:
            print(f"hwnd={hwnd} title={t!r} rect={rect} PrintWindow FAIL")
            continue
        w, h, ok, light, dark = res
        print(f"hwnd={hwnd} title={t!r} rect={rect}")
        print(f"  size={w}x{h} PrintWindow={ok} 浅色={light} 深色={dark}")
        print(f"  已保存: {out}  ({os.path.abspath(out)})")
    return 0


if __name__ == "__main__":
    sys.exit(main())

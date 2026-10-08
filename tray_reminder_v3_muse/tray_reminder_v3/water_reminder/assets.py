# -*- coding: utf-8 -*-
"""
图片素材：托盘图标绘制、程序图标绘制、Tom 表情加载。

纯 PIL，不依赖 tkinter —— 托盘线程里也能调。
"""
import io
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageOps

from .config import TOM_STAGE_FILES
from .storage import log_error


def draw_tray_icon(percent, size=64):
    """托盘图标：外圈进度环 + 中心水滴"""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    pad, ring_w = 4, 7
    box = [pad, pad, size - pad - 1, size - pad - 1]

    # 背景圆环
    d.arc(box, 0, 360, fill=(205, 222, 240, 255), width=ring_w)
    # 进度弧（12 点方向起，顺时针）
    pct = max(0, min(100, percent))
    if pct > 0:
        end_angle = -90 + 360 * pct / 100.0
        d.arc(box, -90, end_angle, fill=(33, 150, 243, 255), width=ring_w)

    # 中心水滴
    cx, cy = size / 2.0, size * 0.56
    r = size * 0.155
    fill = (33, 150, 243, 255)
    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=fill)
    d.polygon([(cx, cy - r * 2.15), (cx - r * 1.02, cy - r * 0.12),
               (cx + r * 1.02, cy - r * 0.12)], fill=fill)
    # 高光（细长椭圆，贴着水滴左上）
    d.ellipse([cx - r * 0.55, cy - r * 0.52, cx - r * 0.16, cy + r * 0.16],
              fill=(255, 255, 255, 120))
    return img


def draw_app_icon(size=256):
    """程序图标（exe 用）：纯水滴，不带进度环，放大后更清晰"""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    s = size / 256.0

    def sc(v):
        return v * s

    # 背景圆角方块
    d.rounded_rectangle([0, 0, size - 1, size - 1], radius=sc(56),
                        fill=(33, 150, 243, 255))
    # 水滴
    cx, cy = size / 2.0, size * 0.60
    r = size * 0.20
    white = (255, 255, 255, 255)
    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=white)
    d.polygon([(cx, cy - r * 2.35), (cx - r * 1.05, cy - r * 0.10),
               (cx + r * 1.05, cy - r * 0.10)], fill=white)
    # 高光
    d.ellipse([cx - r * 0.62, cy - r * 0.50, cx - r * 0.02, cy + r * 0.22],
              fill=(190, 225, 255, 190))
    return img


def tom_asset_dir():
    """Tom 素材目录：打包后在 _MEIPASS/tom_assets，开发时在包目录下。"""
    if getattr(sys, "frozen", False):
        base = Path(getattr(sys, "_MEIPASS", "") or Path(sys.executable).parent)
        return base / "tom_assets"
    return Path(__file__).resolve().parent / "tom_assets"


_TOM_SRC_CACHE = {"loaded": False, "imgs": None}


def tom_source_images():
    """
    一次性加载 Tom 素材原图（RGBA），结果缓存。

    任何一张缺失/损坏都**整体放弃**返回 None —— 表情是锦上添花，
    绝不能因为它加载失败拖垮提醒主功能，调用方据此退回纯文字显示。
    """
    if _TOM_SRC_CACHE["loaded"]:
        return _TOM_SRC_CACHE["imgs"]
    imgs = None
    try:
        d = tom_asset_dir()
        cand = {}
        for key, fn in TOM_STAGE_FILES.items():
            img = Image.open(d / fn)
            img.load()
            cand[key] = img.convert("RGBA")
        imgs = cand
    except Exception as e:
        try:
            log_error(f"Tom 素材加载失败，回退纯文字显示: {e}")
        except Exception:
            pass
        imgs = None
    _TOM_SRC_CACHE["loaded"] = True
    _TOM_SRC_CACHE["imgs"] = imgs
    return imgs


def tom_gray(img):
    """暂停态：彩色转灰度，保留透明通道（纯 PIL 实现，不引额外依赖）。"""
    alpha = img.getchannel("A")
    g = ImageOps.grayscale(img).convert("RGB")
    g.putalpha(alpha)
    return g


def tom_photo_bytes(img, px):
    """缩放到 px x px 并输出 PNG 字节流（给 tk.PhotoImage 用）。"""
    im = img.resize((px, px), Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def avatar_pil(key):
    """按 key 取对应的 PIL 原图（含灰度版换算），取不到返回 None。"""
    srcs = tom_source_images()
    if not srcs or not key:
        return None
    if key.endswith("-gray"):
        base = srcs.get(key[:-5])
        return tom_gray(base) if base is not None else None
    return srcs.get(key)

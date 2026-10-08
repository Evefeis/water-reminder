# -*- coding: utf-8 -*-
"""Tom 表情素材抠图：把 AI 生成的白底/棋盘格底图转成真透明 PNG。
原理：浅色中性背景(白色/浅灰棋盘格)从图片边缘洪泛填充清除，
猫身上的白色区域被深色轮廓包围、不与边缘连通，因此保留。
"""
import os
import numpy as np
from PIL import Image, ImageFilter, ImageFont, ImageDraw, ImageOps

SRC_DIR = r"D:/workbuddy工作流/2026-09-28-10-38-57/water_reminder/tom_assets"
DST_DIR = os.path.join(SRC_DIR, "matted")

# 背景判定：足够亮且接近中性色（白 255 / 棋盘格浅灰 ~204）
MIN_LIGHT = 178   # min(R,G,B) 下限
MAX_SPREAD = 18   # max-min 上限（真背景白/灰接近 0；浅粉耳朵 ~35+ 被排除）


def flood_bg(img_rgb: Image.Image) -> np.ndarray:
    """返回 bool 掩码：True=与边缘连通的背景。numpy 逐轮膨胀实现洪泛。"""
    a = np.asarray(img_rgb, dtype=np.int16)
    minc = a.min(axis=2)
    maxc = a.max(axis=2)
    bgish = (minc >= MIN_LIGHT) & ((maxc - minc) <= MAX_SPREAD)

    h, w = bgish.shape
    filled = np.zeros_like(bgish)
    # 种子：四条边上所有 bg-ish 像素
    filled[0, :] = bgish[0, :]
    filled[-1, :] = bgish[-1, :]
    filled[:, 0] = bgish[:, 0]
    filled[:, -1] = bgish[:, -1]

    while True:
        grown = filled.copy()
        grown[1:, :] |= filled[:-1, :]
        grown[:-1, :] |= filled[1:, :]
        grown[:, 1:] |= filled[:, :-1]
        grown[:, :-1] |= filled[:, 1:]
        grown &= bgish
        if (grown == filled).all():
            break
        filled = grown
    return filled


def _flood_from(seed: np.ndarray, limit: np.ndarray) -> np.ndarray:
    """在 limit 掩码内从 seed 洪泛。"""
    filled = seed & limit
    while True:
        grown = filled.copy()
        grown[1:, :] |= filled[:-1, :]
        grown[:-1, :] |= filled[1:, :]
        grown[:, 1:] |= filled[:, :-1]
        grown[:, :-1] |= filled[:, 1:]
        grown &= limit
        if (grown == filled).all():
            return filled
        filled = grown


def _dilate(m: np.ndarray, n: int) -> np.ndarray:
    for _ in range(n):
        m = (m | np.roll(m, 1, 0) | np.roll(m, -1, 0)
             | np.roll(m, 1, 1) | np.roll(m, -1, 1))
    return m


def clean_enclosed_islands(img: Image.Image, bgish: np.ndarray,
                           filled: np.ndarray) -> np.ndarray:
    """清除封闭在轮廓内的背景空隙（棋盘格/白色透缝）。
    分类规则（按序）：
      1. 面积 > 8000 -> 保留（白嘴筒这类大块白色）
      2. 双色棋盘特征（同时含 ~204 灰格与 >=245 白格）-> 删除
      3. 环绕圈 4px 内 >=30% 深色(<95) -> 保留（眼球高光被黑瞳孔包围）
      4. 其余 -> 删除（普通背景透缝）
    返回需要额外置透明的像素掩码。
    """
    a = np.asarray(img, dtype=np.int16)
    minc = a.min(axis=2)
    maxc = a.max(axis=2)
    remaining = bgish & ~filled
    extra = np.zeros_like(remaining)
    maxc_f = maxc.astype(np.float64)

    while remaining.any():
        idx = int(np.argmax(remaining))
        y, x = divmod(idx, remaining.shape[1])
        seed = np.zeros_like(remaining)
        seed[y, x] = True
        comp = _flood_from(seed, remaining)
        remaining &= ~comp
        size = int(comp.sum())

        if size > 8000:
            continue  # 大块白色主体（嘴筒等）
        vals = minc[comp]
        frac_gray = float(((vals >= 192) & (vals < 240)).mean())
        frac_white = float((vals >= 243).mean())
        if frac_gray >= 0.03 and frac_white >= 0.03:
            extra |= comp  # 棋盘格
            continue
        ring = _dilate(comp.copy(), 4) & ~comp & ~filled
        if ring.any():
            dark_ratio = float((maxc_f[ring] < 95).mean())
            if dark_ratio >= 0.30:
                continue  # 黑瞳孔包围的高光
        extra |= comp  # 普通透缝
    return extra


def matte(name: str) -> Image.Image:
    src = os.path.join(SRC_DIR, name)
    img = Image.open(src).convert("RGB")
    bg = flood_bg(img)

    # 封闭岛屿清理：清除轮廓内未连通到边缘的背景透缝
    a = np.asarray(img, dtype=np.int16)
    minc = a.min(axis=2)
    maxc = a.max(axis=2)
    bgish = (minc >= MIN_LIGHT) & ((maxc - minc) <= MAX_SPREAD)
    extra = clean_enclosed_islands(img, bgish, bg)
    if extra.any():
        bg = bg | extra
        print(f"  {name}: 追加清除封闭透缝 {extra.sum()} px")

    # 前景边缘先向内侵蚀 1px（把光晕吃掉），再羽化
    bg_d = bg.copy()
    bg_d[1:, :] |= bg[:-1, :]
    bg_d[:-1, :] |= bg[1:, :]
    bg_d[:, 1:] |= bg[:, :-1]
    bg_d[:, :-1] |= bg[:, 1:]

    alpha = np.where(bg_d, 0, 255).astype(np.uint8)
    alpha_img = Image.fromarray(alpha, "L").filter(ImageFilter.GaussianBlur(1.1))

    out = img.convert("RGBA")
    out.putalpha(alpha_img)

    # 裁剪到内容包围盒（留 6px 边距）
    bbox = alpha_img.point(lambda v: 255 if v > 8 else 0).getbbox()
    if bbox:
        l, t, r, b = bbox
        l = max(0, l - 6); t = max(0, t - 6)
        r = min(out.width, r + 6); b = min(out.height, b + 6)
        out = out.crop((l, t, r, b))

    os.makedirs(DST_DIR, exist_ok=True)
    dst = os.path.join(DST_DIR, name)
    out.save(dst)
    removed = bg.mean() * 100
    print(f"{name}: {img.size} -> {out.size}  清除背景 {removed:.1f}%")
    return out


def gray_version(img: Image.Image) -> Image.Image:
    """暂停态：彩色转灰度，保留透明通道。"""
    a = np.asarray(img)
    lum = (0.299 * a[..., 0] + 0.587 * a[..., 1] + 0.114 * a[..., 2]).astype(np.uint8)
    g = np.stack([lum, lum, lum, a[..., 3]], axis=2)
    return Image.fromarray(g, "RGBA")


def paste_icon(canvas: Image.Image, icon: Image.Image, box, size):
    im = icon.resize((size, size), Image.LANCZOS)
    x, y = box
    canvas.alpha_composite(im, (x, y))
    return x, y, size


def main():
    names = ["stage1_thirsty.png", "stage2_want.png", "stage3_half.png",
             "stage4_bliss.png", "sleep.png"]
    matted = {n: matte(n) for n in names}

    # ---------- 生成预览总表 ----------
    W, H = 1240, 740
    BG = (27, 31, 39, 255)          # 深色底，模拟任务栏环境
    PANEL = (43, 49, 61, 255)
    TXT = (222, 226, 232, 255)
    SUB = (139, 148, 158, 255)
    ACCENT = (88, 166, 255, 255)

    sheet = Image.new("RGBA", (W, H), BG)
    d = ImageDraw.Draw(sheet)
    f_title = ImageFont.truetype("C:/Windows/Fonts/msyhbd.ttc", 26)
    f_lab = ImageFont.truetype("C:/Windows/Fonts/msyhbd.ttc", 20)
    f_sub = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 15)
    f_tiny = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 13)

    d.text((40, 22), "Tom 表情方案预览（基准：你提供的汤姆猫 SVG）", font=f_title, fill=TXT)

    stages = [
        ("stage1_thirsty.png", "① 口渴", "0% - 24%"),
        ("stage2_want.png",    "② 想喝了", "25% - 49%"),
        ("stage3_half.png",    "③ 过半了", "50% - 74%"),
        ("stage4_bliss.png",   "④ 喝美了", "75% - 100%"),
    ]
    x0, y0, S, GAP = 40, 80, 258, 24
    for i, (fn, lab, rng) in enumerate(stages):
        x = x0 + i * (S + GAP)
        d.rounded_rectangle([x - 6, y0 - 6, x + S + 6, y0 + S + 6], 14, fill=PANEL)
        paste_icon(sheet, matted[fn], (x, y0), S)
        d.text((x + S // 2, y0 + S + 16), lab, font=f_lab, fill=TXT, anchor="ma")
        d.text((x + S // 2, y0 + S + 44), rng, font=f_sub, fill=ACCENT, anchor="ma")

    # ---------- 第二行：午休 / 暂停灰化 / 任务栏实际大小 ----------
    y1 = 452
    S2 = 200
    # 午休
    d.rounded_rectangle([34, y1 - 6, 34 + S2 + 6, y1 + S2 + 6], 14, fill=PANEL)
    paste_icon(sheet, matted["sleep.png"], (40, y1), S2)
    d.text((40 + S2 // 2, y1 + S2 + 16), "午休 12:00-13:30", font=f_lab, fill=TXT, anchor="ma")
    d.text((40 + S2 // 2, y1 + S2 + 44), "Tom 睡觉 Zzz", font=f_sub, fill=SUB, anchor="ma")

    # 暂停灰化（以 stage2 为例）
    gx = 40 + S2 + 64
    gray = gray_version(matted["stage2_want.png"])
    d.rounded_rectangle([gx - 6, y1 - 6, gx + S2 + 6, y1 + S2 + 6], 14, fill=PANEL)
    paste_icon(sheet, gray, (gx, y1), S2)
    d.text((gx + S2 // 2, y1 + S2 + 16), "暂停时变灰", font=f_lab, fill=TXT, anchor="ma")
    d.text((gx + S2 // 2, y1 + S2 + 44), "任意阶段去色", font=f_sub, fill=SUB, anchor="ma")

    # 任务栏实际大小模拟（24px）
    tx = gx + S2 + 64
    d.text((tx, y1 - 2), "任务栏 24px 实际效果", font=f_lab, fill=TXT)
    bar_w, bar_h = 440, 52
    by = y1 + 36
    d.rounded_rectangle([tx, by, tx + bar_w, by + bar_h], 10, fill=(32, 32, 32, 255))
    icon24 = matted["stage3_half.png"].resize((24, 24), Image.LANCZOS)
    sheet.alpha_composite(icon24, (tx + 18, by + 14))
    d.text((tx + 52, by + 15), "Tom  1150/2000ml · 58%", font=f_sub, fill=(222, 226, 232, 255))

    # 24px 的 4 倍放大（检查小尺寸下是否清晰）
    zy = by + bar_h + 18
    d.text((tx, zy - 24), "同头像 4 倍放大检查清晰度", font=f_tiny, fill=SUB)
    big = matted["stage3_half.png"].resize((96, 96), Image.NEAREST)
    sheet.alpha_composite(big, (tx, zy))
    big2 = matted["stage4_bliss.png"].resize((96, 96), Image.NEAREST)
    sheet.alpha_composite(big2, (tx + 112, zy))
    big3 = matted["sleep.png"].resize((96, 96), Image.NEAREST)
    sheet.alpha_composite(big3, (tx + 224, zy))

    out_path = os.path.join(SRC_DIR, "_preview_sheet.png")
    sheet.convert("RGB").save(out_path)
    print("预览总表:", out_path)


if __name__ == "__main__":
    main()

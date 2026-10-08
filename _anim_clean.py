# -*- coding: utf-8 -*-
"""
倒水动画帧清洗管线：AI 白底 PNG -> 纯透明、对齐、可打包的素材。

为什么需要它（都是实测踩出来的）：
  1) AI 出图是**白底**，而 Tom 的口鼻/下巴**也是白的**。
     如果按"白色就透明"全局替换，脸会被**抠穿一个大洞**。
     解法：**flood-fill 四角灌入**，只删「连通到图像边缘」的接近白；
     脸内部的白被黑描边包围、与边缘不连通，因此自动保留。
  2) AI 出图右下角常带 `AI生成` 水印，要裁掉（裁掉后画面仍完整）。
  3) AI 白底不是纯 255，边缘有轻微灰噪 —— 收一道 alpha 羽化 +
     边缘去污（decontaminate），否则贴到键色深底上会有一圈灰边。
  4) 各帧的**下巴/口鼻垂直位置**会有几个像素的漂移，直接连播
     会让 Tom 上下跳。所以统一按「不透明内容的外接框」对齐。

零鼠标：本脚本纯离线跑图，不碰任何窗口/鼠标。
"""

import os
from collections import deque

from PIL import Image, ImageFilter

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.join(HERE, "_anim_frames")
OUT_DIR = os.path.join(HERE, "tom_assets", "pkg")

# 帧顺序 -> 源文件（帧号 -> 画面）
#   1 低头看杯子 / 2 举杯到嘴边 / 3 仰头倒水 / 4 仰头咕咚 / 5 喝完满足
FRAME_SOURCES = {
    1: "Same_cartoon_cat_character_as__2026-09-30T07-15-16.png",
    2: "Same_cartoon_cat__same_art_sty_2026-09-30T07-18-40.png",
    3: "Same_cartoon_cat__same_art_sty_2026-09-30T07-15-40.png",
    4: "Same_cartoon_cat__same_art_sty_2026-09-30T07-19-00.png",
    5: "Same_cartoon_cat_character__sa_2026-09-30T07-15-57.png",
}

OUT_SIZE = 512          # 统一输出边长（>=256 足够 150% DPI 下 96px 逻辑显示）
KEY_TOL = 30            # "接近白"的容差（0-255）
WATERMARK_CROP_RATIO = 0.06   # 右下角裁掉的比例（去 "AI生成" 水印）


def near_white(c, tol=KEY_TOL):
    return c[0] > 255 - tol and c[1] > 255 - tol and c[2] > 255 - tol


def key_out_background(im, tol=KEY_TOL):
    """
    白底转透明：**四角 flood-fill**，只删连通到边缘的白。

    返回 (RGBA 图, 被移除的像素数)。脸内部的白会被保留。
    """
    im = im.convert("RGB")
    W, H = im.size
    px = im.load()

    seen = bytearray(W * H)
    q = deque()
    for sx, sy in ((0, 0), (W - 1, 0), (0, H - 1), (W - 1, H - 1)):
        if not seen[sy * W + sx] and near_white(px[sx, sy], tol):
            seen[sy * W + sx] = 1
            q.append((sx, sy))

    removed = 0
    while q:
        x, y = q.popleft()
        removed += 1
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nx, ny = x + dx, y + dy
            if 0 <= nx < W and 0 <= ny < H and not seen[ny * W + nx]:
                if near_white(px[nx, ny], tol):
                    seen[ny * W + nx] = 1
                    q.append((nx, ny))

    out = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    op = out.load()
    for y in range(H):
        base = y * W
        for x in range(W):
            if not seen[base + x]:
                r, g, b = px[x, y]
                op[x, y] = (r, g, b, 255)
    return out, removed


def alpha_clean(im, feather=1.0, trust=200, radius=2):
    """
    alpha 羽化抗锯齿 + 边缘去污（去污用**膨胀可信色**，不做逐像素邻域搜索）。

    ⚠️ 性能坑（实测踩过）：逐边缘像素 × 全部可信像素的两两比较是
    O(边缘像素 × 可信像素)，1024² 下要跑十几分钟。正确做法是先把
    「可信色」（alpha>=trust）做成一张图，再**反复模糊+回填**成
    邻域扩散色，最后只把边缘像素替换成扩散色 —— 全程都是
    PIL 的 C 实现，毫秒级。

    顺序很重要：**先模糊 alpha、后回填颜色** —— 反过来模糊会把脏色摊开。
    """
    w, h = im.size
    r, g, b, a = im.split()
    a = a.filter(ImageFilter.GaussianBlur(feather))

    ap = a.load()

    # 1) 可信区 mask（alpha 足够高 = 一定是主体内部颜色）
    #    把非可信像素的 RGBA 清成透明，模糊后即为"邻域可信色的扩散"
    solid = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    sp = solid.load()
    rp, gp, bp = r.load(), g.load(), b.load()
    for y in range(h):
        for x in range(w):
            if ap[x, y] >= trust:
                sp[x, y] = (rp[x, y], gp[x, y], bp[x, y], 255)

    # 2) 多轮模糊 -> 把可信色向边缘"渗"出去（半径 radius 左右足够）
    spread = solid
    for _ in range(max(1, radius)):
        spread = spread.filter(ImageFilter.GaussianBlur(radius))
    # 再用原可信区"盖"回去，保证主体内部颜色**绝对不被改动**
    spread.alpha_composite(solid)
    spr, spg, spb, _ = spread.split()

    # 3) 只在"边缘像素"（0 < alpha < trust）上，用扩散色替换原色
    out_r, out_g, out_b = r.copy(), g.copy(), b.copy()
    orp, ogp, obp = out_r.load(), out_g.load(), out_b.load()
    srp, sgp, sbp = spr.load(), spg.load(), spb.load()
    for y in range(h):
        for x in range(w):
            av = ap[x, y]
            if 0 < av < trust:
                s_alpha = spread.getpixel((x, y))[3]
                if s_alpha > 0:
                    orp[x, y] = srp[x, y]
                    ogp[x, y] = sgp[x, y]
                    obp[x, y] = sbp[x, y]

    return Image.merge("RGBA", (out_r, out_g, out_b, a))


def crop_watermark(im, ratio=WATERMARK_CROP_RATIO):
    """裁掉右下角水印（AI 生成带出来的 `AI生成` 字样）。"""
    w, h = im.size
    dx = int(w * ratio)
    dy = int(h * ratio)
    box = (0, 0, w - dx, h - dy)
    cropped = im.crop(box)
    # 裁完补回原尺寸（右上角对齐，保证头顶位置不变）
    canvas = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    canvas.paste(cropped, (0, 0))
    return canvas


def align_and_scale(im, size=OUT_SIZE, anchor="bottom"):
    """
    按不透明内容的外接框对齐后缩放到 size×size。

    anchor="bottom"：让各帧的**底边**对齐（头+肩的底切边一致），
    这样连播时 Tom 不会上下跳。
    """
    bbox = im.split()[3].getbbox()
    if bbox is None:
        return Image.new("RGBA", (size, size), (0, 0, 0, 0))
    content = im.crop(bbox)
    cw, ch = content.size

    scale = size / max(cw, ch)
    nw, nh = max(1, int(cw * scale)), max(1, int(ch * scale))
    content = content.resize((nw, nh), Image.LANCZOS)

    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    ox = (size - nw) // 2
    oy = size - nh if anchor == "bottom" else (size - nh) // 2
    canvas.paste(content, (ox, oy))
    return canvas


def stats(im):
    """抠穿检查用：返回 (不透明像素数, 内部保留的白像素数)。"""
    a = im.split()[3]
    px = im.convert("RGBA").load()
    w, h = im.size
    opaque = 0
    kept_white = 0
    ap = a.load()
    for y in range(h):
        for x in range(w):
            if ap[x, y] > 128:
                opaque += 1
                r, g, b, _ = px[x, y]
                if r > 235 and g > 235 and b > 235:
                    kept_white += 1
    return opaque, kept_white


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    print(f"源目录: {SRC_DIR}")
    print(f"输出目录: {OUT_DIR}\n")
    print(f"{'帧':>3} | {'移除白底%':>9} | {'不透明px':>9} | {'保留白px':>9} | 判定")
    print("-" * 62)

    all_ok = True
    for idx in sorted(FRAME_SOURCES):
        src = os.path.join(SRC_DIR, FRAME_SOURCES[idx])
        if not os.path.exists(src):
            print(f"{idx:>3} | 缺失: {FRAME_SOURCES[idx]}")
            all_ok = False
            continue

        im = Image.open(src)
        total = im.size[0] * im.size[1]
        keyed, removed = key_out_background(im)
        keyed = crop_watermark(keyed)
        keyed = alpha_clean(keyed)
        final = align_and_scale(keyed)

        opaque, kept_white = stats(final)
        # 判定：① 确实抠掉了大片背景  ② 白色没有归零（脸没被抠穿）
        ok = (removed / total > 0.25) and kept_white > 200
        if not ok:
            all_ok = False
        verdict = "OK" if ok else "!! 需检查"
        print(f"{idx:>3} | {removed/total:>8.1%} | {opaque:>9} | "
              f"{kept_white:>9} | {verdict}")

        out = os.path.join(OUT_DIR, f"drink_{idx}.png")
        final.save(out)

        # 键色深底上渲染一张，供目视查灰边
        bg = Image.new("RGBA", final.size, (1, 2, 3, 255))
        bg.alpha_composite(final)
        bg.convert("RGB").save(os.path.join(HERE, f"_check_drink_{idx}_dark.png"))

    print("-" * 62)
    print("RESULT:", "PASS" if all_ok else "FAIL")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

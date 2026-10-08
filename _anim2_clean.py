# -*- coding: utf-8 -*-
"""
「悬浮窗原地喝水动画」8 帧清洗 + 对齐管线（v2）。

与旧 `_anim_clean.py`（5 帧倒水动画）的关键区别：

★ 旧版按「内容外接框」等比缩放到统一高度 —— 这对**同一构图**的帧有效，
  但这套 8 帧里有的帧**带杯子（内容横向更宽/更矮）**、有的**不带**。
  若仍按内容框缩放，带杯的帧会被压小、Tom 的头跟着变小 → 连播时头会
  "忽大忽小"。**这正是上一轮 5 帧动画的坑，这里必须避开。**

★ 正解：**用「粉色内耳」当头部地标**来对齐与缩放。
  这套帧都是**正面/微侧**的 bust，两只内耳都露着、位置稳定，
  所以粉耳 bbox 的**宽度**能可靠地代表"头的尺度"，
  粉耳的**中心**能可靠地代表"头的位置"。
  于是：
    1. 统一缩放到「粉耳宽 = 目标值」→ 头的尺度恒定，头不会忽大忽小；
    2. 把粉耳中心对齐到画布的统一锚点 → 头不跳；
    3. 底边对齐会让"举杯"帧把杯子顶出画面，所以**不用内容底边**，
       改为**头锚点对齐**（头钉住，杯子和动作自然在下方展开）。

  验证方式：跑完打印每帧粉耳 bbox，确认缩放到目标宽后粉耳宽一致、
  中心一致。再用叠加图目视。

流程：白底转透明（flood-fill 防抠穿脸）→ 去水印 → 羽化去污
      → 按粉耳地标归一化 → 输出 512²。

零鼠标：纯离线跑图。
"""

import os
from collections import deque

from PIL import Image, ImageFilter

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.join(HERE, "_anim2_sorted")
OUT_DIR = os.path.join(HERE, "tom_assets", "pkg2")

# 输入帧 -> 输出文件名序号（按语义顺序）
FRAMES = [
    ("f00_idle",      1),
    ("f01_look_down", 2),
    ("f02_lift",      3),
    ("f03_raise",     4),
    ("f04_sip",       5),
    ("f05_gulp",      6),
    ("f06_putdown",   7),
    ("f07_bliss",     8),
]

OUT_SIZE = 512
KEY_TOL = 30
WATERMARK_CROP_RATIO = 0.06

# 粉耳目标宽度（占输出画布的 0.64，和原悬浮窗素材的观感一致）
# 原悬浮窗素材 256² 下粉耳宽约 165 → 0.64。这里取 0.64*512 ≈ 328。
TARGET_EAR_W = int(0.64 * OUT_SIZE)
# 粉耳中心在画布上的锚点（水平居中，垂直 0.42 —— 给下方杯子和肩膀留位）
ANCHOR_CX = OUT_SIZE // 2
ANCHOR_CY = int(OUT_SIZE * 0.42)


def near_white(c, tol=KEY_TOL):
    return c[0] > 255 - tol and c[1] > 255 - tol and c[2] > 255 - tol


def key_out_background(im, tol=KEY_TOL):
    """
    四角 flood-fill 去白底：只删「连通到图像边缘」的接近白。
    脸内部的白（口鼻）被黑描边包围、与边缘不连通，自动保留 —— 防抠穿。
    """
    im = im.convert("RGBA")
    w, h = im.size
    px = im.load()

    seen = bytearray(w * h)
    dq = deque()

    def push(x, y):
        i = y * w + x
        if not seen[i] and near_white(px[x, y], tol):
            seen[i] = 1
            dq.append((x, y))

    for x in range(w):
        push(x, 0)
        push(x, h - 1)
    for y in range(h):
        push(0, y)
        push(w - 1, y)

    removed = 0
    while dq:
        x, y = dq.popleft()
        px[x, y] = (0, 0, 0, 0)
        removed += 1
        for nx, ny in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
            if 0 <= nx < w and 0 <= ny < h:
                i = ny * w + nx
                if not seen[i] and near_white(px[nx, ny], tol):
                    seen[i] = 1
                    dq.append((nx, ny))
    return im, removed


def crop_watermark(im, ratio=WATERMARK_CROP_RATIO):
    """裁掉右下角 AI 水印（裁掉后画面仍完整，因为主体偏左上）。"""
    w, h = im.size
    cw, ch = int(w * ratio), int(h * ratio)
    out = im.copy()
    out.paste((0, 0, 0, 0), (w - cw, h - ch, w, h))
    return out


def alpha_clean(im, feather=1.0, trust=200, radius=2):
    """
    alpha 羽化 + 边缘去污。
    先模糊 alpha 抗锯齿，再把半透明像素的 RGB 换成邻近"可信"像素的颜色，
    否则半透明边缘带着白底垃圾色，贴到键色上会渗出白边/灰边。
    """
    im = im.convert("RGBA")
    a = im.getchannel("A")
    a2 = a.filter(ImageFilter.GaussianBlur(feather)) if feather > 0 else a

    rgb = im.convert("RGB")
    # 可信色图：只有 alpha 高的像素参与，反复模糊把颜色渗到边缘
    trust_mask = a.point(lambda v: 255 if v >= trust else 0)
    known = rgb.copy()
    for _ in range(radius):
        blurred = known.filter(ImageFilter.GaussianBlur(1.2))
        known = Image.composite(blurred, known, trust_mask)
        trust_mask = trust_mask.filter(ImageFilter.GaussianBlur(0.8))

    result = known.convert("RGBA")
    result.putalpha(a2)
    return result


def ear_bbox(im):
    """粉色内耳 bbox（Tom 头部地标）。返回 (l,t,r,b) 或 None。"""
    px = im.convert("RGBA").load()
    w, h = im.size
    xs, ys = [], []
    for y in range(0, h, 2):
        for x in range(0, w, 2):
            r, g, b, a = px[x, y]
            if a > 128 and r > 225 and 150 < g < 218 and 175 < b < 228:
                xs.append(x)
                ys.append(y)
    if not xs:
        return None
    return min(xs), min(ys), max(xs), max(ys)


def normalize_by_head(im, size=OUT_SIZE):
    """
    按粉耳地标归一化：粉耳宽 -> TARGET_EAR_W，粉耳中心 -> (ANCHOR_CX, ANCHOR_CY)。

    ★ 为什么不用内容 bbox：带杯子/水花的帧内容更宽更矮，按内容缩放会让
      头的尺度在各帧间漂移（上一轮 5 帧动画的坑）。
    """
    bb = ear_bbox(im)
    if bb is None:
        # 兜底：按内容 bbox 居中放
        cbb = im.split()[3].getbbox()
        if cbb is None:
            return Image.new("RGBA", (size, size), (0, 0, 0, 0)), None
        content = im.crop(cbb)
        k = size / max(content.size)
        nw, nh = max(1, int(content.width * k)), max(1, int(content.height * k))
        content = content.resize((nw, nh), Image.LANCZOS)
        canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        canvas.alpha_composite(content, ((size - nw) // 2, (size - nh) // 2))
        return canvas, None

    l, t, r, b = bb
    ear_w = max(1, r - l)
    k = TARGET_EAR_W / float(ear_w)
    nw, nh = max(1, int(im.width * k)), max(1, int(im.height * k))
    scaled = im.resize((nw, nh), Image.LANCZOS)

    # 缩放后粉耳中心的实际位置
    ecx = ((l + r) / 2.0) * k
    ecy = ((t + b) / 2.0) * k
    ox = int(round(ANCHOR_CX - ecx))
    oy = int(round(ANCHOR_CY - ecy))

    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    canvas.alpha_composite(scaled, (ox, oy))
    return canvas, (nw, nh, ox, oy)


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    print(f"源: {SRC_DIR}")
    print(f"出: {OUT_DIR}")
    print(f"粉耳目标宽 = {TARGET_EAR_W}px  锚点 = ({ANCHOR_CX}, {ANCHOR_CY})\n")
    print(f"{'帧':>3} | {'去白%':>7} | {'缩放后尺寸':>13} | 粉耳(输出后)")
    print("-" * 66)

    all_ok = True
    for name, idx in FRAMES:
        src = os.path.join(SRC_DIR, name + ".png")
        if not os.path.exists(src):
            print(f"{idx:>3} | 缺失 {name}.png")
            all_ok = False
            continue

        im = Image.open(src)
        total = im.size[0] * im.size[1]
        keyed, removed = key_out_background(im)
        keyed = crop_watermark(keyed)
        keyed = alpha_clean(keyed)
        final, info = normalize_by_head(keyed)

        bb = ear_bbox(final)
        if bb:
            ew = bb[2] - bb[0]
            ecx = (bb[0] + bb[2]) / 2
            ecy = (bb[1] + bb[3]) / 2
            ear_s = f"宽{ew} 中心({ecx:.0f},{ecy:.0f})"
        else:
            ear_s = "未找到粉耳 !!"
            all_ok = False

        ok = removed / total > 0.2 and bb is not None
        if not ok:
            all_ok = False

        info_s = f"{info[0]}x{info[1]}" if info else "兜底"
        print(f"{idx:>3} | {removed/total:>6.1%} | {info_s:>13} | {ear_s}"
              + ("" if ok else "   !! 检查"))

        final.save(os.path.join(OUT_DIR, f"drink_{idx}.png"))
        # 键色深底预览，查灰边
        bg = Image.new("RGBA", final.size, (1, 2, 3, 255))
        bg.alpha_composite(final)
        bg.convert("RGB").resize((256, 256)).save(
            os.path.join(HERE, f"_chk2_drink_{idx}_dark.png"))

    print("-" * 66)
    print("RESULT:", "PASS" if all_ok else "FAIL")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

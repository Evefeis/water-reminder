# -*- coding: utf-8 -*-
"""
毛边验证：模拟「缩放 + Tk 键色抠图」后的真实显示像素，量化黑边。

这是最贴近真实渲染的检验：
  1. 取素材，按显示尺寸缩放（LANCZOS，和程序里一致）
  2. 模拟 Tk 的 -transparentcolor 抠图：把 RGBA 合成到键色背景上，
     再按「颜色 ≈ 键色 -> 判为透明」的规则还原成"屏幕上看到的样子"
  3. 统计边缘那圈像素里有多少发黑/发脏

对比 pkg（处理后）与 pkg_backup_20260930（原图），数字说话。
"""
import sys
from pathlib import Path

from PIL import Image

HERE = Path(__file__).parent
KEY = (1, 2, 3)          # TRANSPARENT_KEY = "#010203"
DISPLAY_PX = 64


def render_like_tk(path, px=DISPLAY_PX):
    """
    按程序的真实渲染链路得到「屏幕上会看到的像素」。

    链路：RGBA 素材 -> LANCZOS 缩到 px -> 合成到键色底 -> 抠掉键色。
    最后一步用「与键色差 < 12 判透明」近似 Tk 的行为。
    """
    im = Image.open(path).convert("RGBA").resize((px, px), Image.LANCZOS)
    bg = Image.new("RGB", (px, px), KEY)
    bg.paste(im, (0, 0), im)         # 按 alpha 合成到键色底
    out = bg.load()
    src = im.load()
    seen = [[True] * px for _ in range(px)]
    for y in range(px):
        for x in range(px):
            r, g, b = out[x, y]
            # 和键色几乎一样 -> Tk 把它抠成透明（屏幕上什么都没有）
            if abs(r - KEY[0]) < 12 and abs(g - KEY[1]) < 12 \
                    and abs(b - KEY[2]) < 12:
                seen[y][x] = False
    return src, seen, im


def edge_stats(path):
    """
    统计「视觉边界」上的像素。

    边界 = 屏幕上看得见(seen) 且 四邻里有一个看不见 的像素。
    对这些像素看它亮不亮：正常情况下边缘应该接近毛色(灰)，
    若出现明显偏暗(<50)就是黑毛边。
    """
    src, seen, im = render_like_tk(path)
    px = DISPLAY_PX
    edge = dark = bright = 0
    for y in range(px):
        for x in range(px):
            if not seen[y][x]:
                continue
            nb_hidden = False
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                nx, ny = x + dx, y + dy
                if not (0 <= nx < px and 0 <= ny < px) or not seen[ny][nx]:
                    nb_hidden = True
                    break
            if not nb_hidden:
                continue
            edge += 1
            r, g, b, a = src[x, y]
            lum = (r + g + b) // 3
            if lum < 50:
                dark += 1
            elif lum > 235:
                bright += 1
    return edge, dark, bright


def main():
    names = ["stage1_thirsty", "stage2_want", "stage3_half",
             "stage4_bliss", "sleep"]
    print(f"=== 毛边验证（显示尺寸 {DISPLAY_PX}px，模拟键色抠图）===")
    print(f"{'素材':18s} {'原图: 边缘/偏暗/偏亮':>26s}   {'处理后: 边缘/偏暗/偏亮':>26s}")
    tot = [0, 0, 0, 0]
    for n in names:
        old = HERE / "tom_assets" / "pkg_backup_20260930" / f"{n}.png"
        new = HERE / "tom_assets" / "pkg" / f"{n}.png"
        e1, d1, b1 = edge_stats(old)
        e2, d2, b2 = edge_stats(new)
        print(f"{n:18s} {e1:8d}/{d1:5d}/{b1:5d}"
              f"   {e2:18d}/{d2:5d}/{b2:5d}")
        tot[0] += d1
        tot[1] += d2
        tot[2] += b1
        tot[3] += b2
    print(f"\n合计：偏暗(黑边) {tot[0]} -> {tot[1]}"
          f"    偏亮(白边) {tot[2]} -> {tot[3]}")
    if tot[0]:
        print(f"黑边减少 {100 * (tot[0] - tot[1]) / tot[0]:.0f}%")
    return 0


if __name__ == "__main__":
    sys.exit(main())

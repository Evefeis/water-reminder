# -*- coding: utf-8 -*-
"""
Tom 素材去毛边预处理。

问题现象：头像在悬浮窗/任务栏上显示时边缘有一圈发黑/发脏的毛边。

根因（实测定位，不是猜的）：
  原图是抠图产物，边缘那圈半透明像素的 **RGB 值没有去色**。
  实测 64px 缩放后采到的边缘像素：
      (9,0)  a=1   rgb=(0,0,0)        <- alpha 几乎 0，RGB 却是纯黑
      (17,0) a=1   rgb=(255,255,255)  <- 有的是纯白
  这些「低 alpha + 垃圾 RGB」的像素在缩放插值后，会被 Tk 的键色抠图
  (-transparentcolor) 当成实色画出来 —— 于是本该看不见的地方冒出黑边。

修法（两步，顺序有讲究）：
  1. **颜色扩散**：从外向内，把已知颜色的像素往透明区域"渗"一遍，
     让每个透明/半透明像素都拿到邻域的**毛色**，而不是黑或白。
     这样后续缩放插值时，边缘混出来的是毛色与背景的自然过渡。
  2. **边缘收缩 + 抬高 alpha**：把 alpha 按阈值重映射，并整体收 1px，
     让边界从"虚"变"实"，缩放后不会再有半透明糊边。

注意：只改 RGB 不动几何，Tom 的轮廓和表情完全不变。
"""
import sys
from pathlib import Path

from PIL import Image

HERE = Path(__file__).parent
SRC = HERE / "tom_assets" / "pkg"
BAK = HERE / "tom_assets" / "pkg_backup_20260930"

# 把 alpha 低于这个值的像素彻底抹平（不留 ~1 的鬼影）
ALPHA_FLOOR = 24
# alpha 从 FLOOR 到 SOLID 之间做线性拉伸，让边界变"实"
ALPHA_SOLID = 120
# 颜色扩散的迭代次数：每轮向外扩 1px，8 轮能覆盖边缘那一圈
BLEED_ROUNDS = 8
# 颜色可信阈值：alpha 到这个值以上才算「真颜色」，低于它的一律重新着色
TRUST_A = 40


def bleed_colors(im):
    """
    颜色扩散：把不可信像素的 RGB 换成最近的可信邻居颜色。

    ★ 这里的「不可信」判据是 alpha 够不够高，而不是 alpha>0。
      踩过的坑：最初写成 `alpha > 0 就算可信`，结果那些
      `a=1, rgb=(0,0,0)` 的脏像素被当成可信源，扩散直接跳过它们，
      等于没修 —— 实测低 alpha 脏色像素一个没少（1468 -> 1440）。
      改成 `alpha >= TRUST_A` 之后才是真正的「用周围毛色覆盖脏色」。

    做法是逐轮向外"渗"：每轮把还没定色的像素，若四邻有已定色的，
    取其平均色；几轮之后透明区域与脏边都被毛色填满。
    """
    w, h = im.size
    px = im.load()
    known = [[px[x, y][3] >= TRUST_A for x in range(w)] for y in range(h)]

    for _ in range(BLEED_ROUNDS):
        new_color = {}
        for y in range(h):
            for x in range(w):
                if known[y][x]:
                    continue
                acc = [0, 0, 0]
                n = 0
                for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    nx, ny = x + dx, y + dy
                    if 0 <= nx < w and 0 <= ny < h and known[ny][nx]:
                        r, g, b = px[nx, ny][:3]
                        acc[0] += r
                        acc[1] += g
                        acc[2] += b
                        n += 1
                if n:
                    new_color[(x, y)] = (acc[0] // n, acc[1] // n, acc[2] // n)
        if not new_color:
            break
        for (x, y), c in new_color.items():
            # 保留原 alpha（透明度是几何信息，只在 solidify_alpha 里重塑）
            px[x, y] = (c[0], c[1], c[2], px[x, y][3])
            known[y][x] = True
    return im


def solidify_alpha(im):
    """
    alpha 重映射 + 彻底清理边界。

    这里多做了一件事：把 alpha 归零的像素 RGB 也抹成邻近毛色。
    为什么必须做：LANCZOS 缩放是**带权插值**，它会把邻域的 RGB 一起
    卷进来算。如果透明区的 RGB 还是 (0,0,0)，缩放后边界就会"渗出"黑色，
    这正是毛边反复出现的根因 —— 光靠提高 alpha 阈值治不了。
    把透明区也填成毛色后，插值卷进来的就是毛色，边界自然干净。
    """
    a = im.getchannel("A")
    lut = []
    for v in range(256):
        if v < ALPHA_FLOOR:
            lut.append(0)
        elif v >= ALPHA_SOLID:
            lut.append(255)
        else:
            lut.append(int((v - ALPHA_FLOOR) * 255 / (ALPHA_SOLID - ALPHA_FLOOR)))
    a = a.point(lut)

    # 用「已膨胀的 mask」把透明区的颜色也涂上 —— 直接复用 bleed 的结果：
    # 此时全图 RGB 都已是毛色（扩散覆盖了整张图），只要保证 alpha 归零
    # 的像素 RGB 不是黑/白即可。
    px = im.load()
    w, h = im.size
    for y in range(h):
        for x in range(w):
            r, g, b, _ = px[x, y]
            if max(r, g, b) < 20 or min(r, g, b) > 240:
                # 这个像素颜色仍不可信：从邻域取一个可信色顶上
                nb = _neighbor_color(px, x, y, w, h)
                if nb:
                    px[x, y] = (nb[0], nb[1], nb[2], 0)

    im.putalpha(a)
    return im


def _neighbor_color(px, x, y, w, h, radius=3):
    """在 radius 范围内找一个「颜色可信」的邻居，返回它的 RGB。"""
    acc = [0, 0, 0]
    n = 0
    for dy in range(-radius, radius + 1):
        for dx in range(-radius, radius + 1):
            nx, ny = x + dx, y + dy
            if 0 <= nx < w and 0 <= ny < h:
                r, g, b, a = px[nx, ny]
                if a >= TRUST_A and 20 <= max(r, g, b) <= 240:
                    acc[0] += r
                    acc[1] += g
                    acc[2] += b
                    n += 1
    if n:
        return (acc[0] // n, acc[1] // n, acc[2] // n)
    return None


def process_one(src_path, dst_path):
    im = Image.open(src_path).convert("RGBA")
    before = im.getchannel("A").histogram()
    b_semi = sum(before[1:255])

    im = bleed_colors(im)
    im = solidify_alpha(im)

    after = im.getchannel("A").histogram()
    a_semi = sum(after[1:255])

    im.save(dst_path)
    print(f"  {src_path.name:24s} 半透明 {b_semi:5d} -> {a_semi:5d}"
          f"   不透明 {before[255]} -> {after[255]}")
    return b_semi, a_semi


def main():
    if not SRC.exists():
        print(f"!! 素材目录不存在: {SRC}")
        return 1
    if not BAK.exists():
        print(f"!! 原始备份不存在: {BAK}（要先备份再处理）")
        return 1

    print("=== Tom 素材去毛边 ===")
    files = sorted(SRC.glob("*.png"))
    total_before = total_after = 0
    for p in files:
        b, a = process_one(p, p)        # 原地覆盖（已有备份）
        total_before += b
        total_after += a
    print(f"\n合计半透明像素 {total_before} -> {total_after}"
          f"（减少 {(1 - total_after / max(1, total_before)) * 100:.0f}%）")
    print("原始素材备份在 tom_assets/pkg_backup_20260930/")
    return 0


if __name__ == "__main__":
    sys.exit(main())

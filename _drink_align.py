# -*- coding: utf-8 -*-
"""
把「一饮而尽」5 帧重新归一化对齐。

问题：AI 逐帧生成时，每帧 Tom 在 512x512 画布里的**大小和位置都不一样**
（实测内容高 507/449/432/432/509，头顶 2/58/66/76/0），直接按中心贴图
连播时会看到 Tom 明显上下跳、缩放大跳。

★ 实测结论（试过自动对齐，失败）：
  - 粉耳地标：帧3/4 头是侧脸，只露出一只耳 -> 面积 4076 vs 1885，不可用
  - 黄绿眼睛：帧2/3/4 是闭眼喝水 -> **根本找不到眼睛**，不可用
  - 内容 bbox 高：帧2/3/4 带飞溅水花、横向满幅 -> 按高缩放会横向溢出
  逐帧独立生成的画作，确实无法用一个特征统一对齐。

★ 采用方案（可复现、可验证）：
  1. 每帧把内容等比缩放到**统一的内容高 TARGET_H**（Tom 整体身量恒定，
     头不会忽大忽小）；
  2. 缩放后若宽度超过画布（宽帧的水花），按宽度再压一次（保底不裁切）；
  3. 统一 **底边对齐**（肩/身不跳）+ 水平居中。
  这样连播时是"身体钉住、只有头/杯/水花在动"，观感自然。

用法：
    python _drink_align.py            # 原地覆写 tom_assets/pkg/drink_1..5.png
    python _drink_align.py --dry      # 只打印将要做的变换，不写文件
"""
import sys
from pathlib import Path
from PIL import Image

PKG = Path(__file__).resolve().parent / "tom_assets" / "pkg"
SIZE = 512
TARGET_H = 470       # 统一内容高（留 ~8% 余量，避免贴边）
PAD_SIDE = 2         # 左右至少留白
PAD_BOTTOM = 2       # 底边留白
DRY = "--dry" in sys.argv


def content_bbox(im):
    """不透明内容的 (l,t,r,b)，取 alpha>16 更稳（避开羽化残渣）。"""
    a = im.split()[3].point(lambda v: 255 if v > 16 else 0)
    return a.getbbox()


def main():
    frames = {}
    for i in range(1, 6):
        p = PKG / f"drink_{i}.png"
        if not p.exists():
            print(f"  跳过：{p.name} 不存在")
            continue
        frames[i] = Image.open(p).convert("RGBA")

    avail_w = SIZE - PAD_SIDE * 2
    avail_h = SIZE - PAD_BOTTOM

    for i, im in sorted(frames.items()):
        bb = content_bbox(im)
        if bb is None:
            print(f"  drink_{i}: 空图，跳过")
            continue
        cw, ch = bb[2] - bb[0], bb[3] - bb[1]

        # 1) 先按内容高归一到 TARGET_H
        k = TARGET_H / float(ch)
        # 2) 若横向溢出，再压回可用宽（保底不裁切）
        if cw * k > avail_w:
            k = avail_w / float(cw)
            note = " (受宽度限制)"
        else:
            note = ""
        # 3) 纵向也不能超过可用高
        if ch * k > avail_h:
            k = avail_h / float(ch)
            note += " (受高度限制)"

        nw, nh = max(1, int(round(cw * k))), max(1, int(round(ch * k)))
        print(f"  drink_{i}: bbox={bb} {cw}x{ch} -> x{k:.3f} => {nw}x{nh}{note}")

        if DRY:
            continue

        content = im.crop(bb).resize((nw, nh), Image.LANCZOS)
        canvas = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
        ox = (SIZE - nw) // 2
        oy = SIZE - nh - PAD_BOTTOM
        canvas.alpha_composite(content, (ox, oy))
        canvas.save(PKG / f"drink_{i}.png")
        print(f"          已写 drink_{i}.png  (贴到 {ox},{oy})")


if __name__ == "__main__":
    main()

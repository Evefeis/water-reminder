# -*- coding: utf-8 -*-
"""
放大观察：把 exe/源码渲染出的悬浮窗 PNG，按给定区域放大并导出，
方便肉眼看"黑边"到底长什么样、有几像素、在哪个方向。
用法: python _zoom_check.py <png> [x0 y0 x1 y1] [scale]
"""
import sys
from PIL import Image

src = sys.argv[1]
im = Image.open(src).convert("RGB")

if len(sys.argv) >= 6:
    x0, y0, x1, y1 = (int(v) for v in sys.argv[2:6])
else:
    # 默认取中间 Tom 区域
    w, h = im.size
    x0, y0, x1, y1 = w // 4, h // 3, w * 3 // 4, h * 5 // 6

box = im.crop((x0, y0, x1, y1))
scale = int(sys.argv[6]) if len(sys.argv) >= 7 else 8
box = box.resize((box.width * scale, box.height * scale), Image.NEAREST)
out = src.rsplit(".", 1)[0] + f"_zoom{scale}.png"
box.save(out)
print(f"crop=({x0},{y0},{x1},{y1}) scale={scale} -> {out}  size={box.size}")

# 顺便统计原图里的"黑边"像素：Tom 边界上的暗像素
px = im.load()
w, h = im.size
dark = 0
near = 0
for y in range(h):
    for x in range(w):
        r, g, b = px[x, y]
        if r < 60 and g < 60 and b < 60:
            dark += 1
print(f"全图近黑像素(<60)={dark}")

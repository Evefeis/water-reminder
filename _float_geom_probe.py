# -*- coding: utf-8 -*-
"""
零鼠标几何诊断：把悬浮窗 Canvas 上所有 item 的坐标/颜色导出来，
用来定位「Tom 下方那块灰色横带」到底是什么、在哪。
用法：WR_SELFSHOT=<png> python _float_geom_probe.py
"""
import os
import sys
import ctypes
import ctypes.wintypes as wt

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

# 强制建悬浮窗
os.environ["WR_FORCE_FLOAT"] = "1"

import tray_reminder_v2 as M   # noqa: E402

out_lines = []


def dump_canvas(disp):
    """把悬浮窗 canvas 的所有 item 打出来。"""
    c = getattr(disp, "_float_canvas", None)
    if c is None:
        out_lines.append("_float_canvas is None")
        return
    win_w = getattr(disp, "_float_win_w", None)
    out_lines.append(f"float_win_w={win_w} FLOAT_WIN_H={M.FLOAT_WIN_H}")
    out_lines.append(f"FLOAT_W={M.FLOAT_W} FLOAT_H={M.FLOAT_H} "
                     f"BUBBLE_H={M.BUBBLE_H} GAP={M.BUBBLE_GAP} "
                     f"TAIL={M.BUBBLE_TAIL} R={M.BUBBLE_R}")
    try:
        items = c.find_all()
    except Exception as e:
        out_lines.append(f"find_all err: {e}")
        return
    out_lines.append(f"canvas items = {len(items)}")
    for i in items:
        t = c.type(i)
        try:
            box = c.bbox(i)
        except Exception:
            box = None
        cfg = {}
        for k in ("fill", "outline", "text", "width", "image"):
            try:
                v = c.itemcget(i, k)
                if v:
                    cfg[k] = v
            except Exception:
                pass
        coords = c.coords(i)
        out_lines.append(f"  #{i} type={t} bbox={box} coords={coords} {cfg}")


def main():
    M.ensure_autostart = lambda: None       # 别动自启项

    app = M.TrayApp(silent=True)
    app.display_wanted = True

    disp = M.TaskbarDisplay(app)
    app.display = disp

    # 强制开悬浮窗
    disp._float_enabled = True
    disp._build_float_window()
    disp.refresh_float(force=True)
    disp.root.update_idletasks()
    disp.root.update()

    # 抓窗口实际矩形
    try:
        win = disp._float_win
        out_lines.append(f"win.geometry={win.geometry()} "
                         f"winfo={win.winfo_width()}x{win.winfo_height()}")
    except Exception as e:
        out_lines.append(f"geom err: {e}")

    dump_canvas(disp)

    path = os.path.join(HERE, "_geom_probe_out.txt")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(out_lines) + "\n")
    print("\n".join(out_lines))

    try:
        disp.root.destroy()
    except Exception:
        pass


if __name__ == "__main__":
    main()

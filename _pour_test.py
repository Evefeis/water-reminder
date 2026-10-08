# -*- coding: utf-8 -*-
"""
倒水交互回归测试（纯逻辑，不碰鼠标、不弹窗）。

覆盖：
  1. add(amount, silent=True) 的返回值 (drunk, reached) 与"静默不提醒"
  2. 长按时长 -> 水量 的换算（1.0s = 50ml，10ml 取整，500ml 封顶）
  3. "倒水途中达标 -> 动画放完再提示" 的延后语义（由 display 层实现，
     这里只验证 add 的 reached 标志足够驱动它）

跑：python _pour_test.py
"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, ".")

import tray_reminder_v2 as T  # noqa: E402

TMP = Path(tempfile.gettempdir()) / "_water_reminder_pour_test"
TMP.mkdir(parents=True, exist_ok=True)
T.DATA_FILE = TMP / "today.json"
T.CONFIG_FILE = TMP / "config.json"

FAILED = []


def check(name, cond, detail=""):
    print(f"{'OK  ' if cond else 'FAIL'} {name}  {detail}")
    if not cond:
        FAILED.append(name)


def ml_of(elapsed_sec):
    """复刻 display._pour_ml_now 的换算（不实例化界面）。"""
    return min(T.POUR_MAX_ML,
               int(elapsed_sec * T.POUR_ML_PER_SEC / T.POUR_STEP_ML)
               * T.POUR_STEP_ML)


def main():
    T.DATA_FILE.unlink(missing_ok=True)
    T.CONFIG_FILE.unlink(missing_ok=True)
    app = T.TrayApp(silent=True)

    # ---- 1) add 的返回值契约 ----
    app.data["drunk"] = 0
    app.data["logs"] = []
    app.data["total"] = 2000
    seen = []
    app.notify = lambda t, m: seen.append((t, m))

    d, r = app.add(300, silent=True)
    check("add 返回元组", isinstance((d, r), tuple) and d == 300, (d, r))
    check("silent=True 不提醒", len(seen) == 0, seen)
    check("未达标 reached=False", r is False, r)

    # 静默入账不改变累计
    check("累计正确", app.data["drunk"] == 300, app.data["drunk"])

    # ---- 2) 刚好达标：silent 时不提醒，但 reached=True（交给动画后补提示）----
    d, r = app.add(1700, silent=True)
    check("达标时 reached=True", r is True, (d, r))
    check("达标但 silent -> 仍不提醒", len(seen) == 0, seen)

    # ---- 3) 非 silent 达标要提醒 ----
    app.data["drunk"] = 0
    app.data["logs"] = []
    d, r = app.add(2000)
    check("非 silent 达标提醒一次", r is True and len(seen) == 1, seen)

    # ---- 4) 非法输入 ----
    before = app.data["drunk"]
    d, r = app.add(0)
    check("add(0) 无副作用", d == before and r is False, (d, r))
    d, r = app.add(-50)
    check("add(负数) 无副作用", d == before and r is False, (d, r))

    # ---- 5) 长按时长 -> 水量 换算 ----
    check("0.0s -> 0ml", ml_of(0.0) == 0, ml_of(0.0))
    check("1.0s -> 50ml", ml_of(1.0) == 50, ml_of(1.0))
    check("2.0s -> 100ml", ml_of(2.0) == 100, ml_of(2.0))
    check("8.0s -> 400ml", ml_of(8.0) == 400, ml_of(8.0))
    check("10.0s -> 500ml(封顶)", ml_of(10.0) == 500, ml_of(10.0))
    check("30.0s -> 仍 500ml(封顶)", ml_of(30.0) == 500, ml_of(30.0))
    check("0.35s -> 10ml(向下取整到10)", ml_of(0.35) == 10, ml_of(0.35))
    check("0.19s -> 0ml(不足一格)", ml_of(0.19) == 0, ml_of(0.19))
    check("POUR_HOLD_MS=400", T.POUR_HOLD_MS == 400, T.POUR_HOLD_MS)

    print()
    if FAILED:
        print("FAILED:", FAILED)
        sys.exit(1)
    print("ALL POUR PASS")


if __name__ == "__main__":
    main()

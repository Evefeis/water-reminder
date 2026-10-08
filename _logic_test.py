# -*- coding: utf-8 -*-
"""
核心逻辑回归测试（不涉及界面，跑得很快）。

覆盖：记录/撤销、目标达成只提示一次、提醒节奏的四种分支、暂停、配置持久化。
改完 tray_reminder.py 后先跑这个，几十毫秒出结果。

重要：测试必须把数据/配置文件重定向到临时目录再跑。
      这个脚本会 unlink + 反复 add，如果直接用默认路径，就会把用户
      当天的真实喝水量和存好的显示位置一起冲掉（踩过这个坑）。
"""
import datetime as dt
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, ".")

import tray_reminder as T  # noqa: E402

# ---- 把落盘位置挪到临时目录，绝不碰用户的真实数据 ----
TMP = Path(tempfile.gettempdir()) / "_water_reminder_logic_test"
TMP.mkdir(parents=True, exist_ok=True)
T.DATA_FILE = TMP / "today.json"
T.CONFIG_FILE = TMP / "config.json"

FAILED = []


def check(name, cond, detail=""):
    print(f"{'OK  ' if cond else 'FAIL'} {name}  {detail}")
    if not cond:
        FAILED.append(name)


def main():
    T.DATA_FILE.unlink(missing_ok=True)
    T.CONFIG_FILE.unlink(missing_ok=True)
    app = T.TrayApp(silent=True)

    # 1) 记录 / 撤销 / 累计
    check("初始为 0", app.data["drunk"] == 0)
    app.add(200)
    app.add(150)
    check("累计正确", app.data["drunk"] == 350, app.data["drunk"])
    check("日志条数", len(app.data["logs"]) == 2)
    last = app.undo_last()
    check("撤销减去最后一次", last["amount"] == 150 and app.data["drunk"] == 200)
    check("撤销后日志同步", len(app.data["logs"]) == 1)

    # 2) 目标达成只通知一次（避免重复打扰）
    seen = []
    app.notify = lambda t, m: seen.append(t)
    app.data["drunk"] = 0
    app.data["logs"] = []
    app.add(2000)
    app.add(200)
    check("达成只提示一次", len(seen) == 1, seen)

    # 3) 提醒节奏
    base = dict(date=T.today_str(), total=2000, drunk=0, logs=[],
                next_remind=None, paused=False)

    base.update(drunk=0)
    n = T.schedule_next(base, dt.datetime(2026, 9, 28, 9, 5))
    check("刚上班 15 分钟先提醒",
          abs((n - dt.datetime(2026, 9, 28, 9, 20)).total_seconds()) < 90,
          n.strftime("%H:%M"))

    base.update(drunk=200)
    n = T.schedule_next(base, dt.datetime(2026, 9, 28, 15, 0))
    check("落后 -> 压缩间隔", n < dt.datetime(2026, 9, 28, 15, 35),
          n.strftime("%H:%M"))

    base.update(drunk=1900)
    n = T.schedule_next(base, dt.datetime(2026, 9, 28, 12, 0))
    check("领先 -> 放宽间隔", n > dt.datetime(2026, 9, 28, 12, 55),
          n.strftime("%H:%M"))

    base.update(drunk=1000)
    n = T.schedule_next(base, dt.datetime(2026, 9, 28, 18, 10))
    check("临近下班自动摊平",
          dt.datetime(2026, 9, 28, 18, 10) < n < dt.datetime(2026, 9, 28, 18, 30),
          n.strftime("%H:%M"))

    base.update(drunk=100)
    n = T.schedule_next(base, dt.datetime(2026, 9, 28, 9, 0))
    check("不晚于下班时间", n < dt.datetime(2026, 9, 28, 18, 30),
          n.strftime("%H:%M"))

    # 4) 工作时间外不排程
    T.TrayApp.check(app)
    check("工作时间外清空 next_remind", app.data.get("next_remind") is None)

    # 5) 暂停
    app.toggle_pause()
    check("暂停生效", app.data["paused"] is True)
    app.toggle_pause()
    check("恢复生效", app.data["paused"] is False)

    # 6) 配置持久化
    T.save_config({"display_pos": [11, 22]})
    check("配置读写", T.load_config().get("display_pos") == [11, 22])

    print()
    if FAILED:
        print("FAILED:", ", ".join(FAILED))
        return 1
    print("ALL LOGIC PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())

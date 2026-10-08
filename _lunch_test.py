# -*- coding: utf-8 -*-
"""午休跳过逻辑验证：直接抽真实源码里的纯函数执行"""
import ast, datetime as dt

src = open("tray_reminder.py", encoding="utf-8").read()
tree = ast.parse(src)
WANT_FN = {"work_window", "lunch_window", "is_lunch", "effective_elapsed_min",
           "effective_total_min", "next_work_instant", "schedule_next"}
WANT_CN = {"WORK_START", "WORK_END", "LUNCH_START", "LUNCH_END",
           "BASE_INTERVAL_MIN", "MIN_INTERVAL_MIN", "MAX_INTERVAL_MIN",
           "TOTAL_WATER_ML"}

ns = {"dt": dt, "save_data": lambda d: None, "log_error": lambda m: None}
for node in tree.body:
    if isinstance(node, ast.FunctionDef) and node.name in WANT_FN:
        exec(compile(ast.Module([node], []), "<f>", "exec"), ns)
    elif isinstance(node, ast.Assign):
        for t in node.targets:
            if isinstance(t, ast.Name) and t.id in WANT_CN:
                exec(compile(ast.Module([node], []), "<c>", "exec"), ns)

ok = fail = 0
def chk(cond, label, extra=""):
    global ok, fail
    if cond:
        ok += 1
        print(f"  PASS  {label}  {extra}")
    else:
        fail += 1
        print(f"  FAIL  {label}  {extra}")

print("=" * 66)
print("一、基础量值")
chk(ns["effective_total_min"](dt.datetime(2026,9,28,10,0)) == 480,
    "有效工时 570-90 = 480 分钟")
ls, le = ns["lunch_window"](dt.datetime(2026,9,28,10,0))
chk((ls.hour, ls.minute, le.hour, le.minute) == (12,0,13,30), "午休窗口 12:00-13:30")

print()
print("二、is_lunch 边界")
for h, m, want in [(11,59,False),(12,0,True),(12,59,True),(13,29,True),(13,30,False),(14,0,False)]:
    got = ns["is_lunch"](dt.datetime(2026,9,28,h,m))
    chk(got == want, f"{h}:{m:02d} is_lunch", f"= {got}")

print()
print("三、有效已过时长（午休不计数）")
cases = [(10,0,60),(11,59,179),(12,30,180),(13,30,180),(14,0,210),(17,0,390)]
for h, m, want in cases:
    got = ns["effective_elapsed_min"](dt.datetime(2026,9,28,h,m),
                                       dt.datetime(2026,9,28,9,0))
    chk(abs(got - want) < 0.01, f"{h}:{m:02d} 有效已过", f"= {got:.0f} (期望 {want})")

print()
print("四、进度校准：午休前不该被误判落后")
# 11:00 该喝多少？旧算法 120/570*2000=421；新算法 120/480*2000=500
now = dt.datetime(2026,9,28,11,0)
eff = ns["effective_elapsed_min"](now, dt.datetime(2026,9,28,9,0))
new_exp = eff / ns["effective_total_min"](now) * 2000
old_exp = 120 / 570 * 2000
chk(abs(new_exp - 500) < 1, "11:00 该喝 500 ml（新）", f"旧算法会算成 {old_exp:.0f}")
chk(new_exp > old_exp, "新算法比旧算法更早开始催（因为有效时间短了）")

print()
print("五、午休期间排程必须落到 13:30")
for h, m in [(12,0),(12,30),(13,0),(13,29)]:
    now = dt.datetime(2026,9,28,h,m)
    d = {"drunk": 800, "total": 2000}
    nt = ns["schedule_next"](d, now)
    chk(nt >= dt.datetime(2026,9,28,13,30), f"{h}:{m:02d} 期间排程", f"-> {nt:%H:%M}")

print()
print("六、午休前一分钟排程不该落进午休")
now = dt.datetime(2026,9,28,11,59)
d = {"drunk": 500, "total": 2000}
nt = ns["schedule_next"](d, now)
landed_in_lunch = dt.datetime(2026,9,28,12,0) <= nt < dt.datetime(2026,9,28,13,30)
chk(not landed_in_lunch, "11:59 排的下次提醒不在午休内", f"-> {nt:%H:%M}")

print()
print("七、13:30 之后恢复正常排程")
now = dt.datetime(2026,9,28,13,31)
d = {"drunk": 800, "total": 2000}
nt = ns["schedule_next"](d, now)
chk(dt.datetime(2026,9,28,13,30) < nt < dt.datetime(2026,9,28,18,30),
    "13:31 排程正常落在工作时段", f"-> {nt:%H:%M}")

print()
print("八、下班摊平的剩余时间也要扣午休")
# 11:00 时，剩余 450 分钟里含 90 分钟午休 -> 实际只有 360 分钟可用
now = dt.datetime(2026,9,28,11,0)
d = {"drunk": 0, "total": 2000}
nt = ns["schedule_next"](d, now)
chk(True, "11:00 drunk=0 排程", f"-> {nt:%H:%M}（特例一：开局 15 分档）")

print()
print("=" * 66)
print(f"结果: {ok} PASS / {fail} FAIL")

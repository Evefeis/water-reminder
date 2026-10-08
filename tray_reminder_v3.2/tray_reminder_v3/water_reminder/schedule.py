# -*- coding: utf-8 -*-
"""
提醒排程：工作时段、午休扣除、按进度偏差动态排下一次提醒。

纯逻辑模块，不碰 Win32 / tkinter，可单独单元测试。
"""
import datetime as dt

from .config import (
    BASE_INTERVAL_MIN,
    INTERVAL_SLIGHT_AHEAD,
    INTERVAL_SLIGHT_BEHIND,
    LUNCH_END,
    LUNCH_START,
    MAX_INTERVAL_MIN,
    MIN_INTERVAL_MIN,
    WORK_END,
    WORK_START,
)
from .storage import log_error, save_data


def work_window(now=None):
    """返回今天的 (上班时间, 下班时间)"""
    now = now or dt.datetime.now()
    ws = now.replace(hour=WORK_START[0], minute=WORK_START[1], second=0, microsecond=0)
    we = now.replace(hour=WORK_END[0], minute=WORK_END[1], second=0, microsecond=0)
    return ws, we


def lunch_window(now=None):
    """返回今天的 (午休开始, 午休结束)。午休时段不提醒，也不计入喝水进度。"""
    now = now or dt.datetime.now()
    ls = now.replace(hour=LUNCH_START[0], minute=LUNCH_START[1], second=0, microsecond=0)
    le = now.replace(hour=LUNCH_END[0], minute=LUNCH_END[1], second=0, microsecond=0)
    return ls, le


def is_lunch(now=None):
    """当前是否处于午休时段"""
    now = now or dt.datetime.now()
    ls, le = lunch_window(now)
    return ls <= now < le


def is_weekend(now=None):
    """周六 / 周日：全天静默（欢迎文案里承诺过的行为）。"""
    now = now or dt.datetime.now()
    return now.weekday() >= 5


def effective_elapsed_min(now, ws):
    """
    从上班到现在，扣掉午休已经过去的那一段，得到「有效工作时间」（分钟）。

    这是让进度计算正确的关键：9:00-18:30 共 570 分钟，减去 90 分钟午休
    只剩 480 分钟有效时间。如果不扣，「该喝多少」会被高估 19%，
    导致一到下午就误判为「落后」，白白催得比该催的频率更急。
    """
    now = now or dt.datetime.now()
    ls, le = lunch_window(now)
    elapsed = (now - ws).total_seconds() / 60
    if elapsed <= 0:
        return 0.0
    # 与 [上班, 现在] 重叠的午休时长
    overlap_s = max(0.0, (min(now, le) - ls).total_seconds() / 60)
    return max(0.0, elapsed - overlap_s)


def effective_total_min(now=None):
    """一整天扣掉午休后的有效工作分钟数（默认 570 - 90 = 480）"""
    now = now or dt.datetime.now()
    ws, we = work_window(now)
    ls, le = lunch_window(now)
    lunch = max(0.0, (le - ls).total_seconds() / 60)
    return max(1.0, (we - ws).total_seconds() / 60 - lunch)


def next_work_instant(now):
    """
    返回「下一个允许提醒的时刻」。
    只在午休期间有意义：进入午休时把提醒推到午休结束（13:30）。
    """
    now = now or dt.datetime.now()
    ls, le = lunch_window(now)
    if ls <= now < le:
        return le
    return now


def schedule_next(data, now=None):
    """
    按「已喝量 vs 期望进度」的偏差动态排下一次提醒：
      落后 -> 压缩间隔；超前 -> 拉长间隔；临近下班 -> 摊平剩余量
    午休时段整段跳过，且进度按「有效工时」算（不含午休 90 分钟）。
    """
    now = now or dt.datetime.now()
    ws, we = work_window(now)
    ls, le = lunch_window(now)

    # 有效工时：总时长扣掉午休；已过时长同样扣掉已发生的午休
    total_min = effective_total_min(now)
    elapsed_min = effective_elapsed_min(now, ws)

    drunk, total = data["drunk"], data["total"]
    expected = min(total, (elapsed_min / total_min) * total)
    deviation = drunk - expected

    interval = BASE_INTERVAL_MIN
    if deviation <= -100:
        interval = MIN_INTERVAL_MIN
    elif deviation <= -30:
        interval = INTERVAL_SLIGHT_BEHIND
    elif deviation >= 150:
        interval = MAX_INTERVAL_MIN
    elif deviation >= 60:
        interval = INTERVAL_SLIGHT_AHEAD

    # 刚上班还一口没喝：15 分钟后先提醒一次，别让人干等到快中午
    if drunk == 0 and elapsed_min < 30:
        interval = 15

    # 临近下班：剩余时间可能喝不完，把节奏压缩到剩余时间里
    # 注意：剩余时间要扣掉还没发生的午休，否则会误判「还有时间」而不加速
    remaining = total - drunk
    rem_s, rem_e = now, we
    overlap_s = max(0.0, (min(rem_e, le) - max(rem_s, ls)).total_seconds() / 60)
    remaining_min = (we - now).total_seconds() / 60 - overlap_s
    if remaining > 0 and remaining_min <= interval * 3:
        n = max(1, int(remaining_min / interval))
        new_interval = remaining_min / n
        # 摊平只用来加速，不允许比正常间隔更慢
        new_interval = max(MIN_INTERVAL_MIN, min(new_interval, interval))
        next_time = now + dt.timedelta(minutes=new_interval)
    else:
        next_time = now + dt.timedelta(minutes=interval)

    # 如果下一次提醒正好落进午休，推迟到午休结束
    if ls <= next_time < le:
        next_time = le

    if next_time >= we:
        next_time = we - dt.timedelta(minutes=1)

    data["next_remind"] = next_time.isoformat()
    save_data(data)
    return next_time


def snooze_to(data, minutes, now=None):
    """
    「推迟提醒」：把下一次提醒挪到 minutes 分钟后。
    不会推到下班之后；返回实际排到的时间。
    """
    now = now or dt.datetime.now()
    ws, we = work_window(now)
    ls, le = lunch_window(now)
    nt = now + dt.timedelta(minutes=minutes)
    if ls <= nt < le:
        nt = le
    if nt >= we:
        nt = we - dt.timedelta(minutes=1)
    data["next_remind"] = nt.isoformat()
    try:
        save_data(data)
    except Exception as e:
        log_error(f"snooze save failed: {e}")
    return nt

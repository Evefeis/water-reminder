# -*- coding: utf-8 -*-
"""
数据持久化：今日数据、历史存档、配置、日志。

所有写盘都走 _atomic_write（先写临时文件再原子替换），
避免写到一半崩溃留下半截 JSON。
"""
import ctypes
import datetime as dt
import json
import os
import sys

from .config import (
    CFG_DAILY_GOAL,
    CFG_SOUND_ENABLED,
    CONFIG_FILE,
    DATA_DIR,
    DATA_FILE,
    ERROR_LOG,
    GOAL_MAX_ML,
    GOAL_MIN_ML,
    HISTORY_DIR,
    TOTAL_WATER_ML,
)


def log_error(msg):
    """打包后没有控制台，日志文件是唯一的排查手段"""
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        # 超过 64KB 就清空，避免无限增长
        if ERROR_LOG.exists() and ERROR_LOG.stat().st_size > 64 * 1024:
            ERROR_LOG.unlink()
        with open(ERROR_LOG, "a", encoding="utf-8") as f:
            f.write(f"[{dt.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}\n")
    except Exception:
        pass


def _atomic_write(path, text):
    """
    原子写文件：先写同目录临时文件，再 os.replace 顶替。

    为什么必须这样：直接 write_text 覆盖时，若写到一半断电/崩溃/被强杀，
    原文件就变成半截 JSON —— 下次启动读失败会被当成「没有数据」，
    用户的饮水记录就无声无息丢了。os.replace 在同一分区上是原子的：
    要么旧文件完整、要么新文件完整，不存在中间态。
    """
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def archive_day(data):
    """
    把一份「昨天的数据」存进 history/YYYY-MM-DD.json。

    跨天重置前调用。存不下（磁盘满/权限）也不影响主流程 —— 记日志即可。
    """
    try:
        day = data.get("date")
        if not day:
            return
        HISTORY_DIR.mkdir(parents=True, exist_ok=True)
        _atomic_write(HISTORY_DIR / f"{day}.json",
                      json.dumps(data, ensure_ascii=False, indent=2))
    except Exception as e:
        log_error(f"archive_day failed: {e}")


def load_history(limit=30):
    """
    读回最近 limit 天的历史存档，按日期升序返回 [data, ...]。

    只读 history/ 目录，不影响 today.json。
    """
    out = []
    try:
        if not HISTORY_DIR.exists():
            return out
        files = sorted(HISTORY_DIR.glob("*.json"))[-limit:]
        for f in files:
            try:
                out.append(json.loads(f.read_text(encoding="utf-8")))
            except Exception:
                continue
    except Exception as e:
        log_error(f"load_history failed: {e}")
    return out


def load_config():
    try:
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_config(cfg):
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        _atomic_write(CONFIG_FILE,
                      json.dumps(cfg, ensure_ascii=False, indent=2))
    except Exception as e:
        log_error(f"save_config failed: {e}")


def get_daily_goal():
    """用户设定的每日目标（ml），非法值回退到默认值并夹紧上下限。"""
    try:
        v = int(load_config().get(CFG_DAILY_GOAL, TOTAL_WATER_ML))
    except Exception:
        v = TOTAL_WATER_ML
    return max(GOAL_MIN_ML, min(GOAL_MAX_ML, v))


def set_daily_goal(amount):
    """持久化用户设定的每日目标。返回整理后的实际值。"""
    v = max(GOAL_MIN_ML, min(GOAL_MAX_ML, int(amount)))
    cfg = load_config()
    cfg[CFG_DAILY_GOAL] = v
    save_config(cfg)
    return v


def is_sound_enabled():
    """提醒提示音开关（默认开）。"""
    return bool(load_config().get(CFG_SOUND_ENABLED, True))


def set_sound_enabled(enabled):
    cfg = load_config()
    cfg[CFG_SOUND_ENABLED] = bool(enabled)
    save_config(cfg)


def today_str():
    return dt.date.today().isoformat()


def load_data():
    """
    加载今日数据，跨天自动归档 + 重置。

    读文件失败时**不能直接丢掉**：先把坏文件改名存证（today.broken.json），
    再重建 —— 否则一次写盘中断就会让用户的记录无声消失，且无从追查。
    """
    t = today_str()
    if DATA_FILE.exists():
        try:
            data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
            if data.get("date") == t:
                return data
            # 跨天：把昨天那份整份存进 history/，再重新开始
            archive_day(data)
        except Exception as e:
            log_error(f"today.json 读取失败，保留坏文件后重建: {e}")
            try:
                DATA_FILE.replace(DATA_FILE.with_name("today.broken.json"))
            except Exception:
                pass
    data = {
        "date": t,
        "total": get_daily_goal(),
        "drunk": 0,
        "logs": [],
        "next_remind": None,
        "paused": False,
    }
    save_data(data)
    return data


def save_data(data):
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        _atomic_write(DATA_FILE,
                      json.dumps(data, ensure_ascii=False, indent=2))
    except Exception as e:
        log_error(f"save_data failed: {e}")


def trim_memory():
    """
    把进程的不活跃内存页交还系统（EmptyWorkingSet）。
    本程序绝大多数时间处于空闲，Python 运行时的大量代码页其实可以换出，
    修剪后任务管理器里显示的内存会从 ~40MB 降到个位数 MB。
    注意：必须用「真实进程句柄」，伪句柄会失败（GetLastError=6）。
    """
    try:
        k32 = ctypes.windll.kernel32
        # PROCESS_QUERY_INFORMATION | PROCESS_SET_QUOTA
        h = k32.OpenProcess(0x0500, False, os.getpid())
        if not h:
            h = k32.OpenProcess(0x1F0FFF, False, os.getpid())
        if h:
            ctypes.windll.psapi.EmptyWorkingSet(h)
            k32.CloseHandle(h)
    except Exception as e:
        log_error(f"trim_memory failed: {e}")


def stdout_to_devnull():
    """
    --windowed 打包后没有控制台，sys.stdout/stderr 会变成 None，
    这里兜底为 devnull，避免任何 print 抛 AttributeError 导致进程静默崩溃。
    """
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w")

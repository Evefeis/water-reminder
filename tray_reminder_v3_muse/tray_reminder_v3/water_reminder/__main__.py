# -*- coding: utf-8 -*-
"""python -m water_reminder 入口"""
import ctypes
import traceback

from .main import main
from .storage import ERROR_LOG, log_error

if __name__ == "__main__":
    try:
        main()
    except Exception:
        log_error("FATAL:\n" + traceback.format_exc())
        try:
            ctypes.windll.user32.MessageBoxW(
                None,
                "喝水提醒启动失败。\n\n详细错误已写入：\n" + str(ERROR_LOG),
                "喝水提醒", 0x10,
            )
        except Exception:
            pass

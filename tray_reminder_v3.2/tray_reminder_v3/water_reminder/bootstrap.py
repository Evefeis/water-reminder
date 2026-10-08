# -*- coding: utf-8 -*-
"""
进程级兜底：main() 抛出的任何异常都记日志 + 弹框，而不是静默消失。

__main__.py（python -m water_reminder）和 run.py（PyInstaller 打包入口）
共用这一套，避免两处各写一遍。
"""
import ctypes
import traceback


def run():
    from .main import main
    from .storage import ERROR_LOG, log_error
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

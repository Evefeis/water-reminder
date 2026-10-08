# -*- coding: utf-8 -*-
"""开机自启：HKCU Run 注册表项的读写。"""
import sys

from .config import APP_NAME, AUTOSTART_OPT_OUT, RUN_KEY
from .storage import log_error


def autostart_exe_path():
    """打包后返回 exe 路径；未打包返回 None"""
    if getattr(sys, "frozen", False):
        return sys.executable
    return None


def ensure_autostart():
    """
    打包运行时：
      - 首次运行 -> 默认开启开机自启
      - exe 被移动过 -> 自动修正注册表里的路径
      - 用户曾主动关闭 -> 不打扰
    """
    if not getattr(sys, "frozen", False):
        return
    if AUTOSTART_OPT_OUT.exists():
        return
    try:
        import winreg
        exe = sys.executable
        desired = f'"{exe}" --autostart'
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
                current, _ = winreg.QueryValueEx(k, APP_NAME)
            if current == desired:
                return                 # 已正确，无需改动
            if current:
                log_error(f"autostart path changed: {current} -> {desired}")
        except FileNotFoundError:
            pass                       # 首次运行
        set_autostart(True)
    except Exception as e:
        log_error(f"ensure_autostart failed: {e}")


def is_autostart_enabled():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, APP_NAME)
            return True
    except Exception:
        return False


def set_autostart(enable):
    """写入/删除 HKCU 自启项。返回 (成功?, 提示)"""
    exe = autostart_exe_path()
    if enable and not exe:
        return False, "未打包为 exe，暂不支持开机自启"
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                            winreg.KEY_SET_VALUE) as k:
            if enable:
                winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ,
                                  f'"{exe}" --autostart')
            else:
                try:
                    winreg.DeleteValue(k, APP_NAME)
                except FileNotFoundError:
                    pass
        return True, ""
    except Exception as e:
        return False, str(e)

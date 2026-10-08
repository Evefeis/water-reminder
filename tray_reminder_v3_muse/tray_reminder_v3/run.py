# -*- coding: utf-8 -*-
"""
PyInstaller 打包入口。

为什么不用 water_reminder/__main__.py 直接打包：
它里面是相对导入（from .main import ...），PyInstaller 分析入口脚本时
对这种写法偶尔跟丢依赖。用这个顶层 run.py 做绝对导入最稳。
开发时照常用 python -m water_reminder，不受影响。
"""
from water_reminder.bootstrap import run

if __name__ == "__main__":
    run()

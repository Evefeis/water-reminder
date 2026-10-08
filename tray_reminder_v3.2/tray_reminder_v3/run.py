# -*- coding: utf-8 -*-
"""
打包入口（PyInstaller 用它打包；也可以直接 python run.py 运行）。

为什么不用 water_reminder/__main__.py 直接打包：
它里面是相对导入（from .main import ...），PyInstaller 分析入口脚本时
对这种写法偶尔跟丢依赖。用这个顶层 run.py 做绝对导入最稳。
开发时照常用 python -m water_reminder，不受影响。

注意：必须先把 zip 整个解压，保持 run.py 和 water_reminder 文件夹同级，
不能在压缩包里直接双击运行 —— 那样包不在旁边，一定会报
ModuleNotFoundError: No module named 'water_reminder'。
"""
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

try:
    from water_reminder.bootstrap import run
except ModuleNotFoundError:
    sys.exit(
        "错误：找不到 water_reminder 包。\n"
        "请先把 zip 整个解压，确保 run.py 和 water_reminder 文件夹在同一目录下，\n"
        "不要在压缩包里直接双击运行。"
    )

if __name__ == "__main__":
    run()

# -*- coding: utf-8 -*-
"""
一键打包（在 Windows 上运行）：

    python build.py        # 或双击 build.bat

产物：dist\\WaterReminder.exe（单文件，拷走即用）

做的事情：
  1. 检查并安装打包依赖（pyinstaller / pillow / pystray）
  2. 用程序自带的图标绘制函数生成 icon.ico（已存在则跳过）
  3. 调 PyInstaller 打包：无窗口单文件，tom_assets 一起打进去
"""
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PKG = ROOT / "water_reminder"
ICON = ROOT / "build" / "icon.ico"
EXE = ROOT / "dist" / "WaterReminder.exe"

APP_NAME = "WaterReminder"


def sh(cmd, **kw):
    print("+", " ".join(str(c) for c in cmd), flush=True)
    subprocess.run(cmd, check=True, **kw)


def ensure_deps():
    need = []
    for mod, pkg in (("PyInstaller", "pyinstaller"),
                     ("PIL", "pillow"),
                     ("pystray", "pystray")):
        try:
            __import__(mod)
        except ImportError:
            need.append(pkg)
    if need:
        print(f"安装打包依赖：{need}")
        sh([sys.executable, "-m", "pip", "install", "-U", *need])
    else:
        print("打包依赖已就绪")


def make_icon():
    if ICON.exists():
        print(f"图标已存在，跳过生成：{ICON}")
        return ICON
    print("生成程序图标…")
    sys.path.insert(0, str(ROOT))
    from water_reminder.assets import draw_app_icon
    ICON.parent.mkdir(parents=True, exist_ok=True)
    # Pillow 可直接存 .ico；多尺寸让任务栏/托盘在不同 DPI 下都清晰
    draw_app_icon(256).save(
        ICON, sizes=[(16, 16), (32, 32), (48, 48),
                     (64, 64), (128, 128), (256, 256)])
    print(f"图标已生成：{ICON}")
    return ICON


def build():
    if os.name != "nt":
        print("警告：当前不是 Windows，打出来的包只能在当前系统上跑。")
    ensure_deps()
    icon = make_icon()

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm",
        "--clean",
        "--name", APP_NAME,
        "--windowed",       # 无控制台窗口
        "--onefile",        # 单文件 exe，拷走即用（自启路径变更会自动修正）
        f"--icon={icon}",
    ]
    assets = PKG / "tom_assets"
    if assets.is_dir() and any(assets.iterdir()):
        # 打包后在 _MEIPASS/tom_assets，正好对上 assets.tom_asset_dir()
        cmd.append(f"--add-data={assets}{os.pathsep}tom_assets")
        print(f"Tom 素材将打进包：{assets}")
    else:
        print("提示：没找到 water_reminder/tom_assets，"
              "Tom 表情将回退为纯文字显示（不影响提醒功能）。"
              "把 5 张 PNG 放进去再打包即可。")
    cmd.append(str(ROOT / "run.py"))

    sh(cmd, cwd=str(ROOT))

    if EXE.exists():
        size_mb = EXE.stat().st_size / 1024 / 1024
        print(f"\n打包成功：{EXE}（{size_mb:.1f} MB）")
        print("首次运行会自动开启开机自启；exe 拷到别处也不用担心，"
              "路径变了会自动修正。")
    else:
        print("\n打包失败：没找到产物，请看上面的报错。")
        sys.exit(1)


if __name__ == "__main__":
    build()

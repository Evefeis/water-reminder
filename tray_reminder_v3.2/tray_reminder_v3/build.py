# -*- coding: utf-8 -*-
"""
一键打包（在 Windows 上运行）：

    python build.py        # 或双击 build.bat

产物：dist\\WaterReminder.exe（单文件，拷走即用）

做的事情：
  1. 检查并安装打包依赖（pyinstaller / pillow / pystray）
  2. 用程序自带的图标绘制函数生成 icon.ico（已存在则跳过）
  3. 清掉上次的构建产物，避免残留的半成品干扰
  4. 调 PyInstaller 打包：无窗口单文件，tom_assets 一起打进去
  5. 验货：exe 里必须能找到 water_reminder 包标记，否则直接报错
     —— 杜绝"打出坏 exe、运行时报 No module named 'water_reminder'"
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PKG = ROOT / "water_reminder"
# ★ 图标不能放在 build/ 里：那是 PyInstaller 的工作目录，
#   --clean 会把它清空，图标就没了。
ICON = ROOT / "icon.ico"
EXE = ROOT / "dist" / "WaterReminder.exe"

APP_NAME = "WaterReminder"
# 打包验货用的标记：PyInstaller 会把模块名以明文写进包里，
# exe 里找不到这个串，说明 water_reminder 没打进去。
PKG_MARKER = b"water_reminder.bootstrap"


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
    # Pillow 可直接存 .ico；多尺寸让任务栏/托盘在不同 DPI 下都清晰
    draw_app_icon(256).save(
        ICON, sizes=[(16, 16), (32, 32), (48, 48),
                     (64, 64), (128, 128), (256, 256)])
    print(f"图标已生成：{ICON}")
    return ICON


def clean_previous():
    """清掉上次的构建产物，避免残留的半成品干扰判断。"""
    for p in (ROOT / "build", ROOT / "dist", ROOT / "WaterReminder.spec"):
        try:
            if p.is_dir():
                shutil.rmtree(p)
            elif p.exists():
                p.unlink()
        except Exception as e:
            print(f"清理 {p} 失败：{e}")


def build():
    if os.name != "nt":
        print("警告：当前不是 Windows，打出来的包只能在当前系统上跑。")
    ensure_deps()
    icon = make_icon()
    clean_previous()

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm",
        "--clean",
        "--name", APP_NAME,
        "--windowed",       # 无控制台窗口
        "--onefile",        # 单文件 exe，拷走即用（自启路径变更会自动修正）
        f"--icon={icon}",
        f"--paths={ROOT}",  # ★ 显式把包目录加进分析路径，防 water_reminder 找不到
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
    verify()


def verify():
    """验货：exe 必须存在、体积合理、且确实把 water_reminder 打进去了。"""
    if not EXE.exists():
        sys.exit("\n构建失败：没找到产物 dist\\WaterReminder.exe，请看上面的报错。")
    size_mb = EXE.stat().st_size / 1024 / 1024
    print(f"\n产物：{EXE}（{size_mb:.1f} MB）")
    if size_mb < 10:
        sys.exit(
            f"\n构建异常：exe 只有 {size_mb:.1f} MB，依赖八成没打进去，"
            "请把上面 PyInstaller 输出的 WARNING 发给我看。"
        )
    if PKG_MARKER not in EXE.read_bytes():
        sys.exit(
            "\n构建异常：exe 里找不到 water_reminder 包标记，"
            "打出来的 exe 运行时会报 No module named 'water_reminder'。\n"
            "请把 build\\WaterReminder\\warn-WaterReminder.txt 里"
            "包含 water_reminder 的行发给我。"
        )
    print("验货通过：water_reminder 已打进包。")
    print("首次运行会自动开启开机自启；exe 拷到别处也不用担心，"
          "路径变了会自动修正。")


if __name__ == "__main__":
    build()

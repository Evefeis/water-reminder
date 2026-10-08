# -*- coding: utf-8 -*-
"""
一键打包：把 build.py、tray_reminder.py 和 tom_assets 文件夹（含 pkg、drink 两个子文件夹）放在一起，运行
    python build.py
完成后 exe 在同级的 dist 文件夹里，build 文件夹和 .spec 会自动清理。
"""
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = "tray_reminder.py"
NAME = "WaterReminder"          # exe 名字，想要中文可以改成 "喝水提醒"


def run(cmd):
    print(">", " ".join(cmd))
    subprocess.check_call(cmd, cwd=HERE)


def main():
    if not os.path.exists(os.path.join(HERE, SRC)):
        sys.exit(f"找不到 {SRC}，请把 build.py 和它放在同一个文件夹")

    # Tom 素材：程序打包后从 exe 内部的 tom_assets 读取，必须一起打进去。
    # 图片可以直接放在 tom_assets 里，也可以放在 tom_assets\pkg 或更深的子文件夹，
    # 这里会自动找到五张图所在的文件夹。
    files = ["stage1_thirsty.png", "stage2_want.png", "stage3_half.png",
             "stage4_bliss.png", "sleep.png"]
    root = os.path.join(HERE, "tom_assets")
    assets = None
    cands = []
    if os.path.isdir(root):
        for dirpath, _dirs, names in os.walk(root):
            if all(f in names for f in files):
                cands.append(dirpath)

    def transparent(d):
        # 抠好背景的图四角是透明的；带白底的原图四角不透明
        try:
            from PIL import Image
            im = Image.open(os.path.join(d, files[0])).convert("RGBA")
            w, h = im.size
            return all(im.getpixel(p)[3] < 16
                       for p in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)))
        except Exception:
            return False

    # 和程序开发时一样优先用 tom_assets\pkg（抠好透明底的那套），
    # 其次挑四角透明的那套，都没有才用第一套
    pkg = os.path.join(root, "pkg")
    if pkg in cands:
        assets = pkg
    else:
        assets = next((d for d in cands if transparent(d)), cands[0] if cands else None)
    if len(cands) > 1:
        print("找到多套 Tom 素材：" + "、".join(cands))
    if assets and not transparent(assets):
        print("[提示] 这套 Tom 图片带不透明背景，任务栏上会看到底色")
    if assets:
        print(f"Tom 素材：{assets}")
        add_data = ["--add-data", f"{assets}{os.pathsep}tom_assets"]
    else:
        found = []
        if os.path.isdir(root):
            for dirpath, _dirs, names in os.walk(root):
                found += [os.path.join(dirpath, n) for n in names]
        print("[警告] tom_assets 里没找到这五张图（文件名要完全一致）：")
        for f in files:
            print("       ", f)
        print("       实际找到的文件：" + ("、".join(found[:20]) or "无"))
        if input("没有 Tom 也继续打包？(y/N) ").strip().lower() != "y":
            sys.exit(1)
        add_data = []

    # 喝水动画的 8 张关键帧：tom_assets\drink\drink_1~8.png
    # （也认旧的 tom_assets2 文件夹）。缺了也能打包，只是动画退回简易版。
    drink = None
    frames = [f"drink_{i}.png" for i in range(1, 9)]
    for d in (os.path.join(root, "drink"), os.path.join(HERE, "tom_assets2")):
        if os.path.isdir(d) and all(os.path.exists(os.path.join(d, f)) for f in frames):
            drink = d
            break
    if drink:
        print(f"喝水动画帧：{drink}")
        add_data += ["--add-data", f"{drink}{os.pathsep}tom_assets/drink"]
    else:
        print("[提示] 没找到 tom_assets\\drink\\drink_1~8.png，Tom 喝水动画会退回简易版")

    print("[1/3] 安装依赖...")
    run([sys.executable, "-m", "pip", "install", "-U",
         "pyinstaller", "pystray", "pillow", "windows-toasts"])

    # exe 图标：文件夹里（或 tom_assets 里）有 .ico 就用它；
    # 没有就拿 Tom 的 stage4_bliss.png 自动生成一个 app.ico
    icon = None
    for d in (HERE, root, assets or root):
        if d and os.path.isdir(d):
            icos = sorted((f for f in os.listdir(d) if f.lower().endswith(".ico")),
                          key=lambda f: (f.lower() != "icon.ico", f))  # icon.ico 优先
            if icos:
                icon = os.path.join(d, icos[0])
                break
    if icon is None and assets:
        try:
            from PIL import Image
            icon = os.path.join(HERE, "app.ico")
            img = Image.open(os.path.join(assets, "stage4_bliss.png")).convert("RGBA")
            side = max(img.size)
            sq = Image.new("RGBA", (side, side), (0, 0, 0, 0))
            sq.paste(img, ((side - img.width) // 2, (side - img.height) // 2))
            sq = sq.resize((256, 256), Image.LANCZOS)   # 小图也能出大尺寸图标
            sq.save(icon, sizes=[(16, 16), (24, 24), (32, 32), (48, 48),
                                 (64, 64), (128, 128), (256, 256)])
        except Exception as e:
            print(f"[提示] 生成图标失败，用默认图标：{e}")
            icon = None
    icon_args = []
    if icon:
        icon = os.path.abspath(icon)
        # --icon 管 exe 文件图标；--add-data 让程序运行时窗口也用这个图标
        icon_args = ["--icon", icon,
                     "--add-data", f"{icon}{os.pathsep}."]
        if os.path.basename(icon).lower() != "icon.ico":
            # 程序里按 icon.ico 找，名字不一样就复制一份
            dst = os.path.join(HERE, "icon.ico")
            shutil.copyfile(icon, dst)
            icon_args[-1] = f"{dst}{os.pathsep}."
    print(f"exe 图标：{icon or 'PyInstaller 默认图标'}")

    print("[2/3] 打包...")
    # 先删掉旧 exe（如果它正在运行，请先从托盘退出），避免把旧的当成新的
    old = os.path.join(HERE, "dist", f"{NAME}.exe")
    if os.path.exists(old):
        try:
            os.remove(old)
        except OSError:
            sys.exit("旧的 exe 正在运行，删不掉。请先右键托盘水滴 → 退出，再重新打包。")
    run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
         "--onefile", "--windowed",
         "--name", NAME,
         "--hidden-import", "pystray._win32",
         "--collect-all", "windows_toasts",
         "--collect-all", "winrt",
         # 瘦身：AVIF / WebP 解码用不上（单 AVIF 就 7 MB 多），素材全是 PNG
         "--exclude-module", "PIL._avif",
         "--exclude-module", "PIL.AvifImagePlugin",
         "--exclude-module", "PIL._webp",
         "--exclude-module", "PIL.WebPImagePlugin",
         *add_data,
         *icon_args,
         SRC])

    print("[3/3] 清理临时文件...")
    shutil.rmtree(os.path.join(HERE, "build"), ignore_errors=True)
    try:
        os.remove(os.path.join(HERE, f"{NAME}.spec"))
    except OSError:
        pass

    exe = os.path.join(HERE, "dist", f"{NAME}.exe")
    print(f"\n完成：{exe}")
    if os.name == "nt":
        os.startfile(os.path.dirname(exe))


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as e:
        print(f"\n打包失败（退出码 {e.returncode}），把上面的报错发给 Hark")
    input("\n按回车键退出...")

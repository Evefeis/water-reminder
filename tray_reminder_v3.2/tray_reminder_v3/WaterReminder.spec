# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['D:/workbuddy工作流/2026-09-28-10-38-57/water_reminder/tray_reminder_v3.2/tray_reminder_v3/run.py'],
    pathex=['D:/workbuddy工作流/2026-09-28-10-38-57/water_reminder/tray_reminder_v3.2/tray_reminder_v3'],
    binaries=[],
    datas=[('D:/workbuddy工作流/2026-09-28-10-38-57/water_reminder/tray_reminder_v3.2/tray_reminder_v3/water_reminder/tom_assets', 'tom_assets')],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='WaterReminder',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['D:/workbuddy工作流/2026-09-28-10-38-57/water_reminder/tray_reminder_v3.2/tray_reminder_v3/icon.ico'],
)

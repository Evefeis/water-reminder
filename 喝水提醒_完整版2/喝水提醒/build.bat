@echo off
cd /d "%~dp0"

if not exist tray_reminder.py (
  echo [ERROR] tray_reminder.py not found. Put build.bat in the same folder.
  goto fail
)

echo [1/2] Installing dependencies...
python -m pip install -U pyinstaller pystray pillow windows-toasts
if errorlevel 1 goto fail

echo [2/2] Building exe...
python -m PyInstaller --noconfirm --clean --onefile --windowed ^
  --name WaterReminder ^
  --hidden-import pystray._win32 ^
  --collect-all windows_toasts ^
  --collect-all winrt ^
  tray_reminder.py
if errorlevel 1 goto fail

echo.
echo Done: dist\WaterReminder.exe
explorer dist
pause
exit /b 0

:fail
echo.
echo Build failed. Send the error above to Hark.
pause
exit /b 1

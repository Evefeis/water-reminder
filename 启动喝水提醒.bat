@echo off
chcp 65001 >nul
title 启动每日喝水提醒
cd /d "%~dp0"

echo ============================================
echo    每日喝水提醒  ^|  9:00-18:30  ^|  2000ml
echo ============================================
echo.

REM ---- 探测可用的 Python（必须带 tkinter）----
set "PYTHON="

call :try_python "C:\Users\LENOVO\AppData\Local\Programs\Python\Python312\python.exe"
if not "%PYTHON%"=="" goto found

call :try_python "python"
if not "%PYTHON%"=="" goto found

call :try_python "py"
if not "%PYTHON%"=="" goto found

echo [错误] 未找到带 tkinter 的 Python 3.8+
echo        请安装 Python（安装时勾选 tcl/tk 组件）
echo.
pause
exit /b 1

:found
echo 使用 Python: %PYTHON%
echo.

REM ---- 检查并安装可选依赖（托盘功能）----
"%PYTHON%" -c "import pystray, PIL" >nul 2>nul
if errorlevel 1 (
    echo [首次运行] 正在安装托盘依赖 pystray / pillow ...
    "%PYTHON%" -m pip install --user --quiet --disable-pip-version-check pystray pillow
    if errorlevel 1 (
        echo [提示] 依赖安装失败，程序仍可运行，但没有系统托盘。
    ) else (
        echo [完成] 依赖安装成功。
    )
    echo.
)

REM ---- 启动主程序 ----
"%PYTHON%" water_reminder.py

echo.
echo 程序已退出。
pause
exit /b 0

REM ---- 子过程：检测某命令是否可用且带 tkinter ----
:try_python
%~1 -c "import tkinter" >nul 2>nul
if not errorlevel 1 set "PYTHON=%~1"
exit /b 0

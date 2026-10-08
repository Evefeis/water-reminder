@echo off
setlocal EnableExtensions
chcp 65001 >nul 2>&1
title Git 提交并推送 - water_reminder
cd /d "%~dp0"

echo "============================================================"
echo "  Git 提交并推送 - 喝水提醒"
echo "============================================================"
echo.

where git >nul 2>&1
if errorlevel 1 (
    echo "[错误] 找不到 git，请先安装 Git for Windows 并重启电脑。"
    echo.
    pause
    exit /b 1
)

set "REPO=D:\workbuddy工作流\2026-09-28-10-38-57\water_reminder"
cd /d "%REPO%"

git rev-parse --is-inside-work-tree >nul 2>&1
if errorlevel 1 (
    echo "[错误] 当前目录不是 Git 仓库：%REPO%"
    echo.
    pause
    exit /b 1
)

echo "[1/4] 拉取远程最新状态..."
git fetch origin >nul 2>&1
if errorlevel 1 (
    echo "      拉取失败（可能是网络问题，将尝试直接推送）"
) else (
    git merge --ff-only origin/main >nul 2>&1
    if errorlevel 1 (
        echo "      注意：远程有新提交，本地需要先合并"
        echo.
        pause
        exit /b 1
    )
)
echo.

echo "[2/4] 扫描改动文件..."
git add -A
git status --short > "%TEMP%\_wr_git_st.txt"
set /a CNT=0
for /f "usebackq delims=" %%L in ("%TEMP%\_wr_git_st.txt") do set /a CNT+=1

if %CNT%==0 (
    echo.
    echo "    没有需要提交的改动。"
    goto :PUSH_ONLY
)

echo.
echo "    共 %CNT% 项改动："
echo "    ---------------------------------------------------------"
type "%TEMP%\_wr_git_st.txt"
echo "    ---------------------------------------------------------"
echo.

echo "[3/4] 请输入提交说明（写清「改了什么 + 为什么」）："
echo.
set "MSG="
set /p "MSG=提交说明: "

if not defined MSG (
    echo.
    echo "[取消] 未输入提交说明，已放弃本次提交。"
    echo "       改动仍在工作区，未丢失。"
    del /q "%TEMP%\_wr_git_st.txt" >nul 2>&1
    git reset -q
    echo.
    pause
    exit /b 0
)

git commit -m "%MSG%"
if errorlevel 1 (
    echo.
    echo "[错误] 提交失败，请检查上面的提示。"
    del /q "%TEMP%\_wr_git_st.txt" >nul 2>&1
    echo.
    pause
    exit /b 1
)
del /q "%TEMP%\_wr_git_st.txt" >nul 2>&1

:PUSH_ONLY
echo.
echo "[4/4] 推送到 GitHub..."
git push origin main 2>&1
if errorlevel 1 (
    echo.
    echo "[错误] 推送失败。常见原因："
    echo "       · 远程仓库 water-reminder 还没建（需先在 GitHub 创建空仓库）"
    echo "       · 网络不通"
    echo "       · SSH 密钥失效"
    echo.
    echo "       本地提交已保存，不会丢失。"
    echo.
    pause
    exit /b 1
)

echo.
echo "============================================================"
echo "  完成！已推送到 GitHub"
echo "  https://github.com/Evefeis/water-reminder"
echo "============================================================"
echo.
git log --oneline -5
echo.
pause

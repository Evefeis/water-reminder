#!/usr/bin/env bash
# 零鼠标：批量抓取不同进度状态下的悬浮窗渲染，输出 PNG + 诊断文本。
# 每跑一次就是一个独立进程，跑完自身退出，不碰鼠标。
set -u
cd "$(dirname "$0")"
PY="C:/Users/LENOVO/AppData/Local/Programs/Python/Python312/python.exe"

run_case () {
  local name="$1" drunk="$2" total="$3" paused="$4"
  local out="_shot_${name}.png"
  rm -f "$out" "$out.txt"
  WR_SELFSHOT="$PWD/$out" \
  WR_FAKE_DRUNK="$drunk" \
  WR_FAKE_TOTAL="$total" \
  WR_FAKE_PAUSED="$paused" \
  timeout 45 "$PY" tray_reminder_v2.py >/dev/null 2>&1
  if [ -f "$out.txt" ]; then
    printf '%-14s %s\n' "[$name]" "$(cat "$out.txt")"
  else
    printf '%-14s FAILED (no output)\n' "[$name]"
  fi
}

run_case "00_未开始"    0    2000 0
run_case "01_四分之一"  500  2000 0
run_case "02_过半"      1100 2000 0
run_case "03_快到了"    1700 2000 0
run_case "04_达标"      2000 2000 0
run_case "05_暂停"      600  2000 1
echo "--- 产出 ---"
ls -la _shot_*.png 2>/dev/null | awk '{print $5, $9}'

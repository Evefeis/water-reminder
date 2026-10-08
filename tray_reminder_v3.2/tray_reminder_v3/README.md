# 喝水提醒 v3.2.0

每日喝水提醒 · 托盘常驻版。工作日 9:00–18:30 分散提醒（午休/周末静默），目标默认 2000ml。

## 运行

```bash
python -m water_reminder
```

## 打包（PyInstaller）

一键打包（Windows 上）：

```bat
python build.py
rem 或双击 build.bat
```

产物：`dist\WaterReminder.exe`（单文件无窗口，Tom 素材、图标自动打进去）。

手动打包（如果想自己调参数）：

```bash
pyinstaller --noconfirm --windowed --name WaterReminder --onefile \
  --add-data "water_reminder/tom_assets;tom_assets" \
  run.py
```

- `tom_assets/` 下放 5 张 Tom 表情 PNG（stage1_thirsty / stage2_want / stage3_half / stage4_bliss / sleep），缺失会自动退回纯文字显示。
- 程序图标可用 `assets.draw_app_icon()` 生成。

## 模块

| 模块 | 职责 |
|---|---|
| `config.py` | 全部可调参数、文案 |
| `storage.py` | 数据持久化（原子写、历史存档、配置、日志） |
| `schedule.py` | 提醒排程（纯逻辑，可单测） |
| `assets.py` | 托盘/程序图标绘制、Tom 素材加载（纯 PIL） |
| `autostart.py` | 开机自启注册表项 |
| `mouse_hook.py` | 全局鼠标钩子 |
| `taskbar.py` | 任务栏常驻显示（挂靠/几何/主题/快捷菜单） |
| `floatwin.py` | 桌面悬浮窗 Tom（点击记水、拖动、喝水动画） |
| `chart.py` | 喝水曲线窗口（可往前翻 7 天） |
| `tray.py` | 托盘图标、菜单、提醒心跳 |
| `main.py` | 入口：单实例、DPI、线程分工、事件泵循环 |

## v3.2 改动

- 打包入口 `run.py` 自愈：自动把自己所在目录加进 `sys.path`，包不在旁边时给人话提示
- 修打包坑：`icon.ico` 从 `build/`（PyInstaller 工作目录，`--clean` 会清空它）移到根目录
- `build.py` 加固：`--paths` 显式指定包目录；构建前清旧产物；构建后验货
  （exe 里找不到 `water_reminder` 包标记就直接报错，不再产出坏包）

## v3 改动

**修复**

- 周末不再提醒（欢迎文案一直承诺周末静默，但代码里没判断）
- 数据加锁：托盘线程/心跳线程/主线程三处读写 `self.data`，读-改-写加互斥锁
- `MouseWatcher.stop()` 现在真的退出钩子线程（原来消息循环还在空转）
- `main()` 退出时 `CloseHandle` 关闭互斥体句柄
- 托盘菜单倒计时只取一次 `now()`；`schedule_next` 的 35/70 命名为常量

**功能**

- 「推迟 15 分钟」：这次不想喝，往后挪（不会挪到下班后）
- 提示音开关（托盘菜单/快捷菜单）
- 「修改今日目标…」：预设 1500/2000/2500/3000 + 自定义，存进配置、明天沿用
- 曲线窗口可往前翻 7 天（`FLOAT_CHART_DAYS` 之前定义了但没用过）；「＋100ml」不再整窗重建、不闪
- 「托盘图标找不到？」换成专门的找图标步骤文案
- 悬浮窗默认开启（老用户手动关过的不受影响）
- 自定义水量输入 10~3000 校验补齐到兜底弹窗；`add()` 超过 5000ml 直接拒绝记账

**重构**

- 4243 行单文件拆成 11 个模块；`TaskbarDisplay` 不再兼任悬浮窗和曲线窗
- 悬浮窗里删掉从未被调用的 `_float_on_motion` 和只写不读的 `_float_menu_rows`
- 输入面板的定位/grab 收尾抽成 `_show_panel`，`_ask_amount` / `_ask_goal` 共用

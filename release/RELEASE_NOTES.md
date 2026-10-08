# 版本迭代史

> 本项目有**多条并行的交付线**（经典任务栏版、动画版、桌面悬浮版、结构化包版），
> 目录里同时存在源码、成品目录、dist 产物与调试素材。
> 本文按**功能线**组织，不按目录顺序。

完整档案见 [`仓库说明.md`](仓库说明.md)、[`悬浮版说明.md`](悬浮版说明.md)、
[`README.md`](README.md)。

---

## 现在该用哪个

| 你要什么 | 用这个 | 大小 |
|---|---|---:|
| **最新、最稳** | **`WaterReminder-v3.2.0.exe`**（结构化包版） | 35.7 MB |
| **桌面有只猫 + 聊天气泡** | **`WaterReminder-Float.exe`**（悬浮版） | 21.1 MB |
| 经典任务栏进度条 | `WaterReminder-Full.exe`（完整版） | 18.1 MB |
| 与完整版同源的另一条线 | `WaterReminder-Animated.exe`（动画版） | 18.1 MB |

下载：<https://github.com/Evefeis/water-reminder/releases>

---

## 四条功能线

### 1. v3.2.0（结构化包版）★ 推荐

`tray_reminder_v3.2/tray_reminder_v3/`

唯一一个**结构化包**版本：`water_reminder/` 模块 + `run.py` 入口 + `build.py` 打包脚本。
其余三个都是单文件脚本。

| 功能 | 说明 |
|---|---|
| 托盘常驻 | 无主窗口 |
| 时段感知 | 工作日 9:00–18:30 分散提醒，**午休/周末静默** |
| 目标水量 | 默认 2000ml |
| Tom 表情动画 | 5 张随进度切换，缺失时退回纯文字 |
| 拖放导入 | `tkinterdnd2` |
| 高清图标 | 多尺寸 ICO，标题栏/任务栏均不糊 |

`build.py` 的三处加固：
1. 检查并安装打包依赖
2. 用程序自带函数生成 `icon.ico`（已存在则跳过）
3. **构建后验货**——exe 里找不到 `water_reminder` 包标记就直接报错，
   不产出「打出来才发现 `No module named`」的坏包

> 打包坑：`icon.ico` 必须放项目根目录，**不能放 `build/` 里**——
> 那是 PyInstaller 的工作目录，`--clean` 会清空它。

### 2. 悬浮版（Tom）

`tray_reminder_v2.py`

桌面上放一只 96×96 的 Tom，**头顶聊天气泡**实时显示进度。可拖动，位置会记住。

**与经典版并存、互不干扰**：

| | 经典版 | 悬浮版 |
|---|---|---|
| 数据目录 | `%USERPROFILE%\.water_reminder` | `%USERPROFILE%\.water_reminder_float` |
| 自启项 | `WaterReminder` | `WaterReminderFloat` |
| 窗口标题 | 喝水进度 | 喝水进度 / 喝水进度-F |

数据、自启、互斥体、窗口标题**全部隔离**——经典版不会把悬浮版的窗口
当成「残留窗口」清掉。两版可同时运行。

气泡细节：白底圆角 + 指向 Tom 的小三角（像微信对话框）、两层极淡投影做出
"浮起来"的层次、三角无缝、四边留白 3px、宽度自适应 96–226px。
进度条嵌在气泡底部，颜色随进度变暖（蓝→青→绿→金）。

高清无锯齿：Tom 按物理像素渲染（150% DPI 下 64px 逻辑 → 96 物理），
素材做多步超采样降采样 + alpha 羽化 + 边缘去污。

> 默认**关闭**，需右键托盘图标勾选「桌面悬浮窗（Tom）」，之后每次启动自动恢复。

### 3. 完整版 / 动画版

`喝水提醒_完整版/喝水提醒/tray_reminder.py`（6,197 行）
`喝水提醒_动画版/喝水提醒/tray_reminder.py`（5,679 行）

同源的**两条交付线**，动画实现方式不同，**不互相兼容**，各自独立打包。
代码相差 518 行。

经典形态：工作时段 9:00–18:30，目标 2000ml，进度**直接写在任务栏上**
（像网速监控那样），点一下弹菜单记录。到点弹右下角气泡 + 提示音。
首次运行自动设开机自启。

Tom 表情 5 状态：`stage1_thirsty`（口渴）→ `stage2_want`（想喝）→
`stage3_half`（过半）→ `stage4_bliss`（达标）+ `sleep`（休息）。

`tom_assets/` 下有 `pkg` 与 `drink` 两个子文件夹，打包时一并嵌入 exe。

---

## 📦 成品 exe（GitHub Releases）

exe **不进 git**（约 85 MB 的 build/dist 产物），通过 Releases 分发：

<https://github.com/Evefeis/water-reminder/releases>

| Tag | 附件 | 大小 | 状态 |
|---|---|---:|---|
| [`v3.2.0`](notes/v3.2.0.md) | `WaterReminder-v3.2.0.exe` | 35.7 MB | **正式** |
| [`float`](notes/float.md) | `WaterReminder-Float.exe` | 21.1 MB | **正式** |
| [`full`](notes/full.md) | `WaterReminder-Full.exe` | 18.1 MB | 预发布 |
| [`animated`](notes/animated.md) | `WaterReminder-Animated.exe` | 18.1 MB | 预发布 |

标「预发布」的两条与正式版功能重叠，留作回溯。

> **附件名为何是英文**：GitHub 会**静默拒绝**非 ASCII 的附件名
> （PATCH 返回 200、无报错，但 `name` 不变），故用英文名。
> 各 Release 说明里写明了对应的本地中文文件名。
>
> **仓库为 private**：未登录时下载链接返回 404，属正常现象。
> 已验证 v3.2.0 下载 MD5 与本地一致（`f8faa2cc...`，37,484,034 字节）。

### 发布新版本

```bash
# 1. 在 release/notes/ 写说明（沿用现有格式）
# 2. 打包 exe
# 3. 在 publish.py 的 MILESTONES 加一行：
#    (tag, 显示名, 说明文件, [(本地exe, 上传名)], 是否预发布)
# 4. 运行：
export GITHUB_TOKEN=ghp_你的token
python release/publish.py
```

脚本自动建 tag（指向当前 HEAD）、建 Release、传附件。
`--tag-only` 参数可只建条目不传文件。

> **凭据说明**：SSH 密钥只能做 git 推送，**上传附件必须用 Personal Access Token**
> （<https://github.com/settings/tokens/new>，勾 `repo`）。

---

## 目录速查

| 路径 | 内容 |
|---|---|
| `tray_reminder_v3.2/tray_reminder_v3/` | **v3.2.0 结构化包**（推荐） |
| `tray_reminder_v2.py` | 悬浮版源码 |
| `喝水提醒_完整版/喝水提醒/` | 完整版（脚本 + 打包 + 素材） |
| `喝水提醒_动画版/喝水提醒/` | 动画版（脚本 + 打包 + 素材） |
| `tray_reminder_v3_hark/` | hark 画风版 |
| `tray_reminder_v3_muse/` | muse 画风版 |
| `tom_assets/` | 成品动画素材（**运行依赖**） |
| `_anim2_frames/` `_anim2_sorted/` `_anim_frames/` | AI 生成的逐帧序列，**美术调优参考，保留** |
| `_kettle_src/` | 水壶图层源文件 |
| `release/` | 版本迭代史与发布脚本 |

### 动画素材是运行依赖

`tom_assets/` 下的 5 张 PNG 会被打进 exe。`.gitignore` 已用白名单保住
各版本的 `tom_assets` 目录——**改规则时别误伤**。缺失时程序会退回纯文字显示。

---

## ⚠️ 注意事项

### 源码保持 CRLF

已设 `core.autocrlf=false`，**不要改成 true**。`.bat` 尤其注意——
非 CRLF 会让 cmd 错位读行、报一堆 `'xxx' 不是内部或外部命令`：

```python
b = open(p, 'rb').read().replace(b'\r\n', b'\n').replace(b'\n', b'\r\n')
open(p, 'wb').write(b)
```

### `*.bat` 里的中文要加引号

`echo` 后直接跟中文全角标点（`：` `，`），cmd 会把整行当命令执行。
**所有输出语句一律写成 `echo "内容"`。**

### 根目录比较杂

根目录堆了 8 个 `*_test*.py` / `*_probe*.py` 验证脚本和几十张 `_shot_*.png`
调试截图。它们**有意保留**在 git 里——是美术调优的参考依据。

# 喝水提醒 v3.0.1 · Tauri 线（灵动桌面萌宠版）

**发布日期**：2026-10-15（补丁）
**产物**：`WaterReminder-v3.exe`（6.9 MB / 7,178,240 字节，onefile）
**本地路径**：`D:\antigravity\喝水提醒_v3.exe`
**源码分支**：`v3-tauri`｜**提交**：`509e5b0`
**产品版本**：2.0.1（PE `ProductVersion` 与 `Cargo.toml` / `tauri.conf.json` 一致）

**Windows 单文件，双击即用。**

---

## 本次更新：修复进度胶囊边缘残留

**问题**：Tom 喝水后缩回屏幕边缘时，**进度胶囊不会跟着隐藏**，
会在屏幕边缘留下一小块残影。

**原因**：胶囊的显示状态（`chip-visible` / `chip-hidden`）只在喝水动作里被切换，
但 **Tom 缩回的三条路径**（左侧贴边吸附、右侧贴边吸附、`tuckIn` 缩回）都漏了同步隐藏。

**修复**：在 `ui/float.js` 的这三条路径上各补两行——

```js
progressChip.classList.remove('chip-visible');
progressChip.classList.add('chip-hidden');
```

| 路径 | 函数 |
|---|---|
| 靠左贴边缩回 | `checkEdgeSnap()` 左分支 |
| 靠右贴边缩回 | `checkEdgeSnap()` 右分支 |
| 主动缩回 | `tuckIn()` |

改动量：`ui/float.js` **+8 行**，无其他文件改动。

---

## 这是什么

基于 **Tauri 2 × Rust × Web 前端** 的桌面萌宠喝水提醒助手。
告别传统弹窗通知，让 Tom 以轻巧的微交互陪伴你的工作与补水节奏。

### 核心特性

1. **经典 Tom 探头表情包 & 屏幕边缘吸附**
   - 左右贴边吸附：拖至屏幕边缘（≤50px）自动吸附入驻
   - 0 缝隙贴紧边框：右边缘贴边自动水平翻转镜像
   - 悬停灵动探头：鼠标悬停时 Tom 探出小脑瓜，移走后延时缩回

2. **情绪多态微交互（摸摸头）**
   - 单击摸头：软糖果冻般的挤压回弹，头顶飘出爱心、星星、爪印粒子
   - 拟声反馈：Web Audio API 纯代码合成叮咚铃音与气泡声（**0KB 额外体积**）
   - 情绪对话：按喝水进度反馈渴了、想喝、喝饱满足或午休打盹

3. **长按正弦波浪注水槽**
   - 长按蓄水（>700ms）唤出舒缓波浪流体注入槽
   - 音阶升调音效，刻度实时递增
   - 松手即记，Tom 欢快点头

4. **喝水全景展示 & 优雅缩回**
   - 无论右键菜单、按住倒水还是快捷键，Tom 都**先完整滑出屏幕边缘**再展示动效
   - 喝完伴随满足表情与飘字，片刻后平滑缩回

5. **左侧半透明磨砂气泡胶囊菜单**
   - 紧贴 Tom 正左侧，淡入呼出
   - 支持 10/20/30/50ml 快速补水、一键查看今日曲线与自定义设置

---

## 📦 关于这个 Release

| 项 | 值 |
|---|---|
| 技术栈 | **Tauri 2 + Rust + Web 前端** |
| 产品版本 | **2.0.1** |
| 附件 | `WaterReminder-v3.exe`（7,178,240 字节，MD5 `e7487763...`） |
| 源码分支 | `v3-tauri` |
| 运行时依赖 | **WebView2**（Windows 10/11 一般已预装） |

> ⚠️ **Tauri 线与 Python 线是两条独立技术线，代码不通用。**
> Python 线在 `main` 分支（`tkinter` + `pystray`，单文件 exe 零依赖）。
> **请勿互相合并**——2026-10-12 曾因合并导致 Python 线 587 个文件被连带删除。

### 自己构建（可选）

```bash
# 前置：Rust 工具链 https://rustup.rs/ + Node.js + Visual Studio Build Tools
git clone -b v3-tauri git@github.com:Evefeis/water-reminder.git
cd water-reminder/src-tauri
cargo tauri build
```

产物在 `src-tauri/target/release/`。

### 与 Python 线的能力对照

| | Tauri 线（本版） | Python 线（`main`） |
|---|---|---|
| 体积 | **6.9 MB** | 17–20 MB |
| 动效 | 果冻回弹、粒子、Web Audio 合成音 | 简单动效 + 系统通知音 |
| 屏幕边缘吸附 | ✅ | ❌ |
| 悬停探头 | ✅ | ❌ |
| 长按正弦波浪注水 | ✅ | 按住倒水（较简单） |
| 磨砂气泡菜单 | ✅ | 系统菜单 |
| 三段升级提醒 | ❌ | ✅（完整版7 起） |
| 统计 / 日历 / CSV 导出 | ❌ | ✅ |
| 分发方式 | 单文件 exe（需 WebView2） | 单文件 exe（零依赖） |
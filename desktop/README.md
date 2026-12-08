# narciFarm Desktop (Electron)

基于 Electron 与 Stitch Obsidian Telemetry Cockpit 设计语言构建的桌面控制台客户端，复用根目录 Python FastAPI 后端与重构后的 WebUI。

## 功能特性

- **无边框原生标题栏**：自定义拖拽栏、窗口置顶、最小化/最大化/关闭，以及本地截图/报告目录一键直达。
- **双模式启动台**：
  - **本地托管服务**：自动探测本机端口；若服务未启动则自动拉起 `py -3 -m uvicorn narci.main:app`，并在退出桌面端时自动清理子进程，同时在右侧展示实时引导日志。
  - **远程中心连接**：输入团队/机房的 narciFarm 中心 URL，保存历史节点并一键接入。
- **多屏独立设备窗口**：在「设备总览」卡片或悬浮投屏条点击「独立窗口」，可将任意安卓设备弹出为系统级 `BrowserWindow`（支持窗口置顶与多显示器平铺）。
- **系统托盘**：托盘菜单支持显示主窗口、切换服务器、快速打开 `captures/` / `reports/` 目录与退出程序。

## 本地运行

前置条件：Node.js 18+，且项目根目录已完成 Python 依赖安装（`py -3 -m pip install -r requirements.txt`）。

```bash
cd desktop
npm install
npm start
```

## 打包 Windows 安装包

```bash
cd desktop
npm run build:win
```

产物输出在 `desktop/dist/`。

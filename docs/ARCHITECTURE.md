# Kith Desktop · 架构与目录结构

安卓端在另一个仓库（两边存档互通）：https://github.com/wan101218/kith-android
安卓端的架构文档见该仓库 `docs/ARCHITECTURE.md`，本文与它对应。

---

## 总体形态

三种运行形态，同一份代码：

| 形态 | 组成 | 说明 |
|---|---|---|
| 开发 | `python server/main.py 19287` + 浏览器 | 界面跑在浏览器里 |
| 便携 | `app/Kith.exe` + 旁置 web/assets/server | pythonw 拉起服务端 |
| 安装 | 安装目录 `Kith.exe` + `resources/{kith-server.exe, web, assets}` | Electron 主进程拉起 PyInstaller 冻结的服务端，等服务 ping 通再开原生窗口；数据在 `%APPDATA%/Kith/data` |

Electron 主进程（`app-src/main.js`）职责：拉起本地服务 → 原生独立窗口 →
生命周期绑定（单实例锁、服务崩了重拉、关窗即完全退出）。
GPU：本机 Chromium 沙箱起不来，默认 `no-sandbox` + 软件渲染，
`data/gpu-mode.txt` 可覆盖。

---

## 目录结构

```
server/       Python 后端：零依赖标准库 HTTP 服务（无第三方依赖）
web/          原生 HTML/CSS/JS 前端（没有框架，没有构建步骤）
app-src/      Electron 主进程源码（main.js / package.json）
app/          装配好的便携版运行时（Kith.exe），体积大，不入库
installer/    electron-builder 工程，产出 NSIS 安装包 Kith-Setup-<版本>.exe
assets/       模型目录快照 model_catalog.json
tools/        构建与诊断脚本（.lnk 生成器、GPU 矩阵测试、打包装配）
docs/         截图与文档
data/         用户数据（API Key、会话、日志），不入库
```

---

## server/ 模块（与安卓端逐模块同构）

| 模块 | 职责 |
|---|---|
| `main.py` | 服务入口：标准库 `http.server`，REST API（仅本机回环，保护密钥）、静态托管、版本号 |
| `store.py` | 社会仓储：每个社会一个独立文件夹物理隔离，JSON 与安卓端逐字段兼容 |
| `aigc.py` | AIGC 梳理模式：独立存档 + 画布工作流后端；本机网关（ciyue）下对话 / 生图 / 生视频三路共用一份配置，全局串行队列 |
| `engine.py` | AI 引擎：与安卓端 ImportanceScorer / ModelResolver / NarratorEngine / CharacterAgent 同构（融合打分） |
| `llm.py` | OpenAI 兼容对话客户端（流式/非流式/多模态），与安卓端 `LlmClient.kt` 同构；含 Anthropic 头适配 |
| `chat_protocol.py` | Human Chat Protocol 解析器，与安卓端 `ChatProtocol.kt` 行为一致 |
| `vision.py` | 视觉桥接（GLM-4V）+ 文生图客户端，对应安卓端 VisionBridge / ImageGenClient |
| `guard.py` | 旁白输出体检 |
| `catalog.py` | 模型目录：三层数据（在线刷新缓存 > 内置快照），价格分位划分档位 |
| `vendors.py` | 厂商注册表：品牌色磁贴 + 字母徽记 + 默认 baseUrl + 别名归一化 |
| `settings.py` | 全局设置（跨社会共享），字段与安卓端 SettingsSnapshot 兼容，存 `data/settings.json` |
| `templates.py` | 内置模板（BG/BL/GL/BZ 走向、标签、题材）与安卓端同文 |
| `prompts.py` | Prompt 构造，与安卓端 `Prompts.kt` 同文同构 |
| `importer.py` | 人物文件导入解析（与安卓端 CharacterImporter 同构） |
| `kcore.py` | 短 id / 稳定哈希 / 时间格式化，与安卓端 `Ids.kt` 完全同构 |
| `stickers.py` | 表情包三级匹配 + 系统 emoji 表 |
| `sync_page.html` | 同步桥页面：安卓端 WebView 加载，走 `/api/sync` 导入导出存档 |

---

## 安装包构建

```bash
# 1. 冻结服务端（PyInstaller，产物 build_install/kith-server.exe）
pyinstaller --onefile --name kith-server \
    --distpath build_install --workpath build_tmp --specpath build_tmp \
    --add-data "server/sync_page.html;." server/main.py

# 2. 装配资源 + 打 NSIS 安装包（产物 installer/dist/）
cd installer
npm install
npm run dist      # = python ../tools/prepare_installer.py && electron-builder
```

`prepare_installer.py` 只复制：kith-server.exe、kith.ico、web/、assets/、
sync_page.html——仓库里不存任何构建产物，重产物一律走 GitHub Releases。

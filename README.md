# 雷霆战机助手 (`leiting-assistant`)

面向 **Windows + MuMu 模拟器 12** 的《雷霆战机：集结》安卓 APP 自动化助手，基于 **MaaFramework v5 + Python AgentServer + MFAAvalonia GUI** 构建。

## 核心特点

- **不死板的状态机架构**：基于 MaaFramework v5 Pipeline（`next` + `[JumpBack]` + `on_error`），配合统一页面路由器与全局弹窗兜底（公告、赛事弹窗、奖励结算、网络重连、背包已满），告别线性脚本“一遇弹窗就全崩”。
- **OCR 优先，极抗版本更新**：文字按钮全部优先走内置 PaddleOCR 定位，仅对无字图标使用极少量 `720×1280` 原生模板。
- **真正后台静默运行**：直连 MuMu 12 后台截图（`nemu_ipc` 毫秒级）与后台触控，不占用键鼠，可最小化挂机。
- **原生现代化 GUI（MFAAvalonia）**：支持任务分组勾选、一键切换预设（全自动 VIP 日常 / 零氪纯白嫖 / 仅扫荡清体 / 深空挂机）、单任务参数调节、定时启停模拟器与消息推送。
- **严谨的资产安全护栏**：买体力、超限 200 钻 MAX 试用、40 钻复活全部经过 Python `SafetyGuard` 双帧精确 OCR 校验与全局钻石预算上限保护；仓库出售默认关闭。
- **可进化的实时战斗辅助**：在 MuMu 毫秒级截帧能力上构建 `CombatPilot` 状态机（护盾优先级、BOSS/低血量爆弹保留、动态躲避与技能释放），不局限在旧版“1 秒点一次”的死节奏。

## 目录结构

```text
leiting-assistant/
├── assets/
│   ├── interface.json                 # Project Interface V2（MFAAvalonia 入口配置）
│   └── resource/
│       ├── pipeline/                  # 模块化声明式任务流水线（00~99）
│       ├── image/                     # 720×1280 必要图标模板
│       └── model/ocr/                 # PaddleOCR 模型目录
├── agent/                             # Python AgentServer（自定义识别与复杂业务动作）
│   ├── main.py                        # Agent 启动入口
│   ├── core/                          # 安全护栏、OCR解析、会话账本、Webhook通知
│   ├── recognitions/                  # 钻石价格、巡航方程打分、战斗HUD感知
│   └── actions/                       # 护栏扣钻、动态扫荡、超限调度、战斗飞行员、战报推送
├── tools/
│   ├── check_project.py               # 一键校验 Schema + 节点图完整性 + Agent注册
│   ├── mumu_probe.py                  # Windows + MuMu 12 一键环境体检与查包名
│   ├── capture_kit.py                 # 实机 720×1280 快速采图与归档工具
│   └── setup_windows.ps1              # Windows 一键初始化脚本
├── docs/
│   ├── ARCHITECTURE.md                # 系统架构与扩展指南
│   └── HOME_SETUP_CHECKLIST.md        # 回家后 10 分钟接入清单
└── tests/                             # 单元测试与项目完整性验证
```

## 快速开始

### 1. 在 Windows 电脑上初始化（回家后执行）

详细步骤请直接对照 [docs/HOME_SETUP_CHECKLIST.md](docs/HOME_SETUP_CHECKLIST.md)。简明命令：

```powershell
# 1) 初始化 Python 环境与依赖（需要 Python 3.11+ 或 uv）
.\tools\setup_windows.ps1

# 2) 打开 MuMu 12（竖屏 720x1280, DPI 240）并启动游戏，一键体检连接与包名
.\.venv\Scripts\python.exe tools\mumu_probe.py

# 3) 交互式采集关键页面原生 720x1280 截图，用于最终标定
.\.venv\Scripts\python.exe tools\capture_kit.py
```

### 2. 开发校验与单元测试（Mac / Windows 通用）

```bash
uv venv .venv --python 3.12
uv pip install --python .venv/bin/python -e ".[dev]"

# 校验 interface.json + 所有 pipeline JSON Schema + 引用与 Agent 注册完整性
.venv/bin/python tools/check_project.py

# 运行全部单元测试
.venv/bin/python -m pytest -q
```

### 3. 配合 MFAAvalonia 使用

1. 从 GitHub Releases 下载 Windows 版 **MFAAvalonia**。
2. 将本项目 `assets/interface.json`、`assets/resource/` 与 `agent/` 放到 MFAAvalonia 工作目录（或使用 `tools/pack_release.py` 一键组装目录，保证 `interface.json` 与 `resource/`、`agent/` 同级）。
3. 在 MFAAvalonia 中选择「MuMu 模拟器 12」，点击测试连接即可在图形界面勾选任务、应用预设和配置定时执行。

## 免责声明

本项目仅供学习与个人日常减负研究使用。请遵守游戏服务条款，合理控制挂机频率，谨慎开启任何涉及钻石消费或物品出售的选项。

# leiting-assistant 项目记忆

## 项目定位与目标环境

- **目标游戏**：《雷霆战机：集结》安卓独立 APP（已确认与微信小游戏数据互通，且支持手机微信扫码授权登录，无需在模拟器内登录微信）。
- **目标平台**：家里 Windows 电脑 + MuMu 模拟器 12（免费版），推荐锁定竖屏 `720×1280`、`DPI 240`、`60 FPS`，开启 ADB 与 MuMu 原生渲染接口（`nemu_ipc`）。
- **技术栈**：MaaFramework v5（`maafw` Python AgentServer）+ 声明式 JSON Pipeline + MFAAvalonia 通用 GUI。
- **与旧项目的关系**：旧项目 `../lei-ting-zhan-ji-daily-auto` 为 Mac/Win 微信小游戏窗口脚本，本项目为全新重构，不依赖旧项目运行时，只吸取其已验证过的业务规则（如 VIP 免广告、英雄战神材料全清、超限四站 9/12、200 钻 MAX 双帧确认、40 钻复活限制、深空受击流方程优先级）。

## 目标环境实测记录（2026-11-25）

- **家用 Windows 主机**：`THQD`（`thqd\hqd`，局域网 IP `192.168.31.157`，SSH 已通，`uv 0.7.9` 与 `git` 已装，盘符为 `C:` / `D:` / `H:`，无 `E:` 盘）。
- **Windows 部署路径**：`H:\GameScripts\leiting-assistant`（含 `.venv`、`assets\resource\model\ocr\` 中文 PP-OCRv5 模型、`mfa\MFAAvalonia.exe` v2.16.6）。
- **MuMu 模拟器 12（v5 / Android 15.0 / RTX 5060 Ti）**：
  - 安装目录：`H:\Game Files\Netease\MuMu Player 12`
  - ADB 路径：`H:\Game Files\Netease\MuMu Player 12\nx_main\adb.exe`
  - ADB 端口：`127.0.0.1:16384`
  - Root：`false`（安全关闭）
  - 分辨率：`1080×1920`（9:16 竖屏，`DPI 480`，MaaFramework `display_short_side: 720` 自动无损等比缩放至 `720×1280`）
- **实测游戏包名与入口 Activity**：`com.a5game.ltzj.jj/com.cocos.game.AppActivity`（官方安卓独立 APP）。

## 实机验证记录（2026-11-25 全部核心模块已实机验证）

- [x] **全局页面路由 & 弹窗拦截**：自动关闭赛事弹窗（无尽限时小组赛/无尽争霸赛 `稍后参与`）、悬停大宝箱（`treasure_chest_tap.png`）、奖励确认（`恭喜获得`）、通用蓝 `×` 关闭（`popup_close_x.png`）。
- [x] **仓库维护 & 满包自救**：`Task_WarehouseMaintain` 实机跑通「背包 -> 经验合成（魔方+残骸，6 轮）」与「改造 -> 自动合成（白/绿装，2 轮，含带空格「确 认」弹窗处理）」；扫荡遇满包可现场经验合成后无缝续扫。
- [x] **商城 & 星际探索**：自动领完商城免费资源（`免费(1/2/5)`）、每日免费礼包、星际探索收益与快速探索。
- [x] **体力获取 & 好友收赠**：领完 VIP 免广告体力 + 双帧护栏买体力（带前后次数核对）；好友 `一键收赠`（OCR 容错 `收赠|一键`）实机成功收取好友体力（体力 `710 -> 859`）。
- [x] **免费夺宝**：自动开免费宝箱、点开大宝箱领装备、切转盘后先关掉「自动转盘」再抽每日首次免费。
- [x] **英雄材料动态扫荡**：已修复 `扫荡完成 / CONGRATULATIONS` 半透明遮罩（先领 VIP 双倍奖励，再点底部空白 `(360, 1080)` 彻底关遮罩），实机多轮连续清扫。
- [x] **三大活动关卡 & BOSS 模式**：活动关卡直接识别三张卡片状态栏与亮橙扫荡按钮（实机清完 `陨石陷阱` / `激光迷宫` 并跳过关闭日的 `导弹猎场`）；BOSS 模式支持 `噩梦`（`是否使用门票x1进行扫荡？ 确 认`）与 `极难/普通` 多倍扫荡弹窗（`扫荡-<BOSS名> / 扫 荡`），实机清完当日 4 张门票。
- [x] **四星座超限模式**：从超限总览直读每站 `完成挑战: X/12`，跳过已 `挑战成功` 关卡，先打免费普通挑战再按需双帧 200 钻 MAX 试用（校准 `price_roi=[500,915,175,75]`），实机打赢天龙座第 1/2 关（`0/12 -> 2/12`）。
- [x] **星域巡航 & 深空巡航**：`find_cruise_targets_bgr` 通过「红骷髅 + 下方青蓝底座」过滤紫盾 BOSS 角纹假阳性，支持「惊弦方案异常 -> 继续战斗」弹窗，实机打赢 2 个红骷髅节点并在战后自动完成「选择增益方程」三选一后干净返回首页。
- [x] **无尽模式（仅好友竞赛）**：按用户要求**不打 PVP / 不进世界竞赛**，仅走 `无尽排行 -> 好友竞赛 -> 选择机友(出击) -> 战前准备(优先VIP闪击，用尽自动出击)` + 带 HUD 确认护栏的视觉战斗辅助（杜绝在大厅空点）。
- [x] **邮箱 / 活跃度 / 首页奖励 / 战报**：自动领取补偿邮件、活跃战令/任务与 VIP 日常奖励，输出 `runtime\last_report.json` 与离线图文战报 `runtime\last_report.html`。

## 2026-11-27 深度审计与实机加固记录

- **视觉实效审计与图文战报（`agent/core/audit_logger.py` + `session_reporter.py`）**：
  - 每个任务开始/结束自动保存轻量对照图至 `runtime\audit\<run_id>\`，并实时解析顶部状态栏 `体力 / 金币 / 钻石`（ROI `[40,8,175,50]` / `[230,8,165,50]` / `[415,8,160,50]`）计算净变化；
  - 终态优先级保护防止通用 `task_completed` 覆盖 `skipped/incomplete/warning/failed`，中途超时未收尾的任务在 `flush_summary` 时诚实标记为 `failed`；
  - 每次运行结束自动生成 `runtime\last_report.json` 与可双击离线查看的 `runtime\last_report.html`（含前后对比图、资源净变动、扣钻账本、真实动作计数）。
- **本轮从实机日志与前后截图彻底根除的关键缺陷**：
  1. `00_common_router.json` `Session_InitConfig.diamond_budget` 默认改为 `5000`（修复 MFAAvalonia 未手动修改全局输入框时沿用 `0` 预算导致无法买体力/MAX）。
  2. 冷启动链路校准：`我知道了` 开屏公告、`点击立即启航` 标题页、`累计登录` `领取奖励` + `已领取` 白 `×` `(678, 191)`、`Popup_RewardClaim` 精确匹配 `^领\s*取$` 避免误点 `已领取`。
  3. 寻宝悬浮蓝银普通宝箱模板 `treasure_chest_blue_tap.png` 补齐并与 `treasure_chest_tap.png` 共同加入全局 `Popup_TreasureChestTap` 兜底。
  4. **BOSS 多倍扫荡防溢出扣钻护栏**：发现免费门票仅剩 1 张时游戏弹窗默认填满 6 次（溢出部分自动扣钻），已在 `_clamp_boss_modal_to_free_tickets` 中强制点击蓝减号 `(226, 761)` 压至 `≤ 当前免费门票数`，且通用扫荡/战队弹窗遇「钻石/购买/花费」一律取消。
  5. 活动关卡多倍扫荡弹窗（`扫荡-陨石陷阱/激光迷宫/导弹猎场`）与发光字 `扫荡完成` OCR 变体（`扫流完成/狂蒜完成`）全面兼容。
  6. 新增 `LtTeamDailyAction`：完整执行战队 3/3 金币捐献 + BOSS 征讨（兼容 `BOSS征过` OCR 误识；今日伤害=0 时先实打建立记录再扫荡，自动领取 15M/30M/50M 伤害宝箱）。
  7. 超限模式：识别未来日期锁关（`开启时间` ROI `[30,480,660,760]`）、延长战后飞离结算等待至 22s、兼容 `稻限模式` 总览页误识、按必需词条计算 MAX 护栏置信度（忽略背景图标噪点），买完 200 钻 MAX 后自动点弹窗内「挑战」`(360, 800)` 开战且防重复扣钻。
  8. 战斗辅助与无尽好友模式：修复复活关闭蓝 `×` 精确坐标 `(614, 558)`、新增**顶部黄血条像素护栏**杜绝满屏弹幕误判「失败」提前退战、补齐超时暂停 `|| (48, 34)` -> `立即结算` 安全退战并等回大厅、自动确认好友闪击前提示弹窗。
  9. **BOSS 模式仅扫最高两档（2026-11-27 晚追加）**：`classify_boss_tier` 严格过滤仅放行最高档 **`噩梦`**（每周 1 次，标题 `噩梦/恶梦` 或状态栏 `本周剩余`）与次高档 **`极难`**（每日可扫），进入站点默认从「简单」左切优先直达 `噩梦 -> 极难`（若不环绕自动右切兜底），一律跳过 `困难/普通/简单` 不耗门票。
  10. **无尽好友模式战前准备全流程（2026-11-27 晚追加并实机验证）**：
      - **装备预设与本周超频自动换装**：默认 `equip_overclock`，自动检测「本周超频装备」下 4 槽 `未装备` 状态与 `超频分数加成`，打开 `预设方案` 逐槽点击并扫描装备选单里的金色 **`超频装备`** 标识（按等级降序取最高阶）点击同行 `装备` 后 `保存预设`（已实机验证 `0% -> +240%` 一次换齐 4 件，二次运行识别已满 `+240%` 秒跳）；亦支持 `keep_on` / `import_warehouse` / `off`；
      - **战前道具买齐 6 个 + 祝福**：自动核对各道具左上黄色数量角标（`has_yellow_owned_badge_bgr` + 宽边距 OCR `[20, ty-24, 118, 78]`，有角标读不清时保守跳过防误买）与底部金字祝福条（`has_active_blessing_banner_bgr`），缺口通过「批量购买」弹窗（默认 10 / 点 `-10` 降为 1）买齐至 ≥ 6，钻石道具（炽焰冲击 20 钻 / 高能爆弹 10 钻）强制双帧价格护栏并计入全局预算；
      - **最多 6 次 VIP 闪击**：优先点击 `闪击`，精准识别 `今日好友竞赛已无闪击次数` 提示，支持仅闪击用尽即停（默认）或闪击后继续单次好友实战；实机两轮验证首轮买齐全部缺口道具 + 祝福、次轮 0 钻 0 金币幂等跳过。

## 2026-11-28 MCP 服务（供 Windows `dsh` 调用）与 RTX 5060 Ti YOLO11n 实时弹幕避弹

- **Windows `dsh`（DeepSeek Harness, `@deepseek-ai/dsh-desktop`）MCP 集成**：
  - 核心实现：`agent/mcp_server.py` + `tools/run_mcp_server.py`，支持 `mcp 2.3.0`（`MCPServer`）与 `1.x`（`FastMCP`），`Streamable HTTP` 监听 **`http://127.0.0.1:8771/mcp`**（另提供 `/health` 探针，避开用户已有 `m7a` 的 `8770` 端口）。
  - **Session 1 交互桌面守护任务**：`tools/mcp/install_mcp_task.ps1` 已注册 Windows 计划任务 **`LeitingAssistantMcp`**（`LogonType Interactive`，运行在 **Session 1**）。关键踩坑：MuMu 12 `mumu_ipc` 在交互桌面 Session 1 可达 **60~70 FPS 无损全彩**，但在 SSH Session 0 返回纯黑帧；`agent/combat/mumu_fast_io.py` 已内置首帧亮度检测自动回退无损 `RawWithGzip`。
  - **13 个 MCP 工具**：
    - 高阶异步流水线：`list_tasks`、`start_task`、`get_job_status`、`cancel_job`、`get_last_report`；
    - 视觉看屏与原子救场：`get_screen`（返回顶部资源栏含满体力/分段体力、全屏 OCR 坐标、压缩 JPEG `ImageContent`）、`tap`、`swipe`、`click_text`（采用 `filtered_results` 精确匹配）、`ensure_home`（全原子点击默认开启服务端防误扣钻护栏 + 单实例互斥锁）；
    - GPU 实时战斗与增训：`start_yolo_combat`（Session 1 常驻热模型后台预热，`<50ms` 秒启不冷重启子进程）、`get_combat_telemetry`、`record_combat_frames`。
  - **`dsh` 挂载片段**：见 `tools/mcp/dsh_cordis_snippet.yml`（可追加至 `C:\Users\HQD\.dsh\profiles\desktop\cordis.patch.yml` 或 `headless\cordis.patch.yml`）。
  - **MaaFramework v5 进程模式隔离经验**：同一 Python 进程内严禁在调用 `AdbController` 的主进程中 `import maa.agent.agent_server`（会永久切到 `MaaAgentServer.dll` 导致 `Not implement this API`）；`AgentServer` 仅由子进程 `agent/main.py` 独占加载。
- **RTX 5060 Ti 16GB 定制 YOLO11n 实时弹幕识别与自动避弹**：
  - 环境依赖：`.venv` 已部署 `torch 2.11.0+cu128`（验证 Blackwell `sm_120` CUDA 正常）、`ultralytics 8.4.220`、`opencv-python-headless`、`mcp 2.3.0`。
  - 6 类检测目标：`0:player_core`、`1:enemy_bullet`、`2:enemy_laser`、`3:enemy`、`4:powerup`、`5:gem`。
  - 数据集与自动标注：`agent/combat/auto_labeler.py`（自采样 56×56 靶心模板 `±1px` 锁定战机判定核心、高饱和品红圆弹+炽焰针弹+双色增益圆环+BOSS 本体边缘提取+剔除星云假阳性），从超限模式免费 BOSS 实战采集 421 帧（`358 train / 63 val`），60 轮 RTX 5060 Ti 训练产出 **`models/leiting_yolo11n.pt`（5.5 MB）**（同步打包进 `mfa\models\`）。
  - 验证指标：`player_core mAP50=0.840`、`enemy_laser mAP50=0.861`、`powerup mAP50=0.616`，端到端实测单帧推理 `~14.5ms`。
  - 毫秒级多指持续拖拽与向量化避弹：`agent/combat/mumu_fast_io.py` 直连 `external_renderer_ipc.dll`（`nemu_input_event_finger_touch_down/up`，`<1ms` 彻底消除 ADB 250ms 阻塞）+ `agent/combat/dodge_planner.py`（`BulletVelocityTracker` 物理轨迹外推+剔除己方上行火力，`SafetyGridDodgePlanner` 向量化威胁场评分+增益追击+危机自动二指护盾/爆弹）。
  - **实机满局对战验证（2026-11-28 天龙座 BOSS）**：`backend=yolo11n_cuda`、`screencap=mumu_ipc`、`touch=nemu_direct_ipc`，全程 **1,056 帧平均 26.2 FPS（战中峰值 28.0 FPS）、平均推理 14.49 ms/帧**，累计识别敌弹 **1,890 次（单帧最高 25 颗）**、激光 **364 次**、主动走位避弹 **258 次**、追击增益道具 **7 次**、开盾 **2 次** + 保命爆弹 **1 次**，血量从 48% 回满至 100% 并以 **`victory`** 自动结算返回首页（0 钻消耗）。
  - MFAAvalonia GUI 与流水线集成：新增全局选项 `opt_combat_mode`（`yolo_dodge` 默认优先 GPU YOLO / `classic_sweep` 兼容横移）与独立任务 `yolo_auto_combat`（`Task_YoloAutoCombat`）。

### 2026-11-28 下午：一条龙实机修复、AI 编排 MCP（16 工具 + 自动接管守护）、dsh 接入与 GitHub 仓库

- **一条龙三大实机问题根治（`tools\check_project.py` 全过，`pytest` 40 passed / 2 skipped，已同步至 `mfa\`）**：
  1. **星际探索「快速探索」全领与防误点（`assets\resource\pipeline\02_daily_basics.json`）**：识别到 VIP 每日 `5` 次可用次数（前 2 次绿色 `免费领取` + 后 3 次蓝色 `[ad-icon] 领取`），`Interstellar_QuickFreeClaim` 扩展匹配 `免费领取|^领\s*取$|会员免费|会员扫荡|免费探索|特权领取`（ROI `[230, 835, 260, 85]`，`max_hit: 10`）；新增居中弹窗关闭节点 `Interstellar_DismissReward`（ROI `[230, 990, 240, 180]`），避开底层右侧 `领取`（`x≈509`）；`Interstellar_QuickReady` `timeout` 提至 `4000`、`Interstellar_OpenQuickExplore` `max_hit: 2` 并加回跳兜底。实机 5 次全领并自动收尾，已领完状态下重跑亦干净完成。
  2. **钻石买体力与全局配置覆盖修复（`assets\resource\pipeline\00_common_router.json` + `assets\interface.json` + `agent\actions\guarded_purchase.py`）**：定位 MaaFramework v5 `pipeline_override` 会整块替换 `custom_action_param` 而非深度合并键，导致 4 个全局选项共用 `Session_InitConfig` 时后者覆盖前者、且 `opt_buy_stamina_mode` 缺字段擦除 `expected_costs`。已拆分为链式节点 `Session_InitConfig` -> `Session_InitDiamondBudget` -> `Session_InitCombatMode` -> `Session_InitWebhook`，补全 `opt_buy_stamina_mode` 全部配置字段并增加 `ACTION_KIND_DEFAULTS["stamina"]` 兜底。实机验证连续 3 次 50 钻买体力成功（`117 -> 417`，扣 `150` 钻，至 `今日剩余购买次数已为 0` 安全停止）。
  3. **超限「预设原晶失效 -> 继续战斗」弹窗、跨局死锁与 VIP 复活优先（`overlimit_director.py` + `endless_director.py` + `yolo_pilot.py` + `combat_pilot.py` + `yolo_detector.py` + `mumu_fast_io.py`）**：`_click_optional_start_confirm` 扩展至两轮扫描（含免费出击分支与 `yolo_pilot` 战前兜底）；引入进程级单例 `get_shared_yolo_detector()` 与 `_get_shared_nemu_direct_touch()` 消除多场战斗重复加载 CUDA 权重及 `nemu_connect` 句柄泄漏死锁；抽取统一 `handle_revive_popup_with_context()`，优先 VIP 免费/免广告复活，其次受双帧护栏保护的 40 钻复活（经实机截图校准 `price_roi=[210, 585, 300, 145]`、`buy_target=[360, 658]`、蓝 `× (614, 558)`）。
  - **「预设原晶失效」正文误点根治**：实机日志定位弹窗正文「效)，是否以预设方案继续出击？」位于 `[162, 636, 394, 30]`（中心 `359, 651`），此前未锚定的 `继续出击` 正则命中正文死循环；已将全部 6 处战前确认（`overlimit_director`、`yolo_pilot`、`mcp_server`、`endless_director`、`team_daily`、`cruise_director`）收紧为严格整词 `^继\s*续\s*战\s*斗$` + 按钮区 `y>=680`（目标 `[447, 773, 124, 39]`）并加 4 次上限防死循环。
- **MCP 服务升级为 16 个 AI 编排友好工具 + 自动进战接管守护（`agent\mcp_server.py` + `docs\MCP_AI_OPERATOR_GUIDE.md`）**：
  - 新增 `dismiss_popups`（限制裸 `领取` 仅点击居中弹窗 `180<=x<=440, y>=620`，不误点面板右侧按钮）、`set_auto_combat_watcher`、`get_watcher_status`；
  - `tap`、`swipe`、`click_text`、`dismiss_popups` 支持 `return_screen=True` 单轮操作后直接附带最新截图与资源栏解析；修复顶部倒计时与体力合并文本（如 `"1:10 114/120"`）解析；
  - 开启 `set_auto_combat_watcher(enabled=True)` 后，无论是人工点击还是 AI 操纵进入任意战斗（含新活动关卡），后台守护线程均会在 ~1s 内自动触发 RTX 5060 Ti YOLO11n 避弹、护盾/爆弹、VIP 免费复活与战后方程/结算（守护默认关闭以免与 MFAAvalonia 日常冲突，按需开启）；
  - 已将 `mcp-leiting`（`http://127.0.0.1:8771/mcp`, `toolCallTimeoutMs: 600000`）挂载至 Windows `C:\Users\HQD\.dsh\profiles\{web,headless,desktop}\cordis.patch.yml`（均保留 `.yml.bak` 备份，重启 `dsh` 即可使用）。
  - **无窗口守护加固（VBS + 轮转日志）**：`LeitingAssistantMcp` 改用 `wscript.exe //B //Nologo tools\mcp\launch_mcp.vbs` 无黑框拉起 `tools\run_mcp_server.py --log-file runtime\mcp_server.log`（含失败自动重启），彻底避免误关终端窗口导致 `dsh` 连不上 8771。
- **GitHub 公开仓库与双端协作约定**：
  - 公开仓库：`https://github.com/THQDDQHT/leiting-assistant`（`main` 分支）；
  - 后续所有代码改动与实机测试均在 Windows `THQD`（`H:\GameScripts\leiting-assistant`）进行，Mac（`/Users/torchz/myprojects/leiting-assistant`）仅通过 `git pull` 同步源码。

### 2026-11-28 实时接管和日常补齐

- MCP 共 18 个工具。使用 `get_screen` 的独立 ADB 截图与 OCR 观察任务和 YOLO，返回 `frame_id`、`captured_at`、`in_combat_hud`、`image_size` 与 `click_coord_space=[720,1280]`。Windows `dsh` 的 `web`、`headless` 均已实测收到图片，关闭 OCR 后模型仍能读出画面内容。
- `take_control(job_id)` 先写停止标记并请求 Maa 停止，必要时终止 AgentServer 子进程。确认触点已释放后返回新截图。超限实机验证 `afd5dc4` 已点中「继续战斗」按钮并进入战斗，卡住时约 10.6 秒完成兜底接管，继续委托 YOLO 后约 0.8 秒完成协作接管。
- 天龙座右侧「超限挑战」已实机点入。会话确认已有 MAX 试用处于「已激活」，点「挑战」后处理「继续战斗」，交给 YOLO 结算和返回关卡页。本局落败，钻石维持 26057。
- 日常按模块调度。后续 `start_task` 和 `start_yolo_combat` 传首个任务的 `run_id`，按 `job_id` 读战报。单步操作可传 `expect_text` 并取回新帧和变化摘要。运行账本用 SQLite 在 MCP 与 AgentServer 间共用，先预留预算再触控，保留待核实扣钻。
- 无可用 VIP 免费选项时，首档复活 20 钻，第二档 40 钻，第三档放弃。OCR 分别实测读出左侧 20 钻按钮和居中 40 钻按钮。同一超限实战两次扣钻共 60 钻，钻石从 25785 降至 25725，第二次点击返回 HUD。第三档拦截由回归测试覆盖。
- 免费夺宝完成后进入「兑换」，在免费区域确认领取标记并校验星辉恰好增加 1。实机兑换说明已确认每日 1 个免费星辉。当天自动流程进入兑换页，余额 32 且未显示领取标记。待出现标记后核验实际到账。
- 流水线新增 `challenge_endless_group` 和 `challenge_endless_championship`。限时小组赛为 50 人无尽得分榜，已实机确认结算与领奖。领取用户授权的一份结算奖励追加 120 钻。当天活动结束，待下次开放核验报名后的出击入口与好友得分是否计入。争霸赛免费报名，可选择机友并随机匹配后实打无尽，每次模块处理一场。实机已核验胜负得分、星球发奖与淘汰领奖。失败页花体标题偶发识别为「挑站铁败」，同页比分右侧的「败」可与赛事名联合确认。
- 战斗识别同时核对血条区域和左上蓝色战斗标识，避免得分页的黄色体力条阻挡无尽结算。MCP 的 YOLO 可以从已确认的复活或得分画面继续接手。
- 截图保存在 Windows 项目的 `runtime/phase2_evidence/`。星辉与小组赛战报为 `runtime/report_job_175726_857176.html`，争霸赛胜负结算战报分别为 `runtime/report_job_180651_4b3e72.html` 和 `runtime/report_job_181948_91e0f0.html`。Windows 项目检查通过，第一阶段 pytest 47 通过、2 跳过，第二阶段 55 通过、2 跳过。两项跳过需要本地实机活动关卡和无尽战前准备的旧截图。

### 2026-12-04 定时日常与补跑故障根因修复（已实机验证）

- **启动热更新与全局路由**：`01_startup.json` 新增 `Popup_UpdateRestart`（匹配 `重启游戏`，点击 `[297,718,126,38]` 后通过 `Startup_RelaunchAfterUpdate` 重拉起 APP），`Startup_EnterGame` `max_hit` 提至 `8`；`00_common_router.json` 新增 `Popup_AutoWheelStop` 处理 `是否停止自动转盘? -> 停止`。
- **寻宝自动转盘与账本实扣核销**：`SharedSpendLedger.reconcile` / `RuntimeSession.reconcile_spend` 支持按实扣钻石核销 `pending` 预留（为 0 时撤销），避免中途弹窗或接管锁死全天扣钻；`daily_wheel` 识别 `是否停止自动转盘?`（转盘中点 `继续`、退出点 `停止`）、`恭喜获得`（点 `领取`）和 `背包已满`（关 `×` `(654,181)`），退出时自动按顶栏钻石差额/实转次数核销。实机已验证剩余 5 次自动转盘清零并实扣 150 钻精确核销（`pending=0`）。
- **BOSS 四站目标奖励（极难 3 格 / 噩梦 4 格）与扫荡**：
  - `boss_daily.py` 修复空站点第二格触发 `已选择` 滚偏退出，支持噩梦 4 格与金币周常扫荡（`消耗金币 10000`、`本周剩余`），极难切噩梦改用右箭头 `(685,560)`、噩梦切极难用左箭头 `(35,560)`；
  - 实测轮播勾选复选框在滑动后存在 ~20px 回弹偏移（真实中心勾选色为亮黄 `BGR=[0.7,251.4,254.6]`），改为慢速无惯性短距左滑 `(520,685)->(250,685, 850ms)` 并在点击后重读卡名中心 `check_x`；
  - 新增稳态 `_return_to_boss_hub`（且避开 `Panel.find` 要求 `len(hits)==1` 的多命中坑），杜绝退回总览过渡帧早退导致偶数站被跳过。实机验证 `configure_boss_rewards` 四站全绿 `completed`、`sweep_events_and_boss` 扫完当日剩余次数至 `0`。
- **战队征讨 / 无尽预设 / 超限 / 巡航 / 活跃度 / 惊雷入阵**：
  - `combat_pilot.py` 与 `team_daily.py` 补齐首战 `挑战完成 / 确定结算`，并同时兼容新版居中 `快速扫荡`（`扫荡×5` `(359,823)`、下方 `×1668`、右上 `X (654,319)`）与旧版弹窗；
  - `endless_director.py` 在 `导入仓库装备` 后自动确认 `覆盖当前预设 -> 确认`；
  - `05_challenges.json` 放宽 `Overlimit_HubReady` 识别范围与 `限模式` 容错，`overlimit_director.py` 在日常 `daily_stamina_*` 免钻模式下自动走弹窗中间免费 `挑战` `(359,796)`，`mcp_server.py` 原子护栏对超限弹窗免费 `挑战` 与关闭 `X` 精准放行同时死锁底部 `200` 试用栏；
  - `cruise_equation_reco.py` 修复青绿色方程卡色彩判定并剔除空白卡槽，`combat_pilot.py` / `cruise_director.py` 在点击 `继续` 出现 `选择增益方程` 时升级为 `victory`；
  - `daily_panel.py` 活跃度匹配 PP-OCRv5 漏字 `'一?键领取'`，`rotating_events.py` 改为双帧核验 `免费` 档、兼容 `vortex_count` 的 `+`/`×` 与单抽左键 `确定` `(177,1077)`（排除右侧 `再抽1次`）。
- **验证状态**：Mac `check_project.py` 全过 + `pytest` 87 passed；Windows `THQD` `check_project.py` 全过 + `pytest` 85 passed / 2 skipped + `pack_for_mfa.py` 已同步至 `mfa\`。

### 2026-12-06 停用自动换装、7 项日常根因修复与三大零钻玩法上线（已实机验证）

- **用户核心偏好固化（严禁越权养成）**：
  - **彻底删除自动换装**：删除 `equipment_growth.py` 中的 `equip_first_team()`、`todays_targets()` 返回空、停用合成 UP / BOSS UP / 无尽预设覆盖与星辉消费（`equip_preset_mode` 默认全面改为 `"off"`，`boss_daily.run_boss(..., configure_up=False)`）；
  - **`daily_equipment_growth` 重构为「每日快速进阶检查」**：仅扫描 `仓库 -> 背包 -> 快速进阶` 4 个页签（战机/装甲/副武器/僚机），按行内蓝色缩略图像素预过滤（`row_has_blue_thumbnail`、`blue_ratio >= 0.40`）将全检查耗时由 `327s` 压至 `45s`，支持多卡紫装合成预览（`purple_output()` 兼容 `x1 in (326, 272, 218)`）与经验/金币校验；实机核验 4 槽装备（`群星意志+10 / 守月魔殇+7 / 超旋奇点+5 / 集束光刃+5`）0 改动。
- **7 项日常缺陷实机根治**：
  1. **背包满自救与经验合成**：`warehouse_clean._run_exp_synthesis_dialog` 提升至 `max_rounds_per_tab=12`，增加延迟到账轮询 `_wait_and_dismiss_synthesis_receipt` 与合成前可合成检测；`daily_wheel` 遇 `背包已满` 调用 `_resolve_wheel_bag_full()` 现场清理后无缝续转；`daily_full` 顺序将 `warehouse_maintain` 提前至 `daily_treasure_hunt` 之前。
  2. **BOSS 扫荡价格 ROI 防串数**：`boss_daily.read_quote` 收缩 `roi_w=58` 并按黄色体力图标位置动态截断，根除右侧体力 `37` 与钻价 `50` 拼成 `5037` 误判。
  3. **战队征讨弹窗、伤害箱浮窗与等级奖励**：`team_daily` 新增 `_close_quick_sweep_modal_if_open` 校验标题再关 `X (654,319)`；已打绿勾的 15M/30M/50M 伤害箱直接跳过；`_dismiss_team_popups` 优先识别只读物品详情窗（`类型` + `介绍/消耗品`）并点 `(608,274)` 关闭，不误当花钻弹窗阻断 `_claim_level_rewards_modal`；实机验证自动领取 `Lv 10` 征讨奖励（+40 钻）。
  4. **首页「奖励」4 页签全扫与轮换活动防阻断**：新增 `LtClaimHomeRewards` 顺序清领 `日常/任务/成就/活动` 4 页签；`Task_RotatingEvents` 补全奖励弹窗 `[JumpBack]` 与入口清窗；`endless_director` 买祝福后轮询等待淡黑动画退去再检橙色 `闪击`。
  5. **AgentServer 日志与 VIP 免费复活护栏**：`mcp_server.py` 将 `AgentServer` 子进程 stdout/stderr 重定向至 `runtime/agent_server.log`；原子防扣钻护栏精准放行右侧 VIP 免费复活（`441..625, 620..690`，无数字/钻石/购买）。
  6. **MaaFramework v5 句柄失效根因确认**：日志定位二次访问 `context.tasker.controller`（如 `Panel(context)` 内部重取）会导致旧代理句柄 `controller not found [controller_id=]` 并永久卡死 IPC；已在 `daily_panel.Panel(context, controller=None)`、`equipment_growth`、`quick_evolution` 全链路单句柄透传。
  7. **深空巡航单轮预算收敛**：`06_cruise.json` 调优为 `max_nodes_per_run=8`、`battle_timeout_seconds=300`、`allow_40_diamond_revive=false`。
- **新增 3 个严格零钻日常玩法模块（均已在 `TASK_ENTRY_MAP` / `interface.json` / `05_challenges.json` 注册）**：
  - `challenge_void_rift`（**虚空裂隙**，`agent/actions/void_rift_director.py`）：双帧护栏领取 `秘钥工坊` 每日免费礼包（`10 钻 + 5 限时密钥`，实机成功清红点）+ `虚空讨伐` 限时匹配（超时安全退出）+ `裂隙远征令` 免费任务（严禁 98 元解锁）。
  - `challenge_star_tower`（**逐星长阶**，`agent/actions/star_tower_director.py`）：领取每日免费 `×5` 逐星信标（实机 `94→99` 清红点）+ `yolo_pilot` 自动消除开局「本关特性 / 点击任意区域开始游戏」暗化遮罩 + GPU YOLO 实打（实测 `21.2 FPS`），仅允许 VIP 免费复活，战败自动返还信标并安全停手。
  - `challenge_evil_arena`（**全员恶人竞技场**，`agent/actions/evil_arena_director.py`）：从首页右上角展开活动横幅进入（兼容 `全员怒/全员惑/全领恶人/诸之战`）；大厅判定改用正楷锚点（`战神之力/本期最高/自由匹配/锁定战力`）防花体字漏判；支持「预设装备失效 -> 继续战斗」、PVP 双人 HUD（含 `Lv0~Lv9/VS`）实时 GPU YOLO 避弹、`0.65s` 周期监测并优先于结算触发 2 次免费复活（`免费复活 (495,830)`，0 钻）；顶部标题 `[100,15,520,130]` 准确区分 `选择复仇方程`（T0 首选 `恶魔契约` > `残军首领` > `高效暴走` > `医疗水晶` > `龙套克星` > `量子爆弹` > `陨石克星` > `隐形战机`）与 `给对手使坏`（补齐 `量子熵减`/`陨石频增`/`导弹频增`/`弹幕滞留`/`虚弱战机`/`虚弱副武器`/`虚弱僚机` 等全量实机卡名 + 锁链聚焦 + 对应列 `y≈686` `选择` 按钮确认 + 防收起残影）；PVP 活跃对局不以固定短时长打断，仅防连续 95s 无进展卡死（大兜底 1800s）。实机完整一局（`job_135433_1a7f40`，378.2s）验证：2790 帧避弹（识别敌弹 11,853 次、躲避 330 次）、2 次免费复活均 3 秒内触发并秒选复仇方程（`残军首领`、`医疗水晶`）、左/中/右卡位均衡按配方选卡、自然打到胜负结算并读出真实声望变化 `825 -> 848` 后干净返回首页，全程 0 钻支出。
- **双端验证状态（2026-12-06 上午）**：Mac `check_project.py` 通过、`pytest` **99 passed**；THQD `check_project.py` 通过、`pytest` **97 passed, 2 skipped**、`pack_for_mfa.py` 已同步 `install\`，实机全程 `diamond_budget=0` 验证总扣钻 `0`。

### 2026-12-06 下午：深度审计复核与多局死锁/免费复活/轮换活动/PVP 帧率根治（已实机连跑验证）

- **逐星长阶等 2 次上限模式的 VIP 免费复活修复（`agent/core/revive.py` + `agent/mcp_server.py`）**：
  - 根因：原逻辑将右侧无标价「复活」硬编码绑定 `title[0] == 4`（仅 4 次上限模式命中），导致逐星长阶首死 `本局还有2次复活机会` 漏判放弃；
  - 修复：放宽为 `title[0] >= 1` 且右侧按钮区 `(415, 605, 650, 700)` 内无任何含数字/`钻石`/`购买`/`元` 的 OCR 框时允许 VIP 免费复活 `(512, 656)`，同时严格拦截左侧付费复活 `(197, 656)`；实机 `job_162039_1ba238` 触发免费复活通关 `7阶 -> 8阶`（`0` 钻），`job_164948_29ad6a` 首死免费复活、二死进入付费档后安全放弃。
- **跨任务多局战斗 CUDA/OpenMP 线程死锁根治（`agent/combat/yolo_detector.py`）**：
  - 根因：MaaFramework `AgentServer` 不同任务回调运行在不同瞬态原生 C++ 线程，跨线程共享调用 PyTorch CUDA / cuDNN / Intel OpenMP `YOLO.predict()` 会在第二场战斗第 0 帧永久死锁（复现「超限二战卡死」与连跑卡死）；
  - 修复：`YoloCombatDetector` 将模型加载、预热及全部 `_model.predict()` 固定在单一常驻 Python 守护线程 `lt-yolo-cuda-worker`（`torch.set_num_threads(1)` + `8s` 推理超时自动降级兜底），彻底消除跨 C++ 回调线程死锁。
- **全员恶人 PVP 帧率翻倍与实机卡名校准（`yolo_pilot.py` + `evil_arena_director.py` + `combat_pilot.py`）**：
  - 将战中每 `0.65s` 连跑 6 次全幅 OCR 改为每 `1.15s` 轻量双窄带探测（顶栏 `[0,0,720,145]` 兼顾 HUD 与选卡标题 + 复活窄带 `[155,760,420,110]`），实机纯战帧率由 `8.4 FPS` 提升至 **`20.6~21.1 FPS`**（含 13 次选卡与 2 次复活的全程均速 `16.8 FPS`）；
  - 补齐实机日志真实二阶/功能卡名（`陨石潮` -> `一排陨石`、`巨型首领` -> `BOSS血量`、`武器升级`）与胜利横幅 `作恶成功`，将 `弹幕滞留` 归入二阶并按短链权重评分，同时阻断单双字短词误匹配未收录紫/金卡。
- **轮换活动 `惊雷入阵` / `万钧狂雷` / `星空藏宝图` 实机闭环（`rotating_events.py` + `daily_panel.py` + `warehouse_clean.py`）**：
  - 补齐点击「免费」后服务端延迟 `~1.5~2.2s` 弹出 `恭喜获得` 的多帧轮询，以及「万钧狂雷」单抽后暗底发光风暴宝箱遮罩 `(360, 760)` 自动点开与 `count=0` 退页点击 `(667, 111)`；
  - `Panel(context)` 在 `context.__dict__` 缓存单一 `controller` 句柄避免重复跨进程取句柄失效；`_has_synthesizable_exp_items` 兼容拆框 `合成数量` 返回 `None` 防早退；
  - 同步对齐 `assets/interface.json`（补注册 `daily_equipment_growth` 与 `daily_rotating_events`，重排 `warehouse_maintain -> daily_equipment_growth -> daily_treasure_hunt`，校准 `vip_full_daily` 零钻预设）、打包同步 `THQD` 的 **`mfa\` 与 `install\` 双目录**，并将 `game-hub` 与 `C:\Users\HQD\.dsh\storages\schedule.json` 的 `leiting` 单轮超时上调至 `75` 分钟（同步清除 `game-hub/AGENTS.md` 残留的第一队养成描述）。
- **最终双端与实机连跑状态（2026-12-06 下午）**：Mac `pytest` **104 passed**；`THQD` `pytest` **102 passed, 2 skipped**；真机五任务连跑 `job_164948_29ad6a`（`startup_and_home -> daily_rotating_events -> challenge_star_tower -> challenge_evil_arena -> session_report`）5/5 全部 `completed`，全程 `diamonds_spent=0`（`27607 -> 27607`）。

### 2026-12-07 四大长周期活动置顶、BOSS 单框扣钻与 DSH 每日独立子代理 + AI 看屏破障闭环

- **2026-12-07 凌晨日志与截图根因复盘**：
  1. **`dsh` 跨天污染与时间上限误杀**：跨天复用 `leiting` 子代理导致继承前一日临时冲「全员恶人」指令（耗时 39 分钟连打 6 场），且 `dsh web` 未重启时内存覆写 `schedule.json` 回旧的 45 分钟文案，导致 `超限模式 / 深空巡航 / 虚空裂隙 / 逐星长阶` 当日 0 执行。
  2. **BOSS 无票单次 100 钻弹窗中断（`boss_daily.py`）**：免费门票 `x0` 时点击「四象罗盘·噩梦」扫荡弹出单行框 `今日[门票]已用完，是否消耗100钻石进行扫荡？ [取消] [确认]`，已新增 `read_single_diamond_prompt` + `submit_single_diamond_prompt` 双帧核价与余额核验（预算不足时安全点 `取消`），扫完当前档位继续扫后续空间站至 `0` 剩余。
  3. **英雄扫荡遇赛事海报一帧早退（`sweep_planner.py`）**：扩宽 `无尽限时小组赛` 海报 `稍后参与` 与右上角 `×` 识别及渐显兜底点击 `(202, 1138)`，并在 `_run_dynamic_list_sweep` 增加突发弹窗清障后的列表重试。
  4. **超限 12/12 满额推进、虚空裂隙连打与深空巡航提额**：`RuntimeSession.allows_spend` 将 `overlimit_max*`、`overlimit_*_revive`、`boss_single` 纳入 `daily_stamina_*` 共用账本；`challenge_overlimit` 默认目标调为 `12/12`（花钻拿满所有已开放关卡）；`challenge_void_rift` `max_battles_per_run` 提至 `6`（支持返大厅自动重入与次数耗尽停手）；`challenge_cruise` `max_nodes_per_run` 提至 `15`。
  5. **藏宝图延迟领奖与夺宝免费加速收尾（`rotating_events.py` + `treasure_star.py`）**：藏宝图点击光点后多帧轮询消化延迟 `恭喜获得` 弹窗；VIP 宝箱 `免费加速` 核验冷却倒计时不再误标 `incomplete`。
  6. **MCP AI 救场解绑（`agent/mcp_server.py`）**：付费弹窗上放行纯 `取消/关闭/放弃/稍后参与/认输了` 安全退出点击，`dismiss_popups` 新增 `cancel_paid_prompts=True`，`guarded_spend` 新增 `boss_single`（50/100 钻），并同步 PVP `VS/Lv` 顶栏 HUD 与 `免费复活` 至独立 `start_yolo_combat`。
  7. **`game-hub` 与 `schedule.json` 编排重构**：取消人为总时长硬上限（`max_duration_minutes: null`，切片仅作死锁巡检），改为每日新建 `<id>-YYYYMMDD` 干净子代理杜绝跨天污染，置顶四大长周期痛点玩法（BOSS → 超限 12/12 → 深空巡航 → 虚空裂隙），并强制要求 AI 对任何 `incomplete/failed` 执行看屏清障 + 单模块补跑闭环。
  8. **多轮真机实测与深层边界根治（2026-12-07 下午连跑闭环）**：
     - **超限模式（3 轮真机验证，新通关 9 场、仙女座拿满 `12/12` + 方案 B 按小关止损熔断）**：确认 `200` 钻 MAX 试用按小关本赛季永久解锁（解锁后显示 `已激活`，识别后直点 `挑战` 不重复买也不早退），未熔断关卡启用 VIP 免费复活 + 单局最多 2 次 `20/40` 钻复活；新增左上角关卡标题栏 `_read_stage_header`（`[75, 200, 270, 65]`）去重防右墙重复刷关；新增跨会话持久化账本 `OverlimitBreakerLedger`（`runtime/overlimit_breaker.json`），同一小关满配（MAX + 付费复活）累计战败 `2` 次立即触发本期止损熔断，自动降级为每日最多 1 次严格 `0` 钻试打（禁买 MAX、禁付费复活，仅用已激活 MAX 与 VIP 免费复活），并在总览 `活动时间` 双日期换期或多站进度归零时自动重置新赛季记录。
     - **深空巡航（5 轮真机验证，攻克 3 个星图节点 + 3 次方程选卡）**：剔除 `Cruise_PageReady` 宽泛 `挑\s*战` 防止在其他页面误命中，收紧 `Router_ClickHomeButton` 为 `首\s*页`（`[15, 112, 95, 58]`）；`try_pick_cruise_equation` 改为多帧轮询等待选卡飞入动画结束并结合星图剩余目标减少作为胜利凭证；星图升级为打 BOSS 前四向滑动巡视（防漏掉左侧视野外红骷髅守卫）+ 剔除黑洞白炽光晕（`white_hot < 25`）的 BOSS 底座识别 + 对齐开启 `20/40` 钻复活与单节点 1 次战败重试。
     - **虚空裂隙（4 轮真机验证，实测单轮 2 连胜 0 钻、累计刷出十余个裂隙宝箱且未动用户宝箱库存）**：兼容 PP-OCR 繁体 `虛空裂隙`；补齐实机 4 阶段组队状态机 `_prepare_void_crusade_battle`（点 `集结战斗` -> 半透明队伍列表点 `快速加入`/`创建队伍` -> 普通队员点 `y=1150..1279` 精确 `^准\s*备$`、队长等 2 名队友 `已准备` 再点 `开始战斗` -> 优先确认 `是否强制挑战` / `有成员取消了战斗准备` 弹窗 -> 容忍开战前 1.5~3s 黑场过场帧）；3 人结算页识别 `挑战获得奖励 / 伤害统计` 并优先点 `返回队伍` `(539, 1134)` 原队无缝连打；`秘钥工坊` 与 `裂隙远征令` 增设多帧轮询兼容联网加载圈，修正任务窗关闭 `×` 为 `(654, 181)`。
     - **BOSS 模式（真机复验 `job_185112_98d7a9` 全绿 `completed`）**：实机采图校准单行确认框真实坐标（正文 `y=584` `SINGLE_PROMPT_ROI=[45,450,630,215]`，按钮 `y=717` `[80/360,660,280,150]`，同步更新 `MCP_PURCHASES["boss_single"]` 为 `(503, 736)`）；新增 `_read_remaining_count` 兼容 PP-OCR 拆框（`本周剩余` + `0次`）与全角数字（`４次`）；剔除详情页恒显的 `消耗金币` 误判，精准识别全模式上限弹窗 `今日已用尽，明天再来继续挑战吧`（点居中 `确认` 后立即结束后续空间站巡检并保留 `活动[...]｜今日BOSS可挑战次数已用完`）与未首通提示 `挑战通过一次关卡后，才可以进行扫荡`；`sweep_planner` 放开任意 `diamond_budget>=50` 的补跑会话统一走 `run_boss`。

## 关键业务约束（从用户需求继承）

- **无尽赛事范围**：好友竞赛、无尽限时小组赛和无尽争霸赛已获用户授权。跳过世界竞赛和其他 PVP 入口。
- 账号为 VIP 免广告场景默认可用，但通过全局选项 `vip_no_ads` 控制，非 VIP 亦可切换。
- 扣钻操作须通过同一 `run_id` 的预算和双帧价格核对。授权范围为买满体力、超限 200 钻 MAX 试用，以及单局最多两次付费复活。
- 仓库残骸出售默认关闭，避免误售高阶材料；经验合成默认开启。
- 登录过期遇到二维码页面时，截屏保存并触发 Webhook 通知提醒手机扫码，不死循环重试。
- **MaaFramework AgentServer 关键经验**：单个 `CustomAction.run()` 内只获取一次 `context.tasker.controller` 并向下透传，避免重复访问触发 C++ 句柄失效（`0xFFFFFFFFFFFFFFFF`）。

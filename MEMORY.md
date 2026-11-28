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

## 关键业务约束（从用户需求继承）

- **无尽模式严禁打 PVP / 世界竞赛**：只打**好友竞赛（好友模式）**。
- 账号为 VIP 免广告场景默认可用，但通过全局选项 `vip_no_ads` 控制，非 VIP 亦可切换。
- 扣钻操作必须受全局钻石预算（`global_diamond_budget`，默认 `5000`）+ 单步双帧价格核对保护（用户已授权买满体力与超限 200 钻 MAX 试用）。
- 仓库残骸出售默认关闭，避免误售高阶材料；经验合成默认开启。
- 登录过期遇到二维码页面时，截屏保存并触发 Webhook 通知提醒手机扫码，不死循环重试。
- **MaaFramework AgentServer 关键经验**：单个 `CustomAction.run()` 内只获取一次 `context.tasker.controller` 并向下透传，避免重复访问触发 C++ 句柄失效（`0xFFFFFFFFFFFFFFFF`）。

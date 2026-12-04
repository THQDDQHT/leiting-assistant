# 雷霆战机 MCP AI 编排操作指南（供 `dsh` 等 Agent 使用）

本文档说明如何通过 `http://127.0.0.1:8771/mcp`（工具前缀通常为 `mcp__leiting__*`）让 AI 大脑高效编排《雷霆战机：集结》日常任务、实时自动战斗与新版本限时活动。

---

## 一、核心三层协作模式（省 Token 且高稳定）

1. **固定机械重复动作 -> 调用模块流水线（`start_task`）**
   - 按模块调用 `start_task(["..."], diamond_budget=...)`，用 `get_job_status(job_id)` 查进度，结束后用 `get_last_report(job_id)` 查该任务的战报。同一轮后续模块传回首个任务的 `run_id`，沿用预算与账本。
2. **动态规划 / 新限时活动 / 弹窗救场 -> 看屏 + 原子点击**
   - `get_screen()` 在流水线或 YOLO 运行时仍可观察，返回 `frame_id`、`captured_at`、`image_size`、`click_coord_space`、`in_combat_hud` 及同帧 OCR。按压缩图取点时先换算到 `click_coord_space`。
   - `click_text`、`tap`、`swipe` 可用 `expect_text` 核对当前画面，传 `return_screen=True` 查看下一帧和画面变化。
   - 任务卡住时调用 `take_control(job_id)`。收到 `can_control=true` 后才可依据交接画面操作。随后委托 YOLO 时传入同一 `run_id`。
   - 快速清理挡路非消费弹窗：`dismiss_popups(return_screen=True)`（自动点掉 `我知道了`、`稍后参与`、`恭喜获得`、`继续战斗`、`领取`；遇到扣钻提示立即停手）。
3. **任意战斗实时避弹 -> 「进战自动接管」或手动拉起**
   - **推荐（AI 玩新活动 / 人工手打时）**：先调用 `set_auto_combat_watcher(enabled=True)`。守护线程会在空闲时以极低开销巡检战斗 HUD（左上角暂停键 `||` + 顶部血条双重护栏）；一旦进战，**毫秒级热模型（RTX 5060 Ti YOLO11n）自动接管走位避弹、拾取增益、开盾/爆弹、优先 VIP 免费复活与战后结算**，打完自动松手把控制权交还给你或 AI。
   - 也可在点击出击后显式调用 `start_yolo_combat()`，用 `get_combat_telemetry()` 查看实时 FPS/弹幕数。

---

## 二、常用任务积木一览（`list_tasks`）

| 任务键 | 说明 | 适用场景 |
|---|---|---|
| `startup_and_home` | 拉起游戏、清开屏公告到首页 | 每次流程开场 |
| `daily_shop_explore` | 商城免费 + 星际探索领取 & 快速探索 | 每日收菜 |
| `daily_stamina_friends` | 免费体力 + 好友一键收赠 + 双帧护栏买体 | 每日补体 |
| `daily_treasure_hunt` | 免费宝箱与转盘，核对并领取每日星辉 | 每日免费抽 |
| `warehouse_maintain` | 经验合成（魔方+残骸）+ 白/绿装自动合成 | 清理背包空间 |
| `sweep_hero_and_levels` | 动态遍历英雄战神材料扫荡 | 消耗体力刷材料 |
| `sweep_events_and_boss` | 三大活动关卡 + BOSS 仅扫最高两档（噩梦/极难） | 每日门票清扫 |
| `team_daily` | 战队捐献 + BOSS 征讨与阶段奖励 | 已加战队账号 |
| `challenge_overlimit` | 四星座超限模式（自动处理「继续战斗」确认） | 打超限进度 |
| `challenge_endless` | 无尽好友竞赛，每日导入仓库的群星意志第一队，再补道具并用 VIP 闪击 | 无尽日常 |
| `challenge_endless_group` | 进入限时小组赛和处理结算，核对出击入口与计分 | 限时赛事 |
| `challenge_endless_championship` | 无尽争霸赛报名、选机友、匹配并完成一场 | 限时赛事 |
| `challenge_cruise` | 星域/深空巡航（选增益方程 + 自动战斗） | 深空推图 |
| `daily_mail_and_rewards` | 邮箱、活跃战令/任务与首页领奖 | 流程收尾领奖 |
| `session_report` | 输出 `runtime/last_report.json` 与 HTML 图文战报 | 审计汇总 |

---

## 三、资产安全红线与注意事项

1. 扣钻由配置了资产护栏的模块或 `guarded_spend(kind, expected_price, run_id)` 执行。服务端双帧复核场景、价格与剩余预算。待核实的账目仍占预算，避免重试扣钻。
2. **严禁与 MFAAvalonia 并发抢设备**：MFAAvalonia 与本 MCP Server 独占连接同一个 MuMu 模拟器（`127.0.0.1:16384`）。使用 `dsh` / MCP 调度时，不要同时在 MFAAvalonia GUI 里点「开始任务」；若需切回 MFAAvalonia，先确认 `get_job_status` 空闲且已关闭 `set_auto_combat_watcher(enabled=False)`。
3. `cancel_job()` 可用于停止。返回 `can_control=true` 表示任务结束且触点已释放。
4. 战斗优先使用可用的 VIP 免费复活。允许付费时，服务端只确认首次 20 钻和第二次 40 钻，第三次关闭复活弹窗。`start_yolo_combat(allow_paid_revive=True, run_id=...)` 与 `guarded_spend("revive", expected_price, run_id)` 共用当前战斗的复活计数。继续同一场战斗时保留 `run_id`。
5. 用户已授权无尽限时小组赛和无尽争霸赛，世界竞赛仍应跳过。遇到未开放的赛事入口时，查看任务战报中的跳过原因。

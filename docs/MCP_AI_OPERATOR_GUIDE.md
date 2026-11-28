# 雷霆战机 MCP AI 编排操作指南（供 `dsh` 等 Agent 使用）

本文档说明如何通过 `http://127.0.0.1:8771/mcp`（工具前缀通常为 `mcp__leiting__*`）让 AI 大脑高效编排《雷霆战机：集结》日常任务、实时自动战斗与新版本限时活动。

---

## 一、核心三层协作模式（省 Token 且高稳定）

1. **固定机械重复动作 -> 调用模块流水线（`start_task`）**
   - 英雄扫荡 30+ 次、仓库经验/装备自动合成、活动关卡 & BOSS 高两档扫荡、无尽好友模式（自动超频换装 + 补道具 + 6 次闪击）、邮箱/活跃度领奖等，直接派发 `start_task(["..."])` 异步执行，再用 `get_job_status` 查进度、`get_last_report` 看战报。
2. **动态规划 / 新限时活动 / 弹窗救场 -> 看屏 + 原子点击**
   - 看清当前画面与 OCR 坐标：`get_screen()`（返回 `720×1280` 逻辑坐标、顶部体力/金币/钻石及压缩截图）。
   - 一步操作并紧接看新画面：`click_text(pattern, return_screen=True)` / `tap(x, y, return_screen=True)` / `swipe(..., return_screen=True)`，一次往返完成点击+看图。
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
| `daily_treasure_hunt` | 免费宝箱与免费转盘（自动关「自动转盘」） | 每日免费抽 |
| `warehouse_maintain` | 经验合成（魔方+残骸）+ 白/绿装自动合成 | 清理背包空间 |
| `sweep_hero_and_levels` | 动态遍历英雄战神材料扫荡 | 消耗体力刷材料 |
| `sweep_events_and_boss` | 三大活动关卡 + BOSS 仅扫最高两档（噩梦/极难） | 每日门票清扫 |
| `team_daily` | 战队捐献 + BOSS 征讨与阶段奖励 | 已加战队账号 |
| `challenge_overlimit` | 四星座超限模式（自动处理「继续战斗」确认） | 打超限进度 |
| `challenge_endless` | 无尽**好友竞赛**（不打 PVP，含超频换装+6 道具+6 闪击） | 无尽日常 |
| `challenge_cruise` | 星域/深空巡航（选增益方程 + 自动战斗） | 深空推图 |
| `daily_mail_and_rewards` | 邮箱、活跃战令/任务与首页领奖 | 流程收尾领奖 |
| `session_report` | 输出 `runtime/last_report.json` 与 HTML 图文战报 | 审计汇总 |

---

## 三、资产安全红线与注意事项

1. **防误扣钻护栏**：`tap`、`click_text`、`dismiss_popups` 默认 `allow_diamond_spend=False`，只要当前屏幕出现扣钻/购买/充值确认语境会自动拦截。确实需要消费钻石时，优先走 `start_task`（内置双帧 OCR + 全局钻石预算 `diamond_budget` 保护），不要盲目传 `allow_diamond_spend=True`。
2. **严禁与 MFAAvalonia 并发抢设备**：MFAAvalonia 与本 MCP Server 独占连接同一个 MuMu 模拟器（`127.0.0.1:16384`）。使用 `dsh` / MCP 调度时，不要同时在 MFAAvalonia GUI 里点「开始任务」；若需切回 MFAAvalonia，先确认 `get_job_status` 空闲且已关闭 `set_auto_combat_watcher(enabled=False)`。
3. **紧急中止**：随时调用 `cancel_job()` 会立刻下发停止与多指松手信号（若守护模式正在战斗也会同步安全暂停）。

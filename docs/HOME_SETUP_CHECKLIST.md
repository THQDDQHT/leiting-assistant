# 回家后 10 分钟实机接入清单（Windows + MuMu 12）

本清单用于你回到家、打开 Windows 电脑和 MuMu 模拟器 12 后，把当前已经写好的框架快速接上真机并跑通第一版。

---

## 第 1 步：配置 MuMu 模拟器 12（2 分钟）

1. 打开 MuMu 多开器，建议专门新建或选用一个纯净实例用于《雷霆战机：集结》：
   - **分辨率**：自定义竖屏 **`720 × 1280`**，`DPI = 240`
   - **帧率**：`60 FPS`（稳定即可，不必盲目拉 120）
   - **Root 权限**：**保持关闭**（降低风控风险）
   - **后台保活**：开启「后台挂机时保持运行」
2. 安装官方安卓版《雷霆战机：集结》，用手机微信扫码登录，确认已进入你的主账号首页。

---

## 第 2 步：一键初始化项目环境（3 分钟）

把本仓库同步/复制到 Windows（例如 `D:\projects\leiting-assistant`），在 PowerShell 中运行：

```powershell
cd D:\projects\leiting-assistant
.\tools\setup_windows.ps1
```

脚本会自动：
- 创建 `.venv` 并安装 `maafw`、`numpy`、`pillow` 等依赖；
- 下载官方中文 PaddleOCR 模型到 `assets/resource/model/ocr/`；
- 运行一次本地自检（Schema 校验 + 单元测试）。

---

## 第 3 步：一键体检 MuMu 连接并获取真实包名（2 分钟）

保持模拟器处于游戏首页，运行：

```powershell
.\.venv\Scripts\python.exe tools\mumu_probe.py
```

记录输出中的 3 项关键信息：
1. **ADB 设备地址**（如 `127.0.0.1:16384`）
2. **当前前台包名与 Activity**（如 `com.xxx.xxx/.MainActivity`）→ 填入 `assets/resource/pipeline/01_startup.json` 中的 `StartGame.package`
3. **截屏分辨率与耗时**（确认输出为 `720×1280`）

---

## 第 4 步：采集第一批原生 `720×1280` 截图（3 分钟）

运行交互式采图工具，每切到一个游戏界面就按回车存图（自动按名字归档到 `captures/`）：

```powershell
.\.venv\Scripts\python.exe tools\capture_kit.py
```

建议按顺序先抓这 **12 张核心页面图**（有了这批图就能把 P0 全部精确校准）：
1. `01_home`：游戏首页（无弹窗状态）
2. `02_popup_event`：如有赛事/活动开屏弹窗
3. `03_shop_free`：商城免费资源与礼包页
4. `04_interstellar`：星际探索主界面 & 快速探索弹窗
5. `05_stamina_popup`：点击体力 `+` 后的购买弹窗
6. `06_friends`：好友列表底部（含一键收赠）
7. `07_treasure`：夺宝转盘/宝箱页
8. `08_daily_rewards`：活跃度/日常任务页 & 邮箱页
9. `09_hero_sweep`：闯关 → 快速扫荡 → 英雄全部材料列表
10. `10_event_stages`：活动关卡（陨石/激光/导弹）页
11. `11_boss_and_overlimit`：BOSS 模式页 & 超限四站页（含 200 钻 MAX 弹窗）
12. `12_cruise_and_battle`：星域/深空巡航地图、方程三选一页、战斗中画面

---

## 第 5 步：接入 MFAAvalonia 并按档位验证

1. 下载最新 Windows 版 **MFAAvalonia**，运行 `python tools/pack_for_mfa.py --mfa-dir <MFAAvalonia目录>` 同步 `interface.json`、`resource/`、`agent/`。
2. 首次实机联调**严格按安全顺序开启任务**：
   - **第一轮（零消耗验证）**：仅勾选 `启动与回首页` + `基础领奖（商城/探索/好友/邮箱/活跃）` + 关闭买体力/买 MAX/出售。
   - **第二轮（体力消耗验证）**：开启 `英雄材料扫荡`、`三大活动关卡`、`BOSS 模式`、`战队日常`。
   - **第三轮（带钻石护栏验证）**：先设置较小的全局钻石预算（例如 `500` 钻），实机盯屏观察 `买体力`、`超限 MAX` 的双帧确认日志。
   - **第四轮（战斗与无人值守）**：开启 `超限模式`、`无尽模式`、`深空巡航`，配置 Webhook 通知测试战报与扫码过期提醒。

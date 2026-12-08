#!/usr/bin/env python3
"""直接通过 MaaFramework v5 + AgentClient/AgentServer 在 MuMu 模拟器上运行任务。

适用于：
- 命令行无人值守 / Windows 计划任务定时运行
- 远程 SSH 联调验证（与 MFAAvalonia 共享同一套 resource 与 agent/main.py）

示例（Windows）：
    .venv\\Scripts\\python.exe tools\\run_live_tasks.py \\
      --adb "H:\\Game Files\\Netease\\MuMu Player 12\\nx_main\\adb.exe" \\
      --address 127.0.0.1:16384 \\
      --diamond-budget 5000 \\
      --tasks Task_ShopAndInterstellar,Task_StaminaAndFriends,Task_TreasureHunt,Task_WarehouseMaintain,Task_MailAndDailyRewards,Task_SessionReport
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from maa.agent_client import AgentClient
from maa.controller import AdbController
from maa.resource import Resource
from maa.tasker import Tasker
from maa.toolkit import Toolkit

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def resolve_device(adb_arg: str | None, address_arg: str | None) -> tuple[str, str]:
    if adb_arg and address_arg:
        # 确保 ADB 已连接本地 MuMu 端口
        subprocess.run([adb_arg, "connect", address_arg], capture_output=True, timeout=10, check=False)
        return adb_arg, address_arg

    devices = Toolkit.find_adb_devices()
    if devices:
        dev = devices[0]
        print(f"[发现设备] {dev.name} | address={dev.address} | adb={dev.adb_path}")
        return adb_arg or str(dev.adb_path), address_arg or str(dev.address)

    raise RuntimeError("未发现可用 MuMu/ADB 设备，请传入 --adb 和 --address（如 127.0.0.1:16384）")


def main() -> int:
    parser = argparse.ArgumentParser(description="MaaFramework v5 直连 MuMu 运行任务")
    parser.add_argument("--adb", default=None, help="adb.exe 路径（可选，默认自动发现）")
    parser.add_argument("--address", default=None, help="ADB 设备地址，如 127.0.0.1:16384")
    parser.add_argument(
        "--tasks",
        default="Task_ShopAndInterstellar,Task_StaminaAndFriends,Task_TreasureHunt,Task_WarehouseMaintain,Task_MailAndDailyRewards,Task_SessionReport",
        help="逗号分隔的 Pipeline 入口节点名列表",
    )
    parser.add_argument("--diamond-budget", type=int, default=0, help="本次运行钻石支出上限（默认 0 零消耗，需显式开启）")
    parser.add_argument("--vip-no-ads", action="store_true", default=True, help="VIP 免广告模式")
    parser.add_argument("--no-vip-no-ads", dest="vip_no_ads", action="store_false")
    parser.add_argument("--webhook-url", default="", help="可选 Webhook 推送地址")
    parser.add_argument("--max-stamina-buys", type=int, default=0, help="最多购买体力次数（默认 0 不买）")
    parser.add_argument("--override-json", default="", help="额外合并的 pipeline_override JSON 字符串")
    args = parser.parse_args()

    if hasattr(Toolkit, "set_log_dir"):
        Toolkit.set_log_dir(str(PROJECT_ROOT / "debug"))
    else:
        Toolkit.init_option(str(PROJECT_ROOT))
    adb_path, address = resolve_device(args.adb, args.address)

    resource = Resource()
    bundle_job = resource.post_bundle(PROJECT_ROOT / "assets" / "resource").wait()
    if not bundle_job.succeeded:
        print(f"[错误] 加载资源包失败：{bundle_job.status}", file=sys.stderr)
        return 1
    print(f"[资源就绪] 共加载 {len(resource.node_list)} 个 Pipeline 节点")

    controller = AdbController(adb_path=adb_path, address=address)
    controller.set_screenshot_target_short_side(720)
    conn_job = controller.post_connection().wait()
    if not conn_job.succeeded:
        print(f"[错误] 连接控制器失败：{conn_job.status}", file=sys.stderr)
        return 1
    print(f"[控制就绪] 已连接 {address}，分辨率={controller.resolution}")

    # 启动独立 AgentServer 子进程并绑定
    client = AgentClient()
    client.bind(resource)
    agent_proc = subprocess.Popen(
        [sys.executable, str(PROJECT_ROOT / "agent" / "main.py"), client.identifier],
        cwd=str(PROJECT_ROOT),
    )
    try:
        client.set_timeout(15000)
        if not client.connect():
            print("[错误] 无法连接到 Python AgentServer", file=sys.stderr)
            return 1
        print(
            f"[Agent就绪] actions={len(client.custom_action_list)} "
            f"recognitions={len(client.custom_recognition_list)}"
        )

        tasker = Tasker()
        tasker.bind(resource, controller)
        if not tasker.inited:
            print("[错误] Tasker 初始化失败", file=sys.stderr)
            return 1

        global_override: dict[str, Any] = {
            "Session_InitConfig": {
                "custom_action_param": {
                    "vip_no_ads": args.vip_no_ads,
                    "diamond_budget": args.diamond_budget,
                    "webhook_url": args.webhook_url,
                }
            },
            "Stamina_BuyWithGuard": {
                "custom_action_param": {
                    "action_kind": "stamina",
                    "max_purchases": args.max_stamina_buys,
                    "expected_costs": [50, 100, 150, 200],
                    "context_roi": [180, 270, 360, 90],
                    "price_roi": [90, 735, 230, 85],
                    "count_roi": [70, 685, 270, 55],
                    "buy_target": [203, 776],
                    "required_keywords": ["体力购买"],
                }
            },
        }
        if args.override_json:
            extra = json.loads(args.override_json)
            for k, v in extra.items():
                if k in global_override and isinstance(global_override[k], dict) and isinstance(v, dict):
                    merged_node = dict(global_override[k])
                    for sub_k, sub_v in v.items():
                        if (
                            sub_k == "custom_action_param"
                            and isinstance(merged_node.get(sub_k), dict)
                            and isinstance(sub_v, dict)
                        ):
                            merged_node[sub_k] = {**merged_node[sub_k], **sub_v}
                        else:
                            merged_node[sub_k] = sub_v
                    global_override[k] = merged_node
                else:
                    global_override[k] = v

        entries = [t.strip() for t in args.tasks.split(",") if t.strip()]
        results: list[dict[str, Any]] = []
        for entry in entries:
            t0 = time.monotonic()
            print(f"\n>>> 开始执行任务：{entry}")
            job = tasker.post_task(entry, pipeline_override=global_override).wait()
            dt = time.monotonic() - t0
            ok = bool(job.succeeded)
            print(f"<<< 任务结束：{entry} | succeeded={ok} | elapsed={dt:.1f}s")
            results.append({"entry": entry, "succeeded": ok, "elapsed_seconds": round(dt, 1)})

        print("\n=== 运行汇总 ===")
        print(json.dumps(results, ensure_ascii=False, indent=2))
        report_file = PROJECT_ROOT / "runtime" / "last_report.json"
        if report_file.exists():
            print("\n=== runtime/last_report.json ===")
            print(report_file.read_text(encoding="utf-8"))
        return 0 if all(r["succeeded"] for r in results) else 2
    finally:
        try:
            client.disconnect()
        except Exception:
            pass
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(agent_proc.pid), "/T", "/F"],
                capture_output=True,
                timeout=5,
                check=False,
            )
        else:
            agent_proc.terminate()
        try:
            agent_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            agent_proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())

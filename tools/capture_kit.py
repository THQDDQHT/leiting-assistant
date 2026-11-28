#!/usr/bin/env python3
"""实机 720×1280 交互式采图工具（回家后连上 MuMu 12 使用）。

按清单依次提示你切到对应游戏画面，按回车即保存原生无损 PNG 到 captures/，
并生成 captures/manifest.json 便于后续快速标定 OCR ROI 与少量无字图标模板。
"""

from __future__ import annotations

import argparse
import io
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from PIL import Image

PRESET_SHOTS = [
    ("01_home", "游戏首页（无遮罩弹窗状态）"),
    ("02_popup_event", "赛事/开屏活动弹窗（没有可输入 s 跳过）"),
    ("03_shop_free", "商城免费资源与免费礼包页"),
    ("04_interstellar", "星际探索主面板与快速探索弹窗"),
    ("05_stamina_popup", "点击体力 + 后的体力购买弹窗"),
    ("06_friends", "好友列表底部（含一键收赠）"),
    ("07_treasure", "夺宝宝箱/转盘页"),
    ("08_daily_rewards", "邮箱 / 活跃度 / 首页奖励页"),
    ("09_hero_sweep", "闯关 -> 快速扫荡 -> 英雄全部材料列表"),
    ("10_event_stages", "三大活动关卡页（陨石/激光/导弹）"),
    ("11_boss_and_overlimit", "BOSS 模式页 & 超限四站与 200 钻 MAX 弹窗"),
    ("12_cruise_and_battle", "星域/深空巡航地图、方程三选一、战斗中画面"),
]


def auto_discover_adb(adb_arg: str | None, serial_arg: str | None) -> tuple[str, str | None]:
    """优先使用 maafw Toolkit 自动发现 MuMu 12 内置 adb.exe 与端口，无需手动配置 PATH。"""
    if adb_arg and serial_arg:
        return adb_arg, serial_arg
    try:
        from maa.toolkit import Toolkit

        Toolkit.init_option("./")
        devices = Toolkit.find_adb_devices()
        if devices:
            dev = devices[0]
            print(f"[自动发现设备] {dev.name} | {dev.address} | adb={dev.adb_path}")
            return adb_arg or str(dev.adb_path), serial_arg or str(dev.address)
    except Exception as exc:
        print(f"[提示] 自动发现设备未命中（{exc}），回退默认 adb。")
    return adb_arg or "adb", serial_arg


def grab_png(adb_path: str, serial: str | None) -> Image.Image:
    cmd = [adb_path]
    if serial:
        cmd += ["-s", serial]
    cmd += ["exec-out", "screencap", "-p"]
    res = subprocess.run(cmd, capture_output=True, check=False)
    if res.returncode != 0 or not res.stdout:
        raise RuntimeError(f"adb 截图失败（exit={res.returncode}）：{res.stderr.decode(errors='ignore')}")
    return Image.open(io.BytesIO(res.stdout)).convert("RGB")


def main() -> int:
    parser = argparse.ArgumentParser(description="MuMu 12 原生 720×1280 交互式采图工具")
    parser.add_argument("--adb", default=None, help="adb 可执行文件路径（默认自动发现 MuMu 内置 adb）")
    parser.add_argument("--serial", default=None, help="设备序列号（如 127.0.0.1:16384，默认自动发现）")
    parser.add_argument("--out-dir", default="captures", help="输出目录，默认 captures/")
    args = parser.parse_args()

    adb_path, serial = auto_discover_adb(args.adb, args.serial)

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = out_dir / "manifest.json"
    manifest: list[dict] = (
        json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else []
    )

    print("=== 雷霆战机助手 · 实机采图向导 ===")
    print("操作说明：切到对应画面后按 [回车] 截图；输入 s 跳过；输入 r 同组补拍；输入 q 结束；也可直接输入自定义标签名。\n")

    for slug, desc in PRESET_SHOTS:
        while True:
            ans = input(f"[{slug}] {desc}\n  回车截图 / s 跳过 / r 补拍同组 / q 退出 > ").strip()
            if ans.lower() == "q":
                manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
                print(f"已退出，清单已写入 {manifest_path}")
                return 0
            if ans.lower() == "s":
                break
            label = slug if not ans or ans.lower() == "r" else ans
            try:
                img = grab_png(adb_path, serial)
            except Exception as exc:
                print(f"  [失败] {exc}")
                continue
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            file_name = f"{stamp}_{label}.png"
            target = out_dir / file_name
            img.save(target)
            manifest.append(
                {
                    "file": file_name,
                    "label": label,
                    "description": desc,
                    "size": list(img.size),
                    "captured_at": stamp,
                }
            )
            warn = "" if img.size == (720, 1280) else f" ⚠️ 非 720x1280（当前 {img.size}）"
            print(f"  [已保存] {target} ({img.size[0]}x{img.size[1]}){warn}")
            if ans.lower() != "r":
                break

    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n采集完成！共保存 {len(manifest)} 条记录，清单位于 {manifest_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

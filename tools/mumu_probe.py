#!/usr/bin/env python3
"""Windows + MuMu 模拟器 12 一键环境体检脚本。

回家打开 MuMu 12 并进入《雷霆战机：集结》首页后运行：
    .venv\\Scripts\\python.exe tools\\mumu_probe.py

它会：
1. 自动扫描 MuMu / ADB 设备；
2. 检查当前分辨率是否为推荐竖屏 720×1280；
3. 读取当前前台《雷霆战机：集结》安卓包名与 Activity（可直接填入 01_startup.json）；
4. 测试截屏延迟（优先使用 maafw AdbController，否则回退纯 adb）。
"""

from __future__ import annotations

import io
import re
import subprocess
import sys
import time
from typing import Optional

from PIL import Image


def run_adb(adb_path: str, serial: Optional[str], args: list[str]) -> subprocess.CompletedProcess:
    cmd = [adb_path]
    if serial:
        cmd += ["-s", serial]
    cmd += args
    return subprocess.run(cmd, capture_output=True, text=False, check=False)


def discover_via_maafw():
    try:
        from maa.toolkit import Toolkit

        Toolkit.init_option("./")
        return Toolkit.find_adb_devices()
    except Exception as exc:
        print(f"[提示] 未通过 maafw Toolkit 发现设备（{exc}），改用 adb devices 探测。")
        return []


def parse_foreground_package(adb_path: str, serial: str) -> str:
    for dumpsys_cmd in (
        ["shell", "dumpsys", "window"],
        ["shell", "dumpsys", "activity", "activities"],
    ):
        res = run_adb(adb_path, serial, dumpsys_cmd)
        text = res.stdout.decode("utf-8", errors="ignore")
        for pattern in (
            r"mCurrentFocus=Window\{[^\}]*\s+([a-zA-Z0-9_.]+/[a-zA-Z0-9_.$]+)\}",
            r"mResumedActivity:.*?\s([a-zA-Z0-9_.]+/[a-zA-Z0-9_.$]+)",
            r"topResumedActivity=.*?\s([a-zA-Z0-9_.]+/[a-zA-Z0-9_.$]+)",
        ):
            match = re.search(pattern, text)
            if match:
                return match.group(1)
    return "(未识别，请确认游戏处于模拟器前台)"


def benchmark_adb_screencap(adb_path: str, serial: str, rounds: int = 3) -> tuple[tuple[int, int] | None, float]:
    times_ms: list[float] = []
    size: tuple[int, int] | None = None
    for _ in range(rounds):
        t0 = time.perf_counter()
        res = run_adb(adb_path, serial, ["exec-out", "screencap", "-p"])
        dt = (time.perf_counter() - t0) * 1000.0
        if res.returncode == 0 and res.stdout:
            img = Image.open(io.BytesIO(res.stdout))
            size = img.size
            times_ms.append(dt)
    avg_ms = sum(times_ms) / len(times_ms) if times_ms else -1.0
    return size, avg_ms


def main() -> int:
    print("=== MuMu 模拟器 12 / ADB 环境体检 ===")
    devices = discover_via_maafw()
    adb_path = "adb"
    serial = ""

    if devices:
        print(f"maafw 发现 {len(devices)} 台安卓设备：")
        for idx, dev in enumerate(devices):
            print(f"  [{idx}] name={dev.name} address={dev.address} adb={dev.adb_path}")
        first = devices[0]
        adb_path = str(first.adb_path)
        serial = str(first.address)
    else:
        res = run_adb("adb", None, ["devices"])
        out = res.stdout.decode("utf-8", errors="ignore")
        lines = [ln.strip() for ln in out.splitlines()[1:] if "\tdevice" in ln]
        if not lines:
            print("未检测到在线 ADB 设备。请确认 MuMu 12 已启动并开启 ADB 调试。")
            print("常见 MuMu 12 端口为 16384，可手动执行：adb connect 127.0.0.1:16384")
            return 1
        serial = lines[0].split("\t")[0]
        print(f"通过 adb 发现设备：{serial}")

    wm_size = run_adb(adb_path, serial, ["shell", "wm", "size"]).stdout.decode("utf-8", errors="ignore").strip()
    wm_density = run_adb(adb_path, serial, ["shell", "wm", "density"]).stdout.decode("utf-8", errors="ignore").strip()
    fg_pkg = parse_foreground_package(adb_path, serial)
    img_size, avg_ms = benchmark_adb_screencap(adb_path, serial)

    print(f"\n[设备信息]")
    print(f"  ADB 路径       : {adb_path}")
    print(f"  设备地址       : {serial}")
    print(f"  屏幕尺寸       : {wm_size}")
    print(f"  屏幕 DPI       : {wm_density}")
    print(f"  当前前台包名   : {fg_pkg}")
    print(f"  截图尺寸/耗时  : {img_size} / {avg_ms:.1f} ms (纯 adb 基准；MFAAvalonia + MuMu IPC 会更快)")

    if img_size and img_size != (720, 1280):
        print(
            f"\n[警告] 当前截图分辨率为 {img_size}，推荐在 MuMu 设置中改为竖屏 720×1280（DPI 240）以获得最佳识别精度。"
        )
    elif img_size == (720, 1280):
        print("\n[通过] 分辨率正好为 720×1280 竖屏，完全符合项目标准。")

    if "/" in fg_pkg:
        pkg_only = fg_pkg.split("/", 1)[0]
        print(f"\n[下一步] 可将包名 {pkg_only!r}（或完整 {fg_pkg!r}）填入 MFAAvalonia 启动任务选项或 01_startup.json。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

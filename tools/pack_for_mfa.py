#!/usr/bin/env python3
"""将本项目资源组装/同步到 MFAAvalonia 工作目录（或本地 install/ 目录）。

用法（Windows）：
    .venv\\Scripts\\python.exe tools\\pack_for_mfa.py --target D:\\MFAAvalonia
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def pack_to(target_dir: Path, *, python_exec: str | None = None) -> Path:
    target_dir.mkdir(parents=True, exist_ok=True)

    # 1. 复制 resource/
    shutil.copytree(
        PROJECT_ROOT / "assets" / "resource",
        target_dir / "resource",
        dirs_exist_ok=True,
    )

    # 2. 复制 agent/
    shutil.copytree(
        PROJECT_ROOT / "agent",
        target_dir / "agent",
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )

    # 2.5 复制自定义战斗 YOLO 权重（如已训练生成）
    models_src = PROJECT_ROOT / "models"
    if models_src.exists():
        shutil.copytree(
            models_src,
            target_dir / "models",
            dirs_exist_ok=True,
        )

    # 3. 写入 interface.json（如指定了绝对 Python 解释器则自动替换 child_exec）
    iface = json.loads((PROJECT_ROOT / "assets" / "interface.json").read_text(encoding="utf-8"))
    if python_exec:
        iface.setdefault("agent", {})["child_exec"] = python_exec
    (target_dir / "interface.json").write_text(
        json.dumps(iface, ensure_ascii=False, indent=4),
        encoding="utf-8",
    )
    return target_dir


def main() -> int:
    parser = argparse.ArgumentParser(description="组装 MFAAvalonia 可直接加载的项目目录")
    parser.add_argument(
        "--target",
        default=str(PROJECT_ROOT / "install"),
        help="输出目录（默认 ./install，可直接指向 MFAAvalonia 解压目录）",
    )
    parser.add_argument(
        "--python-exec",
        default=str(PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"),
        help="写入 interface.json agent.child_exec 的 Python 路径",
    )
    args = parser.parse_args()
    out = pack_to(Path(args.target), python_exec=args.python_exec)
    print(f"已完成 MFAAvalonia 资源同步：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

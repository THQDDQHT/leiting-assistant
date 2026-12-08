#!/usr/bin/env python3
r"""将本项目资源组装/同步到 MFAAvalonia 工作目录（或本地 install/ 目录）。

用法（Windows）：
    .venv\Scripts\python.exe tools\pack_for_mfa.py --target D:\MFAAvalonia
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def _sync_clean_dir(src: Path, dst: Path, *, ignore: Any = None) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst, ignore=ignore)


def pack_to(target_dir: Path, *, python_exec: str | None = None, skip_check: bool = False) -> Path:
    if not skip_check:
        from tools.check_project import check_all

        errors = check_all()
        if errors:
            raise RuntimeError("打包前项目校验失败：\n" + "\n".join(errors))

    target_dir.mkdir(parents=True, exist_ok=True)

    # 1. 同步 resource/（清理陈旧 pipeline/ 与 image/，严格保留目标目录已有的 resource/model OCR 模型！）
    res_src = PROJECT_ROOT / "assets" / "resource"
    res_dst = target_dir / "resource"
    res_dst.mkdir(parents=True, exist_ok=True)
    for sub in ("pipeline", "image"):
        src_sub = res_src / sub
        if src_sub.exists():
            _sync_clean_dir(src_sub, res_dst / sub, ignore=shutil.ignore_patterns("._*", ".DS_Store"))
    for item in res_src.iterdir():
        if item.name in ("pipeline", "image"):
            continue
        dst_item = res_dst / item.name
        if item.is_dir():
            shutil.copytree(item, dst_item, dirs_exist_ok=True)
        else:
            shutil.copy2(item, dst_item)

    # 2. 干净同步 agent/（清除已删除的旧 Python 模块）
    _sync_clean_dir(
        PROJECT_ROOT / "agent",
        target_dir / "agent",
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

    # 3. 写入 interface.json（仅在显式传入 --python-exec 时覆写 child_exec，否则保留相对路径）
    iface = json.loads((PROJECT_ROOT / "assets" / "interface.json").read_text(encoding="utf-8"))
    if python_exec:
        iface.setdefault("agent", {})["child_exec"] = python_exec
    (target_dir / "interface.json").write_text(
        json.dumps(iface, ensure_ascii=False, indent=4) + "\n",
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
        default=None,
        help="可选：写入 interface.json agent.child_exec 的绝对 Python 路径（省略则保留相对路径）",
    )
    parser.add_argument(
        "--skip-check",
        action="store_true",
        help="跳过打包前 check_project 校验（不推荐）",
    )
    args = parser.parse_args()
    out = pack_to(Path(args.target), python_exec=args.python_exec, skip_check=args.skip_check)
    print(f"已完成 MFAAvalonia 资源同步：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

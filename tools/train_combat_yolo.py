#!/usr/bin/env python3
"""《雷霆战机：集结》战斗弹幕 YOLO11n 数据采集、自动标注、训练与验证一体化脚本。

在 Windows（THQD，RTX 5060 Ti + MuMu 12）运行示例：
    # 1) 实机录制战斗帧（可一边自动开局或手动进局）
    .venv\\Scripts\\python.exe tools\\train_combat_yolo.py --record-live --seconds 50 --fps 10

    # 2) 多帧光流+特征自动标注，生成 YOLO 数据集与可视化抽检图
    .venv\\Scripts\\python.exe tools\\train_combat_yolo.py --auto-label

    # 3) 在 RTX 5060 Ti 上训练 YOLO11n 并导出到 models/leiting_yolo11n.pt
    .venv\\Scripts\\python.exe tools\\train_combat_yolo.py --train --epochs 60 --batch 32 --imgsz 640
"""

from __future__ import annotations

import argparse
import json
import random
import shutil
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from agent.combat.auto_labeler import (
    MotionColorAutoLabeler,
    detections_to_yolo_lines,
    is_sprint_animation_frame,
    render_detections_overlay,
    write_yolo_data_yaml,
)
from agent.combat.types import COMBAT_CLASSES

# 顶部玩家血条像素检测（避免导入 combat_hud_reco 触发 MaaAgentServer 加载）
PLAYER_HP_ROI = (115, 30, 405, 32)


def _is_player_hp_bar_visible(frame_bgr: object) -> bool:
    import numpy as np

    if not isinstance(frame_bgr, np.ndarray) or frame_bgr.ndim != 3:
        return False
    hx, hy, hw, hh = PLAYER_HP_ROI
    crop = frame_bgr[hy : hy + hh, hx : hx + hw]
    if crop.size == 0:
        return False
    b = crop[:, :, 0].astype(np.float32)
    g = crop[:, :, 1].astype(np.float32)
    r = crop[:, :, 2].astype(np.float32)
    hp_px = ((r > 170) | (g > 150)) & ((np.maximum(r, g) - b) > 55)
    return (float(np.count_nonzero(hp_px)) / float(hp_px.size)) >= 0.12


def record_live_combat_frames(
    raw_dir: Path,
    *,
    seconds: float,
    fps: float,
    adb_path: str,
    adb_address: str,
    mumu_path: str,
    save_all_frames: bool = False,
) -> int:
    import cv2
    from agent.combat.mumu_fast_io import connect_best_adb_controller

    raw_dir.mkdir(parents=True, exist_ok=True)
    ctrl, backend = connect_best_adb_controller(
        adb_path=adb_path,
        adb_address=adb_address,
        mumu_path=mumu_path,
        project_root=PROJECT_ROOT,
        short_side=720,
    )
    print(f"已连接截屏后端：{backend}", flush=True)

    interval = 1.0 / max(2.0, min(30.0, fps))
    saved = 0
    t0 = time.monotonic()
    prefix = time.strftime("%Y%m%d_%H%M%S")
    print(f"开始实机录制战斗画面：目标 {seconds:.0f}s @ {fps:.0f} FPS -> {raw_dir}", flush=True)
    while (time.monotonic() - t0) < seconds:
        step_t0 = time.monotonic()
        ctrl.post_screencap().wait()
        img = ctrl.cached_image
        if img is None:
            continue
        hp_ok = _is_player_hp_bar_visible(img)
        if hp_ok or save_all_frames:
            out_path = raw_dir / f"{prefix}_{saved:05d}.jpg"
            cv2.imwrite(str(out_path), img, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
            saved += 1
        dt = time.monotonic() - step_t0
        if dt < interval:
            time.sleep(interval - dt)
    print(f"录制完成：共采集有效战斗帧 {saved} 张", flush=True)
    return saved


def build_auto_labeled_dataset(
    raw_dir: Path,
    dataset_dir: Path,
    *,
    val_ratio: float = 0.15,
    max_preview: int = 12,
) -> dict[str, int]:
    import cv2

    frames = sorted(list(raw_dir.glob("*.jpg")) + list(raw_dir.glob("*.png")))
    if not frames:
        raise FileNotFoundError(f"未在 {raw_dir} 找到战斗截图，请先运行 --record-live")

    for sub in ("images/train", "images/val", "labels/train", "labels/val", "preview"):
        d = dataset_dir / sub
        if d.exists():
            shutil.rmtree(d)
        d.mkdir(parents=True, exist_ok=True)

    # 先按序列顺序做多帧光流标注，再按随机种子切分训练/验证集
    labeler = MotionColorAutoLabeler()
    prev_bgr = None
    records: list[tuple[Path, list[str], int]] = []
    class_counts = {name: 0 for name in COMBAT_CLASSES}
    preview_step = max(1, len(frames) // max(1, max_preview))
    preview_saved = 0

    skipped_sprint = 0
    for idx, fpath in enumerate(frames):
        bgr = cv2.imread(str(fpath))
        if bgr is None:
            continue
        if bgr.shape[1] != 720 or bgr.shape[0] != 1280:
            bgr = cv2.resize(bgr, (720, 1280), interpolation=cv2.INTER_AREA)

        if is_sprint_animation_frame(bgr):
            skipped_sprint += 1
            prev_bgr = bgr
            continue

        dets = labeler.detect_frame(bgr, prev_bgr=prev_bgr)
        prev_bgr = bgr
        lines = detections_to_yolo_lines(dets, 720, 1280)
        for d in dets:
            class_counts[d.cls_name] += 1
        records.append((fpath, lines, len(dets)))

        if idx % preview_step == 0 and preview_saved < max_preview:
            vis = render_detections_overlay(bgr, dets)
            cv2.imwrite(str(dataset_dir / "preview" / f"preview_{idx:04d}.jpg"), vis, [int(cv2.IMWRITE_JPEG_QUALITY), 88])
            preview_saved += 1

    rng = random.Random(42)
    indices = list(range(len(records)))
    rng.shuffle(indices)
    val_n = max(1, int(len(indices) * val_ratio)) if len(indices) >= 6 else 1
    val_set = set(indices[:val_n])

    train_n = 0
    for idx, (fpath, lines, _cnt) in enumerate(records):
        split = "val" if idx in val_set else "train"
        if split == "train":
            train_n += 1
        dst_img = dataset_dir / "images" / split / fpath.name
        dst_lbl = dataset_dir / "labels" / split / f"{fpath.stem}.txt"
        shutil.copy2(fpath, dst_img)
        dst_lbl.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")

    yaml_path = write_yolo_data_yaml(dataset_dir)
    stats = {
        "total_frames": len(records),
        "skipped_sprint": skipped_sprint,
        "train_frames": train_n,
        "val_frames": len(records) - train_n,
        "preview_saved": preview_saved,
        **{f"cls_{k}": v for k, v in class_counts.items()},
    }
    print(f"YOLO 数据集生成完成：{yaml_path}", flush=True)
    print("DATASET_STATS:", json.dumps(stats, ensure_ascii=False), flush=True)
    return stats


def train_yolo_model(
    dataset_dir: Path,
    *,
    output_model: Path,
    base_weights: str = "yolo11n.pt",
    epochs: int = 50,
    imgsz: int = 640,
    batch: int = 32,
) -> Path:
    import cv2
    import torch
    from ultralytics import YOLO

    yaml_path = dataset_dir / "data.yaml"
    if not yaml_path.exists():
        raise FileNotFoundError(f"缺少 {yaml_path}，请先运行 --auto-label")

    device = 0 if torch.cuda.is_available() else "cpu"
    print(
        f"开始训练 YOLO11n：device={device} "
        f"({torch.cuda.get_device_name(0) if torch.cuda.is_available() else 'CPU'}), "
        f"epochs={epochs}, imgsz={imgsz}, batch={batch}",
        flush=True,
    )
    model = YOLO(base_weights)
    runs_dir = PROJECT_ROOT / "runtime" / "yolo_runs"
    results = model.train(
        data=str(yaml_path),
        epochs=epochs,
        imgsz=imgsz,
        batch=batch,
        device=device,
        workers=2,
        amp=True,
        patience=20,
        project=str(runs_dir),
        name="leiting_combat",
        exist_ok=True,
        verbose=True,
    )

    best_pt = Path(results.save_dir) / "weights" / "best.pt"
    if not best_pt.exists():
        best_pt = Path(results.save_dir) / "weights" / "last.pt"
    output_model.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(best_pt, output_model)
    print(f"已保存定制战斗权重：{output_model}", flush=True)

    # 在验证集抽图做一次真实推理耗时测速与可视预测图保存
    trained = YOLO(str(output_model))
    val_imgs = sorted((dataset_dir / "images" / "val").glob("*.jpg"))[:8]
    pred_dir = dataset_dir / "val_preds"
    pred_dir.mkdir(parents=True, exist_ok=True)
    if val_imgs:
        # Warmup
        sample = cv2.imread(str(val_imgs[0]))
        trained.predict(sample, imgsz=imgsz, device=device, verbose=False)
        t0 = time.perf_counter()
        n_bench = 30
        for _ in range(n_bench):
            trained.predict(sample, imgsz=imgsz, device=device, verbose=False)
        ms = (time.perf_counter() - t0) / n_bench * 1000.0
        print(f"GPU_INFER_BENCH: {ms:.2f} ms/frame ({1000.0 / ms:.1f} FPS)", flush=True)

        for idx, vp in enumerate(val_imgs[:6]):
            res_list = trained.predict(str(vp), imgsz=imgsz, conf=0.25, device=device, verbose=False)
            if res_list:
                plotted = res_list[0].plot()
                cv2.imwrite(str(pred_dir / f"val_pred_{idx:02d}.jpg"), plotted, [int(cv2.IMWRITE_JPEG_QUALITY), 90])

    return output_model


def main() -> int:
    parser = argparse.ArgumentParser(description="《雷霆战机》弹幕 YOLO11n 数据采集与训练脚本")
    parser.add_argument("--raw-dir", default=str(PROJECT_ROOT / "runtime" / "combat_dataset" / "raw_frames"))
    parser.add_argument("--dataset-dir", default=str(PROJECT_ROOT / "runtime" / "combat_dataset"))
    parser.add_argument("--output-model", default=str(PROJECT_ROOT / "models" / "leiting_yolo11n.pt"))
    parser.add_argument("--record-live", action="store_true")
    parser.add_argument("--seconds", type=float, default=45.0)
    parser.add_argument("--fps", type=float, default=10.0)
    parser.add_argument("--save-all-frames", action="store_true")
    parser.add_argument("--adb-path", default=r"H:\Game Files\Netease\MuMu Player 12\nx_main\adb.exe")
    parser.add_argument("--adb-address", default="127.0.0.1:16384")
    parser.add_argument("--mumu-path", default=r"H:\Game Files\Netease\MuMu Player 12")
    parser.add_argument("--auto-label", action="store_true")
    parser.add_argument("--train", action="store_true")
    parser.add_argument("--epochs", type=int, default=50)
    parser.add_argument("--batch", type=int, default=32)
    parser.add_argument("--imgsz", type=int, default=640)
    args = parser.parse_args()

    raw_dir = Path(args.raw_dir)
    dataset_dir = Path(args.dataset_dir)
    if args.record_live:
        record_live_combat_frames(
            raw_dir,
            seconds=args.seconds,
            fps=args.fps,
            adb_path=args.adb_path,
            adb_address=args.adb_address,
            mumu_path=args.mumu_path,
            save_all_frames=args.save_all_frames,
        )
    if args.auto_label:
        build_auto_labeled_dataset(raw_dir, dataset_dir)
    if args.train:
        train_yolo_model(
            dataset_dir,
            output_model=Path(args.output_model),
            epochs=args.epochs,
            batch=args.batch,
            imgsz=args.imgsz,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

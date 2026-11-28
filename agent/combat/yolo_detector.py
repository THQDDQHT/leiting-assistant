from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np

from agent.combat.auto_labeler import MotionColorAutoLabeler
from agent.combat.types import COMBAT_CLASSES, Detection

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_MODEL_PATH = PROJECT_ROOT / "models" / "leiting_yolo11n.pt"

_SHARED_DETECTORS_LOCK = threading.Lock()
_SHARED_DETECTORS: dict[tuple[str, bool], "YoloCombatDetector"] = {}


def get_shared_yolo_detector(
    model_path: str | Path | None = None,
    *,
    allow_fallback: bool = True,
) -> "YoloCombatDetector":
    """进程级复用同一个 CUDA YOLO 模型实例，避免多场连打重复冷加载引发卡顿或死锁。"""
    target = Path(model_path) if model_path else DEFAULT_MODEL_PATH
    try:
        resolved = str(target.resolve())
    except Exception:
        resolved = str(target)
    key = (resolved, bool(allow_fallback))
    with _SHARED_DETECTORS_LOCK:
        det = _SHARED_DETECTORS.get(key)
        if det is None:
            det = YoloCombatDetector(model_path=target, allow_fallback=allow_fallback)
            _SHARED_DETECTORS[key] = det
        else:
            det.reset()
        return det


class YoloCombatDetector:
    """《雷霆战机》实时战斗目标检测器：优先加载 RTX 5060 Ti GPU 上的定制 YOLO11n 模型，
    若模型文件尚不存在或环境缺少 ultralytics/CUDA，则无缝退回到光流+视觉兜底检测器。
    """

    def __init__(
        self,
        model_path: str | Path | None = None,
        *,
        conf_threshold: float = 0.28,
        iou_threshold: float = 0.45,
        imgsz: int = 640,
        allow_fallback: bool = True,
    ) -> None:
        self.model_path = Path(model_path) if model_path else DEFAULT_MODEL_PATH
        self.conf_threshold = float(conf_threshold)
        self.iou_threshold = float(iou_threshold)
        self.imgsz = int(imgsz)
        self.allow_fallback = bool(allow_fallback)

        self._model: Any = None
        self._device: str = "cpu"
        self._half: bool = False
        self._fallback = MotionColorAutoLabeler()
        self.backend_name: str = "uninitialized"
        self._load_model()

    def _load_model(self) -> None:
        if not self.model_path.exists():
            if self.allow_fallback:
                self.backend_name = "motion_color_fallback"
                logger.info("未找到 YOLO 权重 %s，已启用光流+视觉兜底检测器", self.model_path)
                return
            raise FileNotFoundError(f"未找到战斗 YOLO 权重文件：{self.model_path}")

        try:
            import torch
            from ultralytics import YOLO

            self._device = "0" if torch.cuda.is_available() else "cpu"
            self._half = False
            self._model = YOLO(str(self.model_path))
            # 预热一帧消除首次 CUDA kernel 编译延迟（RTX 5060 Ti FP32 实测 ~25ms / 40 FPS 且无警告）
            dummy = np.zeros((640, 384, 3), dtype=np.uint8)
            self._model.predict(
                dummy,
                imgsz=self.imgsz,
                conf=self.conf_threshold,
                iou=self.iou_threshold,
                device=self._device,
                verbose=False,
            )
            gpu_tag = "cuda" if self._device != "cpu" else "cpu"
            self.backend_name = f"yolo11n_{gpu_tag}"
            logger.info("已加载定制战斗 YOLO 模型：%s（backend=%s）", self.model_path, self.backend_name)
        except Exception as exc:
            if not self.allow_fallback:
                raise
            logger.warning("加载 YOLO 模型失败（%s），自动回退至光流+视觉检测器", exc)
            self._model = None
            self.backend_name = "motion_color_fallback"

    def reset(self) -> None:
        self._fallback.reset()

    def detect(
        self,
        frame_bgr: np.ndarray,
        *,
        player_hint: tuple[float, float] | None = None,
    ) -> tuple[list[Detection], float]:
        """执行单帧推理，返回 `(detections, infer_ms)`。"""
        t0 = time.perf_counter()
        if self._model is None:
            dets = self._fallback.detect_frame(frame_bgr, player_hint=player_hint)
            return dets, (time.perf_counter() - t0) * 1000.0

        results = self._model.predict(
            frame_bgr,
            imgsz=self.imgsz,
            conf=self.conf_threshold,
            iou=self.iou_threshold,
            device=self._device,
            verbose=False,
        )
        dets: list[Detection] = []
        if results:
            boxes = results[0].boxes
            if boxes is not None and len(boxes) > 0:
                xyxy = boxes.xyxy.detach().cpu().numpy()
                confs = boxes.conf.detach().cpu().numpy()
                clss = boxes.cls.detach().cpu().numpy().astype(int)
                for (x1, y1, x2, y2), cf, cid in zip(xyxy, confs, clss):
                    if 0 <= cid < len(COMBAT_CLASSES):
                        dets.append(
                            Detection(
                                cls_id=int(cid),
                                cls_name=COMBAT_CLASSES[int(cid)],
                                conf=float(cf),
                                x1=float(x1),
                                y1=float(y1),
                                x2=float(x2),
                                y2=float(y2),
                            )
                        )
        # 过滤战机左右僚机翼尖处低置信度 (<0.55) 紫光回波，避免自机误躲自家僚机
        p_dets = [d for d in dets if d.cls_id == 0]
        if p_dets:
            best_p = max(p_dets, key=lambda d: d.conf)
            px, py = best_p.cx, best_p.cy
        elif player_hint is not None:
            px, py = player_hint
        else:
            px, py = -999.0, -999.0
        if px > 0:
            dets = [
                d
                for d in dets
                if not (
                    d.cls_id == 1
                    and d.conf < 0.55
                    and 82.0 <= abs(d.cx - px) <= 158.0
                    and -32.0 <= (d.cy - py) <= 48.0
                )
            ]
        infer_ms = (time.perf_counter() - t0) * 1000.0
        return dets, infer_ms

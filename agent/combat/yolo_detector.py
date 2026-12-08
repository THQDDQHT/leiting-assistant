from __future__ import annotations

import logging
import queue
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
        if det is None or (det._worker_broken and (det._worker_thread is None or not det._worker_thread.is_alive())):
            det = YoloCombatDetector(model_path=target, allow_fallback=allow_fallback)
            _SHARED_DETECTORS[key] = det
        else:
            det.reset()
        return det


class YoloCombatDetector:
    """《雷霆战机》实时战斗目标检测器：优先加载 RTX 5060 Ti GPU 上的定制 YOLO11n 模型，
    若模型文件尚不存在或环境缺少 ultralytics/CUDA，则无缝退回到光流+视觉兜底检测器。

    所有 PyTorch/CUDA/OpenMP 模型加载与 `predict()` 调用均固定在单一常驻 Python 守护线程执行，
    彻底规避 MaaFramework 多任务切换时跨 C++ 回调线程复用 CUDA/OpenMP 上下文导致的永久死锁。
    """

    def __init__(
        self,
        model_path: str | Path | None = None,
        *,
        conf_threshold: float = 0.28,
        iou_threshold: float = 0.45,
        imgsz: int = 640,
        allow_fallback: bool = True,
        infer_timeout_s: float = 8.0,
    ) -> None:
        self.model_path = Path(model_path) if model_path else DEFAULT_MODEL_PATH
        self.conf_threshold = float(conf_threshold)
        self.iou_threshold = float(iou_threshold)
        self.imgsz = int(imgsz)
        self.allow_fallback = bool(allow_fallback)
        self._infer_timeout_s = max(0.5, float(infer_timeout_s))

        self._model: Any = None
        self._device: str = "cpu"
        self._half: bool = False
        self._fallback = MotionColorAutoLabeler()
        self._fallback_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self.backend_name: str = "uninitialized"
        self.worker_thread_id: int | None = None
        self._req_queue: queue.Queue[tuple[np.ndarray, tuple[float, float] | None, queue.SimpleQueue] | None] = (
            queue.Queue(maxsize=2)
        )
        self._worker_thread: threading.Thread | None = None
        self._worker_broken: bool = False
        self._consecutive_timeouts: int = 0
        self._start_or_fallback()

    def _start_or_fallback(self) -> None:
        if not self.model_path.exists():
            if self.allow_fallback:
                self.backend_name = "motion_color_fallback"
                logger.info("未找到 YOLO 权重 %s，已启用光流+视觉兜底检测器", self.model_path)
                return
            raise FileNotFoundError(f"未找到战斗 YOLO 权重文件：{self.model_path}")

        init_done = threading.Event()
        init_err: list[BaseException] = []

        def _worker_main() -> None:
            self.worker_thread_id = threading.get_ident()
            try:
                self._load_model_on_worker()
            except BaseException as exc:
                init_err.append(exc)
                init_done.set()
                return
            init_done.set()
            if self._model is None:
                return
            while True:
                item = self._req_queue.get()
                if item is None:
                    break
                frame_bgr, player_hint, reply_q = item
                try:
                    dets = self._predict_on_worker(frame_bgr, player_hint=player_hint)
                    reply_q.put((dets, None))
                except BaseException as exc:
                    reply_q.put((None, exc))

        t = threading.Thread(target=_worker_main, name="lt-yolo-cuda-worker", daemon=True)
        self._worker_thread = t
        t.start()
        if not init_done.wait(timeout=45.0):
            with self._state_lock:
                self._worker_broken = True
                self._model = None
                self.backend_name = "motion_color_fallback"
            if not self.allow_fallback:
                raise TimeoutError(f"加载战斗 YOLO 模型超时：{self.model_path}")
            logger.warning("加载 YOLO 模型超过 45s，自动回退至光流+视觉检测器")
            return
        if init_err:
            raise init_err[0]

    def _load_model_on_worker(self) -> None:
        try:
            import torch
            from ultralytics import YOLO

            try:
                torch.set_num_threads(1)
            except Exception:
                pass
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
            with self._state_lock:
                if self._worker_broken:
                    self._model = None
                    return
                self.backend_name = f"yolo11n_{gpu_tag}"
            logger.info(
                "已在独立常驻线程 (tid=%s) 加载定制战斗 YOLO 模型：%s（backend=%s）",
                self.worker_thread_id,
                self.model_path,
                self.backend_name,
            )
        except Exception as exc:
            if not self.allow_fallback:
                raise
            logger.warning("加载 YOLO 模型失败（%s），自动回退至光流+视觉检测器", exc)
            self._model = None
            self.backend_name = "motion_color_fallback"

    def reset(self) -> None:
        with self._fallback_lock:
            self._fallback.reset()

    def close(self) -> None:
        with self._state_lock:
            self._worker_broken = True
        try:
            self._req_queue.put_nowait(None)
        except queue.Full:
            pass

    def _predict_on_worker(
        self,
        frame_bgr: np.ndarray,
        *,
        player_hint: tuple[float, float] | None = None,
    ) -> list[Detection]:
        results = self._model.predict(
            frame_bgr,
            imgsz=self.imgsz,
            conf=self.conf_threshold,
            iou=self.iou_threshold,
            max_det=80,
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
        return dets

    def detect(
        self,
        frame_bgr: np.ndarray,
        *,
        player_hint: tuple[float, float] | None = None,
    ) -> tuple[list[Detection], float]:
        """执行单帧推理，返回 `(detections, infer_ms)`。"""
        t0 = time.perf_counter()
        if (
            self._model is None
            or self._worker_broken
            or self._worker_thread is None
            or not self._worker_thread.is_alive()
        ):
            if not self.allow_fallback:
                raise RuntimeError("YOLO 推理工作线程不可用且未允许兜底回退")
            with self._fallback_lock:
                dets = self._fallback.detect_frame(frame_bgr, player_hint=player_hint)
            return dets, (time.perf_counter() - t0) * 1000.0

        reply_q: queue.SimpleQueue = queue.SimpleQueue()
        try:
            self._req_queue.put((frame_bgr.copy(), player_hint, reply_q), timeout=0.25)
        except queue.Full:
            if not self.allow_fallback:
                raise TimeoutError("YOLO 推理队列已满")
            with self._fallback_lock:
                dets = self._fallback.detect_frame(frame_bgr, player_hint=player_hint)
            return dets, (time.perf_counter() - t0) * 1000.0
        try:
            dets, err = reply_q.get(timeout=self._infer_timeout_s)
        except queue.Empty as exc:
            self._consecutive_timeouts += 1
            if self._consecutive_timeouts >= 3:
                self._worker_broken = True
                self.backend_name = "motion_color_fallback"
            if not self.allow_fallback:
                raise TimeoutError(f"YOLO 单帧推理超过 {self._infer_timeout_s}s") from exc
            logger.error(
                "YOLO 推理工作线程超时 (>%.1fs，连续 %d 次)，本帧回退光流+视觉检测器",
                self._infer_timeout_s,
                self._consecutive_timeouts,
            )
            with self._fallback_lock:
                dets = self._fallback.detect_frame(frame_bgr, player_hint=player_hint)
            return dets, (time.perf_counter() - t0) * 1000.0

        self._consecutive_timeouts = 0
        if err is not None:
            if not self.allow_fallback:
                raise err
            logger.error("YOLO 推理异常（%s），本帧回退至光流+视觉检测器", err)
            with self._fallback_lock:
                dets = self._fallback.detect_frame(frame_bgr, player_hint=player_hint)
            return dets, (time.perf_counter() - t0) * 1000.0

        infer_ms = (time.perf_counter() - t0) * 1000.0
        return dets, infer_ms

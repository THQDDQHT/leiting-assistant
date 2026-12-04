from __future__ import annotations

import itertools
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

CLICK_COORD_SPACE = (720, 1280)


@dataclass
class ScreenFrame:
    frame_id: int
    captured_at: str
    bgr: Any


def ocr_boxes(recognition: Any, *, filtered: bool = False) -> list[dict[str, Any]]:
    raw = getattr(recognition, "filtered_results" if filtered else "all_results", None)
    items = []
    for item in raw or ():
        text = str(getattr(item, "text", "") or "").strip()
        box = list(getattr(item, "box", []) or [])
        if text and len(box) == 4:
            x, y, width, height = map(int, box)
            items.append({
                "text": text,
                "box": [x, y, width, height],
                "center": [x + width // 2, y + height // 2],
                "score": round(float(getattr(item, "score", 0.0) or 0.0), 3),
            })
    return sorted(items, key=lambda item: (item["box"][1], item["box"][0]))


class ScreenObserver:
    """Capture and recognize independently of the gameplay controller and Tasker."""

    def __init__(self, project_root: Path, adb_path: str, adb_address: str) -> None:
        self.project_root = project_root
        self.adb_path = adb_path
        self.adb_address = adb_address
        self.backend = "unconnected"
        self._controller: Any = None
        self._ocr_tasker: Any = None
        self._capture_lock = threading.Lock()
        self._ocr_lock = threading.Lock()
        self._frame_ids = itertools.count(1)

    def _connect(self) -> None:
        from agent.combat.mumu_fast_io import connect_best_adb_controller

        # A separate, read-only ADB capture keeps MuMu's high-rate native handle
        # in the game pilot and avoids sharing the gameplay controller queue.
        self._controller, self.backend = connect_best_adb_controller(
            adb_path=self.adb_path,
            adb_address=self.adb_address,
            project_root=self.project_root,
            short_side=CLICK_COORD_SPACE[0],
        )

    def capture(self) -> ScreenFrame:
        with self._capture_lock:
            if self._controller is None:
                self._connect()
            result = self._controller.post_screencap().wait()
            image = self._controller.cached_image
            if not result.succeeded or image is None or not image.size:
                raise RuntimeError("独立截屏失败")
            if tuple(image.shape[:2]) != CLICK_COORD_SPACE[::-1]:
                raise RuntimeError(f"游戏画面尺寸异常：{image.shape[:2]}")
            return ScreenFrame(
                next(self._frame_ids), datetime.now().astimezone().isoformat(timespec="milliseconds"), image.copy()
            )

    def recognize(
        self, frame: ScreenFrame, *, roi: list[int] | None = None, expected: str | None = None
    ) -> list[dict[str, Any]]:
        from maa.pipeline import JOCR
        from maa.resource import Resource
        from maa.tasker import Tasker

        with self._ocr_lock:
            if self._ocr_tasker is None:
                resource = Resource()
                if not resource.post_bundle(str(self.project_root / "assets" / "resource")).wait().succeeded:
                    raise RuntimeError("独立 OCR 加载资源失败")
                tasker = Tasker()
                if not tasker.bind(resource, self._controller):
                    raise RuntimeError("独立 OCR 绑定失败")
                self._ocr_tasker = tasker
            params = JOCR(expected=[expected] if expected else [], roi=tuple(roi) if roi else (0, 0, 0, 0))
            detail = self._ocr_tasker.post_recognition("OCR", params, frame.bgr).wait().get()
            recognition = detail.nodes[0].recognition if detail and detail.nodes else None
            return ocr_boxes(recognition, filtered=bool(expected))

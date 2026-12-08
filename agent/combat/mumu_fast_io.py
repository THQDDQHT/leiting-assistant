from __future__ import annotations

import ctypes
import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)


def connect_best_adb_controller(
    *,
    adb_path: str,
    adb_address: str,
    mumu_path: str = "",
    project_root: str | Path = ".",
    short_side: int = 720,
) -> tuple[Any, str]:
    """智能连接 MuMu 12 控制器：优先启用 nemu_ipc（交互桌面 Session 1 可达 60~70 FPS），
    并立即校验首帧亮度；若检测到黑帧（如 SSH Session 0 跨会话隔离或窗口最小化）自动切换无损 RawWithGzip。
    """
    from maa.controller import AdbController
    from maa.define import MaaAdbScreencapMethodEnum
    from maa.toolkit import Toolkit

    if hasattr(Toolkit, "set_log_dir"):
        Toolkit.set_log_dir(str(Path(project_root) / "debug"))
    else:
        Toolkit.init_option(str(project_root))

    candidates: list[tuple[str, int, dict[str, Any]]] = []
    if mumu_path and Path(mumu_path).exists():
        candidates.append(
            (
                "mumu_ipc",
                MaaAdbScreencapMethodEnum.Default,
                {"extras": {"mumu": {"enable": True, "path": mumu_path, "index": 0}}},
            )
        )
    candidates.append(("raw_with_gzip", MaaAdbScreencapMethodEnum.RawWithGzip, {}))
    candidates.append(("adb_default", MaaAdbScreencapMethodEnum.Default, {}))

    last_err = ""
    for label, method, cfg in candidates:
        try:
            ctrl = AdbController(
                adb_path=adb_path,
                address=adb_address,
                screencap_methods=method,
                config=cfg,
            )
            ctrl.set_screenshot_target_short_side(short_side)
            if not ctrl.post_connection().wait().succeeded:
                last_err = f"{label} connect failed"
                continue
            mean_v = 0.0
            for probe_idx in range(3):
                if probe_idx > 0:
                    time.sleep(0.15)
                if not ctrl.post_screencap().wait().succeeded:
                    continue
                img = ctrl.cached_image
                mean_v = float(img.mean()) if isinstance(img, np.ndarray) and img.size > 0 else 0.0
                if mean_v >= 2.5:
                    logger.info("MuMu 控制器已就绪：backend=%s (mean=%.1f)", label, mean_v)
                    return ctrl, label
            logger.warning(
                "截屏后端 %s 返回黑帧 (mean=%.2f，常见于 Session 0 跨会话隔离)，自动尝试下一后端",
                label,
                mean_v,
            )
            last_err = f"{label} black frame (mean={mean_v:.2f})"
        except Exception as exc:
            last_err = f"{label} error: {exc}"
            logger.warning("截屏后端 %s 初始化异常：%s", label, exc)

    raise RuntimeError(f"无法建立有效画面连接的 MuMu 控制器 ({adb_address})：{last_err}")


class _NemuDirectTouch:
    """直连 MuMu 12 `external_renderer_ipc.dll` 的毫秒级多指触控通道（<1ms/次，彻底避开 ADB 250ms 阻塞）。"""

    def __init__(self, mumu_path: str | None = None, instance_index: int = 0) -> None:
        self.available = False
        self._lib: Any = None
        self._handle: int = 0
        self._scale_x: float = 1.5
        self._scale_y: float = 1.5
        self._lock = threading.Lock()
        if os.name != "nt":
            return

        root = Path(mumu_path or os.environ.get("LEITING_MUMU_PATH", r"H:\Game Files\Netease\MuMu Player 12"))
        dll_cands = [
            root / "nx_main" / "sdk" / "external_renderer_ipc.dll",
            root / "nx_device" / "15.0" / "shell" / "sdk" / "external_renderer_ipc.dll",
            root / "nx_device" / "12.0" / "shell" / "sdk" / "external_renderer_ipc.dll",
        ]
        for cand in dll_cands:
            if not cand.exists():
                continue
            try:
                lib = ctypes.WinDLL(str(cand))
                if not hasattr(lib, "nemu_input_event_finger_touch_down"):
                    continue
                lib.nemu_connect.argtypes = [ctypes.c_wchar_p, ctypes.c_int]
                lib.nemu_connect.restype = ctypes.c_int
                h = lib.nemu_connect(str(root), int(instance_index))
                if h <= 0:
                    continue
                # 查询原生分辨率（如 1080x1920）计算 720x1280 逻辑坐标缩放比
                w = ctypes.c_int(0)
                ht = ctypes.c_int(0)
                lib.nemu_capture_display.argtypes = [
                    ctypes.c_int,
                    ctypes.c_uint,
                    ctypes.c_int,
                    ctypes.POINTER(ctypes.c_int),
                    ctypes.POINTER(ctypes.c_int),
                    ctypes.c_void_p,
                ]
                lib.nemu_capture_display.restype = ctypes.c_int
                cap_ret = lib.nemu_capture_display(h, 0, 0, ctypes.byref(w), ctypes.byref(ht), None)
                if cap_ret == 0 and w.value > 0 and ht.value > 0:
                    self._scale_x = float(w.value) / 720.0
                    self._scale_y = float(ht.value) / 1280.0
                if hasattr(lib, "nemu_disconnect"):
                    lib.nemu_disconnect.argtypes = [ctypes.c_int]
                    lib.nemu_disconnect.restype = None

                lib.nemu_input_event_finger_touch_down.argtypes = [
                    ctypes.c_int,
                    ctypes.c_int,
                    ctypes.c_int,
                    ctypes.c_int,
                    ctypes.c_int,
                ]
                lib.nemu_input_event_finger_touch_down.restype = ctypes.c_int
                lib.nemu_input_event_finger_touch_up.argtypes = [
                    ctypes.c_int,
                    ctypes.c_int,
                    ctypes.c_int,
                ]
                lib.nemu_input_event_finger_touch_up.restype = ctypes.c_int

                self._lib = lib
                self._handle = h
                self.available = True
                logger.info(
                    "已启用 MuMu nemu_ipc 原生毫秒级多指触控 (scale=%.2fx%.2f)",
                    self._scale_x,
                    self._scale_y,
                )
                return
            except Exception as exc:
                logger.debug("加载 %s 失败：%s", cand, exc)

    def finger_down(self, finger_id: int, x720: float, y1280: float) -> bool:
        with self._lock:
            if not self.available or self._lib is None or self._handle <= 0:
                return False
            nx = int(round(x720 * self._scale_x))
            ny = int(round(y1280 * self._scale_y))
            ret = int(self._lib.nemu_input_event_finger_touch_down(self._handle, 0, int(finger_id), nx, ny))
            if ret != 0:
                logger.warning("nemu finger_down 返回错误码 %d，标记直连通道失效以便自动重连", ret)
                self._close_unlocked()
                return False
            return True

    def finger_up(self, finger_id: int) -> bool:
        with self._lock:
            if not self.available or self._lib is None or self._handle <= 0:
                return False
            ret = int(self._lib.nemu_input_event_finger_touch_up(self._handle, 0, int(finger_id)))
            if ret != 0:
                logger.warning("nemu finger_up 返回错误码 %d，标记直连通道失效", ret)
                self._close_unlocked()
                return False
            return True

    def _close_unlocked(self) -> None:
        if self._lib is not None and self._handle > 0:
            try:
                if hasattr(self._lib, "nemu_disconnect"):
                    self._lib.nemu_disconnect(self._handle)
            except Exception:
                pass
        self.available = False
        self._handle = 0

    def close(self) -> None:
        with self._lock:
            self._close_unlocked()


_SHARED_NEMU_LOCK = threading.Lock()
_SHARED_NEMU_CLIENTS: dict[tuple[str, int], _NemuDirectTouch] = {}


def _get_shared_nemu_direct_touch(
    mumu_path: str | None = None,
    instance_index: int = 0,
) -> _NemuDirectTouch:
    """进程级复用 MuMu nemu_ipc 触控连接，防止连打多场战斗反复 nemu_connect 泄漏句柄。"""
    root_str = str(
        Path(mumu_path or os.environ.get("LEITING_MUMU_PATH", r"H:\Game Files\Netease\MuMu Player 12"))
    )
    key = (root_str.lower(), int(instance_index))
    with _SHARED_NEMU_LOCK:
        client = _SHARED_NEMU_CLIENTS.get(key)
        if client is None or not client.available:
            client = _NemuDirectTouch(mumu_path=mumu_path, instance_index=instance_index)
            _SHARED_NEMU_CLIENTS[key] = client
        return client


@dataclass
class FingerDragConfig:
    # 主手指（contact=0）持续按住区域：在安全中下部相对拖拽，避免碰到底部护盾/爆弹键
    anchor_x: float = 360.0
    anchor_y: float = 960.0
    finger_x_min: float = 110.0
    finger_x_max: float = 610.0
    finger_y_min: float = 520.0
    finger_y_max: float = 1110.0
    # 触控位移放大系数（雷霆战机支持相对拖拽，1.0 表示 1:1 跟手）
    gain: float = 1.0
    # 副手指（contact=1）点击技能坐标
    shield_xy: tuple[int, int] = (638, 1084)
    bomb_xy: tuple[int, int] = (76, 1084)
    # Windows 下优先走 MuMu nemu_ipc 原生多指触控（<1ms），测试或非 MuMu 自动走 controller.post_touch_*
    prefer_direct_nemu_touch: bool = True


def release_game_touches(controller: Any, *, mumu_path: str | None = None) -> None:
    """Explicitly lift both gameplay contacts across both nemu_ipc and MaaFramework touch channels."""
    direct = _get_shared_nemu_direct_touch(mumu_path=mumu_path)
    direct_ok = False
    if direct is not None and direct.available:
        r1 = direct.finger_up(1)
        r2 = direct.finger_up(2)
        direct_ok = bool(r1 and r2)
    if controller is not None and hasattr(controller, "post_touch_up"):
        released = [controller.post_touch_up(contact).wait().succeeded for contact in (0, 1)]
        if not all(released) and not direct_ok:
            raise RuntimeError("无法确认模拟器触点已松开")
    elif not direct_ok and controller is not None:
        raise RuntimeError("无法确认模拟器触点已松开")


class FingerDragController:
    """面向 STG 弹幕游戏的多点持续按住拖拽控制器。

    - Windows MuMu 12 上优先走 `nemu_input_event_finger_touch_down/up`（<1ms 零延迟，确保 30~60 FPS 闭环）；
    - 非 Windows / 单元测试或直连不可用时自动走 MaaFramework `post_touch_down/move/up`；
    - contact=0 持续按住不松手流式跟手走位；释放护盾/爆弹用第二指 contact=1 不中断走位；
    - 退出或异常时务必调用 `release_all()` 确保不会残留按住状态。
    """

    def __init__(
        self,
        controller: Any,
        config: FingerDragConfig | None = None,
        *,
        mumu_path: str | None = None,
    ) -> None:
        self.controller = controller
        self.config = config or FingerDragConfig()
        self._holding = False
        self._finger_x = self.config.anchor_x
        self._finger_y = self.config.anchor_y
        self._supports_touch = all(
            hasattr(controller, m) for m in ("post_touch_down", "post_touch_move", "post_touch_up")
        )
        self._owns_direct = False
        self._direct = (
            _get_shared_nemu_direct_touch(mumu_path=mumu_path)
            if self.config.prefer_direct_nemu_touch
            else None
        )
        self.touch_backend = (
            "nemu_direct_ipc"
            if (self._direct is not None and self._direct.available)
            else ("maafw_touch" if self._supports_touch else "swipe_fallback")
        )

    def _ensure_holding(self) -> None:
        if self._holding:
            return
        self._finger_x = self.config.anchor_x
        self._finger_y = self.config.anchor_y
        if self._direct is not None and self._direct.available:
            if self._direct.finger_down(1, self._finger_x, self._finger_y):
                self._holding = True
                return
        if self._supports_touch:
            self._holding = True
            self.controller.post_touch_down(0, int(self._finger_x), int(self._finger_y), 1).wait()

    def move_delta(self, dx: float, dy: float) -> None:
        """按相对位移 (dx, dy) 平滑操控战机移动。"""
        if abs(dx) < 1.0 and abs(dy) < 1.0:
            return

        use_direct = self._direct is not None and self._direct.available
        if not use_direct and not self._supports_touch:
            sx = int(self.config.anchor_x)
            sy = int(self.config.anchor_y)
            ex = int(max(70, min(650, sx + dx)))
            ey = int(max(450, min(1140, sy + dy)))
            self.controller.post_swipe(sx, sy, ex, ey, 120).wait()
            return

        self._ensure_holding()
        nx = self._finger_x + dx * self.config.gain
        ny = self._finger_y + dy * self.config.gain

        # 若手指超出安全拖拽区，瞬时抬起回锚点再按下（不丢控制权）
        if (
            nx < self.config.finger_x_min
            or nx > self.config.finger_x_max
            or ny < self.config.finger_y_min
            or ny > self.config.finger_y_max
        ):
            if use_direct:
                assert self._direct is not None
                self._direct.finger_up(1)
                self._finger_x = self.config.anchor_x
                self._finger_y = self.config.anchor_y
                self._direct.finger_down(1, self._finger_x, self._finger_y)
            else:
                self.controller.post_touch_up(0).wait()
                self._finger_x = self.config.anchor_x
                self._finger_y = self.config.anchor_y
                self.controller.post_touch_down(0, int(self._finger_x), int(self._finger_y), 1).wait()
            nx = max(self.config.finger_x_min, min(self.config.finger_x_max, self._finger_x + dx * self.config.gain))
            ny = max(self.config.finger_y_min, min(self.config.finger_y_max, self._finger_y + dy * self.config.gain))

        self._finger_x = nx
        self._finger_y = ny
        if use_direct:
            assert self._direct is not None
            self._direct.finger_down(1, nx, ny)
        else:
            self.controller.post_touch_move(0, int(round(nx)), int(round(ny)), 1).wait()

    def tap_skill(self, kind: str) -> None:
        """用第二指触发护盾或爆弹，不打断主手指持续走位。"""
        xy = self.config.shield_xy if kind == "shield" else self.config.bomb_xy
        if self._direct is not None and self._direct.available:
            if self._direct.finger_down(2, xy[0], xy[1]):
                try:
                    time.sleep(0.03)
                finally:
                    self._direct.finger_up(2)
                return
        if self._supports_touch:
            try:
                self.controller.post_touch_down(1, xy[0], xy[1], 1).wait()
                time.sleep(0.035)
            finally:
                try:
                    self.controller.post_touch_up(1).wait()
                except Exception:
                    pass
        else:
            self.controller.post_click(xy[0], xy[1]).wait()

    def release_all(self) -> None:
        if self._direct is not None and self._direct.available:
            try:
                self._direct.finger_up(1)
                self._direct.finger_up(2)
            except Exception:
                pass
            self._holding = False
            return
        if not self._supports_touch:
            self._holding = False
            return
        if self._holding:
            try:
                self.controller.post_touch_up(0).wait()
            except Exception:
                pass
            self._holding = False
        try:
            self.controller.post_touch_up(1).wait()
        except Exception:
            pass

    def close(self) -> None:
        self.release_all()
        if self._owns_direct and self._direct is not None:
            self._direct.close()

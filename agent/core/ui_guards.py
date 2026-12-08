from __future__ import annotations

import functools
import re
from pathlib import Path
from typing import Any, Iterable, Sequence

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# 明确表示扣钻/付费/不可逆资产消耗的弹窗正文关键词
MODAL_SPEND_RISK_KEYWORDS: tuple[str, ...] = (
    "钻石",
    "充值",
    "立即支付",
    "花费",
    "消费",
    "消耗",
    "确认购买",
    "是否使用",
    "扫荡需要花费",
    "出售",
    "确认出售",
    "特惠礼包",
    "首充",
    "点券",
)

_MAX_TRIAL_RE = re.compile(r"试用.{0,3}MAX", re.IGNORECASE)
_CANCEL_BTN_RE = re.compile(r"^(?:取\s*消|放\s*弃|关\s*闭|稍\s*后\s*参\s*与)$")
_CONFIRM_BTN_RE = re.compile(r"^(?:确\s*认|确\s*定)$")


def get_controller(context: Any, controller: Any = None) -> Any:
    """单次 CustomAction 内统一缓存并复用唯一的 MaaFramework controller 句柄，防止重复跨 IPC 获取导致句柄失效。"""
    ctx_dict = getattr(context, "__dict__", None)
    if controller is not None:
        if isinstance(ctx_dict, dict):
            ctx_dict.setdefault("_lt_cached_controller", controller)
        return controller
    if isinstance(ctx_dict, dict) and "_lt_cached_controller" in ctx_dict:
        return ctx_dict["_lt_cached_controller"]
    ctrl = context.tasker.controller
    if isinstance(ctx_dict, dict):
        ctx_dict["_lt_cached_controller"] = ctrl
    return ctrl


def resolve_asset_path(*rel_parts: str) -> Path:
    """兼容源码目录 (`assets/resource/...`) 与 MFAAvalonia 打包目录 (`resource/...`) 解析静态资源路径。"""
    source_candidate = PROJECT_ROOT.joinpath("assets", "resource", *rel_parts)
    if source_candidate.exists():
        return source_candidate
    packed_candidate = PROJECT_ROOT.joinpath("resource", *rel_parts)
    if packed_candidate.exists():
        return packed_candidate
    return source_candidate


@functools.lru_cache(maxsize=1)
def _load_diamond_icon_bgr() -> Any:
    try:
        import cv2
    except Exception:
        return None
    icon_path = resolve_asset_path("image", "boss_diamond_cost.png")
    if not icon_path.exists():
        return None
    img = cv2.imread(str(icon_path))
    return img if img is not None and img.size > 0 else None


def modal_has_diamond_icon_bgr(
    image: Any,
    roi: Sequence[int] = (60, 420, 600, 480),
    threshold: float = 0.82,
) -> bool:
    """检测居中弹窗区域是否出现无文字纯图标钻石标识（如 BOSS 二次确认框「是否使用 [钻石图标] x250进行扫荡？」）。"""
    if not isinstance(image, np.ndarray) or image.ndim != 3:
        return False
    icon = _load_diamond_icon_bgr()
    if icon is None:
        return False
    try:
        import cv2
    except Exception:
        return False
    x, y, w, h = (int(v) for v in roi)
    h_img, w_img = image.shape[:2]
    x1, y1 = max(0, x), max(0, y)
    x2, y2 = min(w_img, x + w), min(h_img, y + h)
    crop = image[y1:y2, x1:x2]
    if crop.shape[0] < icon.shape[0] or crop.shape[1] < icon.shape[1]:
        return False
    _, score, _, _ = cv2.minMaxLoc(cv2.matchTemplate(crop, icon, cv2.TM_CCOEFF_NORMED))
    return float(score) >= threshold


def screen_has_spend_risk(
    texts: Iterable[str],
    *,
    image: Any = None,
    include_buy_word: bool = True,
) -> bool:
    """判断弹窗/界面正文是否存在扣钻、付费或不可逆出售风险（兼容无文字纯图标扣钻弹窗）。"""
    text_list = [str(t or "").strip() for t in texts if str(t or "").strip()]
    merged = "".join(text_list)
    if any(k in merged for k in MODAL_SPEND_RISK_KEYWORDS):
        return True
    if include_buy_word and "购买" in merged:
        return True
    if _MAX_TRIAL_RE.search(merged.replace(" ", "")):
        return True
    if image is not None and modal_has_diamond_icon_bgr(image):
        return True
    return False


def has_cancel_and_confirm_buttons(ocr_boxes: Sequence[Any] | None) -> bool:
    """判断当前界面是否同时出现「取消/放弃」与「确认/确定」双键弹窗（通用清窗器禁止自动点确认）。"""
    if not ocr_boxes:
        return False
    has_cancel = False
    has_confirm = False
    for box in ocr_boxes:
        if isinstance(box, dict):
            raw = str(box.get("text", "") or "")
        elif isinstance(box, (tuple, list)) and len(box) >= 5:
            raw = str(box[4] or "")
        else:
            raw = str(box or "")
        norm = re.sub(r"\s+", "", raw)
        if _CANCEL_BTN_RE.fullmatch(norm):
            has_cancel = True
        elif _CONFIRM_BTN_RE.fullmatch(norm):
            has_confirm = True
        if has_cancel and has_confirm:
            return True
    return False


def is_modal_safe_to_confirm(
    body_texts: Iterable[str],
    *,
    image: Any = None,
    all_boxes: Sequence[Any] | None = None,
) -> bool:
    """通用弹窗清障器在点击「确认/确定」前必须通过的统一安全检查。"""
    if screen_has_spend_risk(body_texts, image=image, include_buy_word=True):
        return False
    if has_cancel_and_confirm_buttons(all_boxes):
        return False
    return True


def extract_ticket_int(text: str | Sequence[str] | None) -> int | None:
    """安全解析门票文本（如 `×4`、` x 4`、`X0` 或独立数字 `0`），过滤「每日凌晨0点重置」误判。"""
    if not text:
        return None
    raw = " ".join(str(t) for t in text) if not isinstance(text, str) else text
    s = raw.strip()
    if not s:
        return None
    m_mul = re.search(r"[xX×]\s*(\d{1,3})", s)
    if m_mul:
        return int(m_mul.group(1))
    if any(bad in s for bad in ("重置", "凌晨", "点", ":", "：")):
        return None
    m_num = re.fullmatch(r"\d{1,3}", s.replace(" ", ""))
    return int(m_num.group(0)) if m_num else None

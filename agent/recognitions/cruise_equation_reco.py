from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Sequence

import numpy as np

from agent.recognitions.diamond_price_reco import ocr_region_texts

BUILD_PRESET_KEYWORDS: dict[str, tuple[str, ...]] = {
    "hit_tank": (
        "检修面板",
        "检修模板",
        "方程重置",
        "反转装置",
        "狂暴协议",
        "拆解协议",
        "维修回路",
        "强力结构",
        "精炼模块",
        "晶化装甲",
        "虹吸模块",
        "自动基站",
        "协同模块",
        "组装模块",
        "稳态过载",
        "转化模块",
        "升级催化",
        "高效模块",
        "震荡催化",
        "无双指令",
        "烈性炸药",
    ),
    "dps_burst": (
        "狂暴协议",
        "稳态过载",
        "无双指令",
        "烈性炸药",
        "震荡催化",
        "升级催化",
        "协同模块",
        "高效模块",
        "转化模块",
        "精炼模块",
        "方程重置",
    ),
}

QUALITY_RANK = {
    "gold": 4,
    "purple": 3,
    "blue": 2,
    "green": 1,
    "unknown": 0,
}


@dataclass(frozen=True)
class EquationCardCandidate:
    index: int
    roi: tuple[int, int, int, int]
    text: str
    quality: str = "unknown"


@dataclass(frozen=True)
class EquationChoice:
    index: int
    roi: tuple[int, int, int, int]
    matched_keyword: str
    quality: str
    reason: str


def estimate_card_quality_bgr(card_bgr: np.ndarray) -> str:
    """根据卡牌顶部与边框的色彩分布估算品质（金 > 紫 > 蓝 > 绿）。"""
    if card_bgr is None or card_bgr.size == 0 or card_bgr.ndim != 3:
        return "unknown"
    h, w = card_bgr.shape[:2]
    band = card_bgr[: max(1, h // 4), :w, :].astype(np.float32)
    b = band[:, :, 0]
    g = band[:, :, 1]
    r = band[:, :, 2]

    # 高饱和像素筛选
    cmax = np.maximum(np.maximum(r, g), b)
    cmin = np.minimum(np.minimum(r, g), b)
    sat = (cmax - cmin) > 45.0
    if not np.any(sat):
        return "unknown"

    gold_mask = sat & (r > 170) & (g > 110) & (b < 110) & ((r - b) > 70)
    purple_mask = sat & (r > 115) & (b > 135) & (g < 120)
    blue_mask = sat & (b > 140) & (r < 115) & ((b - r) > 45) & (b > g + 15)
    green_mask = sat & (g > 130) & (r < 120) & ((g - r) > 35) & (g + 25 >= b)

    counts = {
        "gold": int(np.count_nonzero(gold_mask)),
        "purple": int(np.count_nonzero(purple_mask)),
        "blue": int(np.count_nonzero(blue_mask)),
        "green": int(np.count_nonzero(green_mask)),
    }
    best_quality = max(counts, key=counts.get)
    return best_quality if counts[best_quality] > max(15, int(band.shape[0] * band.shape[1] * 0.01)) else "unknown"


def choose_equation_card(
    candidates: Sequence[EquationCardCandidate],
    *,
    strategy: str = "priority",
    build_preset: str = "hit_tank",
    custom_keywords: Sequence[str] | None = None,
    fallback_index: int = 1,
) -> EquationChoice:
    """在三张巡航方程卡中选出最优项。"""
    if not candidates:
        raise ValueError("候选方程卡列表不能为空")

    # 过滤空白卡槽（单卡或双卡界面时避免 fallback_index 点中空白区域）
    non_empty = [c for c in candidates if c.text.strip() or c.quality != "unknown"]
    active_candidates = non_empty if non_empty else list(candidates)

    keywords = tuple(custom_keywords) if custom_keywords else BUILD_PRESET_KEYWORDS.get(
        build_preset, BUILD_PRESET_KEYWORDS["hit_tank"]
    )

    if strategy == "priority":
        best_rank: int | None = None
        best_card: EquationCardCandidate | None = None
        best_kw = ""
        for card in active_candidates:
            for rank, kw in enumerate(keywords):
                if kw in card.text:
                    if best_rank is None or rank < best_rank:
                        best_rank = rank
                        best_card = card
                        best_kw = kw
                    break
        if best_card is not None:
            return EquationChoice(
                index=best_card.index,
                roi=best_card.roi,
                matched_keyword=best_kw,
                quality=best_card.quality,
                reason=f"命中流派高优关键词：{best_kw}",
            )

    # 品质比较回退（金 > 紫 > 蓝 > 绿）
    ranked_by_quality = sorted(
        active_candidates,
        key=lambda c: (QUALITY_RANK.get(c.quality, 0), -abs(c.index - fallback_index)),
        reverse=True,
    )
    top = ranked_by_quality[0]
    if QUALITY_RANK.get(top.quality, 0) > 0:
        return EquationChoice(
            index=top.index,
            roi=top.roi,
            matched_keyword="",
            quality=top.quality,
            reason=f"按卡牌品质选择：{top.quality}",
        )

    safe_idx = min(max(0, fallback_index), len(active_candidates) - 1)
    chosen = active_candidates[safe_idx]
    return EquationChoice(
        index=chosen.index,
        roi=chosen.roi,
        matched_keyword="",
        quality=chosen.quality,
        reason="关键词与品质均未区分，回退默认卡位",
    )


try:
    from maa.agent.agent_server import AgentServer
    from maa.context import Context
    from maa.custom_recognition import CustomRecognition

    @AgentServer.custom_recognition("LtCruiseEquationReco")
    class LtCruiseEquationReco(CustomRecognition):
        """识别巡航方程选择页，按流派关键词与品质打分返回目标卡牌位置。"""

        def analyze(
            self,
            context: Context,
            argv: CustomRecognition.AnalyzeArg,
        ) -> CustomRecognition.AnalyzeResult:
            param = json.loads(argv.custom_recognition_param or "{}") or {}
            header_texts, _ = ocr_region_texts(context, argv.image, [80, 180, 560, 220])
            header_merged = "".join(header_texts)
            if not any(token in header_merged for token in ("方程", "增益", "选择")):
                return CustomRecognition.AnalyzeResult(box=None, detail={"hit": False})

            card_rois = param.get(
                "card_rois",
                [[0, 410, 240, 480], [240, 410, 240, 480], [480, 410, 240, 480]],
            )
            candidates: list[EquationCardCandidate] = []
            img = argv.image
            for idx, roi in enumerate(card_rois):
                x, y, w, h = [int(v) for v in roi]
                texts, _ = ocr_region_texts(context, img, [x, y, w, h])
                crop = img[y : y + h, x : x + w] if isinstance(img, np.ndarray) else None
                quality = estimate_card_quality_bgr(crop) if crop is not None else "unknown"
                candidates.append(
                    EquationCardCandidate(
                        index=idx,
                        roi=(x, y, w, h),
                        text="".join(texts),
                        quality=quality,
                    )
                )

            choice = choose_equation_card(
                candidates,
                strategy=str(param.get("strategy", "priority")),
                build_preset=str(param.get("build_preset", "hit_tank")),
                custom_keywords=param.get("custom_keywords"),
            )
            return CustomRecognition.AnalyzeResult(
                box=choice.roi,
                detail={
                    "selected_index": choice.index,
                    "matched_keyword": choice.matched_keyword,
                    "quality": choice.quality,
                    "reason": choice.reason,
                },
            )

except ImportError:  # pragma: no cover
    LtCruiseEquationReco = None  # type: ignore[assignment]

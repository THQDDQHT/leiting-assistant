from __future__ import annotations

import json
from typing import Any, Sequence

from agent.core.ocr_utils import contains_all_keywords, extract_single_exact_price


def ocr_region_items(context: Any, image: Any, roi: Sequence[int]) -> list[tuple[str, float]]:
    """调用 MaaFramework 内置 OCR 节点，返回指定区域内所有 (text, score) 条目。"""
    detail = context.run_recognition(
        "Helper_OcrRegion",
        image,
        pipeline_override={
            "Helper_OcrRegion": {
                "recognition": "OCR",
                "roi": list(roi),
            }
        },
    )
    if detail is None or not getattr(detail, "hit", False):
        return []

    results = getattr(detail, "filtered_results", None) or getattr(detail, "all_results", None)
    if not results:
        best = getattr(detail, "best_result", None)
        if best is None:
            return []
        results = [best]

    items: list[tuple[str, float]] = []
    for item in results:
        text = str(getattr(item, "text", "") or "").strip()
        if text:
            score = getattr(item, "score", None)
            items.append((text, float(score) if score is not None else 1.0))
    return items


def ocr_region_texts(context: Any, image: Any, roi: Sequence[int]) -> tuple[list[str], float]:
    """调用 MaaFramework 内置 OCR 节点读取指定 [x, y, w, h] 区域的文本与最低置信度。"""
    items = ocr_region_items(context, image, roi)
    if not items:
        return [], 0.0
    return [t for t, _ in items], min(s for _, s in items)


def keyword_matched_min_confidence(
    items: Sequence[tuple[str, float]],
    required_keywords: Sequence[str],
) -> float:
    """仅对命中必需上下文词条的 OCR 框计算最低置信度，避免大弹窗背景图标噪声误拉低置信度。"""
    if not items:
        return 0.0
    if not required_keywords:
        return min(s for _, s in items)
    matched_scores: list[float] = []
    for kw in required_keywords:
        kw_scores = [s for t, s in items if kw in t]
        if kw_scores:
            matched_scores.append(max(kw_scores))
        else:
            # 词条跨框拼接时仅取实际参与该词条字符的文字框最低置信度，绝不忽略低置信度拆框
            merged = "".join(t for t, _ in items)
            if kw not in merged:
                return 0.0
            start_idx = merged.find(kw)
            end_idx = start_idx + len(kw)
            cursor = 0
            span_scores: list[float] = []
            for t, s in items:
                nxt = cursor + len(t)
                if nxt > start_idx and cursor < end_idx:
                    span_scores.append(s)
                cursor = nxt
            matched_scores.append(min(span_scores) if span_scores else min(s for _, s in items))
    return min(matched_scores) if matched_scores else 0.0


try:
    from maa.agent.agent_server import AgentServer
    from maa.context import Context
    from maa.custom_recognition import CustomRecognition

    @AgentServer.custom_recognition("LtDiamondOfferReco")
    class LtDiamondOfferReco(CustomRecognition):
        """校验单帧扣钻弹窗上下文词条与精确允许价格。"""

        def analyze(
            self,
            context: Context,
            argv: CustomRecognition.AnalyzeArg,
        ) -> CustomRecognition.AnalyzeResult:
            param = json.loads(argv.custom_recognition_param or "{}") or {}
            context_roi = param.get("context_roi", [40, 300, 640, 600])
            price_roi = param.get("price_roi", [100, 600, 520, 420])
            allowed_costs = param.get("allowed_costs", [40, 200])
            required_keywords = param.get("required_keywords", [])
            min_confidence = float(param.get("min_confidence", 0.90))

            ctx_texts, ctx_conf = ocr_region_texts(context, argv.image, context_roi)
            price_texts, price_conf = ocr_region_texts(context, argv.image, price_roi)
            effective_conf = min(ctx_conf, price_conf) if (ctx_texts and price_texts) else 0.0

            if effective_conf < min_confidence:
                return CustomRecognition.AnalyzeResult(
                    box=None,
                    detail={
                        "approved": False,
                        "reason": "ocr_low_confidence",
                        "confidence": effective_conf,
                    },
                )

            if not contains_all_keywords(ctx_texts, required_keywords):
                return CustomRecognition.AnalyzeResult(
                    box=None,
                    detail={
                        "approved": False,
                        "reason": "context_mismatch",
                        "context_texts": ctx_texts,
                    },
                )

            price = extract_single_exact_price(price_texts, allowed_costs)
            if price is None:
                return CustomRecognition.AnalyzeResult(
                    box=None,
                    detail={
                        "approved": False,
                        "reason": "price_mismatch",
                        "price_texts": price_texts,
                    },
                )

            return CustomRecognition.AnalyzeResult(
                box=tuple(int(v) for v in price_roi),
                detail={
                    "approved": True,
                    "price": price,
                    "confidence": effective_conf,
                    "context_texts": ctx_texts,
                    "price_texts": price_texts,
                },
            )

except ImportError:  # pragma: no cover - 无 maafw 本地静态分析环境回退
    LtDiamondOfferReco = None  # type: ignore[assignment]

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Sequence

from agent.core.ocr_utils import contains_all_keywords, extract_single_exact_price
from agent.core.runtime_state import RuntimeSession
from agent.core.spend_ledger import SpendRecord


@dataclass(frozen=True)
class OfferFrame:
    """单帧扣钻界面观测结果。"""

    context_texts: tuple[str, ...]
    price_texts: tuple[str, ...]
    min_confidence: float = 1.0


@dataclass(frozen=True)
class GuardDecision:
    approved: bool
    price: Optional[int]
    reason: str


class AssetSafetyGuard:
    """不可逆资产操作（扣钻 / 出售）的严格安全护栏。

    核心规则：
    1. 至少连续 `required_frames` 帧（默认 2 帧）同时通过上下文语义与精确价格校验；
    2. 两帧读取到的价格必须完全一致，且精确落在 `allowed_costs` 白名单内；
    3. 所有帧 OCR 最低置信度不低于 `min_confidence`；
    4. 本次消费不得突破会话全局钻石预算上限（`SESSION.config.diamond_budget`）。
    """

    def __init__(self, session: RuntimeSession, *, required_frames: int = 2) -> None:
        if required_frames < 2:
            raise ValueError("资产安全护栏至少要求连续 2 帧确认")
        self.session = session
        self.required_frames = required_frames

    def evaluate_purchase(
        self,
        frames: Sequence[OfferFrame],
        *,
        allowed_costs: Sequence[int],
        required_keywords: Sequence[str],
        min_confidence: float = 0.90,
    ) -> GuardDecision:
        if len(frames) < self.required_frames:
            return GuardDecision(
                approved=False,
                price=None,
                reason=f"采样帧数不足：{len(frames)} < {self.required_frames}",
            )

        checked_frames = frames[-self.required_frames :]
        prices: list[int] = []
        for idx, frame in enumerate(checked_frames, 1):
            if frame.min_confidence < min_confidence:
                return GuardDecision(
                    approved=False,
                    price=None,
                    reason=(
                        f"第 {idx} 帧 OCR 置信度不足："
                        f"{frame.min_confidence:.3f} < {min_confidence:.2f}"
                    ),
                )
            if not contains_all_keywords(frame.context_texts, required_keywords):
                return GuardDecision(
                    approved=False,
                    price=None,
                    reason=f"第 {idx} 帧未同时命中必需上下文词条：{list(required_keywords)}",
                )
            price = extract_single_exact_price(frame.price_texts, allowed_costs)
            if price is None:
                return GuardDecision(
                    approved=False,
                    price=None,
                    reason=(
                        f"第 {idx} 帧未能唯一精确识别允许价格 {list(allowed_costs)}，"
                        f"实际文本={list(frame.price_texts)}"
                    ),
                )
            prices.append(price)

        if len(set(prices)) != 1:
            return GuardDecision(
                approved=False,
                price=None,
                reason=f"连续帧价格不一致：{prices}",
            )

        confirmed_price = prices[0]
        if not self.session.can_spend(confirmed_price):
            return GuardDecision(
                approved=False,
                price=confirmed_price,
                reason=(
                    f"超出全局钻石预算：本次需 {confirmed_price}，"
                    f"剩余预算 {self.session.diamonds_remaining_budget}"
                ),
            )

        return GuardDecision(
            approved=True,
            price=confirmed_price,
            reason="连续两帧语义、价格与预算校验全部通过",
        )

    def reserve_purchase(
        self,
        frames: Sequence[OfferFrame],
        *,
        action_kind: str,
        allowed_costs: Sequence[int],
        required_keywords: Sequence[str],
        min_confidence: float = 0.90,
        max_revives: int | None = None,
    ) -> tuple[SpendRecord | None, str]:
        decision = self.evaluate_purchase(
            frames,
            allowed_costs=allowed_costs,
            required_keywords=required_keywords,
            min_confidence=min_confidence,
        )
        if not decision.approved or decision.price is None:
            return None, decision.reason
        try:
            return self.session.reserve_spend(
                action_kind, decision.price, decision.reason, max_revives=max_revives
            ), decision.reason
        except RuntimeError as exc:
            return None, str(exc)

    @staticmethod
    def is_wreck_sale_allowed(
        item_key: str,
        *,
        sale_enabled: bool,
        whitelist: Sequence[str],
    ) -> bool:
        """残骸出售必须显式开启总开关且严格命中白名单。"""
        if not sale_enabled:
            return False
        return item_key in set(whitelist)

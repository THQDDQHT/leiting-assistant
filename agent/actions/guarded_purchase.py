from __future__ import annotations

import json
import logging
import time
from typing import Any, Sequence

from agent.core.ocr_utils import parse_remaining_count
from agent.core.runtime_state import SESSION
from agent.core.safety_guard import AssetSafetyGuard, OfferFrame
from agent.core.stop import stop_requested
from agent.core.ui_guards import get_controller, screen_has_spend_risk
from agent.recognitions.diamond_price_reco import (
    keyword_matched_min_confidence,
    ocr_region_items,
    ocr_region_texts,
)

logger = logging.getLogger(__name__)

# 已校准扣钻场景的默认参数底座（防止 MaaFramework pipeline_override 整块替换 custom_action_param 时丢失字段）
ACTION_KIND_DEFAULTS: dict[str, dict[str, Any]] = {
    "stamina": {
        "expected_costs": [50, 100, 150, 200],
        "context_roi": [180, 270, 360, 90],
        "price_roi": [90, 735, 230, 85],
        "count_roi": [70, 685, 270, 55],
        "buy_target": [203, 776],
        "required_keywords": ["体力购买"],
    },
}


def resolve_guarded_purchase_params(raw_param: dict[str, Any] | None) -> dict[str, Any]:
    """合并已校准的场景默认参数与外部覆写参数，避免局部覆写清空价格白名单或 ROI。"""
    param = dict(raw_param or {})
    action_kind = str(param.get("action_kind", "generic_purchase"))
    defaults = ACTION_KIND_DEFAULTS.get(action_kind, {})
    merged: dict[str, Any] = dict(defaults)
    for k, v in param.items():
        if v is None:
            continue
        if isinstance(v, (list, tuple)) and len(v) == 0 and k in defaults:
            continue
        merged[k] = v
    merged.setdefault("action_kind", action_kind)
    return merged


def _read_remaining_count(context: Any, image: Any, count_roi: Sequence[int] | None) -> int | None:
    if not count_roi:
        return None
    texts, _ = ocr_region_texts(context, image, count_roi)
    return parse_remaining_count(" ".join(texts))


def capture_offer_frames(
    context: Any,
    *,
    context_roi: Sequence[int],
    price_roi: Sequence[int],
    required_keywords: Sequence[str] = (),
    frame_count: int = 2,
    poll_interval: float = 0.35,
    controller: Any = None,
) -> list[OfferFrame]:
    """连续采样多帧扣钻页面并提取上下文与价格 OCR。"""
    ctrl = get_controller(context, controller)
    frames: list[OfferFrame] = []
    for idx in range(frame_count):
        if idx > 0 and poll_interval > 0:
            time.sleep(poll_interval)
        ctrl.post_screencap().wait()
        image = ctrl.cached_image
        ctx_items = ocr_region_items(context, image, context_roi)
        ctx_texts = [t for t, _ in ctx_items]
        ctx_conf = keyword_matched_min_confidence(ctx_items, required_keywords)
        price_texts, price_conf = ocr_region_texts(context, image, price_roi)
        min_conf = min(ctx_conf, price_conf) if (ctx_texts and price_texts) else 0.0
        frames.append(
            OfferFrame(
                context_texts=tuple(ctx_texts),
                price_texts=tuple(price_texts),
                min_confidence=min_conf,
            )
        )
    return frames


def execute_guarded_purchase(
    context: Any,
    *,
    action_kind: str,
    allowed_costs: Sequence[int],
    required_keywords: Sequence[str],
    context_roi: Sequence[int],
    price_roi: Sequence[int],
    buy_target: Sequence[int],
    count_roi: Sequence[int] | None = None,
    min_confidence: float = 0.90,
    confirm_frames: int = 2,
    poll_interval: float = 0.35,
    post_click_wait: float = 1.0,
    controller: Any = None,
    max_revives: int | None = None,
) -> tuple[bool, int, str]:
    """执行单次带双帧护栏的扣钻点击。若提供 count_roi，则要求购买前剩余>0且购买后次数减少。"""
    ctrl = get_controller(context, controller)
    before_remaining: int | None = None
    if count_roi:
        ctrl.post_screencap().wait()
        before_remaining = _read_remaining_count(context, ctrl.cached_image, count_roi)
        if before_remaining is None:
            return False, 0, "未能读清剩余购买次数，保守停止"
        if before_remaining <= 0:
            return False, 0, "今日剩余购买次数已为 0"

    guard = AssetSafetyGuard(SESSION, required_frames=confirm_frames)
    frames = capture_offer_frames(
        context,
        context_roi=context_roi,
        price_roi=price_roi,
        required_keywords=required_keywords,
        frame_count=confirm_frames,
        poll_interval=poll_interval,
        controller=ctrl,
    )
    reservation, reason = guard.reserve_purchase(
        frames,
        action_kind=action_kind,
        allowed_costs=allowed_costs,
        required_keywords=required_keywords,
        min_confidence=min_confidence,
        max_revives=max_revives,
    )
    if reservation is None:
        return False, 0, reason
    if stop_requested():
        SESSION.resolve_spend(reservation, clicked=False)
        return False, 0, "任务已停止"

    if not ctrl.post_click(int(buy_target[0]), int(buy_target[1])).wait().succeeded:
        return False, 0, "扣钻触控未获确认，账本保留待核实记录"
    if post_click_wait > 0:
        time.sleep(post_click_wait)

    # 仅在确认弹出「恭喜获得 / 获得奖励 / 领取成功」且无付费风险时清理领奖回执，严禁误点其他二次确认窗
    if stop_requested():
        return False, 0, "已发送扣钻触控，交接后须核对到账"
    ctrl.post_screencap().wait()
    post_img = ctrl.cached_image
    post_body, _ = ocr_region_texts(context, post_img, [80, 160, 560, 480])
    post_merged = "".join(post_body)
    is_reward_modal = any(k in post_merged for k in ("恭喜获得", "获得奖励", "领取成功"))
    if is_reward_modal and not screen_has_spend_risk(post_body, image=post_img, include_buy_word=True):
        claim_detail = context.run_recognition(
            "Helper_OcrRegion",
            post_img,
            pipeline_override={
                "Helper_OcrRegion": {
                    "recognition": "OCR",
                    "expected": "^领\\s*取$|^确\\s*定$|^确\\s*认$",
                    "roi": [160, 720, 400, 460],
                }
            },
        )
        if not stop_requested() and claim_detail and getattr(claim_detail, "hit", False) and getattr(claim_detail, "box", None):
            cx, cy, cw, ch = claim_detail.box
            ctrl.post_click(cx + cw // 2, cy + ch // 2).wait()
            time.sleep(0.6)
            ctrl.post_screencap().wait()
            post_img = ctrl.cached_image

    if count_roi and before_remaining is not None:
        after_remaining = _read_remaining_count(context, post_img, count_roi)
        if after_remaining is None or after_remaining >= before_remaining:
            return (
                False,
                0,
                f"点击后剩余次数未减少（before={before_remaining}, after={after_remaining}），已停止",
            )

    SESSION.resolve_spend(reservation, clicked=True)
    return True, reservation.amount, "已确认并完成单次购买"


try:
    from maa.agent.agent_server import AgentServer
    from maa.context import Context
    from maa.custom_action import CustomAction

    @AgentServer.custom_action("LtGuardedPurchaseAction")
    class LtGuardedPurchaseAction(CustomAction):
        """通用受保护扣钻动作：用于购买体力、战队 50 钻捐献等场景。"""

        def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
            raw_param = json.loads(argv.custom_action_param or "{}") or {}
            param = resolve_guarded_purchase_params(raw_param)
            action_kind = str(param.get("action_kind", "generic_purchase"))
            max_purchases = int(param.get("max_purchases", 0))
            if max_purchases <= 0:
                logger.info("扣钻动作 %s 配置为 0 次，直接跳过", action_kind)
                return True

            expected_costs = [int(x) for x in param.get("expected_costs", [])]
            required_keywords = [str(k) for k in param.get("required_keywords", [])]
            context_roi = param.get("context_roi", [60, 260, 600, 620])
            price_roi = param.get("price_roi", [120, 660, 480, 200])
            count_roi = param.get("count_roi")
            buy_target = param.get("buy_target", [360, 770])
            min_confidence = float(param.get("min_confidence", 0.90))

            controller = get_controller(context)
            purchased = 0
            total_cost = 0
            stop_reason = ""
            for idx in range(1, max_purchases + 1):
                ok, cost, reason = execute_guarded_purchase(
                    context,
                    action_kind=action_kind,
                    allowed_costs=expected_costs,
                    required_keywords=required_keywords,
                    context_roi=context_roi,
                    price_roi=price_roi,
                    count_roi=count_roi,
                    buy_target=buy_target,
                    min_confidence=min_confidence,
                    controller=controller,
                )
                if not ok:
                    stop_reason = reason
                    logger.info(
                        "扣钻动作 %s 在第 %d/%d 次安全停止：%s",
                        action_kind,
                        idx,
                        max_purchases,
                        reason,
                    )
                    SESSION.add_note(f"{action_kind} 已购买 {purchased} 次后停止：{reason}")
                    break
                purchased += 1
                total_cost += cost
                logger.info("扣钻动作 %s 第 %d 次完成（-%d 钻）", action_kind, purchased, cost)

            if action_kind == "stamina":
                remaining = None
                if count_roi and not stop_requested():
                    controller.post_screencap().wait()
                    remaining = _read_remaining_count(context, controller.cached_image, count_roi)
                stamina_status = (
                    "warning"
                    if remaining != 0 and bool(stop_reason) and max_purchases > 0
                    else None
                )
                SESSION.update_task_evidence(
                    "daily_stamina_friends",
                    metrics={"钻石买体次数": purchased, "买体耗钻": total_cost, "剩余可买次数": remaining},
                    status=stamina_status,
                    message=f"钻石买体 {purchased} 次（-{total_cost}钻）"
                    + (f"｜{stop_reason}" if stop_reason else ""),
                )
            elif action_kind == "team_donate":
                SESSION.update_task_evidence(
                    "team_daily",
                    metrics={"钻石捐献次数": purchased, "捐献耗钻": total_cost},
                )

            return True

except ImportError:  # pragma: no cover
    LtGuardedPurchaseAction = None  # type: ignore[assignment]

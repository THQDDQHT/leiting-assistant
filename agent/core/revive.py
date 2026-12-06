from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Sequence

from agent.core.ocr_utils import extract_single_exact_price
from agent.core.runtime_state import RuntimeSession
from agent.core.safety_guard import AssetSafetyGuard, OfferFrame

REVIVE_PRICES = (20, 40)
PRICE_BY_REMAINING = {4: 20, 3: 40}
MAX_PAID_REVIVES = 2
REVIVE_ROI = [100, 510, 540, 191]


@dataclass(frozen=True)
class ReviveScreen:
    items: list[dict[str, Any]]
    hud: bool = False


@dataclass(frozen=True)
class ReviveResult:
    kind: str
    reason: str = ""
    price: int = 0


def _in_region(item: dict[str, Any], x1: int, y1: int, x2: int, y2: int) -> bool:
    x, y = item["center"]
    return x1 <= x <= x2 and y1 <= y <= y2


def revive_chances(screen: ReviveScreen) -> tuple[int, str, float] | None:
    for item in screen.items:
        if not _in_region(item, 140, 527, 570, 581) or item["score"] < .90:
            continue
        if match := re.fullmatch(r"本局还有(\d)次复活机会", re.sub(r"\s+", "", item["text"])):
            return int(match[1]), item["text"], item["score"]
    return None


def _paid_quote(screen: ReviveScreen, expected: int) -> tuple[OfferFrame, tuple[int, int]] | None:
    title = revive_chances(screen)
    if title is None or PRICE_BY_REMAINING.get(title[0]) != expected:
        return None
    controls = [
        item for item in screen.items
        if _in_region(item, 125, 625, 443, 682) and item["score"] >= .90
    ]
    labels = tuple(item["text"] for item in controls)
    if extract_single_exact_price(labels, [expected]) != expected or not any("复活" in label for label in labels):
        return None
    buttons = [
        item for item in controls if extract_single_exact_price([item["text"]], [expected]) == expected
    ]
    if len(buttons) != 1:
        return None
    button = buttons[0]
    return OfferFrame((title[1],), labels, min(title[2], button["score"])), tuple(button["center"])


def handle_revive(
    session: RuntimeSession,
    initial: ReviveScreen,
    capture: Callable[[], ReviveScreen],
    click: Callable[[tuple[int, int]], bool],
    *,
    action_kind: str,
    stopped: Callable[[], bool],
    allow_free: bool = False,
    allow_paid: bool = False,
    allowed_prices: Sequence[int] = REVIVE_PRICES,
    expected_price: int | None = None,
    auto_decline: bool = True,
    paid_revives_used: int = 0,
) -> ReviveResult:
    def verify_transition(free: bool) -> bool:
        for _ in range(6):
            if stopped():
                break
            time.sleep(.4)
            frame = capture()
            if revive_chances(frame) is None and (frame.hud if free else bool(frame.items) or frame.hud):
                return True
        return False

    title = revive_chances(initial)
    if not title or stopped():
        return ReviveResult("none", "未确认复活弹窗")
    price = PRICE_BY_REMAINING.get(title[0])
    reason = "游戏已进入第三档或更高档的复活"
    right_zone_has_cost = any(
        _in_region(other, 415, 605, 650, 700)
        and bool(re.search(r"\d|购买|钻石|元", other["text"]))
        for other in initial.items
    )
    if allow_free and title[0] >= 1 and not right_zone_has_cost:
        for item in initial.items:
            text = item["text"]
            if (
                _in_region(item, 441, 620, 625, 690) and item["score"] >= .62
                and re.search(r"复活$|免广告|观看广告|^免费$", text)
                and not re.search(r"\d|购买|钻石|元", text)
            ):
                if stopped():
                    return ReviveResult("none", "任务已停止")
                session.add_note(f"{action_kind} 检测到复活窗，选择免费复活 {tuple(item['center'])}")
                if click(tuple(item["center"])) and verify_transition(free=True):
                    return ReviveResult("free_revive", "战斗画面已恢复")
                return ReviveResult("unconfirmed", "免费复活后未确认恢复战斗")
    if price is not None:
        reason = "本轮未开启此复活价格或已达两次上限"
        if (
            allow_paid and price in allowed_prices
            and (expected_price is None or expected_price == price)
            and max(paid_revives_used, session.paid_revives_used) < MAX_PAID_REVIVES
        ):
            quotes = []
            for index in range(2):
                if stopped():
                    return ReviveResult("none", "任务已停止")
                if index:
                    time.sleep(.30)
                quote = _paid_quote(capture(), price)
                if quote is None:
                    break
                quotes.append(quote)
            reason = "未确认两帧相同的复活价格及按钮位置"
            if len(quotes) == 2 and max(abs(a - b) for a, b in zip(quotes[0][1], quotes[1][1])) <= 12:
                charge, reason = AssetSafetyGuard(session).reserve_purchase(
                    [quote[0] for quote in quotes],
                    action_kind=action_kind, allowed_costs=[price],
                    required_keywords=["复活机会"], max_revives=MAX_PAID_REVIVES,
                )
                if charge is not None:
                    if stopped():
                        session.resolve_spend(charge, clicked=False)
                        return ReviveResult("none", "任务已停止")
                    if not click(quotes[-1][1]):
                        return ReviveResult("pending", "复活触控未获确认")
                    for _ in range(5):
                        time.sleep(.40)
                        if stopped():
                            break
                        frame = capture()
                        if frame.hud and revive_chances(frame) is None:
                            session.resolve_spend(charge, clicked=True)
                            return ReviveResult("paid_revive", price=price)
                    return ReviveResult("pending", "复活已点击，恢复战斗待核实")
    if not auto_decline or stopped():
        return ReviveResult("none", reason)
    session.add_note(f"{action_kind} 选择放弃复活：{reason}")
    if click((614, 558)) and verify_transition(free=False):
        return ReviveResult("declined", reason)
    return ReviveResult("unconfirmed", "放弃复活后弹窗仍在或画面未确认")

from __future__ import annotations

from unittest.mock import MagicMock

import cv2
import numpy as np

from agent.actions.endless_tournament import (
    EVENTS,
    HOME_BUTTON,
    _championship_eliminated,
    _championship_verdict,
    _claim_championship_prize,
    _dismiss_championship_prize,
    _exact,
)
from agent.actions.treasure_star import claim_badge, star_balance


def test_star_balance_uses_the_unique_purse_count():
    assert star_balance([("×32", .86)]) == 32
    assert star_balance([("X 31", .95), ("8", .99)]) == 31
    assert star_balance([("X 31", .95), ("×32", .91)]) is None
    assert star_balance([("×32", .67)]) is None


def test_star_badge_checks_only_the_unpriced_banner():
    screen = np.zeros((1280, 720, 3), dtype=np.uint8)
    cv2.circle(screen, (125, 1170), 17, (20, 20, 225), -1)
    cv2.line(screen, (125, 1163), (125, 1175), (255, 255, 255), 2)
    assert claim_badge(screen) is None
    cv2.circle(screen, (414, 330), 17, (20, 20, 225), -1)
    cv2.line(screen, (414, 323), (414, 335), (255, 255, 255), 2)
    assert claim_badge(screen) == (414, 330)


def test_tournament_entry_does_not_match_world_competition():
    items = [
        (590, 690, 100, 27, "世界竞赛"),
        (596, 745, 110, 28, "无尽争霸赛"),
        (597, 797, 110, 28, "限时小组赛"),
    ]
    assert _exact(items, EVENTS["championship"].title, HOME_BUTTON) == (651, 759)
    assert _exact(items, EVENTS["group"].title, HOME_BUTTON) == (652, 811)
    assert _exact(items[:1], EVENTS["championship"].title, HOME_BUTTON) is None
    assert _exact(items[:1], EVENTS["group"].title, HOME_BUTTON) is None


def test_championship_settlement_requires_event_title():
    banner = (202, 236, 312, 75, "挑站胜利")
    assert _championship_verdict([banner]) is None
    title = (264, 334, 175, 35, "无尽争霸赛")
    assert _championship_verdict([banner, title]) == "胜利"
    defeat_banner = (202, 236, 312, 75, "挑站铁败")
    defeat_badge = (569, 477, 54, 47, "败")
    assert _championship_verdict([defeat_banner, title, defeat_badge]) == "失败"
    assert _championship_eliminated("剩余玩家5/100很遗憾，本轮竞赛你止步于此，再接再厉哦!失败获得200")
    assert not _championship_eliminated("剩余玩家16/100失败获得200开始竞赛")


def test_championship_prize_only_dismisses_a_received_reward(monkeypatch):
    monkeypatch.setattr("agent.actions.endless_tournament.stop_requested", lambda: False)
    controller = MagicMock()
    title = (299, 258, 124, 32, "钻石星球")
    received = (269, 647, 124, 32, "你分到了")
    assert not _dismiss_championship_prize(controller, [title])
    controller.post_click.assert_not_called()
    assert _dismiss_championship_prize(controller, [title, received])
    controller.post_click.assert_called_once_with(360, 1040)
    controller.post_click.reset_mock()
    header = (220, 238, 280, 49, "恭喜获得")
    diamond = (328, 562, 64, 28, "钻石")
    claim = (319, 1058, 82, 40, "领取")
    assert not _claim_championship_prize(controller, [diamond, claim])
    controller.post_click.assert_not_called()
    assert _claim_championship_prize(controller, [header, diamond, claim])
    controller.post_click.assert_called_once_with(360, 1078)

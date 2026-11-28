import numpy as np

from agent.recognitions.cruise_equation_reco import (
    EquationCardCandidate,
    choose_equation_card,
    estimate_card_quality_bgr,
)


def test_choose_equation_prefers_highest_priority_keyword():
    cards = [
        EquationCardCandidate(0, (0, 410, 240, 480), "晶化装甲 提升防御", "gold"),
        EquationCardCandidate(1, (240, 410, 240, 480), "检修面板 受击回血", "blue"),
        EquationCardCandidate(2, (480, 410, 240, 480), "烈性炸药 提升伤害", "purple"),
    ]
    choice = choose_equation_card(cards, strategy="priority", build_preset="hit_tank")
    assert choice.index == 1
    assert choice.matched_keyword == "检修面板"


def test_choose_equation_falls_back_to_highest_quality_when_no_keyword():
    cards = [
        EquationCardCandidate(0, (0, 410, 240, 480), "未知词条A", "blue"),
        EquationCardCandidate(1, (240, 410, 240, 480), "未知词条B", "green"),
        EquationCardCandidate(2, (480, 410, 240, 480), "未知词条C", "gold"),
    ]
    choice = choose_equation_card(cards, strategy="priority", build_preset="hit_tank")
    assert choice.index == 2
    assert choice.quality == "gold"


def test_estimate_card_quality_bgr_distinguishes_gold_and_purple():
    gold_img = np.zeros((100, 100, 3), dtype=np.uint8)
    gold_img[:25, :] = (30, 175, 240)  # BGR gold
    assert estimate_card_quality_bgr(gold_img) == "gold"

    purple_img = np.zeros((100, 100, 3), dtype=np.uint8)
    purple_img[:25, :] = (200, 60, 170)  # BGR purple
    assert estimate_card_quality_bgr(purple_img) == "purple"

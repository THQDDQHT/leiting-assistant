from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import cv2
import numpy as np

from agent.actions import boss_daily, daily_panel, equipment_growth, quick_evolution, team_daily, warehouse_clean
from agent.actions.evil_arena_director import (
    EvilArenaEquationPlanner,
    identify_debuff_key,
)
from agent.actions.star_tower_director import _has_beacon_red_dot_bgr
from agent.actions.void_rift_director import is_free_workshop_offer_safe
from agent.core.runtime_state import RuntimeSession
from agent.mcp_server import LeitingMcpRuntime, TASK_ENTRY_MAP
from agent.recognitions.cruise_equation_reco import EquationCardCandidate


ROOT = Path(__file__).resolve().parents[1]


def test_auto_equip_removed_and_user_growth_preserved():
    assert not hasattr(equipment_growth, "equip_first_team")
    assert equipment_growth.todays_targets() == {}

    p05 = json.loads((ROOT / "assets/resource/pipeline/05_challenges.json").read_text(encoding="utf-8"))
    assert p05["Endless_RunDirector"]["custom_action_param"]["equip_preset_mode"] == "off"

    iface = json.loads((ROOT / "assets/interface.json").read_text(encoding="utf-8"))
    assert iface["option"]["opt_endless_equip_preset"]["default_case"] == "off"


def test_quick_evolution_purple_output_supports_multi_card_layout_and_exp_parse():
    img = np.zeros((1280, 720, 3), dtype=np.uint8)
    assert not quick_evolution.purple_output(img)

    # 2-card layout: left card at x=272..296 is purple, right card is blue
    img[960:982, 272:296] = [60, 18, 45]
    img[960:982, 385:445] = [80, 36, 15]
    assert quick_evolution.purple_output(img)

    page = object.__new__(daily_panel.Panel)
    page.items = [
        (305, 184, 109, 32, "天穹掠影"),
        (311, 708, 153, 28, "EXP0/294490"),
    ]
    assert quick_evolution.preview_equipment_name(page) == "天穹掠影"
    assert quick_evolution.parse_preview_exp(page) == (0, 294490)

    # Row thumbnail pre-filter: blue bar passes, green bar skipped
    list_img = np.zeros((1280, 720, 3), dtype=np.uint8)
    list_img[265:287, 165:215] = [159, 70, 33]
    list_img[407:429, 165:215] = [60, 104, 16]
    assert quick_evolution.row_has_blue_thumbnail(list_img, 241)
    assert not quick_evolution.row_has_blue_thumbnail(list_img, 383)


def test_boss_quote_clamps_roi_before_adjacent_stamina_icon(monkeypatch):
    page = object.__new__(daily_panel.Panel)
    page.context = None
    page.image = np.zeros((1280, 720, 3), dtype=np.uint8)
    icon = cv2.imread(str(boss_daily.COST_ICON))
    page.image[859 : 859 + icon.shape[0], 438 : 438 + icon.shape[1]] = icon
    # Place a bright yellow lightning stamina icon ~36px to the right of diamond icon (just after "50")
    x_right_of_icon = 438 + icon.shape[1]
    page.image[856:888, x_right_of_icon + 38 : x_right_of_icon + 52] = [20, 200, 235]
    page.items = [
        (190, 253, 335, 39, "扫荡-猎杀原型体极难"),
        (285, 740, 145, 43, "扫荡1次"),
        (42, 798, 637, 33, "当前BOSS今日还可挑战1次,BOSS模式今日还可挑战1次"),
        (169, 854, 150, 34, "扫荡需要花费："),
    ]
    seen_rois = []

    def fake_ocr(ctx, img, roi):
        seen_rois.append(roi)
        return [("50", 0.99)]

    monkeypatch.setattr(boss_daily, "ocr_region_items", fake_ocr)
    quote = boss_daily.read_quote(page, icon)
    assert quote is not None and quote[1:4] == (1, 1, 50)
    # ROI width must stop strictly before the stamina icon (<= 40px, NOT 92px!)
    assert seen_rois[0][2] <= 40


def test_rotating_events_pipeline_has_reward_popup_jumpbacks_and_home_rewards_action():
    p02 = json.loads((ROOT / "assets/resource/pipeline/02_daily_basics.json").read_text(encoding="utf-8"))
    rot_next = p02["Task_RotatingEvents"]["next"]
    assert "[JumpBack]Popup_RewardClaim" in rot_next
    assert "[JumpBack]Popup_TreasureChestTap" in rot_next
    assert p02["HomeReward_PopupReady"]["custom_action"] == "LtClaimHomeRewards"


def test_exp_synthesis_dialog_synthesizes_more_than_three_rounds_and_both_tabs(monkeypatch):
    ctrl = MagicMock()
    clicks = []
    tab_state = {"cur": "魔方合成", "cube": 5, "wreck": 2}

    def fake_ocr_click(ctx, controller, expected, roi, wait_s=0.9):
        if expected == "魔方合成":
            tab_state["cur"] = "魔方合成"
            return True
        if expected == "残骸合成":
            tab_state["cur"] = "残骸合成"
            return True
        if "合" in expected:
            key = "cube" if tab_state["cur"] == "魔方合成" else "wreck"
            if tab_state[key] > 0:
                tab_state[key] -= 1
                clicks.append(key)
                return True
        return False

    monkeypatch.setattr(warehouse_clean, "_ocr_click", fake_ocr_click)
    monkeypatch.setattr(warehouse_clean, "_dismiss_reward_popups", lambda *a, **kw: 0)
    monkeypatch.setattr(warehouse_clean, "_wait_and_dismiss_synthesis_receipt", lambda *a, **kw: True)
    monkeypatch.setattr(
        warehouse_clean,
        "_has_synthesizable_exp_items",
        lambda *a, **kw: (tab_state["cube"] > 0) if tab_state["cur"] == "魔方合成" else (tab_state["wreck"] > 0),
    )
    monkeypatch.setattr(warehouse_clean, "_close_modal_until_gone", lambda *a, **kw: None)
    monkeypatch.setattr(warehouse_clean, "stop_requested", lambda: False)
    monkeypatch.setattr(warehouse_clean.time, "sleep", lambda _: None)

    total = warehouse_clean._run_exp_synthesis_dialog(object(), ctrl)
    assert total == 7
    assert clicks.count("cube") == 5 and clicks.count("wreck") == 2


def test_team_daily_does_not_misclick_level_chest_when_quick_modal_already_closed(monkeypatch):
    ctrl = MagicMock()
    monkeypatch.setattr(team_daily, "_collect_ocr_boxes", lambda *a, **kw: [])
    team_daily.LtTeamDailyAction._close_quick_sweep_modal_if_open(object(), ctrl)
    ctrl.post_click.assert_not_called()


def test_mcp_atomic_guard_allows_vip_free_revive_but_blocks_paid_revive(tmp_path):
    rt = LeitingMcpRuntime(project_root=tmp_path)
    rt._controller = MagicMock()
    rt._controller.post_click.return_value.wait.return_value.succeeded = True
    rt._resource = MagicMock()
    rt._tasker = MagicMock()
    fake_frame = MagicMock()
    revive_items = [
        {"text": "本局还有4次复活机会", "center": [358, 554], "score": 0.99},
        {"text": "复活20", "center": [228, 653], "score": 0.99},
        {"text": "复活", "center": [494, 652], "score": 1.0},
        {"text": "×", "center": [614, 558], "score": 0.99},
    ]
    rt._observer.capture = MagicMock(return_value=fake_frame)
    rt._observer.recognize = MagicMock(return_value=revive_items)

    # Right-side VIP free revive is allowed
    res_free = rt._perform_input(((494, 652),), wait_ms=0)
    assert res_free["ok"] is True

    # Left-side paid 20-diamond revive MUST stay blocked
    res_paid = rt._perform_input(((228, 653),), wait_ms=0)
    assert res_paid["ok"] is False and res_paid["blocked"] is True


def test_evil_arena_equation_planner_tracks_debuff_synthesis_recipes():
    assert identify_debuff_key("战机放大+15%") == "战机变大"
    assert identify_debuff_key("陨石分裂：碎裂为小陨石") == "陨石分裂"
    assert identify_debuff_key("导弹冷却缩短") == "导弹CD"

    planner = EvilArenaEquationPlanner()
    # Early pick: 磁力干扰 prereq 战机变大 beats generic junk
    cards1 = [
        EquationCardCandidate(0, (20, 390, 225, 470), "普通回血", "blue"),
        EquationCardCandidate(1, (248, 390, 225, 470), "战机放大", "green"),
        EquationCardCandidate(2, (475, 390, 225, 470), "护甲微增", "blue"),
    ]
    chosen1, key1, _ = planner.choose(cards1)
    assert chosen1.index == 1 and key1 == "战机变大"
    planner.record_pick(key1)

    # Once 战机变大(1/1) is already owned, prefer missing tier-2 暴走衰变 over duplicate 战机变大
    cards2 = [
        EquationCardCandidate(0, (20, 390, 225, 470), "战机变大", "purple"),
        EquationCardCandidate(1, (248, 390, 225, 470), "暴走衰变", "blue"),
        EquationCardCandidate(2, (475, 390, 225, 470), "小兵血量", "blue"),
    ]
    chosen2, key2, _ = planner.choose(cards2)
    assert chosen2.index == 1 and key2 == "暴走衰变"
    planner.record_pick(key2)

    # Ultimate equation ALWAYS beats any prereq
    cards3 = [
        EquationCardCandidate(0, (20, 390, 225, 470), "暴走衰变", "purple"),
        EquationCardCandidate(1, (248, 390, 225, 470), "毒奶", "purple"),
        EquationCardCandidate(2, (475, 390, 225, 470), "错误进化（暴走扣血）", "gold"),
    ]
    chosen3, key3, _ = planner.choose(cards3)
    assert chosen3.index == 2 and key3 == "错误进化"


def test_star_tower_beacon_red_dot_and_void_rift_workshop_guard():
    img = np.zeros((1280, 720, 3), dtype=np.uint8)
    assert not _has_beacon_red_dot_bgr(img)
    img[810:830, 382:402] = [20, 20, 230]
    assert _has_beacon_red_dot_bgr(img)

    assert is_free_workshop_offer_safe(["每日限购 1/1", "免费"])
    assert not is_free_workshop_offer_safe(["每周限购 3/3", "500"])
    assert not is_free_workshop_offer_safe(["每日限购 1/1", "6元"])
    assert not is_free_workshop_offer_safe(["每日限购 0/1", "已售罄"])

    for task_key in ("challenge_star_tower", "challenge_void_rift", "challenge_evil_arena"):
        assert task_key in TASK_ENTRY_MAP


def test_team_daily_green_check_and_item_tooltip_dismiss(monkeypatch):
    from agent.actions import team_daily

    img = np.zeros((1280, 720, 3), dtype=np.uint8)
    assert not team_daily._has_green_check_bgr(img, 596, 1020)
    img[1005:1035, 582:610] = [30, 220, 40]
    assert team_daily._has_green_check_bgr(img, 596, 1020)

    # Confirm _dismiss_team_popups closes read-only 钻石 item tooltip (类型: 消耗品 / 介绍)
    clicks: list[tuple[int, int]] = []
    ctrl = MagicMock()
    ctrl.cached_image = img
    ctrl.post_screencap.return_value.wait.return_value = None

    def _rec_click(x, y):
        clicks.append((x, y))
        m = MagicMock()
        m.wait.return_value = None
        return m

    ctrl.post_click.side_effect = _rec_click
    calls = {"n": 0}

    def _fake_ocr(_ctx, _img, _roi):
        calls["n"] += 1
        if calls["n"] == 1:
            return (["钻石", "类型", "消耗品", "介绍", "来自一个神秘星球的特殊货币"], None)
        return ([], None)

    monkeypatch.setattr(team_daily, "ocr_region_texts", _fake_ocr)
    monkeypatch.setattr(team_daily, "_click_ocr", lambda *a, **kw: False)
    monkeypatch.setattr(team_daily, "LtSweepPlannerAction", None)
    monkeypatch.setattr(team_daily.time, "sleep", lambda _s: None)
    team_daily._dismiss_team_popups(MagicMock(), ctrl, max_steps=3)
    assert (608, 274) in clicks


def test_combat_hud_loading_tokens_include_matchmaking():
    from agent.recognitions.combat_hud_reco import classify_screen_phase

    assert classify_screen_phase(["寻找对手中..."]) == "loading"
    assert classify_screen_phase(["匹配对手"]) == "loading"
    assert classify_screen_phase(["TORCHZ", "Lv1", "VS", "棋子", "Lv2"]) == "combat"
    assert identify_debuff_key("爆弹迟滞") == "爆弹CD"
    assert identify_debuff_key("畸变战机") == "战机变大"
    assert identify_debuff_key("装甲敌机") == "小兵血量"
    assert identify_debuff_key("精神攻击") == "弹幕"

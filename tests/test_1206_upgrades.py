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
    assert "opt_endless_equip_preset" not in iface["option"]
    from agent.actions import endless_director

    assert not hasattr(endless_director, "PRESET_EQUIP_SLOTS")
    assert not hasattr(endless_director, "parse_overclock_bonus_pct")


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
    assert classify_screen_phase(["TORCHZ", "Lv9", "player", "Lv13"]) == "combat"
    assert classify_screen_phase(["战神之力", "自由匹配"]) == "lobby"
    assert identify_debuff_key("爆弹迟滞") == "爆弹CD"
    assert identify_debuff_key("爆弾迟滞") == "爆弹CD"
    assert identify_debuff_key("畸变战机") == "战机变大"
    assert identify_debuff_key("骑变战机") == "战机变大"
    assert identify_debuff_key("装甲敌机") == "小兵血量"
    assert identify_debuff_key("精神攻击") == "弹幕"
    assert identify_debuff_key("量子熵减 对手量子护盾时间-1秒") == "护盾衰变"
    assert identify_debuff_key("陨石频增 陨石发射间隔-2秒") == "陨石CD"
    assert identify_debuff_key("导弹频增") == "导弹CD"
    assert identify_debuff_key("弾幕滞留 弹幕移速-20%") == "弹幕滞留"


def test_evil_arena_revenge_prefers_demon_pact_and_focuses_debuff_chain():
    from agent.actions.evil_arena_director import choose_revenge_card

    # 恶魔契约是核心高上限复仇方程（每击败2次BOSS恢复1次复活，上限3次），必为第一顺位
    rev_cards = [
        EquationCardCandidate(0, (15, 310, 225, 260), "量子爆弹 使用爆弹会激活10秒量子护盾", "purple"),
        EquationCardCandidate(1, (247, 310, 225, 260), "残军首领 己方BOSS登场立即损失50%血量", "purple"),
        EquationCardCandidate(2, (480, 310, 225, 260), "恶魔契约 复活次数归0，每击败2次BOSS恢复1次，上限3次", "purple"),
    ]
    chosen_rev, rev_key, _ = choose_revenge_card(rev_cards)
    assert chosen_rev.index == 2 and rev_key == "恶魔契约"

    # 无恶魔契约时，优先残军首领 > 高效暴走 > 医疗水晶
    rev_cards2 = [
        EquationCardCandidate(0, (15, 310, 225, 260), "医疗水晶 每拾取100个水晶恢复30%血量", "purple"),
        EquationCardCandidate(1, (247, 310, 225, 260), "残军首领 己方BOSS登场立即损失50%血量", "purple"),
        EquationCardCandidate(2, (480, 310, 225, 260), "高效暴走 基础武器等级+3 暴走时间+3秒", "purple"),
    ]
    chosen_rev2, rev_key2, _ = choose_revenge_card(rev_cards2)
    assert chosen_rev2.index == 1 and rev_key2 == "残军首领"

    # 聚焦锁链：已选 畸变战机(战机变大) + 暴走衰变 后，应秒选 量子熵减(护盾衰变) 冲磁力干扰，而不是跑去选新链一阶卡
    p = EvilArenaEquationPlanner()
    p.record_pick("战机变大")
    p.record_pick("导弹")
    p.record_pick("暴走衰变")
    deb_cards = [
        EquationCardCandidate(0, (15, 310, 225, 260), "重伤 对手生命值恢复效果-25%", "blue"),
        EquationCardCandidate(1, (247, 310, 225, 260), "装甲敌机 对手的普通敌机血量+15%", "blue"),
        EquationCardCandidate(2, (480, 310, 225, 260), "量子熵减 对手量子护盾时间-1秒", "blue"),
    ]
    chosen_deb, deb_key, _ = p.choose(deb_cards)
    assert chosen_deb.index == 2 and deb_key == "护盾衰变"

    # 实机回归（14:00:42 日志复现）：刚拿过 1 张爆弹迟滞时，遇到 [虚弱僚机, 弾幕滞留, 爆弹迟滞]，
    # 必须优先拿 2 张即成神技「弹幕重复」的「弾幕滞留」，而非去追缺毒奶的 9 卡链「虚弱僚机」！
    p2 = EvilArenaEquationPlanner()
    p2.record_pick("爆弹CD")
    deb_cards2 = [
        EquationCardCandidate(0, (15, 310, 225, 260), "虚弱僚机 对手僚机攻击-25%", "purple"),
        EquationCardCandidate(1, (247, 310, 225, 260), "弾幕滞留 弹幕移速-20%", "purple"),
        EquationCardCandidate(2, (480, 310, 225, 260), "爆弹迟滞 对手爆弹冷却+20秒", "blue"),
    ]
    chosen_deb2, deb_key2, _ = p2.choose(deb_cards2)
    assert chosen_deb2.index == 1 and deb_key2 == "弹幕滞留"

    # 实机真实二阶卡名核验 & 防短词截胡未收录紫卡
    assert identify_debuff_key("陨石潮 发射一排陨石") == "一排陨石"
    assert identify_debuff_key("巨型首领 对手的BOSS血量+25%") == "BOSS血量"
    assert identify_debuff_key("导弹 每20秒向对手发射2枚导") == "导弹"
    assert identify_debuff_key("未知紫卡 使导弹分裂爆炸") == ""


def test_star_tower_two_chance_free_revive_works_in_revive_and_mcp_guard(tmp_path):
    from agent.core.revive import ReviveScreen, handle_revive

    session = RuntimeSession()
    # Exact OCR layout from maafw.log 12:19:12.836 in Star Tower
    initial = ReviveScreen(
        items=[
            {"text": "本局还有2次复活机会", "center": (358, 554), "score": 0.999},
            {"text": "复活", "center": (197, 656), "score": 0.999},
            {"text": "20", "center": (252, 656), "score": 0.993},
            {"text": "复活", "center": (512, 656), "score": 0.999},
        ],
        hud=False,
    )
    clicked: list[tuple[int, int]] = []
    res = handle_revive(
        session,
        initial,
        lambda: ReviveScreen(items=[], hud=True),
        lambda pt: (clicked.append(pt) or True),
        action_kind="star_tower_revive",
        stopped=lambda: False,
        allow_free=True,
        allow_paid=False,
    )
    assert res.kind == "free_revive"
    assert clicked == [(512, 656)]

    # If right zone has a split price number (e.g. paid button on right), must NOT click free revive
    bad_initial = ReviveScreen(
        items=[
            {"text": "本局还有1次复活机会", "center": (358, 554), "score": 0.999},
            {"text": "复活", "center": (480, 656), "score": 0.999},
            {"text": "40", "center": (535, 656), "score": 0.995},
        ],
        hud=False,
    )
    clicked_bad: list[tuple[int, int]] = []
    res_bad = handle_revive(
        session,
        bad_initial,
        lambda: ReviveScreen(items=[{"text": "挑战失败", "center": (360, 400), "score": 0.99}], hud=False),
        lambda pt: (clicked_bad.append(pt) or True),
        action_kind="star_tower_revive",
        stopped=lambda: False,
        allow_free=True,
        allow_paid=False,
    )
    assert res_bad.kind == "declined"
    assert clicked_bad == [(614, 558)]

    # MCP atomic guard also allows 2-chance free revive on right while blocking left 20-dia
    rt = LeitingMcpRuntime(project_root=tmp_path)
    rt._controller = MagicMock()
    rt._controller.post_click.return_value.wait.return_value.succeeded = True
    rt._resource = MagicMock()
    rt._tasker = MagicMock()
    rt._observer.capture = MagicMock(return_value=MagicMock())
    rt._observer.recognize = MagicMock(
        return_value=[
            {"text": "本局还有2次复活机会", "center": [358, 554], "score": 0.999},
            {"text": "复活", "center": [197, 656], "score": 0.999},
            {"text": "20", "center": [252, 656], "score": 0.993},
            {"text": "复活", "center": [512, 656], "score": 0.999},
        ]
    )
    assert rt._perform_input(((512, 656),), wait_ms=0)["ok"] is True
    assert rt._perform_input(((197, 656),), wait_ms=0)["ok"] is False


def test_panel_caches_controller_and_exp_synth_handles_split_ocr_boxes(monkeypatch):
    # 1) Panel caches controller on context.__dict__ to avoid repeated context.tasker.controller IPC invalidation
    access_count = {"n": 0}

    class FakeTasker:
        @property
        def controller(self):
            access_count["n"] += 1
            ctrl = MagicMock()
            ctrl.cached_image = np.zeros((1280, 720, 3), dtype=np.uint8)
            return ctrl

    class FakeCtx:
        tasker = FakeTasker()

    monkeypatch.setattr(daily_panel, "_collect_ocr_boxes", lambda *a, **kw: [])
    ctx = FakeCtx()
    p1 = daily_panel.Panel(ctx)
    p2 = daily_panel.Panel(ctx)
    assert access_count["n"] == 1
    assert p1.controller is p2.controller

    # 2) _has_synthesizable_exp_items returns None (not False) if an unparsed 合成数量 box exists alongside 合成数量：0
    ctrl = MagicMock()
    monkeypatch.setattr(
        "agent.recognitions.diamond_price_reco.ocr_region_texts",
        lambda *_a, **_kw: (["合成数量：0", "合成数量：", "2"], None),
    )
    assert warehouse_clean._has_synthesizable_exp_items(object(), ctrl) is None


def test_rotating_events_waits_for_thunder_shop_open_and_delayed_reward(monkeypatch):
    from agent.actions import rotating_events

    frames = []
    # 复现 16:21:21 真机时序：点击「免费」后第 1 帧 (0.65s) 仍在礼包列表，第 2 帧 (~1.3s+) 才弹出「恭喜获得」
    for items in (
        [(41, 128, 54, 24, "首页"), (485, 1128, 187, 62, "闯关模式")],
        [(19, 526, 323, 23, "收集雷暴涡芯，参与【万钧狂雷】"), (550, 641, 60, 31, "免费")],
        [(19, 526, 323, 23, "收集雷暴涡芯，参与【万钧狂雷】"), (550, 641, 60, 31, "免费")],
        [(19, 526, 323, 23, "收集雷暴涡芯，参与【万钧狂雷】"), (550, 641, 60, 31, "免费")],
        [(260, 220, 200, 50, "恭喜获得"), (310, 1050, 100, 50, "领取")],
        [(19, 526, 323, 23, "收集雷暴涡芯，参与【万钧狂雷】"), (550, 641, 80, 31, "已售罄")],
        [(19, 526, 323, 23, "收集雷暴涡芯，参与【万钧狂雷】"), (550, 641, 80, 31, "已售罄")],
        [(135, 1097, 142, 52, "寻宝一次"), (450, 1097, 142, 52, "寻宝十次"), (345, 800, 50, 35, "×0")],
    ):
        p = object.__new__(daily_panel.Panel)
        p.items = items
        p.image = np.zeros((1280, 720, 3), dtype=np.uint8)
        p.controller = MagicMock()
        p.controller.post_click.return_value.wait.return_value.succeeded = True
        frames.append(p)

    idx = {"i": 0}

    def fake_screen(_ctx, _delay=0.55):
        out = frames[min(idx["i"], len(frames) - 1)]
        idx["i"] += 1
        return out

    monkeypatch.setattr(rotating_events, "open_thunder_shop", lambda _p: True)
    monkeypatch.setattr(rotating_events, "screen", fake_screen)
    monkeypatch.setattr(rotating_events, "stop_requested", lambda: False)
    granted, status, _ = rotating_events.event_shop(object(), frames[0])
    assert granted == 2 and status == "免费档领取成功"


def test_yolo_detector_pins_all_inferences_to_single_worker_thread(tmp_path, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from agent.combat.yolo_detector import YoloCombatDetector

    fake_pt = tmp_path / "dummy_yolo.pt"
    fake_pt.write_bytes(b"fake")

    seen_tids: list[int] = []

    class _FakeTensor:
        def __init__(self, arr):
            self._arr = np.asarray(arr)

        def detach(self):
            return self

        def cpu(self):
            return self

        def numpy(self):
            return self._arr

    class _FakeBoxes:
        def __len__(self):
            return 2

        @property
        def xyxy(self):
            return _FakeTensor([[340.0, 960.0, 380.0, 1000.0], [350.0, 400.0, 370.0, 420.0]])

        @property
        def conf(self):
            return _FakeTensor([0.95, 0.88])

        @property
        def cls(self):
            return _FakeTensor([0, 1])

    class _FakeResult:
        boxes = _FakeBoxes()

    class _FakeModel:
        def predict(self, *_a, **_kw):
            seen_tids.append(threading.get_ident())
            return [_FakeResult()]

    def fake_load(self):
        seen_tids.append(threading.get_ident())
        self._model = _FakeModel()
        self.backend_name = "yolo11n_cuda"

    monkeypatch.setattr(YoloCombatDetector, "_load_model_on_worker", fake_load)
    det = YoloCombatDetector(model_path=fake_pt, allow_fallback=False)
    assert det.worker_thread_id is not None
    assert det.worker_thread_id != threading.get_ident()

    frame = np.zeros((1280, 720, 3), dtype=np.uint8)

    def _call_from_transient_thread(_i: int):
        dets, _ms = det.detect(frame, player_hint=(360.0, 980.0))
        return threading.get_ident(), len(dets)

    with ThreadPoolExecutor(max_workers=4) as pool:
        caller_results = list(pool.map(_call_from_transient_thread, range(12)))

    assert all(count == 2 for _, count in caller_results)
    # 无论外部多少个瞬态回调线程调用 detect()，底层模型加载与全部 predict() 都在同一个常驻线程执行
    assert len(set(seen_tids)) == 1
    assert seen_tids[0] == det.worker_thread_id


def test_thunder_chest_overlay_tap_and_close_when_vortex_zero():
    from agent.actions import rotating_events

    p = object.__new__(daily_panel.Panel)
    p.items = [(133, 1094, 144, 54, "寻宝一次"), (442, 1093, 141, 57, "寻宝十次")]
    p.image = np.full((1280, 720, 3), 6, dtype=np.uint8)
    p.image[650:870, 210:510] = 120  # 暗底中央亮色风暴宝箱
    clicks = []
    p.controller = MagicMock()
    p.controller.post_click.side_effect = lambda x, y: (clicks.append((x, y)) or MagicMock(wait=lambda: None))

    assert rotating_events._tap_thunder_chest_if_present(p) is True
    assert clicks == [(360, 760)]

    # 正常亮顶栏页面绝不误点宝箱中心
    p.image[10:55, 50:520] = 90
    assert rotating_events._tap_thunder_chest_if_present(p) is False




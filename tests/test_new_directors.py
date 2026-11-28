from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from agent.actions.cruise_director import find_cruise_targets_bgr
from agent.actions.sweep_planner import (
    EVENT_STAGE_CARDS,
    classify_sweep_card_text,
    is_orange_button_active_bgr,
)
from agent.core.ocr_utils import parse_remaining_count, parse_ticket_count
from agent.recognitions.combat_hud_reco import (
    DEFAULT_BOSS_BAR_ROI,
    DEFAULT_PLAYER_HP_ROI,
    classify_screen_phase,
    detect_boss_bar_bgr,
    detect_player_hp_bar_present_bgr,
    estimate_player_hp_ratio_bgr,
)

CAPTURES_DIR = Path(__file__).resolve().parent.parent / "captures"


def _load_bgr(name: str) -> np.ndarray:
    rgb = np.array(Image.open(CAPTURES_DIR / name).convert("RGB"))
    return rgb[:, :, ::-1].copy()


def test_parse_ticket_and_weekly_remaining():
    assert parse_ticket_count("x 4") == 4
    assert parse_ticket_count("×0") == 0
    assert parse_ticket_count("X12") == 12
    assert parse_ticket_count("每日凌晨0点重置 ×3") == 3
    assert parse_ticket_count("每日凌晨0点重置") is None
    assert parse_remaining_count("本周剩余 1 次") == 1
    assert parse_remaining_count("今日剩余 3 次") == 3
    assert parse_remaining_count("关闭时间 周一 周三") == 0
    assert classify_sweep_card_text("关闭时间 周一 周三").actionable is False


def test_classify_screen_phase_guards_against_lobby_false_positive():
    assert classify_screen_phase(["首页", "世界竞赛"], ["金币赛场", "参赛 2000"]) == "lobby"
    assert classify_screen_phase([], ["匹配中 22", "SEARCHING"]) == "loading"
    assert classify_screen_phase(["PVP", "得分 561502", "宝箱 x 3"]) == "combat"
    assert classify_screen_phase([], [], player_hp_bar_visible=True) == "combat"
    assert classify_screen_phase([], [], player_hp_bar_visible=False) == "unknown"


@pytest.mark.skipif(
    not (CAPTURES_DIR / "A_event_stages_720x1280.png").exists(),
    reason="需要本地实机活动关卡截图",
)
def test_event_stage_orange_button_detection_on_live_capture():
    bgr = _load_bgr("A_event_stages_720x1280.png")
    # 陨石陷阱与激光迷宫当日开放（亮橙扫荡），导弹猎场当日关闭（灰化扫荡）
    assert is_orange_button_active_bgr(bgr, EVENT_STAGE_CARDS[0][2]) is True
    assert is_orange_button_active_bgr(bgr, EVENT_STAGE_CARDS[1][2]) is True
    assert is_orange_button_active_bgr(bgr, EVENT_STAGE_CARDS[2][2]) is False


@pytest.mark.skipif(
    not (CAPTURES_DIR / "F6g_live_battle_720x1280.png").exists(),
    reason="需要本地实机战斗 HUD 截图",
)
def test_combat_hud_visual_detectors_on_live_battle_capture():
    bgr = _load_bgr("F6g_live_battle_720x1280.png")
    hx, hy, hw, hh = DEFAULT_PLAYER_HP_ROI
    bx, by, bw, bh = DEFAULT_BOSS_BAR_ROI
    assert detect_player_hp_bar_present_bgr(bgr[hy : hy + hh, hx : hx + hw]) is True
    assert estimate_player_hp_ratio_bgr(bgr[hy : hy + hh, hx : hx + hw]) > 0.7
    assert detect_boss_bar_bgr(bgr[by : by + bh, bx : bx + bw]) is True


@pytest.mark.skipif(
    not (CAPTURES_DIR / "F1_cruise_map_720x1280.png").exists(),
    reason="需要本地实机星域巡航星图截图",
)
def test_cruise_map_target_finder_detects_skulls_and_boss():
    bgr = _load_bgr("F1_cruise_map_720x1280.png")
    targets = find_cruise_targets_bgr(bgr)
    skulls = [t for t in targets if t.kind == "red_skull"]
    bosses = [t for t in targets if t.kind == "boss_gold"]
    # 实机 F1_cruise_map 共有 5 个真实红骷髅（必须已过滤掉位于 (504, 575) 的紫盾 BOSS 角纹假阳性）
    assert len(skulls) == 5
    assert all(not (460 <= s.x <= 550 and 530 <= s.y <= 620) for s in skulls)
    assert len(bosses) >= 1
    # 优先红骷髅，其次金色 BOSS
    assert targets[0].kind == "red_skull"


@pytest.mark.skipif(
    not (CAPTURES_DIR / "H2_after_cruise_victory_720x1280.png").exists(),
    reason="需要本地实机巡航增益方程选卡截图",
)
def test_cruise_equation_card_quality_on_live_capture():
    from agent.recognitions.cruise_equation_reco import estimate_card_quality_bgr

    bgr = _load_bgr("H2_after_cruise_victory_720x1280.png")
    for x, y, w, h in ((20, 420, 225, 440), (248, 420, 225, 440), (475, 420, 225, 440)):
        assert estimate_card_quality_bgr(bgr[y : y + h, x : x + w]) == "green"


def test_overlimit_time_lock_detection():
    from agent.actions.overlimit_director import is_stage_time_locked

    assert is_stage_time_locked(["开启时间：11月27日", "挑战目标"]) is True
    assert is_stage_time_locked(["暂未开放"]) is True
    assert is_stage_time_locked(["挑战目标", "通关后获得"]) is False


def test_audit_logger_resource_parsing_and_html_report(tmp_path: Path):
    from agent.core.audit_logger import (
        compute_resource_delta,
        format_resource_delta_text,
        parse_stamina_text,
        render_html_report,
    )
    from agent.core.runtime_state import RuntimeSession

    assert parse_stamina_text("270/120") == (270, 120)
    assert parse_stamina_text("120 / 120") == (120, 120)
    assert parse_stamina_text("04:37 32/120") == (32, 120)
    assert parse_stamina_text("得分 550917") == (None, None)

    before = {"stamina": 120, "stamina_cap": 120, "gold": 4149056, "diamonds": 28645}
    after = {"stamina": 620, "stamina_cap": 120, "gold": 4200000, "diamonds": 28345}
    delta = compute_resource_delta(before, after)
    assert delta == {"stamina": 500, "gold": 50944, "diamonds": -300}
    txt = format_resource_delta_text(before, after)
    assert "体力 120→620(+500)" in txt
    assert "钻石 28645→28345(-300)" in txt

    sess = RuntimeSession()
    sess.start_task("challenge_overlimit", label="超限模式", resources=before)
    sess.update_task_evidence(
        "challenge_overlimit",
        metrics={"参战场次": 0},
        status="skipped",
        message="已清当前开放关",
    )
    # 终态保护：后续通用 task_completed 不得把 skipped/incomplete 覆盖回 completed
    rec = sess.record_task(
        "challenge_overlimit",
        "completed",
        "",
        resources_after=after,
        preserve_more_specific=True,
    )
    assert rec.status == "skipped"
    assert rec.message == "已清当前开放关"
    assert rec.metrics["参战场次"] == 0

    html_file = render_html_report(sess.build_summary_dict(), tmp_path / "last_report.html")
    content = html_file.read_text(encoding="utf-8")
    assert "实效审计战报" in content
    assert "超限模式" in content
    assert "已清当前开放关" in content


def test_keyword_matched_min_confidence_ignores_background_icon_noise():
    from agent.recognitions.diamond_price_reco import keyword_matched_min_confidence

    items = [
        ("超限挑战", 0.992),
        ("试用[MAX]装备", 0.978),
        ("8", 0.568),  # 背景装备图标上的低置信度噪点
    ]
    assert keyword_matched_min_confidence(items, ["超限挑战", "试用"]) == pytest.approx(0.978)
    assert keyword_matched_min_confidence(items, ["超限挑战", "不存在词条"]) == 0.0
    low_items = [("超限挑战", 0.99), ("试用", 0.72)]
    assert keyword_matched_min_confidence(low_items, ["超限挑战", "试用"]) == pytest.approx(0.72)


def test_boss_tier_filter_allows_only_nightmare_and_extreme():
    from agent.actions.sweep_planner import classify_boss_tier

    assert classify_boss_tier("炼狱魔神 噩梦", "本周剩余 1 次") == "nightmare"
    assert classify_boss_tier("炼狱魔神 恶梦", "") == "nightmare"
    assert classify_boss_tier("炼狱魔神", "本周剩余 1 次") == "nightmare"
    assert classify_boss_tier("暗黑突击 极难", "今日剩余 3 次") == "extreme"
    assert classify_boss_tier("银河灰烬 困难", "今日剩余 5 次") == "low"
    assert classify_boss_tier("银河灰烬 普通", "今日剩余 6 次") == "low"
    assert classify_boss_tier("银河灰烬 简单", "今日剩余 8 次") == "low"
    assert classify_boss_tier("未知文本", "") == "low"


def test_endless_batch_purchase_planner_and_blitz_parser():
    from agent.actions.endless_director import (
        overclock_picker_button_roi,
        parse_blitz_remaining_from_modal,
        parse_overclock_bonus_pct,
        plan_batch_purchase_steps,
    )

    # 已满 6 个直接跳过
    assert plan_batch_purchase_steps(6, 6, unit_cost=20, is_diamond=True, remaining_diamond_budget=5000) == []
    assert plan_batch_purchase_steps(899, 6, unit_cost=10, is_diamond=True, remaining_diamond_budget=5000) == []
    # 金币道具无论缺 4 还是缺 6，一次默认买 10 个
    assert plan_batch_purchase_steps(0, 6, unit_cost=200, is_diamond=False) == [10]
    assert plan_batch_purchase_steps(2, 6, unit_cost=500, is_diamond=False) == [10]
    # 钻石道具：缺口 >= 4 且预算足 -> 一次买 10 个；缺口 <= 3 -> 逐个买精确缺口
    assert plan_batch_purchase_steps(0, 6, unit_cost=20, is_diamond=True, remaining_diamond_budget=5000) == [10]
    assert plan_batch_purchase_steps(4, 6, unit_cost=20, is_diamond=True, remaining_diamond_budget=5000) == [1, 1]
    # 预算不足 200 但足 120 -> 降为逐个买满 6 个
    assert plan_batch_purchase_steps(0, 6, unit_cost=20, is_diamond=True, remaining_diamond_budget=120) == [1, 1, 1, 1, 1, 1]
    # 零预算 -> 严格不买钻石道具
    assert plan_batch_purchase_steps(0, 6, unit_cost=20, is_diamond=True, remaining_diamond_budget=0) == []
    # 弹窗剩余闪击次数解析
    assert parse_blitz_remaining_from_modal(["闪击・好友竞赛", "还可闪击6次"]) == 6
    assert parse_blitz_remaining_from_modal(["闪击 3 次"]) == 3
    assert parse_blitz_remaining_from_modal(["战前准备"]) is None
    # 超频分数加成解析与选单按钮 ROI 对齐（实测 oc3_slot0_picker.png: oc_y=467 -> 装备按钮 y=424）
    assert parse_overclock_bonus_pct(["超频分数加成:0%"]) == 0
    assert parse_overclock_bonus_pct(["超频分数加成：240%"]) == 240
    assert parse_overclock_bonus_pct(["战前准备"]) is None
    rx, ry, rw, rh = overclock_picker_button_roi(467)
    assert rx == 535 and rw == 148
    assert ry <= 424 <= ry + rh  # 命中同行「装备」
    assert not (ry <= 283 <= ry + rh)  # 不误伤上一行「已装备」
    assert not (ry <= 565 <= ry + rh)  # 不误伤下一行「装备」


@pytest.mark.skipif(
    not (CAPTURES_DIR / "probe_b2" / "c3_prep.png").exists()
    or not (CAPTURES_DIR / "probe_b2" / "c7_prep_scrolled.png").exists(),
    reason="需要本地战前准备实机截图",
)
def test_endless_yellow_owned_badge_detector_on_live_captures():
    from agent.actions.endless_director import (
        has_active_blessing_banner_bgr,
        has_yellow_owned_badge_bgr,
    )

    top_bgr = _load_bgr("probe_b2/c3_prep.png")
    # c3_prep.png：炽焰冲击(ty≈401) 无角标，烈火(ty≈538) 无角标，圣光(ty≈673) 有黄色角标「2」
    assert has_yellow_owned_badge_bgr(top_bgr, 401) is False
    assert has_yellow_owned_badge_bgr(top_bgr, 538) is False
    assert has_yellow_owned_badge_bgr(top_bgr, 673) is True
    assert has_active_blessing_banner_bgr(top_bgr) is False

    bot_bgr = _load_bgr("probe_b2/c7_prep_scrolled.png")
    # c7_prep_scrolled.png：烈火(ty≈290) 无角标，圣光(ty≈426) 有「2」，灰烬(ty≈563) 无角标，高能爆弹(ty≈703) 有「899」
    assert has_yellow_owned_badge_bgr(bot_bgr, 290) is False
    assert has_yellow_owned_badge_bgr(bot_bgr, 426) is True
    assert has_yellow_owned_badge_bgr(bot_bgr, 563) is False
    assert has_yellow_owned_badge_bgr(bot_bgr, 703) is True
    assert has_active_blessing_banner_bgr(bot_bgr) is False

    after_blessing = CAPTURES_DIR / "verify_endless" / "prep_after_scrolled.png"
    if after_blessing.exists():
        after_bgr = _load_bgr("verify_endless/prep_after_scrolled.png")
        assert has_yellow_owned_badge_bgr(after_bgr, 290) is True   # 烈火 10
        assert has_yellow_owned_badge_bgr(after_bgr, 426) is True   # 圣光 12
        assert has_yellow_owned_badge_bgr(after_bgr, 563) is True   # 灰烬 10
        assert has_yellow_owned_badge_bgr(after_bgr, 703) is True   # 高能爆弹 909
        assert has_active_blessing_banner_bgr(after_bgr) is True

    preset_path = CAPTURES_DIR / "probe_endless" / "p2_equip_preset.png"
    if preset_path.exists():
        from agent.actions.endless_director import is_preset_toggle_on_bgr

        assert is_preset_toggle_on_bgr(_load_bgr("probe_endless/p2_equip_preset.png")) is True





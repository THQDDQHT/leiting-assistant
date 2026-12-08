from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

from agent.actions import boss_daily, daily_panel, overlimit_director, quick_evolution, sweep_planner
from agent.combat.dodge_planner import BulletVelocityTracker, DodgeConfig, SafetyGridDodgePlanner
from agent.combat.types import CombatFrameState, Detection, TrackedBullet
from agent.core.combat_hud import detect_player_hp_bar_present_bgr, read_combat_hud_metrics_bgr
from agent.core.runtime_state import RuntimeSession
from agent.core.ui_guards import (
    extract_ticket_int,
    get_controller,
    is_modal_safe_to_confirm,
    modal_has_diamond_icon_bgr,
    screen_has_spend_risk,
)
from agent.mcp_server import (
    LeitingMcpRuntime,
    _validate_pipeline_overrides,
    check_atomic_diamond_guard,
)


def test_overlimit_stage_key_normalization_and_breaker_dedup(tmp_path: Path):
    assert overlimit_director.normalize_stage_key("处刑机器未完成挑战") == "处刑机器"
    assert overlimit_director.normalize_stage_key("处刑机器 普通通关") == "处刑机器"
    assert overlimit_director.normalize_stage_key("炼狱魔神 挑战目标") == "炼狱魔神"

    path = tmp_path / "overlimit_breaker.json"
    path.write_text(
        json.dumps(
            {
                "season_id": "11月23日-12月08日",
                "stages": {
                    "pegasus:处刑机器": {"paid_defeats": 1, "broken": False, "cleared": False, "last_free_try_date": ""},
                    "pegasus:处刑机器未完成挑战": {
                        "paid_defeats": 2,
                        "broken": True,
                        "cleared": False,
                        "last_free_try_date": "2026-12-08",
                    },
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    ledger = overlimit_director.OverlimitBreakerLedger(path, max_paid_defeats=2)
    assert list(ledger.data["stages"].keys()) == ["pegasus:处刑机器"]
    assert ledger.is_broken("pegasus", "处刑机器") is True
    assert ledger.is_broken("pegasus", "处刑机器未完成挑战") is True
    assert ledger.already_free_tried_today("pegasus", "处刑机器", "2026-12-08") is True


def test_icon_only_boss_diamond_modal_blocked_by_ui_guards_and_mcp():
    import cv2

    img = np.zeros((1280, 720, 3), dtype=np.uint8)
    icon = cv2.imread(str(boss_daily.COST_ICON))
    assert icon is not None
    ih, iw = icon.shape[:2]
    img[550 : 550 + ih, 310 : 310 + iw] = icon
    assert modal_has_diamond_icon_bgr(img) is True

    # Icon-only prompt without word "钻石"
    texts = ["今日已用完，是否使用 x250 进行扫荡？", "取消", "确认"]
    assert screen_has_spend_risk(texts, image=img) is True
    ok, _ = check_atomic_diamond_guard(texts, allow_diamond_spend=False, image=img)
    assert ok is False

    # Two-button 取消 + 确认 modal is NEVER safe to auto-confirm even without spend text
    boxes = [
        {"text": "取消", "box": [120, 700, 120, 45], "center": [180, 722]},
        {"text": "确认", "box": [440, 700, 120, 45], "center": [500, 722]},
    ]
    assert is_modal_safe_to_confirm(["是否继续操作"], image=None, all_boxes=boxes) is False
    assert is_modal_safe_to_confirm(["今日已用尽"], image=None, all_boxes=[boxes[1]]) is True


def test_low_hp_bar_stays_visible_and_dodge_planner_respects_clipped_step_and_own_fire():
    # Low HP (< 10% filled, ~20px wide on left of 405px bar) must still register as visible!
    frame = np.zeros((1280, 720, 3), dtype=np.uint8)
    frame[22:33, 18:80] = (220, 160, 40)  # battle badge
    frame[36:52, 115:135] = (25, 162, 241)  # ~5% yellow-orange HP remaining
    hp_visible, hp_ratio, boss_active = read_combat_hud_metrics_bgr(frame)
    assert detect_player_hp_bar_present_bgr(frame[30:62, 115:520]) is True
    assert hp_visible is True
    assert 0.0 < hp_ratio < 0.15
    assert boss_active is False

    # BulletVelocityTracker keeps own-fire suppressed on subsequent frames & guards duplicate timestamps
    tracker = BulletVelocityTracker()
    player = (360.0, 980.0)
    b0 = Detection(1, "enemy_bullet", 0.7, 350, 880, 370, 900)
    b1 = Detection(1, "enemy_bullet", 0.7, 350, 845, 370, 865)
    b2 = Detection(1, "enemy_bullet", 0.7, 350, 815, 370, 835)
    tracker.update(1.00, [b0], player_pos=player)
    assert tracker.update(1.05, [b1], player_pos=player) == []
    # Frame 3 with same upward bullet must STILL be suppressed (not rebound as new track!)
    assert tracker.update(1.10, [b2], player_pos=player) == []
    # Duplicate timestamp must not produce NaN/huge velocity
    dup = tracker.update(1.10, [Detection(1, "enemy_bullet", 0.9, 200, 400, 220, 420)], player_pos=player)
    assert all(abs(t.vx) < 2000 and abs(t.vy) < 2000 for t in dup)

    # DodgeConfig bomb_enabled=False prevents bomb trigger even when boxed in
    curtain = tuple(
        TrackedBullet(i, cx=float(x), cy=float(y), radius=24.0, vx=0.0, vy=120.0)
        for i, (x, y) in enumerate((x, y) for x in range(70, 660, 42) for y in range(640, 1140, 48))
    )
    planner = SafetyGridDodgePlanner(config=DodgeConfig(shield_enabled=False, bomb_enabled=False))
    cmd = planner.plan(CombatFrameState(timestamp=20.0, player_pos=(360.0, 995.0), bullets=curtain, hp_ratio=0.30))
    assert cmd.trigger_shield is False
    assert cmd.trigger_bomb is False


def test_claim_home_rewards_claims_multiple_buttons_on_same_tab(monkeypatch):
    session = RuntimeSession()
    monkeypatch.setattr(daily_panel, "SESSION", session)
    monkeypatch.setattr(daily_panel, "stop_requested", lambda: False)
    monkeypatch.setattr(daily_panel.time, "sleep", lambda _: None)

    clicks: list[tuple[int, int]] = []
    ctrl = MagicMock()
    ctrl.post_click.side_effect = lambda x, y: (
        clicks.append((x, y)) or MagicMock(wait=lambda: MagicMock(succeeded=True))
    )

    def mk(items):
        p = object.__new__(daily_panel.Panel)
        p.context = None
        p.controller = ctrl
        p.image = np.zeros((1280, 720, 3), dtype=np.uint8)
        p.items = items
        return p

    two_rewards = [
        (310, 120, 100, 40, "奖励"),
        (60, 1060, 80, 40, "日常"),
        (560, 300, 100, 45, "领取"),
        (560, 480, 100, 45, "领取"),
    ]
    one_reward = [
        (310, 120, 100, 40, "奖励"),
        (560, 480, 100, 45, "领取"),
    ]
    empty_tab = [(310, 120, 100, 40, "奖励")]
    closed = []

    seq = iter([
        mk(two_rewards),  # open 日常
        mk(two_rewards),  # claim #1 (previously returned None when len(hits)==2!)
        mk(one_reward),   # claim #2
        mk(empty_tab),    # 日常 done
        mk(empty_tab),    # open 任务
        mk(empty_tab),    # 任务 done
        mk(empty_tab),    # open 成就
        mk(empty_tab),    # 成就 done
        mk(empty_tab),    # open 活动
        mk(empty_tab),    # 活动 done
        mk(empty_tab),    # close X
        mk(closed),       # closed
    ])
    monkeypatch.setattr(daily_panel, "Panel", lambda _ctx: next(seq))

    assert daily_panel.claim_home_rewards(None) is True
    assert session.task_results["daily_mail_and_rewards"].metrics["首页奖励领取次数"] == 2
    assert (610, 322) in clicks and (610, 502) in clicks


def test_quick_evolution_reopens_list_after_pos_zero_success(monkeypatch):
    ctrl = MagicMock()
    ctrl.cached_image = np.zeros((1280, 720, 3), dtype=np.uint8)
    ctrl.post_click.return_value.wait.return_value.succeeded = True
    ctrl.post_screencap.return_value.wait.return_value.succeeded = True

    open_calls = []

    def fake_open(_ctx, _ctrl, slot, offset=0):
        open_calls.append((slot, offset))
        if slot != "战机":
            return None
        return np.zeros((1280, 720, 3), dtype=np.uint8)

    # First open: 1 candidate row; after pos==0 succeeds, second open returns 0 rows
    row_seq = iter([[241], []])
    monkeypatch.setattr(quick_evolution, "_fast_open_quick_list", fake_open)
    monkeypatch.setattr(quick_evolution, "quick_rows", lambda _p: next(row_seq, []))
    monkeypatch.setattr(quick_evolution, "row_has_blue_thumbnail", lambda *_a: True)
    monkeypatch.setattr(quick_evolution, "purple_output", lambda *_a: True)
    monkeypatch.setattr(quick_evolution, "_close_quick_modals", lambda *_a, **_kw: None)
    monkeypatch.setattr(quick_evolution, "stop_requested", lambda: False)
    monkeypatch.setattr(quick_evolution.time, "sleep", lambda _: None)
    monkeypatch.setattr("agent.recognitions.diamond_price_reco.ocr_region_texts", lambda *_a: ([], 0.0))

    def mk_page(items):
        p = object.__new__(daily_panel.Panel)
        p.context = None
        p.controller = ctrl
        p.image = ctrl.cached_image
        p.items = items
        return p

    pages = iter([
        mk_page([(240, 780, 160, 40, "进阶结果预览"), (300, 180, 120, 36, "天穹掠影"), (300, 700, 140, 30, "EXP0/1000")]),
        mk_page([(240, 100, 120, 40, "选择材料"), (50, 1010, 260, 35, "总计经验：5000/1000"), (280, 1060, 100, 40, "确认")]),
        mk_page([(240, 1030, 160, 40, "快速进阶")]),
        mk_page([(220, 200, 160, 45, "恭喜获得"), (280, 1050, 100, 45, "领取")]),
    ])
    monkeypatch.setattr(quick_evolution, "get_page", lambda *_a, **_kw: next(pages))

    res = quick_evolution.scan_and_evolve_all_tabs(object(), controller=ctrl, max_evolutions=4)
    assert res["已快速进阶"] == ["天穹掠影"]
    # Must have called _fast_open_quick_list TWICE for 战机 (initial + reopen after pos==0 evolution!)
    assert open_calls.count(("战机", 0)) == 2


def test_get_controller_caches_passed_and_tasker_controller():
    access = {"n": 0}
    sentinel = object()

    class FakeTasker:
        @property
        def controller(self):
            access["n"] += 1
            return sentinel

    class FakeCtx:
        tasker = FakeTasker()

    ctx1 = FakeCtx()
    assert get_controller(ctx1) is sentinel
    assert get_controller(ctx1) is sentinel
    assert access["n"] == 1

    # Passing explicit controller also caches it on context
    ctx2 = FakeCtx()
    explicit = object()
    assert get_controller(ctx2, explicit) is explicit
    assert get_controller(ctx2) is explicit
    assert access["n"] == 1


def test_mcp_security_validations_and_ledger_reconciliation(tmp_path: Path):
    rt = LeitingMcpRuntime(project_root=tmp_path)
    frame = SimpleNamespace(frame_id=1, captured_at="2026-12-08T12:00:00", bgr=np.zeros((1280, 720, 3), dtype=np.uint8))

    # 1) save_path traversal blocked
    with pytest.raises(ValueError, match="runtime/captures"):
        rt._encode_screen(frame, [], save_path=str(tmp_path / "escape.png"))
    with pytest.raises(ValueError, match="后缀"):
        rt._encode_screen(frame, [], save_path="bad.exe")

    # 2) model_path traversal blocked
    with pytest.raises(ValueError, match="models/"):
        rt._resolve_model_path(str(tmp_path / "evil.pt"))

    # 3) pipeline_overrides rejects forbidden nodes & non-custom_action_param keys & sensitive params
    with pytest.raises(ValueError, match="受保护节点"):
        _validate_pipeline_overrides({"Session_InitDiamondBudget": {"custom_action_param": {"diamond_budget": 99999}}})
    with pytest.raises(ValueError, match="仅允许覆写 custom_action_param"):
        _validate_pipeline_overrides({"Warehouse_CleanAction": {"action": "Click", "target": [100, 100]}})
    with pytest.raises(ValueError, match="敏感参数"):
        _validate_pipeline_overrides({"Warehouse_CleanAction": {"custom_action_param": {"enable_wreck_sale": True}}})
    valid = _validate_pipeline_overrides({"Endless_RunDirector": {"custom_action_param": {"max_runs": 2}}})
    assert valid == {"Endless_RunDirector": {"custom_action_param": {"max_runs": 2}}}

    # 4) diamond_budget bounds + get_spend_ledger + reconcile_pending_spend
    with pytest.raises(ValueError, match="diamond_budget"):
        rt._open_run("daily_stamina_20261208", 999999, True)
    sess = rt._open_run("daily_stamina_20261208", 1000, True)
    rec = sess.reserve_spend("stamina", 100, "测试预留")
    snap = rt.get_spend_ledger("daily_stamina_20261208")
    assert snap["found"] is True and snap["has_pending_spend"] is True
    assert len(snap["pending_records"]) == 1
    out = rt.reconcile_pending_spend("daily_stamina_20261208", rec.reservation_id, 50, "实扣 50 钻")
    assert out["ok"] is True and out["diamonds_spent"] == 50 and out["has_pending_spend"] is False


def test_boss_daily_strict_whitelists_and_ticket_parser():
    assert extract_ticket_int(["× 4"]) == 4
    assert extract_ticket_int(["0"]) == 0
    assert extract_ticket_int(["每日凌晨0点重置"]) is None
    assert boss_daily.SINGLE_BOSS_ALLOWED_COSTS == (50, 100)
    assert 500 not in boss_daily.SINGLE_BOSS_ALLOWED_COSTS
    assert 5037 not in boss_daily.SINGLE_BOSS_ALLOWED_COSTS


def test_task_param_merge_and_zero_spend_budget_cap():
    sess = RuntimeSession(diamond_budget=5000)
    sess.set_task_params("challenge_endless", {"prefer_blitz": True, "max_blitz_count": 6})
    sess.set_task_params("challenge_endless", {"buy_diamond_items": False, "max_runs": 2})
    merged = sess.consume_task_params("challenge_endless")
    assert merged == {"prefer_blitz": True, "max_blitz_count": 6, "buy_diamond_items": False, "max_runs": 2}
    assert sess.consume_task_params("challenge_endless") == {}

    sess.update_config(diamond_budget=5000)
    sess.update_config(diamond_budget_cap=0)
    assert sess.config.diamond_budget == 0


def test_is_orange_button_active_fail_closed():
    assert sweep_planner.is_orange_button_active_bgr(None, [0, 0, 50, 50]) is False
    assert sweep_planner.is_orange_button_active_bgr(np.zeros((10, 10, 3), dtype=np.uint8), [50, 50, 20, 20]) is False

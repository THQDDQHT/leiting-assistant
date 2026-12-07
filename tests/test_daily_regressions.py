import json
from pathlib import Path

import pytest

from agent.actions.cruise_director import cruise_entry_prompt
from agent.actions.team_daily import expedition_sweep_cost_ok
from agent.core.revive import ReviveScreen, handle_revive
from agent.core.runtime_state import RuntimeSession
from agent.mcp_server import LeitingMcpRuntime


def test_daily_stamina_ledger_is_shared_and_rejects_other_spending(tmp_path):
    key = "daily_stamina_20261203"
    runtime = LeitingMcpRuntime(project_root=tmp_path)
    run = runtime._open_run(key, 5000, True)
    run.record_spend("stamina", 50)
    resumed = LeitingMcpRuntime(project_root=tmp_path)._open_run(key, None, True)
    assert resumed.diamonds_spent == 50
    resumed.record_spend("overlimit_max_draco", 200)
    assert resumed.diamonds_spent == 250
    for kind in ("revive", "team_donate", "endless_supply", "challenge_endless_group_revive"):
        with pytest.raises(RuntimeError, match="仅限购买体力"):
            resumed.reserve_spend(kind, 20)
    assert len(run.spend_records) == 2


def test_cruise_prompts_and_boss_ticket_cost_from_game_log():
    assert cruise_entry_prompt("您的预设方案战力低于敌方战力，是否强制挑战？")[0] == "战力低于敌方"
    assert cruise_entry_prompt("预设原晶失效，是否以预设方案继续出击？")[0] == "预设原晶失效"
    assert cruise_entry_prompt("是否确认购买？") is None
    assert expedition_sweep_cost_ok(["×5", "×1579"])
    assert not expedition_sweep_cost_ok(["×5", "×4"])
    assert not expedition_sweep_cost_ok(["×5"])


def test_unchanged_free_revive_popup_is_reported_without_second_click(monkeypatch):
    monkeypatch.setattr("agent.core.revive.time.sleep", lambda _: None)
    popup = ReviveScreen([
        {"text": "本局还有4次复活机会", "center": [358, 554], "score": .99},
        {"text": "复活", "center": [494, 652], "score": 1.0},
        {"text": "复活20", "center": [228, 653], "score": .99},
    ])
    clicks = []
    result = handle_revive(RuntimeSession(), popup, lambda: popup, lambda pt: clicks.append(pt) or True,
                           action_kind="revive", stopped=lambda: False, allow_free=True)
    assert result.kind == "unconfirmed"
    assert clicks == [(494, 652)]


def test_interrupted_job_keeps_prior_results_after_host_restart(tmp_path):
    job = "job_040339_87525f"
    runtime = tmp_path / "runtime"
    run = RuntimeSession()
    run.checkpoint_path = runtime / f"report_{job}.partial.json"
    run.record_task("sweep_hero_and_levels", "incomplete", "小组赛邀请", metrics={"英雄扫荡次数": 3})
    run.start_task("challenge_endless")
    report = LeitingMcpRuntime(project_root=tmp_path).get_last_report(job)
    assert report["partial"]
    sweep, battle = report["report"]["tasks"]
    assert sweep["status"] == "incomplete" and sweep["metrics"]["英雄扫荡次数"] == 3
    assert battle["status"] == "incomplete"
    assert json.loads(Path(report["json_path"]).read_text(encoding="utf-8"))["run_id"] == run.run_id


def test_hero_sweep_reads_stage_name_and_reports_verified_action(monkeypatch):
    from unittest.mock import MagicMock
    from agent.actions import sweep_planner as planner

    action = planner.LtSweepPlannerAction()
    session = RuntimeSession()
    buttons = iter([[(510, 500, 82, 40, "扫荡20")], [], []])
    def boxes(context, image, pattern, roi):
        return [(230, 100, 90, 20, "快速扫荡")] if pattern == "快速扫荡" else next(buttons)

    def texts(context, image, roi):
        return (["今日剩余1次"] if roi[0] == 460 else ["第20关·未来的约定"]), 1.0

    monkeypatch.setattr(planner, "SESSION", session)
    monkeypatch.setattr(planner, "_collect_ocr_boxes", boxes)
    monkeypatch.setattr(planner, "ocr_region_texts", texts)
    monkeypatch.setattr(planner, "is_orange_button_active_bgr", lambda *args: True)
    monkeypatch.setattr(planner, "stop_requested", lambda: False)
    monkeypatch.setattr(planner.time, "sleep", lambda _: None)
    monkeypatch.setattr(planner, "capture_task_evidence_image", lambda *args: "")
    monkeypatch.setattr(planner, "_close_modal_until_gone", lambda *args: None)
    results = iter(["ok", "swept", "ok", "ok"])
    monkeypatch.setattr(action, "_dismiss_sweep_result_overlay", lambda *args, **kwargs: next(results))
    controller = MagicMock()
    action._run_dynamic_list_sweep(None, controller, max_scroll_pages=5, claim_double=True)
    record = session.task_results["sweep_hero_and_levels"]
    assert record.status == "completed"
    assert record.metrics == {"英雄扫荡次数": 1, "翻页次数": 1}
    controller.post_click.assert_called_once()


@pytest.mark.parametrize("join_day", [False, True])
def test_team_expedition_first_sortie_then_ticket_sweeps(monkeypatch, join_day):
    from unittest.mock import MagicMock
    from agent.actions import team_daily as team

    remaining = 3
    session = RuntimeSession()
    controller = MagicMock()

    def read(context, image, roi):
        if roi[0] == 160:
            return [f"今日挑战次数剩余{remaining}次"], 1.0
        if roi[0] == 75:
            return ["今日伤害", "0" if remaining == 3 else "95836051"], 1.0
        if roi[0] == 100:
            return ["是否根据今日最高伤害记录进行扫荡?", "今日最高伤害记录：95836051"], 1.0
        return ["加入战队次日可参与BOSS征讨"] if join_day else [], 1.0

    def boxes(context, image, pattern, roi):
        if roi[0] == 385:
            return [(492, 711, 32, 23, "×5"), (485, 776, 62, 22, "×1579")]
        return [(roi[0], roi[1], 32, 20, "扫荡")]

    def click(x, y):
        nonlocal remaining
        if (x, y) == (407, 698):
            remaining -= 1
        return MagicMock()

    def first_fight(*args, **kwargs):
        nonlocal remaining
        assert remaining == 3
        remaining -= 1
        return MagicMock(started=True)

    monkeypatch.setattr(team, "SESSION", session)
    monkeypatch.setattr(team, "ocr_region_texts", read)
    monkeypatch.setattr(team, "_collect_ocr_boxes", boxes)
    monkeypatch.setattr(team, "_click_ocr", lambda *a, **kw: False)
    monkeypatch.setattr(team, "_dismiss_team_popups", lambda *a, **kw: None)
    monkeypatch.setattr(team, "is_orange_button_active_bgr", lambda *a: True)
    monkeypatch.setattr(team, "stop_requested", lambda: False)
    monkeypatch.setattr(team.time, "sleep", lambda _: None)
    monkeypatch.setattr(team, "run_single_battle", first_fight)
    controller.post_click.side_effect = click
    result = team.LtTeamDailyAction._run_boss_expedition(None, controller, allow_boss_battle=True, boss_timeout_s=180)
    metrics = session.task_results["team_daily"].metrics
    if join_day:
        assert result == (0, 0) and metrics["征讨剩余"] == 3
        assert metrics["征讨跳过原因"] == "加入战队次日可参与BOSS征讨"
    else:
        assert result == (2, 1) and metrics["征讨剩余"] == 0


def test_cruise_defeat_hint_overrides_generic_score_screen(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from agent.actions import combat_pilot as pilot

    controller = MagicMock()
    context = MagicMock()
    context.run_recognition.return_value = SimpleNamespace(
        hit=True, box=[300, 998, 120, 45],
        all_results=[SimpleNamespace(text="败了？没关系，强化装备后再回来试试！"), SimpleNamespace(text="继续")],
    )
    frames = iter([["本次得分"], ["巡航战力"], []])
    monkeypatch.setattr(pilot, "ocr_region_texts", lambda *a: (next(frames), 1.0))
    monkeypatch.setattr(pilot, "stop_requested", lambda: False)
    monkeypatch.setattr(pilot.time, "sleep", lambda _: None)
    assert pilot._detect_and_handle_settlement(context, controller, None, combat_started=True) == "defeat"


@pytest.mark.parametrize(("result", "cleared"), [("defeat", 0), ("settled", 0), ("victory", 1)])
def test_cruise_counts_only_confirmed_victory(monkeypatch, result, cleared):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from agent.actions import cruise_director as cruise

    session = RuntimeSession()
    monkeypatch.setattr(cruise, "SESSION", session)
    action = cruise.LtCruiseDirectorAction()
    monkeypatch.setattr(cruise, "stop_requested", lambda: False)
    monkeypatch.setattr(cruise.time, "sleep", lambda _: None)
    monkeypatch.setattr(cruise, "_collect_ocr_boxes", lambda ctx, img, pattern, roi:
                        [(260, 1100, 110, 60, "挑战")] if roi[1] == 1055 else [])
    monkeypatch.setattr(cruise, "try_pick_cruise_equation", lambda *a, **kw: False)
    monkeypatch.setattr(cruise, "confirm_cruise_entry", lambda *a: "")
    monkeypatch.setattr(cruise, "run_single_battle", lambda *a, **kw:
                        SimpleNamespace(started=True, result=result, equations_picked=0, note=""))
    monkeypatch.setattr(cruise, "capture_task_evidence_image", lambda *a: "")
    monkeypatch.setattr(action, "_handle_post_node_popups", lambda *a, **kw: 0)
    monkeypatch.setattr(action, "_exit_cruise", lambda *a, **kw: None)
    assert action.run(MagicMock(), SimpleNamespace(custom_action_param='{"max_nodes_per_run":1}'))
    record = session.task_results["challenge_cruise"]
    assert record.metrics["攻克节点数"] == cleared
    assert record.status == ("completed" if cleared else "incomplete")


def test_spend_ledger_reconcile_releases_pending_and_updates_actual(tmp_path):
    ledger_path = tmp_path / "ledger.sqlite3"
    session = RuntimeSession(run_id="daily_stamina_20261204", ledger_path=ledger_path, diamond_budget=5000)
    first = session.reserve_spend("treasure_wheel", 450, "预留 15 次")
    assert session.diamonds_spent == 450
    session.reconcile_spend(first, 150, "实扣 5 次 150 钻")
    assert first.status == "confirmed" and first.amount == 150
    assert session.diamonds_spent == 150

    second = session.reserve_spend("treasure_wheel", 270, "预留 9 次")
    session.reconcile_spend(second, 0, "未扣钻撤销")
    assert session.diamonds_spent == 150
    # 核销完成后不再触发「上一笔扣钻待核实」
    third = session.reserve_spend("boss_sweep", 50, "BOSS 扫荡")
    session.resolve_spend(third, clicked=True)
    assert session.diamonds_spent == 200


def test_daily_wheel_handles_stop_prompt_bag_full_and_reconciles_actual_spend(monkeypatch, tmp_path):
    import numpy as np
    from unittest.mock import MagicMock
    from agent.actions import daily_panel as dp

    session = RuntimeSession(run_id="daily_stamina_20261204", ledger_path=tmp_path / "ledger.sqlite3", diamond_budget=5000)
    monkeypatch.setattr(dp, "SESSION", session)
    monkeypatch.setattr(dp, "stop_requested", lambda: False)
    monkeypatch.setattr(dp.time, "sleep", lambda _: None)
    monkeypatch.setattr("agent.recognitions.diamond_price_reco.ocr_region_items", lambda ctx, img, roi: [
        ("购买30", 0.99) if roi[1] == 550 else ("转盘", 0.99)
    ])

    img_on = np.zeros((1280, 720, 3), dtype="uint8")
    img_on[1068:1089, 149:157] = [250, 180, 30]
    img_on[1068:1089, 328:336] = [250, 180, 30]

    clicks = []
    ctrl = MagicMock()
    ctrl.post_click.side_effect = lambda x, y: (clicks.append((x, y)) or MagicMock(wait=lambda: MagicMock(succeeded=True)))

    def mk_panel(items):
        p = object.__new__(dp.Panel)
        p.context = None
        p.controller = ctrl
        p.image = img_on
        p.items = items
        return p

    base_9 = [
        (435, 22, 74, 28, "26337"),
        (310, 175, 100, 35, "转盘"),
        (230, 800, 220, 35, "今日剩余次数:9"),
        (290, 610, 120, 40, "购买30"),
    ]
    stop_modal = [
        (210, 520, 280, 40, "是否停止自动转盘?"),
        (160, 720, 120, 40, "继续"),
        (440, 720, 120, 40, "停止"),
    ]
    reward_modal = [
        (218, 228, 280, 70, "恭喜获得"),
        (320, 1057, 80, 40, "领取"),
    ]
    bag_modal = [
        (295, 164, 129, 37, "背包已满"),
        (635, 164, 38, 34, "×"),
    ]
    end_5 = [
        (435, 22, 74, 28, "26217"),
        (310, 175, 100, 35, "转盘"),
        (230, 800, 220, 35, "今日剩余次数:5"),
        (290, 610, 120, 40, "购买30"),
    ]
    frames = iter([
        mk_panel(base_9),  # pre-cleanup
        mk_panel(base_9),  # first
        mk_panel(base_9),  # double-frame check
        mk_panel(base_9),  # toggles check
        mk_panel(stop_modal),  # hit stop prompt -> click 继续
        mk_panel(reward_modal),  # hit reward -> click 领取
        mk_panel(bag_modal),  # hit bag full -> cleanup & break
        mk_panel(bag_modal),  # cleanup inside bag_full_prompt
        mk_panel(end_5),  # cleanup exit
        mk_panel(end_5),  # finally cleanup
        mk_panel(end_5),  # finally end_page -> 26337 - 26217 = 120
    ])
    monkeypatch.setattr(dp, "Panel", lambda ctx: next(frames))

    assert dp.daily_wheel(None) is True
    assert all(r.status == "confirmed" for r in session.spend_records)
    assert session.diamonds_spent == 120
    assert (220, 740) in clicks  # 点了「继续」


def test_claim_activity_matches_ocr_dropped_yi_character(monkeypatch):
    from unittest.mock import MagicMock
    from agent.actions import daily_panel as dp

    session = RuntimeSession()
    monkeypatch.setattr(dp, "SESSION", session)
    monkeypatch.setattr(dp, "stop_requested", lambda: False)
    monkeypatch.setattr(dp.time, "sleep", lambda _: None)
    monkeypatch.setattr(dp, "is_orange_button_active_bgr", lambda img, roi: True)

    clicks = []
    ctrl = MagicMock()
    ctrl.post_click.side_effect = lambda x, y: (clicks.append((x, y)) or MagicMock(wait=lambda: MagicMock(succeeded=True)))

    def mk(items):
        p = object.__new__(dp.Panel)
        p.context = None
        p.controller = ctrl
        p.image = None
        p.items = items
        return p

    frames = iter([
        mk([(301, 173, 113, 37, "活跃任务"), (169, 1220, 93, 28, "活跃战令"), (585, 441, 72, 29, "键领取")]),
        mk([(303, 174, 111, 38, "活跃战令"), (328, 941, 86, 36, "键领取"), (41, 1218, 94, 30, "活跃任务")]),
        mk([(218, 230, 287, 71, "恭喜获得"), (321, 1060, 80, 38, "领取")]),
        mk([(303, 174, 111, 38, "活跃战令"), (41, 1218, 94, 30, "活跃任务")]),
        mk([(301, 173, 113, 37, "活跃任务"), (585, 441, 72, 29, "键领取")]),
        mk([(218, 230, 287, 71, "恭喜获得"), (321, 1060, 80, 38, "领取")]),
        mk([(301, 173, 113, 37, "活跃任务"), (585, 441, 72, 29, "已领取")]),
    ])
    monkeypatch.setattr(dp, "Panel", lambda ctx: next(frames))

    assert dp.claim_activity(None) is True
    assert session.task_results["daily_mail_and_rewards"].metrics["活跃度领取回执"] == 2
    assert session.task_results["daily_mail_and_rewards"].metrics["活跃任务"] == "已领取"


def test_boss_apply_targets_fills_empty_four_slot_nightmare_and_marks_up(monkeypatch):
    import numpy as np
    from unittest.mock import MagicMock
    from agent.actions import boss_daily as bd
    from agent.actions.daily_panel import Panel

    monkeypatch.setattr(bd, "stop_requested", lambda: False)
    monkeypatch.setattr(bd.time, "sleep", lambda _: None)

    slots: list[str] = []
    up_item: list[str] = []
    screen_state = {"mode": "detail", "checked": None}
    catalog = ["弧光壁垒", "琉璃壁垒", "绝命壁垒", "寒霜壁垒"]
    ctrl = MagicMock()

    def build_panel():
        img = np.zeros((1280, 720, 3), dtype="uint8")
        items = []
        mode = screen_state["mode"]
        if mode == "detail":
            items = [(590, 1057, 96, 35, "装备UP")]
        elif mode == "missing_prompt":
            items = [(219, 564, 279, 26, "存在未选择的目标奖励"), (318, 717, 83, 39, "确认")]
        elif mode == "select":
            items = [(266, 380, 190, 36, "目标奖励选择"), (322, 822, 75, 40, "确认")]
            visible = catalog[:3] if screen_state.get("page", 0) == 0 else catalog[1:]
            xs = [104, 293, 484]
            for name, x0 in zip(visible, xs):
                items.append((x0, 488, 85, 24, name))
                cx = x0 + 42
                if name in slots:
                    items.append((cx - 30, 668, 60, 28, "已选择"))
                if screen_state["checked"] == name:
                    img[676:688, cx - 5 : cx + 5] = [20, 180, 240]
        elif mode == "up_menu":
            items = [(266, 380, 190, 36, "装备UP选择"), (322, 822, 75, 40, "确认")]
            visible = slots[:3] if screen_state.get("page", 0) == 0 else slots[1:]
            xs = [104, 293, 484]
            for name, x0 in zip(visible, xs):
                items.append((x0, 488, 85, 24, name))
                cx = x0 + 42
                if screen_state["checked"] == name or (up_item and up_item[0] == name):
                    img[676:688, cx - 5 : cx + 5] = [20, 180, 240]
        p = object.__new__(Panel)
        p.context = None
        p.controller = ctrl
        p.image = img
        p.items = items
        return p

    def on_click(x, y):
        mode = screen_state["mode"]
        if mode == "detail" and 555 <= x <= 720 and 1015 <= y <= 1140:
            screen_state["page"] = 0
            screen_state["checked"] = None
            screen_state["mode"] = "missing_prompt" if len(slots) < 4 else "up_menu"
        elif mode == "missing_prompt" and 210 <= x <= 510 and 668 <= y <= 819:
            screen_state["page"] = 0
            screen_state["checked"] = None
            screen_state["mode"] = "select"
        elif mode == "select":
            if 640 <= y <= 720:
                visible = catalog[:3] if screen_state.get("page", 0) == 0 else catalog[1:]
                idx = min(range(len(visible)), key=lambda i: abs(([146, 335, 525][i]) - x))
                screen_state["checked"] = visible[idx]
            elif 792 <= y <= 889 and screen_state["checked"]:
                slots.append(screen_state["checked"])
                screen_state["checked"] = None
                screen_state["mode"] = "detail"
        elif mode == "up_menu":
            if x >= 630 and y <= 430:
                screen_state["mode"] = "detail"
            elif 640 <= y <= 720:
                visible = slots[:3] if screen_state.get("page", 0) == 0 else slots[1:]
                idx = min(range(len(visible)), key=lambda i: abs(([146, 335, 525][i]) - x))
                screen_state["checked"] = visible[idx]
            elif 792 <= y <= 889 and screen_state["checked"]:
                up_item[:] = [screen_state["checked"]]
                screen_state["checked"] = None
                screen_state["mode"] = "detail"
        return MagicMock(wait=lambda: MagicMock(succeeded=True))

    def on_swipe(x1, y1, x2, y2, dur):
        screen_state["page"] = 1 if x1 > x2 else 0
        return MagicMock(wait=lambda: MagicMock(succeeded=True))

    ctrl.post_click.side_effect = on_click
    ctrl.post_swipe.side_effect = on_swipe
    monkeypatch.setattr(bd, "Panel", lambda ctx: build_panel())

    result = bd.apply_targets(None, build_panel(), "寒霜壁垒", capacity=4)
    assert result and "寒霜壁垒" in result and len(slots) == 4 and up_item == ["寒霜壁垒"]


def test_team_expedition_supports_new_quick_sweep_modal_and_settlement_button(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from agent.actions import combat_pilot as pilot
    from agent.actions import team_daily as team

    # 1) 战队首战结算：挑战完成 + 确定结算
    ctrl_settle = MagicMock()
    ctx_settle = MagicMock()
    ctx_settle.run_recognition.return_value = SimpleNamespace(
        hit=True, box=[440, 1150, 150, 60],
        all_results=[SimpleNamespace(text="放弃本局"), SimpleNamespace(text="确定结算")],
    )
    settle_frames = iter([["挑战完成"], ["赫拉之神"], []])
    monkeypatch.setattr(pilot, "ocr_region_texts", lambda *a: (next(settle_frames), 1.0))
    monkeypatch.setattr(pilot, "stop_requested", lambda: False)
    monkeypatch.setattr(pilot.time, "sleep", lambda _: None)
    assert pilot._detect_and_handle_settlement(ctx_settle, ctrl_settle, None, combat_started=True) == "victory"

    # 2) 新版「快速扫荡」弹窗连续扫 2 次并关闭
    remaining = 2
    modal_open = False
    session = RuntimeSession()
    controller = MagicMock()

    def read(context, image, roi):
        if roi == [160, 1085, 400, 65] or roi == [180, 705, 360, 65]:
            return [f"今日挑战次数剩余{remaining}次"], 1.0
        if roi == [75, 960, 185, 115]:
            return ["今日伤害", "69200269"], 1.0
        if roi == [60, 290, 600, 480]:
            return ["快速扫荡", "个人今日最高单次出击伤害", f"今日挑战次数剩余{remaining}次"], 1.0
        return [], 1.0

    def boxes(context, image, pattern, roi):
        if roi == [230, 285, 260, 75]:
            return [(295, 304, 128, 37, "快速扫荡")] if modal_open else []
        if roi == [570, 1060, 140, 75]:
            return [(596, 1073, 69, 44, "扫荡")]
        if roi == [220, 775, 280, 95]:
            return [(283, 805, 152, 36, "扫荡×5")]
        if roi == [220, 775, 280, 145]:
            return [(283, 805, 152, 36, "扫荡×5"), (341, 872, 70, 24, "×1668")]
        return []

    def click(x, y):
        nonlocal remaining, modal_open
        if 570 <= x <= 710 and 1060 <= y <= 1135:
            modal_open = True
        elif 280 <= x <= 440 and 800 <= y <= 850 and modal_open:
            remaining -= 1
        elif x == 654 and y == 319:
            modal_open = False
        return MagicMock()

    monkeypatch.setattr(team, "SESSION", session)
    monkeypatch.setattr(team, "ocr_region_texts", read)
    monkeypatch.setattr(team, "_collect_ocr_boxes", boxes)
    monkeypatch.setattr(team, "_dismiss_team_popups", lambda *a, **kw: None)
    monkeypatch.setattr(team, "is_orange_button_active_bgr", lambda *a: True)
    monkeypatch.setattr(team, "stop_requested", lambda: False)
    monkeypatch.setattr(team.time, "sleep", lambda _: None)
    controller.post_click.side_effect = click

    sweeps, battles = team.LtTeamDailyAction._run_boss_expedition(None, controller, allow_boss_battle=True, boss_timeout_s=180)
    assert (sweeps, battles) == (2, 0)
    assert not modal_open
    assert session.task_results["team_daily"].metrics["征讨剩余"] == 0


def test_cruise_single_teal_card_and_equation_victory_transition(monkeypatch):
    import numpy as np
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from agent.actions import combat_pilot as pilot
    from agent.recognitions.cruise_equation_reco import (
        EquationCardCandidate,
        choose_equation_card,
        estimate_card_quality_bgr,
    )

    teal_card = np.zeros((200, 160, 3), dtype="uint8")
    teal_card[:60, :] = [195, 240, 45]  # BGR 青绿色
    assert estimate_card_quality_bgr(teal_card) == "green"

    choice = choose_equation_card([
        EquationCardCandidate(0, (20, 420, 225, 440), "技巧回路·II", "unknown"),
        EquationCardCandidate(1, (248, 420, 225, 440), "", "unknown"),
        EquationCardCandidate(2, (475, 420, 225, 440), "", "unknown"),
    ])
    assert choice.index == 0

    ctrl = MagicMock()
    ctx = MagicMock()
    ctx.run_recognition.return_value = SimpleNamespace(
        hit=True, box=[300, 998, 120, 45], all_results=[SimpleNamespace(text="继续")],
    )
    frames = iter([["本次得分"], ["选择增益方程"]])
    monkeypatch.setattr(pilot, "ocr_region_texts", lambda *a: (next(frames), 1.0))
    monkeypatch.setattr(pilot, "stop_requested", lambda: False)
    monkeypatch.setattr(pilot.time, "sleep", lambda _: None)
    assert pilot._detect_and_handle_settlement(ctx, ctrl, None, combat_started=True) == "victory"


def test_rotating_events_free_tier_missing_digit_and_vortex_plus_sign(monkeypatch):
    from unittest.mock import MagicMock
    from agent.actions.daily_panel import Panel
    from agent.actions import rotating_events as re_mod

    monkeypatch.setattr(re_mod, "stop_requested", lambda: False)
    monkeypatch.setattr(re_mod.time, "sleep", lambda _: None)

    clicks = []
    ctrl = MagicMock()
    ctrl.post_click.side_effect = lambda x, y: (clicks.append((x, y)) or MagicMock(wait=lambda: MagicMock(succeeded=True)))

    def mk(items):
        p = object.__new__(Panel)
        p.context = None
        p.controller = ctrl
        p.image = None
        p.items = items
        return p

    vortex_page = mk([
        (135, 1097, 142, 52, "寻宝一次"),
        (443, 1097, 142, 52, "寻宝十次"),
        (328, 808, 26, 26, "+"),
        (350, 812, 19, 18, "2"),
    ])
    assert re_mod.vortex_count(vortex_page) == 2

    draw_reward = mk([
        (218, 230, 287, 71, "恭喜获得"),
        (137, 1057, 80, 40, "确定"),
        (459, 1060, 119, 37, "再抽1次"),
    ])
    assert re_mod.reward(None, draw_reward) is True
    assert clicks[-1] == (177, 1077)  # 点左键「确定」，绝不点「再抽1次」

    shop_items = [
        (19, 526, 323, 23, "收集雷暴涡芯，参与【万钧狂雷】"),
        (528, 593, 87, 23, "每日限量："),
        (550, 641, 60, 31, "免费"),
        (557, 784, 45, 29, "6元"),
    ]
    home_page = mk([(5, 553, 86, 28, "惊雷入阵")])
    shop_frames = iter([
        mk(shop_items),  # open check
        mk(shop_items),  # double-frame verify
        mk([(218, 230, 287, 71, "恭喜获得"), (321, 1060, 80, 38, "领取")]),  # reward
        mk(shop_items),  # close shop -> click (650, 504)
        vortex_page,  # landed on 万钧狂雷
    ])
    monkeypatch.setattr(re_mod, "Panel", lambda ctx: next(shop_frames))
    claimed, status, _ = re_mod.event_shop(None, home_page)
    assert claimed == 2 and status == "免费档领取成功"


def test_mcp_overlimit_popup_allows_free_challenge_and_blocks_200_trial(tmp_path):
    from unittest.mock import MagicMock

    rt = LeitingMcpRuntime(project_root=tmp_path)
    items = [
        {"text": "超限挑战", "center": [358, 405], "box": [293, 386, 131, 38], "score": 0.99},
        {"text": "X", "center": [656, 404], "box": [640, 388, 32, 32], "score": 0.99},
        {"text": "挑战", "center": [359, 796], "box": [325, 776, 69, 40], "score": 0.99},
        {"text": "试用[MAX]装备（试用不进入排行榜单）", "center": [262, 949], "box": [59, 938, 406, 23], "score": 0.99},
        {"text": "200", "center": [584, 949], "box": [543, 933, 83, 32], "score": 0.99},
    ]
    rt._observer = MagicMock()
    rt._observer.capture.return_value = MagicMock(frame_id=1)
    rt._observer.recognize.side_effect = lambda frame, roi=None, expected=None: (
        [i for i in items if i["text"] == "挑战"] if expected and "挑战" in expected else items
    )
    rt._controller = MagicMock()
    rt._controller.post_click.return_value = MagicMock(wait=lambda: MagicMock(succeeded=True))
    rt._tasker = MagicMock()

    # 免费「挑战」和关闭「X」允许点击
    assert rt.tap(359, 796, wait_ms=0)["ok"] is True
    assert rt.tap(656, 404, wait_ms=0)["ok"] is True
    assert rt.click_text("^挑战$", roi=[280, 750, 160, 90], wait_ms=0)["ok"] is True
    # 底部 200 钻试用按钮仍严格拦截
    blocked = rt.tap(584, 949, wait_ms=0)
    assert blocked["ok"] is False and blocked["blocked"] is True

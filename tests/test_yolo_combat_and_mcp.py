from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pytest
from PIL import Image

from agent.combat.dodge_planner import BulletVelocityTracker, DodgeConfig, SafetyGridDodgePlanner
from agent.combat.mumu_fast_io import FingerDragConfig, FingerDragController
from agent.combat.types import CombatFrameState, Detection, TrackedBullet
from agent.core.runtime_state import RuntimeSession
from agent.mcp_server import LeitingMcpRuntime, check_atomic_diamond_guard

CAPTURES_DIR = Path(__file__).resolve().parent.parent / "captures"


def _load_bgr(name: str) -> np.ndarray:
    rgb = np.array(Image.open(CAPTURES_DIR / name).convert("RGB"))
    return rgb[:, :, ::-1].copy()


def test_bullet_velocity_tracker_estimates_motion_and_filters_upward_own_fire():
    tracker = BulletVelocityTracker()
    player = (360.0, 980.0)

    # Frame 0: 敌弹在 (360, 500)，疑似误检己方子弹在 (360, 880)
    b_enemy_0 = Detection(1, "enemy_bullet", 0.9, 348, 488, 372, 512)
    b_own_0 = Detection(1, "enemy_bullet", 0.7, 350, 870, 370, 890)
    res0 = tracker.update(1.0, [b_enemy_0, b_own_0], player_pos=player)
    assert len(res0) == 2

    # Frame 1 (+0.05s): 敌弹向下移动 +20px (vy=+400)，己方子弹高速向上移动 -30px (vy=-600)
    b_enemy_1 = Detection(1, "enemy_bullet", 0.92, 348, 508, 372, 532)
    b_own_1 = Detection(1, "enemy_bullet", 0.7, 350, 840, 370, 860)
    res1 = tracker.update(1.05, [b_enemy_1, b_own_1], player_pos=player)
    # 物理复核必须剔除高速向上飞的己方子弹，只保留向下飞的敌弹
    assert len(res1) == 1
    assert res1[0].vy > 250.0


def test_safety_grid_planner_dodges_bullet_laser_and_panics_when_boxed_in():
    planner = SafetyGridDodgePlanner(config=DodgeConfig())

    # 1) 迎面飞来的高速敌弹 -> 必须左右躲开中心 x=360
    incoming = TrackedBullet(1, cx=360.0, cy=880.0, radius=18.0, vx=0.0, vy=450.0)
    cmd = planner.plan(
        CombatFrameState(timestamp=10.0, player_pos=(360.0, 995.0), bullets=(incoming,))
    )
    assert abs(cmd.target_x - 360.0) >= 35.0

    # 2) 激光竖直射向 x=360 -> 必须逃离激光走廊
    laser = Detection(2, "enemy_laser", 0.9, 340.0, 150.0, 380.0, 1100.0)
    cmd_l = planner.plan(
        CombatFrameState(timestamp=11.0, player_pos=(360.0, 995.0), lasers=(laser,))
    )
    assert abs(cmd_l.target_x - 360.0) >= 45.0

    # 3) 无威胁时有安全增益道具 -> 主动靠近拾取
    pwr = Detection(4, "powerup", 0.9, 430.0, 950.0, 490.0, 1010.0)
    cmd_p = planner.plan(
        CombatFrameState(timestamp=12.0, player_pos=(360.0, 995.0), powerups=(pwr,))
    )
    assert cmd_p.target_x > 380.0

    # 4) 全屏密集弹幕封死无处可逃 -> 必须自动触发护盾，护盾冷却后再触发爆弹
    curtain = tuple(
        TrackedBullet(i, cx=float(x), cy=float(y), radius=24.0, vx=0.0, vy=120.0)
        for i, (x, y) in enumerate(
            (x, y) for x in range(70, 660, 42) for y in range(640, 1140, 48)
        )
    )
    cmd_s = planner.plan(
        CombatFrameState(timestamp=20.0, player_pos=(360.0, 995.0), bullets=curtain, hp_ratio=0.45)
    )
    assert cmd_s.trigger_shield is True
    assert cmd_s.trigger_bomb is False

    # 护盾刚进入冷却 -> 再次被弹幕封死应改用爆弹清屏
    cmd_b = planner.plan(
        CombatFrameState(timestamp=22.0, player_pos=(360.0, 995.0), bullets=curtain, hp_ratio=0.40)
    )
    assert cmd_b.trigger_bomb is True


def test_finger_drag_controller_keeps_continuous_hold_and_multitouch_skills():
    ctrl = MagicMock()
    for m in ("post_touch_down", "post_touch_move", "post_touch_up"):
        getattr(ctrl, m).return_value.wait.return_value = None

    drag = FingerDragController(
        ctrl,
        FingerDragConfig(anchor_x=360.0, anchor_y=960.0, prefer_direct_nemu_touch=False),
    )
    drag.move_delta(30.0, -10.0)
    drag.move_delta(40.0, 0.0)
    # 首次按下一次 contact=0，后续连续 touch_move 不松手
    assert ctrl.post_touch_down.call_count == 1
    assert ctrl.post_touch_move.call_count == 2
    assert ctrl.post_touch_up.call_count == 0

    # 第二指 contact=1 触发护盾不打断 contact=0
    drag.tap_skill("shield")
    down_contacts = [c.args[0] for c in ctrl.post_touch_down.call_args_list]
    assert down_contacts == [0, 1]

    drag.release_all()
    up_contacts = [c.args[0] for c in ctrl.post_touch_up.call_args_list]
    assert 0 in up_contacts and 1 in up_contacts


def test_mcp_atomic_diamond_guard_blocks_pay_prompts_by_default():
    ok, reason = check_atomic_diamond_guard(
        ["确认购买", "花费钻石 200", "取消", "确定"],
        allow_diamond_spend=False,
    )
    assert ok is False
    assert "护栏拦截" in reason

    ok_allowed, _ = check_atomic_diamond_guard(
        ["确认购买", "花费钻石 200"],
        allow_diamond_spend=True,
    )
    assert ok_allowed is False

    ok_safe, _ = check_atomic_diamond_guard(
        ["活动关卡", "陨石陷阱", "扫荡", "返回"],
        allow_diamond_spend=False,
    )
    assert ok_safe is True


@pytest.mark.skipif(
    not (CAPTURES_DIR / "H4_friend_blitz_now_720x1280.png").exists(),
    reason="需要本地实战截图",
)
def test_motion_color_auto_labeler_detects_player_enemy_and_powerups_on_live_capture():
    pytest.importorskip("cv2")
    from agent.combat.auto_labeler import MotionColorAutoLabeler

    bgr = _load_bgr("H4_friend_blitz_now_720x1280.png")
    labeler = MotionColorAutoLabeler()
    dets = labeler.detect_frame(bgr)
    by_cls = {}
    for d in dets:
        by_cls.setdefault(d.cls_name, []).append(d)

    assert "player_core" in by_cls
    assert "enemy" in by_cls
    # H4 截图画面中有 1 个蓝色护盾圈和 1 个黄色 >> 武器升级圈
    assert len(by_cls.get("powerup", [])) >= 1


def test_mcp_parse_top_resources_handles_split_stamina_boxes():
    rt = LeitingMcpRuntime.__new__(LeitingMcpRuntime)
    items = [
        {"text": "65/", "box": [104, 22, 40, 26], "center": [124, 35], "score": 0.99},
        {"text": "/120", "box": [133, 22, 53, 26], "center": [159, 35], "score": 0.99},
        {"text": "4276437", "box": [250, 24, 102, 24], "center": [301, 36], "score": 1.0},
        {"text": "27045", "box": [434, 21, 74, 28], "center": [471, 35], "score": 1.0},
        {"text": "2:58", "box": [60, 25, 40, 21], "center": [80, 35], "score": 0.98},
    ]
    res = rt._parse_top_resources(items)
    assert res == {"stamina": 65, "stamina_cap": 120, "gold": 4276437, "diamonds": 27045}

    # 满体力无倒计时时（如 320/120）会左移至 x≈74
    items_full = [
        {"text": "320/120", "box": [74, 21, 96, 29], "center": [122, 35], "score": 0.99},
        {"text": "4284074", "box": [248, 22, 106, 28], "center": [301, 36], "score": 1.0},
        {"text": "26595", "box": [435, 22, 74, 28], "center": [472, 36], "score": 1.0},
    ]
    assert rt._parse_top_resources(items_full) == {
        "stamina": 320,
        "stamina_cap": 120,
        "gold": 4284074,
        "diamonds": 26595,
    }


def test_session_combat_mode_config_toggles_cleanly():
    sess = RuntimeSession()
    assert sess.config.combat_mode == "yolo_dodge"
    sess.update_config(combat_mode="classic_sweep")
    assert sess.config.combat_mode == "classic_sweep"
    sess.update_config(combat_mode="invalid_mode")
    assert sess.config.combat_mode == "classic_sweep"
    sess.update_config(combat_mode="yolo_dodge")
    assert sess.config.combat_mode == "yolo_dodge"
def test_guarded_purchase_resolves_stamina_defaults_even_when_override_strips_fields():
    from agent.actions.guarded_purchase import resolve_guarded_purchase_params

    merged = resolve_guarded_purchase_params({"action_kind": "stamina", "max_purchases": 20, "expected_costs": []})
    assert merged["max_purchases"] == 20
    assert merged["expected_costs"] == [50, 100, 150, 200]
    assert merged["price_roi"] == [90, 735, 230, 85]
    assert merged["count_roi"] == [70, 685, 270, 55]
    assert merged["buy_target"] == [203, 776]
    assert merged["required_keywords"] == ["体力购买"]


def test_overlimit_confirm_handles_crystal_warning_continue_battle():
    from types import SimpleNamespace
    from agent.actions.overlimit_director import LtOverlimitDirectorAction

    if LtOverlimitDirectorAction is None:
        pytest.skip("需要 maafw AgentServer 环境")

    ctrl = MagicMock()
    ctrl.cached_image = np.zeros((1280, 720, 3), dtype=np.uint8)
    ctrl.post_screencap.return_value.wait.return_value = None
    ctrl.post_click.return_value.wait.return_value = None

    ctx = MagicMock()
    calls = {"n": 0}

    def fake_run_reco(node, img, pipeline_override=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return SimpleNamespace(
                hit=True,
                filtered_results=[SimpleNamespace(box=[440, 770, 160, 50], text="继续战斗")],
                all_results=[],
                best_result=None,
            )
        return SimpleNamespace(hit=False, filtered_results=[], all_results=[], best_result=None)

    ctx.run_recognition.side_effect = fake_run_reco
    LtOverlimitDirectorAction._click_optional_start_confirm(ctx, ctrl)
    ctrl.post_click.assert_called_once_with(520, 795)


def test_handle_revive_popup_prefers_free_revive_then_declines(monkeypatch):
    from types import SimpleNamespace
    from agent.actions.combat_pilot import handle_revive_popup_with_context

    monkeypatch.setattr("agent.core.revive.time.sleep", lambda _: None)
    ctrl = MagicMock()
    ctrl.post_click.return_value.wait.return_value.succeeded = True
    img = np.zeros((1280, 720, 3), dtype=np.uint8)
    title = SimpleNamespace(box=[246, 541, 225, 27], text="本局还有4次复活机会", score=.99)
    free = SimpleNamespace(box=[447, 635, 96, 37], text="免广告复活", score=.95)
    ctx = MagicMock()
    ctrl.cached_image = img.copy()
    ctrl.cached_image[22:33, 18:80] = (220, 160, 40)
    ctrl.cached_image[30:53, 115:230] = (25, 162, 241)
    ctx.run_recognition.side_effect = [
        SimpleNamespace(all_results=[title, free]), SimpleNamespace(all_results=[]),
    ]

    result = handle_revive_popup_with_context(ctx, ctrl, img, mode="overlimit_test", allow_free_revive=True)
    assert result == "free_revive"
    ctrl.post_click.assert_called_once_with(495, 653)

    ctrl.post_click.reset_mock()
    ctx.run_recognition.side_effect = [
        SimpleNamespace(all_results=[title]),
        SimpleNamespace(all_results=[SimpleNamespace(box=[180, 250, 170, 51], text="本次得分", score=.99)]),
    ]
    result = handle_revive_popup_with_context(ctx, ctrl, img, mode="overlimit_test", allow_free_revive=True)
    assert result == "declined"
    ctrl.post_click.assert_called_once_with(614, 558)


def test_shared_yolo_detector_and_mcp_watcher_dismiss_popups_and_tools(tmp_path: Path):
    from agent.combat.yolo_detector import get_shared_yolo_detector
    from agent.mcp_server import create_mcp_server

    d1 = get_shared_yolo_detector(tmp_path / "missing_a.pt", allow_fallback=True)
    d2 = get_shared_yolo_detector(tmp_path / "missing_a.pt", allow_fallback=True)
    assert d1 is d2

    # 合并倒计时+体力的顶部文本解析
    rt = LeitingMcpRuntime(project_root=tmp_path)
    parsed = rt._parse_top_resources(
        [
            {"text": "1:10 114/120", "box": [60, 24, 131, 25], "center": [125, 36], "score": 0.99},
            {"text": "2:58", "box": [60, 24, 40, 21], "center": [80, 35], "score": 0.98},
        ]
    )
    assert parsed["stamina"] == 114 and parsed["stamina_cap"] == 120

    # dismiss_popups 点击安全提示后遇扣钻语境立刻停手
    ctrl = MagicMock()
    ctrl.cached_image = np.zeros((1280, 720, 3), dtype=np.uint8)
    ctrl.post_screencap.return_value.wait.return_value = None
    ctrl.post_click.return_value.wait.return_value = None
    rt._controller = ctrl
    rt._tasker = MagicMock()
    rt._ensure_connected = MagicMock()

    ocr_seq = [
        [{"text": "我知道了", "box": [260, 820, 160, 50], "center": [340, 845], "score": 0.99}],
        [
            {"text": "确认购买", "box": [220, 420, 180, 40], "center": [310, 440], "score": 0.99},
            {"text": "花费钻石 200", "box": [220, 560, 200, 40], "center": [320, 580], "score": 0.99},
            {"text": "确定", "box": [400, 760, 120, 50], "center": [460, 785], "score": 0.99},
        ],
    ]
    rt._run_ocr_boxes = MagicMock(side_effect=ocr_seq)
    res = rt.dismiss_popups(max_clicks=4)
    assert res["clicks"] == 1
    assert res["stopped_by_guard"] is True
    ctrl.post_click.assert_called_once_with(340, 845)

    # 守护模式开关与工具注册完整性
    st_on = rt.set_auto_combat_watcher(True, poll_interval=0.5)
    assert st_on["enabled"] is True
    assert st_on["thread_alive"] is True
    st_off = rt.set_auto_combat_watcher(False)
    assert st_off["enabled"] is False
    rt.shutdown()

    mcp = create_mcp_server(rt)
    tool_mgr = getattr(mcp, "_tool_manager", None)
    if tool_mgr is not None and hasattr(tool_mgr, "list_tools"):
        names = {t.name for t in tool_mgr.list_tools()}
        expected_tools = {
            "list_tasks",
            "start_task",
            "get_job_status",
            "cancel_job",
            "take_control",
            "get_last_report",
            "get_screen",
            "tap",
            "swipe",
            "click_text",
            "guarded_spend",
            "dismiss_popups",
            "ensure_home",
            "start_yolo_combat",
            "set_auto_combat_watcher",
            "get_watcher_status",
            "get_combat_telemetry",
            "record_combat_frames",
        }
        assert expected_tools.issubset(names), f"missing tools: {expected_tools - names}"


def test_confirm_handlers_never_click_crystal_popup_body_prose(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace
    from agent.actions.overlimit_director import LtOverlimitDirectorAction
    from agent.combat import yolo_pilot
    monkeypatch.setattr(yolo_pilot, "TELEMETRY_FILE", tmp_path / "telemetry.json")

    # 1) OverlimitDirector: 传入真实日志中的正文框 (y=636) 与按钮框 (y=773)，必须点按钮 (509, 792) 而非正文 (359, 651)
    if LtOverlimitDirectorAction is not None:
        ctrl = MagicMock()
        ctrl.cached_image = np.zeros((1280, 720, 3), dtype=np.uint8)
        ctrl.post_screencap.return_value.wait.return_value = None
        ctrl.post_click.return_value.wait.return_value = None
        seen_overrides: list[dict] = []

        def fake_reco(node, img, pipeline_override=None):
            seen_overrides.append(pipeline_override or {})
            if len(seen_overrides) == 1:
                return SimpleNamespace(
                    hit=True,
                    filtered_results=[
                        SimpleNamespace(box=[447, 773, 124, 39], text="继续战斗"),
                    ],
                    all_results=[],
                    best_result=None,
                )
            return SimpleNamespace(hit=False, filtered_results=[], all_results=[], best_result=None)

        ctx = MagicMock()
        ctx.run_recognition.side_effect = fake_reco
        LtOverlimitDirectorAction._click_optional_start_confirm(ctx, ctrl)
        assert seen_overrides[0]["Helper_OcrRegion"]["roi"] == [40, 680, 640, 400]
        assert "^继\\s*续\\s*战\\s*斗$" in seen_overrides[0]["Helper_OcrRegion"]["expected"]
        ctrl.post_click.assert_called_once_with(509, 792)

    # 2) yolo_pilot: 按钮区 ROI y>=680 + 整词正则 + 最多点 4 次兜底，不可死循环至 battle_timeout
    monkeypatch.setattr(yolo_pilot.time, "sleep", lambda _s: None)
    ctrl2 = MagicMock()
    ctrl2.cached_image = np.zeros((1280, 720, 3), dtype=np.uint8)
    ctrl2.post_screencap.return_value.wait.return_value = None
    ctrl2.post_click.return_value.wait.return_value = None

    btn_overrides: list[dict] = []

    def fake_yolo_reco(node, img, pipeline_override=None):
        cfg = (pipeline_override or {}).get("Helper_OcrRegion", {})
        exp = cfg.get("expected", "")
        if "继\\s*续\\s*战\\s*斗" in exp:
            btn_overrides.append(cfg)
            return SimpleNamespace(hit=True, box=[447, 773, 124, 39])
        if cfg.get("roi") == [60, 400, 600, 320]:
            return SimpleNamespace(
                hit=True,
                all_results=[SimpleNamespace(box=[94, 592, 337, 30], text="您的预设方案存在失效原晶")],
                filtered_results=[SimpleNamespace(box=[94, 592, 337, 30], text="您的预设方案存在失效原晶")],
                best_result=None,
            )
        return SimpleNamespace(hit=False, box=None, all_results=[], filtered_results=[], best_result=None)

    ctx2 = MagicMock()
    ctx2.run_recognition.side_effect = fake_yolo_reco
    tel = yolo_pilot.run_yolo_battle(
        ctx2,
        mode="overlimit_test_cap",
        controller=ctrl2,
        model_path=tmp_path / "missing_cap.pt",
        battle_timeout_seconds=30.0,
        wait_combat_start_seconds=0.05,
    )
    assert tel.result == "never_started"
    assert len(btn_overrides) == 4
    assert all(cfg["roi"] == [40, 680, 640, 400] for cfg in btn_overrides)
    assert ctrl2.post_click.call_count == 4
    for call in ctrl2.post_click.call_args_list:
        assert call.args == (509, 792)

    # 3) MCP dismiss_popups: 忽略含「继续战斗/继续出击」的正文句，只点独立「继续战斗」按钮
    rt = LeitingMcpRuntime(project_root=tmp_path)
    ctrl3 = MagicMock()
    ctrl3.cached_image = np.zeros((1280, 720, 3), dtype=np.uint8)
    ctrl3.post_screencap.return_value.wait.return_value = None
    ctrl3.post_click.return_value.wait.return_value = None
    rt._controller = ctrl3
    rt._tasker = MagicMock()
    rt._ensure_connected = MagicMock()
    rt._run_ocr_boxes = MagicMock(
        return_value=[
            {"text": "您的预设方案存在失效原晶", "box": [94, 592, 337, 30], "center": [262, 607], "score": 0.99},
            {"text": "效)，是否以预设方案继续出击？", "box": [162, 636, 394, 30], "center": [359, 651], "score": 0.96},
            {"text": "点继续战斗将忽略失效原晶", "box": [110, 660, 420, 30], "center": [320, 675], "score": 0.95},
            {"text": "修改预设", "box": [148, 776, 124, 36], "center": [210, 794], "score": 0.99},
            {"text": "继续战斗", "box": [447, 773, 124, 39], "center": [509, 792], "score": 0.99},
        ]
    )
    dres = rt.dismiss_popups(max_clicks=1)
    assert dres["clicks"] == 1
    assert dres["clicked"][0]["pos"] == [509, 792]
    ctrl3.post_click.assert_called_once_with(509, 792)


def test_settlement_stamina_bar_is_not_a_battle_badge(tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from agent.combat import mumu_fast_io
    from agent.core.combat_hud import battle_badge_visible_bgr
    from agent.mcp_server import LeitingMcpRuntime
    from agent.recognitions.combat_hud_reco import detect_player_hp_bar_present_bgr

    score_page = np.zeros((1280, 720, 3), dtype=np.uint8)
    score_page[30:53, 115:230] = (25, 162, 241)
    assert detect_player_hp_bar_present_bgr(score_page[30:62, 115:520])
    assert not battle_badge_visible_bgr(score_page)

    battle = score_page.copy()
    battle[22:33, 18:80] = (220, 160, 40)
    assert battle_badge_visible_bgr(battle)

    rt = LeitingMcpRuntime(project_root=tmp_path)
    rt._controller = MagicMock(cached_image=score_page)
    rt._get_warm_yolo_detector = MagicMock(return_value=SimpleNamespace(backend_name="fixture", model_path="fixture"))
    rt._write_telemetry = MagicMock()
    rt._run_ocr_boxes = MagicMock(side_effect=[[
        {"text": "本次得分", "box": [235, 257, 250, 52], "center": [360, 283], "score": .99},
        {"text": "继续", "box": [318, 1095, 84, 40], "center": [360, 1115], "score": .99},
    ], [{"text": "闯关模式", "box": [440, 1100, 153, 60], "center": [516, 1130], "score": .99}]])
    drag = MagicMock()
    monkeypatch.setattr(mumu_fast_io, "FingerDragController", lambda *_a, **_k: drag)
    tel = rt._run_mcp_yolo_battle_loop(
        mode="fixture", timeout_seconds=1, target_fps=30, allow_free_revive=False, allow_40_revive=False,
    )
    assert tel.result == "settled"
    rt._controller.post_click.assert_called_once_with(360, 1115)

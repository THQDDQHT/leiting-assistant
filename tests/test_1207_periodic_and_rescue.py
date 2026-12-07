from __future__ import annotations

from types import SimpleNamespace

import numpy as np

from agent.actions import boss_daily, combat_pilot, overlimit_director, void_rift_director
from agent.actions.overlimit_director import LtOverlimitDirectorAction
from agent.actions.sweep_planner import LtSweepPlannerAction
from agent.core.runtime_state import RuntimeSession
from agent.mcp_server import LeitingMcpRuntime


class _FakeJob:
    def __init__(self, succeeded: bool = True):
        self.succeeded = succeeded

    def wait(self):
        return self


class _FakePage:
    def __init__(self, boxes, *, diamonds: int = 27167, clicks: list | None = None):
        self.context = object()
        self.image = np.zeros((1280, 720, 3), dtype=np.uint8)
        self.items = list(boxes) + [(430, 16, 90, 30, str(diamonds))]
        self.clicks = clicks if clicks is not None else []
        self.controller = SimpleNamespace(
            post_click=lambda x, y: (self.clicks.append((x, y)) or _FakeJob(True)),
            post_screencap=lambda: _FakeJob(True),
            cached_image=self.image,
        )

    def within(self, roi):
        x, y, w, h = roi
        return [
            it
            for it in self.items
            if x <= it[0] + it[2] / 2 < x + w and y <= it[1] + it[3] / 2 < y + h
        ]

    def find(self, pattern, roi):
        import re

        hits = [i for i in self.within(roi) if re.fullmatch(pattern, re.sub(r"\s+", "", i[4]))]
        return hits[0] if len(hits) == 1 else None

    def click(self, item):
        if not item:
            return False
        x, y, w, h = item[:4]
        self.clicks.append((x + w // 2, y + h // 2))
        return True


def test_boss_single_100_diamond_nightmare_prompt_verifies_and_charges(monkeypatch, tmp_path):
    session = RuntimeSession(
        run_id="daily_stamina_20261207",
        ledger_path=tmp_path / "ledger.sqlite3",
        diamond_budget=5000,
    )
    monkeypatch.setattr(boss_daily, "SESSION", session)
    monkeypatch.setattr(
        boss_daily,
        "ocr_region_items",
        lambda _ctx, _img, _roi: [("今日已用完，是否消耗100钻石进行扫荡?", 0.98)],
    )
    clicks: list[tuple[int, int]] = []
    prompt_boxes = [
        (178, 717, 84, 39, "取 消"),
        (461, 717, 84, 39, "确 认"),
        (488, 905, 93, 24, "本周剩余"),
        (578, 905, 57, 24, "1次"),
    ]
    after_boxes = [
        (488, 905, 93, 24, "本周剩余"),
        (578, 905, 57, 24, "0次"),
    ]
    frames = iter(
        [
            _FakePage(prompt_boxes, diamonds=27167, clicks=clicks),
            _FakePage(after_boxes, diamonds=27067, clicks=clicks),
        ]
    )
    monkeypatch.setattr(boss_daily, "fresh", lambda _ctx, _delay=0.55: next(frames))
    if LtSweepPlannerAction is not None:
        monkeypatch.setattr(
            LtSweepPlannerAction,
            "_dismiss_sweep_result_overlay",
            classmethod(lambda cls, *_a, **_kw: "swept"),
        )

    page0 = _FakePage(prompt_boxes, diamonds=27167, clicks=clicks)
    n, stop_paid, reason = boss_daily.submit_single_diamond_prompt(
        page0.context,
        page0,
        station="天龙座空间站",
        tier="nightmare",
        rem_before=1,
    )
    assert (n, stop_paid, reason) == (1, False, "已核对单次钻石扫荡")
    assert session.diamonds_spent == 100
    assert (503, 736) in clicks


def test_boss_single_diamond_prompt_cancels_cleanly_when_over_budget(monkeypatch):
    session = RuntimeSession(run_id="daily_stamina_20261207", diamond_budget=50)
    monkeypatch.setattr(boss_daily, "SESSION", session)
    monkeypatch.setattr(
        boss_daily,
        "ocr_region_items",
        lambda _ctx, _img, _roi: [("今日已用完，是否消耗100钻石进行扫荡?", 0.98)],
    )
    clicks: list[tuple[int, int]] = []
    page0 = _FakePage(
        [(178, 717, 84, 39, "取 消"), (461, 717, 84, 39, "确 认")],
        diamonds=27167,
        clicks=clicks,
    )
    n, stop_paid, reason = boss_daily.submit_single_diamond_prompt(
        page0.context,
        page0,
        station="天龙座空间站",
        tier="nightmare",
        rem_before=1,
    )
    assert (n, stop_paid, reason) == (0, True, "免费门票已用完")
    assert session.diamonds_spent == 0
    assert clicks == [(220, 736)]


def test_boss_daily_exhausted_popup_and_split_remaining_ocr():
    split_zero = _FakePage([(488, 905, 93, 24, "本周剩余"), (578, 905, 57, 24, "0次")])
    split_fullwidth = _FakePage([(488, 905, 94, 24, "今日剩余"), (578, 905, 57, 24, "４次")])
    assert boss_daily._read_remaining_count(split_zero) == 0
    assert boss_daily._read_remaining_count(split_fullwidth) == 4

    exhausted_modal = _FakePage(
        [
            (165, 585, 390, 27, "今日已用尽，明天再来继续挑战吧"),
            (318, 717, 83, 39, "确认"),
        ]
    )
    assert boss_daily._is_daily_exhausted_modal(exhausted_modal)
    assert not boss_daily._is_uncleared_stage_modal(exhausted_modal)

    uncleared_modal = _FakePage(
        [
            (120, 584, 478, 30, "挑战通过一次关卡后，才可以进行扫荡"),
            (318, 717, 83, 39, "确认"),
        ]
    )
    assert boss_daily._is_uncleared_stage_modal(uncleared_modal)
    assert not boss_daily._is_daily_exhausted_modal(uncleared_modal)


def test_mcp_allows_safe_cancel_on_paid_dialog_while_blocking_confirm(tmp_path):
    rt = LeitingMcpRuntime(project_root=tmp_path)
    clicks: list[tuple[int, int]] = []
    frame = SimpleNamespace(
        frame_id=1,
        captured_at="2026-12-07T04:15:00",
        bgr=np.zeros((1280, 720, 3), dtype=np.uint8),
    )
    dialog_items = [
        {"text": "今日已用完，是否消耗100钻石进行扫荡?", "score": 0.98, "box": [80, 420, 560, 44], "center": [360, 442]},
        {"text": "取 消", "score": 0.99, "box": [115, 580, 200, 75], "center": [215, 617]},
        {"text": "确 认", "score": 0.99, "box": [395, 580, 205, 75], "center": [497, 617]},
    ]

    def fake_recognize(_frame, roi=None, expected=None):
        import re

        if expected is None:
            return dialog_items
        return [it for it in dialog_items if re.search(expected, it["text"])]

    rt._observer = SimpleNamespace(capture=lambda: frame, recognize=fake_recognize, backend="fake")
    rt._controller = SimpleNamespace(
        post_click=lambda x, y: (clicks.append((x, y)) or _FakeJob(True)),
    )
    rt._tasker = object()

    blocked_confirm = rt.click_text(r"^确\s*认$", wait_ms=0)
    assert not blocked_confirm["ok"] and blocked_confirm["blocked"]
    assert clicks == []

    allowed_cancel = rt.click_text(r"^取\s*消$", wait_ms=0)
    assert allowed_cancel["ok"] and allowed_cancel["matched"]
    assert clicks == [(215, 617)]


def test_mcp_recognizes_pvp_combat_hud_and_excludes_lobby_and_cards():
    pvp_battle_items = [
        {"text": "Lv5", "score": 0.95, "box": [80, 28, 60, 30], "center": [110, 43]},
        {"text": "VS", "score": 0.98, "box": [335, 25, 50, 35], "center": [360, 42]},
        {"text": "Lv6", "score": 0.94, "box": [580, 28, 60, 30], "center": [610, 43]},
    ]
    assert LeitingMcpRuntime._is_pvp_combat_hud(pvp_battle_items)
    assert LeitingMcpRuntime._in_combat_hud(np.zeros((1280, 720, 3), dtype=np.uint8), pvp_battle_items)

    lobby_items = pvp_battle_items + [
        {"text": "自由匹配", "score": 0.99, "box": [240, 1140, 240, 80], "center": [360, 1180]},
    ]
    assert not LeitingMcpRuntime._is_pvp_combat_hud(lobby_items)

    card_pick_items = pvp_battle_items + [
        {"text": "给对手使坏", "score": 0.99, "box": [220, 45, 280, 55], "center": [360, 72]},
    ]
    assert not LeitingMcpRuntime._is_pvp_combat_hud(card_pick_items)


def test_overlimit_stage_header_deduplicates_right_wall_and_respects_auto_advance(monkeypatch):
    assert LtOverlimitDirectorAction is not None
    action = LtOverlimitDirectorAction()
    monkeypatch.setattr(overlimit_director.time, "sleep", lambda _s: None)

    # Simulate entering on Stage 5 ("暗影核心 普通通关"), advancing to Stage 6 ("终焉母舰 普通通关"),
    # and hitting the right wall so clicking right arrow stays on "终焉母舰".
    current_idx = 0
    stages = [
        ("暗影核心", "普通通关"),
        ("终焉母舰", "普通通关"),
    ]
    clicks: list[tuple[int, int]] = []
    battles_fought: list[str] = []

    def fake_click(x: int, y: int):
        nonlocal current_idx
        clicks.append((x, y))
        if (x, y) == (685, 560) and current_idx < len(stages) - 1:
            current_idx += 1
        return _FakeJob(True)

    controller = SimpleNamespace(
        post_click=fake_click,
        post_screencap=lambda: _FakeJob(True),
        cached_image=np.full((1280, 720, 3), (20, 140, 240), dtype=np.uint8),
    )

    def fake_ocr(_ctx, _img, roi):
        if roi == [75, 200, 270, 65]:
            name, tag = stages[current_idx]
            return [name, tag], 0.99
        if roi == [180, 360, 360, 95]:
            return ["超限挑战"], 0.99
        if roi == [30, 890, 660, 115]:
            return ["试用[MAX]装备", "已激活"], 0.99
        if roi == [485, 905, 195, 90]:
            return ["已激活"], 0.99
        return [], 0.0

    monkeypatch.setattr(overlimit_director, "ocr_region_texts", fake_ocr)
    monkeypatch.setattr(overlimit_director, "_collect_ocr_boxes", lambda *_a, **_kw: [(325, 776, 69, 40, "挑战")])
    monkeypatch.setattr(overlimit_director, "is_orange_button_active_bgr", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        overlimit_director,
        "run_single_battle",
        lambda *_a, **_kw: (
            battles_fought.append(stages[current_idx][0])
            or SimpleNamespace(started=True, result="defeat", note="")
        ),
    )
    monkeypatch.setattr(action, "_wait_return_to_station_detail", lambda *_a, **_kw: None)

    wins, battles, purchases, locked, reason = action._run_station_overlimit_phase(
        object(),
        controller,
        board="cygnus",
        display_name="白鸟座",
        stages_per_board=6,
        needed=4,
        remaining_battle_budget=10,
        use_max_trial=True,
        max_trial_cost=200,
        remaining_purchase_budget=4,
        battle_timeout_s=60.0,
        allow_40_revive=True,
    )
    # Must fight Stage 5 and Stage 6 once each (2 battles total), NOT fight Stage 6 five times!
    assert battles_fought == ["暗影核心", "终焉母舰"]
    assert (wins, battles, purchases, locked, reason) == (0, 2, 0, False, "")


def test_void_crusade_room_state_machine_and_coop_settlement(monkeypatch):
    monkeypatch.setattr(void_rift_director.time, "sleep", lambda _s: None)
    monkeypatch.setattr(combat_pilot.time, "sleep", lambda _s: None)

    # 1) Simulate real 4-step Void Crusade matchmaking:
    #    unjoined ("集结战斗") -> lobby ("输入队伍ID进行搜索" + "快速加入") ->
    #    joined room ("准备" @ y=1248 + "离开队伍") -> force challenge ("是否强制挑战?" + "确认") ->
    #    3-player loading ("群星意志·黯域共鸣" + "0%")
    step = {"i": 0}
    clicks: list[tuple[int, int]] = []

    def advance_on_click(x: int, y: int):
        clicks.append((x, y))
        step["i"] += 1
        return _FakeJob(True)

    ctrl = SimpleNamespace(
        post_click=advance_on_click,
        post_screencap=lambda: _FakeJob(True),
        cached_image=np.zeros((1280, 720, 3), dtype=np.uint8),
    )

    def fake_ocr(_ctx, _img, roi):
        s = step["i"]
        if s == 0:
            return (["虚空讨伐", "集结战斗"] if roi[1] >= 1000 or roi[1] == 0 else []), 0.99
        if s == 1:
            return (["输入队伍ID进行搜索", "快速加入"] if roi == [80, 170, 560, 980] else ["虚空讨伐"]), 0.99
        if s == 2:
            return (["队伍ID12013", "离开队伍"] if roi == [150, 1080, 560, 200] else ["虚空讨伐"]), 0.99
        if s == 3:
            return (["您的预设方案战力低于敌方战力，是否强制挑战?"] if roi == [40, 320, 640, 440] else []), 0.99
        return (["群星意志·黯域共鸣", "0%"] if roi == [40, 160, 640, 960] else []), 0.99

    def fake_boxes(_ctx, _img, pattern, _roi):
        s = step["i"]
        if s == 0 and "集结战斗" in pattern:
            return [(291, 1170, 136, 39, "集结战斗")]
        if s == 1 and "快速加入" in pattern:
            return [(493, 1004, 92, 28, "快速加入")]
        if s == 2 and pattern == "^准\\s*备$":
            return [(321, 1248, 77, 31, "准备")]
        if s == 3 and "确" in pattern:
            return [(178, 653, 81, 40, "取消"), (457, 653, 83, 39, "确认")]
        return []

    monkeypatch.setattr(void_rift_director, "ocr_region_texts", fake_ocr)
    monkeypatch.setattr(void_rift_director, "_collect_ocr_boxes", fake_boxes)

    state, reason = void_rift_director._prepare_void_crusade_battle(object(), ctrl, match_wait_s=30.0)
    assert (state, reason) == ("ready_combat", "")
    assert clicks == [(359, 1189), (539, 1018), (359, 1263), (498, 672)]

    # 2) Simulate 3-player Void Crusade settlement ("挑战获得奖励" + "伤害统计" -> prioritizes "返回队伍")
    settle_clicks: list[tuple[int, int]] = []
    settle_ctrl = SimpleNamespace(
        post_click=lambda x, y: (settle_clicks.append((x, y)) or _FakeJob(True)),
        post_screencap=lambda: _FakeJob(True),
        cached_image=np.zeros((1280, 720, 3), dtype=np.uint8),
    )
    settle_ctx = SimpleNamespace(
        run_recognition=lambda _entry, _img, pipeline_override=None: SimpleNamespace(
            hit=True,
            box=[472, 1116, 134, 37],
            all_results=[SimpleNamespace(text="返回队伍")],
        )
    )
    ocr_frames = iter([["挑战获得奖励", "伤害统计"], ["虚空讨伐"], []])
    monkeypatch.setattr(combat_pilot, "ocr_region_texts", lambda *_a: (next(ocr_frames), 0.99))
    res = combat_pilot._detect_and_handle_settlement(
        settle_ctx, settle_ctrl, settle_ctrl.cached_image, combat_started=True
    )
    assert res == "victory"
    assert settle_clicks == [(539, 1134)]


def test_overlimit_scheme_b_circuit_breaker_and_season_rollover(monkeypatch, tmp_path):
    assert LtOverlimitDirectorAction is not None
    action = LtOverlimitDirectorAction()
    monkeypatch.setattr(overlimit_director.time, "sleep", lambda _s: None)
    session = RuntimeSession(run_id="daily_stamina_20261208", diamond_budget=5000)
    monkeypatch.setattr(overlimit_director, "SESSION", session)

    breaker_path = tmp_path / "overlimit_breaker.json"
    breaker = overlimit_director.OverlimitBreakerLedger(breaker_path, max_paid_defeats=2)
    season_1 = overlimit_director.parse_overlimit_season_dates(["超限模式", "活动时间: 11月23日 - 12月08日"])
    assert season_1 == ("11月23日-12月08日", "11月23日", "12月08日")
    assert breaker.sync_season(season_1, {"cygnus": 8}) is False

    controller = SimpleNamespace(
        post_click=lambda _x, _y: _FakeJob(True),
        post_screencap=lambda: _FakeJob(True),
        cached_image=np.full((1280, 720, 3), (20, 140, 240), dtype=np.uint8),
    )

    def fake_ocr(_ctx, _img, roi):
        if roi == [75, 200, 270, 65]:
            return ["终焉母舰", "普通通关"], 0.99
        if roi == [180, 360, 360, 95]:
            return ["超限挑战"], 0.99
        if roi == [30, 890, 660, 115]:
            return ["试用[MAX]装备", "200"], 0.99
        if roi == [485, 905, 195, 90]:
            return ["200"], 0.99
        return [], 0.0

    purchase_calls: list[str] = []
    battle_calls: list[tuple[str, bool]] = []

    monkeypatch.setattr(overlimit_director, "ocr_region_texts", fake_ocr)
    monkeypatch.setattr(overlimit_director, "_collect_ocr_boxes", lambda *_a, **_kw: [(325, 776, 69, 40, "挑战")])
    monkeypatch.setattr(overlimit_director, "is_orange_button_active_bgr", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        overlimit_director,
        "execute_guarded_purchase",
        lambda *_a, **kw: (purchase_calls.append(kw["action_kind"]) or (True, 200, "ok")),
    )
    monkeypatch.setattr(
        overlimit_director,
        "run_single_battle",
        lambda *_a, **kw: (
            battle_calls.append((kw["mode"], kw["allow_40_revive"]))
            or SimpleNamespace(started=True, result="defeat", note="")
        ),
    )
    monkeypatch.setattr(action, "_wait_return_to_station_detail", lambda *_a, **_kw: None)

    def run_once(day: str):
        return action._run_station_overlimit_phase(
            object(),
            controller,
            board="cygnus",
            display_name="白鸟座",
            stages_per_board=1,
            needed=1,
            remaining_battle_budget=5,
            use_max_trial=True,
            max_trial_cost=200,
            remaining_purchase_budget=4,
            battle_timeout_s=60.0,
            allow_40_revive=True,
            breaker=breaker,
            allow_free_retry_after_break=True,
            today_str=day,
        )

    # Try 1 & Try 2: full firepower (MAX + 40-diamond revive allowed) -> 2 defeats trigger circuit breaker
    run_once("2026-12-07")
    assert not breaker.is_broken("cygnus", "终焉母舰")
    run_once("2026-12-08")
    assert breaker.is_broken("cygnus", "终焉母舰")
    assert len(purchase_calls) == 2
    assert battle_calls == [("overlimit_max_cygnus", True), ("overlimit_max_cygnus", True)]

    # Single-digit OCR smudge on one date must NOT wipe the circuit breaker!
    smudge = overlimit_director.parse_overlimit_season_dates(["活动时间: 11月23日 - 12月03日"])
    assert breaker.sync_season(smudge, {"cygnus": 8}) is False
    assert breaker.is_broken("cygnus", "终焉母舰")
    # 1-char OCR typo in stage header ("终焉母船") still matches fuzzy >= 0.75
    assert breaker.is_broken("cygnus", "终焉母船")

    # Try 3 (next day after break): STRICTLY 0-diamond mode (no MAX purchase, allow_40_revive=False)
    wins3, battles3, purchases3, _, _ = run_once("2026-12-09")
    assert (wins3, battles3, purchases3) == (0, 1, 0)
    assert len(purchase_calls) == 2  # Still 2! Did NOT buy 200-dia MAX!
    assert battle_calls[-1] == ("overlimit_free_cygnus", False)

    # Try 4 (same day re-run): skipped immediately without entering battle
    wins4, battles4, purchases4, _, _ = run_once("2026-12-09")
    assert (wins4, battles4, purchases4) == (0, 0, 0)
    assert len(battle_calls) == 3

    # Genuine new season rollover (both start and end dates changed) resets breaker clean
    season_2 = overlimit_director.parse_overlimit_season_dates(["活动时间: 12月09日 - 12月23日"])
    assert breaker.sync_season(season_2, {"cygnus": 0}) is True
    assert not breaker.is_broken("cygnus", "终焉母舰")




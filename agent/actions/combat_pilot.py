from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Literal, Sequence

import numpy as np

from agent.core.combat_hud import battle_badge_visible_bgr, has_defeat_message
from agent.core.revive import REVIVE_PRICES, REVIVE_ROI, ReviveScreen, handle_revive
from agent.core.runtime_state import SESSION
from agent.core.stop import stop_requested
from agent.core.ui_guards import get_controller, screen_has_spend_risk
from agent.mcp_observer import ocr_boxes
from agent.recognitions.combat_hud_reco import (
    DEFAULT_BOSS_BAR_ROI,
    DEFAULT_HUD_SCORE_ROI,
    DEFAULT_PLAYER_HP_ROI,
    classify_screen_phase,
    detect_boss_bar_bgr,
    detect_player_hp_bar_present_bgr,
    estimate_player_hp_ratio_bgr,
)
from agent.recognitions.cruise_equation_reco import (
    EquationCardCandidate,
    choose_equation_card,
    estimate_card_quality_bgr,
)
from agent.recognitions.diamond_price_reco import ocr_region_texts

logger = logging.getLogger(__name__)

PilotCommandKind = Literal["none", "drop_start", "shield", "bomb", "move"]
BattleResultKind = Literal["victory", "defeat", "settled", "returned_lobby", "never_started", "timeout", "cancelled", "awaiting_confirmation"]
ReviveOutcomeKind = Literal["free_revive", "paid_revive", "declined", "none", "pending", "unconfirmed"]


@dataclass(frozen=True)
class PilotConfig:
    shield_enabled: bool = True
    shield_position: tuple[int, int] = (638, 1084)
    shield_retry_seconds: float = 10.0
    bomb_enabled: bool = True
    bomb_position: tuple[int, int] = (76, 1084)
    bomb_initial_delay_seconds: float = 5.0
    bomb_min_interval_seconds: float = 15.0
    max_bombs_per_life: int = 3
    reserve_bombs_for_boss: bool = True
    low_hp_bomb_threshold: float = 0.60
    move_enabled: bool = True
    move_start_drop: tuple[tuple[int, int], tuple[int, int]] = ((360, 880), (360, 1180))
    move_interval_seconds: float = 1.0
    move_waypoints: tuple[tuple[int, int], ...] = (
        (360, 980),
        (170, 980),
        (360, 980),
        (550, 980),
    )


@dataclass(frozen=True)
class PilotCommand:
    kind: PilotCommandKind
    start: tuple[int, int] | None = None
    end: tuple[int, int] | None = None
    reason: str = ""


@dataclass(frozen=True)
class BattleOutcome:
    started: bool
    result: BattleResultKind
    elapsed_seconds: float
    paid_revives_used: int = 0
    equations_picked: int = 0
    note: str = ""


@dataclass
class CombatDecisionEngine:
    """面向 MuMu 高频截帧的战斗决策状态机（纯逻辑，便于单元测试与策略演进）。

    优先级：
    1. 每次出击/复活后先下移战机至安全底部；
    2. 低血量紧急保命：优先爆弹；
    3. 护盾冷却就绪尝试开盾；
    4. 爆弹策略：首枚可在开局延迟后释放，余下保留给 BOSS 血条出现或己方血量 <= 60%；
    5. 其余时间按高响应周期执行平滑横移走位。
    """

    config: PilotConfig = field(default_factory=PilotConfig)
    life_start_ts: float = 0.0
    has_dropped: bool = False
    last_shield_ts: float = -999.0
    last_bomb_ts: float = -999.0
    bombs_used_this_life: int = 0
    last_move_ts: float = -999.0
    waypoint_index: int = 0

    def reset_life(self, now: float) -> None:
        self.life_start_ts = now
        self.has_dropped = False
        self.last_shield_ts = -999.0
        self.last_bomb_ts = -999.0
        self.bombs_used_this_life = 0
        self.last_move_ts = now
        self.waypoint_index = 0

    def next_command(
        self,
        now: float,
        *,
        boss_active: bool = False,
        hp_ratio: float = 1.0,
    ) -> PilotCommand:
        if self.life_start_ts == 0.0:
            self.life_start_ts = now

        if self.config.move_enabled and not self.has_dropped:
            self.has_dropped = True
            self.last_move_ts = now
            return PilotCommand(
                kind="drop_start",
                start=self.config.move_start_drop[0],
                end=self.config.move_start_drop[1],
                reason="开局/复活后下移战机到底部安全区",
            )

        low_hp = hp_ratio <= self.config.low_hp_bomb_threshold
        can_bomb = self._can_fire_bomb(now, boss_active=boss_active, low_hp=low_hp)

        if low_hp and can_bomb:
            return self._issue_bomb(now, reason=f"低血量紧急爆弹 (hp={hp_ratio:.0%})")

        if self.config.shield_enabled and (now - self.last_shield_ts) >= self.config.shield_retry_seconds:
            self.last_shield_ts = now
            return PilotCommand(
                kind="shield",
                start=self.config.shield_position,
                reason="护盾周期尝试触发",
            )

        if can_bomb:
            why = "BOSS 阶段释放爆弹" if boss_active else "开局清屏首枚爆弹"
            return self._issue_bomb(now, reason=why)

        if self.config.move_enabled and (now - self.last_move_ts) >= self.config.move_interval_seconds:
            waypoints = self.config.move_waypoints
            cur = waypoints[self.waypoint_index % len(waypoints)]
            nxt = waypoints[(self.waypoint_index + 1) % len(waypoints)]
            self.waypoint_index = (self.waypoint_index + 1) % len(waypoints)
            self.last_move_ts = now
            return PilotCommand(
                kind="move",
                start=cur,
                end=nxt,
                reason="周期横向躲避移动",
            )

        return PilotCommand(kind="none", reason="冷却等待中")

    def _can_fire_bomb(self, now: float, *, boss_active: bool, low_hp: bool) -> bool:
        if not self.config.bomb_enabled:
            return False
        if self.bombs_used_this_life >= self.config.max_bombs_per_life:
            return False
        if (now - self.life_start_ts) < self.config.bomb_initial_delay_seconds:
            return False
        if (now - self.last_bomb_ts) < self.config.bomb_min_interval_seconds:
            return False
        if self.config.reserve_bombs_for_boss and self.bombs_used_this_life >= 1:
            return boss_active or low_hp
        return True

    def _issue_bomb(self, now: float, *, reason: str) -> PilotCommand:
        self.last_bomb_ts = now
        self.bombs_used_this_life += 1
        return PilotCommand(
            kind="bomb",
            start=self.config.bomb_position,
            reason=reason,
        )


def dispatch_pilot_command(controller: Any, cmd: PilotCommand) -> None:
    if cmd.kind == "none":
        return
    if cmd.kind in {"shield", "bomb"} and cmd.start is not None:
        controller.post_click(cmd.start[0], cmd.start[1]).wait()
    elif cmd.kind in {"drop_start", "move"} and cmd.start is not None and cmd.end is not None:
        duration_ms = 260 if cmd.kind == "move" else 350
        controller.post_swipe(
            cmd.start[0],
            cmd.start[1],
            cmd.end[0],
            cmd.end[1],
            duration_ms,
        ).wait()


def try_pick_cruise_equation(
    context: Any,
    controller: Any,
    image: Any,
    *,
    strategy: str = "priority",
    build_preset: str = "hit_tank",
) -> bool:
    """若当前屏幕处于巡航「选择增益方程」三选一界面，则按流派权重选卡并确认。"""
    # 实测标题「选择增益方程」位于 [100, 215, 520, 115]（H2_after_cruise_victory_720x1280.png）
    header_texts, _ = ocr_region_texts(context, image, [100, 215, 520, 115])
    merged = "".join(header_texts)
    if not any(tok in merged for tok in ("选择增益方程", "增益方程", "选择方程", "选择协议", "选择模块")):
        return False

    card_rois = [[20, 420, 225, 440], [248, 420, 225, 440], [475, 420, 225, 440]]
    candidates: list[EquationCardCandidate] = []
    for idx, roi in enumerate(card_rois):
        x, y, w, h = roi
        texts, _ = ocr_region_texts(context, image, roi)
        crop = image[y : y + h, x : x + w] if isinstance(image, np.ndarray) else None
        quality = estimate_card_quality_bgr(crop) if crop is not None else "unknown"
        candidates.append(
            EquationCardCandidate(
                index=idx,
                roi=(x, y, w, h),
                text="".join(texts),
                quality=quality,
            )
        )
    if not any(c.text for c in candidates):
        return False

    choice = choose_equation_card(candidates, strategy=strategy, build_preset=build_preset)
    cx = choice.roi[0] + choice.roi[2] // 2
    cy = choice.roi[1] + choice.roi[3] // 2
    controller.post_click(cx, cy).wait()
    time.sleep(0.8)

    controller.post_screencap().wait()
    confirm = context.run_recognition(
        "Helper_OcrRegion",
        controller.cached_image,
        pipeline_override={
            "Helper_OcrRegion": {
                "recognition": "OCR",
                "expected": "^选\\s*择$|确认选择|^确\\s*定$|^确\\s*认$",
                "roi": [15, 790, 690, 380],
            }
        },
    )
    if confirm and getattr(confirm, "hit", False) and getattr(confirm, "box", None):
        bx, by, bw, bh = confirm.box
        controller.post_click(bx + bw // 2, by + bh // 2).wait()
        time.sleep(0.9)
    else:
        # 部分版本点选单卡需二次点击确认
        controller.post_screencap().wait()
        still_hdr, _ = ocr_region_texts(context, controller.cached_image, [100, 215, 520, 115])
        if any(tok in "".join(still_hdr) for tok in ("选择增益方程", "增益方程", "选择方程", "选择协议", "选择模块")):
            controller.post_click(cx, cy).wait()
            time.sleep(0.8)
    for wait_idx in range(4):
        controller.post_screencap().wait()
        after_hdr, _ = ocr_region_texts(context, controller.cached_image, [100, 215, 520, 115])
        if not any(tok in "".join(after_hdr) for tok in ("选择增益方程", "增益方程", "选择方程", "选择协议", "选择模块")):
            logger.info("巡航方程已选择卡位 %d（%s）", choice.index, choice.reason)
            return True
        if wait_idx == 1:
            controller.post_click(cx, cy).wait()
        time.sleep(0.55)
    logger.warning("巡航方程点击卡位 %d 后界面仍停留在选择增益方程", choice.index)
    return False


def handle_revive_popup_with_context(
    context: Any,
    ctrl: Any,
    image: Any,
    *,
    mode: str,
    allow_free_revive: bool = True,
    allow_40_revive: bool = False,
    paid_revives_used: int = 0,
    allowed_revive_costs: Sequence[int] = REVIVE_PRICES,
    stopped: Any = None,
) -> ReviveOutcomeKind:
    stop_fn = stopped if stopped is not None else stop_requested

    def read(frame: Any, *, wide: bool = False) -> ReviveScreen:
        roi = [60, 180, 600, 960] if wide else REVIVE_ROI
        recognition = context.run_recognition(
            "Helper_OcrRegion", frame,
            pipeline_override={"Helper_OcrRegion": {"recognition": "OCR", "roi": roi}},
        )
        x, y, width, height = DEFAULT_PLAYER_HP_ROI
        hud = battle_badge_visible_bgr(frame) and detect_player_hp_bar_present_bgr(
            frame[y:y + height, x:x + width]
        )
        return ReviveScreen(ocr_boxes(recognition), hud)

    def capture() -> ReviveScreen:
        ctrl.post_screencap().wait()
        return read(ctrl.cached_image, wide=True)

    result = handle_revive(
        SESSION, read(image, wide=False), capture, lambda point: bool(ctrl.post_click(*point).wait().succeeded),
        action_kind=f"{mode}_revive", stopped=stop_fn,
        allow_free=allow_free_revive, allow_paid=allow_40_revive,
        allowed_prices=allowed_revive_costs, paid_revives_used=paid_revives_used,
    )
    if result.kind != "none":
        SESSION.add_note(f"战斗复活 ({mode}) {result.kind} {result.price or ''} {result.reason}".strip())
    return result.kind


def _detect_and_handle_settlement(
    context: Any,
    controller: Any,
    image: Any,
    *,
    combat_started: bool,
    player_hp_bar_visible: bool = False,
    stopped: Any = None,
) -> BattleResultKind | None:
    stop_fn = stopped if stopped is not None else stop_requested
    # 未确认进入战斗前，禁止用宽松词条（「成功/通关」等）误把超限关卡页的「挑战成功」徽章当结算！
    if not combat_started or stop_fn():
        return None
    # 战斗血条仍然清晰可见时，严禁把满屏弹幕/特效噪点误识成「失败/胜利/继续」提前中断活着的战斗！
    if player_hp_bar_visible:
        return None

    banner_texts, _ = ocr_region_texts(context, image, [80, 180, 560, 490])
    banner = "".join(banner_texts)
    # 严禁在复活窗或付费/扣钻弹窗上误触发结算确认按钮
    if any(k in banner for k in ("复活机会", "免费复活", "本关特性")) or screen_has_spend_risk(banner_texts, image=image):
        return None

    result_kind: BattleResultKind | None = None
    is_void_coop_settle = any(k in banner for k in ("挑战获得奖励", "伤害统计"))
    if has_defeat_message(banner):
        result_kind = "defeat"
    elif is_void_coop_settle or any(k in banner for k in ("战斗胜利", "挑战成功", "挑战完成", "作恶成功", "VICTORY")):
        result_kind = "victory"
    elif any(k in banner for k in ("本次得分", "战斗结算", "竞赛结果", "挑战用时", "挑战结束", "恭喜获得", "获得奖励")):
        result_kind = "settled"

    btn_detail = None
    if is_void_coop_settle:
        # 虚空讨伐 3 人组队结算页：优先点右侧「返回队伍」留在原队连打下一把
        btn_detail = context.run_recognition(
            "Helper_OcrRegion",
            image,
            pipeline_override={
                "Helper_OcrRegion": {
                    "recognition": "OCR",
                    "expected": "返\\s*回\\s*队\\s*伍",
                    "roi": [380, 1040, 320, 180],
                }
            },
        )

    # 战斗已经开始且顶部血条消失后，检查底部结算按钮；未命明确结算标题时仅放行专有结算按钮，严禁盲点裸「确认/确定/领取」
    if not (btn_detail and getattr(btn_detail, "hit", False) and getattr(btn_detail, "box", None)):
        expected_btn = (
            "^继\\s*续$|^确\\s*定$|^确\\s*认$|确定结算|领取奖励|^领\\s*取$|返回队伍|退出队伍|返回大厅|返回竞技场|点击屏幕继续|点击继续|点击任意|点击空白"
            if result_kind is not None
            else "确定结算|返回队伍|退出队伍|返回大厅|返回竞技场|点击屏幕继续|点击继续"
        )
        btn_detail = context.run_recognition(
            "Helper_OcrRegion",
            image,
            pipeline_override={
                "Helper_OcrRegion": {
                    "recognition": "OCR",
                    "expected": expected_btn,
                    "roi": [80, 660, 580, 560],
                }
            },
        )
    if not (btn_detail and getattr(btn_detail, "hit", False) and getattr(btn_detail, "box", None)):
        return None
    lower_items = [str(getattr(item, "text", "") or "") for item in (getattr(btn_detail, "all_results", None) or ())]
    lower_text = "".join(lower_items)
    if any(k in lower_text for k in ("复活机会", "免费复活")) or screen_has_spend_risk(lower_items, image=image):
        return None
    if has_defeat_message(lower_text):
        result_kind = "defeat"
    x, y, w, h = btn_detail.box
    controller.post_click(x + w // 2, y + h // 2).wait()
    for _ in range(4):
        if stop_fn():
            return "cancelled"
        time.sleep(.45)
        controller.post_screencap().wait()
        frame = controller.cached_image
        after, _ = ocr_region_texts(context, frame, [80, 180, 560, 490])
        after_merged = "".join(after)
        if any(k in after_merged for k in ("选择增益方程", "增益方程", "选择方程")):
            return "victory"
        buttons, _ = ocr_region_texts(context, frame, [max(0, x-12), max(0, y-10), w+24, h+20])
        still_button = any(
            re.fullmatch(
                r"继续|确定|确认|确定结算|领取奖励|领取|返回队伍|退出队伍|返回大厅|返回竞技场|点击屏幕继续|点击继续|点击任意.*|点击空白.*",
                t.replace(" ", ""),
            )
            for t in buttons
        )
        still_banner = any(
            k in after_merged
            for k in ("本次得分", "战斗结算", "竞赛结果", "伤害统计", "战斗胜利", "挑战失败", "作恶成功", "挑战获得奖励")
        )
        if not still_button and not still_banner:
            return result_kind or "settled"
    SESSION.add_note("战后按钮已点击，仍待确认离开结算页")

    return None


def run_single_battle(
    context: Any,
    *,
    mode: str,
    controller: Any = None,
    battle_timeout_seconds: float = 360.0,
    wait_combat_start_seconds: float = 25.0,
    poll_hz: float = 5.0,
    cfg: PilotConfig | None = None,
    allow_free_revive: bool | None = None,
    allow_40_revive: bool = False,
    allowed_revive_costs: Sequence[int] = REVIVE_PRICES,
    handle_cruise_equations: bool = False,
    equation_strategy: str = "priority",
    equation_preset: str = "hit_tank",
    custom_equation_handler: Any = None,
    use_yolo: bool | None = None,
    yolo_model_path: str | None = None,
    yolo_target_fps: float = 30.0,
    dodge_config: Any = None,
) -> BattleOutcome:
    """运行单场受 HUD 护栏保护的战斗循环。

    核心防呆机制：
    - 必须先确认真实进入战斗 HUD（得分/血条/BOSS条等）才允许触发开盾、爆弹与走位；
    - 若在 `wait_combat_start_seconds` 内始终停留在菜单/大厅，立即安全中止并返回 `never_started`，
      彻底杜绝在大厅界面空点活动币或菜单按钮的问题；
    - 当 `use_yolo=True`（或未显式关闭且 `models/leiting_yolo11n.pt` 存在）时，自动启用
      30~60 FPS 定制 YOLO 弹幕识别 + 持续按住多点拖拽避弹引擎；
    - 复用调用方传入的 `controller` 句柄，避免 AgentServer 重复 `context.tasker.controller` 触发句柄失效。
    """
    from pathlib import Path
    from agent.combat.yolo_detector import DEFAULT_MODEL_PATH

    resolved_model = Path(yolo_model_path) if yolo_model_path else DEFAULT_MODEL_PATH
    if use_yolo is not None:
        should_use_yolo = bool(use_yolo)
    elif SESSION.config.combat_mode == "classic_sweep":
        should_use_yolo = False
    else:
        should_use_yolo = resolved_model.exists()
    free_revive_eff = bool(SESSION.config.vip_no_ads) if allow_free_revive is None else bool(allow_free_revive)
    if should_use_yolo:
        from dataclasses import replace
        from agent.combat.dodge_planner import DodgeConfig
        from agent.combat.yolo_pilot import run_yolo_battle

        eff_dodge_cfg = dodge_config if dodge_config is not None else DodgeConfig()
        if cfg is not None:
            eff_dodge_cfg = replace(
                eff_dodge_cfg,
                shield_enabled=bool(cfg.shield_enabled),
                bomb_enabled=bool(cfg.bomb_enabled),
                max_bombs_per_life=0 if not cfg.bomb_enabled else int(cfg.max_bombs_per_life),
                shield_cooldown_s=float(cfg.shield_retry_seconds),
                bomb_cooldown_s=float(cfg.bomb_min_interval_seconds),
                low_hp_bomb_threshold=float(cfg.low_hp_bomb_threshold),
            )

        tel = run_yolo_battle(
            context,
            mode=mode,
            controller=controller,
            model_path=resolved_model,
            battle_timeout_seconds=battle_timeout_seconds,
            wait_combat_start_seconds=wait_combat_start_seconds,
            target_fps=yolo_target_fps,
            allow_free_revive=free_revive_eff,
            allow_40_revive=allow_40_revive,
            allowed_revive_costs=allowed_revive_costs,
            handle_cruise_equations=handle_cruise_equations,
            equation_strategy=equation_strategy,
            equation_preset=equation_preset,
            custom_equation_handler=custom_equation_handler,
            dodge_config=eff_dodge_cfg,
        )
        res_map: dict[str, BattleResultKind] = {
            "victory": "victory",
            "defeat": "defeat",
            "settled": "settled",
            "returned_lobby": "returned_lobby",
            "never_started": "never_started",
            "timeout": "timeout",
            "cancelled": "cancelled",
            "awaiting_confirmation": "awaiting_confirmation",
        }
        return BattleOutcome(
            started=bool(tel.started) or tel.result in ("victory", "defeat", "settled", "returned_lobby"),
            result=res_map.get(tel.result, "awaiting_confirmation"),
            elapsed_seconds=tel.elapsed_seconds,
            paid_revives_used=tel.paid_revives_used,
            equations_picked=tel.equations_picked,
            note=tel.note or f"yolo({tel.backend}, {tel.avg_fps}fps, bullets={tel.bullets_detected_total})",
        )
    pilot_cfg = cfg or PilotConfig()
    engine = CombatDecisionEngine(config=pilot_cfg)
    ctrl = get_controller(context, controller)

    start_ts = time.monotonic()
    combat_started = False
    paid_revives_used = SESSION.paid_revives_used
    equations_picked = 0
    non_combat_streak = 0
    lobby_confirm_streak = 0
    interval = 1.0 / max(1.0, min(15.0, poll_hz))

    while (time.monotonic() - start_ts) < battle_timeout_seconds:
        if stop_requested():
            return BattleOutcome(
                started=combat_started,
                result="cancelled",
                elapsed_seconds=time.monotonic() - start_ts,
                paid_revives_used=paid_revives_used,
                equations_picked=equations_picked,
            )
        loop_ts = time.monotonic()
        ctrl.post_screencap().wait()
        image = ctrl.cached_image

        # 0) 先做轻量级像素血条检测（<1ms），用于彻底防止满屏弹幕误触发结算退出
        hp_bar_visible = False
        boss_active = False
        hp_ratio = 1.0
        if isinstance(image, np.ndarray) and image.shape[0] >= 200 and image.shape[1] >= 640:
            hx, hy, hw, hh = DEFAULT_PLAYER_HP_ROI
            hp_crop = image[hy : hy + hh, hx : hx + hw]
            hp_bar_visible = battle_badge_visible_bgr(image) and detect_player_hp_bar_present_bgr(hp_crop)
            hp_ratio = estimate_player_hp_ratio_bgr(hp_crop) if hp_bar_visible else 1.0
            bx, by, bw, bh = DEFAULT_BOSS_BAR_ROI
            boss_active = detect_boss_bar_bgr(image[by : by + bh, bx : bx + bw])

        # 1) 巡航 / 全员恶人：随时捕获战斗中/战后方程三选一
        if custom_equation_handler is not None and custom_equation_handler(context, ctrl, image, None):
            equations_picked += 1
            non_combat_streak = 0
            continue

        if handle_cruise_equations and try_pick_cruise_equation(
            context,
            ctrl,
            image,
            strategy=equation_strategy,
            build_preset=equation_preset,
        ):
            equations_picked += 1
            non_combat_streak = 0
            continue

        # 2) 检查结算页（胜利 / 失败 / 继续 / 确定；顶部玩家血条仍清晰可见时不触发）
        settle_res = _detect_and_handle_settlement(
            context,
            ctrl,
            image,
            combat_started=combat_started,
            player_hp_bar_visible=hp_bar_visible,
        )
        if settle_res is not None:
            SESSION.finish_battle()
            elapsed = time.monotonic() - start_ts
            SESSION.add_note(f"战斗辅助 ({mode}) 结束：{settle_res}（耗时 {elapsed:.1f}s）")
            return BattleOutcome(
                started=True,
                result=settle_res,
                elapsed_seconds=elapsed,
                paid_revives_used=paid_revives_used,
                equations_picked=equations_picked,
            )

        # 3) 复活弹窗优先免费，付费受价格与次数护栏保护。
        if combat_started:
            revive_res = handle_revive_popup_with_context(
                context,
                ctrl,
                image,
                mode=mode,
                allow_free_revive=free_revive_eff,
                allow_40_revive=allow_40_revive,
                paid_revives_used=paid_revives_used,
                allowed_revive_costs=allowed_revive_costs,
            )
            if revive_res in ("pending", "unconfirmed"):
                return BattleOutcome(True, "awaiting_confirmation", time.monotonic() - start_ts,
                                     paid_revives_used=SESSION.paid_revives_used, note="复活扣钻待核实")
            if revive_res != "none":
                if revive_res == "paid_revive":
                    paid_revives_used = SESSION.paid_revives_used
                if revive_res in ("free_revive", "paid_revive"):
                    engine.reset_life(time.monotonic())
                continue

        # 4) 严格区分 战斗HUD / 匹配加载 / 菜单大厅
        top_texts, _ = ocr_region_texts(context, image, DEFAULT_HUD_SCORE_ROI)
        body_texts: list[str] = []
        if not combat_started or non_combat_streak >= 3:
            # 未确认开战或疑似脱离战斗时，额外扫一眼中下部菜单/匹配提示文本
            mid_texts, _ = ocr_region_texts(context, image, [60, 560, 600, 640])
            body_texts = mid_texts

        phase = classify_screen_phase(
            top_texts,
            body_texts,
            player_hp_bar_visible=hp_bar_visible,
        )

        if phase == "lobby":
            lobby_confirm_streak += 1
            if combat_started and lobby_confirm_streak >= 2:
                SESSION.finish_battle()
                elapsed = time.monotonic() - start_ts
                SESSION.add_note(f"战斗辅助 ({mode}) 检测到已返回大厅，正常结束（{elapsed:.1f}s）")
                return BattleOutcome(
                    started=True,
                    result="returned_lobby",
                    elapsed_seconds=elapsed,
                    paid_revives_used=paid_revives_used,
                    equations_picked=equations_picked,
                )
            if not combat_started and (loop_ts - start_ts) >= wait_combat_start_seconds:
                elapsed = time.monotonic() - start_ts
                SESSION.add_note(
                    f"战斗辅助 ({mode}) 等待 {wait_combat_start_seconds:.0f}s 仍停留在大厅/菜单，已安全中止"
                )
                return BattleOutcome(
                    started=False,
                    result="never_started",
                    elapsed_seconds=elapsed,
                    note="停留在菜单界面，未触发战斗",
                )
            time.sleep(0.7)
            continue

        lobby_confirm_streak = 0

        if phase == "loading":
            # 匹配中 / 加载中，耐心等待且不下发任何点击
            if not combat_started and (loop_ts - start_ts) >= max(wait_combat_start_seconds, 50.0):
                return BattleOutcome(
                    started=False,
                    result="never_started",
                    elapsed_seconds=time.monotonic() - start_ts,
                    note="匹配或加载超时",
                )
            time.sleep(0.8)
            continue

        if phase == "combat":
            if not combat_started:
                combat_started = True
                engine.reset_life(loop_ts)
                logger.info("战斗辅助 (%s) 已确认战斗 HUD，启动视觉走位与技能调度", mode)
            non_combat_streak = 0
            cmd = engine.next_command(loop_ts, boss_active=boss_active, hp_ratio=hp_ratio)
            dispatch_pilot_command(ctrl, cmd)
        else:
            # unknown：可能是进场动画、爆炸白屏或无文字结算页
            if not combat_started:
                if (loop_ts - start_ts) >= wait_combat_start_seconds:
                    elapsed = time.monotonic() - start_ts
                    SESSION.add_note(f"战斗辅助 ({mode}) 未识别到战斗 HUD，已安全中止")
                    return BattleOutcome(
                        started=False,
                        result="never_started",
                        elapsed_seconds=elapsed,
                        note="未识别到战斗 HUD",
                    )
                time.sleep(0.5)
                continue

            non_combat_streak += 1
            if non_combat_streak <= 4:
                # 极短暂特效遮挡，继续平滑走位
                cmd = engine.next_command(loop_ts, boss_active=boss_active, hp_ratio=hp_ratio)
                dispatch_pilot_command(ctrl, cmd)
            elif non_combat_streak % 8 == 0:
                # 长时间脱离战斗画面但无按钮文字 -> 确认无扣钻风险后轻点底部空白推进结算动画
                chk_body, _ = ocr_region_texts(context, image, [50, 280, 620, 480])
                if not screen_has_spend_risk(chk_body, image=image):
                    ctrl.post_click(360, 1120).wait()
                    time.sleep(0.7)

        elapsed_step = time.monotonic() - loop_ts
        if elapsed_step < interval:
            time.sleep(interval - elapsed_step)

    elapsed = time.monotonic() - start_ts
    if combat_started:
        _graceful_exit_on_timeout(context, ctrl)
        if not any(r.status == "pending" for r in SESSION.spend_records):
            SESSION.finish_battle()
    SESSION.add_note(f"战斗辅助 ({mode}) 达到超时上限 {battle_timeout_seconds:.0f}s，已安全退出战斗")
    return BattleOutcome(
        started=combat_started,
        result="timeout",
        elapsed_seconds=elapsed,
        paid_revives_used=paid_revives_used,
        equations_picked=equations_picked,
    )


def _graceful_exit_on_timeout(context: Any, ctrl: Any) -> None:
    """战斗超时仍在局内时，先关闭复活弹窗或点左上角暂停 || -> 退出战斗 -> 等待结算与加载完成，防止卡住后续任务。"""
    try:
        exited_triggered = False
        for attempt in range(14):
            if stop_requested():
                return
            ctrl.post_screencap().wait()
            img = ctrl.cached_image

            # 若已回到带「返回/首页/无尽排行/超限模式」的大厅界面，立即结束等待（绝不在大厅误点左上角头像）
            lobby_check = context.run_recognition(
                "Helper_OcrRegion",
                img,
                pipeline_override={
                    "Helper_OcrRegion": {
                        "recognition": "OCR",
                        "expected": "^首页$|^返回$|无尽排行|闯关模式",
                        "roi": [0, 70, 720, 1210],
                    }
                },
            )
            if lobby_check and getattr(lobby_check, "hit", False):
                return

            # 若正好停在复活弹窗，直接点蓝 X (614, 558) 进结算
            revive_hit = context.run_recognition(
                "Helper_OcrRegion",
                img,
                pipeline_override={
                    "Helper_OcrRegion": {
                        "recognition": "OCR",
                        "expected": "复活",
                        "roi": [140, 480, 440, 380],
                    }
                },
            )
            if revive_hit and getattr(revive_hit, "hit", False):
                close_x = context.run_recognition(
                    "Popup_CloseX",
                    img,
                    pipeline_override={"Popup_CloseX": {"roi": [520, 460, 185, 190]}},
                )
                if close_x and getattr(close_x, "hit", False) and getattr(close_x, "box", None):
                    cx, cy, cw, ch = close_x.box
                    ctrl.post_click(cx + cw // 2, cy + ch // 2).wait()
                else:
                    ctrl.post_click(614, 558).wait()
                exited_triggered = True
                time.sleep(1.4)
                continue

            # 若已在结算页则点按钮离开
            settle = _detect_and_handle_settlement(context, ctrl, img, combat_started=True, player_hp_bar_visible=False)
            if settle == "cancelled":
                return
            if settle is not None:
                exited_triggered = True
                time.sleep(1.4)
                continue

            # 检查是否已在暂停菜单里（实测左侧蓝按钮为「立即结算」[20,565,200,70]，p1_pause_menu.png）
            exit_hit = context.run_recognition(
                "Helper_OcrRegion",
                img,
                pipeline_override={
                    "Helper_OcrRegion": {
                        "recognition": "OCR",
                        "expected": "立即结算|退出战斗|退出关卡|退出|放弃|结束战斗|返回主界面",
                        "roi": [0, 360, 720, 560],
                    }
                },
            )
            if exit_hit and getattr(exit_hit, "hit", False) and getattr(exit_hit, "box", None):
                ex, ey, ew, eh = exit_hit.box
                ctrl.post_click(ex + ew // 2, ey + eh // 2).wait()
                exited_triggered = True
                time.sleep(1.1)
                ctrl.post_screencap().wait()
                conf = context.run_recognition(
                    "Helper_OcrRegion",
                    ctrl.cached_image,
                    pipeline_override={
                        "Helper_OcrRegion": {
                            "recognition": "OCR",
                            "expected": "^确\\s*定$|^确\\s*认$|继续退出",
                            "roi": [100, 560, 520, 400],
                        }
                    },
                )
                if conf and getattr(conf, "hit", False) and getattr(conf, "box", None):
                    kx, ky, kw, kh = conf.box
                    ctrl.post_click(kx + kw // 2, ky + kh // 2).wait()
                    time.sleep(1.5)
                continue

            # 首次尝试点击左上角暂停按钮 ||（实测位于 (48, 34)）
            if attempt == 0:
                ctrl.post_click(48, 34).wait()
                time.sleep(1.1)
            elif exited_triggered:
                # 正在播放退出结算/加载动画，耐心等待
                time.sleep(1.2)
            else:
                break
    except Exception as exc:  # pragma: no cover
        logger.warning("战斗超时安全退出异常：%s", exc)


try:
    from maa.agent.agent_server import AgentServer
    from maa.context import Context
    from maa.custom_action import CustomAction

    @AgentServer.custom_action("LtCombatPilotAction")
    class LtCombatPilotAction(CustomAction):
        """高频视觉战斗辅助：支持无尽模式、超限模式与深空巡航（含 HUD 确认护栏）。"""

        def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
            param = json.loads(argv.custom_action_param or "{}") or {}
            mode = str(param.get("mode", "deep_space_cruise"))
            timeout_s = float(param.get("battle_timeout_seconds", 600.0))
            wait_start_s = float(param.get("wait_combat_start_seconds", 25.0))
            poll_hz = max(1.0, min(15.0, float(param.get("poll_hz", 5.0))))
            allow_40_revive = bool(param.get("allow_40_diamond_revive", False))
            allowed_revive_costs: Sequence[int] = [
                int(c) for c in param.get("allowed_revive_costs", REVIVE_PRICES)
            ]
            use_yolo_raw = param.get("use_yolo", None)
            use_yolo = None if use_yolo_raw is None else bool(use_yolo_raw)
            yolo_model_path = param.get("yolo_model_path")
            yolo_target_fps = float(param.get("yolo_target_fps", 30.0))

            cfg = PilotConfig(
                shield_retry_seconds=float(param.get("shield_retry_seconds", 10.0)),
                max_bombs_per_life=int(param.get("max_bombs_per_life", 3)),
                bomb_min_interval_seconds=float(param.get("bomb_min_interval_seconds", 15.0)),
                reserve_bombs_for_boss=bool(param.get("reserve_bombs_for_boss", True)),
            )
            run_single_battle(
                context,
                mode=mode,
                battle_timeout_seconds=timeout_s,
                wait_combat_start_seconds=wait_start_s,
                poll_hz=poll_hz,
                cfg=cfg,
                allow_40_revive=allow_40_revive,
                allowed_revive_costs=allowed_revive_costs,
                handle_cruise_equations=(mode == "deep_space_cruise"),
                use_yolo=use_yolo,
                yolo_model_path=yolo_model_path,
                yolo_target_fps=yolo_target_fps,
            )
            return True

except ImportError:  # pragma: no cover
    LtCombatPilotAction = None  # type: ignore[assignment]

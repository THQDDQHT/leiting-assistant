from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Literal, Sequence

import numpy as np

from agent.actions.guarded_purchase import execute_guarded_purchase
from agent.core.runtime_state import SESSION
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
BattleResultKind = Literal["victory", "defeat", "settled", "returned_lobby", "never_started", "timeout"]
ReviveOutcomeKind = Literal["free_revive", "paid_revive", "declined", "none"]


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
                "roi": [40, 820, 640, 320],
            }
        },
    )
    if confirm and getattr(confirm, "hit", False) and getattr(confirm, "box", None):
        bx, by, bw, bh = confirm.box
        controller.post_click(bx + bw // 2, by + bh // 2).wait()
        time.sleep(0.9)
    logger.info("巡航方程已选择卡位 %d（%s）", choice.index, choice.reason)
    return True


def handle_revive_popup_with_context(
    context: Any,
    ctrl: Any,
    image: Any,
    *,
    mode: str,
    allow_free_revive: bool = True,
    allow_40_revive: bool = False,
    paid_revives_used: int = 0,
    allowed_revive_costs: Sequence[int] = (40,),
) -> ReviveOutcomeKind:
    """统一处理战斗坠机复活弹窗：优先 VIP/免费复活 -> 可选双帧护栏 40 钻复活 -> 蓝 X 放弃。"""
    import re
    from agent.actions.sweep_planner import _collect_ocr_boxes

    revive_hit = context.run_recognition(
        "Helper_OcrRegion",
        image,
        pipeline_override={
            "Helper_OcrRegion": {
                "recognition": "OCR",
                "expected": "复活",
                "roi": [120, 440, 480, 440],
            }
        },
    )
    if not (revive_hit and getattr(revive_hit, "hit", False)):
        return "none"

    if allow_free_revive:
        free_btns = _collect_ocr_boxes(
            context,
            image,
            "免费复活|免广告|观看广告|看广告|^免费$",
            [100, 540, 520, 340],
        )
        for bx, by, bw, bh, btxt in free_btns:
            if re.search(r"\d", btxt) or any(k in btxt for k in ("钻石", "购买", "充值")):
                continue
            ctrl.post_click(bx + bw // 2, by + bh // 2).wait()
            time.sleep(1.5)
            SESSION.add_note(f"战斗触发 VIP/免费复活 ({mode})：{btxt}")
            logger.info("战斗触发 VIP/免费复活 (%s)：%s", mode, btxt)
            return "free_revive"

    if allow_40_revive and paid_revives_used < 1:
        ok, _, reason = execute_guarded_purchase(
            context,
            action_kind=f"{mode}_revive",
            allowed_costs=allowed_revive_costs,
            required_keywords=["复活"],
            context_roi=[120, 440, 480, 440],
            price_roi=[210, 585, 300, 145],
            buy_target=[360, 658],
            controller=ctrl,
        )
        if ok:
            return "paid_revive"
        SESSION.add_note(f"战斗复活护栏拦截：{reason}")

    close_btn = context.run_recognition(
        "Helper_OcrRegion",
        image,
        pipeline_override={
            "Helper_OcrRegion": {
                "recognition": "OCR",
                "expected": "放弃|取消|不复活",
                "roi": [80, 660, 560, 320],
            }
        },
    )
    if close_btn and getattr(close_btn, "hit", False) and getattr(close_btn, "box", None):
        cx, cy, cw, ch = close_btn.box
        ctrl.post_click(cx + cw // 2, cy + ch // 2).wait()
    else:
        close_x = context.run_recognition(
            "Popup_CloseX",
            image,
            pipeline_override={"Popup_CloseX": {"roi": [520, 460, 185, 190]}},
        )
        if close_x and getattr(close_x, "hit", False) and getattr(close_x, "box", None):
            cx, cy, cw, ch = close_x.box
            ctrl.post_click(cx + cw // 2, cy + ch // 2).wait()
        else:
            ctrl.post_click(614, 558).wait()
    time.sleep(1.0)
    return "declined"


def _detect_and_handle_settlement(
    context: Any,
    controller: Any,
    image: Any,
    *,
    combat_started: bool,
    player_hp_bar_visible: bool = False,
) -> BattleResultKind | None:
    # 未确认进入战斗前，禁止用宽松词条（「成功/通关」等）误把超限关卡页的「挑战成功」徽章当结算！
    if not combat_started:
        return None
    # 战斗血条仍然清晰可见时，严禁把满屏弹幕/特效噪点误识成「失败/胜利/继续」提前中断活着的战斗！
    if player_hp_bar_visible:
        return None

    banner_texts, _ = ocr_region_texts(context, image, [80, 180, 560, 460])
    banner = "".join(banner_texts)
    result_kind: BattleResultKind | None = None
    if any(k in banner for k in ("战斗胜利", "挑战成功", "VICTORY")):
        result_kind = "victory"
    elif any(k in banner for k in ("战斗失败", "挑战失败", "DEFEAT", "挑战结束")):
        result_kind = "defeat"
    elif any(k in banner for k in ("本次得分", "战斗结算", "竞赛结果", "挑战用时")):
        result_kind = "settled"

    # 战斗已经开始且顶部血条消失后，检查底部结算按钮（注意排除大厅右下角 x>520 的「返回」按钮）
    btn_detail = context.run_recognition(
        "Helper_OcrRegion",
        image,
        pipeline_override={
            "Helper_OcrRegion": {
                "recognition": "OCR",
                "expected": "^继\\s*续$|^确\\s*定$|^确\\s*认$|领取奖励|^领\\s*取$|返回大厅|点击屏幕继续|点击继续",
                "roi": [100, 660, 560, 560],
            }
        },
    )
    if result_kind is not None:
        if btn_detail and getattr(btn_detail, "hit", False) and getattr(btn_detail, "box", None):
            x, y, w, h = btn_detail.box
            controller.post_click(x + w // 2, y + h // 2).wait()
        else:
            controller.post_click(360, 1120).wait()
        time.sleep(1.0)
        return result_kind

    if combat_started and btn_detail and getattr(btn_detail, "hit", False) and getattr(btn_detail, "box", None):
        x, y, w, h = btn_detail.box
        controller.post_click(x + w // 2, y + h // 2).wait()
        time.sleep(1.0)
        return "settled"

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
    allowed_revive_costs: Sequence[int] = (40,),
    handle_cruise_equations: bool = False,
    equation_strategy: str = "priority",
    equation_preset: str = "hit_tank",
    use_yolo: bool | None = None,
    yolo_model_path: str | None = None,
    yolo_target_fps: float = 30.0,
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
        from agent.combat.yolo_pilot import run_yolo_battle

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
        )
        res_map: dict[str, BattleResultKind] = {
            "victory": "victory",
            "defeat": "defeat",
            "settled": "settled",
            "returned_lobby": "returned_lobby",
            "never_started": "never_started",
            "timeout": "timeout",
            "cancelled": "timeout",
        }
        return BattleOutcome(
            started=tel.result != "never_started",
            result=res_map.get(tel.result, "settled"),
            elapsed_seconds=tel.elapsed_seconds,
            paid_revives_used=tel.paid_revives_used,
            equations_picked=tel.equations_picked,
            note=tel.note or f"yolo({tel.backend}, {tel.avg_fps}fps, bullets={tel.bullets_detected_total})",
        )
    pilot_cfg = cfg or PilotConfig()
    engine = CombatDecisionEngine(config=pilot_cfg)
    ctrl = controller if controller is not None else context.tasker.controller

    start_ts = time.monotonic()
    combat_started = False
    paid_revives_used = 0
    equations_picked = 0
    non_combat_streak = 0
    lobby_confirm_streak = 0
    interval = 1.0 / max(1.0, min(15.0, poll_hz))

    while (time.monotonic() - start_ts) < battle_timeout_seconds:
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
            hp_bar_visible = detect_player_hp_bar_present_bgr(hp_crop)
            hp_ratio = estimate_player_hp_ratio_bgr(hp_crop)
            bx, by, bw, bh = DEFAULT_BOSS_BAR_ROI
            boss_active = detect_boss_bar_bgr(image[by : by + bh, bx : bx + bw])

        # 1) 巡航模式：随时捕获战斗中/战后方程三选一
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
            elapsed = time.monotonic() - start_ts
            SESSION.add_note(f"战斗辅助 ({mode}) 结束：{settle_res}（耗时 {elapsed:.1f}s）")
            return BattleOutcome(
                started=True,
                result=settle_res,
                elapsed_seconds=elapsed,
                paid_revives_used=paid_revives_used,
                equations_picked=equations_picked,
            )

        # 3) 检查坠机复活弹窗（优先 VIP 免广告/免费复活 -> 可选 40 钻复活 -> 蓝 X 放弃）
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
            if revive_res != "none":
                if revive_res == "paid_revive":
                    paid_revives_used += 1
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
                # 长时间脱离战斗画面但无按钮文字 -> 轻点底部空白推进结算动画
                ctrl.post_click(360, 1120).wait()
                time.sleep(0.7)

        elapsed_step = time.monotonic() - loop_ts
        if elapsed_step < interval:
            time.sleep(interval - elapsed_step)

    elapsed = time.monotonic() - start_ts
    if combat_started:
        _graceful_exit_on_timeout(context, ctrl)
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
            ctrl.post_screencap().wait()
            img = ctrl.cached_image

            # 若已回到带「返回/首页/无尽排行/超限模式」的大厅界面，立即结束等待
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
            if exited_triggered and lobby_check and getattr(lobby_check, "hit", False):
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
            if _detect_and_handle_settlement(context, ctrl, img, combat_started=True, player_hp_bar_visible=False) is not None:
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
                int(c) for c in param.get("allowed_revive_costs", [40])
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

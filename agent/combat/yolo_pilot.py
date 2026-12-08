from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Sequence

import numpy as np

from agent.combat.dodge_planner import BulletVelocityTracker, DodgeConfig, SafetyGridDodgePlanner
from agent.combat.mumu_fast_io import FingerDragController
from agent.combat.types import CombatFrameState, CombatTelemetry, Detection
from agent.combat.yolo_detector import (
    DEFAULT_MODEL_PATH,
    PROJECT_ROOT,
    YoloCombatDetector,
    get_shared_yolo_detector,
)
from agent.core.combat_hud import battle_badge_visible_bgr, read_combat_hud_metrics_bgr
from agent.core.revive import REVIVE_PRICES
from agent.core.runtime_state import SESSION
from agent.core.stop import stop_requested
from agent.core.ui_guards import get_controller, screen_has_spend_risk
from agent.recognitions.combat_hud_reco import (
    DEFAULT_HUD_SCORE_ROI,
    classify_screen_phase,
)
from agent.recognitions.diamond_price_reco import ocr_region_texts

TELEMETRY_FILE = PROJECT_ROOT / "runtime" / "combat_telemetry.json"


def _write_telemetry_snapshot(tel: CombatTelemetry) -> None:
    tmp = TELEMETRY_FILE.with_name(f"{TELEMETRY_FILE.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        TELEMETRY_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(tel.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(TELEMETRY_FILE)
    except Exception:
        pass
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass

logger = logging.getLogger(__name__)


def run_yolo_battle(
    context: Any,
    *,
    mode: str,
    controller: Any = None,
    model_path: str | Path | None = None,
    battle_timeout_seconds: float = 360.0,
    wait_combat_start_seconds: float = 25.0,
    target_fps: float = 30.0,
    allow_free_revive: bool | None = None,
    allow_40_revive: bool = False,
    allowed_revive_costs: Sequence[int] = REVIVE_PRICES,
    handle_cruise_equations: bool = False,
    equation_strategy: str = "priority",
    equation_preset: str = "hit_tank",
    custom_equation_handler: Any = None,
    stop_event: threading.Event | None = None,
    telemetry: CombatTelemetry | None = None,
    dodge_config: DodgeConfig | None = None,
) -> CombatTelemetry:
    """高帧率 GPU YOLO 实时避弹战斗闭环（30~60 FPS 截帧+推理+持续拖拽，OCR 低频解耦不卡避弹）。

    可在两处调用：
    1. 现有 `combat_pilot.run_single_battle`（开启 YOLO 模式后自动替代盲走位）；
    2. MCP Server `start_yolo_combat`（让 `dsh` 直接接管任何战斗局）。
    """
    from agent.actions.combat_pilot import (
        _detect_and_handle_settlement,
        _graceful_exit_on_timeout,
        handle_revive_popup_with_context,
        try_pick_cruise_equation,
    )

    ctrl = get_controller(context, controller)
    is_stopped = lambda: (stop_event is not None and stop_event.is_set()) or stop_requested()
    free_revive_eff = bool(SESSION.config.vip_no_ads) if allow_free_revive is None else bool(allow_free_revive)
    logger.info("准备启动 YOLO 自动战斗 (%s)，加载/复用共享 GPU 模型...", mode)
    detector = get_shared_yolo_detector(model_path=model_path, allow_fallback=True)
    tracker = BulletVelocityTracker()
    planner = SafetyGridDodgePlanner(config=dodge_config or DodgeConfig())
    drag = FingerDragController(ctrl)
    logger.info("YOLO 战斗句柄就绪 (%s): detector=%s touch=%s", mode, detector.backend_name, drag.touch_backend)

    tel = telemetry if telemetry is not None else CombatTelemetry()
    tel.active = True
    tel.mode = mode
    tel.backend = detector.backend_name
    tel.model_path = str(detector.model_path)
    tel.started_at = time.time()
    tel.result = "running"

    start_ts = time.monotonic()
    last_activity_ts = start_ts
    last_revive_probe = 0.0
    last_ocr_check_ts = 0.0
    last_tel_flush_ts = 0.0
    last_heartbeat_ts = start_ts
    ocr_check_interval = 0.65  # OCR 低频解耦，避免拖慢 30+ FPS 避弹主环
    min_frame_dt = 1.0 / max(5.0, min(60.0, float(target_fps)))

    tel.paid_revives_used = SESSION.paid_revives_used
    _write_telemetry_snapshot(tel)

    combat_started = False
    combat_hud_latched = False
    pvp_hud_mode = (mode == "evil_arena")
    pvp_combat_live = False
    last_pvp_check_ts = 0.0
    non_combat_streak = 0
    lobby_confirm_streak = 0
    pre_confirm_clicks = 0
    player_pos = (360.0, 995.0)
    infer_ms_sum = 0.0
    dodge_frames = 0
    dodge_t0: float | None = None
    consecutive_errors = 0

    hard_timeout_s = max(battle_timeout_seconds, 1800.0) if pvp_hud_mode else battle_timeout_seconds
    try:
        while (time.monotonic() - start_ts) < hard_timeout_s:
            if is_stopped():
                tel.result = "cancelled"
                tel.note = "收到外部停止信号"
                return tel

            loop_ts = time.monotonic()
            if pvp_hud_mode and combat_started and (loop_ts - last_activity_ts) >= 95.0:
                tel.result = "timeout"
                tel.note = "PVP 连续 95s 无战斗/选卡/复活进展（防卡死安全退出）"
                tel.elapsed_seconds = round(loop_ts - start_ts, 1)
                return tel
            tel.elapsed_seconds = round(loop_ts - start_ts, 1)
            if (loop_ts - last_tel_flush_ts) >= 0.5:
                _write_telemetry_snapshot(tel)
                last_tel_flush_ts = loop_ts
            if (loop_ts - last_heartbeat_ts) >= 15.0:
                last_heartbeat_ts = loop_ts
                logger.info(
                    "YOLO 心跳 (%s): elapsed=%.1fs started=%s frames=%d fps=%.1f hp=%.2f",
                    mode,
                    tel.elapsed_seconds,
                    combat_started,
                    dodge_frames,
                    tel.avg_fps,
                    tel.hp_ratio,
                )
            try:
                ctrl.post_screencap().wait()
                image = ctrl.cached_image
                consecutive_errors = 0
            except Exception as exc:
                drag.release_all()
                consecutive_errors += 1
                logger.warning("YOLO 截帧异常 (%s #%d): %s", mode, consecutive_errors, exc)
                if consecutive_errors >= 8:
                    tel.result = "timeout"
                    tel.note = f"截帧连续异常：{exc}"
                    return tel
                time.sleep(0.35)
                continue

            hp_bar_visible, hp_ratio, boss_active = read_combat_hud_metrics_bgr(image)
            badge_visible = battle_badge_visible_bgr(image) if isinstance(image, np.ndarray) else False
            if hp_bar_visible:
                combat_hud_latched = True
            elif not badge_visible:
                combat_hud_latched = False
            tel.hp_ratio = hp_ratio
            tel.boss_active = boss_active

            # 高速路径：战斗已开始且顶部玩家血条清晰可见（或全员恶人 PVP 战斗已确认存活）-> 直接走 30+ FPS YOLO 识别与避弹！
            # The background HUD can remain visible behind a modal (revive popup or mid-battle equation picker).
            if pvp_hud_mode and combat_started and pvp_combat_live and (loop_ts - last_pvp_check_ts) >= 1.15:
                # 轻量两带探测（顶栏 [0,0,720,145] 兼顾 HUD 与选卡标题 + 复活按钮窄带 [155,760,420,110]），
                # 无弹窗时直接保持高速 YOLO 支路，避免每 0.65s 连跑 6 次全幅 OCR 把帧率拖跌到 8 FPS！
                last_pvp_check_ts = loop_ts
                if context is not None:
                    try:
                        pvp_top, _ = ocr_region_texts(context, image, [0, 0, 720, 145])
                        pvp_top_merged = "".join(pvp_top).replace(" ", "")
                        if custom_equation_handler is not None and any(
                            tok in pvp_top_merged
                            for tok in ("选择复仇方程", "复仇方程", "给对手使坏", "选择恶行", "恶行方程", "剩余可选次数")
                        ):
                            if custom_equation_handler(context, ctrl, image, drag):
                                last_activity_ts = time.monotonic()
                                pvp_combat_live = False
                                last_pvp_check_ts = 0.0
                                last_ocr_check_ts = 0.0
                                last_revive_probe = 0.0
                                tel.equations_picked += 1
                                non_combat_streak = 0
                                continue
                        rev_strip, _ = ocr_region_texts(context, image, [155, 760, 420, 110])
                        rev_strip_merged = "".join(rev_strip)
                        if any(k in rev_strip_merged for k in ("免费复活", "认输了", "已被击毁")):
                            drag.release_all()
                            pvp_combat_live = False
                            last_ocr_check_ts = 0.0
                        elif classify_screen_phase(pvp_top, player_hp_bar_visible=hp_bar_visible) != "combat":
                            drag.release_all()
                            pvp_combat_live = False
                            last_ocr_check_ts = 0.0
                    except Exception as exc:
                        drag.release_all()
                        pvp_combat_live = False
                        last_ocr_check_ts = 0.0
                        logger.warning("PVP 轻量弹窗探测异常 (%s): %s", mode, exc)
            if context is not None and combat_started and (hp_bar_visible or (badge_visible and combat_hud_latched)) and loop_ts - last_revive_probe >= 2.5:
                last_revive_probe = loop_ts
                try:
                    if custom_equation_handler is not None and custom_equation_handler(context, ctrl, image, drag):
                        tel.equations_picked += 1
                        combat_hud_latched = False
                        last_ocr_check_ts = 0.0
                        last_revive_probe = 0.0
                        non_combat_streak = 0
                        continue
                    probe, _ = ocr_region_texts(context, image, [140, 525, 440, 65])
                    if "复活机会" in "".join(probe):
                        drag.release_all()
                        hp_bar_visible = False
                        combat_hud_latched = False
                        last_ocr_check_ts = 0.0
                        tel.extra["last_dialog"] = "复活机会"
                except Exception as exc:
                    drag.release_all()
                    logger.warning("YOLO 战斗中弹窗探测异常 (%s): %s", mode, exc)
            if combat_started and (hp_bar_visible or (badge_visible and combat_hud_latched) or (pvp_hud_mode and pvp_combat_live)):
                last_activity_ts = loop_ts
                non_combat_streak = 0
                lobby_confirm_streak = 0
                if dodge_t0 is None:
                    dodge_t0 = loop_ts

                dets, infer_ms = detector.detect(image, player_hint=player_pos)
                infer_ms_sum += infer_ms
                dodge_frames += 1
                tel.frames_processed = dodge_frames
                tel.avg_infer_ms = round(infer_ms_sum / max(1, dodge_frames), 2)
                dt_dodge = max(0.05, time.monotonic() - dodge_t0)
                tel.avg_fps = round(dodge_frames / dt_dodge, 1)

                # 按类别拆分检测结果
                p_dets: list[Detection] = []
                b_dets: list[Detection] = []
                l_dets: list[Detection] = []
                e_dets: list[Detection] = []
                u_dets: list[Detection] = []
                g_dets: list[Detection] = []
                for d in dets:
                    if d.cls_id == 0:
                        p_dets.append(d)
                    elif d.cls_id == 1:
                        b_dets.append(d)
                    elif d.cls_id == 2:
                        l_dets.append(d)
                    elif d.cls_id == 3:
                        e_dets.append(d)
                    elif d.cls_id == 4:
                        u_dets.append(d)
                    elif d.cls_id == 5:
                        g_dets.append(d)

                if p_dets:
                    best_p = max(p_dets, key=lambda d: d.conf)
                    # 平滑融合自机位置，抑制单帧跳变
                    player_pos = (
                        0.65 * best_p.cx + 0.35 * player_pos[0],
                        0.65 * best_p.cy + 0.35 * player_pos[1],
                    )
                tel.last_player_pos = (round(player_pos[0], 1), round(player_pos[1], 1))

                tracked_bullets = tracker.update(loop_ts, b_dets, player_pos=player_pos)
                tel.bullets_detected_total += len(tracked_bullets)
                tel.max_bullets_in_frame = max(tel.max_bullets_in_frame, len(tracked_bullets))
                tel.lasers_detected_total += len(l_dets)

                frame_state = CombatFrameState(
                    timestamp=loop_ts,
                    player_pos=player_pos,
                    bullets=tuple(tracked_bullets),
                    lasers=tuple(l_dets),
                    enemies=tuple(e_dets),
                    powerups=tuple(u_dets),
                    gems=tuple(g_dets),
                    boss_active=boss_active,
                    hp_ratio=hp_ratio,
                )
                cmd = planner.plan(frame_state)
                tel.last_threat_score = cmd.threat_score

                if cmd.trigger_shield:
                    drag.tap_skill("shield")
                    tel.shields_used += 1
                elif cmd.trigger_bomb:
                    drag.tap_skill("bomb")
                    tel.bombs_used += 1

                if abs(cmd.dx) >= 1.0 or abs(cmd.dy) >= 1.0:
                    drag.move_delta(cmd.dx, cmd.dy)
                    tel.dodges_issued += 1
                    # 用预期移动同步更新位置估计，即使下一帧被特效遮挡也能连贯
                    player_pos = (cmd.target_x, cmd.target_y)
                    if "增益" in cmd.reason:
                        tel.powerups_chased += 1

                # 节流到目标 FPS，给模拟器留出呼吸空间
                step_dt = time.monotonic() - loop_ts
                if step_dt < min_frame_dt:
                    time.sleep(min_frame_dt - step_dt)
                continue

            # 非持续血条可见阶段（开局等待 / 复活弹窗 / 方程三选一 / 结算页 / 返回大厅）：
            # 先松开手指，再做轻量 OCR 判定，绝不留按住状态！
            drag.release_all()

            if (loop_ts - last_ocr_check_ts) < ocr_check_interval and combat_started:
                time.sleep(0.08)
                continue
            last_ocr_check_ts = loop_ts

            if context is not None and custom_equation_handler is not None and custom_equation_handler(
                context, ctrl, image, drag
            ):
                last_activity_ts = time.monotonic()
                tel.equations_picked += 1
                non_combat_streak = 0
                continue

            if context is not None and handle_cruise_equations and try_pick_cruise_equation(
                context, ctrl, image, strategy=equation_strategy, build_preset=equation_preset
            ):
                tel.equations_picked += 1
                non_combat_streak = 0
                continue

            # PVP 模式优先检测「免费复活」弹窗（必须在结算检测之前，避免被结算误判或错过 10 秒倒计时！）
            if pvp_hud_mode and combat_started and context is not None:
                pvp_rev_texts, _ = ocr_region_texts(context, image, [80, 560, 580, 320])
                pvp_rev_merged = "".join(pvp_rev_texts)
                if any(k in pvp_rev_merged for k in ("免费复活", "您已被击毁", "已被击毁", "认输了", "准备好继续战斗")):
                    pvp_combat_live = False
                    free_hit = context.run_recognition(
                        "Helper_OcrRegion",
                        image,
                        pipeline_override={
                            "Helper_OcrRegion": {
                                "recognition": "OCR",
                                "expected": "免\\s*费\\s*复\\s*活",
                                "roi": [330, 760, 300, 120],
                            }
                        },
                    )
                    if free_revive_eff and free_hit and getattr(free_hit, "hit", False) and getattr(free_hit, "box", None):
                        all_zone_txt = "".join(
                            getattr(it, "text", "") for it in (getattr(free_hit, "all_results", None) or ())
                        )
                        if not any(bad in all_zone_txt for bad in ("钻石", "购买", "花费", "元")) and not any(
                            ch.isdigit() for ch in all_zone_txt
                        ):
                            fx, fy, fw, fh = free_hit.box
                            ctrl.post_click(fx + fw // 2, fy + fh // 2).wait()
                            logger.info("全员恶人 PVP 触发免费复活 @ (%d, %d)", fx + fw // 2, fy + fh // 2)
                            SESSION.add_note("战斗复活 (evil_arena) free_revive PVP 免费复活")
                            planner.reset_life(time.monotonic())
                            tracker.reset()
                            detector.reset()
                            last_activity_ts = time.monotonic()
                            non_combat_streak = 0
                            last_ocr_check_ts = 0.0
                            time.sleep(0.85)
                            continue
                    # 若未触发免费复活（右侧需花钻、免费次数为 0 或关闭免费复活），严禁花钻，点左侧「认输了」干净进入结算
                    if "认输了" in pvp_rev_merged:
                        giveup_hit = context.run_recognition(
                            "Helper_OcrRegion",
                            image,
                            pipeline_override={
                                "Helper_OcrRegion": {
                                    "recognition": "OCR",
                                    "expected": "^认\\s*输\\s*了$",
                                    "roi": [100, 760, 240, 120],
                                }
                            },
                        )
                        if giveup_hit and getattr(giveup_hit, "hit", False) and getattr(giveup_hit, "box", None):
                            gx, gy, gw, gh = giveup_hit.box
                            ctrl.post_click(gx + gw // 2, gy + gh // 2).wait()
                            logger.info("全员恶人 PVP 免费复活已用尽，点击认输进入结算 @ (%d, %d)", gx + gw // 2, gy + gh // 2)
                            time.sleep(1.0)
                            continue

            if context is not None:
                settle_res = _detect_and_handle_settlement(
                    context,
                    ctrl,
                    image,
                    combat_started=combat_started,
                    player_hp_bar_visible=hp_bar_visible,
                    stopped=is_stopped,
                )
                if settle_res is not None:
                    tel.result = settle_res
                    tel.elapsed_seconds = round(time.monotonic() - start_ts, 1)
                    SESSION.add_note(
                        f"YOLO 避弹战斗 ({mode}/{tel.backend}) 结束：{settle_res}，"
                        f"平均 {tel.avg_fps} FPS，识别敌弹 {tel.bullets_detected_total} 次，躲避 {tel.dodges_issued} 次"
                    )
                    return tel

            # 复活弹窗优先免费，付费受价格与次数护栏保护。
            if combat_started and context is not None and not pvp_hud_mode:
                revive_res = handle_revive_popup_with_context(
                    context,
                    ctrl,
                    image,
                    mode=mode,
                    allow_free_revive=free_revive_eff,
                    allow_40_revive=allow_40_revive,
                    paid_revives_used=tel.paid_revives_used,
                    allowed_revive_costs=allowed_revive_costs,
                    stopped=is_stopped,
                )
                if revive_res != "none":
                    tel.extra["last_revive_action"] = revive_res
                if revive_res in ("pending", "unconfirmed"):
                    tel.result = "awaiting_confirmation"
                    tel.note = "复活操作后画面或扣钻待核实"
                    return tel
                if revive_res != "none":
                    if revive_res == "paid_revive":
                        tel.paid_revives_used = SESSION.paid_revives_used
                    if revive_res in ("free_revive", "paid_revive"):
                        planner.reset_life(time.monotonic())
                        tracker.reset()
                        detector.reset()
                    continue

            # 开战前兜底处理「预设原晶失效 / 预设装备失效 / 方案异常 -> 继续战斗」阻断弹窗（严格整词 + 右侧按钮区 ROI + 最多 4 次防死循环）
            if not combat_started and context is not None and pre_confirm_clicks < 4:
                warn_texts, _ = ocr_region_texts(context, image, [60, 400, 600, 320])
                if any(k in "".join(warn_texts) for k in ("原晶失效", "方案异常", "失效原晶", "预设装备失效", "失效装备", "继续出击")):
                    cont_hit = context.run_recognition(
                        "Helper_OcrRegion",
                        image,
                        pipeline_override={
                            "Helper_OcrRegion": {
                                "recognition": "OCR",
                                "expected": "^继\\s*续\\s*战\\s*斗$|^继\\s*续\\s*出\\s*击$|^直\\s*接\\s*出\\s*击$",
                                "roi": [40, 680, 640, 400],
                            }
                        },
                    )
                    if cont_hit and getattr(cont_hit, "hit", False) and getattr(cont_hit, "box", None):
                        cx, cy, cw, ch = cont_hit.box
                        pre_confirm_clicks += 1
                        logger.info(
                            "开战前确认弹窗兜底点击 (%d/4) @ (%d, %d)",
                            pre_confirm_clicks,
                            cx + cw // 2,
                            cy + ch // 2,
                        )
                        ctrl.post_click(cx + cw // 2, cy + ch // 2).wait()
                        time.sleep(1.4)
                        continue

            # 区分大厅 / 加载 / 战斗
            if context is not None:
                top_texts, _ = ocr_region_texts(context, image, DEFAULT_HUD_SCORE_ROI)
                body_texts: list[str] = []
                if not combat_started or non_combat_streak >= 3:
                    body_texts, _ = ocr_region_texts(context, image, [60, 560, 600, 640])
                phase = classify_screen_phase(top_texts, body_texts, player_hp_bar_visible=hp_bar_visible)
            else:
                phase = "combat" if hp_bar_visible else "unknown"

            if phase == "combat":
                # 先消除逐星长阶等模式的开局暗化遮罩，避免先置 combat_started=True 导致第 2 帧被结算检测误截胡
                if context is not None and not hp_bar_visible and not pvp_hud_mode:
                    tap_texts, _ = ocr_region_texts(context, image, [120, 350, 480, 520])
                    tap_merged = "".join(tap_texts)
                    if any(k in tap_merged for k in ("点击任意区域开始", "点击屏幕开始", "点击开始游戏", "本关特性", "任意区域开始")):
                        logger.info("检测到开局遮罩（%s），点击屏幕开始战斗", mode)
                        ctrl.post_click(360, 900).wait()
                        time.sleep(0.65)
                        non_combat_streak = 0
                        lobby_confirm_streak = 0
                        continue
                if not combat_started:
                    combat_started = True
                    tel.started = True
                    planner.reset_life(loop_ts)
                    tracker.reset()
                    detector.reset()
                    logger.info("YOLO 自动战斗 (%s) 确认进入战斗，backend=%s", mode, tel.backend)
                if badge_visible and not pvp_hud_mode:
                    combat_hud_latched = True
                if pvp_hud_mode:
                    pvp_combat_live = True
                    last_pvp_check_ts = time.monotonic()
                non_combat_streak = 0
                lobby_confirm_streak = 0
                continue

            if phase == "lobby":
                lobby_confirm_streak += 1
                if combat_started and lobby_confirm_streak >= 2:
                    tel.result = "returned_lobby"
                    tel.elapsed_seconds = round(time.monotonic() - start_ts, 1)
                    return tel
                if not combat_started and (loop_ts - start_ts) >= wait_combat_start_seconds:
                    tel.result = "never_started"
                    tel.note = "停留在菜单界面，未触发战斗"
                    return tel
                time.sleep(0.5)
                continue

            if phase == "loading":
                if not combat_started and (loop_ts - start_ts) >= max(wait_combat_start_seconds, 50.0):
                    tel.result = "never_started"
                    tel.note = "匹配或加载超时"
                    return tel
                time.sleep(0.6)
                continue

            # unknown
            if not combat_started:
                if (loop_ts - start_ts) >= wait_combat_start_seconds:
                    tel.result = "never_started"
                    tel.note = "未识别到战斗 HUD"
                    return tel
                time.sleep(0.35)
            else:
                non_combat_streak += 1
                if non_combat_streak % 8 == 0:
                    safe_poke = True
                    if context is not None:
                        chk_body, _ = ocr_region_texts(context, image, [50, 280, 620, 480])
                        safe_poke = not screen_has_spend_risk(chk_body, image=image)
                    if safe_poke:
                        ctrl.post_click(360, 1120).wait()
                        time.sleep(0.6)
                else:
                    time.sleep(0.25)

        if combat_started and context is not None and not pvp_hud_mode:
            drag.release_all()
            _graceful_exit_on_timeout(context, ctrl)
        tel.result = "timeout"
        tel.elapsed_seconds = round(time.monotonic() - start_ts, 1)
        return tel
    finally:
        drag.release_all()
        if combat_started and tel.result != "awaiting_confirmation" and not any(
            r.status == "pending" for r in SESSION.spend_records
        ):
            SESSION.finish_battle()
        tel.active = False
        tel.elapsed_seconds = round(time.monotonic() - start_ts, 1)
        _write_telemetry_snapshot(tel)

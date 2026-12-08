from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Literal

import numpy as np

from agent.actions.combat_pilot import PilotConfig, run_single_battle, try_pick_cruise_equation
from agent.actions.session_reporter import capture_task_evidence_image
from agent.actions.sweep_planner import _collect_ocr_boxes
from agent.core.runtime_state import SESSION
from agent.core.stop import stop_requested
from agent.core.ui_guards import get_controller, is_modal_safe_to_confirm, screen_has_spend_risk
from agent.recognitions.diamond_price_reco import ocr_region_texts

logger = logging.getLogger(__name__)


def cruise_entry_prompt(text: str) -> tuple[str, str] | None:
    if "是否强制挑战" in text or ("战力低于敌方" in text and "挑战" in text):
        return "战力低于敌方", r"^确\s*认$"
    if any(word in text for word in ("预设原晶失效", "失效原晶", "方案异常")):
        return "预设原晶失效", r"^(继续战斗|继续出击|直接出击)$"
    return None


def confirm_cruise_entry(context, controller) -> str:
    # Both prompts can appear on the same node, with different button heights.
    previous = ""
    attempts = 0
    clear_frames = 0
    for _ in range(14):
        if stop_requested():
            return "任务已停止"
        controller.post_screencap().wait()
        frame = controller.cached_image
        words, _ = ocr_region_texts(context, frame, [50, 403, 625, 290])
        prompt = cruise_entry_prompt(re.sub(r"\s+", "", "".join(words)))
        if prompt is None:
            clear_frames += 1
            if clear_frames >= 3:
                return ""
        else:
            clear_frames = 0
            title, pattern = prompt
            if title != previous:
                previous, attempts = title, 0
            hits = _collect_ocr_boxes(context, frame, pattern, [375, 620, 255, 222])
            if hits and attempts < 3:
                x, y, w, h, _ = hits[0]
                controller.post_click(x + w // 2, y + h // 2).wait()
                attempts += 1
        time.sleep(.45)
    return f"战前弹窗未通过：{previous or '页面未稳定'}"


@dataclass(frozen=True)
class CruiseTarget:
    kind: Literal["red_skull", "boss_gold"]
    x: int
    y: int
    score: int


def _cluster_mask_centroids(
    mask: np.ndarray,
    *,
    x_offset: int,
    y_offset: int,
    cell_size: int = 40,
    min_pixels: int = 60,
    merge_radius: int = 95,
) -> list[tuple[int, int, int]]:
    """无 OpenCV 依赖的轻量连通簇质心提取，用于在星图上定位未击败红骷髅与金色 BOSS 底座。"""
    ys, xs = np.where(mask)
    if len(xs) < min_pixels:
        return []

    buckets: dict[tuple[int, int], list[int]] = {}
    for px, py in zip(xs.tolist(), ys.tolist()):
        key = (px // cell_size, py // cell_size)
        cell = buckets.get(key)
        if cell is None:
            buckets[key] = [px, py, 1]
        else:
            cell[0] += px
            cell[1] += py
            cell[2] += 1

    raw_pts = [
        (int(sx / cnt) + x_offset, int(sy / cnt) + y_offset, cnt)
        for sx, sy, cnt in buckets.values()
        if cnt >= max(10, min_pixels // 4)
    ]
    raw_pts.sort(key=lambda item: item[2], reverse=True)

    merged: list[list[int]] = []
    r2 = merge_radius * merge_radius
    for cx, cy, cnt in raw_pts:
        matched = False
        for m in merged:
            dx = cx - m[0]
            dy = cy - m[1]
            if dx * dx + dy * dy <= r2:
                total = m[2] + cnt
                m[0] = (m[0] * m[2] + cx * cnt) // total
                m[1] = (m[1] * m[2] + cy * cnt) // total
                m[2] = total
                matched = True
                break
        if not matched:
            merged.append([cx, cy, cnt])

    return [(m[0], m[1], m[2]) for m in merged if m[2] >= min_pixels]


def find_cruise_targets_bgr(image_bgr: Any) -> list[CruiseTarget]:
    """在巡航星图（720x1280，F1_cruise_map_720x1280.png）上识别未击败的红骷髅小怪与金色 BOSS 节点。

    优先返回红骷髅节点（先清小怪叠方程削弱 BOSS），其次返回金色 BOSS 底座节点。
    """
    if not isinstance(image_bgr, np.ndarray) or image_bgr.ndim != 3:
        return []
    h, w = image_bgr.shape[:2]
    if h < 1100 or w < 680:
        return []

    # 仅在中间星图区域搜索（避开顶部 3 个通缉栏 y<235 与底部战机展示/按钮 y>980）
    x0, y0, x1, y1 = 20, 235, 700, 975
    roi = image_bgr[y0:y1, x0:x1]
    b = roi[:, :, 0].astype(np.float32)
    g = roi[:, :, 1].astype(np.float32)
    r = roi[:, :, 2].astype(np.float32)

    # 1) 亮红/玫红骷髅头标记（R 高、G 显著低、R-G>100、R-B>40）
    red_mask = (r > 180.0) & (g < 95.0) & ((r - g) > 100.0) & ((r - b) > 40.0)
    red_clusters = _cluster_mask_centroids(
        red_mask, x_offset=x0, y_offset=y0, cell_size=36, min_pixels=85, merge_radius=95
    )

    targets: list[CruiseTarget] = []
    for cx, cy, cnt in red_clusters:
        # 实测每个可挑战红骷髅下方 +72px 必有高饱和青蓝菱形底座（cyan_px >= 149）；
        # 而紫盾锁定的 BOSS 角纹下方无青蓝底座（cyan_px <= 2），据此 100% 过滤假阳性！
        pedestal_y = min(960, cy + 72)
        px0, px1 = max(0, cx - 45), min(w, cx + 45)
        py0, py1 = max(0, pedestal_y - 35), min(h, pedestal_y + 35)
        patch = image_bgr[py0:py1, px0:px1].astype(np.float32)
        pb, pg, pr = patch[:, :, 0], patch[:, :, 1], patch[:, :, 2]
        cyan_px = int(np.count_nonzero((pb > 175.0) & (pg > 130.0) & (pr < 100.0) & ((pb - pr) > 85.0)))
        if cyan_px < 40:
            continue
        targets.append(CruiseTarget(kind="red_skull", x=cx, y=pedestal_y, score=cnt))

    # 优先选离画面中心最近、最易直接打开的红骷髅节点
    targets.sort(key=lambda t: (abs(t.x - 360) + abs(t.y - 640)))

    # 2) 金色 BOSS 菱形底座（兼容脉冲亮暗帧 R>180, G>110, B<90，并剔除黑洞白炽吸积盘邻域假阳性）
    gold_mask = (r > 180.0) & (g > 110.0) & (b < 90.0) & ((r - b) > 105.0) & ((r - g) > 35.0)
    gold_clusters = _cluster_mask_centroids(
        gold_mask, x_offset=x0, y_offset=y0, cell_size=36, min_pixels=70, merge_radius=100
    )
    gold_targets: list[CruiseTarget] = []
    for cx, cy, cnt in gold_clusters:
        px0, px1 = max(0, cx - 55), min(w, cx + 55)
        py0, py1 = max(0, cy - 55), min(h, cy + 55)
        patch = image_bgr[py0:py1, px0:px1].astype(np.float32)
        pb, pg, pr = patch[:, :, 0], patch[:, :, 1], patch[:, :, 2]
        white_hot = int(np.count_nonzero((pr > 235.0) & (pg > 195.0) & (pb > 135.0)))
        if white_hot >= 25:
            continue
        gold_targets.append(CruiseTarget(kind="boss_gold", x=cx, y=cy, score=cnt))
    gold_targets.sort(key=lambda t: t.score, reverse=True)
    targets.extend(gold_targets)
    return targets


try:
    from maa.agent.agent_server import AgentServer
    from maa.context import Context
    from maa.custom_action import CustomAction

    @AgentServer.custom_action("LtCruiseDirectorAction")
    class LtCruiseDirectorAction(CustomAction):
        """星域巡航 & 深空巡航完整调度器：舰队跃迁 -> 识图选点 -> 挑战 -> 方程选卡 + 高频视觉战斗。"""

        def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
            param = json.loads(argv.custom_action_param or "{}") or {}
            param.update(SESSION.consume_task_params("challenge_cruise"))
            max_nodes = max(1, int(param.get("max_nodes_per_run", 20)))
            strategy = str(param.get("strategy", "priority"))
            build_preset = str(param.get("build_preset", "hit_tank"))
            allow_40_revive = bool(param.get("allow_40_diamond_revive", False))
            allowed_revive_costs = [int(c) for c in param.get("allowed_revive_costs", [20, 40])]
            battle_timeout_s = float(param.get("battle_timeout_seconds", 600.0))
            poll_hz = float(param.get("poll_hz", 6.0))
            max_defeat_retries = max(0, int(param.get("max_defeat_retries", 1)))

            controller = get_controller(context)
            blocked = ""
            nodes_cleared = 0
            equations_total = 0
            pan_attempts = 0
            empty_scans = 0
            defeat_retries_used = 0
            skull_sweep_step = 0
            before_targets_count: int | None = None
            # 对称巡视序列：左 -> 回中 -> 右 -> 回中 -> 上 -> 回中 -> 下 -> 回中，防止镜头偏移丢失 BOSS
            pan_directions = (
                (150, 620, 580, 620),
                (580, 620, 150, 620),
                (580, 620, 150, 620),
                (150, 620, 580, 620),
                (360, 280, 360, 820),
                (360, 820, 360, 280),
                (360, 820, 360, 280),
                (360, 280, 360, 820),
            )

            for _ in range(max_nodes * 5 + 14):
                if stop_requested():
                    blocked = "收到外部停止指令"
                    break
                if nodes_cleared >= max_nodes:
                    break

                controller.post_screencap().wait()
                image = controller.cached_image

                # 1) 巡航舰队首入页「舰队跃迁」
                warp = _collect_ocr_boxes(context, image, "舰队跃迁|开始巡航|进入深空", [140, 880, 440, 260])
                if warp:
                    wx, wy, ww, wh, _ = warp[0]
                    controller.post_click(wx + ww // 2, wy + wh // 2).wait()
                    time.sleep(2.4)
                    pan_attempts = 0
                    continue

                # 2) 方程三选一页
                if try_pick_cruise_equation(
                    context,
                    controller,
                    image,
                    strategy=strategy,
                    build_preset=build_preset,
                ):
                    equations_total += 1
                    continue

                # 3) 节点详情弹窗（F1c_cruise_node_detail：「游荡编队/宇宙强盗」+ 底部大黄按钮「挑 战」）
                challenge_btn = _collect_ocr_boxes(context, image, "挑\\s*战|出\\s*击", [180, 1055, 360, 115])
                if challenge_btn:
                    cx, cy, cw, ch, _ = challenge_btn[0]
                    controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                    time.sleep(1.6)

                    blocked = confirm_cruise_entry(context, controller)
                    if blocked:
                        break

                    effective_40_revive = bool(
                        allow_40_revive and SESSION.allows_spend("deep_space_cruise_revive")
                    )
                    outcome = run_single_battle(
                        context,
                        controller=controller,
                        mode="deep_space_cruise",
                        battle_timeout_seconds=battle_timeout_s,
                        wait_combat_start_seconds=20.0,
                        poll_hz=poll_hz,
                        cfg=PilotConfig(),
                        allow_40_revive=effective_40_revive,
                        allowed_revive_costs=allowed_revive_costs,
                        handle_cruise_equations=True,
                        equation_strategy=strategy,
                        equation_preset=build_preset,
                    )
                    equations_total += outcome.equations_picked
                    pan_attempts = 0

                    if not outcome.started or outcome.result not in ("victory", "settled", "returned_lobby"):
                        if outcome.result == "defeat":
                            if defeat_retries_used < max_defeat_retries and not stop_requested():
                                defeat_retries_used += 1
                                logger.info(
                                    "巡航节点战败，准备执行第 %d/%d 次重试",
                                    defeat_retries_used,
                                    max_defeat_retries,
                                )
                                self._handle_post_node_popups(
                                    context, controller, strategy=strategy, build_preset=build_preset
                                )
                                continue
                            blocked = "战斗失败，节点未攻克"
                        else:
                            blocked = f"节点未确认攻克：{outcome.result} {outcome.note}"
                        break
                    post_eq = self._handle_post_node_popups(
                        context, controller, strategy=strategy, build_preset=build_preset,
                    )
                    equations_total += post_eq
                    target_reduced = False
                    if before_targets_count is not None:
                        controller.post_screencap().wait()
                        after_img = controller.cached_image
                        after_top, _ = ocr_region_texts(context, after_img, [140, 0, 440, 70])
                        after_bot, _ = ocr_region_texts(context, after_img, [0, 1020, 620, 180])
                        after_map_txt = "".join(after_top) + "".join(after_bot)
                        if any(k in after_map_txt for k in ("本期巡航", "巡航战力", "方程重置", "作战代理")):
                            target_reduced = len(find_cruise_targets_bgr(after_img)) < before_targets_count
                    before_targets_count = None
                    if outcome.result != "victory" and post_eq == 0 and outcome.equations_picked == 0 and not target_reduced:
                        blocked = "已结算，未读到节点胜利凭证"
                        break

                    nodes_cleared += 1
                    defeat_retries_used = 0
                    skull_sweep_step = 0
                    continue

                # 4) 清理挡路奖励/确认弹窗（先拦截付费/扣钻弹窗，避免盲点确认）
                body_p, _ = ocr_region_texts(context, image, [60, 320, 600, 360])
                if screen_has_spend_risk(body_p, image=image):
                    cancel_p = _collect_ocr_boxes(context, image, "取\\s*消", [60, 620, 320, 260])
                    if cancel_p:
                        cx, cy, cw, ch, _ = cancel_p[0]
                        controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                        time.sleep(0.9)
                        continue
                    blocked = "巡航界面检测到付费弹窗，已安全中止"
                    break
                pop = _collect_ocr_boxes(
                    context,
                    image,
                    "^领\\s*取$|^继\\s*续$|领取奖励|知道了|点击屏幕继续|点击继续",
                    [100, 660, 560, 520],
                )
                if pop:
                    px, py, pw, ph, _ = pop[0]
                    controller.post_click(px + pw // 2, py + ph // 2).wait()
                    time.sleep(0.9)
                    continue
                conf_p = _collect_ocr_boxes(context, image, "^确\\s*定$|^确\\s*认$", [100, 660, 560, 520])
                if conf_p:
                    all_btns_p = _collect_ocr_boxes(context, image, "^取\\s*消$|^确\\s*定$|^确\\s*认$", [60, 620, 600, 320])
                    if is_modal_safe_to_confirm(body_p, image=image, all_boxes=all_btns_p):
                        px, py, pw, ph, _ = conf_p[0]
                        controller.post_click(px + pw // 2, py + ph // 2).wait()
                        time.sleep(0.9)
                        continue
                mid_txts, _ = ocr_region_texts(context, image, [120, 180, 480, 360])
                if any(k in "".join(mid_txts) for k in ("恭喜获得", "获得奖励", "CONGRATULATIONS")):
                    controller.post_click(360, 1080).wait()
                    time.sleep(0.9)
                    continue

                # 5) 确认处于巡航星图页（有「巡航战力」或「本期巡航」或「方程重置」）
                top_texts, _ = ocr_region_texts(context, image, [140, 0, 440, 70])
                bot_texts, _ = ocr_region_texts(context, image, [0, 1020, 620, 180])
                map_text = "".join(top_texts) + "".join(bot_texts)
                if not any(k in map_text for k in ("本期巡航", "巡航战力", "方程重置", "作战代理")):
                    blocked = "巡航星图或跃迁入口丢失"
                    SESSION.add_note("巡航调度器未检测到巡航星图或跃迁入口，安全退出")
                    break

                # 扫描星图上未击败红骷髅与金色 BOSS 节点（打 BOSS 前必须先四向巡视确认无视野外红骷髅守卫）
                targets = find_cruise_targets_bgr(image)
                skulls = [t for t in targets if t.kind == "red_skull"]
                bosses = [t for t in targets if t.kind == "boss_gold"]

                if skulls:
                    skull_sweep_step = 0
                    empty_scans = 0
                    chosen_list = skulls
                elif skull_sweep_step < len(pan_directions):
                    sx1, sy1, sx2, sy2 = pan_directions[skull_sweep_step]
                    skull_sweep_step += 1
                    controller.post_swipe(sx1, sy1, sx2, sy2, 450).wait()
                    time.sleep(1.0)
                    continue
                elif bosses:
                    empty_scans = 0
                    chosen_list = bosses
                else:
                    empty_scans += 1
                    if empty_scans >= 2:
                        SESSION.add_note("巡航星图四向巡视后未发现剩余可挑战节点，本轮结束")
                        break
                    sx1, sy1, sx2, sy2 = pan_directions[empty_scans % len(pan_directions)]
                    controller.post_swipe(sx1, sy1, sx2, sy2, 450).wait()
                    time.sleep(1.0)
                    continue

                before_targets_count = len(targets)
                target = chosen_list[pan_attempts % len(chosen_list)]
                logger.info("巡航选中目标：%s @ (%d, %d)", target.kind, target.x, target.y)
                controller.post_click(target.x, target.y).wait()
                time.sleep(1.5)
                pan_attempts += 1
                if pan_attempts >= 5:
                    # 若连续 5 次仅平移未打开，尝试点红骷髅头本身（pedestal_y - 70）
                    controller.post_click(target.x, max(260, target.y - 70)).wait()
                    time.sleep(1.5)
                    if pan_attempts >= 7:
                        blocked = "巡航星图节点连续点击未能打开详情"
                        SESSION.add_note("巡航星图节点连续点击未能打开详情，安全停止")
                        break

            # 退出巡航回闯关模式/首页（若退出前仍有未选增益方程，先选完再返回）
            ev_img = capture_task_evidence_image(controller, "challenge_cruise", "map")
            self._exit_cruise(context, controller, strategy=strategy, build_preset=build_preset)
            msg = f"本次攻克 {nodes_cleared} 个节点，选择增益方程 {equations_total} 次"
            if blocked:
                msg += f"；{blocked}"
            SESSION.add_note(f"星域/深空巡航完成：{msg}")
            SESSION.update_task_evidence(
                "challenge_cruise",
                metrics={"攻克节点数": nodes_cleared, "选择方程次数": equations_total},
                status="incomplete" if blocked else ("completed" if nodes_cleared > 0 else "skipped"),
                message=msg,
                evidence_image=ev_img,
            )
            return True

        @staticmethod
        def _handle_post_node_popups(
            context: Any,
            controller: Any,
            *,
            strategy: str,
            build_preset: str,
        ) -> int:
            picked = 0
            clean_map_streak = 0
            for _ in range(10):
                if stop_requested():
                    break
                controller.post_screencap().wait()
                img = controller.cached_image
                if try_pick_cruise_equation(
                    context, controller, img, strategy=strategy, build_preset=build_preset
                ):
                    picked += 1
                    clean_map_streak = 0
                    time.sleep(1.0)
                    continue
                body_q, _ = ocr_region_texts(context, img, [60, 320, 600, 360])
                if screen_has_spend_risk(body_q, image=img):
                    cancel_q = _collect_ocr_boxes(context, img, "取\\s*消", [60, 620, 320, 260])
                    if cancel_q:
                        cx, cy, cw, ch, _ = cancel_q[0]
                        controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                        time.sleep(0.9)
                        continue
                    break
                pop = _collect_ocr_boxes(
                    context,
                    img,
                    "^领\\s*取$|^继\\s*续$|领取奖励|知道了|点击屏幕继续|点击继续",
                    [100, 660, 560, 520],
                )
                if pop:
                    x, y, w, h, _ = pop[0]
                    controller.post_click(x + w // 2, y + h // 2).wait()
                    clean_map_streak = 0
                    time.sleep(0.9)
                    continue
                conf_q = _collect_ocr_boxes(context, img, "^确\\s*定$|^确\\s*认$", [100, 660, 560, 520])
                if conf_q:
                    all_btns_q = _collect_ocr_boxes(context, img, "^取\\s*消$|^确\\s*定$|^确\\s*认$", [60, 620, 600, 320])
                    if is_modal_safe_to_confirm(body_q, image=img, all_boxes=all_btns_q):
                        x, y, w, h, _ = conf_q[0]
                        controller.post_click(x + w // 2, y + h // 2).wait()
                        clean_map_streak = 0
                        time.sleep(0.9)
                        continue
                mid_txts, _ = ocr_region_texts(context, img, [120, 180, 480, 360])
                if any(k in "".join(mid_txts) for k in ("恭喜获得", "获得奖励", "CONGRATULATIONS")):
                    controller.post_click(360, 1080).wait()
                    clean_map_streak = 0
                    time.sleep(0.9)
                    continue
                # 确认已回到干净的巡航星图（且无「放弃/刷新」方程选卡底部栏）
                bot_texts, _ = ocr_region_texts(context, img, [0, 1020, 720, 180])
                bot_merged = "".join(bot_texts)
                if "方程重置" in bot_merged and "放弃" not in bot_merged and "刷新" not in bot_merged:
                    clean_map_streak += 1
                    if clean_map_streak >= 2:
                        break
                time.sleep(0.9)
            return picked

        @staticmethod
        def _exit_cruise(
            context: Any,
            controller: Any,
            *,
            strategy: str = "priority",
            build_preset: str = "hit_tank",
        ) -> None:
            for _ in range(6):
                if stop_requested():
                    break
                controller.post_screencap().wait()
                img = controller.cached_image
                if try_pick_cruise_equation(
                    context, controller, img, strategy=strategy, build_preset=build_preset
                ):
                    time.sleep(0.9)
                    continue
                # 关闭节点详情弹窗白 X (656, 118)（严格整词匹配，绝不在其他页面的普通挑战/超限挑战上误点右上角寻宝）
                if _collect_ocr_boxes(context, img, "^挑\\s*战$|^出\\s*击$", [180, 1055, 360, 115]):
                    controller.post_click(656, 118).wait()
                    time.sleep(0.9)
                    continue
                if _collect_ocr_boxes(context, img, "闯关模式", [350, 1080, 370, 190]):
                    return
                back = _collect_ocr_boxes(context, img, "返\\s*回", [540, 1170, 180, 110])
                if back:
                    x, y, w, h, _ = back[0]
                    controller.post_click(x + w // 2, y + h // 2).wait()
                    time.sleep(1.1)
                    continue
                home_btn = _collect_ocr_boxes(context, img, "首\\s*页", [15, 112, 95, 58])
                if home_btn:
                    hx, hy, hw, hh, _ = home_btn[0]
                    controller.post_click(hx + hw // 2, hy + hh // 2).wait()
                    time.sleep(1.1)
                    return
                break

except ImportError:  # pragma: no cover
    LtCruiseDirectorAction = None  # type: ignore[assignment]

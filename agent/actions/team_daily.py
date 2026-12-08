from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

from agent.actions.combat_pilot import PilotConfig, run_single_battle
from agent.actions.guarded_purchase import execute_guarded_purchase
from agent.actions.session_reporter import capture_task_evidence_image
from agent.actions.sweep_planner import (
    LtSweepPlannerAction,
    _collect_ocr_boxes,
    is_orange_button_active_bgr,
)
from agent.core.ocr_utils import parse_remaining_count
from agent.core.runtime_state import SESSION
from agent.core.stop import stop_requested
from agent.core.ui_guards import get_controller, is_modal_safe_to_confirm, screen_has_spend_risk
from agent.recognitions.diamond_price_reco import ocr_region_texts

logger = logging.getLogger(__name__)


def expedition_sweep_cost_ok(texts: list[str]) -> bool:
    amounts = [int(m[1].replace(",", "")) for t in texts if (m := re.search(r"[×xX]\s*(\d[\d,]*)", t))]
    return len(amounts) == 2 and amounts[0] == 5 and amounts[1] >= amounts[0]


def _click_ocr(context: Any, controller: Any, expected: str, roi: list[int], wait_s: float = 0.9) -> bool:
    controller.post_screencap().wait()
    hits = _collect_ocr_boxes(context, controller.cached_image, expected, roi)
    if hits:
        x, y, w, h, _ = hits[0]
        controller.post_click(x + w // 2, y + h // 2).wait()
        if wait_s > 0:
            time.sleep(wait_s)
        return True
    return False


def _has_green_check_bgr(image: Any, cx: int, cy: int, half: int = 28) -> bool:
    """判断宝箱/里程碑图标中心附近是否已打绿色对勾（已领取）。"""
    import numpy as np

    if not isinstance(image, np.ndarray) or image.ndim != 3:
        return False
    h, w = image.shape[:2]
    y1, y2 = max(0, cy - half), min(h, cy + half)
    x1, x2 = max(0, cx - half), min(w, cx + half)
    if y2 <= y1 or x2 <= x1:
        return False
    patch = image[y1:y2, x1:x2, :3].astype(int)
    b, g, r = patch.transpose(2, 0, 1)
    return bool(((g > 155) & ((g - r) > 55) & ((g - b) > 55)).mean() > 0.06)


def _dismiss_team_popups(context: Any, controller: Any, max_steps: int = 5) -> None:
    for _ in range(max_steps):
        if stop_requested():
            break
        if LtSweepPlannerAction is not None:
            if LtSweepPlannerAction._handle_backpack_full_if_present(context, controller):
                continue
        controller.post_screencap().wait()
        img = controller.cached_image
        body, _ = ocr_region_texts(context, img, [80, 340, 560, 340])
        merged_body = "".join(body)
        # 优先识别只读物品详情浮窗（如点到已领「钻石/钥匙」宝箱弹出的「类型: 消耗品 / 介绍: ...」），绝不误判为花钻确认框
        if "类型" in merged_body and ("介绍" in merged_body or "消耗品" in merged_body):
            controller.post_click(608, 274).wait()
            time.sleep(0.55)
            continue
        if screen_has_spend_risk(body, image=img):
            if _click_ocr(context, controller, "取\\s*消", [60, 640, 320, 260], wait_s=0.8):
                continue
            break
        if _click_ocr(
            context,
            controller,
            "^领\\s*取$|确定结算|^继\\s*续$|我知道了|知道了",
            [120, 620, 540, 620],
            wait_s=0.8,
        ):
            continue
        conf_btns = _collect_ocr_boxes(context, img, "^确\\s*定$|^确\\s*认$", [120, 620, 540, 620])
        if conf_btns:
            all_btns = _collect_ocr_boxes(context, img, "^取\\s*消$|^确\\s*定$|^确\\s*认$", [60, 620, 600, 320])
            if is_modal_safe_to_confirm(body, image=img, all_boxes=all_btns):
                bx, by, bw, bh, _ = conf_btns[0]
                controller.post_click(bx + bw // 2, by + bh // 2).wait()
                time.sleep(0.8)
                continue
            break
        controller.post_screencap().wait()
        mid, _ = ocr_region_texts(context, controller.cached_image, [80, 220, 560, 480])
        if any(k in "".join(mid) for k in ("恭喜获得", "获得奖励", "扫荡完成", "扫蒜完成", "力蒜完成", "CONGRATULATIONS")):
            controller.post_click(360, 1080).wait()
            time.sleep(0.8)
            continue
        break


try:
    from maa.agent.agent_server import AgentServer
    from maa.context import Context
    from maa.custom_action import CustomAction

    @AgentServer.custom_action("LtTeamDailyAction")
    class LtTeamDailyAction(CustomAction):
        """战队日常完整调度器：全清金币捐献(3/3) + 可选受护栏 50 钻捐献 + BOSS 征讨扫荡/出击与领奖。"""

        def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
            param = json.loads(argv.custom_action_param or "{}") or {}
            coin_donate_max = max(0, int(param.get("coin_donate_max", 3)))
            diamond_donate_max = max(0, int(param.get("diamond_donate_max", 0)))
            enable_boss_expedition = bool(param.get("enable_boss_expedition", True))
            allow_boss_battle = bool(param.get("allow_boss_battle", True))
            boss_timeout_s = float(param.get("boss_battle_timeout_seconds", 180.0))

            controller = get_controller(context)
            controller.post_screencap().wait()
            page_texts, _ = ocr_region_texts(context, controller.cached_image, [20, 200, 680, 920])
            merged_page = "".join(page_texts)

            if any(k in merged_page for k in ("战队列表", "直接加入", "快速加入", "创建战队", "加入战队", "申请加入")) and "捐献" not in merged_page:
                msg = "当前账号未加入战队，已安全跳过"
                SESSION.add_note(f"战队日常：{msg}")
                SESSION.update_task_evidence("team_daily", status="skipped", message=msg)
                return True

            coin_donates = 0
            diamond_donates = 0
            boss_sweeps = 0
            boss_battles = 0

            # 1) 战队捐献（金币 3/3 + 可选 50 钻护栏捐献）
            if _click_ocr(context, controller, "捐献", [480, 740, 240, 200], wait_s=1.2):
                coin_donates, diamond_donates = self._run_donate_dialog(
                    context,
                    controller,
                    coin_donate_max=coin_donate_max,
                    diamond_donate_max=diamond_donate_max,
                )

            # 2) BOSS 征讨（扫荡 / 首次出击 + 领阶段伤害宝箱；兼容 PP-OCRv5 将「BOSS征讨」误识为「BOSS征过」）
            if enable_boss_expedition:
                if _click_ocr(context, controller, "BOSS征|BOSS|征讨|征过|挑战中", [300, 370, 300, 190], wait_s=1.8):
                    boss_sweeps, boss_battles = self._run_boss_expedition(
                        context,
                        controller,
                        allow_boss_battle=allow_boss_battle,
                        boss_timeout_s=boss_timeout_s,
                    )
                else:
                    SESSION.update_task_evidence("team_daily", status="incomplete", message="未确认征讨入口")

            ev_img = capture_task_evidence_image(controller, "team_daily", "done")
            prior = SESSION.task_results.get("team_daily")
            level_claimed = int(prior.metrics.get("征讨等级奖励领取", 0)) if prior else 0
            chest_claimed = int(prior.metrics.get("伤害宝箱领取", 0)) if prior else 0
            total_ops = coin_donates + diamond_donates + boss_sweeps + boss_battles + level_claimed + chest_claimed
            msg = (
                f"金币捐献 {coin_donates} 次，钻石捐献 {diamond_donates} 次，"
                f"BOSS征讨扫荡 {boss_sweeps} 次，出击 {boss_battles} 场"
            )
            if chest_claimed or level_claimed:
                msg += f"，领伤害箱 {chest_claimed} 个、等级奖励 {level_claimed} 次"
            if prior and prior.metrics.get("征讨跳过原因"):
                msg += "；" + str(prior.metrics["征讨跳过原因"])
            SESSION.add_note(f"战队日常：{msg}")
            status = "completed" if total_ops > 0 else "skipped"
            if prior and prior.status == "incomplete":
                status = "incomplete"
                msg += "；征讨剩余次数未清或未核实"
            SESSION.update_task_evidence(
                "team_daily",
                metrics={
                    "金币捐献": coin_donates,
                    "钻石捐献": diamond_donates,
                    "征讨扫荡": boss_sweeps,
                    "征讨出击": boss_battles,
                },
                status=status,
                message=msg,
                evidence_image=ev_img,
            )
            return True

        @staticmethod
        def _run_donate_dialog(
            context: Any,
            controller: Any,
            *,
            coin_donate_max: int,
            diamond_donate_max: int,
        ) -> tuple[int, int]:
            coin_done = 0
            diamond_done = 0

            # 实测布局（v4_team_donate.png）：
            # 标题「战队捐献」[180,180,360,90]，白 X (660, 236)
            # 左卡金币 2000 按钮 [75,895,245,78] 中心 (195, 934)，「今日剩余次数:3/3」[55,990,280,50]
            # 右卡钻石 50 按钮 [405,895,240,78] 中心 (525, 934)，「今日剩余次数:3/3」[395,990,260,50]
            for _ in range(coin_donate_max):
                if stop_requested():
                    break
                _dismiss_team_popups(context, controller, max_steps=3)
                controller.post_screencap().wait()
                img = controller.cached_image
                hdr_txts, _ = ocr_region_texts(context, img, [180, 180, 360, 90])
                if "战队捐献" not in "".join(hdr_txts):
                    break
                cnt_texts, _ = ocr_region_texts(context, img, [55, 990, 280, 50])
                before_rem = parse_remaining_count(" ".join(cnt_texts))
                if before_rem is not None and before_rem <= 0:
                    break
                if not is_orange_button_active_bgr(img, [75, 895, 245, 78]):
                    break

                controller.post_click(195, 934).wait()
                time.sleep(1.1)
                _dismiss_team_popups(context, controller, max_steps=4)

                controller.post_screencap().wait()
                after_img = controller.cached_image
                after_texts, _ = ocr_region_texts(context, after_img, [55, 990, 280, 50])
                after_rem = parse_remaining_count(" ".join(after_texts))
                if before_rem is not None and after_rem is not None:
                    if after_rem >= before_rem:
                        break
                    coin_done += 1
                elif not is_orange_button_active_bgr(after_img, [75, 895, 245, 78]):
                    coin_done += 1
                    break
                else:
                    break

            for _ in range(diamond_donate_max):
                if stop_requested():
                    break
                _dismiss_team_popups(context, controller, max_steps=3)
                ok, _, reason = execute_guarded_purchase(
                    context,
                    action_kind="team_donate",
                    allowed_costs=[50],
                    required_keywords=["战队捐献"],
                    context_roi=[180, 180, 360, 90],
                    price_roi=[405, 895, 240, 78],
                    count_roi=[395, 990, 260, 50],
                    buy_target=[525, 934],
                    controller=controller,
                )
                if not ok:
                    SESSION.add_note(f"战队钻石捐献安全停止：{reason}")
                    break
                diamond_done += 1
                _dismiss_team_popups(context, controller, max_steps=3)

            # 关闭战队捐献弹窗（白 X 在 (660, 236)）
            for _ in range(4):
                if stop_requested():
                    break
                controller.post_screencap().wait()
                hdr, _ = ocr_region_texts(context, controller.cached_image, [180, 180, 360, 90])
                if "战队捐献" not in "".join(hdr):
                    break
                controller.post_click(660, 236).wait()
                time.sleep(0.8)

            return coin_done, diamond_done

        @staticmethod
        def _close_quick_sweep_modal_if_open(context: Any, controller: Any) -> None:
            """仅当确认「快速扫荡」弹窗仍在时才点击其关闭 X (654, 319)，避免误触下层「奖励等级」宝箱。"""
            controller.post_screencap().wait()
            hits = _collect_ocr_boxes(context, controller.cached_image, "快速扫荡", [230, 285, 260, 75])
            if any("快速扫荡" in h[4] for h in hits):
                controller.post_click(654, 319).wait()
                time.sleep(0.55)

        @staticmethod
        def _claim_level_rewards_modal(context: Any, controller: Any) -> int:
            """点击右上角「奖励等级」宝箱 (640, 315)，领取「战队征讨奖励」弹窗中所有可领奖励后关闭。"""
            claimed = 0
            _dismiss_team_popups(context, controller, max_steps=4)
            for _ in range(2):
                controller.post_screencap().wait()
                if _collect_ocr_boxes(context, controller.cached_image, "战队征讨奖励", [200, 95, 320, 80]):
                    break
                controller.post_click(640, 315).wait()
                time.sleep(1.0)
            for _ in range(8):
                if stop_requested():
                    break
                _dismiss_team_popups(context, controller, max_steps=3)
                controller.post_screencap().wait()
                img = controller.cached_image
                if not _collect_ocr_boxes(context, img, "战队征讨奖励", [200, 95, 320, 80]):
                    break
                claim_hits = _collect_ocr_boxes(context, img, "^领\\s*取$", [520, 175, 175, 865])
                active_hit = next(
                    (h for h in claim_hits if is_orange_button_active_bgr(img, [h[0] - 25, h[1] - 18, h[2] + 50, h[3] + 36])),
                    None,
                )
                if not active_hit:
                    break
                cx, cy, cw, ch, _ = active_hit
                controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                claimed += 1
                time.sleep(0.85)
                _dismiss_team_popups(context, controller, max_steps=3)
            for _ in range(3):
                if stop_requested():
                    break
                controller.post_screencap().wait()
                if not _collect_ocr_boxes(context, controller.cached_image, "战队征讨奖励", [200, 95, 320, 80]):
                    break
                controller.post_click(654, 140).wait()
                time.sleep(0.6)
            return claimed

        @staticmethod
        def _run_boss_expedition(
            context: Any,
            controller: Any,
            *,
            allow_boss_battle: bool,
            boss_timeout_s: float,
        ) -> tuple[int, int]:
            sweeps = 0
            battles = 0

            # 清理首次进入的「本期战术武装 -> 知道了」公告框（w2_back_home.png）
            _dismiss_team_popups(context, controller, max_steps=4)

            for _ in range(4):
                if stop_requested():
                    break
                _dismiss_team_popups(context, controller, max_steps=4)
                controller.post_screencap().wait()
                img = controller.cached_image

                # 兼容新版「快速扫荡」弹窗在扫完 1 次点掉结果后仍停留在弹窗内的场景
                quick_hdr_hits = _collect_ocr_boxes(context, img, "快速扫荡", [230, 285, 260, 75])
                in_quick_modal = any("快速扫荡" in h[4] for h in quick_hdr_hits)

                if in_quick_modal:
                    cnt_texts, _ = ocr_region_texts(context, img, [180, 705, 360, 65])
                    rem = parse_remaining_count(" ".join(cnt_texts))
                    if rem is not None and rem <= 0:
                        LtTeamDailyAction._close_quick_sweep_modal_if_open(context, controller)
                        break
                    dialog = img
                else:
                    cnt_texts, _ = ocr_region_texts(context, img, [160, 1085, 400, 65])
                    rem = parse_remaining_count(" ".join(cnt_texts))
                    if rem is not None and rem <= 0:
                        break

                    # 读取左下角「今日伤害」数值（team_daily_done_214737.jpg: [75, 960, 185, 115]）：
                    # 若今日伤害为 0，必须先「出击」打 1 场建立最高伤害记录，绝不点 0 伤害扫荡！
                    dmg_texts, _ = ocr_region_texts(context, img, [75, 960, 185, 115])
                    from agent.core.ocr_utils import extract_integers

                    dmg_nums = extract_integers(" ".join(dmg_texts))
                    today_damage = max(dmg_nums) if dmg_nums else 0

                    # 仅当今日已有伤害记录（>0）时，才使用右侧橙色「扫荡」按钮 [570, 1060, 140, 75]
                    sweep_roi = [570, 1060, 140, 75]
                    sweep_hits = _collect_ocr_boxes(context, img, "扫\\s*荡", sweep_roi)
                    if not ((today_damage > 0 or battles > 0) and sweep_hits and is_orange_button_active_bgr(img, sweep_roi)):
                        dialog = None
                    else:
                        sx, sy, sw, sh, _ = sweep_hits[0]
                        controller.post_click(sx + sw // 2, sy + sh // 2).wait()
                        time.sleep(1.3)
                        controller.post_screencap().wait()
                        dialog = controller.cached_image

                if dialog is not None:
                    quick_dialog_hits = _collect_ocr_boxes(context, dialog, "快速扫荡", [230, 285, 260, 75])
                    is_quick_dialog = in_quick_modal or any("快速扫荡" in h[4] for h in quick_dialog_hits)
                    if is_quick_dialog:
                        text, _ = ocr_region_texts(context, dialog, [60, 290, 600, 480])
                        offer = "".join(text).replace(" ", "")
                        button = _collect_ocr_boxes(context, dialog, r"^扫\s*荡(?:\s*[×xX]\s*\d+)?$", [220, 775, 280, 95])
                        cost_boxes = _collect_ocr_boxes(context, dialog, r"[×xX]\s*\d+", [220, 775, 280, 145])
                    else:
                        text, _ = ocr_region_texts(context, dialog, [100, 520, 520, 157])
                        offer = "".join(text).replace(" ", "")
                        button = _collect_ocr_boxes(context, dialog, r"^扫\s*荡(?:\s*[×xX]\s*\d+)?$", [391, 688, 197, 82])
                        cost_boxes = _collect_ocr_boxes(context, dialog, r"[×xX]\s*\d+", [385, 688, 215, 124])
                    cost = [hit[4] for hit in cost_boxes]
                    valid_offer = any(k in offer for k in ("最高伤害记录", "最高单次伤害", "最高单次出击伤害"))
                    if (not valid_offer or not button
                            or not expedition_sweep_cost_ok(cost)
                            or any(k in offer + "".join(cost) for k in ("钻石", "购买", "充值"))):
                        SESSION.add_note("征讨扫荡按钮或扫荡券消耗未核实，保留剩余挑战次数")
                        if is_quick_dialog:
                            LtTeamDailyAction._close_quick_sweep_modal_if_open(context, controller)
                        break
                    x, y, w, h, _ = button[0]
                    controller.post_click(x + w // 2, y + h // 2).wait()
                    for _ in range(5):
                        time.sleep(.75)
                        _dismiss_team_popups(context, controller, max_steps=2)
                        controller.post_screencap().wait()
                        cur_img = controller.cached_image
                        count_roi = [180, 705, 360, 65] if is_quick_dialog else [160, 1085, 400, 65]
                        count, _ = ocr_region_texts(context, cur_img, count_roi)
                        after = parse_remaining_count(" ".join(count))
                        if after is None and is_quick_dialog:
                            count_bg, _ = ocr_region_texts(context, cur_img, [160, 1085, 400, 65])
                            after = parse_remaining_count(" ".join(count_bg))
                        if rem is not None and after is not None and after < rem:
                            sweeps += rem - after
                            SESSION.update_task_evidence("team_daily", metrics={"征讨扫荡": sweeps, "征讨剩余": after})
                            if after <= 0 and is_quick_dialog:
                                LtTeamDailyAction._close_quick_sweep_modal_if_open(context, controller)
                            break
                    else:
                        SESSION.add_note("征讨扫荡后剩余次数未减少，停止本轮征讨")
                        if is_quick_dialog:
                            LtTeamDailyAction._close_quick_sweep_modal_if_open(context, controller)
                        break
                    continue

                if battles or today_damage > 0 or rem != 3 or not dmg_nums or not allow_boss_battle:
                    break

                sortie_roi = [210, 1125, 300, 85]
                sortie_hits = _collect_ocr_boxes(context, img, "出\\s*击", sortie_roi)
                if not sortie_hits or not is_orange_button_active_bgr(img, sortie_roi):
                    break
                bx, by, bw, bh, _ = sortie_hits[0]
                controller.post_click(bx + bw // 2, by + bh // 2).wait()
                time.sleep(1.8)
                # 兼容「继续战斗 / 确定」战前提示（含未装备战术武装提示）
                for _ in range(2):
                    if stop_requested():
                        break
                    controller.post_screencap().wait()
                    prompt, _ = ocr_region_texts(context, controller.cached_image, [74, 495, 570, 165])
                    if re.search(r"加入战队次日可参与(?:BOSS)?征讨", "".join(prompt), re.IGNORECASE):
                        reason = "加入战队次日可参与BOSS征讨"
                        SESSION.update_task_evidence(
                            "team_daily", metrics={"征讨剩余": rem, "征讨跳过原因": reason},
                        )
                        _click_ocr(context, controller, r"^确\s*认$", [260, 680, 200, 115])
                        _click_ocr(context, controller, r"返\s*回", [540, 1170, 180, 110])
                        return sweeps, battles
                    if _click_ocr(context, controller, "^继\\s*续\\s*战\\s*斗$|^继\\s*续\\s*出\\s*击$|^直\\s*接\\s*出\\s*击$|^确\\s*认$|^确\\s*定$|^出\\s*击$", [80, 680, 560, 380], wait_s=1.5):
                        continue
                    break

                outcome = run_single_battle(
                    context,
                    controller=controller,
                    mode="team_boss_expedition",
                    battle_timeout_seconds=boss_timeout_s,
                    wait_combat_start_seconds=22.0,
                    poll_hz=5.0,
                    cfg=PilotConfig(),
                    allow_40_revive=False,
                )
                _dismiss_team_popups(context, controller, max_steps=6)
                if not outcome.started:
                    break
                battles += 1
                SESSION.update_task_evidence("team_daily", metrics={"征讨出击": battles})

            # 确保退回到征讨主界面后再读剩余次数、领 15M/30M/50M 宝箱与「奖励等级」阶段奖励
            LtTeamDailyAction._close_quick_sweep_modal_if_open(context, controller)
            for _ in range(2):
                controller.post_screencap().wait()
                if _collect_ocr_boxes(context, controller.cached_image, "战队征讨奖励", [200, 95, 320, 80]):
                    controller.post_click(654, 140).wait()
                    time.sleep(0.6)
                else:
                    break
            controller.post_screencap().wait()
            counts, _ = ocr_region_texts(context, controller.cached_image, [160, 1085, 400, 65])
            remaining = parse_remaining_count(" ".join(counts))
            chest_claimed = 0
            for chest_xy in ((312, 1020), (455, 1020), (596, 1020)):
                if stop_requested():
                    break
                controller.post_screencap().wait()
                if _has_green_check_bgr(controller.cached_image, chest_xy[0], chest_xy[1]):
                    continue
                controller.post_click(chest_xy[0], chest_xy[1]).wait()
                time.sleep(0.7)
                controller.post_screencap().wait()
                after_c = controller.cached_image
                mid_c, _ = ocr_region_texts(context, after_c, [80, 220, 560, 480])
                if any(k in "".join(mid_c) for k in ("恭喜获得", "获得奖励")):
                    chest_claimed += 1
                _dismiss_team_popups(context, controller, max_steps=3)

            level_rewards_claimed = LtTeamDailyAction._claim_level_rewards_modal(context, controller)
            SESSION.update_task_evidence(
                "team_daily",
                status="incomplete" if remaining != 0 else None,
                metrics={
                    "征讨剩余": remaining,
                    "伤害宝箱领取": chest_claimed,
                    "征讨等级奖励领取": level_rewards_claimed,
                },
            )

            # 返回战队主界面（确保无弹窗残留后点击返回）
            _dismiss_team_popups(context, controller, max_steps=3)
            _click_ocr(context, controller, "返\\s*回", [540, 1170, 180, 110], wait_s=1.0)
            return sweeps, battles

except ImportError:  # pragma: no cover
    LtTeamDailyAction = None  # type: ignore[assignment]

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Sequence

import numpy as np

from agent.actions.combat_pilot import PilotConfig, run_single_battle
from agent.actions.guarded_purchase import execute_guarded_purchase
from agent.actions.session_reporter import capture_task_evidence_image
from agent.actions.sweep_planner import (
    LtSweepPlannerAction,
    _collect_ocr_boxes,
    is_orange_button_active_bgr,
)
from agent.core.ocr_utils import extract_integers
from agent.core.runtime_state import SESSION
from agent.core.stop import stop_requested
from agent.core.ui_guards import get_controller, is_modal_safe_to_confirm, screen_has_spend_risk
from agent.recognitions.diamond_price_reco import ocr_region_texts

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EndlessSupplySpec:
    name: str
    ocr_pattern: str
    unit_cost: int
    is_diamond: bool
    scroll_down_needed: bool = False


# 战前准备补给道具清单（720x1280 实测 c3_prep.png / c7_prep_scrolled.png）
# 祝福（金币 300）单独按次购买；以下为支持「批量购买」弹窗的可囤积道具
ENDLESS_SUPPLY_ITEMS: tuple[EndlessSupplySpec, ...] = (
    EndlessSupplySpec("炽焰冲击", "炽焰冲击|焰冲击", 20, True, False),
    EndlessSupplySpec("烈火", "^烈火$|烈火", 200, False, False),
    EndlessSupplySpec("圣光", "^圣光$|圣光", 500, False, False),
    EndlessSupplySpec("灰烬", "^灰烬$|灰烬", 800, False, True),
    EndlessSupplySpec("高能爆弹", "高能爆弹|爆弹", 10, True, True),
)


def plan_batch_purchase_steps(
    owned: int,
    target: int,
    *,
    unit_cost: int,
    is_diamond: bool,
    remaining_diamond_budget: int | None = None,
) -> list[int]:
    """计算在「批量购买」弹窗（默认 10、点击 -10 降为 1）中需执行的购买批次。

    - 已持有 >= target：返回 []，跳过不买；
    - 金币道具：每次直接按默认 10 个买齐（1 次点击，多余部分留作次日不浪费）；
    - 钻石道具：受全局剩余预算约束；缺口 <= 3 或预算不足整组 10 时按 -10 逐个买齐精确缺口，
      缺口 >= 4 且预算充足时整组 10 个一次买齐（结余自动带入次日）。
    """
    owned_i = max(0, int(owned))
    target_i = max(0, int(target))
    if owned_i >= target_i or unit_cost <= 0:
        return []

    need = target_i - owned_i
    if not is_diamond:
        batches = max(1, (need + 9) // 10)
        return [10] * batches

    budget = remaining_diamond_budget if remaining_diamond_budget is not None else 999_999
    if budget < unit_cost:
        return []

    steps: list[int] = []
    left_need = need
    left_budget = budget
    while left_need > 0 and left_budget >= unit_cost:
        if left_need >= 4 and left_budget >= unit_cost * 10:
            steps.append(10)
            left_need -= 10
            left_budget -= unit_cost * 10
        else:
            steps.append(1)
            left_need -= 1
            left_budget -= unit_cost
    return steps


def has_yellow_owned_badge_bgr(image_bgr: Any, title_y: int) -> bool:
    """判断战前准备列表中某道具图标左上角是否贴有亮黄色数量角标。

    实测 720x1280（c3_prep.png / c7_prep_scrolled.png / prep_after_scrolled.png）：
    道具标题在 ty，对应黄色角标位于 x∈[35, 95], y∈[ty-10, ty+36]；
    其中图标外侧 x∈[38, 62] 无角标时为深蓝底板，有角标时为大面积亮黄色。
    """
    if not isinstance(image_bgr, np.ndarray) or image_bgr.ndim != 3:
        return False
    h_img, w_img = image_bgr.shape[:2]
    y1 = max(240, int(title_y) - 12)
    y2 = min(h_img, int(title_y) + 34)
    x1, x2 = 38, min(w_img, 62)
    if y2 <= y1 or x2 <= x1:
        return False
    crop = image_bgr[y1:y2, x1:x2]
    b = crop[:, :, 0].astype(np.float32)
    g = crop[:, :, 1].astype(np.float32)
    r = crop[:, :, 2].astype(np.float32)
    yellow_mask = (r > 205.0) & (g > 175.0) & (b < 95.0) & ((r - b) > 125.0)
    return (float(np.count_nonzero(yellow_mask)) / float(yellow_mask.size)) >= 0.20


def has_active_blessing_banner_bgr(image_bgr: Any) -> bool:
    """判断「战前准备」底部 y∈[825, 874] 是否已出现生效中的随机祝福金字条（如「死亡后突破6波敌机」）。"""
    if not isinstance(image_bgr, np.ndarray) or image_bgr.ndim != 3:
        return False
    h_img, w_img = image_bgr.shape[:2]
    if h_img < 880 or w_img < 680:
        return False
    text_crop = image_bgr[832:868, 140:580]
    tb = text_crop[:, :, 0].astype(np.float32)
    tg = text_crop[:, :, 1].astype(np.float32)
    tr = text_crop[:, :, 2].astype(np.float32)
    yellow_text = (tr > 205.0) & (tg > 170.0) & (tb < 95.0) & ((tr - tb) > 120.0)
    if int(np.count_nonzero(yellow_text)) < 25:
        return False
    # 无祝福条时右侧 [555..670, 830..872] 可能是未滚动卡片的绿色「购买」按钮，有祝福条时为纯深蓝条
    right_crop = image_bgr[830:872, 555:670]
    rb = right_crop[:, :, 0].astype(np.float32)
    rg = right_crop[:, :, 1].astype(np.float32)
    rr = right_crop[:, :, 2].astype(np.float32)
    green_btn = (rg > 140.0) & ((rg - rr) > 45.0) & ((rg - rb) > 45.0)
    return (float(np.count_nonzero(green_btn)) / float(green_btn.size)) < 0.08


def parse_blitz_remaining_from_modal(texts: Sequence[str]) -> int | None:
    """从「闪击・好友竞赛」弹窗提取可用闪击次数，如「还可闪击6次」「闪击 6 次」。"""
    merged = "".join(t.strip() for t in texts if t)
    m = re.search(r"(?:还可)?闪击\s*(\d{1,2})\s*次", merged)
    if m:
        return int(m.group(1))
    return None


def _click_ocr(context: Any, controller: Any, expected: str, roi: list[int], wait_s: float = 1.2) -> bool:
    controller.post_screencap().wait()
    hits = _collect_ocr_boxes(context, controller.cached_image, expected, roi)
    if hits:
        x, y, w, h, _ = hits[0]
        controller.post_click(x + w // 2, y + h // 2).wait()
        if wait_s > 0:
            time.sleep(wait_s)
        return True
    return False


try:
    from maa.agent.agent_server import AgentServer
    from maa.context import Context
    from maa.custom_action import CustomAction

    @AgentServer.custom_action("LtEndlessDirectorAction")
    class LtEndlessDirectorAction(CustomAction):
        """无尽模式好友竞赛调度器（严禁进入世界竞赛 / PVP）：
        无尽排行 -> 好友竞赛 -> 选择机友(出击) -> 战前准备：
        1) 检查/启用「装备预设」（可选同步导入仓库装备）；
        2) 购买「祝福」并把所需战前道具（炽焰冲击/烈火/圣光/灰烬/高能爆弹）买齐至目标数量（默认 6 个）；
        3) 优先执行 VIP 多倍「闪击」（最多 6 次）；闪击用尽时按配置结束或转单次好友出击。
        """

        def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
            param = json.loads(argv.custom_action_param or "{}") or {}
            param.update(SESSION.consume_task_params("challenge_endless"))
            max_runs = max(1, int(param.get("max_runs", 1)))
            prefer_blitz = bool(param.get("prefer_blitz", True))
            max_blitz_count = max(1, min(6, int(param.get("max_blitz_count", 6))))
            fallback_to_sortie = bool(param.get("fallback_to_sortie", False))
            # 用户已要求删除自动换装并自主管理装备预设，绝不修改装备预设
            buy_prep_items = bool(param.get("buy_prep_items", True))
            buy_blessing = bool(param.get("buy_blessing", True))
            buy_diamond_items = bool(param.get("buy_diamond_items", True))
            target_item_count = max(0, int(param.get("target_item_count", 6)))
            battle_timeout_s = float(param.get("battle_timeout_seconds", 360.0))
            allow_40_revive = bool(param.get("allow_40_diamond_revive", False)) and SESSION.allows_spend("endless_friend_revive")
            controller = get_controller(context)

            blitz_runs = 0
            blitz_total_times = 0
            battle_done = 0
            items_bought_total = 0
            blessing_bought = 0
            preset_ready = False
            blitz_exhausted = False
            prep_summary_parts: list[str] = []

            prep_ev_img = ""
            loop_limit = max(max_runs, 2) if prefer_blitz else max_runs
            for run_idx in range(1, loop_limit + 1):
                if stop_requested():
                    break
                if prefer_blitz and blitz_total_times >= max_blitz_count and not fallback_to_sortie:
                    break
                if (not prefer_blitz or blitz_exhausted) and battle_done >= max_runs:
                    break

                if not self._ensure_at_endless_ranking(context, controller):
                    SESSION.add_note(f"无尽好友竞赛第 {run_idx} 场未能回到无尽排行页，安全停止")
                    break

                # 1) 仅点击左侧「好友竞赛」（实测 [155, 1140, 210, 110]，严禁点击右侧世界竞赛 / PVP）
                if not _click_ocr(context, controller, "好友竞赛", [145, 1135, 225, 115], wait_s=1.5):
                    controller.post_click(260, 1190).wait()
                    time.sleep(1.5)

                if LtSweepPlannerAction is not None:
                    if LtSweepPlannerAction._handle_backpack_full_if_present(context, controller):
                        if not _click_ocr(context, controller, "好友竞赛", [145, 1135, 225, 115], wait_s=1.5):
                            controller.post_click(260, 1190).wait()
                            time.sleep(1.5)

                # 2) 选择机友页 -> 默认已选中高战力好友，点击底部「出 击」
                controller.post_screencap().wait()
                hdr, _ = ocr_region_texts(context, controller.cached_image, [180, 140, 360, 80])
                if "选择机友" in "".join(hdr):
                    if not _click_ocr(context, controller, "出\\s*击", [190, 1140, 340, 105], wait_s=1.5):
                        controller.post_click(360, 1195).wait()
                        time.sleep(1.5)

                # 3) 战前准备页核对
                controller.post_screencap().wait()
                prep_img = controller.cached_image
                prep_hdr, _ = ocr_region_texts(context, prep_img, [180, 140, 360, 80])
                if "战前准备" not in "".join(prep_hdr):
                    SESSION.add_note(f"无尽好友竞赛第 {run_idx} 场未进入战前准备页，停止")
                    break

                # 3a) 仅闪击模式且不回退出击时，先核查闪击按钮是否仍可用；若已置灰用尽则直接停止，绝不白买道具和祝福
                blitz_roi = [155, 1145, 205, 85]
                if prefer_blitz and not fallback_to_sortie:
                    pre_blitz_hits = _collect_ocr_boxes(context, prep_img, "闪\\s*击", blitz_roi)
                    if not (pre_blitz_hits and is_orange_button_active_bgr(prep_img, blitz_roi)):
                        blitz_exhausted = True
                        SESSION.add_note("战前准备页闪击按钮已置灰，跳过补买道具与祝福")
                        break

                # 3b) 买齐战前补给道具（目标默认 6 个）+ 祝福
                if buy_prep_items and target_item_count > 0:
                    need_cnt = target_item_count if (prefer_blitz and not blitz_exhausted) else min(target_item_count, 1)
                    bought_cnt, bought_details = self._stock_prep_supplies(
                        context,
                        controller,
                        target_count=need_cnt,
                        buy_diamond_items=buy_diamond_items,
                    )
                    items_bought_total += bought_cnt
                    if bought_details:
                        prep_summary_parts.append("补齐:" + ",".join(bought_details))

                if buy_blessing:
                    if self._buy_blessing_if_needed(context, controller):
                        blessing_bought += 1
                        prep_summary_parts.append("已购祝福")

                # 留存战前准备完成后的实景证据图（展示装备预设与各道具持有数角标）
                if run_idx == 1:
                    prep_ev_img = capture_task_evidence_image(controller, "challenge_endless", "prep_ready")

                # 3c) 优先点击 VIP 闪击（最多 6 次）；等待祝福特效遮罩消退，避免误判闪击按钮置灰
                blitz_roi = [155, 1145, 205, 85]
                blitz_hits = []
                blitz_active = False
                for _wait_i in range(7):
                    controller.post_screencap().wait()
                    prep_img = controller.cached_image
                    blitz_hits = _collect_ocr_boxes(context, prep_img, "闪\\s*击", blitz_roi)
                    blitz_active = bool(blitz_hits and is_orange_button_active_bgr(prep_img, blitz_roi))
                    if blitz_active:
                        break
                    if not prefer_blitz or blitz_exhausted or stop_requested():
                        break
                    # 若刚购买祝福或页面仍在特效遮罩中，短暂轮询等亮橙色按钮恢复
                    if blessing_bought > 0 or _wait_i < 2:
                        time.sleep(0.5)
                    else:
                        break
                used_blitz = False
                this_blitz_times = 0
                if prefer_blitz and not blitz_exhausted and blitz_active:
                    bx, by, bw, bh, _ = blitz_hits[0]
                    controller.post_click(bx + bw // 2, by + bh // 2).wait()
                    after_img = None
                    modal_texts: list[str] = []
                    saw_exhausted = False
                    saw_blitz_modal = False
                    for _poll in range(3):
                        time.sleep(0.65)
                        controller.post_screencap().wait()
                        after_img = controller.cached_image
                        toast_texts, _ = ocr_region_texts(context, after_img, [30, 500, 660, 240])
                        toast_merged = "".join(toast_texts)
                        if any(k in toast_merged for k in ("已无闪击次数", "无闪击次数", "闪击次数已用尽")):
                            saw_exhausted = True
                            break
                        modal_texts, _ = ocr_region_texts(context, after_img, [60, 220, 600, 720])
                        modal_merged = "".join(modal_texts)
                        if any(k in modal_merged for k in ("闪击・好友竞赛", "闪击·好友竞赛", "还可闪击")) or parse_blitz_remaining_from_modal(modal_texts) is not None:
                            saw_blitz_modal = True
                            break
                    if saw_exhausted or not saw_blitz_modal:
                        blitz_exhausted = True
                        SESSION.add_note("今日好友竞赛闪击次数已用尽")
                        if not fallback_to_sortie:
                            break
                    else:
                        parsed_times = parse_blitz_remaining_from_modal(modal_texts)
                        this_blitz_times = min(max_blitz_count, parsed_times or max_blitz_count)
                        # 「闪击・好友竞赛」弹窗底部橙色按钮为「闪 击」（严格匹配按钮 ROI [160, 900, 400, 280]）
                        if not _click_ocr(
                            context,
                            controller,
                            "^闪\\s*击$|^出\\s*击$|^开\\s*始$|^确\\s*定$|^确\\s*认$",
                            [160, 900, 400, 280],
                            wait_s=1.8,
                        ):
                            controller.post_click(360, 1120).wait()
                            time.sleep(1.8)
                        used_blitz = True

                if not used_blitz:
                    if prefer_blitz and not fallback_to_sortie:
                        break
                    # 好友模式右侧为「出击/开始」（绝不匹配 PVP）
                    if not _click_ocr(context, controller, "出\\s*击|开\\s*始", [360, 1140, 215, 95], wait_s=1.8):
                        controller.post_click(465, 1188).wait()
                        time.sleep(1.8)

                # 兼容「尚未购买祝福 / 部分战斗道具数量不足，是否继续闪击？ -> 确认」及「惊弦方案异常 -> 继续战斗」等战前提示
                for _ in range(3):
                    if stop_requested():
                        break
                    controller.post_screencap().wait()
                    pre_img = controller.cached_image
                    pre_body, _ = ocr_region_texts(context, pre_img, [40, 320, 640, 420])
                    pre_merged = "".join(pre_body)
                    if any(k in pre_merged for k in ("继续闪击", "尚未购买祝福", "道具数量不足", "方案异常", "原晶失效", "失效原晶", "是否继续")):
                        if _click_ocr(
                            context,
                            controller,
                            "^继\\s*续\\s*战\\s*斗$|^继\\s*续\\s*出\\s*击$|^直\\s*接\\s*出\\s*击$|^仍\\s*要\\s*挑\\s*战$|^确\\s*认$|^确\\s*定$",
                            [40, 680, 640, 400],
                            wait_s=1.6,
                        ):
                            continue
                    if _click_ocr(
                        context,
                        controller,
                        "^继\\s*续\\s*战\\s*斗$|^继\\s*续\\s*出\\s*击$|^直\\s*接\\s*出\\s*击$|^仍\\s*要\\s*挑\\s*战$",
                        [40, 680, 640, 400],
                        wait_s=1.5,
                    ):
                        continue
                    break

                outcome = run_single_battle(
                    context,
                    controller=controller,
                    mode="endless_friend_blitz" if used_blitz else "endless_friend",
                    battle_timeout_seconds=battle_timeout_s,
                    wait_combat_start_seconds=30.0,
                    poll_hz=5.0,
                    cfg=PilotConfig(),
                    allow_40_revive=allow_40_revive,
                )
                self._clear_post_match_popups(context, controller)
                if outcome.result == "awaiting_confirmation":
                    return False
                if not outcome.started:
                    SESSION.add_note(f"无尽好友竞赛第 {run_idx} 场未进入实战（{outcome.note}），已停止")
                    break
                if used_blitz:
                    blitz_runs += 1
                    blitz_total_times += max(1, this_blitz_times)
                else:
                    battle_done += 1

            self._clear_post_match_popups(context, controller)
            ev_img = capture_task_evidence_image(controller, "challenge_endless", "done")
            chosen_ev_img = prep_ev_img if (blitz_exhausted and prep_ev_img) else (ev_img or prep_ev_img)
            prep_tag = f"；{'，'.join(prep_summary_parts)}" if prep_summary_parts else ""
            if blitz_runs > 0 or battle_done > 0:
                status = "completed"
                msg = f"好友模式（0 PVP）：闪击 {blitz_total_times} 次（{blitz_runs} 轮），实战 {battle_done} 场{prep_tag}"
            elif blitz_exhausted:
                status = "completed" if (items_bought_total > 0 or blessing_bought > 0) else "skipped"
                msg = f"好友模式（0 PVP）：今日闪击次数已用尽{prep_tag}"
            else:
                status = "warning"
                msg = f"好友模式（0 PVP）：未成功发起战斗{prep_tag}"

            SESSION.add_note(f"无尽好友竞赛完成：{msg}")
            SESSION.update_task_evidence(
                "challenge_endless",
                metrics={
                    "好友闪击次数": blitz_total_times,
                    "好友实战场次": battle_done,
                    "补买道具数": items_bought_total,
                    "购买祝福": blessing_bought,
                    "装备预设已启": 1 if preset_ready else 0,
                },
                status=status,
                message=msg,
                evidence_image=chosen_ev_img,
            )
            return True

        @staticmethod
        def _scroll_prep_list(controller: Any, *, to_bottom: bool) -> None:
            if to_bottom:
                controller.post_swipe(360, 770, 360, 400, 450).wait()
            else:
                controller.post_swipe(360, 400, 360, 770, 450).wait()
            time.sleep(0.8)

        @staticmethod
        def _read_row_owned_count(context: Any, img: Any, title_y: int) -> int | None:
            """读取某战前道具行左侧的持有数角标；无黄色角标时确定返回 0，有角标但数字读不清时返回 None 保守跳过。"""
            if not has_yellow_owned_badge_bgr(img, title_y):
                return 0
            # 实测角标位于 x∈[35,95], y∈[ty-10, ty+36]，上下各留 14~18px 边距保证 PP-OCRv5 稳定读出 3 位数（如 909）
            badge_roi = [20, max(240, int(title_y) - 24), 118, 78]
            texts, _ = ocr_region_texts(context, img, badge_roi)
            nums = extract_integers(" ".join(texts))
            if nums:
                return nums[0]
            return None

        def _stock_prep_supplies(
            self,
            context: Any,
            controller: Any,
            *,
            target_count: int,
            buy_diamond_items: bool,
        ) -> tuple[int, list[str]]:
            """在「战前准备」界面依次核对并买齐所有可囤积战前补给道具至 target_count（默认 6 个）。"""
            # 先确保回到列表顶部
            self._scroll_prep_list(controller, to_bottom=False)
            scrolled_down = False
            total_bought = 0
            details: list[str] = []

            for spec in ENDLESS_SUPPLY_ITEMS:
                if stop_requested():
                    break
                if spec.is_diamond and (not buy_diamond_items or not SESSION.allows_spend("endless_supply")):
                    continue
                if spec.scroll_down_needed and not scrolled_down:
                    self._scroll_prep_list(controller, to_bottom=True)
                    scrolled_down = True

                # 定位该道具行
                controller.post_screencap().wait()
                img = controller.cached_image
                hits = _collect_ocr_boxes(context, img, spec.ocr_pattern, [145, 250, 235, 615])
                if not hits:
                    # 尝试切换滚动位置再找一次
                    self._scroll_prep_list(controller, to_bottom=not scrolled_down)
                    scrolled_down = not scrolled_down
                    controller.post_screencap().wait()
                    img = controller.cached_image
                    hits = _collect_ocr_boxes(context, img, spec.ocr_pattern, [145, 250, 235, 615])
                if not hits:
                    logger.warning("战前准备未找到道具 [%s]，跳过", spec.name)
                    continue

                _, ty, _, _th, _ = hits[0]
                if ty > 775:
                    self._scroll_prep_list(controller, to_bottom=True)
                    scrolled_down = True
                    controller.post_screencap().wait()
                    img = controller.cached_image
                    hits = _collect_ocr_boxes(context, img, spec.ocr_pattern, [145, 250, 235, 615])
                    if not hits:
                        continue
                    _, ty, _, _th, _ = hits[0]

                owned = self._read_row_owned_count(context, img, ty)
                if owned is None:
                    logger.warning("战前道具 [%s] 已有数量角标但未能读清数值，保守跳过防误买", spec.name)
                    continue
                if owned >= target_count:
                    logger.info("战前道具 [%s] 已持有 %d >= %d，无需购买", spec.name, owned, target_count)
                    continue

                remaining_budget = SESSION.diamonds_remaining_budget if spec.is_diamond else None
                steps = plan_batch_purchase_steps(
                    owned,
                    target_count,
                    unit_cost=spec.unit_cost,
                    is_diamond=spec.is_diamond,
                    remaining_diamond_budget=remaining_budget,
                )
                if not steps:
                    if spec.is_diamond:
                        SESSION.add_note(
                            f"战前道具 [{spec.name}] 需补买但钻石预算不足（剩余 {remaining_budget}），已跳过"
                        )
                    continue

                item_bought = 0
                for batch_qty in steps:
                    if stop_requested():
                        break
                    # 每次点击前重新定位该行，防止购买后微移
                    controller.post_screencap().wait()
                    cur_img = controller.cached_image
                    cur_hits = _collect_ocr_boxes(context, cur_img, spec.ocr_pattern, [145, 250, 235, 615])
                    if not cur_hits:
                        break
                    _, cur_ty, _, _, _ = cur_hits[0]
                    cur_owned = self._read_row_owned_count(context, cur_img, cur_ty)
                    if cur_owned is None or cur_owned >= target_count:
                        break

                    # 点击该行右侧绿色「购买」按钮
                    btn_roi = [530, max(248, cur_ty - 16), 160, 100]
                    btn_hits = _collect_ocr_boxes(context, cur_img, "购买", btn_roi)
                    if btn_hits:
                        bx, by, bw, bh, _ = btn_hits[0]
                        controller.post_click(bx + bw // 2, by + bh // 2).wait()
                    else:
                        controller.post_click(610, min(835, cur_ty + 30)).wait()
                    time.sleep(1.1)

                    ok = self._execute_batch_buy_modal(
                        context,
                        controller,
                        spec=spec,
                        batch_qty=batch_qty,
                    )
                    if not ok:
                        break
                    item_bought += batch_qty

                if item_bought > 0:
                    total_bought += item_bought
                    details.append(f"{spec.name}+{item_bought}")

            # 恢复滚回顶部，方便后续购买祝福和截屏审阅
            if scrolled_down:
                self._scroll_prep_list(controller, to_bottom=False)
            return total_bought, details

        @staticmethod
        def _execute_batch_buy_modal(
            context: Any,
            controller: Any,
            *,
            spec: EndlessSupplySpec,
            batch_qty: int,
        ) -> bool:
            """在「批量购买」弹窗中核对道具名、按需切换数量(10或1)并完成购买（钻石道具强制双帧护栏）。"""
            controller.post_screencap().wait()
            modal_img = controller.cached_image
            ctx_texts, _ = ocr_region_texts(context, modal_img, [120, 385, 480, 265])
            ctx_merged = "".join(ctx_texts)
            if "批量购买" not in ctx_merged or spec.name not in ctx_merged:
                # 兜底关闭未知弹窗，避免误买错道具
                controller.post_click(653, 412).wait()
                time.sleep(0.7)
                return False

            # 默认打开是 10 个；若计划买 1 个则点击左侧「-10」(253, 678) 降至 1
            if batch_qty == 1:
                controller.post_click(253, 678).wait()
                time.sleep(0.6)
                controller.post_screencap().wait()
                qty_texts, _ = ocr_region_texts(context, controller.cached_image, [295, 650, 130, 56])
                qty_nums = extract_integers(" ".join(qty_texts))
                if qty_nums != [1]:
                    controller.post_click(653, 412).wait()
                    time.sleep(0.7)
                    return False

            expected_price = spec.unit_cost * batch_qty
            if spec.is_diamond:
                ok, cost, reason = execute_guarded_purchase(
                    context,
                    action_kind="endless_supply",
                    allowed_costs=[expected_price],
                    required_keywords=["批量购买", spec.name],
                    context_roi=[120, 385, 480, 265],
                    price_roi=[235, 755, 250, 90],
                    buy_target=[360, 800],
                    min_confidence=0.85,
                    controller=controller,
                )
                if not ok:
                    SESSION.add_note(f"战前钻石道具 [{spec.name}] 双帧护栏拦截：{reason}")
                    controller.post_click(653, 412).wait()
                    time.sleep(0.7)
                    return False
                logger.info("已通过双帧护栏购买战前道具 %s x%d（-%d 钻）", spec.name, batch_qty, cost)
            else:
                # 金币批量购买：复核价格再点黄色按钮 (360, 800)
                controller.post_screencap().wait()
                price_texts, _ = ocr_region_texts(context, controller.cached_image, [235, 755, 250, 90])
                price_nums = extract_integers(" ".join(price_texts))
                if not price_nums or expected_price not in price_nums:
                    controller.post_click(653, 412).wait()
                    time.sleep(0.7)
                    return False
                controller.post_click(360, 800).wait()
                time.sleep(1.0)

            # 若「批量购买」弹窗未自动关闭，点击右上角蓝 X (653, 412)
            for _ in range(2):
                if stop_requested():
                    break
                controller.post_screencap().wait()
                chk_texts, _ = ocr_region_texts(context, controller.cached_image, [200, 385, 320, 75])
                if "批量购买" not in "".join(chk_texts):
                    break
                controller.post_click(653, 412).wait()
                time.sleep(0.6)
            return True

        @staticmethod
        def _buy_blessing_if_needed(context: Any, controller: Any) -> bool:
            """在「战前准备」顶部购买 1 次「祝福」（金币 300，底部已有生效祝福条时跳过）。"""
            controller.post_screencap().wait()
            img = controller.cached_image
            if has_active_blessing_banner_bgr(img):
                logger.info("战前准备底部已存在生效中的祝福增益条，无需重复购买")
                return False
            row_texts, _ = ocr_region_texts(context, img, [145, 250, 410, 125])
            merged = "".join(row_texts)
            if "祝福" not in merged:
                return False

            btn_hits = _collect_ocr_boxes(context, img, "购买", [530, 260, 160, 105])
            if btn_hits:
                bx, by, bw, bh, _ = btn_hits[0]
                controller.post_click(bx + bw // 2, by + bh // 2).wait()
            else:
                controller.post_click(610, 316).wait()
            time.sleep(1.0)
            return True

        @staticmethod
        def _ensure_at_endless_ranking(context: Any, controller: Any) -> bool:
            for _ in range(7):
                if stop_requested():
                    break
                controller.post_screencap().wait()
                img = controller.cached_image
                hdr, _ = ocr_region_texts(context, img, [180, 140, 360, 80])
                merged = "".join(hdr)
                if "无尽排行" in merged:
                    return True
                # 若误在世界竞赛/选择机友/战前准备，直接返回到无尽排行
                if any(k in merged for k in ("世界竞赛", "战前准备", "选择机友")):
                    if "闪击" in merged:
                        if _click_ocr(context, controller, "^继\\s*续$|^领\\s*取$|知道了", [100, 660, 560, 520], wait_s=1.0):
                            continue
                        controller.post_click(360, 1120).wait()
                        time.sleep(1.0)
                        continue
                    _click_ocr(context, controller, "返\\s*回", [540, 1170, 180, 110], wait_s=1.1)
                    continue
                body_e, _ = ocr_region_texts(context, img, [60, 320, 600, 360])
                if screen_has_spend_risk(body_e, image=img):
                    _click_ocr(context, controller, "取\\s*消", [60, 640, 320, 220], wait_s=0.8)
                    return False
                if _click_ocr(context, controller, "稍后参与|^领\\s*取$|^继\\s*续$|知道了", [100, 660, 560, 520], wait_s=0.9):
                    continue
                conf_e = _collect_ocr_boxes(context, img, "^确\\s*定$|^确\\s*认$", [100, 660, 560, 520])
                if conf_e:
                    all_btns_e = _collect_ocr_boxes(context, img, "^取\\s*消$|^确\\s*定$|^确\\s*认$", [60, 620, 600, 320])
                    if is_modal_safe_to_confirm(body_e, image=img, all_boxes=all_btns_e):
                        cx, cy, cw, ch, _ = conf_e[0]
                        controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                        time.sleep(0.9)
                        continue
                time.sleep(0.6)
            return False

        @staticmethod
        def _clear_post_match_popups(context: Any, controller: Any) -> None:
            for _ in range(12):
                if stop_requested():
                    break
                if LtSweepPlannerAction is not None:
                    if LtSweepPlannerAction._handle_backpack_full_if_present(context, controller):
                        continue
                controller.post_screencap().wait()
                img = controller.cached_image
                hdr, _ = ocr_region_texts(context, img, [180, 140, 360, 80])
                merged_hdr = "".join(hdr)
                if "无尽排行" in merged_hdr:
                    return
                # 清理批量购买/预设方案残留弹窗
                modal_chk, _ = ocr_region_texts(context, img, [180, 130, 360, 340])
                modal_merged = "".join(modal_chk)
                if "批量购买" in modal_merged:
                    controller.post_click(653, 412).wait()
                    time.sleep(0.7)
                    continue
                if "预设方案" in modal_merged:
                    controller.post_click(653, 162).wait()
                    time.sleep(0.7)
                    continue
                # 若停在「是否继续闪击」弹窗，清理阶段只能点「取消」，绝不能在退出时误点「确认」把战斗拉起来！
                mid_check, _ = ocr_region_texts(context, img, [60, 320, 600, 360])
                if any(k in "".join(mid_check) for k in ("继续闪击", "尚未购买祝福", "道具数量不足")):
                    if _click_ocr(context, controller, "取\\s*消", [60, 640, 320, 220], wait_s=0.9):
                        continue
                if screen_has_spend_risk(mid_check, image=img):
                    _click_ocr(context, controller, "取\\s*消", [60, 640, 320, 220], wait_s=0.9)
                    break
                if _click_ocr(
                    context,
                    controller,
                    "^继\\s*续$|^领\\s*取$|领取奖励|知道了|稍后参与",
                    [100, 660, 560, 520],
                    wait_s=0.9,
                ):
                    continue
                conf_c = _collect_ocr_boxes(context, img, "^确\\s*定$|^确\\s*认$", [100, 660, 560, 520])
                if conf_c:
                    all_btns_c = _collect_ocr_boxes(context, img, "^取\\s*消$|^确\\s*定$|^确\\s*认$", [60, 620, 600, 320])
                    if is_modal_safe_to_confirm(mid_check, image=img, all_boxes=all_btns_c):
                        cx, cy, cw, ch, _ = conf_c[0]
                        controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                        time.sleep(0.9)
                        continue
                    break
                if "闪击" in merged_hdr:
                    controller.post_click(360, 1120).wait()
                    time.sleep(1.1)
                    continue
                mid, _ = ocr_region_texts(context, img, [80, 220, 560, 680])
                if any(k in "".join(mid) for k in ("CONGRATULATIONS", "恭喜获得", "闪击完成", "战斗胜利", "战斗失败", "结算", "本次得分")):
                    controller.post_click(360, 1120).wait()
                    time.sleep(0.9)
                    continue
                if any(k in merged_hdr for k in ("战前准备", "选择机友", "世界竞赛")):
                    _click_ocr(context, controller, "返\\s*回", [540, 1170, 180, 110], wait_s=1.0)
                    continue
                break

except ImportError:  # pragma: no cover
    LtEndlessDirectorAction = None  # type: ignore[assignment]

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Sequence

import numpy as np

from agent.actions.session_reporter import capture_task_evidence_image
from agent.actions.warehouse_clean import _close_modal_until_gone, _run_exp_synthesis_dialog
from agent.core.ocr_utils import parse_remaining_count, parse_ticket_count
from agent.core.runtime_state import SESSION
from agent.core.stop import stop_requested
from agent.recognitions.diamond_price_reco import ocr_region_texts

logger = logging.getLogger(__name__)

# 活动关卡固定三张卡片区域（720x1280 实测：A_event_stages_720x1280.png）
# (名称, 状态栏ROI, 橙色扫荡按钮ROI)
EVENT_STAGE_CARDS: tuple[tuple[str, list[int], list[int]], ...] = (
    ("陨石陷阱", [15, 410, 415, 80], [420, 418, 138, 68]),
    ("激光迷宫", [15, 740, 415, 80], [420, 748, 138, 68]),
    ("导弹猎场", [15, 1070, 415, 80], [420, 1078, 138, 68]),
)

# BOSS 模式四个空间站（720x1280 实测：B_boss_mode_720x1280.png）
# (显示名, OCR 容错正则, 兜底点击中心)
BOSS_STATIONS: tuple[tuple[str, str, tuple[int, int]], ...] = (
    ("天马座空间站", "天[马乌]座", (217, 894)),
    ("天龙座空间站", "天龙座", (220, 466)),
    ("白鸟座空间站", "[白日自][鸟乌]座", (565, 621)),
    ("仙女座空间站", "仙女座", (555, 1034)),
)


@dataclass(frozen=True)
class SweepCardStatus:
    title: str
    remaining: int | None
    locked_or_unstarred: bool
    exhausted: bool

    @property
    def actionable(self) -> bool:
        if self.locked_or_unstarred or self.exhausted:
            return False
        return self.remaining is not None and self.remaining > 0


def classify_sweep_card_text(text: str) -> SweepCardStatus:
    """根据扫荡卡片 OCR 文本判定是否仍可扫荡。"""
    normalized = (text or "").strip()
    locked = any(k in normalized for k in ("未达三星", "未解锁", "暂未开启", "关闭时间", "已关闭"))
    remaining = parse_remaining_count(normalized)
    exhausted = remaining == 0 or any(k in normalized for k in ("次数用尽", "已完成", "今日已满"))
    return SweepCardStatus(
        title=normalized[:30],
        remaining=remaining,
        locked_or_unstarred=locked,
        exhausted=exhausted,
    )


def classify_boss_tier(header_text: str, remaining_text: str = "") -> str:
    """识别 BOSS 难度档位：仅最高两档（噩梦 / 极难）允许扫荡，其余低档一律跳过。

    - 噩梦（最高档）：每周剩余 1 次，标题含「噩梦/恶梦」或状态栏含「本周剩余」；
    - 极难（次高档）：每日可扫 3 次，标题含「极难」；
    - 低档（困难 / 普通 / 简单）或未识别出高档 -> 返回 'low'，跳过不消耗门票。
    """
    hdr = (header_text or "").replace(" ", "")
    rem = (remaining_text or "").replace(" ", "")
    if "噩梦" in hdr or "恶梦" in hdr or "本周剩余" in rem:
        return "nightmare"
    if "极难" in hdr:
        return "extreme"
    return "low"


def is_orange_button_active_bgr(image_bgr: Any, roi: Sequence[int]) -> bool:
    """判断橙色/黄色扫荡按钮是否处于可点击亮色状态（区别于灰化禁用状态）。"""
    if not isinstance(image_bgr, np.ndarray) or image_bgr.ndim != 3:
        return True
    x, y, w, h = [int(v) for v in roi]
    crop = image_bgr[max(0, y) : y + h, max(0, x) : x + w]
    if crop.size == 0:
        return True
    b = crop[:, :, 0].astype(np.float32)
    r = crop[:, :, 2].astype(np.float32)
    # 亮橙/亮黄按钮 R 通道显著大于 B 通道；灰化禁用按钮 R≈G≈B
    warm_mask = (r > 150.0) & ((r - b) > 55.0)
    return (float(np.count_nonzero(warm_mask)) / float(warm_mask.size)) >= 0.12


def _collect_ocr_boxes(
    context: Any,
    image: Any,
    expected: str,
    roi: list[int],
) -> list[tuple[int, int, int, int, str]]:
    detail = context.run_recognition(
        "Helper_OcrRegion",
        image,
        pipeline_override={
            "Helper_OcrRegion": {
                "recognition": "OCR",
                "expected": expected,
                "roi": roi,
            }
        },
    )
    if not detail or not getattr(detail, "hit", False):
        return []
    results = getattr(detail, "filtered_results", None) or getattr(detail, "all_results", None)
    if not results:
        best = getattr(detail, "best_result", None)
        results = [best] if best is not None else []
    boxes: list[tuple[int, int, int, int, str]] = []
    for item in results:
        box = getattr(item, "box", None)
        if not box or len(box) != 4:
            continue
        x, y, w, h = [int(v) for v in box]
        txt = str(getattr(item, "text", "") or "").strip()
        boxes.append((x, y, w, h, txt))
    boxes.sort(key=lambda item: (item[1], item[0]))
    return boxes


try:
    from maa.agent.agent_server import AgentServer
    from maa.context import Context
    from maa.custom_action import CustomAction

    @AgentServer.custom_action("LtSweepPlannerAction")
    class LtSweepPlannerAction(CustomAction):
        """动态列表扫荡调度器：支持英雄全部材料、三大活动关卡与 BOSS 剩余次数核对。"""

        def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
            param = json.loads(argv.custom_action_param or "{}") or {}
            mode = str(param.get("mode", "hero_all_materials"))
            max_scroll_pages = int(param.get("max_scroll_pages", 10))
            claim_double = bool(param.get("claim_double", True))
            controller = context.tasker.controller

            if mode == "hero_all_materials":
                self._run_dynamic_list_sweep(
                    context,
                    controller,
                    max_scroll_pages=max_scroll_pages,
                    claim_double=claim_double,
                )
            elif mode == "event_stages":
                stages = [str(s) for s in param.get("stages", ["陨石陷阱", "激光迷宫", "导弹猎场"])]
                self._run_event_stages(context, controller, stages)
            elif mode=="boss_targets":
                from agent.actions.boss_daily import configure_stations
                return configure_stations(context,param.get("station_targets"))
            elif mode in ("boss_mode", "boss_quote") and (
                SESSION.run_id.startswith("daily_stamina_") or SESSION.config.diamond_budget >= 50
            ):
                from agent.actions.boss_daily import run_boss
                return run_boss(context, param.get("station_targets"), resume=mode=="boss_quote")
            elif mode == "boss_mode":
                self._run_boss_sweep(context, controller)
            else:
                SESSION.add_note(f"扫荡模式 {mode} 暂未配置自定义关卡映射")
            return True

        def _run_dynamic_list_sweep(
            self,
            context: Any,
            controller: Any,
            *,
            max_scroll_pages: int,
            claim_double: bool,
        ) -> None:
            swept = pages = 0
            transient_retries = 0
            previous_page = None
            terminal = "incomplete"
            reason = "达到本轮遍历上限"
            while swept < 60 and not stop_requested():
                status = self._dismiss_sweep_result_overlay(context, controller, claim_double=claim_double)
                if status == "no_stamina":
                    reason = "体力不足"
                    break
                if status == "blocked":
                    if transient_retries < 2:
                        transient_retries += 1
                        time.sleep(0.8)
                        continue
                    reason = "弹窗仍遮挡快速扫荡"
                    break
                controller.post_screencap().wait()
                image = controller.cached_image
                title = _collect_ocr_boxes(context, image, "快速扫荡", [190, 75, 340, 105])
                if not title:
                    if transient_retries < 2:
                        transient_retries += 1
                        self._dismiss_sweep_result_overlay(context, controller, claim_double=claim_double)
                        time.sleep(0.7)
                        continue
                    reason = "未能确认快速扫荡列表"
                    break
                buttons = _collect_ocr_boxes(context, image, "扫荡", [465, 340, 225, 740])
                for bx, by, bw, bh, _ in buttons:
                    if by + bh > 1075:
                        continue
                    rem_roi = [460, max(280, by - 78), 235, 76]
                    counts, _ = ocr_region_texts(context, image, rem_roi)
                    card = classify_sweep_card_text(" ".join(counts))
                    if card.locked_or_unstarred or card.exhausted:
                        continue
                    if not is_orange_button_active_bgr(image, [bx, by, max(bw, 90), max(bh, 45)]):
                        continue
                    if stop_requested():
                        return
                    row_roi = [55, max(260, by - 110), 400, 110]
                    names, _ = ocr_region_texts(context, image, row_roi)
                    row_stage = re.search(r"第\s*(\d+)\s*关", "".join(names))
                    controller.post_click(bx + bw // 2, by + bh // 2).wait()
                    time.sleep(1.1)
                    status = self._dismiss_sweep_result_overlay(context, controller, claim_double=claim_double)
                    if status == "backpack_full":
                        break
                    if status == "ok" and row_stage and card.remaining is not None:
                        controller.post_screencap().wait()
                        frame = controller.cached_image
                        names, _ = ocr_region_texts(context, frame, row_roi)
                        same_stage = re.search(r"第\s*(\d+)\s*关", "".join(names))
                        updated, _ = ocr_region_texts(context, frame, rem_roi)
                        left = parse_remaining_count(" ".join(updated))
                        if same_stage and row_stage[1] == same_stage[1] and left == card.remaining - 1:
                            status = "swept"
                    if status == "swept":
                        swept += 1
                        transient_retries = 0
                        SESSION.update_task_evidence("sweep_hero_and_levels", metrics={"英雄扫荡次数": swept})
                        previous_page = None
                        break
                    if status != "no_stamina" and transient_retries < 2:
                        # 刚刚点扫荡瞬间被突发的赛事邀请/奖励弹窗打断并已清掉，回到列表顶层重新核对继续扫
                        transient_retries += 1
                        status = "retry"
                        break
                    reason = {"no_stamina": "体力不足", "blocked": "弹窗遮挡"}.get(status, "未确认扫荡结算")
                    break
                else:
                    rows, _ = ocr_region_texts(context, image, [50, 300, 414, 748])
                    stages = tuple(re.findall(r"第\s*(\d+)\s*关", "".join(rows)))
                    if not stages:
                        reason = "关卡列表无法辨认"
                        break
                    if previous_page == stages:
                        terminal = "completed" if swept else "skipped"
                        reason = "列表已到底，可扫关卡已检查"
                        break
                    if pages >= max_scroll_pages:
                        break
                    previous_page = stages
                    controller.post_swipe(360, 960, 360, 420, 480).wait()
                    time.sleep(.7)
                    pages += 1
                    continue
                if status not in ("swept", "backpack_full", "retry"):
                    break

            message = f"英雄材料扫荡 {swept} 次；{reason}"
            evidence = capture_task_evidence_image(controller, "sweep_hero_and_levels", "list_done")
            SESSION.update_task_evidence(
                "sweep_hero_and_levels", status=terminal, message=message,
                metrics={"英雄扫荡次数": swept, "翻页次数": pages}, evidence_image=evidence,
            )
            if not stop_requested():
                _close_modal_until_gone(context, controller, "快速扫荡", [200, 80, 320, 85], (654, 140))

        def _run_event_stages(
            self,
            context: Any,
            controller: Any,
            stages: list[str],
        ) -> None:
            requested = set(stages)
            summary: list[str] = []
            stop_all = False

            for name, status_roi, sweep_roi in EVENT_STAGE_CARDS:
                if stop_requested():
                    break
                if requested and name not in requested:
                    continue
                if stop_all:
                    break

                stage_sweeps = 0
                for _ in range(6):
                    if stop_requested():
                        break
                    pre_status = self._dismiss_sweep_result_overlay(
                        context, controller, claim_double=False
                    )
                    if pre_status == "no_stamina":
                        stop_all = True
                        break

                    controller.post_screencap().wait()
                    image = controller.cached_image
                    status_texts, _ = ocr_region_texts(context, image, status_roi)
                    merged = " ".join(status_texts)
                    if any(k in merged for k in ("关闭时间", "未开启", "已关闭")):
                        summary.append(f"{name}:今日关闭")
                        break

                    remaining = parse_remaining_count(merged)
                    if remaining is None or remaining <= 0:
                        break
                    if not is_orange_button_active_bgr(image, sweep_roi):
                        summary.append(f"{name}:未满足扫荡条件")
                        break

                    sx, sy, sw, sh = sweep_roi
                    controller.post_click(sx + sw // 2, sy + sh // 2).wait()
                    time.sleep(1.2)

                    # 活动关卡点击「扫荡」后会弹出「扫荡-陨石陷阱 / 扫荡需要花费: ⚡120 / [扫 荡]」多倍扫荡弹窗
                    controller.post_screencap().wait()
                    modal_img = controller.cached_image
                    modal_hdr, _ = ocr_region_texts(context, modal_img, [80, 230, 560, 670])
                    modal_merged = "".join(modal_hdr)
                    if any(k in modal_merged for k in ("扫荡需要花费", "扫荡-", "当前活动关卡", "还可挑战")):
                        # 安全防线：若弹窗成本出现钻石/购买字样，立刻取消绝不扣钻
                        if any(k in modal_merged for k in ("钻石", "购买")):
                            controller.post_click(654, 270).wait()
                            time.sleep(0.7)
                            break
                        modal_btn = _collect_ocr_boxes(context, modal_img, "扫\\s*荡", [180, 885, 360, 120])
                        if modal_btn:
                            mx, my, mw, mh, _ = modal_btn[0]
                            controller.post_click(mx + mw // 2, my + mh // 2).wait()
                        else:
                            controller.post_click(360, 945).wait()
                        time.sleep(1.5)

                    status = self._dismiss_sweep_result_overlay(
                        context, controller, claim_double=False
                    )
                    if status == "no_stamina":
                        stop_all = True
                        break
                    if status == "backpack_full":
                        continue

                    # 等待扫荡结算淡出动画完全结束后再核对剩余次数与按钮亮色
                    time.sleep(0.7)
                    controller.post_screencap().wait()
                    after_texts, _ = ocr_region_texts(context, controller.cached_image, status_roi)
                    after_rem = parse_remaining_count(" ".join(after_texts))
                    if after_rem is not None and after_rem < remaining:
                        stage_sweeps += (remaining - after_rem)
                    else:
                        # 再补一次遮罩清理后复核
                        self._dismiss_sweep_result_overlay(context, controller, claim_double=False)
                        time.sleep(0.6)
                        controller.post_screencap().wait()
                        after_texts2, _ = ocr_region_texts(context, controller.cached_image, status_roi)
                        after_rem2 = parse_remaining_count(" ".join(after_texts2))
                        if after_rem2 is not None and after_rem2 < remaining:
                            stage_sweeps += (remaining - after_rem2)
                        else:
                            # 关闭可能残留的扫荡弹窗以免遮挡下方活动卡片
                            cls_hit = context.run_recognition("Popup_CloseX", controller.cached_image)
                            if cls_hit and getattr(cls_hit, "hit", False) and getattr(cls_hit, "box", None):
                                cx, cy, cw, ch = cls_hit.box
                                controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                                time.sleep(0.7)
                            break

                if stage_sweeps > 0:
                    summary.append(f"{name}:{stage_sweeps}次")

            total_event_sweeps = sum(
                int(item.split(":")[1].rstrip("次"))
                for item in summary
                if item.endswith("次")
            )
            ev_img = capture_task_evidence_image(controller, "sweep_events_and_boss", "events")
            event_msg = ", ".join(summary) if summary else "今日无可扫荡次数"
            SESSION.add_note(f"活动关卡扫荡完成：{event_msg}")
            SESSION.update_task_evidence(
                "sweep_events_and_boss",
                metrics={"活动关卡扫荡": total_event_sweeps},
                message=f"活动[{event_msg}]",
                evidence_image=ev_img,
            )

        def _run_boss_sweep(self, context: Any, controller: Any) -> None:
            controller.post_screencap().wait()
            image = controller.cached_image
            ticket_texts, _ = ocr_region_texts(context, image, [585, 200, 130, 52])
            tickets = parse_ticket_count(" ".join(ticket_texts))
            if tickets is not None and tickets <= 0:
                SESSION.add_note("BOSS 模式今日剩余门票为 0，已跳过")
                prev = SESSION.task_results.get("sweep_events_and_boss")
                prev_ev = int((prev.metrics if prev else {}).get("活动关卡扫荡", 0))
                prev_msg = prev.message if (prev and prev.message) else ""
                SESSION.update_task_evidence(
                    "sweep_events_and_boss",
                    metrics={"BOSS扫荡": 0},
                    status="completed" if prev_ev > 0 else "skipped",
                    message=(f"{prev_msg}｜" if prev_msg else "") + "BOSS门票已用尽(0张)",
                )
                return

            total_sweeps = 0
            swept_detail: list[str] = []

            for station_name, ocr_pattern, fallback_xy in BOSS_STATIONS:
                if stop_requested():
                    break
                # 在空间站总览页复核门票数（ROI 严格避开「每日凌晨0点重置」）
                controller.post_screencap().wait()
                map_img = controller.cached_image
                t_texts, _ = ocr_region_texts(context, map_img, [585, 200, 130, 52])
                cur_tickets = parse_ticket_count(" ".join(t_texts))
                if cur_tickets is not None and cur_tickets <= 0:
                    break

                # 进入该空间站
                hits = _collect_ocr_boxes(context, map_img, ocr_pattern, [20, 260, 680, 860])
                if hits:
                    hx, hy, hw, hh, _ = hits[0]
                    controller.post_click(hx + hw // 2, hy + hh // 2).wait()
                else:
                    controller.post_click(fallback_xy[0], fallback_xy[1]).wait()
                time.sleep(1.2)

                station_sweeps = 0
                seen_boss_headers: set[str] = set()
                seen_high_tiers: set[str] = set()
                # 默认从「简单」进入，向左切可环形直达最高档「噩梦」（每周1次）再到次高档「极难」（每日扫荡）；
                # 若左切未翻页则自动改向右切兜底，严格跳过困难/普通/简单低档。
                step_direction = "left"
                last_hdr = ""
                for boss_idx in range(6):
                    if stop_requested():
                        break
                    if boss_idx > 0:
                        arrow_x = 35 if step_direction == "left" else 685
                        controller.post_click(arrow_x, 560).wait()
                        time.sleep(0.95)

                    controller.post_screencap().wait()
                    peek_img = controller.cached_image
                    hdr_texts, _ = ocr_region_texts(context, peek_img, [15, 180, 520, 85])
                    wk_peek_texts, _ = ocr_region_texts(context, peek_img, [420, 885, 290, 80])
                    hdr_merged = "".join(hdr_texts)
                    wk_merged = " ".join(wk_peek_texts)

                    if boss_idx > 0 and hdr_merged and hdr_merged == last_hdr:
                        if step_direction == "left":
                            step_direction = "right"
                            controller.post_click(685, 560).wait()
                            time.sleep(0.95)
                            controller.post_screencap().wait()
                            peek_img = controller.cached_image
                            hdr_texts, _ = ocr_region_texts(context, peek_img, [15, 180, 520, 85])
                            wk_peek_texts, _ = ocr_region_texts(context, peek_img, [420, 885, 290, 80])
                            hdr_merged = "".join(hdr_texts)
                            wk_merged = " ".join(wk_peek_texts)
                        else:
                            break
                    last_hdr = hdr_merged

                    if hdr_merged and hdr_merged in seen_boss_headers:
                        if len(seen_high_tiers) >= 2 or boss_idx >= 4:
                            break
                        continue
                    if hdr_merged:
                        seen_boss_headers.add(hdr_merged)

                    tier = classify_boss_tier(hdr_merged, wk_merged)
                    if tier == "low":
                        logger.info(
                            "BOSS %s 当前档位 [%s] 非最高两档（噩梦/极难），跳过不耗门票",
                            station_name,
                            hdr_merged or "未知",
                        )
                        continue
                    seen_high_tiers.add(tier)

                    stalled_tries = 0
                    for _ in range(5):
                        if stop_requested():
                            break
                        pre_status = self._dismiss_sweep_result_overlay(
                            context, controller, claim_double=False
                        )
                        if pre_status == "no_stamina":
                            break

                        controller.post_screencap().wait()
                        detail_img = controller.cached_image
                        dt_texts, _ = ocr_region_texts(context, detail_img, [585, 255, 130, 50])
                        cur_tickets = parse_ticket_count(" ".join(dt_texts))
                        # 严格防扣钻：必须明确识别到剩余免费门票 > 0 才允许扫荡，绝不在未知或 0 票时点扫荡！
                        if cur_tickets is None or cur_tickets <= 0:
                            break

                        wk_texts, _ = ocr_region_texts(context, detail_img, [420, 885, 290, 80])
                        weekly_rem = parse_remaining_count(" ".join(wk_texts))
                        if weekly_rem is not None and weekly_rem <= 0:
                            break

                        sweep_roi = [155, 1145, 205, 85]
                        sweep_hits = _collect_ocr_boxes(context, detail_img, "扫荡", sweep_roi)
                        if not sweep_hits or not is_orange_button_active_bgr(detail_img, sweep_roi):
                            break

                        sx, sy, sw, sh, _ = sweep_hits[0]
                        controller.post_click(sx + sw // 2, sy + sh // 2).wait()
                        time.sleep(1.2)

                        # 极难/困难/普通 BOSS 会弹出「扫荡-<BOSS名> / 扫荡 N 次 / 扫荡需要花费」多倍扫荡框：
                        # 关键安全护栏：游戏会默认把 N 填满至今日挑战上限（如 6 次），若 N > 当前免费门票 cur_tickets，
                        # 超出部分会自动扣钻石！必须先把次数减到 <= cur_tickets 才允许点「扫 荡」！
                        controller.post_screencap().wait()
                        modal_img = controller.cached_image
                        modal_hdr, _ = ocr_region_texts(context, modal_img, [80, 230, 560, 670])
                        modal_merged = "".join(modal_hdr)
                        if any(k in modal_merged for k in ("扫荡需要花费", "扫荡-", "还可挑战")):
                            safe_to_sweep = self._clamp_boss_modal_to_free_tickets(
                                context, controller, max_free_tickets=cur_tickets
                            )
                            if not safe_to_sweep:
                                SESSION.add_note(
                                    f"BOSS 扫荡防扣钻拦截：未能确认扫荡次数 <= 免费门票({cur_tickets})，已取消"
                                )
                                break
                            controller.post_screencap().wait()
                            modal_img = controller.cached_image
                            modal_btn = _collect_ocr_boxes(context, modal_img, "扫\\s*荡", [180, 885, 360, 120])
                            if modal_btn:
                                mx, my, mw, mh, _ = modal_btn[0]
                                controller.post_click(mx + mw // 2, my + mh // 2).wait()
                            else:
                                controller.post_click(360, 945).wait()
                            time.sleep(1.4)

                        status = self._dismiss_sweep_result_overlay(
                            context, controller, claim_double=False
                        )
                        if status == "backpack_full":
                            continue
                        if status == "no_stamina":
                            break

                        # 核对门票或剩余次数确实发生变化，防止死循环空点
                        controller.post_screencap().wait()
                        after_img = controller.cached_image
                        after_t_texts, _ = ocr_region_texts(context, after_img, [585, 255, 130, 50])
                        after_tickets = parse_ticket_count(" ".join(after_t_texts))
                        after_wk_texts, _ = ocr_region_texts(context, after_img, [420, 885, 290, 80])
                        after_weekly = parse_remaining_count(" ".join(after_wk_texts))

                        progressed = (
                            (cur_tickets is not None and after_tickets is not None and after_tickets < cur_tickets)
                            or (weekly_rem is not None and after_weekly is not None and after_weekly < weekly_rem)
                        )
                        if progressed:
                            station_sweeps += 1
                            total_sweeps += 1
                            stalled_tries = 0
                        else:
                            # 若点击扫荡后弹出了提示/选择弹窗（如右上角出现蓝 X 或取消按钮），安全关闭以免挡住返回
                            cls_hit = context.run_recognition(
                                "Popup_CloseX",
                                after_img,
                            )
                            if cls_hit and getattr(cls_hit, "hit", False) and getattr(cls_hit, "box", None):
                                cx, cy, cw, ch = cls_hit.box
                                controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                                time.sleep(0.7)
                            else:
                                cancel_hits = _collect_ocr_boxes(context, after_img, "取\\s*消", [80, 640, 290, 180])
                                if cancel_hits:
                                    cx, cy, cw, ch, _ = cancel_hits[0]
                                    controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                                    time.sleep(0.7)
                            stalled_tries += 1
                            if stalled_tries >= 2:
                                break

                    if cur_tickets is not None and cur_tickets <= 0:
                        break
                    if len(seen_high_tiers) >= 2:
                        break

                if station_sweeps > 0:
                    swept_detail.append(f"{station_name[:3]}:{station_sweeps}次")

                # 确保真正返回 BOSS 四站总览（看到「超限模式」按钮为止，先关任何残留弹窗蓝 X）
                for _ in range(5):
                    if stop_requested():
                        break
                    controller.post_screencap().wait()
                    chk_img = controller.cached_image
                    if _collect_ocr_boxes(context, chk_img, "超限模式", [160, 1130, 400, 120]):
                        break
                    cls_hit = context.run_recognition("Popup_CloseX", chk_img)
                    if cls_hit and getattr(cls_hit, "hit", False) and getattr(cls_hit, "box", None):
                        cx, cy, cw, ch = cls_hit.box
                        controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                        time.sleep(0.7)
                        continue
                    cancel_hits = _collect_ocr_boxes(context, chk_img, "取\\s*消", [80, 640, 290, 180])
                    if cancel_hits:
                        cx, cy, cw, ch, _ = cancel_hits[0]
                        controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                        time.sleep(0.7)
                        continue
                    back_hits = _collect_ocr_boxes(context, chk_img, "返\\s*回", [540, 1170, 180, 110])
                    if back_hits:
                        bx, by, bw, bh, _ = back_hits[0]
                        controller.post_click(bx + bw // 2, by + bh // 2).wait()
                    else:
                        controller.post_click(630, 1225).wait()
                    time.sleep(1.1)

                if cur_tickets is not None and cur_tickets <= 0:
                    break

            boss_msg = (
                f"BOSS扫荡 {total_sweeps} 次"
                + (f"（{', '.join(swept_detail)}）" if swept_detail else "")
            )
            SESSION.add_note(f"BOSS 模式扫荡完成：{boss_msg}")
            prev = SESSION.task_results.get("sweep_events_and_boss")
            prev_ev = int((prev.metrics if prev else {}).get("活动关卡扫荡", 0))
            prev_msg = prev.message if (prev and prev.message) else ""
            SESSION.update_task_evidence(
                "sweep_events_and_boss",
                metrics={"BOSS扫荡": total_sweeps},
                status="completed" if (prev_ev + total_sweeps) > 0 else "skipped",
                message=(f"{prev_msg}｜" if prev_msg else "") + boss_msg,
            )

        @staticmethod
        def _clamp_boss_modal_to_free_tickets(
            context: Any,
            controller: Any,
            *,
            max_free_tickets: int,
        ) -> bool:
            """在 BOSS 多倍扫荡弹窗中，确保选择的「扫荡 N 次」绝不超过免费门票数，避免溢出部分扣钻。"""
            import re

            for _ in range(12):
                if stop_requested():
                    break
                controller.post_screencap().wait()
                img = controller.cached_image
                # 读取中间「扫荡 N 次」文字（实测 G3_boss_modal_720x1280.png: [240, 725, 240, 65]）
                cnt_texts, _ = ocr_region_texts(context, img, [235, 720, 250, 75])
                cnt_merged = "".join(cnt_texts)
                m = re.search(r"(\d{1,2})\s*次", cnt_merged)
                selected = int(m.group(1)) if m else None

                # 读取下方成本栏「扫荡需要花费:...」（[80, 820, 560, 68]）
                cost_texts, _ = ocr_region_texts(context, img, [80, 820, 560, 68])
                cost_merged = "".join(cost_texts)
                has_diamond_text = any(k in cost_merged for k in ("钻石", "购买"))

                if selected is not None and 1 <= selected <= max_free_tickets and not has_diamond_text:
                    return True

                if selected is not None and selected > max_free_tickets:
                    # 点击左侧蓝色减号 `-`（实测 G3_boss_modal_720x1280.png 位于 (226, 761)）
                    controller.post_click(226, 761).wait()
                    time.sleep(0.45)
                    continue

                # 无法读清次数或存在未知钻石成本 -> 安全关闭弹窗
                break

            # 关闭 BOSS 扫荡弹窗（右上角蓝 X 位于 (654, 270)）
            controller.post_click(654, 270).wait()
            time.sleep(0.7)
            return False

        @staticmethod
        def _handle_backpack_full_if_present(context: Any, controller: Any) -> bool:
            controller.post_screencap().wait()
            image = controller.cached_image
            full = context.run_recognition(
                "Helper_OcrRegion",
                image,
                pipeline_override={
                    "Helper_OcrRegion": {
                        "recognition": "OCR",
                        "expected": "背包已满|需要清理背包",
                        "roi": [120, 140, 480, 320],
                    }
                },
            )
            if full and getattr(full, "hit", False):
                controller.post_click(520, 934).wait()
                time.sleep(1.0)
                cnt = _run_exp_synthesis_dialog(context, controller)
                _close_modal_until_gone(
                    context, controller, "背包已满|需要清理背包", [120, 140, 480, 320], (654, 181)
                )
                SESSION.add_note(f"扫荡中遇满包，已自动经验合成 {cnt} 轮并继续")
                return True
            return False

        @classmethod
        def _dismiss_sweep_result_overlay(
            cls,
            context: Any,
            controller: Any,
            *,
            claim_double: bool,
        ) -> str:
            """清理扫荡后弹出的「扫荡完成 / 双倍奖励 / 恭喜获得 / 满包 / 体力不足」遮罩。"""
            saw_reward = False
            for _ in range(7):
                if stop_requested():
                    return "blocked"
                if cls._handle_backpack_full_if_present(context, controller):
                    return "backpack_full"

                controller.post_screencap().wait()
                image = controller.cached_image

                # 检查突发赛事海报（「无尽限时小组赛 / 无尽争霸赛」）：兼容滑入动画与右上角白 × 关闭，绝不一帧漏读就判死刑
                invite = _collect_ocr_boxes(
                    context, image, "无尽限时小组赛|无尽争霸赛|随机匹配另外49名玩家", [40, 185, 640, 860]
                )
                if invite:
                    later = _collect_ocr_boxes(context, image, r"稍\s*后\s*参\s*与|稍后", [40, 960, 360, 280])
                    if later:
                        x, y, w, h, _ = later[0]
                        controller.post_click(x + w // 2, y + h // 2).wait()
                        time.sleep(.85)
                        continue
                    close_x = _collect_ocr_boxes(context, image, r"[xX×]", [610, 130, 100, 120])
                    if close_x:
                        x, y, w, h, _ = close_x[0]
                        controller.post_click(x + w // 2, y + h // 2).wait()
                        time.sleep(.85)
                        continue
                    # 按钮仍在动画渐显时先点左侧固定「稍后参与」安全坐标 (202, 1138)，绝不触碰右侧「立即参加」
                    controller.post_click(202, 1138).wait()
                    time.sleep(.85)
                    continue

                no_stamina = context.run_recognition(
                    "Helper_OcrRegion",
                    image,
                    pipeline_override={
                        "Helper_OcrRegion": {
                            "recognition": "OCR",
                            "expected": "体力不足|体力已用尽|体力不够",
                            "roi": [100, 260, 520, 460],
                        }
                    },
                )
                if no_stamina and getattr(no_stamina, "hit", False):
                    # 关闭提示框，不在这里擅自扣钻买体力
                    cancel = _collect_ocr_boxes(context, image, "取消|返回|知道了", [80, 620, 560, 400])
                    if cancel:
                        cx, cy, cw, ch, _ = cancel[0]
                        controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                    else:
                        controller.post_click(654, 181).wait()
                    time.sleep(0.7)
                    return "no_stamina"

                # 1) 优先领取「双倍奖励」（实测点击后遮罩仍在，必须继续循环点空白处关闭）
                if claim_double:
                    dbl = _collect_ocr_boxes(context, image, "双倍奖励|双倍", [200, 780, 320, 130])
                    if dbl:
                        saw_reward = True
                        dx, dy, dw, dh, _ = dbl[0]
                        controller.post_click(dx + dw // 2, dy + dh // 2).wait()
                        time.sleep(1.1 if SESSION.config.vip_no_ads else 3.5)
                        continue

                # 2) 处理常规弹窗确认按钮（先拦截任何含「钻石/购买/花费」的付费确认框，绝不误点确认扣钻！）
                body_texts, _ = ocr_region_texts(context, image, [80, 340, 560, 360])
                body_merged = "".join(body_texts)
                if any(k in body_merged for k in ("钻石", "购买", "花费", "消费", "充值")):
                    cancel = _collect_ocr_boxes(context, image, "取\\s*消|放弃|关闭", [60, 545, 320, 355])
                    if cancel:
                        cx, cy, cw, ch, _ = cancel[0]
                        controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                    else:
                        cls_hit = context.run_recognition("Popup_CloseX", image)
                        if cls_hit and getattr(cls_hit, "hit", False) and getattr(cls_hit, "box", None):
                            cx, cy, cw, ch = cls_hit.box
                            controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                        else:
                            controller.post_click(654, 270).wait()
                    time.sleep(0.8)
                    SESSION.add_note(f"扫荡弹窗防扣钻拦截：已取消付费确认框（{body_merged[:24]}）")
                    return "ok"

                confirm = _collect_ocr_boxes(
                    context, image, "^领\\s*取$|^确\\s*定$|^确\\s*认$|^继\\s*续$|知道了", [140, 660, 500, 480]
                )
                if confirm:
                    cx, cy, cw, ch, _ = confirm[0]
                    controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                    time.sleep(0.8)
                    continue

                # 3) 检测「扫荡完成 / CONGRATULATIONS / 增援特权 / 恭喜获得」全屏透明遮罩，点空白区彻底关掉
                # 兼容 PP-OCRv5 把发光艺术字「扫荡完成」识别为「扫流完成 / 狂蒜完成 / 扫蔬菜成」等变体
                overlay = context.run_recognition(
                    "Helper_OcrRegion",
                    image,
                    pipeline_override={
                        "Helper_OcrRegion": {
                            "recognition": "OCR",
                            "expected": "扫.{0,3}完成|流完成|蒜完成|CONGRATULATIONS|增援特权|额外掉落|恭喜获得|获得奖励|点击屏幕",
                            "roi": [40, 220, 640, 780],
                        }
                    },
                )
                if overlay and getattr(overlay, "hit", False):
                    receipt, _ = ocr_region_texts(context, image, [40, 220, 640, 780])
                    saw_reward |= bool(re.search(r"扫.{0,3}完成|流完成|蒜完成|CONGRATULATIONS|增援特权|额外掉落", "".join(receipt)))
                    # (360, 1080) 处于底部空白暗区，既不会点到任何「扫荡」按钮也不会点到右上角 X
                    controller.post_click(360, 1080).wait()
                    time.sleep(1.0)
                    continue

                return "swept" if saw_reward else "ok"
            return "blocked"

except ImportError:  # pragma: no cover
    LtSweepPlannerAction = None  # type: ignore[assignment]

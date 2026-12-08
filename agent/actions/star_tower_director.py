from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

import numpy as np

from agent.actions.combat_pilot import PilotConfig, run_single_battle
from agent.actions.session_reporter import capture_task_evidence_image
from agent.actions.sweep_planner import _collect_ocr_boxes
from agent.combat.dodge_planner import DodgeConfig
from agent.core.ocr_utils import extract_integers
from agent.core.runtime_state import SESSION
from agent.core.stop import stop_requested
from agent.core.ui_guards import get_controller, is_modal_safe_to_confirm, screen_has_spend_risk
from agent.recognitions.diamond_price_reco import ocr_region_texts

logger = logging.getLogger(__name__)

TASK = "challenge_star_tower"


def _is_star_tower_page(context: Any, img: Any) -> bool:
    top, _ = ocr_region_texts(context, img, [60, 190, 620, 320])
    bot, _ = ocr_region_texts(context, img, [20, 810, 680, 260])
    merged = "".join(top) + "".join(bot)
    return ("开始挑战" in merged or "START" in merged.upper()) and (
        "关卡特性" in merged or "逐星补给" in merged or "推荐战力" in merged or "阶" in merged
    )


def _read_star_tower_state(context: Any, img: Any) -> tuple[int | None, int | None]:
    """读取当前阶数（如 7阶 -> 7）与右上角逐星信标存量（如 ×94 -> 94）。"""
    floor_texts, _ = ocr_region_texts(context, img, [90, 330, 180, 100])
    floor = None
    for t in floor_texts:
        m = re.search(r"(\d+)\s*阶", t)
        if m:
            floor = int(m.group(1))
            break
    beacon_texts, _ = ocr_region_texts(context, img, [575, 110, 140, 60])
    beacons = None
    nums = extract_integers(" ".join(beacon_texts))
    if nums:
        beacons = nums[-1]
    return floor, beacons


def _has_beacon_red_dot_bgr(image_bgr: Any) -> bool:
    """检测中下方每日免费 ×5 逐星信标图标右上角是否存在红点（实测 b10_star_tower.jpg x∈[375,410], y∈[805,840]）。"""
    if not isinstance(image_bgr, np.ndarray) or image_bgr.ndim != 3:
        return False
    h, w = image_bgr.shape[:2]
    if h < 900 or w < 450:
        return False
    crop = image_bgr[802:844, 372:414].astype(np.float32)
    b, g, r = crop[:, :, 0], crop[:, :, 1], crop[:, :, 2]
    red_px = int(np.count_nonzero((r > 180.0) & (g < 85.0) & (b < 85.0) & ((r - g) > 105.0)))
    return red_px >= 18


def _dismiss_star_popups(context: Any, controller: Any, max_steps: int = 5) -> None:
    for _ in range(max_steps):
        if stop_requested():
            break
        controller.post_screencap().wait()
        img = controller.cached_image
        if _is_star_tower_page(context, img):
            return
        body, _ = ocr_region_texts(context, img, [60, 340, 600, 360])
        if screen_has_spend_risk(body, image=img):
            cancel = _collect_ocr_boxes(context, img, "取\\s*消", [60, 620, 320, 260])
            if cancel:
                cx, cy, cw, ch, _ = cancel[0]
                controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                time.sleep(0.8)
                continue
            break
        safe_btn = _collect_ocr_boxes(
            context,
            img,
            r"^领\s*取$|^继\s*续$|点击屏幕继续|知道了",
            [80, 660, 560, 560],
        )
        if safe_btn:
            bx, by, bw, bh, _ = safe_btn[0]
            controller.post_click(bx + bw // 2, by + bh // 2).wait()
            time.sleep(0.9)
            continue
        conf_btn = _collect_ocr_boxes(context, img, r"^确\s*定$|^确\s*认$", [80, 660, 560, 560])
        if conf_btn:
            all_btns = _collect_ocr_boxes(context, img, r"^取\s*消$|^确\s*定$|^确\s*认$", [60, 620, 600, 320])
            if is_modal_safe_to_confirm(body, image=img, all_boxes=all_btns):
                bx, by, bw, bh, _ = conf_btn[0]
                controller.post_click(bx + bw // 2, by + bh // 2).wait()
                time.sleep(0.9)
                continue
            break
        mid, _ = ocr_region_texts(context, img, [80, 180, 560, 520])
        if any(k in "".join(mid) for k in ("恭喜获得", "获得奖励", "战斗胜利", "战斗失败", "通关成功", "挑战成功", "挑战失败")):
            controller.post_click(360, 1100).wait()
            time.sleep(0.9)
            continue
        break


try:
    from maa.agent.agent_server import AgentServer
    from maa.context import Context
    from maa.custom_action import CustomAction

    @AgentServer.custom_action("LtStarTowerDirectorAction")
    class LtStarTowerDirectorAction(CustomAction):
        """「逐星长阶」单人爬塔日常调度器（严格 0 钻）：

        1. 优先领取中下方每日免费 ×5 逐星信标（不累积，每天必领）；
        2. 使用 GPU YOLO 实时避弹逐层向上推进（最多推进 max_battles_per_run 阶）；
        3. 仅允许 1 次 VIP 免费复活（严禁花钻复活/购买），战败立刻停手（信标自动返还）并绝不改动装备预设。
        """

        def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
            param = json.loads(argv.custom_action_param or "{}") or {}
            max_battles = max(1, int(param.get("max_battles_per_run", 3)))
            battle_timeout_s = float(param.get("battle_timeout_seconds", 210.0))
            controller = get_controller(context)

            controller.post_screencap().wait()
            img = controller.cached_image
            if not _is_star_tower_page(context, img):
                # 兜底关闭规则弹窗后复查
                controller.post_click(654, 180).wait()
                time.sleep(0.7)
                controller.post_screencap().wait()
                img = controller.cached_image
                if not _is_star_tower_page(context, img):
                    msg = "未进入逐星长阶界面（可能尚未解锁），已安全跳过"
                    SESSION.add_note(msg)
                    SESSION.update_task_evidence(TASK, status="skipped", message=msg)
                    return True

            floor_before, beacons_before = _read_star_tower_state(context, img)
            beacons_claimed = False

            # 1) 领取每日免费 5 个逐星信标（实测中心按钮位于 (360, 845)）
            center_txt, _ = ocr_region_texts(context, img, [275, 795, 175, 110])
            center_merged = "".join(center_txt)
            had_red_dot = _has_beacon_red_dot_bgr(img)
            if had_red_dot or ("已领" not in center_merged and any(re.search(r"[xX×]\s*5|^领\s*取$", t.strip()) for t in center_txt)):
                controller.post_click(360, 845).wait()
                time.sleep(1.0)
                _dismiss_star_popups(context, controller, max_steps=4)
                controller.post_screencap().wait()
                _, beacons_after_claim = _read_star_tower_state(context, controller.cached_image)
                if (
                    (beacons_before is not None and beacons_after_claim is not None and beacons_after_claim > beacons_before)
                    or (had_red_dot and not _has_beacon_red_dot_bgr(controller.cached_image))
                ):
                    beacons_claimed = True
                    if beacons_after_claim is not None:
                        beacons_before = beacons_after_claim

            # 2) 逐层爬塔（激进护盾/爆弹配置 + 遇战败即停）
            aggressive_dodge = DodgeConfig(
                panic_threat_threshold=18.0,
                low_hp_bomb_threshold=0.58,
                shield_cooldown_s=8.0,
                bomb_cooldown_s=10.0,
            )
            battles_done = 0
            wins = 0
            stop_reason = ""

            for _ in range(max_battles):
                if stop_requested():
                    break
                _dismiss_star_popups(context, controller, max_steps=5)
                controller.post_screencap().wait()
                cur_img = controller.cached_image
                if not _is_star_tower_page(context, cur_img):
                    break
                cur_floor, cur_beacons = _read_star_tower_state(context, cur_img)
                if cur_beacons is not None and cur_beacons <= 0:
                    stop_reason = "逐星信标已用尽"
                    break

                # 点击中间大按钮「开始挑战 START」(360, 978)
                start_hits = _collect_ocr_boxes(context, cur_img, "开始挑战|START", [165, 915, 390, 125])
                if start_hits:
                    sx, sy, sw, sh, _ = start_hits[0]
                    controller.post_click(sx + sw // 2, sy + sh // 2).wait()
                else:
                    controller.post_click(360, 978).wait()
                time.sleep(1.5)

                # 处理战前提示（如预设装备失效/原晶失效/战力提示 -> 继续战斗；若提示信标不足/买信标则取消退出）
                blocked_pre = False
                for _ in range(2):
                    controller.post_screencap().wait()
                    pre = controller.cached_image
                    pre_body, _ = ocr_region_texts(context, pre, [50, 360, 620, 480])
                    pre_merged = "".join(pre_body)
                    if any(k in pre_merged for k in ("钻石", "购买", "信标不足", "充值")):
                        cancel = _collect_ocr_boxes(context, pre, "取\\s*消|知道了", [60, 620, 600, 260])
                        if cancel:
                            cx, cy, cw, ch, _ = cancel[0]
                            controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                        stop_reason = "逐星信标不足或弹出付费提示"
                        blocked_pre = True
                        break
                    if any(k in pre_merged for k in ("预设装备失效", "失效装备", "方案异常", "原晶失效", "继续战斗", "继续出击", "战力低于")):
                        cont = _collect_ocr_boxes(
                            context,
                            pre,
                            r"^继\s*续\s*战\s*斗$|^继\s*续\s*出\s*击$|^直\s*接\s*出\s*击$|^确\s*认$|^确\s*定$",
                            [300, 680, 380, 280],
                        )
                        if cont:
                            cx, cy, cw, ch, _ = cont[0]
                            controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                            time.sleep(1.3)
                            continue
                    break
                if blocked_pre:
                    break

                outcome = run_single_battle(
                    context,
                    controller=controller,
                    mode="star_tower",
                    battle_timeout_seconds=battle_timeout_s,
                    wait_combat_start_seconds=25.0,
                    poll_hz=5.0,
                    cfg=PilotConfig(reserve_bombs_for_boss=False, low_hp_bomb_threshold=0.65),
                    allow_free_revive=True,
                    allow_40_revive=False,
                    dodge_config=aggressive_dodge,
                )
                _dismiss_star_popups(context, controller, max_steps=6)

                if not outcome.started:
                    stop_reason = f"未进入逐星长阶战斗({outcome.note})"
                    break
                battles_done += 1
                if outcome.result == "defeat":
                    stop_reason = f"第 {cur_floor} 阶战败，信标已返还并安全停手"
                    break
                if outcome.result in ("victory", "settled", "returned_lobby"):
                    controller.post_screencap().wait()
                    nxt_floor, _ = _read_star_tower_state(context, controller.cached_image)
                    if outcome.result == "victory" or (
                        cur_floor is not None and nxt_floor is not None and nxt_floor > cur_floor
                    ):
                        wins += 1
                    elif nxt_floor is None or (cur_floor is not None and nxt_floor <= cur_floor):
                        stop_reason = f"第 {cur_floor} 阶未确认突破（当前读数 {nxt_floor}），停止继续重试"
                        break
                else:
                    stop_reason = f"战斗结束状态 {outcome.result}"
                    break

            _dismiss_star_popups(context, controller, max_steps=4)
            controller.post_screencap().wait()
            floor_after, beacons_after = _read_star_tower_state(context, controller.cached_image)
            ev_img = capture_task_evidence_image(controller, TASK, "done")

            # 返回闯关模式 -> 后续由 Router_EnsureHome 回首页
            ret = _collect_ocr_boxes(context, controller.cached_image, "返\\s*回", [520, 1140, 200, 140])
            if ret:
                rx, ry, rw, rh, _ = ret[0]
                controller.post_click(rx + rw // 2, ry + rh // 2).wait()
                time.sleep(1.0)

            reason_tag = f"；{stop_reason}" if stop_reason else ""
            msg = (
                f"免费信标{'已领' if beacons_claimed else '已领/无红点'}，"
                f"爬塔 {battles_done} 场（突破 {wins} 阶：{floor_before}阶->{floor_after}阶，"
                f"信标 {beacons_after}）{reason_tag}"
            )
            had_error = stop_requested() or ("未进入" in stop_reason) or ("战斗结束状态" in stop_reason)
            if had_error:
                status = "incomplete"
            elif beacons_claimed or battles_done > 0:
                status = "completed"
            else:
                status = "skipped"
            SESSION.add_note(f"逐星长阶：{msg}")
            SESSION.update_task_evidence(
                TASK,
                status=status,
                message=msg,
                metrics={
                    "免费信标领取": 1 if beacons_claimed else 0,
                    "挑战场次": battles_done,
                    "突破阶数": wins,
                    "阶数变化": f"{floor_before}->{floor_after}",
                    "剩余信标": beacons_after,
                },
                evidence_image=ev_img,
            )
            return True

except ImportError:  # pragma: no cover
    LtStarTowerDirectorAction = None  # type: ignore[assignment]

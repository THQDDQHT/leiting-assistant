from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

from agent.actions.combat_pilot import PilotConfig, run_single_battle
from agent.actions.session_reporter import capture_task_evidence_image
from agent.actions.sweep_planner import _collect_ocr_boxes, is_orange_button_active_bgr
from agent.core.combat_hud import battle_badge_visible_bgr
from agent.core.runtime_state import SESSION
from agent.core.stop import stop_requested
from agent.core.ui_guards import get_controller, is_modal_safe_to_confirm, screen_has_spend_risk
from agent.recognitions.combat_hud_reco import DEFAULT_PLAYER_HP_ROI, detect_player_hp_bar_present_bgr
from agent.recognitions.diamond_price_reco import ocr_region_texts

logger = logging.getLogger(__name__)

TASK = "challenge_void_rift"


def _is_void_rift_hub(context: Any, img: Any) -> bool:
    top, _ = ocr_region_texts(context, img, [140, 0, 440, 145])
    bot, _ = ocr_region_texts(context, img, [0, 1140, 560, 140])
    merged = "".join(top) + "".join(bot)
    return (
        "虚空裂隙" in merged
        or "虛空裂隙" in merged
        or (("秘钥工坊" in merged or "密钥工坊" in merged) and "远征令" in merged)
    )


def _is_void_crusade_page(context: Any, img: Any) -> bool:
    top, _ = ocr_region_texts(context, img, [10, 0, 420, 140])
    bot, _ = ocr_region_texts(context, img, [150, 1100, 560, 175])
    merged = "".join(top) + "".join(bot)
    return any(
        k in merged
        for k in ("虚空讨伐", "虛空讨伐", "虚空过伐", "集结战斗", "开始匹配", "开始战斗", "离开队伍")
    )


def _is_void_combat_or_loading(context: Any, img: Any) -> bool:
    hx, hy, hw, hh = DEFAULT_PLAYER_HP_ROI
    if (
        hasattr(img, "shape")
        and len(img.shape) == 3
        and img.shape[0] >= hy + hh
        and battle_badge_visible_bgr(img)
        and detect_player_hp_bar_present_bgr(img[hy : hy + hh, hx : hx + hw])
    ):
        return True
    mid, _ = ocr_region_texts(context, img, [40, 160, 640, 960])
    merged = "".join(mid)
    if any(k in merged for k in ("挑战获得奖励", "伤害统计", "虚空", "虛空", "队伍", "集结战斗", "快速加入")):
        return False
    if "黯域共鸣" in merged or "加载中" in merged:
        return True
    if re.search(r"(?:^|\D)(?:100|[1-9]?\d)%", merged) and not any(k in merged for k in ("加成", "攻击", "血量", "暴击", "概率")):
        return True
    return False


def _prepare_void_crusade_battle(
    context: Any,
    controller: Any,
    *,
    match_wait_s: float,
) -> tuple[str, str]:
    """驱动虚空讨伐实机组队状态机直至进入 3 人加载/战斗 HUD。

    覆盖实机全部分支：
    1. 未入队页点「集结战斗」打开队伍列表弹窗；
    2. 队伍列表弹窗点「快速加入」（若连续 2 次无现成队伍则点「创建队伍」）；
    3. 入队后普通成员点底部「准备」（y=1150..1279，绝不误点「取消准备」）；
       队长则等待 2 名队友「已准备」后点「开始战斗」；
    4. 自动确认「您的预设方案战力低于敌方战力，是否强制挑战？」及「有成员取消了战斗准备」弹窗；
    5. 若遇扣钻/密钥不足/次数用尽弹窗，立即点取消并安全停手。
    """
    deadline = time.monotonic() + max(25.0, match_wait_s)
    quick_join_clicks = 0
    non_crusade_streak = 0

    while time.monotonic() < deadline:
        if stop_requested():
            return "stopped", "收到停止指令"

        controller.post_screencap().wait()
        img = controller.cached_image

        if _is_void_combat_or_loading(context, img):
            return "ready_combat", ""

        # 1) 优先拦截扣钻/次数耗尽弹窗
        modal_txts, _ = ocr_region_texts(context, img, [40, 320, 640, 440])
        modal_merged = "".join(modal_txts)
        if any(k in modal_merged for k in ("钻石", "购买", "充值", "次数已用完", "密钥不足", "道具不足", "无奖励", "已达上限")):
            cancel = _collect_ocr_boxes(context, img, "取\\s*消|知道了", [60, 560, 600, 320])
            if cancel:
                bx, by, bw, bh, _ = cancel[0]
                controller.post_click(bx + bw // 2, by + bh // 2).wait()
                time.sleep(0.8)
            return "quota_exhausted", "今日免费讨伐/密钥次数已耗尽，安全停手"

        # 2) 战力偏低强制挑战 / 成员取消准备提示 / 原晶失效弹窗（必须优先于背景房间按钮）
        if any(k in modal_merged for k in ("强制挑战", "战力低于敌方", "取消了战斗准备", "无法开始")):
            conf = _collect_ocr_boxes(context, img, "^确\\s*认$|^确\\s*定$", [140, 580, 460, 220])
            if conf:
                # 优先点右侧确认按钮（如双按钮 [取消 | 确认] 中 x 更大的确认）
                conf.sort(key=lambda b: -b[0])
                cx, cy, cw, ch, _ = conf[0]
                controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                time.sleep(1.1)
                continue
        if any(k in modal_merged for k in ("原晶失效", "方案异常", "失效原晶")):
            cont = _collect_ocr_boxes(context, img, "^继\\s*续\\s*战\\s*斗$|^继\\s*续\\s*出\\s*击$|^直\\s*接\\s*出\\s*击$", [140, 640, 500, 260])
            if cont:
                cx, cy, cw, ch, _ = cont[0]
                controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                time.sleep(1.1)
                continue

        # 3) 队伍列表半透明弹窗（「输入队伍ID进行搜索 / 换一批 / 快速加入 / 创建队伍」）
        lobby_txts, _ = ocr_region_texts(context, img, [80, 170, 560, 980])
        lobby_merged = "".join(lobby_txts)
        if any(k in lobby_merged for k in ("输入队伍ID", "快速加入", "创建队伍", "换一批")):
            if quick_join_clicks < 2:
                qj = _collect_ocr_boxes(context, img, "快速加入", [380, 950, 280, 120])
                if qj:
                    qx, qy, qw, qh, _ = qj[0]
                    controller.post_click(qx + qw // 2, qy + qh // 2).wait()
                else:
                    controller.post_click(539, 1018).wait()
                quick_join_clicks += 1
                time.sleep(1.6)
                continue
            create_btn = _collect_ocr_boxes(context, img, "创建队伍", [200, 1050, 320, 110])
            if create_btn:
                cx, cy, cw, ch, _ = create_btn[0]
                controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                quick_join_clicks = 0
                time.sleep(1.6)
                continue

        # 4) 已加入队伍房间（「离开队伍」或「队伍ID」可见）
        bot_txts, _ = ocr_region_texts(context, img, [150, 1080, 560, 200])
        bot_merged = "".join(bot_txts)
        if "离开队伍" in bot_merged or "队伍ID" in bot_merged or "公开队伍" in bot_merged:
            # 普通队员：精确匹配「准备」（含入场滑入位置 y=1248，排除「取消准备」）
            ready_btn = _collect_ocr_boxes(context, img, "^准\\s*备$", [200, 1130, 320, 150])
            if ready_btn:
                rx, ry, rw, rh, _ = ready_btn[0]
                controller.post_click(rx + rw // 2, ry + rh // 2).wait()
                time.sleep(1.2)
                continue
            # 队长：仅当两名队友均处于「已准备」状态时才点「开始战斗」
            start_btn = _collect_ocr_boxes(context, img, "^开\\s*始\\s*战\\s*斗$", [200, 1130, 320, 150])
            if start_btn:
                badge_boxes = _collect_ocr_boxes(context, img, "准", [0, 885, 720, 85])
                ready_mates = [b for b in badge_boxes if "未" not in b[4]]
                if len(ready_mates) >= 2:
                    sx, sy, sw, sh, _ = start_btn[0]
                    controller.post_click(sx + sw // 2, sy + sh // 2).wait()
                    time.sleep(1.2)
                    continue
            time.sleep(1.6)
            continue

        # 5) 未入队备战页：点击「集结战斗」
        join_hits = _collect_ocr_boxes(context, img, "集结战斗|开始匹配", [170, 1110, 380, 140])
        if join_hits:
            jx, jy, jw, jh, _ = join_hits[0]
            controller.post_click(jx + jw // 2, jy + jh // 2).wait()
            quick_join_clicks = 0
            time.sleep(1.6)
            continue

        if not _is_void_crusade_page(context, img):
            # 开战切入 3 人加载页前会有 1.5~3s 黑场/过场帧，严禁单帧早退；
            # 仅当连续多帧明确退回到其他大厅页（如虚空裂隙主页/闯关模式/首页）才判定离开。
            non_crusade_streak += 1
            if non_crusade_streak >= 4 and (
                _is_void_rift_hub(context, img)
                or bool(_collect_ocr_boxes(context, img, "闯关模式|首\\s*页", [0, 70, 720, 1200]))
            ):
                return "not_on_page", "已离开虚空讨伐备战页"
            time.sleep(0.9)
            continue
        non_crusade_streak = 0
        time.sleep(1.2)

    return "timeout", "组队等待队友就位超时"


def _dismiss_void_popups(context: Any, controller: Any, max_steps: int = 6) -> None:
    for _ in range(max_steps):
        if stop_requested():
            break
        controller.post_screencap().wait()
        img = controller.cached_image
        if _is_void_rift_hub(context, img):
            return
        body, _ = ocr_region_texts(context, img, [60, 320, 600, 380])
        if screen_has_spend_risk(body, image=img) or any(k in "".join(body) for k in ("98元", "18元", "6元")):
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
            r"^领\s*取$|^继\s*续$|返回队伍|点击屏幕继续|知道了",
            [80, 660, 580, 560],
        )
        if safe_btn:
            bx, by, bw, bh, _ = safe_btn[0]
            controller.post_click(bx + bw // 2, by + bh // 2).wait()
            time.sleep(0.9)
            continue
        conf_btn = _collect_ocr_boxes(context, img, r"^确\s*定$|^确\s*认$", [80, 660, 580, 560])
        if conf_btn:
            all_btns = _collect_ocr_boxes(context, img, r"^取\s*消$|^确\s*定$|^确\s*认$", [60, 620, 600, 320])
            if is_modal_safe_to_confirm(body, image=img, all_boxes=all_btns):
                bx, by, bw, bh, _ = conf_btn[0]
                controller.post_click(bx + bw // 2, by + bh // 2).wait()
                time.sleep(0.9)
                continue
            break
        mid, _ = ocr_region_texts(context, img, [80, 180, 560, 520])
        if any(k in "".join(mid) for k in ("恭喜获得", "获得奖励", "战斗胜利", "战斗失败", "讨伐成功", "讨伐结束")):
            controller.post_click(360, 1100).wait()
            time.sleep(0.9)
            continue
        break


def is_free_workshop_offer_safe(texts: list[str]) -> bool:
    """严格双帧核验「密钥工坊」左上角每日免费礼包，杜绝误点 500 钻 / 6 元 / 18 元档位。"""
    merged = "".join(t.strip() for t in texts).replace(" ", "")
    if not merged:
        return False
    if any(bad in merged for bad in ("元", "500", "钻石", "已售罄", "0/1")):
        return False
    return "免费" in merged and ("1/1" in merged or "每日限购" in merged)


def _claim_key_workshop_free_gift(context: Any, controller: Any) -> str:
    """进入「秘钥工坊」领取左上角每日免费 10 钻 + 5 限时密钥礼包。"""
    controller.post_click(75, 1230).wait()
    opened = False
    for _ in range(4):
        if stop_requested():
            return "收到停止指令"
        time.sleep(0.75)
        controller.post_screencap().wait()
        hdr, _ = ocr_region_texts(context, controller.cached_image, [10, 95, 360, 110])
        if "密钥工坊" in "".join(hdr) or "秘钥工坊" in "".join(hdr):
            opened = True
            break
    if not opened:
        return "未进入密钥工坊"
    status = "已领或未刷新"
    for _ in range(2):
        controller.post_screencap().wait()
        img1 = controller.cached_image
        card_roi = [35, 550, 305, 145]
        t1, _ = ocr_region_texts(context, img1, card_roi)
        if not is_free_workshop_offer_safe(t1):
            break
        # 双帧复核同一卡位仍是「免费」
        time.sleep(0.35)
        controller.post_screencap().wait()
        img2 = controller.cached_image
        t2, _ = ocr_region_texts(context, img2, card_roi)
        free_btn = _collect_ocr_boxes(context, img2, "^免\\s*费$", [70, 595, 240, 95])
        if is_free_workshop_offer_safe(t2) and free_btn:
            fx, fy, fw, fh, _ = free_btn[0]
            controller.post_click(fx + fw // 2, fy + fh // 2).wait()
            time.sleep(1.1)
            _dismiss_void_popups(context, controller, max_steps=3)
            status = "免费礼包领取成功(10钻+5密钥)"
            break

    # 返回虚空裂隙主页
    for _ in range(3):
        controller.post_screencap().wait()
        if _is_void_rift_hub(context, controller.cached_image):
            break
        ret = _collect_ocr_boxes(context, controller.cached_image, "返\\s*回", [520, 1140, 200, 140])
        if ret:
            rx, ry, rw, rh, _ = ret[0]
            controller.post_click(rx + rw // 2, ry + rh // 2).wait()
            time.sleep(1.0)
        else:
            break
    return status


def _claim_expedition_pass_free(context: Any, controller: Any) -> int:
    """打开「裂隙远征令」仅领取免费任务/免费轨奖励，绝不点击 98 元或「立即解锁」。"""
    claimed = 0
    controller.post_click(330, 1230).wait()
    img = None
    opened = False
    for _ in range(4):
        if stop_requested():
            return 0
        time.sleep(0.75)
        controller.post_screencap().wait()
        img = controller.cached_image
        hdr, _ = ocr_region_texts(context, img, [100, 40, 520, 140])
        if "裂隙远征令" in "".join(hdr) or "远征令" in "".join(hdr):
            opened = True
            break
    if not opened or img is None:
        return 0

    # 打开右侧黄色「任务」按钮 [565, 300, 135, 85]
    task_btn = _collect_ocr_boxes(context, img, "^任\\s*务$", [565, 300, 135, 85])
    if task_btn:
        tx, ty, tw, th, _ = task_btn[0]
        controller.post_click(tx + tw // 2, ty + th // 2).wait()
        time.sleep(1.0)
        for _ in range(8):
            if stop_requested():
                break
            controller.post_screencap().wait()
            cur = controller.cached_image
            t_hdr, _ = ocr_region_texts(context, cur, [180, 120, 360, 110])
            if "任务" not in "".join(t_hdr):
                break
            claim_hits = _collect_ocr_boxes(context, cur, "^领\\s*取$|一键领取", [460, 220, 240, 860])
            active = next(
                (h for h in claim_hits if is_orange_button_active_bgr(cur, [h[0] - 25, h[1] - 18, h[2] + 50, h[3] + 36])),
                None,
            )
            if not active:
                break
            cx, cy, cw, ch, _ = active
            controller.post_click(cx + cw // 2, cy + ch // 2).wait()
            claimed += 1
            time.sleep(0.85)
            _dismiss_void_popups(context, controller, max_steps=2)
        # 关闭任务弹窗（实机蓝底白 X 中心位于 (654, 181)）
        controller.post_screencap().wait()
        close_x = _collect_ocr_boxes(context, controller.cached_image, "^[Xx×]$", [610, 145, 90, 75])
        if close_x:
            xx, xy, xw, xh, _ = close_x[0]
            controller.post_click(xx + xw // 2, xy + xh // 2).wait()
        else:
            controller.post_click(654, 181).wait()
        time.sleep(0.8)

    # 返回虚空裂隙主页
    for _ in range(3):
        controller.post_screencap().wait()
        if _is_void_rift_hub(context, controller.cached_image):
            break
        ret = _collect_ocr_boxes(context, controller.cached_image, "返\\s*回", [520, 1140, 200, 140])
        if ret:
            rx, ry, rw, rh, _ = ret[0]
            controller.post_click(rx + rw // 2, ry + rh // 2).wait()
            time.sleep(1.0)
        else:
            break
    return claimed


try:
    from maa.agent.agent_server import AgentServer
    from maa.context import Context
    from maa.custom_action import CustomAction

    @AgentServer.custom_action("LtVoidRiftDirectorAction")
    class LtVoidRiftDirectorAction(CustomAction):
        """「虚空裂隙」日常调度器（严格 0 钻）：

        1. 进入「秘钥工坊」双帧核验领取每日免费 10 钻 + 5 限时密钥礼包；
        2. 若当期「虚空讨伐」开放（非休赛/展示期），组队匹配出击 max_battles 场（有限匹配超时，不卡死）并 YOLO 实战；
        3. 顺手领取「裂隙远征令」免费任务奖励（严禁碰 98 元/付费轨），保留用户宝箱与装备预设不乱动。
        """

        def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
            param = json.loads(argv.custom_action_param or "{}") or {}
            max_battles = max(0, int(param.get("max_battles_per_run", 6)))
            match_wait_s = float(param.get("match_wait_seconds", 60.0))
            battle_timeout_s = float(param.get("battle_timeout_seconds", 240.0))
            controller = get_controller(context)

            controller.post_screencap().wait()
            img = controller.cached_image
            if not _is_void_rift_hub(context, img):
                msg = "未进入虚空裂隙主界面（可能尚未解锁），已安全跳过"
                SESSION.add_note(msg)
                SESSION.update_task_evidence(TASK, status="skipped", message=msg)
                return True

            # 1) 每日免费礼包（密钥工坊左上角 10钻+5密钥）
            workshop_status = _claim_key_workshop_free_gift(context, controller)

            # 2) 虚空讨伐 3 人 PVE 组队实战（检查当期是否开放）
            battles_done = 0
            wins = 0
            crusade_note = ""
            controller.post_screencap().wait()
            hub_img = controller.cached_image
            hub_top, _ = ocr_region_texts(context, hub_img, [100, 80, 520, 80])
            hub_merged = "".join(hub_top)
            if any(k in hub_merged for k in ("展示期", "休赛", "未开启", "已结束", "结算中")):
                crusade_note = "当期虚空讨伐处于结算/展示期，跳过出击"
            elif max_battles > 0:
                # 点击右侧「虚空讨伐 >」(465, 780)
                crusade_hits = _collect_ocr_boxes(context, hub_img, "[虚虛]空讨伐", [240, 620, 450, 320])
                if crusade_hits:
                    cx, cy, cw, ch, _ = crusade_hits[0]
                    controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                else:
                    controller.post_click(465, 780).wait()
                time.sleep(1.6)

                for battle_idx in range(1, max_battles + 1):
                    if stop_requested():
                        break
                    c_img = None
                    on_crusade = False
                    for _ in range(5):
                        controller.post_screencap().wait()
                        c_img = controller.cached_image
                        if _is_void_crusade_page(context, c_img):
                            on_crusade = True
                            break
                        if _is_void_rift_hub(context, c_img):
                            re_hits = _collect_ocr_boxes(context, c_img, "[虚虛]空讨伐", [240, 620, 450, 320])
                            if re_hits:
                                rx, ry, rw, rh, _ = re_hits[0]
                                controller.post_click(rx + rw // 2, ry + rh // 2).wait()
                            else:
                                controller.post_click(465, 780).wait()
                        time.sleep(0.9)
                    if not on_crusade or c_img is None:
                        crusade_note = "未能进入虚空讨伐备战页"
                        break

                    quota_txt, _ = ocr_region_texts(context, c_img, [40, 960, 640, 180])
                    quota_merged = "".join(quota_txt).replace(" ", "")
                    if re.search(r"(?:今日剩余|剩余次数|奖励次数|剩余奖励)[:：]?0(?:次|/)", quota_merged):
                        crusade_note = "今日虚空讨伐可用次数已清完"
                        break

                    prep_state, prep_reason = _prepare_void_crusade_battle(
                        context,
                        controller,
                        match_wait_s=match_wait_s,
                    )
                    if prep_state != "ready_combat":
                        if prep_state == "timeout":
                            # 超时未凑齐开战：先关队伍列表弹窗 X，再离开队伍回主页
                            controller.post_screencap().wait()
                            cur_to = controller.cached_image
                            close_modal = _collect_ocr_boxes(context, cur_to, "^[xX×]$", [600, 140, 100, 95])
                            if close_modal:
                                mx, my, mw, mh, _ = close_modal[0]
                                controller.post_click(mx + mw // 2, my + mh // 2).wait()
                                time.sleep(0.8)
                                controller.post_screencap().wait()
                                cur_to = controller.cached_image
                            leave = _collect_ocr_boxes(
                                context,
                                cur_to,
                                "离开队伍|取消匹配|返回",
                                [120, 960, 580, 310],
                            )
                            if leave:
                                lx, ly, lw, lh, _ = leave[0]
                                controller.post_click(lx + lw // 2, ly + lh // 2).wait()
                                time.sleep(1.0)
                        crusade_note = prep_reason or f"第 {battle_idx} 场组队未开战({prep_state})"
                        break

                    outcome = run_single_battle(
                        context,
                        controller=controller,
                        mode="void_rift",
                        battle_timeout_seconds=battle_timeout_s,
                        wait_combat_start_seconds=35.0,
                        poll_hz=5.0,
                        cfg=PilotConfig(),
                        allow_free_revive=True,
                        allow_40_revive=False,
                    )
                    controller.post_screencap().wait()
                    if not _is_void_crusade_page(context, controller.cached_image):
                        _dismiss_void_popups(context, controller, max_steps=4)

                    if not outcome.started:
                        controller.post_screencap().wait()
                        leave = _collect_ocr_boxes(context, controller.cached_image, "取消匹配|离开队伍|取消|返回", [120, 820, 580, 450])
                        if leave:
                            lx, ly, lw, lh, _ = leave[0]
                            controller.post_click(lx + lw // 2, ly + lh // 2).wait()
                            time.sleep(1.0)
                        crusade_note = f"第 {battle_idx} 场组队匹配超时({outcome.note})，已安全退队"
                        break

                    battles_done += 1
                    if outcome.result in ("victory", "settled"):
                        wins += 1

                # 退出虚空讨伐回虚空裂隙主页
                for _ in range(4):
                    controller.post_screencap().wait()
                    if _is_void_rift_hub(context, controller.cached_image):
                        break
                    ret = _collect_ocr_boxes(context, controller.cached_image, "返\\s*回|离开队伍", [480, 1120, 240, 155])
                    if ret:
                        rx, ry, rw, rh, _ = ret[0]
                        controller.post_click(rx + rw // 2, ry + rh // 2).wait()
                        time.sleep(1.1)
                        _dismiss_void_popups(context, controller, max_steps=2)
                    else:
                        break

            # 3) 裂隙远征令免费任务领取
            pass_claimed = 0
            controller.post_screencap().wait()
            if _is_void_rift_hub(context, controller.cached_image):
                pass_claimed = _claim_expedition_pass_free(context, controller)

            controller.post_screencap().wait()
            ev_img = capture_task_evidence_image(controller, TASK, "done")

            # 返回闯关模式
            ret = _collect_ocr_boxes(context, controller.cached_image, "返\\s*回", [520, 1140, 200, 140])
            if ret:
                rx, ry, rw, rh, _ = ret[0]
                controller.post_click(rx + rw // 2, ry + rh // 2).wait()
                time.sleep(1.0)

            note_tag = f"；{crusade_note}" if crusade_note else ""
            msg = (
                f"密钥工坊：{workshop_status}；虚空讨伐出击 {battles_done} 场（胜 {wins}）；"
                f"远征令免费领奖 {pass_claimed} 次{note_tag}"
            )
            got_free = "领取成功" in workshop_status or pass_claimed > 0
            had_error = stop_requested() or ("未能进入" in crusade_note) or ("超时" in crusade_note)
            if had_error:
                status = "incomplete"
            elif got_free or battles_done > 0:
                status = "completed"
            else:
                status = "skipped"
            SESSION.add_note(f"虚空裂隙：{msg}")
            SESSION.update_task_evidence(
                TASK,
                status=status,
                message=msg,
                metrics={
                    "密钥工坊免费包": workshop_status,
                    "虚空讨伐场次": battles_done,
                    "讨伐胜场": wins,
                    "远征令领奖": pass_claimed,
                },
                evidence_image=ev_img,
            )
            return True

except ImportError:  # pragma: no cover
    LtVoidRiftDirectorAction = None  # type: ignore[assignment]

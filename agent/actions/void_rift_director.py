from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

from agent.actions.combat_pilot import PilotConfig, run_single_battle
from agent.actions.session_reporter import capture_task_evidence_image
from agent.actions.sweep_planner import _collect_ocr_boxes, is_orange_button_active_bgr
from agent.core.runtime_state import SESSION
from agent.core.stop import stop_requested
from agent.recognitions.diamond_price_reco import ocr_region_texts

logger = logging.getLogger(__name__)

TASK = "challenge_void_rift"


def _is_void_rift_hub(context: Any, img: Any) -> bool:
    top, _ = ocr_region_texts(context, img, [140, 0, 440, 145])
    bot, _ = ocr_region_texts(context, img, [0, 1140, 560, 140])
    merged = "".join(top) + "".join(bot)
    return "虚空裂隙" in merged or ("秘钥工坊" in merged and "裂隙远征令" in merged)


def _is_void_crusade_page(context: Any, img: Any) -> bool:
    top, _ = ocr_region_texts(context, img, [10, 0, 420, 140])
    bot, _ = ocr_region_texts(context, img, [160, 1110, 400, 140])
    merged = "".join(top) + "".join(bot)
    return "虚空讨伐" in merged or "集结战斗" in merged


def _dismiss_void_popups(context: Any, controller: Any, max_steps: int = 6) -> None:
    for _ in range(max_steps):
        if stop_requested():
            break
        controller.post_screencap().wait()
        img = controller.cached_image
        if _is_void_rift_hub(context, img):
            return
        body, _ = ocr_region_texts(context, img, [60, 320, 600, 380])
        if any(k in "".join(body) for k in ("钻石", "购买", "充值", "98元", "18元", "6元")):
            cancel = _collect_ocr_boxes(context, img, "取\\s*消", [60, 620, 320, 260])
            if cancel:
                cx, cy, cw, ch, _ = cancel[0]
                controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                time.sleep(0.8)
                continue
            break
        btn = _collect_ocr_boxes(
            context,
            img,
            r"^领\s*取$|^确\s*定$|^确\s*认$|^继\s*续$|点击屏幕继续|知道了|离开队伍",
            [80, 660, 560, 560],
        )
        if btn:
            bx, by, bw, bh, _ = btn[0]
            controller.post_click(bx + bw // 2, by + bh // 2).wait()
            time.sleep(0.9)
            continue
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
    controller.post_click(75, 1215).wait()
    time.sleep(1.3)
    status = "已领或未刷新"
    for _ in range(2):
        controller.post_screencap().wait()
        img1 = controller.cached_image
        hdr, _ = ocr_region_texts(context, img1, [10, 95, 360, 110])
        if "密钥工坊" not in "".join(hdr) and "秘钥工坊" not in "".join(hdr):
            return "未进入密钥工坊"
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
    controller.post_click(330, 1215).wait()
    time.sleep(1.2)
    controller.post_screencap().wait()
    img = controller.cached_image
    hdr, _ = ocr_region_texts(context, img, [100, 40, 520, 140])
    if "裂隙远征令" not in "".join(hdr) and "远征令" not in "".join(hdr):
        return 0

    # 打开右侧黄色「任务」按钮 [570, 305, 125, 75]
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
        # 关闭任务弹窗
        controller.post_click(654, 140).wait()
        time.sleep(0.7)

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
            max_battles = max(0, int(param.get("max_battles_per_run", 1)))
            match_wait_s = float(param.get("match_wait_seconds", 60.0))
            battle_timeout_s = float(param.get("battle_timeout_seconds", 240.0))
            controller = context.tasker.controller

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
                crusade_hits = _collect_ocr_boxes(context, hub_img, "虚空讨伐", [240, 620, 450, 320])
                if crusade_hits:
                    cx, cy, cw, ch, _ = crusade_hits[0]
                    controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                else:
                    controller.post_click(465, 780).wait()
                time.sleep(1.6)

                for battle_idx in range(1, max_battles + 1):
                    if stop_requested():
                        break
                    controller.post_screencap().wait()
                    c_img = controller.cached_image
                    if not _is_void_crusade_page(context, c_img):
                        crusade_note = "未能进入虚空讨伐备战页"
                        break

                    # 点击底部黄色「集结战斗」(360, 1185)
                    join_hits = _collect_ocr_boxes(context, c_img, "集结战斗|开始匹配|开始战斗", [170, 1125, 380, 115])
                    if join_hits:
                        jx, jy, jw, jh, _ = join_hits[0]
                        controller.post_click(jx + jw // 2, jy + jh // 2).wait()
                    else:
                        controller.post_click(360, 1185).wait()
                    time.sleep(1.6)

                    # 若弹出加入队伍/快速匹配二次选项，只点免费匹配/确认，绝不花钻
                    for _ in range(2):
                        controller.post_screencap().wait()
                        p_img = controller.cached_image
                        p_txt, _ = ocr_region_texts(context, p_img, [50, 320, 620, 420])
                        p_merged = "".join(p_txt)
                        if any(k in p_merged for k in ("钻石", "购买", "充值", "次数已用完")):
                            cancel = _collect_ocr_boxes(context, p_img, "取\\s*消|知道了", [60, 620, 600, 260])
                            if cancel:
                                bx, by, bw, bh, _ = cancel[0]
                                controller.post_click(bx + bw // 2, by + bh // 2).wait()
                            crusade_note = "弹出付费或次数耗尽提示，安全跳过"
                            break
                        quick = _collect_ocr_boxes(context, p_img, "快速匹配|快速加入|继续战斗|准备|开始战斗", [120, 640, 480, 560])
                        if quick and not _is_void_crusade_page(context, p_img):
                            bx, by, bw, bh, _ = quick[0]
                            controller.post_click(bx + bw // 2, by + bh // 2).wait()
                            time.sleep(1.3)
                            continue
                        break

                    if crusade_note:
                        break

                    outcome = run_single_battle(
                        context,
                        controller=controller,
                        mode="void_rift",
                        battle_timeout_seconds=battle_timeout_s,
                        wait_combat_start_seconds=match_wait_s,
                        poll_hz=5.0,
                        cfg=PilotConfig(),
                        allow_free_revive=True,
                        allow_40_revive=False,
                    )
                    _dismiss_void_popups(context, controller, max_steps=6)

                    if not outcome.started:
                        # 匹配超时：点取消/离开队伍/返回
                        controller.post_screencap().wait()
                        leave = _collect_ocr_boxes(context, controller.cached_image, "取消匹配|离开队伍|取消|返回", [120, 820, 560, 440])
                        if leave:
                            lx, ly, lw, lh, _ = leave[0]
                            controller.post_click(lx + lw // 2, ly + lh // 2).wait()
                            time.sleep(1.0)
                        crusade_note = f"第 {battle_idx} 场组队匹配超时({outcome.note})，已安全退队"
                        break

                    battles_done += 1
                    if outcome.result == "victory":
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
            status = "completed" if (got_free or battles_done > 0) else "skipped"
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

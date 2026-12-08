from __future__ import annotations

import json
import logging
import time
from typing import Any

from agent.actions.session_reporter import capture_task_evidence_image
from agent.core.runtime_state import SESSION
from agent.core.stop import stop_requested
from agent.core.safety_guard import AssetSafetyGuard
from agent.core.ui_guards import get_controller, is_modal_safe_to_confirm, screen_has_spend_risk

logger = logging.getLogger(__name__)


def _ocr_click(context: Any, controller: Any, expected: str, roi: list[int], wait_s: float = 0.9) -> bool:
    controller.post_screencap().wait()
    image = controller.cached_image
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
    if detail and getattr(detail, "hit", False) and getattr(detail, "box", None):
        x, y, w, h = detail.box
        controller.post_click(x + w // 2, y + h // 2).wait()
        if wait_s > 0:
            time.sleep(wait_s)
        return True
    return False


def _ocr_present(context: Any, controller: Any, expected: str, roi: list[int]) -> bool:
    controller.post_screencap().wait()
    image = controller.cached_image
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
    return bool(detail and getattr(detail, "hit", False))


def _dismiss_reward_popups(context: Any, controller: Any, max_clicks: int = 5) -> int:
    from agent.actions.sweep_planner import _collect_ocr_boxes
    from agent.recognitions.diamond_price_reco import ocr_region_texts

    dismissed = 0
    for _ in range(max_clicks):
        if stop_requested():
            break
        controller.post_screencap().wait()
        img = controller.cached_image
        body, _ = ocr_region_texts(context, img, [60, 320, 600, 380])
        if screen_has_spend_risk(body, image=img):
            cancel = _collect_ocr_boxes(context, img, "取\\s*消", [60, 620, 320, 260])
            if cancel:
                cx, cy, cw, ch, _ = cancel[0]
                controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                time.sleep(0.8)
            break
        if _ocr_click(context, controller, "^领\\s*取$|^继\\s*续$|知道了", [120, 640, 480, 560], wait_s=0.9):
            dismissed += 1
            continue
        conf = _collect_ocr_boxes(context, img, "^确\\s*定$|^确\\s*认$", [120, 640, 480, 560])
        if conf:
            all_btns = _collect_ocr_boxes(context, img, "^取\\s*消$|^确\\s*定$|^确\\s*认$", [60, 620, 600, 320])
            if is_modal_safe_to_confirm(body, image=img, all_boxes=all_btns):
                cx, cy, cw, ch, _ = conf[0]
                controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                time.sleep(0.9)
                dismissed += 1
                continue
            break
        if _ocr_present(context, controller, "恭喜获得|获得物品|合成成功", [120, 160, 480, 280]):
            controller.post_click(360, 1080).wait()
            time.sleep(0.8)
            dismissed += 1
            continue
        break
    return dismissed


def _wait_and_dismiss_synthesis_receipt(context: Any, controller: Any, max_polls: int = 5) -> bool:
    """等待并关闭「经验合成」后可能延迟弹出的「恭喜获得 -> 领取」弹窗。"""
    got_receipt = False
    for poll in range(max_polls):
        if stop_requested():
            break
        if _dismiss_reward_popups(context, controller, max_clicks=4) > 0:
            got_receipt = True
            # 再稍等一帧确认没有二次连弹
            time.sleep(0.45)
            _dismiss_reward_popups(context, controller, max_clicks=2)
            return True
        if poll < max_polls - 1:
            time.sleep(0.45)
    return got_receipt


def _has_synthesizable_exp_items(context: Any, controller: Any) -> bool | None:
    """检查当前经验合成标签页中是否存在「合成数量：N (N>0)」的可合成项；无法确定时返回 None。"""
    import re
    from agent.recognitions.diamond_price_reco import ocr_region_texts

    controller.post_screencap().wait()
    texts, _ = ocr_region_texts(context, controller.cached_image, [120, 210, 560, 810])
    counts = [int(m.group(1)) for t in texts for m in re.finditer(r"合成数量\s*[：:]\s*(\d+)", t)]
    if not counts:
        return None
    if any(c > 0 for c in counts):
        return True
    # 若存在「合成数量」与数字被 OCR 拆成独立框的行，保守返回 None 交由合成按钮与回执判定，防止漏合
    if any("合成数量" in t and not re.search(r"合成数量\s*[：:]\s*\d+", t) for t in texts):
        return None
    return False


def _close_modal_until_gone(
    context: Any,
    controller: Any,
    title_pattern: str,
    title_roi: list[int],
    close_xy: tuple[int, int] = (654, 140),
    max_tries: int = 3,
) -> None:
    for _ in range(max_tries):
        if stop_requested():
            break
        if not _ocr_present(context, controller, title_pattern, title_roi):
            return
        controller.post_click(close_xy[0], close_xy[1]).wait()
        time.sleep(0.7)
        _dismiss_reward_popups(context, controller, max_clicks=1)


def _run_exp_synthesis_dialog(context: Any, controller: Any, max_rounds_per_tab: int = 12) -> int:
    """在已打开的「经验合成」面板中依次彻底合成「魔方合成」与「残骸合成」，返回成功触发次数。"""
    synthesized = 0
    for tab_name, tab_roi in (
        ("魔方合成", [15, 1030, 185, 95]),
        ("残骸合成", [180, 1030, 185, 95]),
    ):
        if stop_requested():
            break
        # 切换标签前先清干净上一轮延迟弹出的「恭喜获得」，避免挡住标签或「合成」按钮
        _dismiss_reward_popups(context, controller, max_clicks=4)
        for _ in range(3):
            if _ocr_click(context, controller, tab_name, tab_roi, wait_s=0.75):
                break
            _dismiss_reward_popups(context, controller, max_clicks=2)
            time.sleep(0.4)

        no_receipt_streak = 0
        for _ in range(max_rounds_per_tab):
            if stop_requested():
                break
            _dismiss_reward_popups(context, controller, max_clicks=3)
            can_synth = _has_synthesizable_exp_items(context, controller)
            if can_synth is False:
                break
            if not _ocr_click(context, controller, "^合\\s*成$", [400, 1030, 260, 105], wait_s=1.1):
                # 若被延迟弹窗遮挡，清理后重试一次
                if _dismiss_reward_popups(context, controller, max_clicks=3) > 0:
                    if not _ocr_click(context, controller, "^合\\s*成$", [400, 1030, 260, 105], wait_s=1.1):
                        break
                else:
                    break
            got_receipt = _wait_and_dismiss_synthesis_receipt(context, controller, max_polls=5)
            if got_receipt:
                synthesized += 1
                no_receipt_streak = 0
            else:
                # 仅当核实可合成项由有变无时计 1 次，否则不盲目记账
                no_receipt_streak += 1
                if can_synth is True and _has_synthesizable_exp_items(context, controller) is False:
                    synthesized += 1
                    break
                if no_receipt_streak >= 2:
                    break
    # 关闭经验合成面板（实测蓝 X 在 (654, 140)）
    _dismiss_reward_popups(context, controller, max_clicks=4)
    _close_modal_until_gone(context, controller, "经验合成", [200, 100, 320, 80], (654, 140))
    _dismiss_reward_popups(context, controller, max_clicks=3)
    return synthesized


def _run_equip_auto_synthesis(context: Any, controller: Any) -> int:
    """在「装备合成」页面执行白色与绿色装备的自动合成。"""
    if not _ocr_present(context, controller, "装备合成", [220, 150, 280, 75]):
        return 0
    rounds = 0
    for tier_name, tier_roi in (
        ("白色装备", [35, 1015, 160, 85]),
        ("绿色装备", [175, 1015, 160, 85]),
    ):
        _ocr_click(context, controller, tier_name, tier_roi, wait_s=0.7)
        if _ocr_click(context, controller, "自动合成", [145, 1145, 225, 105], wait_s=1.2):
            # 实测弹窗为「将开始自动合成... 确认开始吗？」+ 右侧绿按钮「确 认」[390, 700, 225, 75]
            from agent.recognitions.diamond_price_reco import ocr_region_texts

            controller.post_screencap().wait()
            chk_img = controller.cached_image
            chk_body, _ = ocr_region_texts(context, chk_img, [60, 420, 600, 280])
            chk_merged = "".join(chk_body)
            is_auto_confirm = ("自动合成" in chk_merged or "确认开始吗" in chk_merged) and not screen_has_spend_risk(
                chk_body, image=chk_img
            )
            if is_auto_confirm and _ocr_click(context, controller, "确\\s*认|确\\s*定", [340, 660, 320, 160], wait_s=1.5):
                rounds += 1
                # 自动合成会持续多秒直到获得 S 装或材料不足，动态等待并清理结束提示
                for _ in range(12):
                    if stop_requested():
                        break
                    time.sleep(1.5)
                    if _dismiss_reward_popups(context, controller, max_clicks=2) > 0:
                        continue
                    if _ocr_present(context, controller, "恭喜获得|获得物品|合成完成|S装备", [100, 160, 520, 320]):
                        controller.post_click(360, 1120).wait()
                        time.sleep(0.8)
                        continue
                    if _ocr_present(context, controller, "自动合成", [145, 1145, 225, 105]):
                        break
            else:
                # 若弹出材料不足等提示，先清理掉弹窗
                _dismiss_reward_popups(context, controller)
                if _ocr_present(context, controller, "确认开始吗|取消", [80, 460, 560, 360]):
                    _ocr_click(context, controller, "取\\s*消", [90, 660, 270, 160], wait_s=0.7)
            _dismiss_reward_popups(context, controller)
    # 离开前兜底关闭任何未关闭的自动合成确认框
    if _ocr_present(context, controller, "确认开始吗", [80, 460, 560, 240]):
        _ocr_click(context, controller, "取\\s*消", [90, 660, 270, 160], wait_s=0.7)
    return rounds


try:
    from maa.agent.agent_server import AgentServer
    from maa.context import Context
    from maa.custom_action import CustomAction

    @AgentServer.custom_action("LtWarehouseCleanAction")
    class LtWarehouseCleanAction(CustomAction):
        """仓库智能维护与满包自动清理。

        - `backpack_full_popup`：遇到「背包已满」弹窗时，优先点 Row 5「经验合成 -> 去合成」释放空间，
          再按需点 Row 1「装备数量 -> 去合成」执行自动合成；
        - `routine_maintain`：在仓库主界面依次执行「背包 -> 经验合成（魔方+残骸）」与「改造 -> 自动合成」，
          残骸出售默认关闭，仅开启后按白名单执行。
        """

        def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
            param = json.loads(argv.custom_action_param or "{}") or {}
            param.update(SESSION.consume_task_params("warehouse_maintain"))
            mode = str(param.get("mode", "routine_maintain"))
            enable_exp_synth = bool(param.get("enable_exp_synthesis", True))
            enable_equip_synth = bool(param.get("enable_equip_auto_synthesis", True))
            enable_wreck_sale = bool(param.get("enable_wreck_sale", False))
            whitelist = [str(w) for w in param.get("whitelist_wrecks", [])]
            controller = get_controller(context)

            if mode == "backpack_full_popup":
                if enable_exp_synth:
                    # 实测 Row 5（经验合成 -> 去合成）中心坐标为 (520, 934)
                    controller.post_click(520, 934).wait()
                    time.sleep(1.1)
                    count = _run_exp_synthesis_dialog(context, controller)
                    SESSION.add_note(f"满包弹窗自动触发经验合成：执行 {count} 轮")
                # 关闭背包已满弹窗（实测 X 在 (655, 182)）
                controller.post_click(655, 182).wait()
                time.sleep(0.6)
                return True

            exp_count = 0
            equip_count = 0

            # 1) 背包 -> 经验合成（魔方合成 + 残骸合成）
            if enable_exp_synth:
                if _ocr_click(context, controller, "背\\s*包", [0, 1175, 175, 95], wait_s=1.0):
                    if _ocr_click(context, controller, "经验合成", [430, 1055, 145, 85], wait_s=1.0):
                        exp_count = _run_exp_synthesis_dialog(context, controller)
                    # 确保背包弹窗已彻底关闭
                    _dismiss_reward_popups(context, controller)
                    _close_modal_until_gone(context, controller, "背\\s*包", [200, 100, 320, 80], (654, 140))
                    _dismiss_reward_popups(context, controller)

            # 2) 改造 -> 自动合成（白/绿装）
            if enable_equip_synth:
                entered_mod = _ocr_click(context, controller, "改\\s*造", [340, 1140, 230, 115], wait_s=1.1)
                if not entered_mod and _ocr_present(context, controller, "仓\\s*库", [240, 150, 240, 75]):
                    controller.post_click(458, 1192).wait()
                    time.sleep(1.1)
                    entered_mod = True
                if entered_mod:
                    equip_count = _run_equip_auto_synthesis(context, controller)
                    _ocr_click(context, controller, "返\\s*回", [540, 1170, 180, 105], wait_s=0.9)

            if enable_wreck_sale:
                allowed = [
                    item
                    for item in whitelist
                    if AssetSafetyGuard.is_wreck_sale_allowed(
                        item, sale_enabled=True, whitelist=whitelist
                    )
                ]
                SESSION.add_note(f"仓库残骸白名单已校验（{len(allowed)} 项）")

            ev_img = capture_task_evidence_image(controller, "warehouse_maintain", "done")
            msg = f"经验合成 {exp_count} 轮，装备自动合成 {equip_count} 轮"
            SESSION.add_note(f"仓库维护完成：{msg}")
            SESSION.update_task_evidence(
                "warehouse_maintain",
                metrics={"经验合成轮数": exp_count, "装备自动合成轮数": equip_count},
                status="completed" if (exp_count + equip_count) > 0 else "skipped",
                message=msg,
                evidence_image=ev_img,
            )
            return True

except ImportError:  # pragma: no cover
    LtWarehouseCleanAction = None  # type: ignore[assignment]

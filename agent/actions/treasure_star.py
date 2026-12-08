from __future__ import annotations

import json
import re
import time
from typing import Any

import cv2
import numpy as np

from agent.actions.session_reporter import capture_task_evidence_image
from agent.actions.sweep_planner import _collect_ocr_boxes
from agent.core.runtime_state import SESSION
from agent.core.stop import stop_requested
from agent.core.ui_guards import get_controller
from agent.recognitions.diamond_price_reco import ocr_region_items, ocr_region_texts

TITLE_ROI = [275, 165, 170, 61]
BALANCE_ROI = [302, 220, 135, 49]
BANNER = [15, 268, 690, 307]


def star_balance(items: list[tuple[str, float]]) -> int | None:
    matches = [
        int(match[1])
        for text, score in items
        if score >= 0.80 and (match := re.fullmatch(r"[xX×]\s*(\d{1,5})", text.strip()))
    ]
    return matches[0] if len(matches) == 1 else None


def claim_badge(image: Any) -> tuple[int, int] | None:
    """Find the circular red exclamation badge inside the unpriced banner."""
    if not isinstance(image, np.ndarray) or image.shape[:2] != (1280, 720):
        return None
    x, y, width, height = BANNER
    hsv = cv2.cvtColor(image[y:y + height, x:x + width], cv2.COLOR_BGR2HSV)
    h, saturation, value = cv2.split(hsv)
    red = (((h < 10) | (h > 170)) & (saturation > 145) & (value > 142)).astype(np.uint8)
    contours, _ = cv2.findContours(red, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    matches = []
    for contour in contours:
        left, top, w, ht = cv2.boundingRect(contour)
        if not (23 <= w <= 44 and 23 <= ht <= 44 and .78 <= w / ht <= 1.24):
            continue
        if cv2.contourArea(contour) / (w * ht) < .56:
            continue
        row = top + ht // 2
        col = left + w // 2
        character = hsv[top + ht // 5:top + 4 * ht // 5, col - 3:col + 4]
        white = (character[:, :, 1] < 105) & (character[:, :, 2] > 183)
        if np.count_nonzero(white) >= 7:
            matches.append((x + col, y + row))
    return matches[0] if len(matches) == 1 else None


try:
    from maa.agent.agent_server import AgentServer
    from maa.context import Context
    from maa.custom_action import CustomAction

    @AgentServer.custom_action("LtVerifyFreeDraw")
    class LtVerifyFreeDraw(CustomAction):
        def run(self, context, argv):
            kind = str((json.loads(argv.custom_action_param or "{}") or {}).get("kind", "免费宝箱"))
            controller = get_controller(context)
            controller.post_screencap().wait()
            if kind=="宝箱冷却":
                for roi in ([12,1015,342,86],[367,1015,342,86]):
                    words,_=ocr_region_texts(context,controller.cached_image,roi)
                    if not re.search(r"距离下次免费.*\d+[:：]\d{2}[:：]\d{2}","".join(words).replace(" ","")):
                        return True
                SESSION.update_task_evidence("daily_treasure_hunt",metrics={"免费宝箱":"两档均在免费冷却中"})
                return True
            match = context.run_recognition("Treasure_ClaimFreeAdBox", controller.cached_image)
            if not match or not match.hit or stop_requested():
                return True
            x, y, w, h = match.box
            controller.post_click(x + w // 2, y + h // 2).wait()
            for _ in range(12):
                if stop_requested():
                    return False
                time.sleep(.55)
                controller.post_screencap().wait()
                img = controller.cached_image
                receipt = _collect_ocr_boxes(
                    context, img, "恭喜获得|获得奖励|CONGRATULATIONS", [75, 180, 570, 400]
                )
                if receipt:
                    SESSION.update_task_evidence("daily_treasure_hunt", metrics={kind: "已核验领取"})
                    return True
                chest_tap = context.run_recognition("Popup_TreasureChestTap", img)
                if chest_tap and getattr(chest_tap, "hit", False) and getattr(chest_tap, "box", None):
                    cx, cy, cw, ch = chest_tap.box
                    controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                    continue
                still_ad = context.run_recognition("Treasure_ClaimFreeAdBox", img)
                if not (still_ad and getattr(still_ad, "hit", False)):
                    # VIP「免费加速」点击后直接扣减冷却倒计时，若两档均进入冷却倒计时则属正常加速完成，并非异常漏领
                    cooldowns = 0
                    for roi in ([12, 1015, 342, 86], [367, 1015, 342, 86]):
                        words, _ = ocr_region_texts(context, img, roi)
                        if re.search(r"距离下次免费.*\d+[:：]\d{2}[:：]\d{2}", "".join(words).replace(" ", "")):
                            cooldowns += 1
                    if cooldowns >= 2:
                        SESSION.update_task_evidence("daily_treasure_hunt", metrics={kind: "两档均在免费冷却中"})
                        return True
                    if cooldowns == 1:
                        SESSION.update_task_evidence("daily_treasure_hunt", metrics={kind: "已免费加速（部分冷却中）"})
                        return True
            SESSION.update_task_evidence("daily_treasure_hunt", status="incomplete", metrics={kind: "点击后待核实"})
            return True

    @AgentServer.custom_action("LtTreasureStarAction")
    class LtTreasureStarAction(CustomAction):
        def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
            controller = get_controller(context)
            before, badge = self._read_exchange(context, controller)
            if before is None:
                self._record(controller, "兑换页标题或星辉余额未确认", incomplete=True)
                return True
            if badge is None:
                self._record(controller, f"星辉余额 {before}，兑换页没有显示领取标记")
                return True
            if stop_requested():
                return False
            controller.post_click(*badge).wait()
            for _ in range(6):
                if stop_requested():
                    return False
                time.sleep(.65)
                controller.post_screencap().wait()
                image = controller.cached_image
                heading, _ = ocr_region_texts(context, image, [135, 185, 450, 270])
                reward, _ = ocr_region_texts(context, image, [115, 430, 490, 535])
                if "恭喜获得" in "".join(heading) and "星辉" in "".join(reward):
                    buttons = _collect_ocr_boxes(context, image, r"^领\s*取$|^确\s*定$", [230, 935, 270, 240])
                    if buttons:
                        left, top, width, height, _ = buttons[0]
                        controller.post_click(left + width // 2, top + height // 2).wait()
                        time.sleep(.7)
                after, badge_after = self._read_exchange(context, controller)
                if after == before + 1 and badge_after is None:
                    self._record(controller, f"每日星辉已到账，{before} → {after}", count=1)
                    return True
            self._record(controller, f"已尝试领取，星辉余额未确认从 {before} 增加 1", incomplete=True)
            return True

        @staticmethod
        def _read_exchange(context, controller):
            controller.post_screencap().wait()
            image = controller.cached_image
            title, _ = ocr_region_texts(context, image, TITLE_ROI)
            if not any(re.fullmatch(r"[兑兌]\s*换", text.strip()) for text in title):
                return None, None
            return star_balance(ocr_region_items(context, image, BALANCE_ROI)), claim_badge(image)

        @staticmethod
        def _record(controller, message, *, count=0, incomplete=False):
            SESSION.add_note(message)
            SESSION.update_task_evidence(
                "daily_treasure_hunt", message=message, metrics={"每日星辉": count},
                status="incomplete" if incomplete else None,
                evidence_image=capture_task_evidence_image(controller, "daily_treasure_hunt", "redeem"),
            )

except ImportError:  # pragma: no cover - MaaFramework not installed
    LtTreasureStarAction = None

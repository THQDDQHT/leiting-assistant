from __future__ import annotations

import re
import time

from agent.actions.sweep_planner import _collect_ocr_boxes, is_orange_button_active_bgr
from agent.core.runtime_state import SESSION
from agent.core.stop import stop_requested
from agent.core.ui_guards import get_controller


def _resolve_panel_controller(context, controller=None):
    return get_controller(context, controller)


class Panel:
    """One captured frame and its OCR boxes in the game's 720 × 1280 coordinate space."""

    def __init__(self, context, controller=None):
        self.context = context
        self.controller = _resolve_panel_controller(context, controller)
        self.controller.post_screencap().wait()
        self.image = self.controller.cached_image
        self.items = _collect_ocr_boxes(context, self.image, ".+", [0, 0, 720, 1280])

    def within(self, roi):
        x, y, w, h = roi
        return [item for item in self.items
                if x <= item[0] + item[2] / 2 < x+w and y <= item[1] + item[3] / 2 < y+h]

    def find_all(self, pattern, roi):
        hits = [i for i in self.within(roi) if re.fullmatch(pattern, re.sub(r"\s+", "", i[4]))]
        hits.sort(key=lambda item: (item[1], item[0]))
        return hits

    def find_first(self, pattern, roi):
        hits = self.find_all(pattern, roi)
        return hits[0] if hits else None

    def find(self, pattern, roi):
        hits = self.find_all(pattern, roi)
        return hits[0] if len(hits) == 1 else None

    def click(self, item):
        if not item or stop_requested():
            return False
        x, y, w, h = item[:4]
        return self.controller.post_click(x+w//2, y+h//2).wait().succeeded

    def warm(self, item):
        return item is not None and is_orange_button_active_bgr(self.image, item[:4])


def claim_activity(context):
    received = 0
    awaiting = False
    clicked_pass = False
    checked_pass = False
    task_button = [497, 407, 201, 146]
    for _ in range(14):
        if stop_requested():
            return False
        page = Panel(context)
        receipt = page.find("恭喜获得|获得奖励|领取成功", [120, 185, 492, 450])
        if receipt:
            if awaiting:
                received += 1
                awaiting = False
            button = page.find_first("领取|确定|继续|点击屏幕继续", [160, 920, 400, 260])
            if button:
                page.click(button)
            else:
                page.controller.post_click(360, 1185).wait()
        elif page.find("活跃战令|新手战令", [220, 157, 284, 80]):
            checked_pass = True
            claim = page.find_first("一?键领取|全部领取", [215, 885, 300, 136])
            if not clicked_pass and page.warm(claim):
                page.click(claim)
                clicked_pass = awaiting = True
            elif not page.click(page.find_first("活跃任务", [0, 1155, 165, 125])):
                break
        elif page.find("活跃任务", [220, 157, 284, 80]):
            if not checked_pass and page.click(page.find_first("活跃战令", [145, 1160, 155, 120])):
                time.sleep(.7)
                continue
            if page.find_first("已领取", task_button):
                SESSION.update_task_evidence("daily_mail_and_rewards", metrics={
                    "活跃度领取回执": received + int(awaiting), "活跃任务": "已领取",
                })
                back_btn = page.find_first("返回", [520, 1150, 200, 130])
                if back_btn:
                    page.click(back_btn)
                    time.sleep(.6)
                elif context is not None:
                    page.controller.post_click(630, 1225).wait()
                    time.sleep(.6)
                return True
            button = page.find_first("一?键领取|全部领取|领取", task_button)
            if not button:
                break
            if not page.warm(button):
                # A verified transition to disabled also acknowledges the last claim.
                SESSION.update_task_evidence("daily_mail_and_rewards", metrics={
                    "活跃度领取回执": received + int(awaiting), "活跃任务": "一键领取已置灰",
                })
                back_btn = page.find_first("返回", [520, 1150, 200, 130])
                if back_btn:
                    page.click(back_btn)
                    time.sleep(.6)
                elif context is not None:
                    page.controller.post_click(630, 1225).wait()
                    time.sleep(.6)
                return True
            if awaiting:
                break
            awaiting = page.click(button)
        else:
            break
        time.sleep(.8)
    SESSION.update_task_evidence("daily_mail_and_rewards", status="incomplete",
                                 metrics={"活跃度领取回执": received, "活跃任务": "领取状态未核实"})
    return True


def claim_home_rewards(context) -> bool:
    """依次巡检首页「奖励」弹窗的四个底部标签（日常 / 任务 / 成就 / 活动），领取全部可领取奖励后关闭。"""
    tabs = (
        ("日常", [25, 1035, 145, 90], (102, 1080)),
        ("任务", [165, 1035, 145, 90], (233, 1080)),
        ("成就", [300, 1035, 145, 90], (365, 1080)),
        ("活动", [430, 1035, 145, 90], (496, 1080)),
    )
    claimed = 0
    tabs_checked: list[str] = []
    for tab_name, tab_roi, fallback_xy in tabs:
        if stop_requested():
            break
        page = Panel(context)
        if not page.find("奖励", [220, 100, 280, 85]):
            break
        tab_box = page.find(tab_name, tab_roi)
        if tab_box:
            page.click(tab_box)
        else:
            page.controller.post_click(*fallback_xy).wait()
        time.sleep(0.65)
        tabs_checked.append(tab_name)
        for _ in range(10):
            if stop_requested():
                break
            cur = Panel(context)
            if cur.find("恭喜获得|获得奖励|领取成功", [110, 175, 500, 280]):
                btn = cur.find_first("领取|确定|继续", [180, 960, 360, 160])
                if btn:
                    cur.click(btn)
                else:
                    cur.controller.post_click(360, 1185).wait()
                time.sleep(0.75)
                continue
            claim_btn = cur.find_first("^领\\s*取$", [520, 195, 185, 845])
            if not claim_btn:
                break
            cur.click(claim_btn)
            claimed += 1
            time.sleep(0.85)
    # 关闭奖励弹窗
    for _ in range(3):
        if stop_requested():
            break
        cur = Panel(context)
        if cur.find("恭喜获得|获得奖励|领取成功", [110, 175, 500, 280]):
            btn = cur.find_first("领取|确定|继续", [180, 960, 360, 160])
            if btn:
                cur.click(btn)
            else:
                cur.controller.post_click(360, 1185).wait()
            time.sleep(0.7)
            continue
        if not cur.find("奖励", [220, 100, 280, 85]):
            break
        cur.controller.post_click(654, 140).wait()
        time.sleep(0.6)
    SESSION.update_task_evidence(
        "daily_mail_and_rewards",
        status="incomplete" if not tabs_checked else None,
        metrics={"首页奖励巡检标签": tabs_checked, "首页奖励领取次数": claimed},
    )
    return True


try:
    from maa.agent.agent_server import AgentServer
    from maa.custom_action import CustomAction

    @AgentServer.custom_action("LtClaimActivity")
    class LtClaimActivity(CustomAction):
        def run(self, context, argv):
            return claim_activity(context)

    @AgentServer.custom_action("LtClaimHomeRewards")
    class LtClaimHomeRewards(CustomAction):
        def run(self, context, argv):
            return claim_home_rewards(context)
except ImportError:  # pragma: no cover
    pass


def toggle_on(image, right_x):
    # On = bright cyan slider on the right. Off = blue left slider and dark right track.
    if image is None or image.shape[:2] != (1280, 720):
        return None
    b, g, r = image[1068:1089, right_x-4:right_x+4].mean(axis=(0, 1))
    if b > 195 and g > 125 and b-r > 110:
        return True
    if b < 110 and g < 95:
        return False
    return None


def wheel_offer(page):
    if not page.find("转盘", [230, 155, 260, 77]):
        return None
    line = sorted(page.within([200, 788, 306, 65]), key=lambda item: item[0])
    remaining = re.search(r"今日剩余次数[:：]?(\d{1,2})$", "".join(item[4] for item in line).replace(" ", ""))
    if not remaining:
        return None
    count = int(remaining[1])
    center = page.find(r"每日首次免费|本次免费|免费|购买\d+", [230, 550, 260, 170])
    if not center:
        return (count, None, None)
    digits = re.search(r"\d+$", center[4].strip())
    return count, int(digits[0]) if digits else 0, center


def _top_diamonds(page) -> int | None:
    box = page.find(r"\d+", [401, 8, 142, 57])
    return int(box[4]) if box else None


def _cleanup_wheel_modals(context, *, stop_auto: bool) -> bool:
    """清理自动转盘过程/结束时的阻断弹窗，返回是否遇到背包已满。"""
    bag_full = False
    for _ in range(5):
        cur = Panel(context)
        if cur.find("是否停止自动转盘.*", [140, 460, 440, 180]):
            if stop_auto:
                btn = cur.find("停止", [375, 685, 255, 105])
                if not cur.click(btn):
                    cur.controller.post_click(498, 739).wait()
            else:
                btn = cur.find("继续", [95, 685, 255, 105])
                if not cur.click(btn):
                    cur.controller.post_click(222, 739).wait()
            time.sleep(.75)
            continue
        if cur.find("背包已满|需要清理背包", [180, 130, 360, 120]):
            bag_full = True
            close_x = cur.find(r"[xX×]", [600, 135, 95, 85])
            if not cur.click(close_x):
                cur.controller.post_click(654, 181).wait()
            time.sleep(.75)
            continue
        if cur.find("恭喜获得|获得奖励", [160, 180, 400, 160]):
            btn = cur.find("领取|确定|继续", [180, 960, 360, 200])
            if not cur.click(btn):
                cur.controller.post_click(360, 1080).wait()
            time.sleep(.75)
            continue
        break
    return bag_full


def _resolve_wheel_bag_full(context, page=None) -> int:
    """在转盘界面遇到「背包已满」弹窗时，直接点击 Row 5「经验合成 -> 去合成」(520, 934) 释放空间后返回转盘。"""
    if context is None:
        return 0
    from agent.actions.warehouse_clean import _run_exp_synthesis_dialog

    cur = page if page is not None else Panel(context)
    if not cur.find("背包已满|需要清理背包", [180, 130, 360, 120]):
        return 0
    # 实测 Row 5（经验合成 -> 去合成）中心坐标为 (520, 934)
    cur.controller.post_click(520, 934).wait()
    time.sleep(1.1)
    synthesized = _run_exp_synthesis_dialog(context, cur.controller)
    SESSION.add_note(f"转盘途中满包自动经验合成：执行 {synthesized} 轮")
    # 关闭「背包已满」弹窗回到转盘
    for _ in range(3):
        after = Panel(context)
        if not after.find("背包已满|需要清理背包", [180, 130, 360, 120]):
            break
        close_x = after.find(r"[xX×]", [600, 135, 95, 85])
        if not after.click(close_x):
            after.controller.post_click(654, 181).wait()
        time.sleep(0.75)
    return synthesized


def daily_wheel(context):
    from agent.core.safety_guard import AssetSafetyGuard, OfferFrame
    from agent.recognitions.diamond_price_reco import ocr_region_items

    def report(message, done=False):
        SESSION.update_task_evidence("daily_treasure_hunt", status=None if done else "incomplete",
                                     metrics={"免费转盘": message, "每日转盘": message})

    def start_dialog(page):
        return (page.find("将开始自动转盘.*今日次数用尽.*", [30, 502, 670, 110]) and
                page.find("钻石不足停止.*确认开始吗.*", [30, 591, 670, 67]))

    def finish_receipt(page):
        return page.find("今日次数已用完[，,、]?自动转盘停止", [60, 535, 600, 125])

    def stop_prompt(page):
        return page.find("是否停止自动转盘.*", [140, 460, 440, 180])

    def bag_full_prompt(page):
        return page.find("背包已满|需要清理背包", [180, 130, 360, 120])

    def reward_prompt(page):
        return page.find("恭喜获得|获得奖励", [160, 180, 400, 160])

    def acknowledge_exhausted(page, debit_rec=None, before_dia=None, initial_left=0, initial_price=0, reserve_cap=0):
        if finish_receipt(page):
            page.click(page.find("确认", [225, 675, 275, 120]))
            time.sleep(.6)
            page = Panel(context)
        if debit_rec is not None and debit_rec.status == "pending":
            after_dia = _top_diamonds(page)
            if before_dia is not None and after_dia is not None and 0 <= (before_dia - after_dia) <= reserve_cap:
                actual = before_dia - after_dia
            else:
                actual = min(reserve_cap, max(0, initial_price + max(0, initial_left - 1) * 30))
            SESSION.reconcile_spend(debit_rec, actual, f"自动转盘 {initial_left} 次，实扣核销 {actual} 钻")
            report(f"本轮 {initial_left} 次，今日剩余 0 次，实扣 {actual} 钻", True)
            return
        hold = next((record for record in SESSION.spend_records
                     if record.action_kind == "treasure_wheel" and record.status == "pending"), None)
        if hold:
            SESSION.resolve_spend(hold, clicked=True)
        report("游戏已确认今日转盘次数用完", True)

    _cleanup_wheel_modals(context, stop_auto=True)
    first = Panel(context)
    if finish_receipt(first):
        acknowledge_exhausted(first)
        return True
    if start_dialog(first):
        if not first.click(first.find("取消", [100, 682, 250, 112])):
            report("自动转盘确认框未能取消并重新核价")
            return True
        time.sleep(.75)
        first = Panel(context)
    observed = wheel_offer(first)
    if observed is None:
        report("未读到转盘次数")
        return True
    left, price, center = observed
    if left == 0:
        acknowledge_exhausted(first)
        return True
    if not 1 <= left <= 15 or price not in (0, 9, 30):
        report(f"剩余 {left}，单价未确认")
        return True
    diamonds_before = _top_diamonds(first)
    # 零钻预算或未允许转盘扣钻时，若首抽免费（price == 0），只点一次免费中心按钮，绝不开启自动转盘！
    if price == 0 and (SESSION.diamonds_remaining_budget < 30 or not SESSION.allows_spend("treasure_wheel")):
        second_free = Panel(context)
        offer2 = wheel_offer(second_free)
        if offer2 and offer2[:2] == (left, 0) and offer2[2] is not None:
            second_free.click(offer2[2])
            for _ in range(6):
                if stop_requested():
                    break
                time.sleep(.75)
                cur = Panel(context)
                if reward_prompt(cur):
                    claim = cur.find_first("领取|确定|继续", [180, 960, 360, 200])
                    if not cur.click(claim):
                        cur.controller.post_click(360, 1185).wait()
                    report("已执行每日首次免费转盘（零钻模式，未开启自动续转）", True)
                    return True
                after_o = wheel_offer(cur)
                if after_o and after_o[0] < left:
                    report("已执行每日首次免费转盘（零钻模式，未开启自动续转）", True)
                    return True
        report("免费转盘单次结果待核实")
        return True

    # An automatic batch can continue without the controller. Reserve the full standard price
    # up front, including the triggering spin, even when this spin is discounted.
    reserve_amount = left * 30
    frames = []
    for page in (first, Panel(context)):
        offer = wheel_offer(page)
        if not offer or offer[:2] != (left, price):
            report("转盘报价变化，未开启本轮")
            return True
        price_items = ocr_region_items(context, page.image, [230, 550, 260, 170])
        price_score = max((score for text,score in price_items if re.sub(r"\s+","",text) == re.sub(r"\s+","",offer[2][4])), default=0)
        title_items = ocr_region_items(context, page.image, [230, 155, 260, 77])
        title_score = max((score for text,score in title_items if text.strip()=="转盘"), default=0)
        frames.append(OfferFrame(("转盘",), (str(price),), min(price_score,title_score)))
    decision = AssetSafetyGuard(SESSION).evaluate_purchase(frames, allowed_costs=[price], required_keywords=["转盘"])
    if not decision.approved:
        report(decision.reason)
        return True
    reason = f"自动转盘 {left} 次，按每次 30 钻预留上限"
    previous_hold = next((rec for rec in SESSION.spend_records if rec.status == "pending"), None)
    try:
        if (previous_hold and previous_hold.action_kind == "treasure_wheel" and
                previous_hold.amount == reserve_amount and previous_hold.reason == reason):
            debit = previous_hold
        else:
            debit = SESSION.reserve_spend("treasure_wheel", reserve_amount, reason)
    except RuntimeError as error:
        report(str(error))
        return True
    started = False
    bag_full = False
    bag_clean_attempts = 0
    previous = left
    try:
        page = Panel(context)
        for right_x in (153, 332):
            if stop_requested() or not wheel_offer(page) or toggle_on(page.image,right_x) is None:
                report("转盘开关状态未核实")
                return True
            if not toggle_on(page.image,right_x):
                clicked_ok = page.controller.post_click(right_x,1078).wait().succeeded
                if right_x == 332 and clicked_ok:
                    started = True
                time.sleep(.6)
                page = Panel(context)
            if toggle_on(page.image,right_x) is not True:
                report("开关未确认开启")
                return True
        last_manual_count = None
        stable = 0
        confirmed = False
        for _ in range(105):
            if stop_requested():
                break
            page = Panel(context)
            if finish_receipt(page):
                started = True
                acknowledge_exhausted(
                    page,
                    debit_rec=debit,
                    before_dia=diamonds_before,
                    initial_left=left,
                    initial_price=price,
                    reserve_cap=reserve_amount,
                )
                return True
            if stop_prompt(page):
                started = True
                stable = 0
                cont = page.find("继续", [95, 685, 255, 105])
                if not page.click(cont):
                    page.controller.post_click(222, 739).wait()
                time.sleep(.75)
                continue
            if bag_full_prompt(page):
                if bag_clean_attempts < 2:
                    bag_clean_attempts += 1
                    synth_cnt = _resolve_wheel_bag_full(context, page)
                    if synth_cnt > 0:
                        # 空间已释放：重置稳态计数并重新尝试启动自动转盘
                        stable = 0
                        confirmed = False
                        last_manual_count = None
                        resumed = Panel(context)
                        if wheel_offer(resumed) and toggle_on(resumed.image, 332) is False:
                            resumed.controller.post_click(332, 1078).wait()
                            time.sleep(.6)
                        continue
                bag_full = True
                _cleanup_wheel_modals(context, stop_auto=True)
                break
            if reward_prompt(page):
                started = True
                stable = 0
                claim = page.find("领取|确定|继续", [180, 960, 360, 200])
                if not page.click(claim):
                    page.controller.post_click(360, 1080).wait()
                time.sleep(.75)
                continue
            if start_dialog(page):
                if confirmed:
                    time.sleep(.6)
                    continue
                second = Panel(context)
                if not start_dialog(second):
                    continue
                started = confirmed = second.click(second.find("确认", [370, 682, 245, 112]))
                time.sleep(1)
                continue
            offer = wheel_offer(page)
            if offer:
                remaining, current_price, button = offer
                if remaining == 0:
                    started = True
                    acknowledge_exhausted(
                        page,
                        debit_rec=debit,
                        before_dia=diamonds_before,
                        initial_left=left,
                        initial_price=price,
                        reserve_cap=reserve_amount,
                    )
                    return True
                if remaining > previous or (current_price is not None and current_price not in (0,9,30)):
                    break
                stable = stable + 1 if remaining == previous else 0
                previous = remaining
                if stable >= 2 and last_manual_count != remaining and button and toggle_on(page.image,332):
                    started = True
                    page.click(button)
                    last_manual_count = remaining
                if stable > 12:
                    break
            time.sleep(.55)
        if bag_full:
            report(f"转盘途中背包已满，已安全停止并核销（最近剩余 {previous} 次）")
        else:
            report(f"转盘未核实用尽，最近剩余 {previous} 次")
        return True
    finally:
        if debit.status == "pending":
            if not started:
                SESSION.resolve_spend(debit, clicked=False)
            else:
                _cleanup_wheel_modals(context, stop_auto=True)
                end_page = Panel(context)
                after_dia = _top_diamonds(end_page)
                end_offer = wheel_offer(end_page)
                after_left = end_offer[0] if end_offer and 0 <= end_offer[0] <= left else None
                if not bag_full and end_offer is not None and end_offer[0] > 0 and toggle_on(end_page.image, 332) is True:
                    end_page.controller.post_click(332, 1078).wait()
                    time.sleep(.5)
                    _cleanup_wheel_modals(context, stop_auto=True)
                actual = None
                if diamonds_before is not None and after_dia is not None and 0 <= (diamonds_before - after_dia) <= reserve_amount:
                    actual = diamonds_before - after_dia
                elif after_left is not None:
                    spins_done = max(0, left - after_left)
                    actual = 0 if spins_done == 0 else min(reserve_amount, price + max(0, spins_done - 1) * 30)
                elif diamonds_before is not None and after_dia is not None and after_dia > diamonds_before:
                    # 转盘中奖回钻导致余额净增时，按已消耗次数上限保守估算核销，避免账本永久卡 pending
                    spins_done = max(0, left - previous)
                    actual = 0 if spins_done == 0 else min(reserve_amount, price + max(0, spins_done - 1) * 30)
                if actual is not None:
                    left_tag = after_left if after_left is not None else previous
                    SESSION.reconcile_spend(debit, actual, f"自动转盘提前结束实扣核销 {actual} 钻（剩余 {left_tag} 次）")


try:
    @AgentServer.custom_action("LtDailyWheel")
    class LtDailyWheel(CustomAction):
        def run(self, context, argv):
            return daily_wheel(context)
except NameError:  # pragma: no cover
    pass

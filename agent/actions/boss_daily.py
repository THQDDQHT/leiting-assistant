from __future__ import annotations

import re
import time
import unicodedata
from pathlib import Path

import cv2

from agent.actions.daily_panel import Panel
from agent.core.runtime_state import SESSION
from agent.core.safety_guard import AssetSafetyGuard, OfferFrame
from agent.core.stop import stop_requested
from agent.core.ui_guards import extract_ticket_int, resolve_asset_path
from agent.recognitions.diamond_price_reco import ocr_region_items

VERIFIED_SERIES = {
    "寒霜壁垒": {
        "天龙座": "寒霜壁垒",
        "白鸟座": "辉光折跃弹",
        "仙女座": "急袭歼灭炮",
        "天马座": "星云冰河",
    }
}
COST_ICON = resolve_asset_path("image", "boss_diamond_cost.png")
SINGLE_BOSS_ALLOWED_COSTS = (50, 100)
QUOTA = re.compile(r"当前BOSS(?:今日|本周)还可挑战(\d+)次[,，、]?BOSS模式今日还可挑战(\d+)次")
SINGLE_DIAMOND_PROMPT = re.compile(r"是否消耗(\d{2,3})钻石进行扫荡[?？]?")
SINGLE_PROMPT_ROI = [45, 450, 630, 215]
SINGLE_CANCEL_ROI = [80, 660, 280, 150]
SINGLE_CONFIRM_ROI = [360, 660, 280, 150]
SINGLE_CENTER_OK_ROI = [230, 660, 260, 150]
CARDS = [45, 460, 630, 75]
SLOTS = (318, 410, 493)
SLOTS_BY_CAPACITY = {3: (318, 410, 493), 4: (223, 314, 405, 496)}
CONFIRM = [246, 792, 230, 97]
DETAIL = [10, 179, 575, 94]
BUTTON = [160, 1125, 205, 100]
# Blue item names displayed on the BOSS reward cards. Each can be overridden from the day's bag.
DEFAULT_TARGETS = VERIFIED_SERIES["寒霜壁垒"]
TASK = "sweep_events_and_boss"


def fresh(context, delay=.55):
    time.sleep(delay)
    return Panel(context)


def names(page):
    return sorted((b for b in page.within(CARDS) if re.fullmatch(r"[\u3400-\u9fff]{3,9}",b[4])),
                  key=lambda b: b[0])


def marked(page, x):
    x = max(5, min(714, int(x)))
    b, g, r = page.image[676:688, x - 5 : x + 5].mean(axis=(0, 1))
    return r > 150 and g > 120 and r - b > 80


def middle(box):
    return box[0] + box[2]//2


def _dismiss_item_detail(context, page):
    if page.find("类型", [224, 387, 122, 82]) and page.find("等级", [220, 437, 145, 66]):
        page.controller.post_click(608, 274).wait()
        return fresh(context)
    return page


def choose_card(context, page, wanted=None):
    """The carousel opens at the newest card. One confirmation fills one reward slot."""
    last = None
    for _ in range(24):
        page = _dismiss_item_detail(context, page)
        if stop_requested() or not page.find("目标奖励选择", [190, 345, 340, 90]):
            return False
        cards = names(page)
        if not cards:
            return False
        for b in cards:
            x = middle(b)
            if wanted is not None and b[4] != wanted:
                continue
            if page.find("已选择", [x - 72, 644, 144, 82]):
                if wanted is not None:
                    return "already_selected"
                continue
            page.controller.post_click(x, 683).wait()
            page = _dismiss_item_detail(context, fresh(context))
            updated = page.find(re.escape(b[4]), CARDS)
            check_x = middle(updated) if updated else x
            if not marked(page, check_x):
                return False
            return "picked" if page.click(page.find("确认", CONFIRM)) else False
        current = tuple(b[4] for b in cards)
        if current == last:
            return False
        last = current
        # 慢速短距拖拽（约 1.5 张卡距），杜绝惯性快滑跳过弹窗边缘卡片
        page.controller.post_swipe(520, 685, 250, 685, 850).wait()
        page = fresh(context, .75)
    return False


def reward_order(wanted, newest_first, capacity=3):
    if not wanted or capacity < 1:
        return []
    ordered = list(dict.fromkeys([wanted, *newest_first]))
    return ordered[:capacity] if len(ordered) >= capacity else []


def _pick_any_unselected_card(context, menu):
    """在已打开的「目标奖励选择」弹窗中选取一张未选卡片；若滚偏则向右回滑至新卡端。"""
    picked = choose_card(context, menu, wanted=None)
    if picked:
        return picked
    cur = Panel(context)
    for _ in range(6):
        if stop_requested() or not cur.find("目标奖励选择", [190, 345, 340, 90]):
            return False
        cur.controller.post_swipe(187, 685, 618, 685, 450).wait()
        cur = fresh(context)
        picked = choose_card(context, cur, wanted=None)
        if picked:
            return picked
    return False


def apply_targets(context, page, wanted, capacity=3):
    """Read back all distinct rewards (3 for extreme, 4 for nightmare) and the yellow UP marker before leaving."""
    if not wanted:
        return False
    slots = SLOTS_BY_CAPACITY.get(capacity, SLOTS)
    wanted_ready = False
    for _ in range(capacity + 6):
        if stop_requested():
            return False
        if not page.click(page.find("装备UP", [555, 1015, 165, 125])):
            return False
        menu = fresh(context)
        if menu.find("存在未选择的目标奖励", [60, 515, 600, 120]):
            menu.click(menu.find("确认", [210, 668, 300, 151]))
            menu = fresh(context)
        if not menu.find("装备UP选择", [190, 345, 340, 90]):
            # An empty slot automatically opens「目标奖励选择」for that slot.
            if not wanted_ready:
                res = choose_card(context, menu, wanted)
                if res == "picked":
                    wanted_ready = True
                    page = fresh(context)
                    continue
                if res == "already_selected":
                    wanted_ready = True
                    if not _pick_any_unselected_card(context, Panel(context)):
                        return False
                    page = fresh(context)
                    continue
                return False
            if not _pick_any_unselected_card(context, menu):
                return False
            page = fresh(context)
            continue

        cards = names(menu)
        picked = {b[4]: b for b in cards}
        picked_order = [b[4] for b in cards]
        if capacity > 3 and wanted not in picked:
            menu.controller.post_swipe(618, 685, 187, 685, 500).wait()
            swiped_menu = fresh(context)
            for b in names(swiped_menu):
                if b[4] not in picked:
                    picked[b[4]] = b
                    picked_order.append(b[4])
            menu = swiped_menu

        if capacity == 3:
            boxes = [next((b for b in cards if abs(middle(b) - x) < 75), None) for x in (149, 360, 569)]
            menu.controller.post_click(654, 395).wait()
            page = fresh(context)
            if not page.find("装备UP", [555, 1015, 165, 125]):
                return False
            # Inspect the leading, newest cards. Keep the existing primary in whichever slot holds it.
            page.controller.post_click(slots[0], 1079).wait()
            listing = fresh(context)
            if not listing.find("目标奖励选择", [190, 345, 340, 90]):
                return False
            desired = reward_order(wanted, [b[4] for b in names(listing)], capacity=3)
            listing.controller.post_click(654, 395).wait()
            page = fresh(context)
            if len(desired) != 3:
                return False
            missing = [n for n in desired if n not in picked]
            if missing:
                slot = next((i for i, b in enumerate(boxes) if b is None or b[4] not in desired), None)
                if slot is None:
                    return False
                page.controller.post_click(slots[slot], 1079).wait()
                if not choose_card(context, fresh(context), missing[0]):
                    return False
                page = fresh(context)
                continue
            page.click(page.find("装备UP", [555, 1015, 165, 125]))
            menu = fresh(context)
        else:
            desired = picked_order
            if wanted not in picked:
                menu.controller.post_click(654, 395).wait()
                page = fresh(context)
                if not page.find("装备UP", [555, 1015, 165, 125]):
                    return False
                page.controller.post_click(slots[0], 1079).wait()
                res = choose_card(context, fresh(context), wanted)
                if not res:
                    return False
                wanted_ready = True
                page = fresh(context)
                continue

        primary = menu.find(re.escape(wanted), CARDS)
        if not primary and capacity > 3:
            menu.controller.post_swipe(187, 685, 618, 685, 500).wait()
            menu = fresh(context)
            primary = menu.find(re.escape(wanted), CARDS)
        if not primary:
            return False
        x = middle(primary)
        if not marked(menu, x):
            menu.controller.post_click(x, 683).wait()
            menu = fresh(context)
            updated_primary = menu.find(re.escape(wanted), CARDS)
            x = middle(updated_primary) if updated_primary else x
        if not marked(menu, x) or not menu.click(menu.find("确认", CONFIRM)):
            return False
        saved = fresh(context)
        if not saved.click(saved.find("装备UP", [555, 1015, 165, 125])):
            return False
        saved = fresh(context)
        selected = saved.find(re.escape(wanted), CARDS)
        if not selected and capacity > 3:
            saved.controller.post_swipe(618, 685, 187, 685, 500).wait()
            saved = fresh(context)
            selected = saved.find(re.escape(wanted), CARDS)
        if capacity == 3 and {b[4] for b in names(saved)} != set(desired):
            return False
        if not selected or not marked(saved, middle(selected)):
            return False
        saved.controller.post_click(654, 395).wait()
        time.sleep(.5)
        return desired
    return False


def read_quote(page, icon):
    title = page.find(r"扫荡[-－—].+", [110,218,505,100])
    quantity = page.find(r"扫荡\d+次", [248,719,225,82])
    line = "".join(b[4] for b in sorted(page.within([31,790,660,49]),key=lambda b:b[0])).replace(" ","")
    quota = QUOTA.fullmatch(line)
    if not (title and quantity and quota and page.find("扫荡需要花费[：:]?",[90,842,275,61])):
        return None
    n = int(re.search(r"\d+",quantity[4])[0])
    local, global_left = map(int, quota.groups())
    if n < 1 or n > min(local,global_left) or n > 12:
        return None
    # Match the diamond immediately to the left of its own numeric price, excluding gold and tickets.
    crop = page.image[849:899,298:616]
    if icon is None:
        return None
    _,score,_,point = cv2.minMaxLoc(cv2.matchTemplate(crop,icon,cv2.TM_CCOEFF_NORMED))
    price = confidence = None
    if score >= .87:
        x = 298 + point[0] + icon.shape[1]
        # 紧贴钻石图标右侧截框；若右侧存在黄色体力闪电图标（如「50 ⚡37」并排），在闪电左边缘前截断，避免混入体力数字
        roi_w = 58
        if getattr(page.image, "ndim", 0) == 3 and page.image.shape[0] >= 896 and page.image.shape[1] >= x + 78:
            band = page.image[852:894, x + 28 : x + 78].astype(int)
            bb, bg, br = band.transpose(2, 0, 1)
            yellow_col = ((br > 175) & (bg > 140) & (bb < 95) & ((br - bb) > 90)).sum(axis=0)
            hit_cols = [idx for idx, cnt in enumerate(yellow_col.tolist()) if cnt >= 6]
            if hit_cols:
                roi_w = max(34, min(68, 28 + hit_cols[0] - 2))
        hits = ocr_region_items(page.context, page.image, [x, 850, roi_w, 46])
        digits = [(int(t), c) for t, c in hits if re.fullmatch(r"\d{1,4}", t)]
        if len(digits) != 1:
            return None
        price, confidence = digits[0]
    return title[4],n,global_left,price,confidence


def balance(page):
    box = page.find(r"\d+",[401,8,142,57])
    return int(box[4]) if box else None


def second_amount(page, icon):
    if not (page.find("是否使用",[91,516,286,97]) and
            page.find("每次蓝色品质装备的出现概率与单次出击一致",[35,592,650,90]) and
            page.find("确认",[371,671,265,134])):
        return None
    line = page.find(r"[xX×]\d+进行扫荡[?？]?",[322,522,323,104])
    if not line or icon is None:
        return None
    crop = page.image[539:600,276:358]
    _,score,_,_ = cv2.minMaxLoc(cv2.matchTemplate(crop,icon,cv2.TM_CCOEFF_NORMED))
    return int(re.search(r"\d+",line[4])[0]) if score>=.85 else None


def submit(context, page, tickets, icon):
    previous = None
    pending = next((rec for rec in SESSION.spend_records if rec.status=="pending"),None)
    if pending:
        # A matching, unsubmitted second prompt can be cancelled and repriced.
        if pending.action_kind!="boss_sweep" or second_amount(page,icon)!=pending.amount:
            return 0,None,"前次扣钻待核实"
        check=fresh(context)
        if second_amount(check,icon)!=pending.amount or not check.click(check.find("取消",[92,673,257,135])):
            return 0,None,"前次付款确认框未能核对"
        page=fresh(context)
        previous=pending
    first = read_quote(page,icon)
    if not first:
        return 0,None,"扫荡报价或次数未能辨认"
    title,n,left,amount,_ = first
    if amount is None and not (tickets is not None and n<=tickets):
        return 0,None,"免费门票不足，未识别到钻石图标和对应价格"
    before = balance(page)
    page = fresh(context)
    second = read_quote(page,icon)
    if not second or second[:4]!=first[:4] or stop_requested():
        return 0,None,"两帧扫荡报价不一致"
    button = page.find("扫荡",[202,898,312,97])
    if not page.warm(button):
        return 0,None,"扫荡确认键未就绪"
    debit = None
    if amount is not None:
        if amount<=0 or before is None or before<amount or balance(page)!=before:
            return 0,None,"当前余额未核实"
        frames = [OfferFrame((title,), (str(amount),),q[4]) for q in (first,second)]
        if previous and amount!=previous.amount:
            return 0,None,"重新核价与前次报价不同"
        guard=AssetSafetyGuard(SESSION)
        if previous:
            # Cancellation has returned to the original unsubmitted quote.
            SESSION.resolve_spend(previous,clicked=False)
        multi_allowed = tuple(range(50, max(50, n * 200) + 1, 50))
        decision=guard.evaluate_purchase(frames,allowed_costs=multi_allowed,required_keywords=["扫荡"])
        if not decision.approved:
            return 0,None,decision.reason
        try:
            debit=SESSION.reserve_spend("boss_sweep",amount,f"{title} {n}次，剩余{left}，付款前{before}钻")
        except RuntimeError as error:
            return 0,None,str(error)
    if stop_requested():
        if debit:
            SESSION.resolve_spend(debit,clicked=False)
        return 0,None,"外部停止"
    if stop_requested():
        if debit:
            SESSION.resolve_spend(debit,clicked=False)
        return 0,None,"外部停止"
    if not button:
        if debit:
            SESSION.resolve_spend(debit,clicked=False)
        return 0,None,"扫荡确认键缺失"
    bx,by,bw,bh=button[:4]
    if not page.controller.post_click(bx+bw//2,by+bh//2).wait().succeeded:
        return 0,None,"扫荡提交结果待核实"
    from agent.actions.sweep_planner import LtSweepPlannerAction
    confirmed = False
    for _ in range(8):
        page = fresh(context,.85)
        if debit and not confirmed and second_amount(page,icon)==amount:
            second_page=fresh(context)
            if second_amount(second_page,icon)!=amount:
                return 0,None,"第二次确认的价格发生变化"
            confirmed=second_page.click(second_page.find("确认",[371,671,265,134]))
            if not confirmed:
                return 0,None,"BOSS二次确认未核实"
            continue
        if debit and balance(page) is not None and before-balance(page)==amount:
            SESSION.resolve_spend(debit,clicked=True)
            LtSweepPlannerAction._dismiss_sweep_result_overlay(context,page.controller,claim_double=False)
            return n,left-n,"已核对钻石差额"
        if not debit:
            state=LtSweepPlannerAction._dismiss_sweep_result_overlay(context,page.controller,claim_double=False)
            after=fresh(context)
            box=after.find(r"[xX×]\d+",[578,251,136,57])
            after_t = extract_ticket_int(box[4]) if box else None
            if state=="swept" or (after_t is not None and tickets is not None and tickets - after_t == n):
                return n,left-n,"已核对免费扫荡"
        if debit:
            # Close only a recognized reward overlay so the post-purchase balance becomes visible.
            if page.find("点击屏幕继续|点击任意位置继续|点击屏幕关闭", [45,850,635,380]):
                page.controller.post_click(360,1080).wait()
    return 0,None,"扫荡结果待核实"


def _read_remaining_count(page) -> int | None:
    """读取空间站详情页「今日剩余X次 / 本周剩余X次」，兼容 PP-OCR 拆框与全角数字。"""
    boxes = sorted(page.within([428, 881, 276, 73]), key=lambda b: b[0])
    if not boxes:
        return None
    norm = re.sub(r"\s+", "", unicodedata.normalize("NFKC", "".join(b[4] for b in boxes)))
    m = re.search(r"(?:今日|本周)剩余(\d+)次", norm)
    return int(m.group(1)) if m else None


def _modal_prompt_text(page) -> str:
    boxes = sorted(page.within(SINGLE_PROMPT_ROI), key=lambda b: (b[1], b[0]))
    if not boxes:
        return ""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", "".join(b[4] for b in boxes)))


def _is_daily_exhausted_modal(page) -> bool:
    """识别全模式今日次数耗尽提示框（「今日已用尽，明天再来继续挑战吧」+ 居中「确认」）。"""
    prompt = _modal_prompt_text(page)
    if not prompt or "钻石" in prompt or "是否消耗" in prompt:
        return False
    if not re.search(r"今日.*已用[尽完]|明天再来继续挑战|挑战次数已用[尽完]", prompt):
        return False
    return bool(page.find("确认|确定", SINGLE_CENTER_OK_ROI)) and not bool(page.find("取消", SINGLE_CANCEL_ROI))


def _is_uncleared_stage_modal(page) -> bool:
    """识别未首通不可扫荡提示框（「挑战通过一次关卡后，才可以进行扫荡」+ 居中「确认」）。"""
    prompt = _modal_prompt_text(page)
    if not prompt or not re.search(r"挑战通过一次关卡|才可以进行扫荡", prompt):
        return False
    return bool(page.find("确认|确定", SINGLE_CENTER_OK_ROI))


def read_single_diamond_prompt(page):
    """识别门票为 0 时点击扫荡弹出的单次确认框（如「今日[门票]已用完，是否消耗100钻石进行扫荡？」）。"""
    items = ocr_region_items(page.context, page.image, SINGLE_PROMPT_ROI)
    if not items:
        return None
    merged = "".join(re.sub(r"\s+", "", t) for t, _ in items)
    m = SINGLE_DIAMOND_PROMPT.search(merged)
    if not m:
        return None
    confirm_btn = page.find("确认|确定", SINGLE_CONFIRM_ROI)
    cancel_btn = page.find("取消", SINGLE_CANCEL_ROI)
    if not confirm_btn or not cancel_btn:
        return None
    amount = int(m.group(1))
    rel_scores = [c for t, c in items if any(k in t for k in ("消耗", "钻石", "扫荡", str(amount)))]
    confidence = min(rel_scores) if rel_scores else min(c for _, c in items)
    raw_texts = tuple(t for t, _ in items)
    return amount, confidence, confirm_btn, cancel_btn, raw_texts


def submit_single_diamond_prompt(context, page, *, station: str, tier: str, rem_before: int | None):
    """在双帧安全护栏保护下处理单次钻石扫荡确认框（如噩梦 100 钻 / 单次 50 钻）。"""
    first = read_single_diamond_prompt(page)
    if not first:
        return 0, False, "单次钻石扫荡框未识别"
    amount, conf1, _, cancel_btn = first[:4]
    raw1 = first[4] if len(first) > 4 else (f"{station}({tier})是否消耗{amount}钻石进行扫荡",)
    if not SESSION.allows_spend("boss_sweep") or not SESSION.can_spend(amount):
        page.click(cancel_btn)
        return 0, True, "免费门票已用完"
    before = balance(page)
    second_page = fresh(context)
    second = read_single_diamond_prompt(second_page)
    if not second or second[0] != amount or stop_requested():
        second_page.click(second_page.find("取消", SINGLE_CANCEL_ROI))
        return 0, False, "两帧单次钻石扫荡报价不一致"
    _, conf2, confirm_btn, cancel_btn2 = second[:4]
    raw2 = second[4] if len(second) > 4 else (f"{station}({tier})是否消耗{amount}钻石进行扫荡",)
    if amount <= 0 or before is None or before < amount or balance(second_page) != before:
        second_page.click(cancel_btn2)
        return 0, False, "当前余额未核实"
    frames = [
        OfferFrame(raw1, (str(amount),), conf1),
        OfferFrame(raw2, (str(amount),), conf2),
    ]
    decision = AssetSafetyGuard(SESSION).evaluate_purchase(
        frames, allowed_costs=SINGLE_BOSS_ALLOWED_COSTS, required_keywords=["钻石", "扫荡"]
    )
    if not decision.approved:
        second_page.click(cancel_btn2)
        return 0, False, decision.reason
    try:
        debit = SESSION.reserve_spend("boss_sweep", amount, f"{station}({tier}) 单次扫荡，付款前{before}钻")
    except RuntimeError as error:
        second_page.click(cancel_btn2)
        return 0, False, str(error)
    if stop_requested():
        SESSION.resolve_spend(debit, clicked=False)
        return 0, False, "外部停止"
    if not confirm_btn:
        SESSION.resolve_spend(debit, clicked=False)
        return 0, False, "单次钻石扫荡确认键缺失"
    if not second_page.click(confirm_btn):
        return 0, False, "单次钻石扫荡提交待核实"
    from agent.actions.sweep_planner import LtSweepPlannerAction

    for _ in range(8):
        after = fresh(context, .85)
        after_bal = balance(after)
        if after_bal is not None and before - after_bal == amount:
            SESSION.resolve_spend(debit, clicked=True)
            LtSweepPlannerAction._dismiss_sweep_result_overlay(context, after.controller, claim_double=False)
            return 1, False, "已核对单次钻石扫荡"
        state = LtSweepPlannerAction._dismiss_sweep_result_overlay(context, after.controller, claim_double=False)
        chk = fresh(context, .55)
        chk_bal = balance(chk)
        chk_rem = _read_remaining_count(chk)
        if chk_bal is not None and before - chk_bal == amount:
            SESSION.resolve_spend(debit, clicked=True)
            return 1, False, "已核对单次钻石扫荡"
        if state == "swept" and rem_before is not None and chk_rem is not None and chk_rem < rem_before and chk_bal is not None and chk_bal <= before:
            diff = before - chk_bal
            actual = diff if 0 <= diff <= amount else amount
            SESSION.reconcile_spend(debit, actual, f"{station}({tier}) 单次扫荡，实扣 {actual} 钻")
            return 1, False, "已核对单次钻石扫荡"
    return 0, False, "单次钻石扫荡结果待核实"


def _is_boss_hub(page, stations) -> bool:
    if page.find("超限模式|限模式", [170, 1127, 370, 123]):
        return True
    return any(page.find(reg + "空间站", [28, 310, 665, 807]) for _, reg, _ in stations)


def _return_to_boss_hub(context, stations):
    for _ in range(8):
        if stop_requested():
            return None
        page = Panel(context)
        if _is_boss_hub(page, stations):
            return page
        if page.find("类型", [224, 387, 122, 82]) and page.find("等级", [220, 437, 145, 66]):
            page.controller.post_click(608, 274).wait()
            time.sleep(.6)
            continue
        if page.find(r"扫荡[-－—].+", [110, 218, 505, 100]):
            page.controller.post_click(655, 269).wait()
            time.sleep(.6)
            continue
        if read_single_diamond_prompt(page) is not None:
            if page.click(page.find("取消", SINGLE_CANCEL_ROI)):
                time.sleep(.6)
                continue
        if _is_daily_exhausted_modal(page) or _is_uncleared_stage_modal(page):
            if page.click(page.find("确认|确定", SINGLE_CENTER_OK_ROI)):
                time.sleep(.6)
                continue
        if page.find("目标奖励选择|装备UP选择", [190, 345, 340, 90]):
            page.controller.post_click(654, 395).wait()
            time.sleep(.6)
            continue
        # 仅在确认仍处于空间站详情页时点一次「返回」；若处于转场过渡帧则等待渲染，绝不早退或连点两次返回！
        if any(re.search(r"几率掉落|敌方战力|装备UP|扫荡特权", b[4]) for b in page.within([40, 880, 660, 390])):
            if page.click(page.find("返回", [540, 1155, 180, 125])):
                time.sleep(1.0)
                continue
        time.sleep(.5)
    return Panel(context)


def configure_stations(context,targets=None):
    from agent.actions.equipment_growth import todays_targets
    from agent.actions.sweep_planner import BOSS_STATIONS,classify_boss_tier
    targets=(todays_targets() or DEFAULT_TARGETS) if targets is None else targets
    configured={}
    rewards={}
    for station,wanted in targets.items():
        if stop_requested():
            break
        meta=next(((reg,xy) for label,reg,xy in BOSS_STATIONS if station in label),None)
        if not meta:
            continue
        page=_return_to_boss_hub(context,BOSS_STATIONS)
        if page is None:
            break
        pattern,fallback_xy=meta
        if not page.click(page.find(pattern+"空间站",[28,310,665,807])):
            if _is_boss_hub(page,BOSS_STATIONS):
                page.controller.post_click(*fallback_xy).wait()
            else:
                continue
        page=fresh(context,.95)
        done_tiers=set()
        for _ in range(6):
            header="".join(b[4] for b in page.within(DETAIL))
            tier=classify_boss_tier(header)
            if tier=="nightmare" and "nightmare" not in done_tiers:
                done_tiers.add("nightmare")
                picked_nm=apply_targets(context,page,wanted,capacity=4)
                if picked_nm:
                    rewards[f"{station}(噩梦)"]=picked_nm
                page=fresh(context)
            elif tier=="extreme" and "extreme" not in done_tiers:
                done_tiers.add("extreme")
                picked=apply_targets(context,page,wanted,capacity=3)
                if picked:
                    configured[station]=wanted
                    rewards[station]=picked
                page=fresh(context)
            if {"nightmare","extreme"}.issubset(done_tiers):
                break
            if stop_requested():
                break
            arrow_x = 35 if tier == "nightmare" else 685
            page.controller.post_click(arrow_x, 560).wait()
            page=fresh(context,.85)
        _return_to_boss_hub(context,BOSS_STATIONS)
    SESSION.update_task_evidence("configure_boss_rewards",status="completed" if targets and configured==targets else "incomplete",
        metrics={"分站三格及主UP已复核":configured,"每站三件奖励":rewards,"计划分站":targets})
    return True


def run_boss(context, targets=None, resume=False, configure_up=False):
    from agent.actions.equipment_growth import todays_targets
    if targets is None:
        targets = todays_targets() if configure_up else {}
    from agent.actions.sweep_planner import BOSS_STATIONS, classify_boss_tier
    page = Panel(context)
    total, left, reason = 0,None,"未读到全模式剩余次数"
    saw_zero_quota = False
    had_station_error = False
    icon = cv2.imread(str(COST_ICON))
    if resume:
        tickets_box=page.find(r"[xX×]\d+",[578,251,136,57])
        t_val = extract_ticket_int(tickets_box[4]) if tickets_box else 0
        total,left,reason=submit(context,page,t_val or 0,icon)
    else:
        if targets:
            stations = sorted(BOSS_STATIONS,key=lambda s:next((i for i,k in enumerate(targets) if k in s[1] or k in s[0]),99))
        else:
            stations = list(BOSS_STATIONS)
        for station,pattern,fallback_xy in stations:
            if targets and not any(k in station for k in targets):
                continue
            if left==0 or stop_requested() or any(r.status=="pending" for r in SESSION.spend_records):
                break
            page=_return_to_boss_hub(context,BOSS_STATIONS)
            if page is None:
                had_station_error = True
                break
            if not page.click(page.find(pattern+"空间站",[35,332,650,770])):
                if _is_boss_hub(page,BOSS_STATIONS):
                    page.controller.post_click(*fallback_xy).wait()
                else:
                    had_station_error = True
                    continue
            page=fresh(context,1)
            seen=set()
            for _ in range(6):
                if stop_requested():
                    break
                text="".join(b[4] for b in page.within(DETAIL))
                tier=classify_boss_tier(text)
                rem_count=_read_remaining_count(page)
                if rem_count==0:
                    saw_zero_quota=True
                if tier in ("extreme","nightmare") and rem_count and tier not in seen:
                    seen.add(tier)
                    if configure_up and targets:
                        target=next((v for k,v in targets.items() if k in station),None)
                        cap=4 if tier=="nightmare" else 3
                        picked=apply_targets(context,page,target,capacity=cap) if target else None
                        if not picked:
                            reason=station+"目标奖励未核实"
                            break
                        SESSION.update_task_evidence(TASK,metrics={"当前BOSS目标奖励":picked,"当前BOSS装备UP":target})
                        page=Panel(context)
                    ticket=page.find(r"[xX×]\d+",[578,251,136,57])
                    tickets=extract_ticket_int(unicodedata.normalize("NFKC",ticket[4])) if ticket else None
                    if (tickets is None or tickets == 0) and (not SESSION.allows_spend("boss_sweep") or SESSION.diamonds_remaining_budget < 50):
                        reason="免费门票已用完"
                        break
                    button=page.find("扫荡",BUTTON)
                    if page.warm(button) and page.click(button):
                        page=fresh(context,1)
                        if _is_daily_exhausted_modal(page):
                            page.click(page.find("确认|确定",SINGLE_CENTER_OK_ROI))
                            time.sleep(.5)
                            left=0
                            saw_zero_quota=True
                            reason="今日BOSS可挑战次数已用完"
                            break
                        if _is_uncleared_stage_modal(page):
                            page.click(page.find("确认|确定",SINGLE_CENTER_OK_ROI))
                            time.sleep(.5)
                            arrow_x=35 if tier=="nightmare" else 685
                            page.controller.post_click(arrow_x,560).wait()
                            page=fresh(context,.9)
                            continue
                        if "存在未选择的目标奖励" in _modal_prompt_text(page):
                            reason=station+"存在未选择的目标奖励（已保留用户养成配置，未自动覆盖）"
                            page.click(page.find("确认|确定",[210,660,430,150]))
                            break
                        if read_single_diamond_prompt(page) is not None:
                            n_single,stop_paid,reason=submit_single_diamond_prompt(
                                context,page,station=station,tier=tier,rem_before=rem_count
                            )
                            total+=n_single
                            if stop_paid or not n_single:
                                break
                            page=fresh(context)
                            after_rem=_read_remaining_count(page)
                            if left is not None and left>0:
                                left=max(0,left-n_single)
                            if after_rem==0:
                                saw_zero_quota=True
                            elif after_rem is not None and after_rem>0:
                                if left==0:
                                    break
                                seen.discard(tier)
                                continue
                            if left==0:
                                break
                            arrow_x=35 if tier=="nightmare" else 685
                            page.controller.post_click(arrow_x,560).wait()
                            page=fresh(context,.9)
                            continue
                        has_quote_modal=bool(page.find(r"扫荡[-－—].+",[110,218,505,100]))
                        if not has_quote_modal and page.find("恭喜获得|获得奖励|扫荡完成|CONGRATULATIONS",[60,180,600,320]):
                            from agent.actions.sweep_planner import LtSweepPlannerAction
                            state=LtSweepPlannerAction._dismiss_sweep_result_overlay(context,page.controller,claim_double=False)
                            after=fresh(context)
                            after_rem=_read_remaining_count(after)
                            if state=="swept" or (after_rem is not None and after_rem<rem_count) or not after.warm(after.find("扫荡",BUTTON)):
                                total+=1
                                reason="已核对直接扫荡结算"
                                page=after
                                arrow_x=35 if tier=="nightmare" else 685
                                page.controller.post_click(arrow_x,560).wait()
                                page=fresh(context,.9)
                                continue
                        if tickets and (quote:=read_quote(page,icon)) and quote[1]>tickets:
                            from agent.actions.sweep_planner import LtSweepPlannerAction
                            if not LtSweepPlannerAction._clamp_boss_modal_to_free_tickets(context,page.controller,max_free_tickets=tickets):
                                reason="免费门票与扫荡数量未核对"
                                break
                            page=fresh(context)
                        n,left,reason=submit(context,page,tickets,icon)
                        total+=n
                        if not n or left==0:
                            break
                        # Re-enter this tier when the free batch was smaller than the daily allowance.
                        seen.discard(tier)
                        page=fresh(context)
                        continue
                arrow_x=35 if tier=="nightmare" else 685
                page.controller.post_click(arrow_x,560).wait()
                page=fresh(context,.9)
            if not any(r.status=="pending" for r in SESSION.spend_records):
                _return_to_boss_hub(context,BOSS_STATIONS)
    all_checked_exhausted = (
        left == 0
        or (
            left is None
            and saw_zero_quota
            and not had_station_error
            and not stop_requested()
            and reason in ("未读到全模式剩余次数", "已检查站点当前无剩余次数", "已核对单次钻石扫荡", "已核对直接扫荡结算")
            and not any(r.status == "pending" for r in SESSION.spend_records)
        )
    )
    if left is None and saw_zero_quota and reason == "未读到全模式剩余次数":
        reason = "已检查站点当前无剩余次数"
    target_task = "sweep_boss_quote" if resume else TASK
    prev_rec = SESSION.task_results.get(target_task)
    prev_prefix = (
        f"{prev_rec.message}｜"
        if (not resume and prev_rec and prev_rec.message and prev_rec.message.startswith("活动["))
        else ""
    )
    boss_msg = "今日BOSS可挑战次数已用完" if all_checked_exhausted else reason
    SESSION.update_task_evidence(
        target_task,
        status="completed" if all_checked_exhausted else "incomplete",
        message=f"{prev_prefix}{boss_msg}",
        metrics={
            "BOSS扫荡": total,
            "BOSS全模式今日剩余": 0 if all_checked_exhausted and left is None else left,
            "BOSS回执": reason,
        },
    )
    return True


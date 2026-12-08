from __future__ import annotations

import re
import time
from functools import lru_cache
from pathlib import Path

import numpy as np

from agent.actions.daily_panel import Panel
from agent.actions.sweep_planner import LtSweepPlannerAction
from agent.actions.warehouse_clean import _close_modal_until_gone
from agent.core.runtime_state import SESSION
from agent.core.stop import stop_requested
from agent.core.ui_guards import get_controller, resolve_asset_path
from agent.recognitions.diamond_price_reco import ocr_region_texts

TAB_X = {3: 145, 4: 360, 5: 575}
ICON_X = (144, 252, 360, 468)


def next_material(stocks, unavailable, target=100):
    candidates = [(count, star, slot) for (star, slot),count in stocks.items()
                  if count is not None and 0 <= count < target and (star, slot) not in unavailable]
    if not candidates:
        return None
    _, star, slot = min(candidates)
    return star, slot


@lru_cache(maxsize=1)
def digit_samples():
    import cv2
    path=resolve_asset_path("image", "material_stock_digits.png")
    image=cv2.imread(str(path),cv2.IMREAD_GRAYSCALE)
    if image is None:
        return {}
    samples={}
    for i in range(10):
        for row in range(0,image.shape[0],20):
            cell=image[row:row+20,16*i:16*(i+1)]>0
            ys,xs=np.where(cell)
            if xs.size:
                samples.setdefault(i,[]).append(cell[:ys.max()+1,:xs.max()+1].astype("uint8"))
    return samples


def stock_digits(mask):
    import cv2
    _,labels,stats,_=cv2.connectedComponentsWithStats(mask)
    components=sorted([(x,y,w,h,i) for i,(x,y,w,h,a) in enumerate(stats[1:],1)
                       if 10<=h<=16 and 3<=w<=15],key=lambda c:c[0])
    if not 1<=len(components)<=4:
        return None
    result=""
    for x,y,w,h,i in components:
        glyph=(labels[y:y+h,x:x+w]==i).astype("uint8")
        distances=[]
        for digit,forms in digit_samples().items():
            scores=[float(np.mean(glyph!=cv2.resize(ref,(w,h),interpolation=cv2.INTER_NEAREST)))
                    for ref in forms if abs(w-ref.shape[1])<=2]
            if scores:
                distances.append((min(scores),digit))
        distances.sort()
        if not distances or distances[0][0]>.09 or (len(distances)>1 and distances[1][0]-distances[0][0]<.05):
            if not (len(distances)==1 and distances[0][1]==1 and w<=5 and distances[0][0]<.21):
                return None
        result+=str(distances[0][1])
    return int(result)


def stock_numbers(context, image):
    import cv2
    values = []
    for x in ICON_X:
        crop = image[328:357, x-25:x+39].astype(int)
        b, g, r = crop.transpose(2, 0, 1)
        digits = ((r>170) & (g>125) & (r-b>100) & (g-b>65)).astype("uint8")
        known=stock_digits(digits[7:21].copy())
        if known is not None:
            values.append(known)
            continue
        # Numbers are drawn along a fixed 14-pixel baseline. Remove highlights from the item art.
        digits=digits[7:21]
        ys, xs = np.nonzero(digits)
        amount = None
        if len(xs) >= 8:
            glyph = 255 - 255*digits[ys.min():ys.max()+1, xs.min():xs.max()+1]
            zoom = cv2.resize(glyph, None, fx=4, fy=4, interpolation=cv2.INTER_NEAREST)
            canvas = np.full_like(image, 255)
            h,w = zoom.shape
            canvas[35:35+h, 40:40+w] = zoom[:,:,None]
            words,_ = ocr_region_texts(context, canvas, [5, 5, w+75, h+65])
            text = "".join(words).replace(" ", "")
            _,_,components,_=cv2.connectedComponentsWithStats(digits)
            glyph_count=sum(10<=h<=16 and 3<=w<=15 for x,y,w,h,area in components[1:])
            if re.fullmatch(r"\d{1,4}",text) and len(text)==glyph_count:
                amount = int(text)
        values.append(amount)
    return values


def tab_active(image, star):
    x = TAB_X[star]
    b,g,r = image[210:216,x-38:x-22].mean(axis=(0,1))
    return b > 170 and g > 133 and b-r > 45


def select_tab(context, star):
    page = Panel(context)
    if not page.find("快速扫荡", [190, 70, 340, 106]):
        return None
    if not page.find(f"{star}星材料", [20, 192, 681, 78]):
        return None
    if not tab_active(page.image,star):
        page.controller.post_click(TAB_X[star],224).wait()
        time.sleep(.45)
        page = Panel(context)
    return page if tab_active(page.image,star) else None


def run_materials(context):
    page = Panel(context)
    if not page.find("3星材料", [20,192,681,78]):
        normal = page.find("普通", [432,1080,145,125])
        if normal:
            page.click(normal)
            time.sleep(.7)
        page = Panel(context)
        advance = page.find("进阶材料", [22,1080,230,145])
        if advance:
            page.click(advance)
            time.sleep(.6)
    stocks, unavailable = {}, set()
    for star in TAB_X:
        page = select_tab(context,star)
        if page:
            stocks.update({(star,i):n for i,n in enumerate(stock_numbers(context,page.image))})
    done = 0
    reason = "读数已达标"
    for _ in range(80):
        if stop_requested():
            reason = "外部停止"
            break
        target = next_material(stocks,unavailable)
        if target is None:
            if len(stocks)!=12 or None in stocks.values() or unavailable:
                reason = "部分材料读数或可扫关卡未确认"
            break
        star,slot = target
        page = select_tab(context,star)
        if not page:
            reason = "材料星级未确认"
            break
        before = stock_numbers(context,page.image)
        if before[slot] != stocks[target]:
            stocks[target] = before[slot]
            continue
        x = ICON_X[slot]
        page.controller.post_click(x,315).wait()
        time.sleep(.65)
        page = Panel(context)
        # The yellow pointer below the selected icon identifies the active filter.
        b,g,r = page.image[364:376,x-9:x+10].astype(int).transpose(2,0,1)
        if ((r>170)&(g>115)&(r-b>90)).sum()<12:
            unavailable.add(target)
            continue
        selected = None
        for box in page.within([470,380,215,670]):
            if not re.fullmatch(r"扫荡\s*\d+", box[4]) or not page.warm(box):
                continue
            if page.find(r"今日剩余[1-9]\d*次", [451,box[1]-85,244,78]):
                selected=box
                break
        if not selected:
            unavailable.add(target)
            continue
        if not page.click(selected):
            reason="触控未确认"
            break
        time.sleep(.9)
        state=LtSweepPlannerAction._dismiss_sweep_result_overlay(context,page.controller,claim_double=True)
        if state == "no_stamina":
            reason="体力不足"
            break
        if state == "backpack_full":
            continue
        page = select_tab(context,star)
        if not page:
            reason="扫荡后未回到材料面板"
            break
        after=stock_numbers(context,page.image)
        if state!="swept" and not (after[slot] is not None and after[slot]>before[slot]):
            reason="扫荡回执未确认"
            break
        done+=1
        stocks.update({(star,i):n for i,n in enumerate(after)})
        SESSION.update_task_evidence("sweep_advance_materials",metrics={"进阶材料扫荡":done})
    else:
        reason="本轮遍历上限"
    SESSION.update_task_evidence("sweep_advance_materials",
        status="completed" if reason=="读数已达标" else "incomplete",message=reason,
        metrics={"进阶材料扫荡":done, "各星库存":{str(s):[stocks.get((s,i)) for i in range(4)] for s in TAB_X}})
    if not stop_requested():
        _close_modal_until_gone(context,get_controller(context),"快速扫荡",[190,75,340,105],(654,140))
    return True


try:
    from maa.agent.agent_server import AgentServer
    from maa.custom_action import CustomAction

    @AgentServer.custom_action("LtAdvanceMaterials")
    class LtAdvanceMaterials(CustomAction):
        def run(self,context,argv):
            return run_materials(context)
except ImportError:  # pragma: no cover
    pass

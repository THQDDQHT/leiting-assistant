from __future__ import annotations

import re
import time

import cv2
import numpy as np

from agent.actions.daily_panel import Panel
from agent.core.runtime_state import SESSION
from agent.core.stop import stop_requested

TASK = "daily_rotating_events"


def screen(context, delay=.55):
    time.sleep(delay)
    return Panel(context)


def reward(context, page):
    if not page.find("恭喜获得|获得奖励", [115, 175, 493, 199]):
        return False
    # 兼容居中「领取」(361, 1079) 与左键「确定」(177, 1077)，严格排除右侧「再抽1次」(518, 1078)
    button = page.find("领取|确定", [100, 905, 330, 287])
    return bool(button and page.click(button))


def open_thunder_shop(page):
    return page.click(page.find("惊雷入阵", [0, 505, 135, 126]))


def event_shop(context, page):
    """Only the explicit free button may be pressed, even when diamond and cash bundles share the list."""
    if not open_thunder_shop(page):
        return 0, "未开放", page
    claimed, status = 0, "免费档未识别"
    for _ in range(6):
        if stop_requested():
            break
        page = screen(context)
        if not any("雷暴涡芯" in b[4] for b in page.within([0, 490, 561, 87])):
            break
        free = page.find("免费|免费领取|每日免费", [465, 565, 245, 566])
        if free:
            # 双帧确认同一行高度仍是「免费」，绝不误触 6 元 / 500 钻付费档
            btn_roi = [465, max(540, free[1] - 25), 245, free[3] + 50]
            verify = screen(context)
            v_free = verify.find("免费|免费领取|每日免费", btn_roi)
            if v_free and verify.click(v_free):
                after = screen(context, .8)
                if reward(context, after):
                    claimed, status = 2, "免费档领取成功"
                elif after.find("已售罄", btn_roi):
                    claimed, status = 2, "免费档由可领变为已售罄"
                break
        if any(b[4].strip() == "已售罄" for b in page.within([465, 565, 245, 566])) or any(
            re.fullmatch(r"每日限量[：:]\s*0", b[4].strip()) for b in page.within([455, 565, 250, 566])
        ):
            status = "每日免费档已售罄"
            break
        page.controller.post_swipe(392, 1130, 392, 640, 490).wait()
    page = screen(context)
    if any("雷暴涡芯" in b[4] for b in page.within([0, 490, 561, 87])):
        page.controller.post_click(650, 504).wait()
    page = screen(context, 1.2)
    for _ in range(8):
        if stop_requested() or vortex_count(page) is not None:
            break
        page = screen(context, .7)
    return claimed, status, page


def vortex_count(page):
    if not (page.find("寻宝一次", [73, 1060, 265, 108]) and page.find("寻宝十次", [392, 1060, 264, 108])):
        return None
    field = page.find(r"[xX×+＋]?\d{1,4}", [320, 779, 95, 81])
    return int(re.search(r"\d+", field[4])[0]) if field else None


def _thunder_daily_remaining(page) -> int | None:
    box = page.find(r"今日剩余次数[：:]?\d{1,4}", [200, 1165, 320, 60])
    if not box:
        return None
    m = re.search(r"\d+", box[4])
    return int(m[0]) if m else None


def run_thunder(context, page, metrics):
    granted, status, page = event_shop(context, page)
    metrics["惊雷入阵"] = status
    if status == "未开放":
        return page
    used = 0
    count = vortex_count(page)
    max_draws = min(count or 0, max(granted, count or 0, 0), 10)
    for _ in range(max_draws):
        if stop_requested() or count is None or count <= 0:
            break
        verify = screen(context)
        rem_before = _thunder_daily_remaining(verify)
        if vortex_count(verify) != count or not verify.click(verify.find("寻宝一次", [73, 1060, 265, 108])):
            break
        new = None
        for _ in range(6):
            after = screen(context, .8)
            if reward(context, after):
                continue
            new = vortex_count(after)
            rem_after = _thunder_daily_remaining(after)
            if new == count - 1:
                used += 1
                count = new
                break
            if count == 1 and new is None and rem_before is not None and rem_after == rem_before - 1:
                used += 1
                count = 0
                new = 0
                break
            # Do not open the store to replenish event currency.
            if after.find("购买|前往获取|道具不足", [62, 440, 596, 410]):
                break
        else:
            break
        if new is None or new != count:
            break
    metrics.update({"雷暴涡芯免费领取": granted, "雷暴涡芯实际使用": used, "万钧狂雷可用道具": count})
    page=screen(context)
    if vortex_count(page) is not None:
        page.controller.post_click(667,111).wait()
    for _ in range(6):
        page=screen(context)
        if page.find("闯关模式",[380,1060,330,185]):
            break
    return page


def map_points(image):
    # Completed (gold) objectives are the only actionable nodes. Reward cards and footer are outside the crop.
    crop=image[430:990,91:645]
    b,g,r=crop.astype(int).transpose(2,0,1)
    gold=((r>185)&(g>148)&(r-b>24)&(g-b>12)).astype("uint8")
    joined=cv2.dilate(gold,np.ones((13,13),dtype="uint8"))
    n,labels,stats,centers=cv2.connectedComponentsWithStats(joined)
    return [(91+round(x),430+round(y)) for (lx,ly,w,h,area),(x,y) in zip(stats[1:],centers[1:])
            if 22<=w<=115 and 23<=h<=112 and area>=460]


def run_starmap(context, page, metrics):
    if not page.click(page.find("星空藏宝图",[486,295,153,121])):
        metrics["星空藏宝图"]="未开放"
        return
    receipts=pages=0
    for _ in range(8):
        page=screen(context)
        if page.find("点击光点可查看任务",[369,320,304,111]):
            break
    visited=set()
    for _ in range(5):
        if stop_requested():
            break
        page=screen(context)
        if not page.find("点击光点可查看任务",[369,320,304,111]):
            break
        # The selected page diamond in the bottom pager is gold.
        dots=page.image[1066:1081,304:416].astype(int)
        b,g,r=dots.transpose(2,0,1)
        _,xs=np.where((r>200)&(g>140)&(r-b>95))
        if xs.size<5:
            break
        idx=round(float(np.median(xs))/21)
        if idx in visited:
            break
        visited.add(idx)
        pages+=1
        for x,y in map_points(page.image):
            if stop_requested():
                break
            current=screen(context,.2)
            if not current.find("点击光点可查看任务",[369,320,304,111]):
                break
            current.controller.post_click(x,y).wait()
            current=screen(context)
            if reward(context,current):
                receipts+=1
            elif current.find("已领取|前往",[330,797,302,355]):
                current.controller.post_click(339,540).wait()
        page=screen(context)
        page.controller.post_click(688,738).wait()
    page=screen(context)
    if page.find("点击光点可查看任务",[369,320,304,111]):
        page.click(page.find("返回",[538,1151,178,129]))
    metrics["星空藏宝图已查页数"]=pages
    metrics["星图奖励回执"]=receipts


def _clear_blocking_popups(context, max_steps: int = 5):
    page = Panel(context)
    for _ in range(max_steps):
        if stop_requested():
            break
        if reward(context, page):
            page = screen(context, .7)
            continue
        if page.find("点击屏幕继续|点击任意位置继续", [80, 820, 560, 420]):
            page.controller.post_click(360, 1080).wait()
            page = screen(context, .7)
            continue
        break
    return page


def run_events(context):
    metrics={}
    page = _clear_blocking_popups(context)
    page=run_thunder(context,page,metrics)
    if not stop_requested():
        run_starmap(context,page,metrics)
    done=(metrics.get("惊雷入阵") in ("未开放","每日免费档已售罄","免费档领取成功","免费档由可领变为已售罄")
          and (metrics.get("惊雷入阵")=="未开放" or metrics.get("万钧狂雷可用道具")==0 or
               (metrics.get("雷暴涡芯免费领取",0)>0 and metrics.get("雷暴涡芯实际使用")==metrics.get("雷暴涡芯免费领取")))
          and (metrics.get("星空藏宝图")=="未开放" or metrics.get("星空藏宝图已查页数")==5))
    SESSION.update_task_evidence(TASK,status="completed" if done else "incomplete",metrics=metrics,
                                 message="本期免费活动核查完毕" if done else "部分活动回执有待核实")
    return True


try:
    from maa.agent.agent_server import AgentServer
    from maa.custom_action import CustomAction

    @AgentServer.custom_action("LtRotatingEvents")
    class LtRotatingEvents(CustomAction):
        def run(self,context,argv):
            return run_events(context)
except ImportError:  # pragma: no cover
    pass


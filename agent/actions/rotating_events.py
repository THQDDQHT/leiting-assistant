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


def _tap_thunder_chest_if_present(page) -> bool:
    """万钧狂雷点击「寻宝一次」后会先弹出暗底发光风暴宝箱遮罩，需点击中心开箱才会进入「恭喜获得」结算页。"""
    img = getattr(page, "image", None)
    if not isinstance(img, np.ndarray) or img.shape[:2] != (1280, 720):
        return False
    if not (page.find("寻宝一次", [73, 1060, 265, 108]) or page.find("寻宝十次", [392, 1060, 264, 108])):
        return False
    if page.find("恭喜获得|获得奖励", [115, 175, 493, 199]):
        return False
    if page.find("购买|前往获取|道具不足|确认|花费|钻石", [62, 400, 596, 460]):
        return False
    top_mean = float(img[10:55, 50:520].mean())
    chest_mean = float(img[650:870, 210:510].mean())
    if top_mean < 26.0 and chest_mean > 50.0:
        page.controller.post_click(360, 760).wait()
        return True
    return False


def _drain_reward_popups(context, page, max_steps: int = 6):
    for _ in range(max_steps):
        if stop_requested():
            break
        if _tap_thunder_chest_if_present(page):
            page = screen(context, .85)
            continue
        if reward(context, page):
            page = screen(context, .7)
            continue
        break
    return page


def open_thunder_shop(page):
    return page.click(page.find("惊雷入阵", [0, 505, 135, 126]))


def _is_thunder_shop_open(page) -> bool:
    return any("雷暴涡芯" in b[4] for b in page.within([0, 490, 561, 87])) or any(
        "超值特惠" in b[4] for b in page.within([0, 540, 90, 620])
    )


def event_shop(context, page):
    """Only the explicit free button may be pressed, even when diamond and cash bundles share the list."""
    if not open_thunder_shop(page):
        return 0, "未开放", page
    claimed, status = 0, "免费档未识别"
    shop_opened = False
    for _ in range(5):
        if stop_requested():
            break
        page = screen(context, .65)
        if _is_thunder_shop_open(page):
            shop_opened = True
            break
    if not shop_opened:
        return 0, status, page
    for step in range(6):
        if stop_requested():
            break
        if step > 0:
            page = screen(context)
        if not _is_thunder_shop_open(page):
            break
        free = page.find("免费|免费领取|每日免费", [465, 565, 245, 566])
        if free:
            # 双帧确认同一行高度仍是「免费」，绝不误触 6 元 / 500 钻付费档
            btn_roi = [465, max(540, free[1] - 25), 245, free[3] + 50]
            verify = screen(context)
            v_free = verify.find("免费|免费领取|每日免费", btn_roi)
            if v_free and verify.click(v_free):
                # 实机服务端返回「恭喜获得」约需 1.5~2.2s，必须轮询等待弹窗并点击「领取」消掉，防止残留遮挡后续流程
                saw_sold_out = False
                sold_out_frames = 0
                for _ in range(6):
                    if stop_requested():
                        break
                    after = screen(context, .65)
                    if reward(context, after):
                        claimed, status = 2, "免费档领取成功"
                        break
                    if after.find("已售罄", btn_roi):
                        saw_sold_out = True
                        sold_out_frames += 1
                        if sold_out_frames >= 3:
                            claimed, status = 2, "免费档由可领变为已售罄"
                            page = after
                            break
                else:
                    if saw_sold_out:
                        claimed, status = 2, "免费档由可领变为已售罄"
                break
        free_row_boxes = page.within([15, 555, 695, 165])
        free_row_text = "".join(b[4].strip() for b in free_row_boxes)
        if (
            any(tok in free_row_text for tok in ("每日限量", "免费", "雷暴涡芯"))
            and (
                any(tok in b[4].strip() for b in page.within([455, 555, 255, 165]) for tok in ("已售罄", "已领取", "售罄"))
                or bool(re.search(r"每日限量[：:]?\s*0(?:/\d+)?", free_row_text))
            )
        ):
            status = "每日免费档已售罄"
            break
        page.controller.post_swipe(392, 1080, 392, 690, 560).wait()
    page = _drain_reward_popups(context, screen(context))
    if _is_thunder_shop_open(page):
        page.controller.post_click(650, 504).wait()
    page = _drain_reward_popups(context, screen(context, 1.1))
    for _ in range(8):
        if stop_requested():
            break
        if reward(context, page):
            page = screen(context, .65)
            continue
        if vortex_count(page) is not None:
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
        verify = _drain_reward_popups(context, screen(context))
        rem_before = _thunder_daily_remaining(verify)
        if vortex_count(verify) != count or not verify.click(verify.find("寻宝一次", [73, 1060, 265, 108])):
            break
        new = None
        reward_claimed = False
        settled_streak = 0
        for _ in range(10):
            after = screen(context, .75)
            if _tap_thunder_chest_if_present(after):
                continue
            if reward(context, after):
                reward_claimed = True
                continue
            new = vortex_count(after)
            rem_after = _thunder_daily_remaining(after)
            if new == count - 1:
                settled_streak += 1
                if reward_claimed or settled_streak >= 2:
                    used += 1
                    count = new
                    break
                continue
            if count == 1 and new is None and rem_before is not None and rem_after == rem_before - 1:
                settled_streak += 1
                if reward_claimed or settled_streak >= 2:
                    used += 1
                    count = 0
                    new = 0
                    break
                continue
            # Do not open the store to replenish event currency.
            modal_txts = "".join(b[4] for b in after.within([62, 440, 596, 410]))
            if any(k in modal_txts for k in ("购买", "前往获取", "道具不足", "消耗钻石", "花费")):
                cancel = after.find_first("取消|关闭|[xX×]", [60, 440, 600, 460])
                if cancel:
                    after.click(cancel)
                break
        else:
            break
        if new is None or new != count:
            break
    metrics.update({"雷暴涡芯免费领取": granted, "雷暴涡芯实际使用": used, "万钧狂雷可用道具": count})
    for _ in range(6):
        page = _drain_reward_popups(context, screen(context))
        if page.find("闯关模式", [380, 1060, 330, 185]):
            break
        if page.find("寻宝一次", [73, 1060, 265, 108]) or page.find("寻宝十次", [392, 1060, 264, 108]):
            page.controller.post_click(667, 111).wait()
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
    # 游戏默认打开当天所在藏宝图（如第 3 页），先左翻回第 1 页再顺次向右核查全部已解锁页
    for _ in range(4):
        if stop_requested():
            break
        cur = screen(context, .35)
        if not cur.find("点击光点可查看任务", [369, 320, 304, 111]):
            break
        if not isinstance(cur.image, np.ndarray) or cur.image.shape[:2] != (1280, 720):
            break
        dots = cur.image[1066:1081, 304:416].astype(int)
        b, g, r = dots.transpose(2, 0, 1)
        _, xs = np.where((r > 200) & (g > 140) & (r - b > 95))
        if xs.size < 5 or round(float(np.median(xs)) / 21) <= 0:
            break
        cur.controller.post_click(32, 738).wait()
    visited=set()
    reached_end=False
    for _ in range(5):
        if stop_requested():
            break
        page = _drain_reward_popups(context, screen(context))
        if not page.find("点击光点可查看任务",[369,320,304,111]):
            break
        # The selected page diamond in the bottom pager is gold.
        if not isinstance(page.image, np.ndarray) or page.image.shape[:2] != (1280, 720):
            break
        dots=page.image[1066:1081,304:416].astype(int)
        b,g,r=dots.transpose(2,0,1)
        _,xs=np.where((r>200)&(g>140)&(r-b>95))
        if xs.size<5:
            break
        idx=round(float(np.median(xs))/21)
        if idx in visited:
            reached_end=True
            break
        visited.add(idx)
        pages+=1
        if idx >= 4 or any(("解锁此藏宝图" in b[4] or "领取上一张" in b[4]) for b in page.within([120, 650, 480, 120])):
            reached_end=True
        for x,y in map_points(page.image):
            if stop_requested():
                break
            current = _drain_reward_popups(context, screen(context, .25))
            if not current.find("点击光点可查看任务",[369,320,304,111]):
                break
            current.controller.post_click(x,y).wait()
            claimed_point = False
            for _ in range(3):
                current = screen(context, .6)
                if reward(context, current):
                    receipts += 1
                    claimed_point = True
                    current = _drain_reward_popups(context, screen(context, .65))
                    break
                if current.find("已领取|前往", [330, 797, 302, 355]):
                    current.controller.post_click(339, 540).wait()
                    break
                if current.find("点击光点可查看任务", [369, 320, 304, 111]):
                    break
            if claimed_point:
                time.sleep(0.25)
        if idx >= 4:
            break
        page = _drain_reward_popups(context, screen(context))
        page.controller.post_click(688,738).wait()
    for _ in range(4):
        page = _drain_reward_popups(context, screen(context, .5))
        if not page.find("点击光点可查看任务",[369,320,304,111]):
            break
        if not page.click(page.find("返回",[538,1151,178,129])):
            page.controller.post_click(360, 1245).wait()
    metrics["星空藏宝图已查页数"]=pages
    metrics["星空藏宝图已查完"]=bool(pages >= 5 or (pages >= 1 and reached_end))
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
    starmap_ok = bool(metrics.get("星空藏宝图") == "未开放" or metrics.get("星空藏宝图已查页数") == 5 or metrics.get("星空藏宝图已查完"))
    done=(metrics.get("惊雷入阵") in ("未开放","每日免费档已售罄","免费档领取成功","免费档由可领变为已售罄")
          and (metrics.get("惊雷入阵")=="未开放" or metrics.get("万钧狂雷可用道具")==0 or
               (metrics.get("雷暴涡芯免费领取",0)>0 and metrics.get("雷暴涡芯实际使用")==metrics.get("雷暴涡芯免费领取")))
          and starmap_ok)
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


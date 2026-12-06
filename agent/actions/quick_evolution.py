from __future__ import annotations

import re
import time

import numpy as np

from agent.actions.equipment_growth import get_page
from agent.core.stop import stop_requested

PURPLE_COPIES=(1,1,1,2,3)
SLOT_X={"战机":101,"装甲":231,"副武器":366,"僚机":499}
SLOTS_ORDER=("战机","装甲","副武器","僚机")


def _purple_band_ratio(image, x1: int, x2: int) -> float:
    if image is None or getattr(image, "ndim", 0) != 3 or image.shape[0] < 985 or image.shape[1] < x2:
        return 0.0
    region = image[960:982, x1:x2].astype(int)
    b, g, r = region.transpose(2, 0, 1)
    return float(((r - g > 21) & (b > r) & (g < 65)).mean())


def purple_output(image):
    # The label under the result card uses a solid purple or blue fill even before experience is assigned.
    # Supports 1-card centered layout (x=326..350), 2-card layout (left card x=272..300), and 3-card layout (x=218..246).
    return any(_purple_band_ratio(image, x1, x1 + 24) > .76 for x1 in (326, 272, 218))


def row_has_blue_thumbnail(image, row_y: int) -> bool:
    """在「选择快速进阶装备」列表中检测该行首张装备缩略图是否为蓝色品质（纯像素 <1ms）。

    实测 720x1280：蓝装数量条 BGR≈[159, 70, 33]（blue_ratio≈0.75），绿/白装 blue_ratio=0.00。
    只有包含蓝装以上的行才可能合出紫装，据此跳过全部低阶绿/白行避免无效弹窗。
    """
    if image is None or getattr(image, "ndim", 0) != 3:
        return True
    y1, y2 = int(row_y) + 24, int(row_y) + 46
    if y1 < 0 or y2 > image.shape[0] or image.shape[1] < 220:
        return True
    bar = image[y1:y2, 165:215].astype(int)
    b, g, r = bar.transpose(2, 0, 1)
    blue_ratio = float(((b > 135) & (b - r > 55) & (b - g > 20)).mean())
    return blue_ratio >= 0.40


def parse_preview_exp(page) -> tuple[int, int] | None:
    """Parse `EXP 0/294490` on the quick evolution preview modal."""
    text = "".join(b[4] for b in page.within([250, 680, 260, 75])).replace(" ", "")
    m = re.search(r"EXP?(\d+)/(\d+)", text, re.IGNORECASE)
    if not m:
        m = re.search(r"(\d+)/(\d+)", text)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def preview_equipment_name(page) -> str:
    """Read the equipment title near the top of the quick evolution preview modal."""
    for b in sorted(page.within([170, 160, 383, 89]), key=lambda item: item[1]):
        cand = re.sub(r"\s+", "", b[4])
        if re.fullmatch(r"[\u3400-\u9fffA-Za-z0-9+＋]{2,12}", cand) and cand != "快速进阶":
            return cand
    return ""


def _fast_open_quick_list(context, controller, slot: str, offset: int = 0):
    """快速打开「选择快速进阶装备」并切到指定部位，仅在必要时做轻量标题区 OCR（避免全屏 OCR 拖慢）。"""
    from agent.recognitions.diamond_price_reco import ocr_region_texts

    for _ in range(4):
        if stop_requested():
            return None
        controller.post_screencap().wait()
        img = controller.cached_image
        hdr, _ = ocr_region_texts(context, img, [180, 86, 361, 115])
        hdr_s = "".join(hdr)
        if "选择快速进阶装备" in hdr_s:
            break
        if "背包" in hdr_s:
            controller.post_click(363, 1085).wait()
            time.sleep(.45)
            continue
        if "选择材料" in hdr_s or "快速进阶" in hdr_s:
            controller.post_click(654, 140).wait()
            time.sleep(.4)
            continue
        # 若停在仓库主页，点左下「背包」
        bag_txt, _ = ocr_region_texts(context, img, [6, 1141, 172, 139])
        if "背包" in "".join(bag_txt):
            controller.post_click(92, 1212).wait()
            time.sleep(.55)
            continue
        return None
    else:
        return None

    controller.post_click(SLOT_X[slot], 1085).wait()
    time.sleep(.42)
    for _ in range(offset):
        if stop_requested():
            return None
        controller.post_swipe(395, 947, 395, 445, 480).wait()
        time.sleep(.45)
    controller.post_screencap().wait()
    return controller.cached_image


def _close_quick_modals(context, controller=None) -> None:
    """Close any open quick-evolution / select-material modals cleanly back to 背包 or 仓库."""
    from agent.recognitions.diamond_price_reco import ocr_region_texts

    ctrl = controller if controller is not None else context.tasker.controller
    for _ in range(5):
        if stop_requested():
            break
        ctrl.post_screencap().wait()
        img = ctrl.cached_image
        pop, _ = ocr_region_texts(context, img, [102, 173, 511, 196])
        if any(k in "".join(pop) for k in ("恭喜获得", "获得奖励")):
            ctrl.post_click(360, 1080).wait()
            time.sleep(.5)
            continue
        conf, _ = ocr_region_texts(context, img, [46, 517, 624, 82])
        if "确认快速进阶" in "".join(conf):
            ctrl.post_click(210, 739).wait()
            time.sleep(.45)
            continue
        hdr, _ = ocr_region_texts(context, img, [130, 86, 459, 105])
        if any(k in "".join(hdr) for k in ("选择材料", "选择快速进阶装备", "快速进阶")):
            ctrl.post_click(654, 140).wait()
            time.sleep(.45)
            continue
        break


def scan_and_evolve_all_tabs(
    context,
    *,
    controller=None,
    require_purple: bool = True,
    max_evolutions: int = 8,
    max_pages_per_tab: int = 1,
    max_seconds: float = 65.0,
) -> dict:
    """每日快速巡检「背包 -> 快速进阶」四个部位，对可合成紫装且经验/金币充足的条目执行快速进阶。

    - 通过行缩略图蓝色像素预过滤 + 轻量区域 OCR，将 4 部位巡检压缩至 ~20-35 秒内并设置硬耗时上限；
    - 绝不换装、绝不修改 UP、绝不消费钻石、绝不碰已装备或已锁定的紫装。
    """
    from agent.recognitions.diamond_price_reco import ocr_region_texts

    ctrl = controller if controller is not None else context.tasker.controller
    t0 = time.monotonic()
    evolved: list[str] = []
    checked_count = 0
    skipped_low_tier = 0
    skipped_summary: dict[str, str] = {}
    slots_checked: list[str] = []
    cached_bag_exp: int | None = None
    exp_shortage_note = ""

    class _ImgWrap:
        def __init__(self, image):
            self.image = image

    for slot in SLOTS_ORDER:
        if stop_requested() or len(evolved) >= max_evolutions or (time.monotonic() - t0) >= max_seconds:
            break
        slots_checked.append(slot)

        for offset in range(max_pages_per_tab):
            if stop_requested() or len(evolved) >= max_evolutions or (time.monotonic() - t0) >= max_seconds:
                break
            list_img = _fast_open_quick_list(context, ctrl, slot, offset)
            if list_img is None:
                break
            rows = quick_rows(_ImgWrap(list_img))
            if not rows:
                break
            # 仅检查含蓝色缩略图的行（绿/白单卡行无法出紫），大幅提速
            candidate_indices = [
                idx for idx, ry in enumerate(rows)
                if (not require_purple) or row_has_blue_thumbnail(list_img, ry)
            ]
            skipped_low_tier += len(rows) - len(candidate_indices)

            pos = 0
            while pos < len(candidate_indices):
                if stop_requested() or len(evolved) >= max_evolutions or (time.monotonic() - t0) >= max_seconds:
                    break
                row_idx = candidate_indices[pos]
                if pos > 0:
                    list_img = _fast_open_quick_list(context, ctrl, slot, offset)
                    if list_img is None:
                        break
                    rows = quick_rows(_ImgWrap(list_img))
                    if row_idx >= len(rows):
                        break

                ctrl.post_click(93, rows[row_idx]).wait()
                time.sleep(.55)
                ctrl.post_screencap().wait()
                prev_img = ctrl.cached_image
                checked_count += 1

                # 零 OCR 极速判断：若未产出紫装，直接关闭预览看下一行！
                if require_purple and not purple_output(prev_img):
                    ctrl.post_click(654, 140).wait()
                    time.sleep(.38)
                    pos += 1
                    continue

                # 确认已产出紫装 -> 复用同一 controller 读取装备名与所需经验
                preview = get_page(context, .15, controller=ctrl)
                if not preview.find("进阶结果预览", [180, 754, 370, 115]):
                    _close_quick_modals(context, controller=ctrl)
                    pos += 1
                    continue
                name = preview_equipment_name(preview) or f"{slot}#{offset}-{row_idx}"
                exp_pair = parse_preview_exp(preview)
                if cached_bag_exp is not None and exp_pair is not None and exp_pair[1] > cached_bag_exp:
                    skipped_summary[name] = f"经验不足({cached_bag_exp}/{exp_pair[1]})"
                    ctrl.post_click(654, 140).wait()
                    time.sleep(.38)
                    pos += 1
                    continue

                # 点击「选择经验」(630, 695)
                ctrl.post_click(630, 695).wait()
                choice = get_page(context, .75, controller=ctrl)
                rows_txt = "".join(b[4] for b in choice.within([18, 991, 479, 81])).replace(" ", "")
                xp = re.search(r"总计经验[：:]?(\d+)/(\d+)", rows_txt)
                if not (choice.find("选择材料", [201, 87, 325, 111]) and xp):
                    skipped_summary[name] = "经验材料界面未确认"
                    _close_quick_modals(context, controller=ctrl)
                    pos += 1
                    continue

                have_exp, need_exp = int(xp.group(1)), int(xp.group(2))
                if need_exp <= 0 or have_exp < need_exp:
                    cached_bag_exp = have_exp
                    exp_shortage_note = f"当前背包可用经验 {have_exp}，不足以完成 {name}（需 {need_exp}）"
                    skipped_summary[name] = f"经验不足({have_exp}/{need_exp})"
                    _close_quick_modals(context, controller=ctrl)
                    pos += 1
                    continue

                if not choice.click(choice.find("确认", [218, 1031, 292, 128])):
                    skipped_summary[name] = "经验材料未确认"
                    _close_quick_modals(context, controller=ctrl)
                    pos += 1
                    continue

                preview = get_page(context, .65, controller=ctrl)
                if require_purple and not purple_output(preview.image):
                    skipped_summary[name] = "提交前紫装预览未复核"
                    _close_quick_modals(context, controller=ctrl)
                    pos += 1
                    continue

                if not preview.click(preview.find("快速进阶", [200, 1004, 317, 111])):
                    skipped_summary[name] = "快速进阶按钮不可用"
                    _close_quick_modals(context, controller=ctrl)
                    pos += 1
                    continue

                submitted = False
                succeeded = False
                for _ in range(10):
                    cur = get_page(context, .6, controller=ctrl)
                    if stop_requested():
                        break
                    if cur.find("恭喜获得", [102, 173, 511, 196]):
                        if cur.click(cur.find("领取", [207, 972, 307, 202])):
                            succeeded = True
                            break
                        cur.controller.post_click(360, 1080).wait()
                        succeeded = True
                        break
                    if (
                        not submitted
                        and cur.find("确认快速进阶所选装备到极限[？?]", [46, 517, 624, 82])
                        and cur.find(r"[（(]?消耗金币[、，,]经验高于手动进阶[)）]?", [30, 588, 662, 72])
                    ):
                        submitted = cur.click(cur.find("确认", [385, 677, 248, 125]))
                    elif cur.find("材料不足|金币不足|进阶材料不足", [60, 440, 600, 260]):
                        skipped_summary[name] = "进阶材料或金币不足"
                        cur.click(cur.find("取消|知道了|确定", [80, 660, 560, 200]))
                        break

                if succeeded:
                    evolved.append(name)
                    cached_bag_exp = None
                    _close_quick_modals(context, controller=ctrl)
                    # 重新读取当前页行列表
                    continue
                else:
                    skipped_summary.setdefault(name, "快速进阶回执未确认")
                    _close_quick_modals(context, controller=ctrl)
                    pos += 1

    _close_quick_modals(context, controller=ctrl)
    ctrl.post_screencap().wait()
    hdr, _ = ocr_region_texts(context, ctrl.cached_image, [201, 89, 304, 101])
    if "背包" in "".join(hdr):
        ctrl.post_click(654, 140).wait()
        time.sleep(.45)

    return {
        "已查部位": slots_checked,
        "已查装备数": checked_count,
        "预过滤低阶行数": skipped_low_tier,
        "已快速进阶": evolved,
        "进阶数量": len(evolved),
        "经验提示": exp_shortage_note,
        "跳过明细": dict(list(skipped_summary.items())[:20]),
    }


def quick_rows(page):
    colors=page.image[178:1033,604:615].mean(axis=1)
    b,g,r=colors.T
    selected=(b>135)&(g>79)&(b-r>58)
    ys=np.flatnonzero(selected)
    return [178+int(np.median(s)) for s in np.split(ys,np.flatnonzero(np.diff(ys)>1)+1) if 27<=len(s)<=60]


def open_list(context,page,slot,offset):
    if not page.click(page.find("快速进阶",[280,1034,167,115])):
        return None
    page=get_page(context)
    if not page.find("选择快速进阶装备",[180,86,361,115]):
        return None
    x=SLOT_X[slot]
    if not page.click(page.find(slot,[x-67,1033,134,122])):
        return None
    page=get_page(context)
    for _ in range(offset):
        if stop_requested():
            return None
        page.controller.post_swipe(395,947,395,445,545).wait()
        page=get_page(context)
    return page


def get_preview(context,page,slot,target):
    visited=set()
    for offset in range(6):
        previous=[]
        for index in range(7):
            listing=open_list(context,page,slot,offset)
            if not listing:
                return None
            rows=quick_rows(listing)
            if index>=len(rows):
                listing.controller.post_click(654,140).wait()
                page=get_page(context)
                break
            listing.controller.post_click(93,rows[index]).wait()
            preview=get_page(context,.9)
            if not preview.find("进阶结果预览",[180,754,370,115]):
                return None
            name=preview.find(re.escape(target),[170,160,383,89])
            if name:
                return preview
            previous.extend(b[4] for b in preview.within([170,160,383,89]))
            preview.controller.post_click(654,140).wait()
            page=get_page(context)
        fingerprint=tuple(previous)
        if not previous or fingerprint in visited or stop_requested():
            break
        visited.add(fingerprint)
    return None


def craft_purple(context,page,slot,target):
    preview=get_preview(context,page,slot,target)
    if not preview:
        return "快速进阶列表未核实目标"
    if not purple_output(preview.image):
        preview=get_page(context,.7)
    if not (preview.find(re.escape(target),[170,160,383,89]) and purple_output(preview.image)):
        preview.controller.post_click(654,140).wait()
        return "现有绿蓝装备尚不能合出目标紫装"
    preview.controller.post_click(630,695).wait()
    choice=get_page(context,.8)
    rows="".join(b[4] for b in choice.within([18,991,479,81])).replace(" ","")
    xp=re.search(r"总计经验[：:]?(\d+)/(\d+)",rows)
    if not (choice.find("选择材料",[201,87,325,111]) and xp and int(xp[2])>0 and int(xp[1])>=int(xp[2])):
        return "经验材料不足或读数未确认"
    if not choice.click(choice.find("确认",[218,1031,292,128])):
        return "经验材料未确认"
    preview=get_page(context)
    if not (preview.find(re.escape(target),[170,160,383,89]) and purple_output(preview.image)
            and preview.click(preview.find("快速进阶",[200,1004,317,111]))):
        return "提交前紫色预览未确认"
    submitted=False
    for _ in range(10):
        page=get_page(context,.65)
        if stop_requested():
            return "外部停止"
        if page.find("恭喜获得",[102,173,511,196]) and page.find(re.escape(target),[192,478,343,169]):
            if page.click(page.find("领取",[207,972,307,202])):
                return "获得紫色"+target
        if (not submitted and page.find("确认快速进阶所选装备到极限[？?]",[46,517,624,82])
                and page.find(r"[（(]?消耗金币[、，,]经验高于手动进阶[)）]?",[30,588,662,72])):
            submitted=page.click(page.find("确认",[385,677,248,125]))
    return "紫色产物回执待核实"



def upgrade_target(context,page,name,rank,*,war_god=False):
    if rank<0 or (not war_god and rank>=5):
        return "已达上限"
    if not page.find("背包",[201,89,304,101]):
        if not page.click(page.find("背包",[6,1141,172,139])):
            return "背包入口未核实"
        page=get_page(context)
    last=None
    for _ in range(44):
        if stop_requested():
            return "外部停止"
        pattern=re.escape(name)+(r"[+＋]"+str(rank) if rank else "")
        row=page.find(pattern,[161,222,287,817])
        if row:
            y=row[1]+row[3]//2
            page.controller.post_click(109,y+32).wait()
            info=get_page(context)
            if not info.find(pattern,[243,312,370,95]) or not info.click(info.find("强化",[210,835,297,148])):
                return "目标本体详情未核实"
            panel=get_page(context)
            following=panel.find(re.escape(name)+r"[+＋]"+str(rank+1),[361,287,343,113])
            if not (following and panel.find(pattern,[15,287,342,113]) and
                    panel.find("装备进阶",[196,143,322,103]) and panel.find("消耗金币",[12,882,160,106])):
                return "下一阶或金币消耗未核实"
            if not war_god:
                for x in (117,238,358)[:PURPLE_COPIES[rank]]:
                    border=panel.image[1001:1006,x-31:x+32].astype(int)
                    b,g,r=border.transpose(2,0,1)
                    if panel.find("材料不足",[x-57,1010,114,83]) or ((b>95)&(r>90)&(r-g>45)).mean()<.12:
                        return "同名紫装未凑齐"
            if not panel.click(panel.find("进阶",[214,1120,292,131])):
                return "进阶确认键未就绪"
            after=get_page(context,.75)
            if after.find(re.escape(name)+r"[+＋]"+str(rank+1),[15,287,342,113]):
                return name+"+"+str(rank+1)+"进阶成功"
            return "进阶结果待核实"
        rows=tuple(b[4] for b in page.within([161,222,287,817]))
        if rows==last:
            break
        last=rows
        page.controller.post_swipe(401,930,401,518,610).wait()
        page=get_page(context)
    return "背包中未核实目标本体"

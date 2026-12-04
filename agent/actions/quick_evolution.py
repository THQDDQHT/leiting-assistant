from __future__ import annotations

import re

import numpy as np

from agent.actions.equipment_growth import get_page
from agent.core.stop import stop_requested

PURPLE_COPIES=(1,1,1,2,3)
SLOT_X={"战机":101,"装甲":231,"副武器":366,"僚机":499}


def purple_output(image):
    # The label under the result card uses a solid purple or blue fill even before experience is assigned.
    region=image[960:982,326:350].astype(int)
    b,g,r=region.transpose(2,0,1)
    return float(((r-g>21)&(b>r)&(g<65)).mean())>.76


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

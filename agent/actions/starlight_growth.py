from __future__ import annotations

import re

from agent.actions.equipment_growth import GEAR_LINE, get_page, store_plan
from agent.core.stop import stop_requested


def bag_rows(page):
    """Read only complete gear rows. Refuse ambiguous rows when certifying an absence."""
    rows=[]
    for button in sorted(page.within([537,243,180,789]),key=lambda b:b[1]):
        if not re.fullmatch(r"装\s*备|进\s*阶|等级已满|升\s*级",button[4]):
            continue
        y=button[1]+button[3]//2-33
        if y<242 or y>1006:
            continue
        names=[b for b in page.within([158,y-21,226,42]) if GEAR_LINE.fullmatch(b[4].replace(" ",""))]
        if len(names)!=1:
            return None
        name=names[0][4].replace(" ","")
        level="".join(b[4] for b in page.within([390,y-20,140,42]) if "/" in b[4])
        counts="".join(b[4] for b in page.within([46,y-18,112,113]) if re.fullmatch(r"[×xX]\d+",b[4]))
        rows.append((name,level,counts))
    return rows if len(rows)>=2 else None


def bag_at_bottom(image):
    # Cyan scrollbar thumb in the inventory list, immediately above the footer.
    b,g,r=image[1026:1044,692:701].astype(int).transpose(2,0,1)
    return ((b>150)&(g>110)&(b-r>65)).sum()>34


def blue_stock(context,page,purple,blue,purple_rank,required=5):
    if not page.click(page.find("背包",[7,1150,169,129])):
        return None
    page=get_page(context)
    previous=[]
    stock=0
    reserved_main=purple_rank>0
    complete=True
    for _ in range(125):
        if stop_requested() or not any("仓库容量" in b[4] for b in page.within([10,159,300,94])):
            break
        rows=bag_rows(page)
        if not rows:
            complete=False
            break
        overlap=0
        if previous:
            for n in range(min(len(previous),len(rows)),0,-1):
                if previous[-n:]==rows[:n]:
                    overlap=n
                    break
            if not overlap:
                complete=False
                break
        for name,_,copies in rows[overlap:]:
            m=GEAR_LINE.fullmatch(name)
            rank=int(m[2] or 0)
            count=int(copies[1:]) if copies else 1
            if m[1]==purple and rank==0:
                stock+=5*(count-int(not reserved_main))
                reserved_main=True
            if m[1]==blue:
                stock+=count*(1,2,3,5)[min(rank,3)]
        if stock>=required:
            break
        if rows==previous:
            complete=bag_at_bottom(page.image)
            break
        previous=rows
        page.controller.post_swipe(395,910,395,550,680).wait()
        page=get_page(context,.48)
    else:
        complete=False
    if stop_requested():
        complete=False
    if any("仓库容量" in b[4] for b in page.within([10,159,300,94])):
        page.controller.post_click(654,140).wait()
    return stock if complete and (stock>=required or bag_at_bottom(page.image)) else None


def quote(page):
    rows=sorted(page.within([63,530,600,132]),key=lambda b:b[0])
    line="".join(b[4] for b in rows).replace(" ","")
    m=re.fullmatch(r"是否花费(\d+)个星辉[兑兌][换換]([\u3400-\u9fff]{2,10})[?？]?",line)
    return (m[2],int(m[1])) if m else None


def starlight(page):
    box=page.find(r"[×xX]\d+",[312,201,110,85])
    return int(box[4][1:]) if box else None


def exchange_one(context,page,record,needed):
    if not page.click(page.find("寻宝",[530,73,189,107])):
        return "寻宝入口未确认"
    page=get_page(context,1)
    if not page.click(page.find("[兑兌][换換]",[273,1150,143,130])):
        return "兑换入口未确认"
    page=get_page(context,.9)
    before=starlight(page)
    if before is None or before<8:
        return "星辉余额不足或未识别"
    last=None
    for _ in range(15):
        if stop_requested():
            break
        offers=sorted([b for b in page.within([5,673,710,490])
                       if re.fullmatch(r"限购次数\s*1\s*/\s*1",b[4])],key=lambda b:(b[1]//18,b[0]))
        # The gold price and available count must be on the same card.
        for b in offers:
            x,y=b[0]+b[2]//2,b[1]+b[3]//2
            if not page.find("8",[x-60,y+24,141,77]):
                continue
            page.controller.post_click(x,y-47).wait()
            modal=get_page(context)
            current=quote(modal)
            if current==(needed,8):
                verify=get_page(context)
                button=verify.find(r"[兑兌][换換]8",[378,665,256,149])
                if quote(verify)!=current or starlight(verify)!=before or not button:
                    return "兑换确认价格、物品或余额未核实"
                record["星辉订单"]={"名称":needed,"单价":8,"交易前余额":before,"状态":"待核实"}
                store_plan(record)
                if not verify.click(button):
                    return "星辉订单待核实"
                for _ in range(8):
                    after=get_page(context,.65)
                    if after.find("恭喜获得",[137,174,447,202]):
                        after.click(after.find("领取",[209,964,294,228]))
                        continue
                    if starlight(after)==before-8:
                        record["星辉订单"]["状态"]="已兑换"
                        record["星辉订单"]["交易后余额"]=before-8
                        store_plan(record)
                        return "已兑换1件"+needed
                return "星辉订单待核实"
            if not current or not modal.click(modal.find("取消",[91,663,250,150])):
                return "商品预览未核实"
            page=get_page(context)
        # Sample the product artwork to identify the end of the catalogue.
        thumb=page.image[665:1130:10,48:665:9]
        if last is not None and (abs(thumb.astype(int)-last.astype(int))).mean()<2:
            break
        last=thumb.copy()
        page.controller.post_swipe(377,1115,377,690,500).wait()
        page=get_page(context,.65)
    return "当前限购商品中未找到可确认的目标"


from __future__ import annotations

import json
import os
import re
import time
from datetime import date
from pathlib import Path

import cv2
import numpy as np

from agent.actions.daily_panel import Panel
from agent.core.growth_plan import plan_growth
from agent.core.fleet_plan import FIRST_FLEET, FIXED_AIRCRAFT, first_fleet
from agent.core.runtime_state import SESSION
from agent.core.stop import stop_requested

TASK="daily_equipment_growth"
ROOT=Path(__file__).resolve().parents[2]
# Sources are also saved with the daily plan so an operator can update an unfamiliar recipe.
SOURCES=["https://www.taptap.cn/moment/677576342723628963",
         "https://www.taptap.cn/moment/678973395869632916",
         "https://www.taptap.cn/moment/714051917457655690",
         "https://www.taptap.cn/moment/677867168733334992"]
RECIPES={"流影永锢":("装甲",("寒霜月影","时域回响")),
         "量子磁流炮":("僚机",("超导电磁炮","聚能电浆炮")),
         "集束光刃":("副武器",("超导激光","纳米分裂弹")),
         "超旋奇点":("僚机",("量子旋刃炮","超导电磁炮")),
         "守月魔殇":("装甲",("月光之轮","魔龙之鳞"))}
VERIFIED_SERIES={"寒霜壁垒":{"天龙座":"寒霜壁垒","白鸟座":"辉光折跃弹","仙女座":"急袭歼灭炮","天马座":"星云冰河"}}
STATIONS={"战机":"天马座","装甲":"天龙座","副武器":"白鸟座","僚机":"仙女座"}
COL_X={"战机":126,"装甲":227,"副武器":331,"僚机":437}
# Same line in purple, green and blue, read on native item detail screens.
LINES={"寒霜月影":("冰河","寒霜装甲","寒霜壁垒"),"超导激光":("曙光","雷达激光","高能激光")}
GEAR_LINE=re.compile(r"([\u3400-\u9fff]{2,10})(?:[+＋](\d{1,2}))?$")


def get_page(context, seconds=.5, controller=None):
    time.sleep(seconds)
    return Panel(context, controller=controller)


def plan_path():
    return ROOT/"runtime"/("equipment_growth_"+date.today().strftime("%Y%m%d")+".json")


def store_plan(record):
    path=plan_path()
    path.parent.mkdir(exist_ok=True)
    temp=path.with_suffix(".tmp")
    temp.write_text(json.dumps(record,ensure_ascii=False,indent=2),encoding="utf-8")
    os.replace(temp,path)


def todays_targets():
    # 用户已接管自主养成，日常不再自动覆盖 BOSS 空间站目标奖励
    return {}


def read_bag(context,page,recipes,lines,preferences):
    if not page.click(page.find("背包",[7,1150,169,129])):
        return [],{},{}
    page=get_page(context)
    if not any("仓库容量" in b[4] for b in page.within([10,159,300,94])):
        return [],{},{}
    equipped={}
    for b in page.within([162,216,331,600]):
        m=GEAR_LINE.fullmatch(b[4].replace(" ",""))
        if not m or not m[2]:
            continue
        y=b[1]+b[3]//2
        badge=any("装备" in i[4] for i in page.within([74,y-32,86,70]))
        if badge or (y<315 and page.find("等级已满", [516,y,190,73])):
            equipped[m[1]]=int(m[2])
    relevant={name for names in preferences.values() for name in names}
    wanted={p for name,(_,parts) in recipes.items() if name in relevant or name in equipped for p in parts}
    relevant.update(wanted)
    relevant.add(FIXED_AIRCRAFT)
    inventory=dict(equipped)
    observed={}
    last=None
    for _ in range(36):
        if stop_requested():
            break
        display=tuple(b[4] for b in page.within([165,218,345,845]) if GEAR_LINE.fullmatch(b[4]))
        if display==last:
            break
        last=display
        for raw in display:
            m=GEAR_LINE.fullmatch(raw)
            if m[1] in relevant:
                inventory[m[1]]=max(inventory.get(m[1],0),int(m[2] or 0))
            if m[1] in wanted:
                observed[m[1]]=max(observed.get(m[1],0),int(m[2] or 0))
        page.controller.post_swipe(395,971,395,445,535).wait()
        page=get_page(context,.6)
    if any("仓库容量" in b[4] for b in page.within([10,159,300,94])):
        page.controller.post_click(654,140).wait()
        time.sleep(.8)
    equipped_by_slot={slot:n for slot,choices in preferences.items() for n in equipped if n in choices}
    fleet=first_fleet(inventory,equipped_by_slot,preferences)
    fleet["上阵实读"]=equipped
    gears=[]
    for slot,name in fleet["长期养成"].items():
        if name not in inventory:
            continue
        rank=inventory[name]
        slot,parts=recipes.get(name,(slot,()))
        rows=[]
        for p in parts:
            if p not in observed:
                continue
            pool,green,blue=lines.get(p,("","",""))
            rows.append({"name":p,"rank":observed[p],"pool":pool,"synth_name":green,
                         "boss_name":blue,"owned":None,"needed":None})
        gears.append({"slot":slot,"name":name,"rank":rank,"parts":rows})
    return gears,observed,fleet


def row_checks(image):
    # Each complete row ends in one blue or yellow square. Icons protruding above/below the viewport are ignored.
    b,g,r=image[323:857,582:598].astype(int).mean(axis=1).T
    mask=((b>136)&(g>80)&(b-r>70))|((r>182)&(g>132)&(r-b>94))
    spans=np.split(np.flatnonzero(mask),np.flatnonzero(np.diff(np.flatnonzero(mask))>1)+1)
    return [323+int(np.median(span)) for span in spans if 24<=len(span)<=59]


def detail_name(context,page,x,y):
    if stop_requested():
        return None,page
    page.controller.post_click(x,y).wait()
    detail=get_page(context)
    if not detail.find("类型",[224,387,122,82]):
        return None,detail
    names=detail.within([247,315,317,86])
    name=next((b[4] for b in names if re.fullmatch(r"[\u3400-\u9fff]{2,10}",b[4])),None)
    detail.controller.post_click(608,274).wait()
    return name,get_page(context)


def find_synthesis_row(context,page,slot,needed):
    previous=None
    for _ in range(6):
        if stop_requested() or not page.find("装备UP选择",[180,204,351,99]):
            break
        row_names=[]
        for y in row_checks(page.image):
            name,page=detail_name(context,page,COL_X[slot],y)
            if name==needed:
                return y,page
            row_names.append(name)
            if not page.find("装备UP选择",[180,204,351,99]):
                return None,page
        if row_names==previous or not row_names:
            break
        previous=row_names
        page.controller.post_swipe(407,793,407,410,490).wait()
        page=get_page(context)
    return None,page


def apply_synthesis(context,page,slot,green,blue):
    if not page.click(page.find("改造",[356,1123,192,123])):
        return {}
    page=get_page(context)
    if not page.find("装备合成",[204,139,316,108]):
        return {}
    for quality,wanted in [("白色装备",green),("绿色装备",blue)]:
        if not page.click(page.find(quality,[40,1000,429,119])):
            return {}
        page=get_page(context)
        if not page.click(page.find("装备UP",[0,357,201,133])):
            return {}
        y,page=find_synthesis_row(context,get_page(context),slot,wanted)
        if y is None:
            return {}
        # In this panel one selected series contains four simultaneous rewards.
        if quality=="绿色装备":
            station_targets={}
            for item_slot,x in COL_X.items():
                card,page=detail_name(context,page,x,y)
                if not card:
                    return {}
                station_targets[STATIONS[item_slot]]=card
        if stop_requested():
            return {}
        b,g,r=page.image[y-5:y+5,585:595].mean(axis=(0,1))
        if r<175 or g<130 or r-b<90:
            page.controller.post_click(590,y).wait()
            page=get_page(context)
            b,g,r=page.image[y-5:y+5,585:595].mean(axis=(0,1))
        if r<175 or g<130 or r-b<90 or not page.click(page.find("确定",[233,927,250,127])):
            return {}
        page=get_page(context)
        if not page.find("装备合成",[204,139,316,108]):
            return {}
    return station_targets


def warehouse(context, controller=None):
    ctrl = controller if controller is not None else context.tasker.controller
    for _ in range(5):
        page=Panel(context, controller=ctrl)
        if stop_requested():
            return None
        if page.find("类型",[224,387,122,82]) and page.find("等级",[220,437,145,66]):
            page.controller.post_click(608,274).wait()
        elif page.find("无法与服务器取得联系",[70,515,580,132]):
            if not page.click(page.find("确认",[215,665,294,136])):
                return None
        elif page.find("装备UP选择",[180,204,351,99]):
            page.controller.post_click(654,248).wait()
        elif page.find("背包|选择快速进阶装备|快速进阶|选择材料",[130,86,459,105]):
            page.controller.post_click(654,140).wait()
        elif page.find("装备升级|装备进阶|装备合成",[182,140,358,111]):
            if not page.click(page.find("返回",[536,1150,183,128])):
                return None
        elif page.find("雷霆战神",[220,858,285,123]) and page.find("改造",[351,1123,205,123]):
            return page
        elif page.find("闯关模式",[380,1064,334,181]):
            if not page.click(page.find("仓库",[343,973,208,137])):
                return None
        else:
            return None
        time.sleep(.6)
    return None


def run_growth(context, param):
    """每日仅检查「仓库 -> 背包 -> 快速进阶」，有可快速进阶的紫装且材料充足即自动进阶。

    已按用户要求彻底移除自动换装、自动改合成 UP、自动改 BOSS UP 与自动花星辉，养成完全交由用户自主管理。
    """
    from agent.actions.quick_evolution import scan_and_evolve_all_tabs

    require_purple = bool(param.get("require_purple", True))
    max_evolutions = max(1, int(param.get("max_evolutions", 8)))
    max_pages_per_tab = max(1, int(param.get("max_pages_per_tab", 1)))
    max_seconds = float(param.get("max_seconds", 65.0))

    controller = context.tasker.controller
    home = warehouse(context, controller=controller)
    if not home:
        SESSION.update_task_evidence(
            TASK,
            status="incomplete",
            message="未能进入仓库界面，跳过快速进阶检查",
            metrics={"快速进阶检查": "未进入仓库"},
        )
        return True

    result = scan_and_evolve_all_tabs(
        context,
        controller=controller,
        require_purple=require_purple,
        max_evolutions=max_evolutions,
        max_pages_per_tab=max_pages_per_tab,
        max_seconds=max_seconds,
    )
    evolved = result["已快速进阶"]
    checked_cnt = result["已查装备数"]
    if evolved:
        msg = f"快速进阶完成 {len(evolved)} 件（{', '.join(evolved)}），共巡检 {checked_cnt} 项"
        status = "completed"
    elif checked_cnt > 0:
        hint = f"；{result['经验提示']}" if result["经验提示"] else ""
        msg = f"已巡检四部位 {checked_cnt} 项，暂无满足条件的紫装可快速进阶{hint}"
        status = "completed"
    else:
        msg = "快速进阶列表当前无可进阶条目"
        status = "skipped"

    SESSION.add_note(f"每日快速进阶检查：{msg}")
    SESSION.update_task_evidence(
        TASK,
        status=status,
        message=msg,
        metrics={
            "快速进阶检查": "已完成",
            "已查部位": result["已查部位"],
            "已查装备数": checked_cnt,
            "已快速进阶": evolved,
            "进阶数量": len(evolved),
            "跳过明细": result["跳过明细"],
        },
    )
    return True


try:
    from maa.agent.agent_server import AgentServer
    from maa.custom_action import CustomAction

    @AgentServer.custom_action("LtEquipmentGrowth")
    class LtEquipmentGrowth(CustomAction):
        def run(self,context,argv):
            return run_growth(context,json.loads(argv.custom_action_param or "{}") or {})
except ImportError:  # pragma: no cover
    pass


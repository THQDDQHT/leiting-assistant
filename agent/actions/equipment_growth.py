from __future__ import annotations

import json
import time

from agent.actions.daily_panel import Panel
from agent.core.runtime_state import SESSION
from agent.core.stop import stop_requested
from agent.core.ui_guards import get_controller

TASK = "daily_equipment_growth"


def get_page(context, seconds: float = 0.5, controller=None):
    time.sleep(seconds)
    return Panel(context, controller=controller)


def todays_targets() -> dict:
    # 用户已接管自主养成，日常不再自动覆盖 BOSS 空间站目标奖励
    return {}


def warehouse(context, controller=None):
    ctrl = get_controller(context, controller)
    for _ in range(5):
        page = Panel(context, controller=ctrl)
        if stop_requested():
            return None
        if page.find("类型", [224, 387, 122, 82]) and page.find("等级", [220, 437, 145, 66]):
            page.controller.post_click(608, 274).wait()
        elif page.find("无法与服务器取得联系", [70, 515, 580, 132]):
            if not page.click(page.find("确认", [215, 665, 294, 136])):
                return None
        elif page.find("装备UP选择", [180, 204, 351, 99]):
            page.controller.post_click(654, 248).wait()
        elif page.find("背包|选择快速进阶装备|快速进阶|选择材料", [130, 86, 459, 105]):
            page.controller.post_click(654, 140).wait()
        elif page.find("装备升级|装备进阶|装备合成", [182, 140, 358, 111]):
            if not page.click(page.find("返回", [536, 1150, 183, 128])):
                return None
        elif page.find("雷霆战神", [220, 858, 285, 123]) and page.find("改造", [351, 1123, 205, 123]):
            return page
        elif page.find("闯关模式", [380, 1064, 334, 181]):
            if not page.click(page.find("仓库", [343, 973, 208, 137])):
                return None
        else:
            return None
        time.sleep(0.6)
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

    controller = get_controller(context)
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
        def run(self, context, argv):
            return run_growth(context, json.loads(argv.custom_action_param or "{}") or {})
except ImportError:  # pragma: no cover
    pass

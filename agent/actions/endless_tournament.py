from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any

from agent.actions.combat_pilot import PilotConfig, run_single_battle
from agent.actions.session_reporter import capture_task_evidence_image
from agent.actions.sweep_planner import _collect_ocr_boxes
from agent.core.audit_logger import read_top_resources
from agent.core.runtime_state import SESSION
from agent.core.stop import stop_requested
from agent.core.ui_guards import get_controller

TITLE = [110, 64, 495, 291]
BOTTOM = [168, 1128, 380, 123]
HOME_BUTTON = [565, 640, 155, 225]
BACK_BUTTON = [535, 1170, 185, 110]
NO_FEE = re.compile(r"(?<!免)入场费|(?<!免)报名费|需要门票|消耗钻石|花费钻石|确认购买")
CLOSED = re.compile(r"赛事已结束|比赛已结束|未到开赛时间|尚未开始|活动已结束|已被淘汰")


@dataclass(frozen=True)
class Tournament:
    task: str
    title: str
    group: bool


EVENTS = {
    "championship": Tournament("challenge_endless_championship", r"无尽[争爭]霸赛", False),
    "group": Tournament("challenge_endless_group", r"(?:无尽)?限时小组赛", True),
}


def _exact(items, pattern: str, roi: list[int]) -> tuple[int, int] | None:
    left, top, width, height = roi
    matches = []
    for x, y, w, h, text in items:
        cx, cy = x + w // 2, y + h // 2
        if left <= cx < left + width and top <= cy < top + height and re.fullmatch(pattern, text.strip()):
            matches.append((cx, cy))
    return matches[0] if len(matches) == 1 else None


def _click(controller, items, pattern, roi) -> bool:
    target = _exact(items, pattern, roi)
    if target is None or stop_requested():
        return False
    return bool(controller.post_click(*target).wait().succeeded)


def _championship_lobby(text: str) -> bool:
    return all(label in text for label in ("剩余玩家", "赠送奖励", "星球", "开始竞赛"))


def _championship_eliminated(text: str) -> bool:
    return all(label in text for label in ("剩余玩家", "本轮竞赛", "止步于此", "失败获得"))


def _championship_verdict(items) -> str | None:
    if not _exact(items, EVENTS["championship"].title, [155, 295, 410, 115]):
        return None
    result_badge = [545, 435, 130, 140]
    banner = "".join(text for x, y, w, h, text in items if 180 <= y + h // 2 <= 335)
    if _exact(items, r"胜", result_badge) or "胜利" in banner:
        return "胜利"
    if _exact(items, r"败", result_badge) or any(label in banner for label in ("失败", "战败")):
        return "失败"
    if "淘汰" in banner:
        return "淘汰"
    return None


def _dismiss_championship_prize(controller, items) -> bool:
    if not _exact(items, r"(?:永恒)?钻石星球|金币星球", [215, 220, 290, 145]):
        return False
    if not _exact(items, r"你分到了", [180, 598, 340, 130]) or stop_requested():
        return False
    return bool(controller.post_click(360, 1040).wait().succeeded)


def _claim_championship_prize(controller, items) -> bool:
    return bool(
        _exact(items, r"恭喜获得", [150, 180, 430, 180])
        and _exact(items, r"钻石|金币", [255, 540, 215, 90])
        and _click(controller, items, r"领\s*取", [210, 980, 300, 195])
    )


try:
    from maa.agent.agent_server import AgentServer
    from maa.context import Context
    from maa.custom_action import CustomAction

    @AgentServer.custom_action("LtEndlessTournamentAction")
    class LtEndlessTournamentAction(CustomAction):
        def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
            params = json.loads(argv.custom_action_param or "{}")
            event = EVENTS[params["kind"]]
            controller = get_controller(context)
            entered = False
            submitted = False
            result = "入口状态未确认"
            status = "incomplete"
            rounds = 0
            evidence = ""
            prize_opened = False
            group_metrics = {"本期暂列": None, "上期最终名次": None, "上期领奖": "未核实"} if event.group else {}
            for _ in range(22):
                if stop_requested():
                    return False
                controller.post_screencap().wait()
                screen = controller.cached_image
                items = _collect_ocr_boxes(context, screen, r".+", [0, 0, 720, 1280])
                texts = [item[4] for item in items]
                merged = "".join(texts)
                title = _exact(items, event.title, TITLE)
                is_home = _exact(items, r"闯关模式", [385, 1070, 330, 178]) and _exact(
                    items, r"无尽模式.*", [10, 1070, 340, 178]
                )
                if NO_FEE.search(merged):
                    result = "赛事页面出现入场消耗提示"
                    break
                if title and _exact(items, r"立即参加", [397, 1050, 250, 155]):
                    if not submitted and _click(controller, items, r"立即参加", [397, 1050, 250, 155]):
                        entered = submitted = True
                        result = "已提交报名，等待赛事页面"
                    time.sleep(.85)
                    continue
                if title and event.group:
                    # Only use ranks explicitly attributed to this player.
                    rank = re.search(r"(?:我的排名|当前排名|本次排名)[：:]?第?(\d+)名?", merged.replace(" ", ""))
                    if rank:
                        field = "上期最终名次" if _exact(items, r"领取奖励", BOTTOM) else "本期暂列"
                        group_metrics[field] = int(rank[1])
                if title and event.group and _exact(items, r"领取奖励", BOTTOM):
                    before = read_top_resources(context, screen).diamonds
                    if _click(controller, items, r"领取奖励", BOTTOM):
                        confirmed = self._confirm_group_reward(context, controller)
                        controller.post_screencap().wait()
                        after = read_top_resources(context, controller.cached_image).diamonds
                        credited = confirmed and before is not None and after is not None and after > before
                        group_metrics["上期领奖"] = "钻石到账" if credited else ("奖励弹窗已核验，到账待核实" if confirmed else "领取后待核实")
                        if credited:
                            group_metrics["上期奖励钻石"] = after - before
                        if confirmed:
                            result, status = "已领取限时小组赛结算奖励", "completed"
                        else:
                            result = "限时小组赛奖励确认待核实"
                    break
                if not event.group and (verdict := _championship_verdict(items)):
                    rounds, status = 1, "completed"
                    result, evidence = self._finish_championship(context, controller, items, verdict)
                    break
                if not event.group and _championship_eliminated(merged):
                    self._return_from_championship(context, controller, items, prize_opened=True)
                    entered, status, result = True, "skipped", "本轮争霸赛已结束，已处理赛后页面"
                    break
                if not event.group and _dismiss_championship_prize(controller, items):
                    entered = prize_opened = True
                    time.sleep(.8)
                    continue
                if prize_opened and _claim_championship_prize(controller, items):
                    prize_opened = False
                    time.sleep(.8)
                    continue
                if is_home:
                    if entered:
                        result = "赛事已返回首页，未确认开始或计分"
                        break
                    opened = _click(controller, items, event.title, HOME_BUTTON)
                    if not opened and event.group:
                        rank = _exact(items, r"第\s*\d+\s*名", [562,737,156,76])
                        timer = _exact(items, r"\d{1,2}:\d{2}:\d{2}", [562,778,156,67])
                        opened = bool(rank and timer and controller.post_click(*rank).wait().succeeded)
                    if not opened:
                        result, status = "首页当前没有本赛事入口", "skipped"
                        break
                    entered = True
                    time.sleep(1.35)
                    continue

                if not event.group and _championship_lobby(merged):
                    entered = submitted = True
                    if _click(controller, items, r"开始竞赛", BOTTOM):
                        time.sleep(1.2)
                        continue
                if event.group and title:
                    entered = True
                    if _click(controller, items, r"前往无尽模式|开始竞赛|出击", BOTTOM):
                        submitted = True
                        time.sleep(1.2)
                        continue
                    result = "已打开小组赛榜页，未核验到出击入口和计分"
                    break
                if event.group and entered and submitted and "无尽排行" in merged:
                    if _click(controller, items, r"好友竞赛", [140, 1110, 220, 135]):
                        time.sleep(1.2)
                        continue
                if entered and submitted and "选择机友" in merged:
                    if _click(controller, items, r"出\s*击", BOTTOM):
                        time.sleep(1.25)
                        continue
                if entered and submitted and "战前准备" in merged:
                    if _click(controller, items, r"匹\s*配|出\s*击", BOTTOM):
                        allow_paid_revive = bool(params.get("allow_40_diamond_revive", False)) and SESSION.allows_spend(
                            f"{event.task}_revive"
                        )
                        outcome = run_single_battle(
                            context, controller=controller, mode=event.task,
                            wait_combat_start_seconds=45.0, battle_timeout_seconds=600.0,
                            cfg=PilotConfig(), allow_40_revive=allow_paid_revive,
                        )
                        if stop_requested() or outcome.result == "awaiting_confirmation":
                            return False
                        if outcome.started and outcome.result in ("victory", "defeat", "settled", "returned_lobby"):
                            rounds, status = 1, "completed"
                        result = f"赛局 {outcome.result}，{outcome.note}"
                        if rounds and not event.group:
                            status, result = "incomplete", "已打完一场，争霸赛榜页未核实"
                            for _ in range(20):
                                if stop_requested():
                                    return False
                                time.sleep(.8)
                                controller.post_screencap().wait()
                                finish_items = _collect_ocr_boxes(context, controller.cached_image, r".+", [0, 0, 720, 1280])
                                if verdict := _championship_verdict(finish_items):
                                    result, evidence = self._finish_championship(context, controller, finish_items, verdict)
                                    status = "completed"
                                    break
                                if _dismiss_championship_prize(controller, finish_items):
                                    continue
                                if _claim_championship_prize(controller, finish_items):
                                    continue
                        break
                if CLOSED.search(merged):
                    result, status = "赛事当前不可开赛", "skipped"
                    break
                if not entered and _click(controller, items, r"首页", [18, 75, 125, 126]):
                    time.sleep(1.1)
                    continue
                time.sleep(.65)
            if stop_requested():
                return False
            SESSION.update_task_evidence(
                event.task,
                status=status,
                message=result,
                metrics={"已进入赛事": int(entered or rounds > 0), "实战场次": rounds, **group_metrics},
                evidence_image=evidence or capture_task_evidence_image(controller, event.task, "event"),
            )
            return True

        @staticmethod
        def _return_from_championship(context, controller, items, *, prize_opened=False):
            if _click(controller, items, r"返\s*回", BACK_BUTTON):
                for _ in range(8):
                    if stop_requested():
                        break
                    time.sleep(.75)
                    controller.post_screencap().wait()
                    lobby = _collect_ocr_boxes(context, controller.cached_image, r".+", [0, 0, 720, 1280])
                    if _dismiss_championship_prize(controller, lobby):
                        prize_opened = True
                        continue
                    if prize_opened and _claim_championship_prize(controller, lobby):
                        prize_opened = False
                        continue
                    text = "".join(item[4] for item in lobby)
                    if _championship_eliminated(text):
                        prize_opened = _click(controller, lobby, r"返\s*回", BACK_BUTTON)
                        continue
                    if _championship_lobby(text):
                        _click(controller, lobby, r"返\s*回", BACK_BUTTON)
                        time.sleep(1)
                        break

        def _finish_championship(self, context, controller, items, verdict):
            evidence = capture_task_evidence_image(controller, EVENTS["championship"].task, "event")
            self._return_from_championship(context, controller, items)
            return f"无尽争霸赛已完成一场，{verdict}", evidence

        @staticmethod
        def _confirm_group_reward(context, controller) -> bool:
            for _ in range(4):
                if stop_requested():
                    return False
                time.sleep(.65)
                controller.post_screencap().wait()
                items = _collect_ocr_boxes(context, controller.cached_image, r".+", [0, 0, 720, 1280])
                if _exact(items, r"恭喜获得", [150, 180, 430, 180]):
                    return _click(controller, items, r"领\s*取", [210, 980, 300, 195])
            return False

except ImportError:  # pragma: no cover - MaaFramework not installed
    LtEndlessTournamentAction = None

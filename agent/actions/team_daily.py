from __future__ import annotations

import json
import logging
import time
from typing import Any

from agent.actions.combat_pilot import PilotConfig, run_single_battle
from agent.actions.guarded_purchase import execute_guarded_purchase
from agent.actions.session_reporter import capture_task_evidence_image
from agent.actions.sweep_planner import (
    LtSweepPlannerAction,
    _collect_ocr_boxes,
    is_orange_button_active_bgr,
)
from agent.core.ocr_utils import parse_remaining_count
from agent.core.runtime_state import SESSION
from agent.recognitions.diamond_price_reco import ocr_region_texts

logger = logging.getLogger(__name__)


def _click_ocr(context: Any, controller: Any, expected: str, roi: list[int], wait_s: float = 0.9) -> bool:
    controller.post_screencap().wait()
    hits = _collect_ocr_boxes(context, controller.cached_image, expected, roi)
    if hits:
        x, y, w, h, _ = hits[0]
        controller.post_click(x + w // 2, y + h // 2).wait()
        if wait_s > 0:
            time.sleep(wait_s)
        return True
    return False


def _dismiss_team_popups(context: Any, controller: Any, max_steps: int = 5) -> None:
    for _ in range(max_steps):
        if LtSweepPlannerAction is not None:
            if LtSweepPlannerAction._handle_backpack_full_if_present(context, controller):
                continue
        controller.post_screencap().wait()
        img = controller.cached_image
        body, _ = ocr_region_texts(context, img, [80, 340, 560, 340])
        if any(k in "".join(body) for k in ("钻石", "购买", "花费", "消费", "充值")):
            if _click_ocr(context, controller, "取\\s*消", [60, 640, 320, 260], wait_s=0.8):
                continue
            break
        if _click_ocr(
            context,
            controller,
            "^领\\s*取$|^确\\s*定$|^确\\s*认$|^继\\s*续$|我知道了|知道了",
            [120, 620, 480, 560],
            wait_s=0.8,
        ):
            continue
        controller.post_screencap().wait()
        mid, _ = ocr_region_texts(context, controller.cached_image, [80, 220, 560, 480])
        if any(k in "".join(mid) for k in ("恭喜获得", "获得奖励", "扫荡完成", "CONGRATULATIONS")):
            controller.post_click(360, 1080).wait()
            time.sleep(0.8)
            continue
        break


try:
    from maa.agent.agent_server import AgentServer
    from maa.context import Context
    from maa.custom_action import CustomAction

    @AgentServer.custom_action("LtTeamDailyAction")
    class LtTeamDailyAction(CustomAction):
        """战队日常完整调度器：全清金币捐献(3/3) + 可选受护栏 50 钻捐献 + BOSS 征讨扫荡/出击与领奖。"""

        def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
            param = json.loads(argv.custom_action_param or "{}") or {}
            coin_donate_max = max(0, int(param.get("coin_donate_max", 3)))
            diamond_donate_max = max(0, int(param.get("diamond_donate_max", 0)))
            enable_boss_expedition = bool(param.get("enable_boss_expedition", True))
            allow_boss_battle = bool(param.get("allow_boss_battle", True))
            boss_timeout_s = float(param.get("boss_battle_timeout_seconds", 180.0))

            controller = context.tasker.controller
            controller.post_screencap().wait()
            page_texts, _ = ocr_region_texts(context, controller.cached_image, [20, 200, 680, 920])
            merged_page = "".join(page_texts)

            if any(k in merged_page for k in ("创建战队", "加入战队", "申请加入")) and "捐献" not in merged_page:
                msg = "当前账号未加入战队，已安全跳过"
                SESSION.add_note(f"战队日常：{msg}")
                SESSION.update_task_evidence("team_daily", status="skipped", message=msg)
                return True

            coin_donates = 0
            diamond_donates = 0
            boss_sweeps = 0
            boss_battles = 0

            # 1) 战队捐献（金币 3/3 + 可选 50 钻护栏捐献）
            if _click_ocr(context, controller, "捐献", [480, 740, 240, 200], wait_s=1.2):
                coin_donates, diamond_donates = self._run_donate_dialog(
                    context,
                    controller,
                    coin_donate_max=coin_donate_max,
                    diamond_donate_max=diamond_donate_max,
                )

            # 2) BOSS 征讨（扫荡 / 首次出击 + 领阶段伤害宝箱；兼容 PP-OCRv5 将「BOSS征讨」误识为「BOSS征过」）
            if enable_boss_expedition:
                if _click_ocr(context, controller, "BOSS征|BOSS|征讨|征过|挑战中", [300, 370, 300, 190], wait_s=1.8):
                    boss_sweeps, boss_battles = self._run_boss_expedition(
                        context,
                        controller,
                        allow_boss_battle=allow_boss_battle,
                        boss_timeout_s=boss_timeout_s,
                    )

            ev_img = capture_task_evidence_image(controller, "team_daily", "done")
            total_ops = coin_donates + diamond_donates + boss_sweeps + boss_battles
            msg = (
                f"金币捐献 {coin_donates} 次，钻石捐献 {diamond_donates} 次，"
                f"BOSS征讨扫荡 {boss_sweeps} 次，出击 {boss_battles} 场"
            )
            SESSION.add_note(f"战队日常完成：{msg}")
            SESSION.update_task_evidence(
                "team_daily",
                metrics={
                    "金币捐献": coin_donates,
                    "钻石捐献": diamond_donates,
                    "征讨扫荡": boss_sweeps,
                    "征讨出击": boss_battles,
                },
                status="completed" if total_ops > 0 else "skipped",
                message=msg if total_ops > 0 else f"今日战队次数均已清完｜{msg}",
                evidence_image=ev_img,
            )
            return True

        @staticmethod
        def _run_donate_dialog(
            context: Any,
            controller: Any,
            *,
            coin_donate_max: int,
            diamond_donate_max: int,
        ) -> tuple[int, int]:
            coin_done = 0
            diamond_done = 0

            # 实测布局（v4_team_donate.png）：
            # 标题「战队捐献」[180,180,360,90]，白 X (660, 236)
            # 左卡金币 2000 按钮 [75,895,245,78] 中心 (195, 934)，「今日剩余次数:3/3」[55,990,280,50]
            # 右卡钻石 50 按钮 [405,895,240,78] 中心 (525, 934)，「今日剩余次数:3/3」[395,990,260,50]
            for _ in range(coin_donate_max):
                _dismiss_team_popups(context, controller, max_steps=3)
                controller.post_screencap().wait()
                img = controller.cached_image
                cnt_texts, _ = ocr_region_texts(context, img, [55, 990, 280, 50])
                before_rem = parse_remaining_count(" ".join(cnt_texts))
                if before_rem is not None and before_rem <= 0:
                    break
                if not is_orange_button_active_bgr(img, [75, 895, 245, 78]):
                    break

                controller.post_click(195, 934).wait()
                time.sleep(1.1)
                _dismiss_team_popups(context, controller, max_steps=4)

                controller.post_screencap().wait()
                after_texts, _ = ocr_region_texts(context, controller.cached_image, [55, 990, 280, 50])
                after_rem = parse_remaining_count(" ".join(after_texts))
                if before_rem is not None and after_rem is not None and after_rem >= before_rem:
                    break
                coin_done += 1

            for _ in range(diamond_donate_max):
                _dismiss_team_popups(context, controller, max_steps=3)
                ok, _, reason = execute_guarded_purchase(
                    context,
                    action_kind="team_donate",
                    allowed_costs=[50],
                    required_keywords=["战队捐献"],
                    context_roi=[180, 180, 360, 90],
                    price_roi=[405, 895, 240, 78],
                    count_roi=[395, 990, 260, 50],
                    buy_target=[525, 934],
                    controller=controller,
                )
                if not ok:
                    SESSION.add_note(f"战队钻石捐献安全停止：{reason}")
                    break
                diamond_done += 1
                _dismiss_team_popups(context, controller, max_steps=3)

            # 关闭战队捐献弹窗（白 X 在 (660, 236)）
            for _ in range(4):
                controller.post_screencap().wait()
                hdr, _ = ocr_region_texts(context, controller.cached_image, [180, 180, 360, 90])
                if "战队捐献" not in "".join(hdr):
                    break
                controller.post_click(660, 236).wait()
                time.sleep(0.8)

            return coin_done, diamond_done

        @staticmethod
        def _run_boss_expedition(
            context: Any,
            controller: Any,
            *,
            allow_boss_battle: bool,
            boss_timeout_s: float,
        ) -> tuple[int, int]:
            sweeps = 0
            battles = 0

            # 清理首次进入的「本期战术武装 -> 知道了」公告框（w2_back_home.png）
            _dismiss_team_popups(context, controller, max_steps=4)

            for _ in range(4):
                _dismiss_team_popups(context, controller, max_steps=4)
                controller.post_screencap().wait()
                img = controller.cached_image

                cnt_texts, _ = ocr_region_texts(context, img, [160, 1085, 400, 65])
                rem = parse_remaining_count(" ".join(cnt_texts))
                if rem is not None and rem <= 0:
                    break

                # 读取左下角「今日伤害」数值（team_daily_done_214737.jpg: [75, 960, 185, 115]）：
                # 若今日伤害为 0，必须先「出击」打 1 场建立最高伤害记录，绝不点 0 伤害扫荡！
                dmg_texts, _ = ocr_region_texts(context, img, [75, 960, 185, 115])
                from agent.core.ocr_utils import extract_integers

                dmg_nums = extract_integers(" ".join(dmg_texts))
                today_damage = max(dmg_nums) if dmg_nums else 0

                # 仅当今日已有伤害记录（>0）时，才使用右侧橙色「扫荡」按钮 [570, 1060, 140, 75]
                sweep_roi = [570, 1060, 140, 75]
                sweep_hits = _collect_ocr_boxes(context, img, "扫\\s*荡", sweep_roi)
                if today_damage > 0 and sweep_hits and is_orange_button_active_bgr(img, sweep_roi):
                    sx, sy, sw, sh, _ = sweep_hits[0]
                    controller.post_click(sx + sw // 2, sy + sh // 2).wait()
                    time.sleep(1.3)
                    # 点「是否根据今日最高伤害记录进行扫荡？」的「确认」
                    _click_ocr(context, controller, "^确\\s*认$|^确\\s*定$", [340, 640, 320, 220], wait_s=1.2)
                    _dismiss_team_popups(context, controller, max_steps=5)
                    controller.post_screencap().wait()
                    after_cnt, _ = ocr_region_texts(context, controller.cached_image, [160, 1085, 400, 65])
                    after_rem = parse_remaining_count(" ".join(after_cnt))
                    if rem is not None and after_rem is not None and after_rem < rem:
                        sweeps += 1
                        continue
                    # 若扫荡弹窗仍未关闭，点取消再走实战
                    _click_ocr(context, controller, "取\\s*消", [60, 640, 320, 220], wait_s=0.8)

                if not allow_boss_battle:
                    break

                sortie_roi = [210, 1125, 300, 85]
                sortie_hits = _collect_ocr_boxes(context, img, "出\\s*击", sortie_roi)
                if not sortie_hits or not is_orange_button_active_bgr(img, sortie_roi):
                    break
                bx, by, bw, bh, _ = sortie_hits[0]
                controller.post_click(bx + bw // 2, by + bh // 2).wait()
                time.sleep(1.8)
                # 兼容「继续战斗 / 确定」战前提示（含未装备战术武装提示）
                for _ in range(2):
                    if _click_ocr(context, controller, "^继\\s*续\\s*战\\s*斗$|^继\\s*续\\s*出\\s*击$|^直\\s*接\\s*出\\s*击$|^确\\s*认$|^确\\s*定$|^出\\s*击$", [80, 680, 560, 380], wait_s=1.5):
                        continue
                    break

                outcome = run_single_battle(
                    context,
                    controller=controller,
                    mode="team_boss_expedition",
                    battle_timeout_seconds=boss_timeout_s,
                    wait_combat_start_seconds=22.0,
                    poll_hz=5.0,
                    cfg=PilotConfig(),
                    allow_40_revive=False,
                )
                _dismiss_team_popups(context, controller, max_steps=6)
                if not outcome.started:
                    break
                battles += 1

            # 尝试点击 3 个当日伤害里程碑奖励（15M / 30M / 50M）
            for chest_xy in ((312, 1020), (455, 1020), (596, 1020)):
                controller.post_click(chest_xy[0], chest_xy[1]).wait()
                time.sleep(0.7)
                _dismiss_team_popups(context, controller, max_steps=2)

            # 返回战队主界面
            _click_ocr(context, controller, "返\\s*回", [540, 1170, 180, 110], wait_s=1.0)
            return sweeps, battles

except ImportError:  # pragma: no cover
    LtTeamDailyAction = None  # type: ignore[assignment]

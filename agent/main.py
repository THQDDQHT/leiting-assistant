from __future__ import annotations

import logging
import sys
from pathlib import Path

# 确保作为 `python ./agent/main.py <socket_id>` 运行时项目根在 sys.path 中
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# 注册名称清单（供 tools/check_project.py 与单元测试静态核对）
REGISTERED_RECOGNITIONS = (
    "LtDiamondOfferReco",
    "LtCruiseEquationReco",
    "LtCombatHudReco",
)

REGISTERED_ACTIONS = (
    "LtSessionInitAction",
    "LtTaskParamAction",
    "LtLoginQrAlertAction",
    "LtSessionReportAction",
    "LtGuardedPurchaseAction",
    "LtSweepPlannerAction",
    "LtWarehouseCleanAction",
    "LtOverlimitDirectorAction",
    "LtEndlessDirectorAction",
    "LtEndlessTournamentAction",
    "LtCruiseDirectorAction",
    "LtCombatPilotAction",
    "LtTeamDailyAction",
    "LtTreasureStarAction",
    "LtVerifyFreeDraw",
    "LtDailyWheel",
    "LtClaimActivity",
    "LtClaimHomeRewards",
    "LtAdvanceMaterials",
    "LtRotatingEvents",
    "LtEquipmentGrowth",
    "LtEvilArenaDirectorAction",
    "LtStarTowerDirectorAction",
    "LtVoidRiftDirectorAction",
)


def register_all_modules() -> None:
    """导入全部自定义识别与动作模块以触发 @AgentServer 装饰器注册。"""
    import agent.actions.equipment_growth  # noqa: F401
    import agent.actions.evil_arena_director  # noqa: F401
    import agent.actions.rotating_events  # noqa: F401
    import agent.actions.star_tower_director  # noqa: F401
    import agent.actions.void_rift_director  # noqa: F401
    import agent.actions.advance_materials  # noqa: F401
    import agent.actions.combat_pilot  # noqa: F401
    import agent.actions.cruise_director  # noqa: F401
    import agent.actions.daily_panel  # noqa: F401
    import agent.actions.endless_director  # noqa: F401
    import agent.actions.endless_tournament  # noqa: F401
    import agent.actions.guarded_purchase  # noqa: F401
    import agent.actions.overlimit_director  # noqa: F401
    import agent.actions.session_reporter  # noqa: F401
    import agent.actions.sweep_planner  # noqa: F401
    import agent.actions.team_daily  # noqa: F401
    import agent.actions.treasure_star  # noqa: F401
    import agent.actions.warehouse_clean  # noqa: F401
    import agent.recognitions.combat_hud_reco  # noqa: F401
    import agent.recognitions.cruise_equation_reco  # noqa: F401
    import agent.recognitions.diamond_price_reco  # noqa: F401


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    from maa.agent.agent_server import AgentServer
    from maa.toolkit import Toolkit

    if hasattr(Toolkit, "set_log_dir"):
        Toolkit.set_log_dir("./debug")
    else:
        Toolkit.init_option("./")
    register_all_modules()

    if len(sys.argv) < 2:
        print("Usage: python ./agent/main.py <socket_id>")
        print("socket_id 由 MFAAvalonia / MaaFramework Client 自动传入。")
        sys.exit(1)

    socket_id = sys.argv[-1]
    AgentServer.start_up(socket_id)
    AgentServer.join()
    AgentServer.shut_down()


if __name__ == "__main__":
    main()

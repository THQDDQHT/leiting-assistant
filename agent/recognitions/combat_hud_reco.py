from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Literal, Sequence

import numpy as np

from agent.core.combat_hud import battle_badge_visible_bgr
from agent.recognitions.diamond_price_reco import ocr_region_texts

# 实机 720x1280 战斗 HUD 坐标（F6g_live_battle_720x1280.png 校准）
DEFAULT_HUD_SCORE_ROI = [0, 0, 720, 135]
DEFAULT_PLAYER_HP_ROI = [115, 30, 405, 32]
DEFAULT_BOSS_BAR_ROI = [85, 88, 550, 48]

CombatPhase = Literal["combat", "loading", "lobby", "unknown"]

COMBAT_TOP_TOKENS = (
    "得分", "宝箱", "PVP", "VS", "LV.", "Lv.", "LV",
    "Lv0", "Lv1", "Lv2", "Lv3", "Lv4", "Lv5", "Lv6", "Lv7", "Lv8", "Lv9", "LvO",
    "波", "距离", "分数", "剩余时间",
)
LOADING_TOKENS = ("匹配中", "SEARCHING", "小贴士", "加载中", "正在匹配", "寻找对手", "匹配对手")
LOBBY_TOKENS = (
    "首页",
    "寻宝",
    "世界竞赛",
    "无尽排行",
    "选择机友",
    "战前准备",
    "超限模式",
    "活动关卡",
    "快速扫荡",
    "闯关模式",
    "巡航战力",
    "本期巡航",
    "天龙座空间站",
    "白鸟座空间站",
    "自由匹配",
    "战神之力",
    "锁定战力",
)


@dataclass(frozen=True)
class CombatHudSnapshot:
    in_combat: bool
    boss_active: bool
    hp_ratio: float  # 0.0 ~ 1.0


def classify_screen_phase(
    top_texts: Sequence[str],
    body_texts: Sequence[str] = (),
    *,
    player_hp_bar_visible: bool = False,
) -> CombatPhase:
    """结合顶部/主体 OCR 文本与玩家血条视觉信号判定当前是否真在战斗中。

    防误触发设计：只要检测到任意大厅/菜单锚点，一律判定为 `lobby`，禁止下发走位/护盾/爆弹。
    """
    top_merged = "".join(t.strip() for t in top_texts if t)
    all_merged = top_merged + "".join(t.strip() for t in body_texts if t)

    if any(tok in all_merged for tok in LOBBY_TOKENS):
        return "lobby"
    if any(tok in all_merged for tok in LOADING_TOKENS):
        return "loading"
    if any(tok in top_merged for tok in COMBAT_TOP_TOKENS):
        return "combat"
    if player_hp_bar_visible and not all_merged:
        return "combat"
    return "unknown"


def detect_boss_bar_bgr(region_bgr: np.ndarray) -> bool:
    """检测屏幕上方 BOSS 红色/橙色血条区域是否激活（实测位于 [85, 88, 550, 48]）。"""
    if region_bgr is None or region_bgr.size == 0 or region_bgr.ndim != 3:
        return False
    b = region_bgr[:, :, 0].astype(np.float32)
    g = region_bgr[:, :, 1].astype(np.float32)
    r = region_bgr[:, :, 2].astype(np.float32)
    red_bar = (r > 175) & (g < 105) & (b < 105) & ((r - g) > 75)
    ratio = float(np.count_nonzero(red_bar)) / float(red_bar.size)
    return ratio >= 0.03


def detect_player_hp_bar_present_bgr(hp_bar_bgr: np.ndarray) -> bool:
    """判断顶部玩家血条（实测位于 [115, 30, 405, 32]）是否存在亮黄/亮绿/亮红血条像素。"""
    if hp_bar_bgr is None or hp_bar_bgr.size == 0 or hp_bar_bgr.ndim != 3:
        return False
    b = hp_bar_bgr[:, :, 0].astype(np.float32)
    g = hp_bar_bgr[:, :, 1].astype(np.float32)
    r = hp_bar_bgr[:, :, 2].astype(np.float32)
    # 实机血条为高亮度黄绿色 (R>200, G>180, B<120) 或绿/红血条
    hp_px = ((r > 170) | (g > 150)) & ((np.maximum(r, g) - b) > 55)
    ratio = float(np.count_nonzero(hp_px)) / float(hp_px.size)
    return ratio >= 0.12


def estimate_player_hp_ratio_bgr(hp_bar_bgr: np.ndarray) -> float:
    """估算己方血条黄/绿/红填充比例；无法判断时保守返回 1.0。"""
    if hp_bar_bgr is None or hp_bar_bgr.size == 0 or hp_bar_bgr.ndim != 3:
        return 1.0
    b = hp_bar_bgr[:, :, 0].astype(np.float32)
    g = hp_bar_bgr[:, :, 1].astype(np.float32)
    r = hp_bar_bgr[:, :, 2].astype(np.float32)
    bright_col = ((g > 130) | (r > 150)) & ((np.maximum(r, g) - b) > 35)
    col_active = np.any(bright_col, axis=0)
    if not np.any(col_active):
        return 1.0
    filled_cols = int(np.count_nonzero(col_active))
    return round(min(1.0, max(0.0, filled_cols / float(hp_bar_bgr.shape[1]))), 3)


try:
    from maa.agent.agent_server import AgentServer
    from maa.context import Context
    from maa.custom_recognition import CustomRecognition

    @AgentServer.custom_recognition("LtCombatHudReco")
    class LtCombatHudReco(CustomRecognition):
        """感知战斗 HUD 状态（得分锚点 + BOSS 血条 + 己方血量比例）。"""

        def analyze(
            self,
            context: Context,
            argv: CustomRecognition.AnalyzeArg,
        ) -> CustomRecognition.AnalyzeResult:
            param = json.loads(argv.custom_recognition_param or "{}") or {}
            score_roi = param.get("hud_score_roi", DEFAULT_HUD_SCORE_ROI)
            boss_roi = param.get("boss_bar_roi", DEFAULT_BOSS_BAR_ROI)
            hp_roi = param.get("player_hp_roi", DEFAULT_PLAYER_HP_ROI)

            score_texts, _ = ocr_region_texts(context, argv.image, score_roi)
            img = argv.image
            hp_bar_visible = False
            boss_active = False
            hp_ratio = 1.0
            if isinstance(img, np.ndarray) and img.shape[0] >= 200 and img.shape[1] >= 640:
                hx, hy, hw, hh = [int(v) for v in hp_roi]
                hp_crop = img[hy : hy + hh, hx : hx + hw]
                hp_bar_visible = battle_badge_visible_bgr(img) and detect_player_hp_bar_present_bgr(hp_crop)
                hp_ratio = estimate_player_hp_ratio_bgr(hp_crop)
                bx, by, bw, bh = [int(v) for v in boss_roi]
                boss_active = detect_boss_bar_bgr(img[by : by + bh, bx : bx + bw])

            phase = classify_screen_phase(score_texts, player_hp_bar_visible=hp_bar_visible)
            if phase != "combat":
                return CustomRecognition.AnalyzeResult(
                    box=None,
                    detail={"in_combat": False, "phase": phase},
                )

            return CustomRecognition.AnalyzeResult(
                box=tuple(int(v) for v in score_roi),
                detail={
                    "in_combat": True,
                    "phase": "combat",
                    "boss_active": boss_active,
                    "hp_ratio": hp_ratio,
                },
            )

except ImportError:  # pragma: no cover
    LtCombatHudReco = None  # type: ignore[assignment]

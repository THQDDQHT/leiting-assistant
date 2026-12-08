from __future__ import annotations

import numpy as np

# 战斗顶部 HUD 默认 ROI（720x1280 实测）
PLAYER_HP_ROI: tuple[int, int, int, int] = (115, 30, 405, 32)
BOSS_BAR_ROI: tuple[int, int, int, int] = (85, 88, 550, 48)


def has_defeat_message(text: str) -> bool:
    return any(word in text for word in (
        "战斗失败", "挑战失败", "战败", "阵亡", "DEFEAT", "败了？", "败了?", "强化装备后再回来",
    ))


def battle_badge_visible_bgr(image: np.ndarray) -> bool:
    """Recognize the blue pause or competition badge beside the battle HP bar."""
    if (
        not isinstance(image, np.ndarray) or image.ndim != 3
        or image.shape[0] < 54 or image.shape[1] < 86 or image.shape[2] < 3
    ):
        return False
    b, g, r = np.moveaxis(image[16:54, 16:86, :3].astype(np.int16), -1, 0)
    badge = (b > 155) & (g > 120) & ((b - r) > 55)
    return bool(badge.mean() >= .08)


def detect_boss_bar_bgr(region_bgr: np.ndarray) -> bool:
    """检测屏幕上方 BOSS 红色/橙色血条区域是否激活（实测位于 [85, 88, 550, 48]）。"""
    if not isinstance(region_bgr, np.ndarray) or region_bgr.size == 0 or region_bgr.ndim != 3:
        return False
    b = region_bgr[:, :, 0].astype(np.float32)
    g = region_bgr[:, :, 1].astype(np.float32)
    r = region_bgr[:, :, 2].astype(np.float32)
    red_bar = (r > 175) & (g < 105) & (b < 105) & ((r - g) > 75)
    ratio = float(np.count_nonzero(red_bar)) / float(red_bar.size)
    return ratio >= 0.03


def detect_player_hp_bar_present_bgr(hp_bar_bgr: np.ndarray) -> bool:
    """判断顶部玩家血条（[115, 30, 405, 32]）是否存在亮黄/亮绿/亮红血条像素。

    兼容极低血量（<20% 甚至 ~3% 残血）：只要左半段仍存在连续亮血条列（>=8 列）或全条占比 >=0.02 即判可见，
    防止低血量保命关头误判血条消失而冻住 YOLO 避弹。
    """
    if not isinstance(hp_bar_bgr, np.ndarray) or hp_bar_bgr.size == 0 or hp_bar_bgr.ndim != 3:
        return False
    b = hp_bar_bgr[:, :, 0].astype(np.float32)
    g = hp_bar_bgr[:, :, 1].astype(np.float32)
    r = hp_bar_bgr[:, :, 2].astype(np.float32)
    hp_px = ((r > 170) | (g > 150)) & ((np.maximum(r, g) - b) > 55)
    ratio = float(np.count_nonzero(hp_px)) / float(hp_px.size)
    if ratio >= 0.025:
        return True
    # 残血兜底：血条自左向右衰减，检查最左侧 45% 区域内是否有 >=8 列且每列至少 4px 高度的亮血条
    left_w = max(16, int(hp_bar_bgr.shape[1] * 0.45))
    col_heights = np.count_nonzero(hp_px[:, :left_w], axis=0)
    return int(np.count_nonzero(col_heights >= 4)) >= 8


def estimate_player_hp_ratio_bgr(hp_bar_bgr: np.ndarray) -> float:
    """估算己方血条黄/绿/红填充比例；无法判断时保守返回 1.0。"""
    if not isinstance(hp_bar_bgr, np.ndarray) or hp_bar_bgr.size == 0 or hp_bar_bgr.ndim != 3:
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


def read_combat_hud_metrics_bgr(image: np.ndarray | None) -> tuple[bool, float, bool]:
    """统一读取战斗顶部 HUD 像素指标，返回 (hp_bar_visible, hp_ratio, boss_active)。"""
    if not isinstance(image, np.ndarray) or image.ndim != 3 or image.shape[0] < 200 or image.shape[1] < 640:
        return False, 1.0, False
    hx, hy, hw, hh = PLAYER_HP_ROI
    hp_crop = image[hy : hy + hh, hx : hx + hw]
    hp_ok = battle_badge_visible_bgr(image) and detect_player_hp_bar_present_bgr(hp_crop)
    hp_ratio = estimate_player_hp_ratio_bgr(hp_crop) if hp_ok else 1.0
    bx, by, bw, bh = BOSS_BAR_ROI
    boss_active = detect_boss_bar_bgr(image[by : by + bh, bx : bx + bw])
    return hp_ok, hp_ratio, boss_active

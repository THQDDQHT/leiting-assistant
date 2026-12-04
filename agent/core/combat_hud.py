from __future__ import annotations

import numpy as np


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

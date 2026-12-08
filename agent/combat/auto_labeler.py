from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Sequence

import numpy as np

from agent.combat.types import CLASS_NAME_TO_ID, COMBAT_CLASSES, Detection

logger = logging.getLogger(__name__)

# 720x1280 有效战场区域掩码（排除顶部血条得分 HUD 与底部护盾/爆弹技能键）
PLAYFIELD_Y_TOP = 140
PLAYFIELD_Y_BOT = 1155


def _import_cv2() -> Any:
    import cv2  # type: ignore[import-not-found]

    return cv2


def _nms_detections(dets: list[Detection], iou_thr: float = 0.45) -> list[Detection]:
    if len(dets) <= 1:
        return dets
    ordered = sorted(dets, key=lambda d: d.conf, reverse=True)
    keep: list[Detection] = []
    for cand in ordered:
        duplicate = False
        for kept in keep:
            if kept.cls_id != cand.cls_id:
                continue
            ix1 = max(cand.x1, kept.x1)
            iy1 = max(cand.y1, kept.y1)
            ix2 = min(cand.x2, kept.x2)
            iy2 = min(cand.y2, kept.y2)
            iw = max(0.0, ix2 - ix1)
            ih = max(0.0, iy2 - iy1)
            inter = iw * ih
            union = cand.w * cand.h + kept.w * kept.h - inter + 1e-6
            if (inter / union) >= iou_thr:
                duplicate = True
                break
        if not duplicate:
            keep.append(cand)
    return keep


def _is_in_hud_mask(cx: float, cy: float) -> bool:
    # 排除左下爆弹/助战键、右下护盾/主动技键、最右侧极窄进度条、以及右上角好友竞赛头像框
    if cy >= 950.0 and (cx <= 145.0 or cx >= 575.0):
        return True
    if cx >= 690.0 and cy >= 620.0:
        return True
    if cx >= 495.0 and cy <= 235.0:
        return True
    return False


def is_sprint_animation_frame(frame_bgr: np.ndarray) -> bool:
    """检测是否处于「炽焰冲击 / 烈火」开局冲刺火焰动画帧（无敌无敌弹，训练时应跳过）。"""
    if frame_bgr is None or frame_bgr.ndim != 3:
        return False
    h, w = frame_bgr.shape[:2]
    # 冲刺火焰会在屏幕中下部正中 [300:420, 520:1150] 形成贯穿上下的极高亮白黄尾焰
    roi = frame_bgr[int(h * 0.44) : int(h * 0.86), int(w * 0.42) : int(w * 0.58)]
    if roi.size == 0:
        return False
    b = roi[:, :, 0].astype(np.float32)
    g = roi[:, :, 1].astype(np.float32)
    r = roi[:, :, 2].astype(np.float32)
    flame = (r > 235.0) & (g > 215.0) & ((r - b) > 55.0)
    return (float(np.count_nonzero(flame)) / float(flame.size)) >= 0.28


class MotionColorAutoLabeler:
    """基于多帧光流方向 + 形态/圆度/运动前景的《雷霆战机》弹幕自动标注器 & 零权重兜底检测器。

    经过实机 720x1280 实战截图迭代校准：
    - 屏蔽顶部得分/血条、右上好友头像框、左下爆弹/助战与右下护盾键；
    - 屏蔽自机本体与双僚机翼展区（±165px×±110px），杜绝把自家僚机光核当成敌弹；
    - 结合光流方向（剔除向上己方激光/导弹）+ 圆形/椭圆亮芯实心度（剔除 X2/击败 锯齿艺术字）识别真实敌弹；
    - 用前后帧差分前景识别真实移动敌机/BOSS，彻底杜绝框选静态森林/星空背景。
    """

    def __init__(self) -> None:
        self._prev_gray_half: np.ndarray | None = None
        self._last_player_pos: tuple[float, float] = (360.0, 965.0)
        self._player_template: np.ndarray | None = None

    def reset(self) -> None:
        self._prev_gray_half = None
        self._last_player_pos = (360.0, 965.0)
        self._player_template = None

    def detect_frame(
        self,
        frame_bgr: np.ndarray,
        *,
        prev_bgr: np.ndarray | None = None,
        player_hint: tuple[float, float] | None = None,
    ) -> list[Detection]:
        cv2 = _import_cv2()
        h, w = frame_bgr.shape[:2]
        if (w, h) != (720, 1280):
            img = cv2.resize(frame_bgr, (720, 1280), interpolation=cv2.INTER_AREA)
        else:
            img = frame_bgr

        gray_half = cv2.cvtColor(cv2.resize(img, (360, 640)), cv2.COLOR_BGR2GRAY)
        flow_half: np.ndarray | None = None
        diff_half: np.ndarray | None = None
        if prev_bgr is not None:
            prev_r = cv2.resize(prev_bgr, (360, 640), interpolation=cv2.INTER_AREA)
            prev_g = cv2.cvtColor(prev_r, cv2.COLOR_BGR2GRAY)
            flow_half = cv2.calcOpticalFlowFarneback(
                prev_g, gray_half, None, 0.5, 2, 11, 2, 5, 1.1, 0
            )
            diff_half = cv2.absdiff(gray_half, prev_g)
        elif self._prev_gray_half is not None:
            flow_half = cv2.calcOpticalFlowFarneback(
                self._prev_gray_half, gray_half, None, 0.5, 2, 11, 2, 5, 1.1, 0
            )
            diff_half = cv2.absdiff(gray_half, self._prev_gray_half)
        self._prev_gray_half = gray_half

        hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
        dets: list[Detection] = []

        # 1) 己方战机核心 (player_core)
        p_det = self._detect_player_core(cv2, img, hsv, player_hint=player_hint)
        if p_det is not None:
            dets.append(p_det)
            self._last_player_pos = (p_det.cx, p_det.cy)
        px, py = self._last_player_pos

        # 2) 增益道具 (powerup：青蓝护盾圈 / 金黄 >> 升级圈)
        powerups = self._detect_powerups(cv2, hsv, (px, py))
        dets.extend(powerups)

        # 3) 敌方激光 / 红色预警线 (enemy_laser)
        dets.extend(self._detect_enemy_lasers(cv2, hsv, flow_half, (px, py)))

        # 4) 敌方子弹 (enemy_bullet：紧凑圆/椭圆高能亮核，严格排除自机/僚机/己方上射激光/X2文字)
        dets.extend(self._detect_enemy_bullets(cv2, img, hsv, flow_half, (px, py), powerups))

        # 5) 敌机 / BOSS (enemy：上半屏显著实体，过滤静态森林/星空背景)
        dets.extend(self._detect_enemies(cv2, img, hsv, diff_half, (px, py)))

        # 6) 水晶/得分掉落 (gem)
        dets.extend(self._detect_gems(cv2, hsv, flow_half, (px, py), powerups))

        return _nms_detections(dets, iou_thr=0.45)

    def _detect_player_core(
        self,
        cv2: Any,
        img: np.ndarray,
        hsv: np.ndarray,
        *,
        player_hint: tuple[float, float] | None = None,
    ) -> Detection | None:
        # 雷霆战机判定核心是一个固定不旋转的「暗芯+纯白/品红亮环」驾驶舱靶心。
        # 首帧在战机机身中上部锁定靶心并自采样 56x56 模板，后续帧直接 NCC 模板匹配（±2px 精度，抗护盾/靠边/火力遮挡）。
        y1, y2 = 520, 1135
        x1, x2 = 0, 720
        ref_x, ref_y = player_hint if player_hint is not None else self._last_player_pos

        if self._player_template is not None:
            th, tw = self._player_template.shape[:2]
            roi_bgr = img[y1:y2, x1:x2]
            if roi_bgr.shape[0] >= th and roi_bgr.shape[1] >= tw:
                res = cv2.matchTemplate(roi_bgr, self._player_template, cv2.TM_CCOEFF_NORMED)
                _min_v, max_v, _min_l, max_l = cv2.minMaxLoc(res)
                if max_v >= 0.45:
                    cx = float(x1 + max_l[0] + tw * 0.5)
                    cy = float(y1 + max_l[1] + th * 0.5)
                    if not _is_in_hud_mask(cx, cy):
                        half = 30.0
                        return Detection(
                            cls_id=CLASS_NAME_TO_ID["player_core"],
                            cls_name="player_core",
                            conf=round(min(0.96, max(0.75, float(max_v))), 2),
                            x1=max(0.0, cx - half),
                            y1=max(0.0, cy - half),
                            x2=min(720.0, cx + half),
                            y2=min(1280.0, cy + half),
                        )

        # 未建立模板或短暂强遮挡时：宽体机身连通域 + 同心靶心（暗中心+高亮环）定位
        roi_v = hsv[y1:y2, x1:x2, 2]
        roi_s = hsv[y1:y2, x1:x2, 1]
        mask = ((roi_v > 205) | ((roi_v > 170) & (roi_s > 95))).astype(np.uint8) * 255
        mask[max(0, 955 - y1) :, :155] = 0
        mask[max(0, 955 - y1) :, 565:] = 0
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (19, 15))
        closed = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)
        num_labels, _labels, stats, centroids = cv2.connectedComponentsWithStats(closed)

        best_score = -1e9
        best_xy: tuple[float, float] | None = None
        best_bullseye_contrast = 0.0
        for idx in range(1, num_labels):
            area = int(stats[idx, cv2.CC_STAT_AREA])
            bx = int(stats[idx, cv2.CC_STAT_LEFT])
            by = int(stats[idx, cv2.CC_STAT_TOP])
            bw = int(stats[idx, cv2.CC_STAT_WIDTH])
            bh = int(stats[idx, cv2.CC_STAT_HEIGHT])
            if area < 4200 or bw < 85 or bh < 60:
                continue
            cx_raw = float(centroids[idx][0]) + x1
            cy_raw = float(y1 + by) + min(bh * 0.36, 82.0)
            if _is_in_hud_mask(cx_raw, cy_raw):
                continue

            # 在机身中上部局部窗内搜索「暗中心(r<=4) + 极亮环(6<=r<=11)」靶心
            sub_x1 = max(14, bx + int(bw * 0.25))
            sub_x2 = min(roi_v.shape[1] - 14, bx + int(bw * 0.75))
            sub_y1 = max(14, by + int(bh * 0.08))
            sub_y2 = min(roi_v.shape[0] - 14, by + int(bh * 0.55))
            local_contrast = 0.0
            if sub_x2 > sub_x1 + 10 and sub_y2 > sub_y1 + 10:
                vf = roi_v[sub_y1 - 12 : sub_y2 + 12, sub_x1 - 12 : sub_x2 + 12].astype(np.float32)
                inner_mean = cv2.blur(vf, (7, 7))
                outer_mean = cv2.blur(vf, (21, 21))
                # 亮环 - 暗中心
                ring_score = outer_mean - inner_mean
                inner_crop = ring_score[12:-12, 12:-12]
                max_val = float(inner_crop.max())
                if max_val > 42.0:
                    ry_i, rx_i = np.unravel_index(int(np.argmax(inner_crop)), inner_crop.shape)
                    cx_raw = float(x1 + sub_x1 + rx_i)
                    cy_raw = float(y1 + sub_y1 + ry_i)
                    local_contrast = max_val

            dist_ref = float(np.hypot(cx_raw - ref_x, cy_raw - ref_y))
            wide_bonus = 24.0 if bw >= bh * 0.80 else -20.0
            score = min(area, 42000) * 0.0020 + wide_bonus + local_contrast * 0.35 - dist_ref * 0.045
            if score > best_score:
                best_score = score
                best_xy = (cx_raw, cy_raw)
                best_bullseye_contrast = local_contrast

        if best_xy is None:
            cx, cy = ref_x, ref_y
            conf = 0.45
        else:
            cx, cy = best_xy
            conf = 0.88
            # 首次锁定高对比度靶心时，采样 56x56 战机核心模板供全序列稳定跟踪
            if self._player_template is None and best_bullseye_contrast >= 55.0:
                tx1, ty1 = int(round(cx)) - 28, int(round(cy)) - 28
                if 0 <= tx1 and tx1 + 56 <= 720 and 0 <= ty1 and ty1 + 56 <= 1280:
                    self._player_template = img[ty1 : ty1 + 56, tx1 : tx1 + 56].copy()

        half = 30.0
        return Detection(
            cls_id=CLASS_NAME_TO_ID["player_core"],
            cls_name="player_core",
            conf=conf,
            x1=max(0.0, cx - half),
            y1=max(0.0, cy - half),
            x2=min(720.0, cx + half),
            y2=min(1280.0, cy + half),
        )

    def _detect_powerups(self, cv2: Any, hsv: np.ndarray, player_pos: tuple[float, float]) -> list[Detection]:
        # 增益圆环：绿色「+」回血、金黄「>>」武器升级、青蓝护盾圈（实测外环 H∈[85..108], S>=135, V>=180）
        h_ch, s_ch, v_ch = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
        green_heal = (h_ch >= 44) & (h_ch <= 80) & (s_ch >= 115) & (v_ch >= 180)
        gold_upgrade = (h_ch >= 16) & (h_ch <= 34) & (s_ch >= 150) & (v_ch >= 195)
        cyan_ring = (h_ch >= 85) & (h_ch <= 108) & (s_ch >= 135) & (v_ch >= 180)
        mask = (green_heal | gold_upgrade | cyan_ring).astype(np.uint8) * 255
        mask[:PLAYFIELD_Y_TOP, :] = 0
        mask[PLAYFIELD_Y_BOT:, :] = 0
        # 屏蔽左下/右下角技能键，避免右下护盾青蓝环被误当成掉落增益
        mask[955:, :155] = 0
        mask[955:, 565:] = 0
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (15, 15))
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)

        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        px, py = player_pos
        out: list[Detection] = []
        for cnt in contours:
            area = cv2.contourArea(cnt)
            if not (900.0 <= area <= 11500.0):
                continue
            x, y, bw, bh = cv2.boundingRect(cnt)
            if not (40 <= bw <= 126 and 40 <= bh <= 126):
                continue
            ratio = bw / max(1.0, float(bh))
            if not (0.68 <= ratio <= 1.45):
                continue
            perim = cv2.arcLength(cnt, True) + 1e-6
            circ = 4.0 * np.pi * area / (perim * perim)
            if circ < 0.36:
                continue
            cx, cy = x + 0.5 * bw, y + 0.5 * bh
            if _is_in_hud_mask(cx, cy):
                continue
            if abs(cx - px) < 115.0 and abs(cy - py) < 95.0:
                continue
            # 确认包含足够高亮的核心/外环像素，且含绿色/金色特征或强青白光核（剔除普通深蓝星云）
            pv = v_ch[y : y + bh, x : x + bw]
            ph = h_ch[y : y + bh, x : x + bw]
            ps = s_ch[y : y + bh, x : x + bw]
            if float(np.percentile(pv, 92)) < 235.0:
                continue
            has_icon_color = (
                int(np.count_nonzero((ph >= 44) & (ph <= 80) & (ps >= 110) & (pv >= 180))) >= 120
                or int(np.count_nonzero((ph >= 16) & (ph <= 34) & (ps >= 145) & (pv >= 195))) >= 120
                or int(np.count_nonzero((ph >= 86) & (ph <= 104) & (ps >= 175) & (pv >= 230))) >= 240
            )
            if not has_icon_color:
                continue
            out.append(
                Detection(
                    cls_id=CLASS_NAME_TO_ID["powerup"],
                    cls_name="powerup",
                    conf=0.85,
                    x1=float(x),
                    y1=float(y),
                    x2=float(x + bw),
                    y2=float(y + bh),
                )
            )
        return out

    def _detect_enemy_lasers(
        self,
        cv2: Any,
        hsv: np.ndarray,
        flow_half: np.ndarray | None,
        player_pos: tuple[float, float],
    ) -> list[Detection]:
        # 敌方细长激光 / 红色预警线 / 超长炽焰激光束
        h_ch, s_ch, v_ch = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
        red_orange = (((h_ch <= 16) | (h_ch >= 166)) & (s_ch >= 160) & (v_ch >= 205)).astype(np.uint8) * 255
        red_orange[:PLAYFIELD_Y_TOP, :] = 0
        red_orange[PLAYFIELD_Y_BOT:, :] = 0
        red_orange = cv2.morphologyEx(red_orange, cv2.MORPH_CLOSE, np.ones((17, 5), np.uint8))

        contours, _ = cv2.findContours(red_orange, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        px, py = player_pos
        out: list[Detection] = []
        for cnt in contours:
            x, y, bw, bh = cv2.boundingRect(cnt)
            if bh < 135 or bw > 72:
                continue
            if (bh / max(1.0, float(bw))) < 3.6:
                continue
            cx = x + 0.5 * bw
            # 排除自机正上方发射的竖直激光
            if abs(cx - px) < 60.0 and (y + bh) >= (py - 80.0):
                continue
            if flow_half is not None:
                fx1, fx2 = max(0, x // 2), min(360, (x + bw) // 2 + 1)
                fy1, fy2 = max(0, y // 2), min(640, (y + bh) // 2 + 1)
                if float(np.mean(flow_half[fy1:fy2, fx1:fx2, 1])) < -2.5:
                    continue
            out.append(
                Detection(
                    cls_id=CLASS_NAME_TO_ID["enemy_laser"],
                    cls_name="enemy_laser",
                    conf=0.83,
                    x1=float(x),
                    y1=float(y),
                    x2=float(x + bw),
                    y2=float(y + bh),
                )
            )
        return out

    def _detect_enemy_bullets(
        self,
        cv2: Any,
        img: np.ndarray,
        hsv: np.ndarray,
        flow_half: np.ndarray | None,
        player_pos: tuple[float, float],
        powerups: Sequence[Detection],
    ) -> list[Detection]:
        # 敌方弹幕两类典型形态：
        # A) 圆形/椭圆高能弹珠（实测粉红/品红圆弹 H≈160~168, S≈210~245, V≈150~185；高亮红橙弹 V>=185）
        # B) 细长针形/梭形敌方能量弹（橙红/火红亮芯针弹，如暗黑魔碟密集竖射针弹）
        h_ch, s_ch, v_ch = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
        hostile_hue = (
            ((h_ch <= 18) | (h_ch >= 148)) & (s_ch >= 185) & (v_ch >= 138)
        ) | (
            ((h_ch <= 18) | (h_ch >= 145)) & (s_ch >= 130) & (v_ch >= 180)
        ) | (
            (h_ch >= 128) & (h_ch <= 145) & (s_ch >= 145) & (v_ch >= 195)
        )
        mask = hostile_hue.astype(np.uint8) * 255
        mask[:PLAYFIELD_Y_TOP, :] = 0
        mask[PLAYFIELD_Y_BOT:, :] = 0
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))

        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        px, py = player_pos
        out: list[Detection] = []
        for cnt in contours:
            area = cv2.contourArea(cnt)
            if not (45.0 <= area <= 3200.0):
                continue
            x, y, bw, bh = cv2.boundingRect(cnt)
            aspect = max(bw, bh) / max(1.0, float(min(bw, bh)))
            hull_area = cv2.contourArea(cv2.convexHull(cnt)) + 1e-6
            solidity = area / hull_area
            perim = cv2.arcLength(cnt, True) + 1e-6
            circ = 4.0 * np.pi * area / (perim * perim)

            is_orb = (
                10 <= bw <= 62
                and 10 <= bh <= 66
                and aspect <= 2.4
                and solidity >= 0.68
                and circ >= 0.46
            )
            is_needle = (
                8 <= bw <= 42
                and 42 <= bh <= 190
                and (bh / max(1.0, float(bw))) >= 2.2
                and solidity >= 0.70
            )
            if not (is_orb or is_needle):
                continue

            cx, cy = x + 0.5 * bw, y + 0.5 * bh
            if _is_in_hud_mask(cx, cy):
                continue
            # 仅排除自机核心机身与极近喷焰区，避免在贴脸致命弹幕区制造 330x250px 训练盲区
            if abs(cx - px) < 52.0 and -45.0 <= (cy - py) <= 65.0:
                continue
            if any(abs(cx - p.cx) < p.w * 0.75 and abs(cy - p.cy) < p.h * 0.75 for p in powerups):
                continue

            patch_v = v_ch[y : y + bh, x : x + bw]
            patch_s = s_ch[y : y + bh, x : x + bw]
            p90_v = float(np.percentile(patch_v, 90))
            p90_s = float(np.percentile(patch_s, 90))
            if is_needle:
                if p90_v < 225.0:
                    continue
                if abs(cx - px) < 70.0 and cy < py:
                    continue
            else:
                # 极高饱和纯品红/正红弹珠 (p90_s >= 200) 允许 V>=152，普通发光弹要求 V>=190
                min_v = 152.0 if p90_s >= 200.0 else 190.0
                if p90_v < min_v:
                    continue

            conf = 0.78 if (is_needle or circ >= 0.62) else 0.68
            if flow_half is not None:
                fx1, fx2 = max(0, x // 2), min(360, (x + bw) // 2 + 1)
                fy1, fy2 = max(0, y // 2), min(640, (y + bh) // 2 + 1)
                patch = flow_half[fy1:fy2, fx1:fx2]
                if patch.size > 0:
                    vy = float(np.median(patch[:, :, 1]))
                    vx = float(np.median(patch[:, :, 0]))
                    # 严格剔除己方高速向上发射的导弹/激光
                    if vy < -1.8:
                        continue
                    if abs(cx - px) < 62.0 and cy < py and vy < 0.8:
                        continue
                    speed = float(np.hypot(vx, vy))
                    if vy > 0.6 or speed > 1.2:
                        conf = 0.88
                    elif not (is_needle or (circ >= 0.58 and solidity >= 0.76)):
                        # 非紧凑圆弹且几乎静止时剔除（防背景/文字噪点）
                        if speed < 0.35:
                            continue

            out.append(
                Detection(
                    cls_id=CLASS_NAME_TO_ID["enemy_bullet"],
                    cls_name="enemy_bullet",
                    conf=conf,
                    x1=float(max(0, x - 3)),
                    y1=float(max(0, y - 3)),
                    x2=float(min(720, x + bw + 3)),
                    y2=float(min(1280, y + bh + 3)),
                )
            )
        return out

    def _detect_enemies(
        self,
        cv2: Any,
        img: np.ndarray,
        hsv: np.ndarray,
        diff_half: np.ndarray | None,
        player_pos: tuple[float, float],
    ) -> list[Detection]:
        # 上半屏真实敌机/BOSS（y∈[135, 620]）：
        # 1) 若顶部出现 BOSS 血条，结合金属边缘+高亮机身结构提取完整 BOSS 本体；
        # 2) 同时通过帧间变化前景提取移动小敌机，彻底过滤静态丛林/星空背景。
        y1, y2 = 135, 620
        px, py = player_pos
        out: list[Detection] = []

        # 检查顶部 BOSS 血条（[85..635, 88..112] 高饱和红/青血条）
        b_crop = hsv[88:112, 85:635]
        boss_bar_px = (
            (((b_crop[:, :, 0] <= 10) | (b_crop[:, :, 0] >= 165) | ((b_crop[:, :, 0] >= 85) & (b_crop[:, :, 0] <= 108)))
            & (b_crop[:, :, 1] >= 145)
            & (b_crop[:, :, 2] >= 165))
        )
        boss_present = (float(np.count_nonzero(boss_bar_px)) / float(boss_bar_px.size)) >= 0.08

        if boss_present:
            # BOSS 金属装甲具有清晰边缘梯度 + 与深暗星空的高对比度（先高斯平滑过滤背景星星，紧贴 BOSS 本体）
            by1, by2 = 122, 520
            bx1, bx2 = 45, 675
            gray_b = cv2.GaussianBlur(cv2.cvtColor(img[by1:by2, bx1:bx2], cv2.COLOR_BGR2GRAY), (5, 5), 0)
            edges = cv2.Canny(gray_b, 85, 195)
            edges = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (19, 19)))
            edges = cv2.morphologyEx(edges, cv2.MORPH_OPEN, np.ones((7, 7), np.uint8))
            b_cnts, _ = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            if b_cnts:
                largest = max(b_cnts, key=cv2.contourArea)
                lx, ly, lw, lh = cv2.boundingRect(largest)
                if lw >= 140 and lh >= 120 and (lw * lh) >= 20000:
                    gx, gy = lx + bx1, ly + by1
                    out.append(
                        Detection(
                            cls_id=CLASS_NAME_TO_ID["enemy"],
                            cls_name="enemy",
                            conf=0.86,
                            x1=float(gx),
                            y1=float(gy),
                            x2=float(gx + lw),
                            y2=float(gy + lh),
                        )
                    )

        if diff_half is not None:
            d_roi = diff_half[y1 // 2 : y2 // 2, 10:350]
            fg = (d_roi > 26).astype(np.uint8) * 255
            fg = cv2.morphologyEx(fg, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
            fg = cv2.morphologyEx(fg, cv2.MORPH_CLOSE, np.ones((15, 15), np.uint8))
            contours, _ = cv2.findContours(fg, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            scale = 2
            x_off = 20
        else:
            v_roi = hsv[y1:y2, 20:700, 2]
            fg = (v_roi > 155).astype(np.uint8) * 255
            fg = cv2.morphologyEx(fg, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
            fg = cv2.morphologyEx(fg, cv2.MORPH_CLOSE, np.ones((19, 19), np.uint8))
            contours, _ = cv2.findContours(fg, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            scale = 1
            x_off = 20

        for cnt in contours:
            x, y, bw, bh = cv2.boundingRect(cnt)
            gx = x * scale + x_off
            gy = y * scale + y1
            gw = bw * scale
            gh = bh * scale
            area = gw * gh
            if not (3600 <= area <= 195000):
                continue
            if gw < 55 or gh < 50 or gw > 540 or gh > 420:
                continue
            cx, cy = gx + 0.5 * gw, gy + 0.5 * gh
            if _is_in_hud_mask(cx, cy):
                continue
            if abs(cx - px) < 110.0 and abs(cy - py) < 120.0:
                continue
            # 排除自机正上方己方主激光束特效（青色/紫色宽激光）
            if abs(cx - px) < 125.0 and cy > 340.0:
                continue
            # 若已被主 BOSS 大框完全包含，不再拆成炮口碎片
            if boss_present and out and (
                gx >= out[0].x1 - 15 and gy >= out[0].y1 - 15
                and (gx + gw) <= out[0].x2 + 15 and (gy + gh) <= out[0].y2 + 15
            ):
                continue
            patch_h = hsv[gy : gy + gh, gx : gx + gw, 0]
            patch_v = hsv[gy : gy + gh, gx : gx + gw, 2]
            green_bg_ratio = float(np.mean((patch_h >= 35) & (patch_h <= 85) & (patch_v < 150)))
            if green_bg_ratio > 0.45:
                continue
            if float(np.percentile(patch_v, 90)) < 165.0:
                continue
            out.append(
                Detection(
                    cls_id=CLASS_NAME_TO_ID["enemy"],
                    cls_name="enemy",
                    conf=0.76,
                    x1=float(gx),
                    y1=float(gy),
                    x2=float(gx + gw),
                    y2=float(gy + gh),
                )
            )
        out.sort(key=lambda d: d.w * d.h, reverse=True)
        return out[:5]

    def _detect_gems(
        self,
        cv2: Any,
        hsv: np.ndarray,
        flow_half: np.ndarray | None,
        player_pos: tuple[float, float],
        powerups: Sequence[Detection],
    ) -> list[Detection]:
        # 掉落水晶：极高亮度紧凑棱镜晶体（强局部对比度，严格剔除缓慢滚动的蓝色星空星云背景）
        h_ch, s_ch, v_ch = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
        gem_mask = (
            ((h_ch >= 50) & (h_ch <= 82) & (s_ch >= 165) & (v_ch >= 215))
            | ((h_ch >= 86) & (h_ch <= 100) & (s_ch >= 160) & (v_ch >= 220))
        ).astype(np.uint8) * 255
        gem_mask[:220, :] = 0
        gem_mask[PLAYFIELD_Y_BOT:, :] = 0
        contours, _ = cv2.findContours(gem_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        px, py = player_pos
        out: list[Detection] = []
        for cnt in contours:
            area = cv2.contourArea(cnt)
            if not (140.0 <= area <= 1150.0):
                continue
            x, y, bw, bh = cv2.boundingRect(cnt)
            if not (14 <= bw <= 46 and 14 <= bh <= 46):
                continue
            aspect = max(bw, bh) / max(1.0, float(min(bw, bh)))
            if aspect > 1.75:
                continue
            hull_area = cv2.contourArea(cv2.convexHull(cnt)) + 1e-6
            if (area / hull_area) < 0.72:
                continue
            cx, cy = x + 0.5 * bw, y + 0.5 * bh
            if _is_in_hud_mask(cx, cy):
                continue
            if abs(cx - px) < 145.0 and abs(cy - py) < 110.0:
                continue
            # 排除自机正上方己方青色主激光束碎片
            if abs(cx - px) < 110.0 and cy < py:
                continue
            if any(abs(cx - p.cx) < p.w * 0.75 and abs(cy - p.cy) < p.h * 0.75 for p in powerups):
                continue
            # 局部亮度前景对比度检验：真实晶体核心极亮 (p95>=238) 且显著亮于周围 14px 背景环
            core_v = float(np.percentile(v_ch[y : y + bh, x : x + bw], 95))
            if core_v < 238.0:
                continue
            rx1, rx2 = max(0, x - 14), min(720, x + bw + 14)
            ry1, ry2 = max(0, y - 14), min(1280, y + bh + 14)
            ring_median = float(np.median(v_ch[ry1:ry2, rx1:rx2]))
            if (core_v - ring_median) < 55.0:
                continue
            if flow_half is not None:
                fx1, fx2 = max(0, x // 2), min(360, (x + bw) // 2 + 1)
                fy1, fy2 = max(0, y // 2), min(640, (y + bh) // 2 + 1)
                patch = flow_half[fy1:fy2, fx1:fx2]
                if patch.size > 0 and float(np.median(patch[:, :, 1])) < 0.25:
                    continue
            out.append(
                Detection(
                    cls_id=CLASS_NAME_TO_ID["gem"],
                    cls_name="gem",
                    conf=0.72,
                    x1=float(x),
                    y1=float(y),
                    x2=float(x + bw),
                    y2=float(y + bh),
                )
            )
        return out[:14]


def detections_to_yolo_lines(dets: Sequence[Detection], img_w: int = 720, img_h: int = 1280) -> list[str]:
    """将 Detection 列表转换为标准 YOLO txt 标注行：`cls cx cy w h`（归一化 0~1）。"""
    lines: list[str] = []
    for d in dets:
        cx = min(1.0, max(0.0, d.cx / float(img_w)))
        cy = min(1.0, max(0.0, d.cy / float(img_h)))
        bw = min(1.0, max(1e-4, d.w / float(img_w)))
        bh = min(1.0, max(1e-4, d.h / float(img_h)))
        lines.append(f"{d.cls_id} {cx:.6f} {cy:.6f} {bw:.6f} {bh:.6f}")
    return lines


def render_detections_overlay(frame_bgr: np.ndarray, dets: Sequence[Detection]) -> np.ndarray:
    """将检测框按类别着色渲染到画面上，用于人工/视觉核查标注质量与 YOLO 推理效果。"""
    cv2 = _import_cv2()
    canvas = frame_bgr.copy()
    colors = {
        0: (0, 255, 0),      # player_core: 绿
        1: (0, 60, 255),     # enemy_bullet: 红
        2: (255, 0, 255),    # enemy_laser: 紫红
        3: (0, 180, 255),    # enemy: 橙
        4: (255, 255, 0),    # powerup: 青
        5: (0, 255, 255),    # gem: 黄
    }
    for d in dets:
        color = colors.get(d.cls_id, (255, 255, 255))
        p1 = (int(d.x1), int(d.y1))
        p2 = (int(d.x2), int(d.y2))
        cv2.rectangle(canvas, p1, p2, color, 2)
        label = f"{d.cls_name}:{d.conf:.2f}"
        cv2.putText(
            canvas,
            label,
            (p1[0], max(16, p1[1] - 4)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.45,
            color,
            1,
            cv2.LINE_AA,
        )
    return canvas


def write_yolo_data_yaml(dataset_dir: Path) -> Path:
    yaml_path = dataset_dir / "data.yaml"
    lines = [
        f"path: {dataset_dir.resolve().as_posix()}",
        "train: images/train",
        "val: images/val",
        f"nc: {len(COMBAT_CLASSES)}",
        "names:",
    ]
    for idx, name in enumerate(COMBAT_CLASSES):
        lines.append(f"  {idx}: {name}")
    yaml_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return yaml_path

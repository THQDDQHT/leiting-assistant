from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Sequence

import numpy as np

from agent.combat.types import CombatFrameState, Detection, DodgeCommand, TrackedBullet


@dataclass(frozen=True)
class DodgeConfig:
    # 720x1280 竖屏安全活动边界（避开底部左右护盾/爆弹键与顶部 HUD）
    x_min: float = 72.0
    x_max: float = 648.0
    y_min: float = 640.0
    y_max: float = 1135.0
    preferred_y: float = 995.0

    # 判定与安全余量（px）
    player_hitbox_radius: float = 20.0
    bullet_safety_margin: float = 34.0
    laser_safety_margin: float = 52.0
    enemy_safety_margin: float = 68.0

    # 速度外推时间点（秒）与权重
    lookahead_horizons: tuple[float, ...] = (0.0, 0.14, 0.28, 0.42)
    lookahead_weights: tuple[float, ...] = (1.35, 1.15, 0.85, 0.55)

    # 每帧最大步长与平滑阻尼（防高频微抖）
    max_step_px: float = 88.0
    deadzone_px: float = 8.0
    move_cost_weight: float = 0.018

    # 生存紧急阈值（当最优可达点仍面临极高碰撞威胁时开盾或交爆弹）
    panic_threat_threshold: float = 22.0
    low_hp_bomb_threshold: float = 0.48
    shield_enabled: bool = True
    bomb_enabled: bool = True
    shield_cooldown_s: float = 10.0
    bomb_cooldown_s: float = 12.0
    max_bombs_per_life: int = 4

    # 战术权重（安全时主动拾取护盾/升级，并对准敌机输出）
    powerup_reward: float = 5.5
    gem_reward: float = 1.2
    enemy_align_reward: float = 1.6
    wall_penalty: float = 1.8


@dataclass
class _TrackEntry:
    track_id: int
    cx: float
    cy: float
    radius: float
    vx: float
    vy: float
    last_ts: float
    conf: float
    vel_samples: int = 0
    is_own_fire: bool = False


class BulletVelocityTracker:
    """帧间最近邻敌弹追踪器：估算每颗敌弹的 (vx, vy) 速度向量用于轨迹外推避弹。"""

    def __init__(
        self,
        *,
        max_match_dist: float = 62.0,
        vel_ema: float = 0.55,
        default_vy: float = 240.0,
        max_speed: float = 1100.0,
    ) -> None:
        self.max_match_dist = float(max_match_dist)
        self.vel_ema = float(vel_ema)
        self.default_vy = float(default_vy)
        self.max_speed = float(max_speed)
        self._next_id = 1
        self._tracks: list[_TrackEntry] = []

    def reset(self) -> None:
        self._tracks.clear()
        self._next_id = 1

    def update(
        self,
        timestamp: float,
        bullet_detections: Sequence[Detection],
        *,
        player_pos: tuple[float, float] | None = None,
    ) -> list[TrackedBullet]:
        if not bullet_detections:
            self._tracks.clear()
            return []

        prev = self._tracks
        used_prev: set[int] = set()
        new_tracks: list[_TrackEntry] = []
        tracked_out: list[TrackedBullet] = []

        for det in bullet_detections:
            cx, cy, rad = det.cx, det.cy, max(6.0, min(42.0, det.radius))
            best_idx = -1
            best_dist = self.max_match_dist
            for idx, tr in enumerate(prev):
                if idx in used_prev:
                    continue
                dt = max(1e-3, timestamp - tr.last_ts)
                if dt > 0.35:
                    continue
                pred_x = tr.cx + tr.vx * min(dt, 0.12)
                pred_y = tr.cy + tr.vy * min(dt, 0.12)
                dist = math.hypot(cx - pred_x, cy - pred_y)
                if dist < best_dist:
                    best_dist = dist
                    best_idx = idx

            if best_idx >= 0:
                used_prev.add(best_idx)
                tr = prev[best_idx]
                dt = max(1e-3, timestamp - tr.last_ts)
                raw_vx = (cx - tr.cx) / dt
                raw_vy = (cy - tr.cy) / dt
                raw_vx = max(-self.max_speed, min(self.max_speed, raw_vx))
                raw_vy = max(-self.max_speed, min(self.max_speed, raw_vy))
                is_dup_frame = tr.vel_samples == 0 and dt < 0.03 and abs(cx - tr.cx) < 0.5 and abs(cy - tr.cy) < 0.5
                if is_dup_frame:
                    vx, vy = tr.vx, tr.vy
                    vel_samples = 0
                elif tr.vel_samples == 0:
                    # 首次测得真实帧间位移时直接采纳，不被默认先验拖偏
                    vx, vy = raw_vx, raw_vy
                    vel_samples = 1
                else:
                    vx = self.vel_ema * raw_vx + (1.0 - self.vel_ema) * tr.vx
                    vy = self.vel_ema * raw_vy + (1.0 - self.vel_ema) * tr.vy
                    vel_samples = tr.vel_samples + 1
                tid = tr.track_id
                prev_own_fire = tr.is_own_fire
            else:
                tid = self._next_id
                self._next_id += 1
                vx = 0.0
                vy = self.default_vy
                vel_samples = 0
                prev_own_fire = False

            # 物理安全复核：保留己方上行火力轨迹但打标 is_own_fire，避免偶数帧重新生成向下先验闪烁误躲
            own_fire = prev_own_fire and vy < -120.0
            if player_pos is not None:
                px, py = player_pos
                if vy < -320.0 and cy < py + 20.0 and abs(cx - px) < 62.0:
                    own_fire = True

            entry = _TrackEntry(
                track_id=tid,
                cx=cx,
                cy=cy,
                radius=rad,
                vx=vx,
                vy=vy,
                last_ts=timestamp,
                conf=det.conf,
                vel_samples=vel_samples,
                is_own_fire=own_fire,
            )
            new_tracks.append(entry)
            if not own_fire:
                tracked_out.append(
                    TrackedBullet(
                        track_id=tid,
                        cx=cx,
                        cy=cy,
                        radius=rad,
                        vx=vx,
                        vy=vy,
                        conf=det.conf,
                    )
                )

        self._tracks = new_tracks
        return tracked_out


@dataclass
class SafetyGridDodgePlanner:
    """向量化 2D 安全网格避弹规划器（纯 NumPy，<1ms/帧）。

    相比朴素人工势场（容易在双侧弹墙间震荡），直接对全局+局部 160+ 候选落点计算
    「多时间窗子弹外推碰撞风险 + 激光走廊 + 穿弹路径惩罚 + 角落围困惩罚 - 拾取/输出奖励」，
    取最低总代价点，并在无安全缝隙时自动触发护盾或爆弹保命。
    """

    config: DodgeConfig = field(default_factory=DodgeConfig)
    last_shield_ts: float = -999.0
    last_bomb_ts: float = -999.0
    bombs_used_this_life: int = 0
    _global_grid: np.ndarray = field(init=False, repr=False)

    def __post_init__(self) -> None:
        xs = np.linspace(self.config.x_min, self.config.x_max, 17, dtype=np.float32)
        ys = np.linspace(self.config.y_min, self.config.y_max, 7, dtype=np.float32)
        gx, gy = np.meshgrid(xs, ys)
        self._global_grid = np.stack([gx.ravel(), gy.ravel()], axis=1)

    def reset_life(self, now: float) -> None:
        self.last_shield_ts = -999.0
        self.last_bomb_ts = -999.0
        self.bombs_used_this_life = 0

    def _build_candidates(self, px: float, py: float) -> np.ndarray:
        # 局部高密候选环 + 当前点 + 全局稀疏网格
        offsets = [
            (0.0, 0.0),
            (-42.0, 0.0), (42.0, 0.0), (0.0, -42.0), (0.0, 42.0),
            (-85.0, 0.0), (85.0, 0.0), (-60.0, -45.0), (60.0, -45.0),
            (-60.0, 45.0), (60.0, 45.0), (-130.0, 0.0), (130.0, 0.0),
            (-110.0, -65.0), (110.0, -65.0), (0.0, -90.0), (0.0, 80.0),
        ]
        local = np.array(
            [
                (
                    min(self.config.x_max, max(self.config.x_min, px + dx)),
                    min(self.config.y_max, max(self.config.y_min, py + dy)),
                )
                for dx, dy in offsets
            ],
            dtype=np.float32,
        )
        return np.vstack([local, self._global_grid])

    def _evaluate_threat(
        self,
        points: np.ndarray,
        state: CombatFrameState,
    ) -> np.ndarray:
        """计算每个候选点 (N, 2) 仅由敌方子弹/激光/敌机产生的危险度得分。"""
        n = points.shape[0]
        threat = np.zeros(n, dtype=np.float32)
        cfg = self.config
        cx = points[:, 0:1]  # (N, 1)
        cy = points[:, 1:2]  # (N, 1)

        # 1) 敌方子弹多时间窗轨迹外推
        if state.bullets:
            bx0 = np.array([b.cx for b in state.bullets], dtype=np.float32)[None, :]
            by0 = np.array([b.cy for b in state.bullets], dtype=np.float32)[None, :]
            bvx = np.array([b.vx for b in state.bullets], dtype=np.float32)[None, :]
            bvy = np.array([b.vy for b in state.bullets], dtype=np.float32)[None, :]
            brad = np.array([b.radius for b in state.bullets], dtype=np.float32)[None, :]
            safe_r = brad + cfg.player_hitbox_radius + cfg.bullet_safety_margin
            hard_r = brad + cfg.player_hitbox_radius + 8.0

            for horizon, weight in zip(cfg.lookahead_horizons, cfg.lookahead_weights):
                bx = bx0 + bvx * horizon
                by = by0 + bvy * horizon
                dist2 = (cx - bx) ** 2 + (cy - by) ** 2
                dist = np.sqrt(dist2 + 1e-4)
                # 硬碰撞区急剧抬升代价 + 软警戒区高斯平滑排斥
                in_hard = np.maximum(0.0, hard_r - dist) / np.maximum(1.0, hard_r)
                soft = np.exp(-0.5 * (dist / np.maximum(12.0, safe_r)) ** 2)
                threat += weight * np.sum(38.0 * (in_hard ** 2) + 8.5 * soft, axis=1)

        # 2) 敌方激光/红线走廊风险
        for laser in state.lasers:
            half_w = 0.5 * laser.w + cfg.laser_safety_margin
            dx = np.abs(points[:, 0] - laser.cx)
            in_y = (points[:, 1] >= (laser.y1 - 40.0)) & (points[:, 1] <= (laser.y2 + 220.0))
            corridor = np.exp(-0.5 * (dx / max(18.0, half_w)) ** 2)
            hard_hit = (dx < (0.5 * laser.w + cfg.player_hitbox_radius + 10.0)).astype(np.float32)
            threat += np.where(in_y, 26.0 * hard_hit + 14.0 * corridor, 4.0 * corridor)

        # 3) 敌机本体碰撞风险
        if state.enemies:
            ex = np.array([e.cx for e in state.enemies], dtype=np.float32)[None, :]
            ey = np.array([e.cy for e in state.enemies], dtype=np.float32)[None, :]
            er = np.array([e.radius for e in state.enemies], dtype=np.float32)[None, :] + cfg.enemy_safety_margin
            dist = np.sqrt((cx - ex) ** 2 + (cy - ey) ** 2 + 1e-4)
            threat += np.sum(12.0 * np.exp(-0.5 * (dist / np.maximum(24.0, er)) ** 2), axis=1)

        return threat

    def plan(self, state: CombatFrameState) -> DodgeCommand:
        cfg = self.config
        px = min(cfg.x_max, max(cfg.x_min, float(state.player_pos[0])))
        py = min(cfg.y_max, max(cfg.y_min, float(state.player_pos[1])))

        candidates = self._build_candidates(px, py)
        origin = np.array([[px, py]], dtype=np.float32)

        # 对所有候选点先截断到单帧真实可达步长 max_step_px，评估实际落点与路径中点威胁，杜绝盲追远点撞弹墙
        deltas = candidates - origin
        raw_dist = np.sqrt(deltas[:, 0] ** 2 + deltas[:, 1] ** 2 + 1e-6)
        step_scale = np.minimum(1.0, cfg.max_step_px / raw_dist).astype(np.float32)
        step_pts = origin + deltas * step_scale[:, None]

        goal_threat = self._evaluate_threat(candidates, state)
        step_threat = self._evaluate_threat(step_pts, state)
        mids = 0.5 * (step_pts + origin)
        mid_threat = self._evaluate_threat(mids, state)
        effective_threat = np.maximum(step_threat, 0.65 * goal_threat)

        # 角落/边缘惩罚与纵深偏好
        edge_dist = np.minimum(step_pts[:, 0] - cfg.x_min, cfg.x_max - step_pts[:, 0])
        wall_pen = cfg.wall_penalty * np.exp(-np.maximum(0.0, edge_dist) / 38.0)
        y_pen = 0.0045 * np.abs(step_pts[:, 1] - cfg.preferred_y)

        # 移动代价（当前已安全时抑制乱晃）
        move_dist = np.sqrt((candidates[:, 0] - px) ** 2 + (candidates[:, 1] - py) ** 2 + 1e-4)
        move_pen = cfg.move_cost_weight * move_dist

        # 战术奖励（仅在低威胁处积极生效，高威胁时自动衰减让位保命）
        safety_gate = np.exp(-effective_threat / 6.0)
        reward = np.zeros(candidates.shape[0], dtype=np.float32)

        for pwr in state.powerups:
            if pwr.cy >= (cfg.y_min - 180.0):
                d = np.sqrt((candidates[:, 0] - pwr.cx) ** 2 + (candidates[:, 1] - pwr.cy) ** 2 + 1e-4)
                reward += cfg.powerup_reward * np.exp(-d / 165.0)

        for gem in state.gems:
            if gem.cy >= (cfg.y_min - 120.0):
                d = np.sqrt((candidates[:, 0] - gem.cx) ** 2 + (candidates[:, 1] - gem.cy) ** 2 + 1e-4)
                reward += cfg.gem_reward * np.exp(-d / 140.0)

        if state.enemies:
            # 优先对准位置最靠下或面积最大的敌机/BOSS 纵轴输出
            primary = max(state.enemies, key=lambda e: e.w * e.h + 10.0 * e.cy)
            dx_enemy = np.abs(candidates[:, 0] - primary.cx)
            reward += cfg.enemy_align_reward * np.exp(-dx_enemy / 110.0)

        total_cost = effective_threat + 0.50 * mid_threat + wall_pen + y_pen + move_pen - safety_gate * reward

        # 优先考虑单帧真实可达落点安全，再兼顾全局大转移
        best_idx = int(np.argmin(total_cost))
        goal_x = float(step_pts[best_idx, 0])
        goal_y = float(step_pts[best_idx, 1])
        best_threat = float(step_threat[best_idx])
        reachable_min_threat = float(np.min(step_threat))
        cur_threat = float(step_threat[0])  # candidate[0] 恒为当前位置 (px, py)

        raw_dx = goal_x - px
        raw_dy = goal_y - py
        step_len = math.hypot(raw_dx, raw_dy)
        if step_len < cfg.deadzone_px and cur_threat < 2.5:
            dx, dy = 0.0, 0.0
            tx, ty = px, py
        else:
            dx, dy = raw_dx, raw_dy
            tx, ty = goal_x, goal_y

        # 紧急保命决策：所有可达落点均被弹幕封死，或低血量高威胁 -> 优先开盾，次选爆弹
        now = state.timestamp
        trigger_shield = False
        trigger_bomb = False
        shield_ready = cfg.shield_enabled and (now - self.last_shield_ts) >= cfg.shield_cooldown_s
        bomb_ready = (
            cfg.bomb_enabled
            and cfg.max_bombs_per_life > 0
            and self.bombs_used_this_life < cfg.max_bombs_per_life
            and (now - self.last_bomb_ts) >= cfg.bomb_cooldown_s
        )
        trapped = reachable_min_threat >= cfg.panic_threat_threshold and cur_threat >= cfg.panic_threat_threshold
        low_hp_danger = state.hp_ratio <= cfg.low_hp_bomb_threshold and cur_threat >= 8.0

        reason = "巡航输出"
        if trapped or low_hp_danger:
            if shield_ready:
                trigger_shield = True
                self.last_shield_ts = now
                reason = f"紧急开盾(threat={best_threat:.1f}, hp={state.hp_ratio:.0%})"
            elif bomb_ready:
                trigger_bomb = True
                self.last_bomb_ts = now
                self.bombs_used_this_life += 1
                reason = f"紧急爆弹清屏(threat={best_threat:.1f}, hp={state.hp_ratio:.0%})"
            else:
                reason = f"极限规避(threat={best_threat:.1f})"
        elif cur_threat >= 3.5:
            reason = f"主动避弹(cur={cur_threat:.1f}->{best_threat:.1f})"
        elif state.powerups and step_len >= cfg.deadzone_px:
            reason = "安全拾取增益"
        elif state.boss_active and shield_ready and cur_threat >= 2.0:
            trigger_shield = True
            self.last_shield_ts = now
            reason = "BOSS 阶段常规护盾"

        return DodgeCommand(
            target_x=round(tx, 1),
            target_y=round(ty, 1),
            dx=round(dx, 1),
            dy=round(dy, 1),
            trigger_shield=trigger_shield,
            trigger_bomb=trigger_bomb,
            threat_score=round(best_threat, 2),
            reason=reason,
        )

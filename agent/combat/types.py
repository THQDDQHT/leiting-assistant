from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

# 6 类核心战斗目标（与 YOLO data.yaml 类别索引严格一致）
COMBAT_CLASSES: tuple[str, ...] = (
    "player_core",   # 0: 己方战机核心判定点
    "enemy_bullet",  # 1: 敌方子弹/弹幕
    "enemy_laser",   # 2: 敌方激光或红色预警线
    "enemy",         # 3: 敌机 / 精英 / BOSS 本体
    "powerup",       # 4: 护盾 / 武器升级 / 暴走等功能掉落
    "gem",           # 5: 水晶 / 金币 / 宝箱等得分掉落
)

CLASS_NAME_TO_ID: dict[str, int] = {name: idx for idx, name in enumerate(COMBAT_CLASSES)}


@dataclass(frozen=True)
class Detection:
    cls_id: int
    cls_name: str
    conf: float
    x1: float
    y1: float
    x2: float
    y2: float

    @property
    def cx(self) -> float:
        return 0.5 * (self.x1 + self.x2)

    @property
    def cy(self) -> float:
        return 0.5 * (self.y1 + self.y2)

    @property
    def w(self) -> float:
        return max(1.0, self.x2 - self.x1)

    @property
    def h(self) -> float:
        return max(1.0, self.y2 - self.y1)

    @property
    def radius(self) -> float:
        return 0.5 * max(self.w, self.h)


@dataclass(frozen=True)
class TrackedBullet:
    track_id: int
    cx: float
    cy: float
    radius: float
    vx: float  # px / second
    vy: float  # px / second
    conf: float = 1.0


@dataclass(frozen=True)
class CombatFrameState:
    timestamp: float
    player_pos: tuple[float, float]
    bullets: tuple[TrackedBullet, ...] = ()
    lasers: tuple[Detection, ...] = ()
    enemies: tuple[Detection, ...] = ()
    powerups: tuple[Detection, ...] = ()
    gems: tuple[Detection, ...] = ()
    boss_active: bool = False
    hp_ratio: float = 1.0


@dataclass(frozen=True)
class DodgeCommand:
    target_x: float
    target_y: float
    dx: float
    dy: float
    trigger_shield: bool = False
    trigger_bomb: bool = False
    threat_score: float = 0.0
    reason: str = ""


@dataclass
class CombatTelemetry:
    active: bool = False
    started: bool = False
    mode: str = ""
    backend: str = "unknown"
    model_path: str = ""
    started_at: float = 0.0
    elapsed_seconds: float = 0.0
    frames_processed: int = 0
    avg_fps: float = 0.0
    avg_infer_ms: float = 0.0
    bullets_detected_total: int = 0
    max_bullets_in_frame: int = 0
    lasers_detected_total: int = 0
    powerups_chased: int = 0
    dodges_issued: int = 0
    shields_used: int = 0
    bombs_used: int = 0
    paid_revives_used: int = 0
    equations_picked: int = 0
    hp_ratio: float = 1.0
    boss_active: bool = False
    last_player_pos: tuple[float, float] = (360.0, 980.0)
    last_threat_score: float = 0.0
    result: str = "running"
    note: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

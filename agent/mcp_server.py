from __future__ import annotations

import asyncio
import atexit
import base64
import hmac
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from urllib.parse import urlparse
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator

from PIL import Image as PilImage

from agent.core.audit_logger import parse_stamina_text
from agent.core.growth_plan import EquippedGear, ExchangeItem, plan_growth
from agent.core.combat_hud import battle_badge_visible_bgr, has_defeat_message, read_combat_hud_metrics_bgr
from agent.core.ocr_utils import extract_integers, parse_remaining_count
from agent.core.revive import ReviveScreen, handle_revive, revive_chances
from agent.core.runtime_state import RuntimeSession
from agent.core.safety_guard import AssetSafetyGuard, OfferFrame
from agent.core.stop import STOP_FLAG_FILE
from agent.core.ui_guards import (
    is_modal_safe_to_confirm,
    modal_has_diamond_icon_bgr,
    screen_has_spend_risk,
)
from agent.mcp_observer import CLICK_COORD_SPACE, ScreenFrame, ScreenObserver, ocr_boxes

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TELEMETRY_FILE = PROJECT_ROOT / "runtime" / "combat_telemetry.json"
HANDOFF_TIMEOUT_SECONDS = 2.5

# 对外暴露的语义任务名 -> MaaFramework Pipeline 入口节点映射
TASK_ENTRY_MAP: dict[str, tuple[str, str]] = {
    "startup_and_home": ("Task_StartupAndHome", "启动游戏并到达首页"),
    "daily_shop_explore": ("Task_ShopAndInterstellar", "商城免费 & 星际探索"),
    "daily_stamina_friends": ("Task_StaminaAndFriends", "体力获取 & 好友收赠"),
    "daily_treasure_hunt": ("Task_TreasureHunt", "免费夺宝（宝箱、转盘与每日星辉）"),
    "daily_equipment_growth": ("Task_EquipmentGrowth", "每日快速进阶检查（不换装/不改UP）"),
    "warehouse_maintain": ("Task_WarehouseMaintain", "仓库维护（装备合成与经验合成）"),
    "sweep_hero_and_levels": ("Task_HeroAndLevelSweep", "英雄材料 & 主线扫荡"),
    "daily_rotating_events": ("Task_RotatingEvents", "限时活动的每日免费次数与奖励"),
    "sweep_advance_materials": ("Task_AdvanceMaterials", "三星至五星进阶材料补库"),
    "configure_boss_rewards": ("Task_BossTargets", "手动设置各站三格奖励与装备UP（日常不调用）"),
    "sweep_boss_quote": ("Task_BossQuote", "按今日预算核价并结算当前BOSS扫荡框"),
    "sweep_events_and_boss": ("Task_EventsAndBoss", "三大活动关卡 & BOSS 高两档扫荡（保留用户UP）"),
    "team_daily": ("Task_TeamDaily", "战队日常（捐献、征讨与阶段/等级领奖）"),
    "challenge_overlimit": ("Task_OverlimitMode", "超限模式（四星座目标补满）"),
    "challenge_endless": ("Task_EndlessMode", "无尽好友模式（买齐6道具+祝福+6次闪击，不改预设）"),
    "challenge_endless_group": ("Task_EndlessGroup", "无尽限时小组赛"),
    "challenge_endless_championship": ("Task_EndlessChampionship", "无尽争霸赛"),
    "challenge_cruise": ("Task_DeepSpaceCruise", "星域巡航 & 深空巡航"),
    "challenge_star_tower": ("Task_StarTower", "逐星长阶（每日免费信标与爬塔）"),
    "challenge_void_rift": ("Task_VoidRift", "虚空裂隙（每日免费密钥与虚空讨伐）"),
    "challenge_evil_arena": ("Task_EvilArena", "全员恶人竞技场（零钻 debuff 合成）"),
    "daily_mail_and_rewards": ("Task_MailAndDailyRewards", "邮箱、活跃度与首页四标签领奖"),
    "session_report": ("Task_SessionReport", "生成图文审计战报"),
    "yolo_auto_combat": ("Task_YoloAutoCombat", "实时 GPU YOLO 弹幕躲避自动战斗"),
}

# 原子点击/识字点击时的扣钻风险关键词（服务端硬防线，不完全信任上层 LLM）
DIAMOND_RISK_KEYWORDS = ("钻石", "充值", "购买", "消费", "花费", "消耗", "出售", "立即支付", "首充", "特惠礼包")
MCP_PURCHASES = {
    "stamina": ((50, 100, 150, 200), ("体力购买",), [180, 270, 360, 90], [90, 735, 230, 85], (203, 776)),
    "overlimit_max": ((200,), ("超限挑战", "试用"), [30, 380, 660, 620], [500, 915, 175, 75], (585, 952)),
    "boss_single": ((50, 100), ("是否消耗", "钻石", "扫荡"), [45, 450, 630, 215], [45, 480, 630, 175], (503, 736)),
}
SAFE_CANCEL_TEXT_RE = re.compile(r"^(?:取\s*消|关\s*闭|放\s*弃|稍\s*后\s*参\s*与|认\s*输\s*了)$")
FORBIDDEN_OVERRIDE_NODES = frozenset({
    "Session_InitConfig",
    "Session_InitDiamondBudget",
    "Session_InitVipMode",
    "Session_InitCombatMode",
    "Task_SessionReport",
    "Popup_ConfirmGeneric",
    "Router_EnsureHome",
})
FORBIDDEN_OVERRIDE_PARAM_KEYS = frozenset({
    "enable_wreck_sale",
    "sale_whitelist",
    "report_path",
    "html_path",
    "save_dir",
    "webhook_url",
    "diamond_budget",
    "ledger_path",
    "run_id",
})
MAX_DIAMOND_BUDGET = 50000
MAX_JOB_HISTORY = 100


def _validate_pipeline_overrides(overrides: dict[str, Any] | None) -> dict[str, Any]:
    """严格校验 pipeline_overrides：仅允许安全业务节点的 custom_action_param，禁止篡改路由/资产安全项。"""
    if overrides is None:
        return {}
    if not isinstance(overrides, dict):
        raise ValueError("pipeline_overrides 必须为 JSON 对象")
    sanitized: dict[str, Any] = {}
    for node_name, node_cfg in overrides.items():
        if not isinstance(node_name, str) or not node_name.strip():
            raise ValueError("pipeline_overrides 包含非法节点名")
        if node_name in FORBIDDEN_OVERRIDE_NODES or node_name.startswith("Session_Init"):
            raise ValueError(f"安全策略禁止覆写受保护节点：{node_name}")
        if not isinstance(node_cfg, dict):
            raise ValueError(f"节点 {node_name} 的覆写值必须为对象")
        bad_keys = [k for k in node_cfg.keys() if k != "custom_action_param"]
        if bad_keys:
            raise ValueError(f"节点 {node_name} 仅允许覆写 custom_action_param，禁止键：{bad_keys}")
        param = node_cfg.get("custom_action_param")
        if not isinstance(param, dict):
            raise ValueError(f"节点 {node_name}.custom_action_param 必须为对象")
        bad_params = [k for k in param.keys() if k in FORBIDDEN_OVERRIDE_PARAM_KEYS]
        if bad_params:
            raise ValueError(f"节点 {node_name} 禁止覆写敏感参数：{bad_params}")
        sanitized[node_name] = {"custom_action_param": dict(param)}
    return sanitized


def check_atomic_diamond_guard(
    ocr_texts: list[str],
    *,
    allow_diamond_spend: bool,
    target_text: str = "",
    image: Any = None,
) -> tuple[bool, str]:
    """核验原子操作（tap / click_text / dismiss_popups）是否处于扣钻付费弹窗或不可逆出售风险中。"""
    if allow_diamond_spend:
        return False, "请用 guarded_spend 执行双帧核对的扣钻操作"
    merged = "".join(ocr_texts) + (target_text or "")
    compact_upper = merged.replace(" ", "").upper()
    strong_risk = any(
        k in merged
        for k in (
            "充值",
            "立即支付",
            "花费钻石",
            "消耗钻石",
            "是否消耗",
            "是否使用",
            "扫荡需要花费",
            "确认购买",
            "确认出售",
            "出售",
            "首充",
            "特惠礼包",
        )
    )
    icon_offer = (
        "体力购买" in merged
        or "复活机会" in merged
        or (
            ("复活" in merged or bool(re.search(r"试用.{0,3}MAX", compact_upper)))
            and any(re.fullmatch(r"\s*[x×]?\s*\d{2,4}\s*", text) for text in ocr_texts)
        )
        or modal_has_diamond_icon_bgr(image)
    )
    diamond_ctx = "钻石" in merged and any(
        k in merged for k in ("购买", "确认", "确定", "花费", "消费", "消耗", "扫荡", "试用")
    )
    if not ocr_texts or strong_risk or icon_offer or diamond_ctx:
        return (
            False,
            "服务端安全护栏拦截：当前界面检测到扣钻/付费/出售风险语境，"
            "请使用 guarded_spend 或已配置护栏的模块任务。",
        )
    return True, "ok"


@dataclass
class McpJobRecord:
    job_id: str
    tasks: list[str]
    status: str = "queued"  # queued | running | completed | failed | cancelled
    current_task: str = ""
    completed_tasks: list[str] = field(default_factory=list)
    failed_task: str = ""
    started_at: str = ""
    finished_at: str = ""
    elapsed_seconds: float = 0.0
    diamond_budget: int = 5000
    message: str = ""
    report_path: str = ""
    html_report_path: str = ""
    report_summary: dict[str, Any] | None = None
    run_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class LeitingMcpRuntime:
    """线程安全的单实例 MuMu 12 + MaaFramework 运行时管理器（供 MCP Server 独占调度）。"""

    def __init__(
        self,
        *,
        project_root: Path | None = None,
        adb_path: str | None = None,
        adb_address: str | None = None,
        mumu_path: str | None = None,
    ) -> None:
        self.project_root = (project_root or Path(os.environ.get("LEITING_PROJECT_ROOT", str(PROJECT_ROOT)))).resolve()
        self.adb_path = adb_path or os.environ.get(
            "LEITING_ADB_PATH",
            r"H:\Game Files\Netease\MuMu Player 12\nx_main\adb.exe",
        )
        self.adb_address = adb_address or os.environ.get("LEITING_ADB_ADDR", "127.0.0.1:16384")
        self.mumu_path = mumu_path or os.environ.get(
            "LEITING_MUMU_PATH",
            r"H:\Game Files\Netease\MuMu Player 12",
        )

        self._io_lock = threading.RLock()
        self._job_lock = threading.RLock()
        self._control_lock = threading.RLock()
        self._atomic_op: str = ""
        self._atomic_done = threading.Event()
        self._atomic_done.set()
        self._takeover_pending = False
        self._stop_thread: threading.Thread | None = None
        self._stop_posted = threading.Event()
        self._retired_engines: list[tuple[threading.Thread, Any, Any, Any, Any]] = []
        self._observer = ScreenObserver(self.project_root, self.adb_path, self.adb_address)
        self._stop_flag = self.project_root / "runtime" / STOP_FLAG_FILE.name
        self._stop_error = ""
        self._controller: Any = None
        self._screencap_backend: str = "unconnected"
        self._resource: Any = None
        self._tasker: Any = None
        self._agent_client: Any = None
        self._agent_proc: Any = None

        self._active_job: McpJobRecord | None = None
        self._jobs: dict[str, McpJobRecord] = {}
        self._cancel_event = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._yolo_detector: Any = None
        self._yolo_detector_path: str = ""
        self._yolo_lock = threading.Lock()
        self._mcp_session = RuntimeSession()

        # 常驻「进战自动接管」守护模式状态
        self._watcher_lock = threading.RLock()
        self._watcher_enabled: bool = False
        self._watcher_allow_free_revive: bool = True
        self._watcher_allow_40_revive: bool = False
        self._watcher_target_fps: float = 30.0
        self._watcher_poll_interval: float = 0.6
        self._watcher_stop_event = threading.Event()
        self._watcher_battle_stop = threading.Event()
        self._watcher_thread: threading.Thread | None = None
        self._watcher_in_battle: bool = False
        self._watcher_battles_handled: int = 0
        self._watcher_last_battle: dict[str, Any] | None = None
        self._watcher_last_error: str = ""

    def _ensure_connected(self, *, need_agent: bool = False) -> None:
        """懒加载连接 MuMu 12（启用 nemu_ipc 60 FPS）、MaaFramework Resource/Tasker 与 AgentServer。"""
        with self._io_lock:
            if not need_agent and self._controller is not None and self._tasker is not None:
                return

            if self._controller is None:
                from agent.combat.mumu_fast_io import connect_best_adb_controller

                ctrl, backend_label = connect_best_adb_controller(
                    adb_path=self.adb_path,
                    adb_address=self.adb_address,
                    mumu_path=self.mumu_path,
                    project_root=self.project_root,
                    short_side=720,
                )
                self._controller = ctrl
                self._screencap_backend = backend_label

            if self._resource is None:
                from maa.resource import Resource

                res = Resource()
                bundle_path = self.project_root / "assets" / "resource"
                if not res.post_bundle(str(bundle_path)).wait().succeeded:
                    raise RuntimeError(f"加载资源包失败：{bundle_path}")
                self._resource = res

            if self._tasker is None:
                from maa.tasker import Tasker

                tasker = Tasker()
                if not tasker.bind(self._resource, self._controller):
                    raise RuntimeError("Tasker 绑定 Resource/Controller 失败")
                self._tasker = tasker

            if need_agent:
                proc_dead = self._agent_proc is None or self._agent_proc.poll() is not None
                if self._agent_client is None or proc_dead:
                    self._start_agent_server()

    def _start_agent_server(self) -> None:
        from maa.agent_client import AgentClient

        self._stop_agent_server()
        client = AgentClient()
        client.bind(self._resource)
        sock_id = client.identifier
        py_exec = sys.executable
        agent_main = self.project_root / "agent" / "main.py"
        run = self._mcp_session
        env = dict(os.environ)
        env["LEITING_STOP_FLAG"] = str(self._stop_flag)
        if run.ledger:
            env.update(
                LEITING_RUN_ID=run.run_id,
                LEITING_RUN_LEDGER=str(run.ledger.path),
                LEITING_RUN_DIAMOND_BUDGET=str(run.config.diamond_budget),
            )
        if self._active_job and self._active_job.status == "running":
            checkpoint = self.project_root / "runtime" / f"report_{self._active_job.job_id}.partial.json"
            env["LEITING_JOB_CHECKPOINT"] = str(checkpoint)
            env["LEITING_JOB_ID"] = self._active_job.job_id
        log_path = self.project_root / "runtime" / "agent_server.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if log_path.exists() and log_path.stat().st_size > 2 * 1024 * 1024:
                backup = log_path.with_name("agent_server.log.1")
                log_path.replace(backup)
            log_file = open(log_path, "ab")
        except OSError:
            log_file = None
        proc = self._agent_proc = subprocess.Popen(
            [py_exec, str(agent_main), sock_id],
            cwd=str(self.project_root),
            stdout=log_file if log_file is not None else subprocess.DEVNULL,
            stderr=subprocess.STDOUT if log_file is not None else subprocess.DEVNULL,
            env=env,
        )
        if log_file is not None:
            log_file.close()
        if hasattr(client, "set_timeout"):
            try:
                client.set_timeout(15000)
            except Exception:
                pass
        self._agent_client = client
        if not client.connect():
            self._stop_agent_server()
            raise RuntimeError("连接内部 AgentServer 失败，请检查 agent/main.py 日志")
        self._agent_proc = proc

    def _stop_agent_server(self) -> None:
        if self._agent_client is not None:
            try:
                self._agent_client.disconnect()
            except Exception:
                pass
            self._agent_client = None
        if self._agent_proc is not None:
            try:
                self._kill_agent_worker()
            except (OSError, subprocess.SubprocessError):
                logger.exception("关闭 AgentServer 子进程失败")
            self._agent_proc = None

    def shutdown(self) -> None:
        self._watcher_enabled = False
        self._watcher_stop_event.set()
        self._watcher_battle_stop.set()
        self.cancel_job()
        self._stop_agent_server()

    def is_busy(self) -> bool:
        with self._job_lock:
            return self._active_job is not None and self._active_job.status in ("queued", "running")

    def _require_idle_for_atomic(self) -> None:
        self._require_handoff_complete()
        if self._atomic_op:
            raise RuntimeError(f"当前正在执行独占操作（{self._atomic_op}），请稍候或先调用 take_control")
        if self.is_busy():
            active = self._active_job
            assert active is not None
            raise RuntimeError(
                f"当前正在执行异步任务 {active.job_id}（{active.current_task}），"
                "为防止冲突已拒绝并发操作；请等待完成或先调用 cancel_job。"
            )
        if self._watcher_in_battle:
            raise RuntimeError(
                "进战自动接管守护模式正在执行实时战斗，请等待本局结束或调用 cancel_job / set_auto_combat_watcher(enabled=False)。"
            )

    def _require_handoff_complete(self) -> None:
        if self._takeover_pending:
            raise RuntimeError("控制权交接未完成，请重试 take_control")

    @contextmanager
    def _idle_input(self, op_name: str = "atomic") -> Iterator[None]:
        with self._control_lock:
            self._require_idle_for_atomic()
            if not self._io_lock.acquire(timeout=1.0):
                raise RuntimeError("游戏控制器正忙，请先查看画面或请求接管")
            try:
                self._require_idle_for_atomic()
                self._atomic_op = op_name
                self._atomic_done.clear()
            except Exception:
                self._io_lock.release()
                raise
        try:
            self._ensure_connected(need_agent=False)
            yield
        finally:
            with self._job_lock:
                self._atomic_op = ""
                self._atomic_done.set()
            self._io_lock.release()

    def _run_ocr_boxes(
        self,
        roi: list[int] | None = None,
        expected: str | None = None,
        *,
        image: Any = None,
    ) -> list[dict[str, Any]]:
        if self._tasker is None:
            return []
        img = image
        if img is None and self._controller is not None:
            try:
                self._controller.post_screencap().wait()
                img = self._controller.cached_image
            except Exception:
                img = None
        if img is not None and hasattr(self._tasker, "post_recognition"):
            try:
                from maa.pipeline import JOCR

                params = JOCR(expected=[expected] if expected else [], roi=tuple(roi) if roi else (0, 0, 0, 0))
                detail = self._tasker.post_recognition("OCR", params, img).wait().get()
                rec = detail.nodes[0].recognition if detail and detail.nodes else None
                return ocr_boxes(rec, filtered=bool(expected))
            except Exception:
                pass
        node: dict[str, Any] = {"recognition": "OCR", "action": "DoNothing", "timeout": 1500}
        if roi:
            node["roi"] = roi
        if expected:
            node["expected"] = expected
        detail = self._tasker.post_task("McpOcrProbe", {"McpOcrProbe": node}).wait().get()
        if not detail or not detail.nodes:
            return []
        rec = detail.nodes[0].recognition
        return ocr_boxes(rec, filtered=bool(expected))

    def _parse_top_resources(self, ocr_items: list[dict[str, Any]]) -> dict[str, int | None]:
        stamina_boxes: list[tuple[int, str]] = []
        gold_txts: list[str] = []
        dia_txts: list[str] = []
        for it in ocr_items:
            x, y, _w, _h = it["box"]
            if y > 62:
                continue
            txt = it["text"].strip()
            if 55 <= x <= 215:
                # 若 PP-OCR 把「1:10 114/120」合并到同一框，只剥离倒计时部分保留体力；纯倒计时「2:58」则忽略
                if "/" in txt or "／" in txt:
                    cleaned = re.sub(r"\d{1,2}\s*[:：]\s*\d{2}", "", txt).strip()
                    if cleaned:
                        stamina_boxes.append((x, cleaned))
                elif ":" not in txt and "：" not in txt:
                    stamina_boxes.append((x, txt))
            elif 220 <= x <= 405:
                gold_txts.append(txt)
            elif 410 <= x <= 590:
                dia_txts.append(txt)
        stamina_boxes.sort(key=lambda p: p[0])
        # 兼容 PP-OCR 把「65/120」拆成「65/」「/120」或「64」「/120」两段
        merged_st = "".join(t.strip() for _, t in stamina_boxes).replace("//", "/")
        st, cap = parse_stamina_text(merged_st)
        g_nums = extract_integers(" ".join(gold_txts))
        d_nums = extract_integers(" ".join(dia_txts))
        return {
            "stamina": st,
            "stamina_cap": cap,
            "gold": max(g_nums) if g_nums else None,
            "diamonds": max(d_nums) if d_nums else None,
        }

    def get_screen(
        self,
        *,
        with_ocr: bool = True,
        save_path: str | None = None,
        jpeg_quality: int = 75,
        max_height: int = 960,
    ) -> tuple[dict[str, Any], bytes]:
        frame = self._observer.capture()
        items = self._observer.recognize(frame) if with_ocr else []
        return self._encode_screen(frame, items, save_path, jpeg_quality, max_height)

    def _encode_screen(
        self,
        frame: ScreenFrame,
        items: list[dict[str, Any]],
        save_path: str | None = None,
        jpeg_quality: int = 75,
        max_height: int = 960,
    ) -> tuple[dict[str, Any], bytes]:
        image = PilImage.fromarray(frame.bgr[:, :, ::-1])
        saved_to = ""
        if save_path:
            captures_root = (self.project_root / "runtime" / "captures").resolve()
            raw_p = Path(save_path)
            path = (raw_p if raw_p.is_absolute() else (captures_root / raw_p)).resolve()
            if not path.is_relative_to(captures_root):
                raise ValueError("save_path 必须位于 runtime/captures 目录内")
            if path.suffix.lower() not in (".png", ".jpg", ".jpeg"):
                raise ValueError("save_path 仅支持 .png/.jpg/.jpeg 图片后缀")
            path.parent.mkdir(parents=True, exist_ok=True)
            image.save(path)
            saved_to = str(path)
        if image.height > max_height:
            scale = max_height / image.height
            image = image.resize((round(image.width * scale), max_height), PilImage.Resampling.BILINEAR)
        buf = io.BytesIO()
        image.save(buf, format="JPEG", quality=jpeg_quality)
        busy = self.is_busy()
        return {
            "frame_id": frame.frame_id,
            "captured_at": frame.captured_at,
            "resolution": list(CLICK_COORD_SPACE),
            "click_coord_space": list(CLICK_COORD_SPACE),
            "image_size": list(image.size),
            "in_combat_hud": self._in_combat_hud(frame.bgr, items),
            "screencap_backend": self._observer.backend,
            "resources": self._parse_top_resources(items),
            "busy": busy,
            "active_job_id": self._active_job.job_id if busy and self._active_job else None,
            "watcher_enabled": self._watcher_enabled,
            "watcher_in_battle": self._watcher_in_battle,
            "ocr_count": len(items),
            "ocr": items[:120],
            "saved_to": saved_to,
        }, buf.getvalue()

    def _with_action_screen(
        self,
        result: dict[str, Any],
        before: ScreenFrame,
        before_items: list[dict[str, Any]],
        return_screen: bool,
    ) -> dict[str, Any]:
        if not return_screen:
            return result
        import numpy as np

        after = self._observer.capture()
        items = self._observer.recognize(after)
        screen, image = self._encode_screen(after, items)
        before_text = {item["text"] for item in before_items if item["score"] >= 0.65}
        after_text = {item["text"] for item in items if item["score"] >= 0.65}
        pixel_delta = np.abs(after.bgr[::4, ::4].astype(np.int16) - before.bgr[::4, ::4]).mean()
        return {
            **result,
            "change": {
                "before_frame_id": before.frame_id,
                "after_frame_id": after.frame_id,
                "mean_pixel_delta": round(float(pixel_delta), 2),
                "ocr_added": sorted(after_text - before_text)[:18],
                "ocr_removed": sorted(before_text - after_text)[:18],
                "entered_combat_hud": screen["in_combat_hud"] and not self._in_combat_hud(before.bgr, before_items),
            },
            "screen": screen,
            "_image": image,
        }

    @staticmethod
    def _valid_point(point: tuple[int, ...]) -> bool:
        return 0 <= point[0] < CLICK_COORD_SPACE[0] and 0 <= point[1] < CLICK_COORD_SPACE[1]

    def _perform_input(
        self,
        points: tuple[tuple[int, int], ...],
        *,
        wait_ms: int,
        duration_ms: int = 0,
        pattern: str | None = None,
        roi: list[int] | None = None,
        expect_text: str | None = None,
        allow_diamond_spend: bool = False,
        return_screen: bool = False,
    ) -> dict[str, Any]:
        with self._idle_input("perform_input"):
            frame = self._observer.capture()
            items = self._observer.recognize(frame)
            guard_texts = [item["text"] for item in items if item["score"] >= 0.30]
            texts = [item["text"] for item in items if item["score"] >= 0.65]
            result: dict[str, Any] = {}
            ok, reason = check_atomic_diamond_guard(
                guard_texts,
                allow_diamond_spend=allow_diamond_spend,
                target_text=pattern or "",
                image=frame.bgr,
            )
            merged_texts = "".join(guard_texts)
            if not ok and not allow_diamond_spend and "复活机会" in merged_texts:
                has_valid_revive_hdr = bool(re.search(r"本局还有[1-9]次复活机会", merged_texts.replace(" ", "")))
                right_zone_has_cost = any(
                    415 <= item["center"][0] <= 650
                    and 605 <= item["center"][1] <= 700
                    and re.search(r"\d|购买|钻石|元", item["text"])
                    for item in items
                )
                if points == ((614, 558),):
                    ok = any(
                        item["text"] in ("X", "×") and 590 <= item["center"][0] <= 640
                        and 535 <= item["center"][1] <= 580 for item in items
                    )
                elif (
                    len(points) == 1
                    and has_valid_revive_hdr
                    and not right_zone_has_cost
                    and 441 <= points[0][0] <= 625
                    and 620 <= points[0][1] <= 690
                ):
                    # VIP 首次复活弹窗右侧为免广告免费「复活」按钮（支持 4 次及逐星长阶 2/1 次模式，右侧严禁有数字/钻石字样）
                    ok = any(
                        441 <= item["center"][0] <= 625
                        and 620 <= item["center"][1] <= 690
                        and item["score"] >= 0.62
                        and re.search(r"复活$|免广告|观看广告|^免费$", item["text"].replace(" ", ""))
                        and not re.search(r"\d|购买|钻石|元", item["text"])
                        for item in items
                    )
                elif (
                    pattern is not None
                    and roi is not None
                    and len(roi) == 4
                    and roi[2] > 0
                    and roi[3] > 0
                    and roi[0] >= 440
                    and (roi[0] + roi[2]) <= 640
                    and 615 <= roi[1] <= 665
                    and (roi[1] + roi[3]) <= 700
                    and has_valid_revive_hdr
                    and not right_zone_has_cost
                ):
                    free_hits = self._observer.recognize(frame, roi=roi, expected=pattern)
                    if (
                        free_hits
                        and 441 <= free_hits[0]["center"][0] <= 625
                        and 620 <= free_hits[0]["center"][1] <= 690
                        and free_hits[0]["score"] >= 0.62
                        and re.search(r"复活$|免广告|观看广告|^免费$", free_hits[0]["text"].replace(" ", ""))
                        and not re.search(r"\d|购买|钻石|元", free_hits[0]["text"])
                    ):
                        ok = True
            if (
                not ok
                and not allow_diamond_spend
                and "超限挑战" in merged_texts
                and "试用" in merged_texts
                and not any(k in merged_texts for k in ("是否消耗", "是否使用", "确认购买", "花费钻石", "消耗钻石", "充值", "立即支付"))
            ):
                # 仅放行「超限挑战」弹窗上远离底部 200 钻试用栏 (y>=890) 的右上关闭 X 与中间免费「挑战」键
                if len(points) == 1:
                    px, py = points[0]
                    if 625 <= px <= 680 and 375 <= py <= 430:
                        ok = any(
                            item["text"] in ("X", "×")
                            and 620 <= item["center"][0] <= 685
                            and 370 <= item["center"][1] <= 435
                            for item in items
                        )
                    elif 310 <= px <= 410 and 765 <= py <= 825:
                        ok = any(
                            item["text"].replace(" ", "") == "挑战"
                            and 300 <= item["center"][0] <= 420
                            and 750 <= item["center"][1] <= 840
                            for item in items
                        )
                elif (
                    pattern is not None
                    and roi is not None
                    and len(roi) == 4
                    and roi[2] > 0
                    and roi[3] > 0
                    and (roi[1] + roi[3]) <= 860
                ):
                    safe_hits = self._observer.recognize(frame, roi=roi, expected=pattern)
                    if safe_hits and safe_hits[0]["text"].replace(" ", "") == "挑战" and 740 <= safe_hits[0]["center"][1] <= 845:
                        ok = True
            if not ok and not allow_diamond_spend and pattern is not None:
                # 任何付费/扣钻弹窗上，始终允许 AI 点击纯「取消 / 关闭 / 放弃 / 稍后参与 / 认输了」安全退出弹窗
                cancel_hits = self._observer.recognize(frame, roi=roi, expected=pattern)
                if cancel_hits:
                    cand_txt = cancel_hits[0]["text"].strip()
                    if SAFE_CANCEL_TEXT_RE.fullmatch(cand_txt) and not re.search(
                        r"\d|钻石|购买|花费|消费|支付|元", cand_txt
                    ):
                        ok = True
            expect_re = None
            expect_err = ""
            if expect_text:
                try:
                    expect_re = re.compile(expect_text)
                except re.error as exc:
                    expect_err = f"无效的 expect_text 正则：{exc}"
            if not ok:
                result = {"ok": False, "blocked": True, "reason": reason}
            elif expect_err:
                result = {"ok": False, "blocked": True, "reason": expect_err}
            elif expect_re is not None and not any(expect_re.search(text) for text in texts):
                result = {"ok": False, "blocked": True, "reason": "当前画面未匹配 expect_text"}
            elif pattern is not None:
                hits = self._observer.recognize(frame, roi=roi, expected=pattern)
                if hits and self._valid_point(tuple(hits[0]["center"])):
                    hit = hits[0]
                    clicked = self._controller.post_click(*hit["center"]).wait().succeeded
                    result = {"ok": bool(clicked), "matched": True, "hit": hit}
                else:
                    result = {"ok": False, "matched": False, "pattern": pattern, "roi": roi}
            elif not all(self._valid_point(point) for point in points):
                result = {"ok": False, "blocked": True, "reason": "点击坐标超出 720×1280"}
            elif len(points) == 2:
                job = self._controller.post_swipe(*points[0], *points[1], duration_ms)
                result = {"ok": bool(job.wait().succeeded), "swiped": [list(p) for p in points], "duration_ms": duration_ms}
            else:
                job = self._controller.post_click(*points[0])
                result = {"ok": bool(job.wait().succeeded), "clicked": list(points[0])}

            if result["ok"] and wait_ms > 0:
                time.sleep(min(wait_ms, 5000) / 1000)
            return self._with_action_screen(result, frame, items, return_screen)

    def tap(
        self, x: int, y: int, *, wait_ms: int = 800,
        allow_diamond_spend: bool = False, expect_text: str | None = None, return_screen: bool = False,
    ) -> dict[str, Any]:
        return self._perform_input(
            ((x, y),), wait_ms=wait_ms, allow_diamond_spend=allow_diamond_spend,
            expect_text=expect_text, return_screen=return_screen,
        )

    def swipe(
        self, x1: int, y1: int, x2: int, y2: int, *, duration_ms: int = 400, wait_ms: int = 800,
        expect_text: str | None = None, return_screen: bool = False,
    ) -> dict[str, Any]:
        return self._perform_input(
            ((x1, y1), (x2, y2)), duration_ms=duration_ms, wait_ms=wait_ms,
            expect_text=expect_text, return_screen=return_screen,
        )

    def click_text(
        self, pattern: str, *, roi: list[int] | None = None, wait_ms: int = 1000,
        allow_diamond_spend: bool = False, expect_text: str | None = None, return_screen: bool = False,
    ) -> dict[str, Any]:
        return self._perform_input(
            (), pattern=pattern, roi=roi, wait_ms=wait_ms, allow_diamond_spend=allow_diamond_spend,
            expect_text=expect_text, return_screen=return_screen,
        )

    def dismiss_popups(
        self,
        *,
        max_clicks: int = 4,
        cancel_paid_prompts: bool = False,
        return_screen: bool = False,
    ) -> dict[str, Any]:
        """受防误扣钻护栏保护，自动清理「我知道了 / 稍后参与 / 恭喜获得 / 继续战斗」等常见弹窗；可选取消意外付费弹窗。"""
        clicked: list[dict[str, Any]] = []
        stopped_by_guard = False
        guard_reason = ""
        safe_patterns = (
            r"我知道了|知道了|稍后参与|^继\s*续\s*战\s*斗$|点击继续|点击屏幕继续",
            r"领取奖励|全部领取|一键领取",
            r"^领\s*取$|^继\s*续$",
            r"^确\s*定$|^确\s*认$",
        )
        with self._idle_input("dismiss_popups"):
            before_frame = self._observer.capture() if return_screen else None
            before_items = self._observer.recognize(before_frame) if (return_screen and before_frame is not None) else []
            for _ in range(max(1, min(10, int(max_clicks)))):
                if self._cancel_event.is_set() or self._stop_flag.exists():
                    break
                items = self._run_ocr_boxes()
                cur_img = getattr(self._controller, "cached_image", None)
                texts = [it["text"] for it in items]
                ok, reason = check_atomic_diamond_guard(texts, allow_diamond_spend=False, image=cur_img)
                if not ok:
                    if cancel_paid_prompts:
                        cancel_it = next(
                            (
                                it
                                for it in items
                                if SAFE_CANCEL_TEXT_RE.fullmatch(it["text"].strip())
                                and not re.search(r"\d|钻石|购买|花费|消费|支付|元", it["text"])
                            ),
                            None,
                        )
                        if cancel_it is not None:
                            cx, cy = cancel_it["center"]
                            self._controller.post_click(cx, cy).wait()
                            clicked.append({"text": cancel_it["text"], "pos": [cx, cy], "cancelled_paid": True})
                            time.sleep(0.75)
                            continue
                    stopped_by_guard = True
                    guard_reason = reason
                    break

                confirm_safe = is_modal_safe_to_confirm(texts, image=cur_img, all_boxes=items)
                chosen: dict[str, Any] | None = None
                for pat_idx, pat in enumerate(safe_patterns):
                    if pat_idx == 3 and not confirm_safe:
                        continue
                    regex = re.compile(pat)
                    for it in items:
                        txt = it["text"].strip()
                        if not regex.search(txt):
                            continue
                        if re.search(r"\d", txt) or any(k in txt for k in DIAMOND_RISK_KEYWORDS):
                            continue
                        # 通用短词仅点弹窗/底部区域 (y >= 620)，且「领取」限居中弹窗位置避免误点面板右侧按钮
                        if pat_idx in (2, 3):
                            if it["box"][1] < 620:
                                continue
                            if txt.replace(" ", "") == "领取" and not (180 <= it["box"][0] <= 440):
                                continue
                        chosen = it
                        break
                    if chosen is not None:
                        break

                if chosen is not None:
                    cx, cy = chosen["center"]
                    self._controller.post_click(cx, cy).wait()
                    clicked.append({"text": chosen["text"], "pos": [cx, cy]})
                    time.sleep(0.75)
                    continue

                merged = "".join(texts)
                if any(k in merged for k in ("恭喜获得", "获得奖励", "扫荡完成", "CONGRATULATIONS")):
                    self._controller.post_click(360, 1185).wait()
                    clicked.append({"text": "<overlay_blank>", "pos": [360, 1185]})
                    time.sleep(0.75)
                    continue
                break

            res = {
                "ok": True,
                "clicks": len(clicked),
                "clicked": clicked,
                "stopped_by_guard": stopped_by_guard,
                "reason": guard_reason,
            }
            if not return_screen or before_frame is None:
                return res
            return self._with_action_screen(res, before_frame, before_items, True)

    def ensure_home(self) -> dict[str, Any]:
        with self._idle_input("ensure_home"):
            # 返回首页前先扫描当前画面：若存在扣钻/出售确认弹窗，优先取消或中止，禁止盲跑 Router_EnsureHome
            try:
                frame = self._observer.capture()
                items = self._observer.recognize(frame)
                texts = [it["text"] for it in items if it["score"] >= 0.30]
                ok, reason = check_atomic_diamond_guard(texts, allow_diamond_spend=False, image=frame.bgr)
                if not ok and texts:
                    cancel_it = next(
                        (
                            it
                            for it in items
                            if SAFE_CANCEL_TEXT_RE.fullmatch(it["text"].strip())
                            and not re.search(r"\d|钻石|购买|花费|消费|支付|元", it["text"])
                        ),
                        None,
                    )
                    if cancel_it is not None:
                        self._controller.post_click(*cancel_it["center"]).wait()
                        time.sleep(0.6)
                    else:
                        return {"ok": False, "blocked": True, "entry": "Router_EnsureHome", "reason": reason}
            except Exception:
                pass
            if self._cancel_event.is_set() or self._stop_flag.exists():
                return {"ok": False, "entry": "Router_EnsureHome", "reason": "操作已取消"}
            self._ensure_connected(need_agent=True)
            job = self._tasker.post_task("Router_EnsureHome").wait()
            return {"ok": bool(job.succeeded), "entry": "Router_EnsureHome"}

    def _open_run(self, run_id: str | None, diamond_budget: int | None, vip_no_ads: bool) -> RuntimeSession:
        if diamond_budget is not None:
            raw_budget = int(diamond_budget)
            if raw_budget < 0 or raw_budget > MAX_DIAMOND_BUDGET:
                raise ValueError(f"diamond_budget 必须在 0..{MAX_DIAMOND_BUDGET} 之间")
            diamond_budget = raw_budget
        if run_id is not None:
            if not re.fullmatch(r"(?:run_\d{8}_\d{6}_[0-9a-f]{8}|daily_stamina_\d{8})", run_id):
                raise ValueError("无效的 run_id")
        else:
            run_id = f"run_{datetime.now():%Y%m%d_%H%M%S}_{uuid.uuid4().hex[:8]}"
        path = self.project_root / "runtime" / "mcp_runs" / run_id / "ledger.sqlite3"
        if diamond_budget is None and not path.is_file():
            raise ValueError("找不到本轮钻石账本")
        session = self._mcp_session
        if session.run_id != run_id or not session.ledger:
            session = RuntimeSession(run_id=run_id, ledger_path=path, diamond_budget=diamond_budget or 0)
        if diamond_budget is not None and session.config.diamond_budget != diamond_budget:
            raise ValueError("同一 run_id 的钻石预算已固定")
        session.update_config(vip_no_ads=vip_no_ads)
        self._mcp_session = session
        return session

    def _clear_stop(self) -> None:
        self._stop_flag.unlink(missing_ok=True)
        self._cancel_event.clear()

    def _prune_job_history_locked(self) -> None:
        if len(self._jobs) <= MAX_JOB_HISTORY:
            return
        active_id = self._active_job.job_id if self._active_job else None
        for jid in list(self._jobs.keys()):
            if len(self._jobs) <= MAX_JOB_HISTORY:
                break
            if jid != active_id:
                self._jobs.pop(jid, None)

    def get_spend_ledger(self, run_id: str | None = None) -> dict[str, Any]:
        with self._control_lock:
            target_id = run_id or (self._mcp_session.run_id if self._mcp_session.ledger else None)
            if not target_id:
                return {"found": False, "message": "当前尚无活动账本，请指定 run_id"}
            session = self._open_run(target_id, None, self._mcp_session.config.vip_no_ads)
            pending = [asdict(r) for r in session.ledger.pending_records()] if session.ledger else []
            return {
                "found": True,
                "run_id": session.run_id,
                "diamond_budget": session.config.diamond_budget,
                "diamonds_spent": session.diamonds_spent,
                "diamonds_reserved": session.diamonds_reserved,
                "diamonds_remaining_budget": session.diamonds_remaining_budget,
                "paid_revives_used": session.paid_revives_used,
                "has_pending_spend": session.has_pending_spend,
                "pending_records": pending,
            }

    def reconcile_pending_spend(
        self, run_id: str, reservation_id: str, actual_amount: int, reason: str
    ) -> dict[str, Any]:
        clean_reason = (reason or "").strip()
        clean_res_id = str(reservation_id or "").strip()
        if not clean_res_id:
            raise ValueError("必须提供 reservation_id")
        if not clean_reason:
            raise ValueError("必须提供核销原因 reason")
        if int(actual_amount) < 0 or int(actual_amount) > MAX_DIAMOND_BUDGET:
            raise ValueError(f"actual_amount 必须在 0..{MAX_DIAMOND_BUDGET} 之间")
        with self._control_lock:
            self._require_idle_for_atomic()
            session = self._open_run(run_id, None, self._mcp_session.config.vip_no_ads)
            res = session.reconcile_pending_by_id(clean_res_id, int(actual_amount), reason=clean_reason)
            if res is None:
                return {"ok": False, "run_id": session.run_id, "reason": f"未找到 pending 记录 id={clean_res_id}"}
            applied_amount, status = res
            return {
                "ok": True,
                "run_id": session.run_id,
                "reservation_id": clean_res_id,
                "applied_amount": applied_amount,
                "status": status,
                "reason": clean_reason,
                "diamonds_spent": session.diamonds_spent,
                "diamonds_reserved": session.diamonds_reserved,
                "diamonds_remaining_budget": session.diamonds_remaining_budget,
                "has_pending_spend": session.has_pending_spend,
            }

    def start_tasks(
        self,
        task_names: list[str],
        *,
        diamond_budget: int | None = None,
        vip_no_ads: bool = True,
        pipeline_overrides: dict[str, Any] | None = None,
        append_report: bool = True,
        run_id: str | None = None,
    ) -> McpJobRecord:
        if not task_names:
            raise ValueError("task_names 不能为空")
        unknown = [t for t in task_names if t not in TASK_ENTRY_MAP]
        if unknown:
            raise ValueError(f"未知任务名：{unknown}，可选：{list(TASK_ENTRY_MAP.keys())}")
        safe_overrides = _validate_pipeline_overrides(pipeline_overrides)

        with self._control_lock, self._job_lock:
            self._require_handoff_complete()
            if self._atomic_op:
                raise RuntimeError(f"当前正在执行独占操作（{self._atomic_op}），请稍候或先调用 take_control")
            if self.is_busy():
                assert self._active_job is not None
                raise RuntimeError(
                    f"已有任务 {self._active_job.job_id} 正在运行（{self._active_job.current_task}），"
                    "请先等待结束或调用 cancel_job。"
                )
            if self._watcher_in_battle:
                raise RuntimeError("战斗守护仍在运行，请先调用 take_control")

            if run_id is None and diamond_budget is None:
                diamond_budget = 5000
            session = self._open_run(run_id, diamond_budget, vip_no_ads)
            self._clear_stop()
            plan = list(task_names)
            if append_report and "session_report" not in plan and "yolo_auto_combat" not in plan:
                plan.append("session_report")

            job_id = f"job_{datetime.now().strftime('%H%M%S')}_{uuid.uuid4().hex[:6]}"
            rec = McpJobRecord(
                job_id=job_id,
                tasks=plan,
                status="queued",
                started_at=datetime.now().isoformat(timespec="seconds"),
                diamond_budget=session.config.diamond_budget,
                run_id=session.run_id,
            )
            self._active_job = rec
            self._jobs[job_id] = rec
            self._prune_job_history_locked()

            t = threading.Thread(
                target=self._run_job_worker,
                args=(rec, vip_no_ads, safe_overrides),
                name=f"mcp-{job_id}",
                daemon=True,
            )
            self._worker_thread = t
            t.start()
            return rec

    def _run_job_worker(
        self,
        rec: McpJobRecord,
        vip_no_ads: bool,
        user_overrides: dict[str, Any],
    ) -> None:
        t0 = time.monotonic()
        rec.status = "running"
        try:
            # The AgentServer reloads task state, while the per-run ledger survives handoffs.
            self._ensure_connected(need_agent=False)
            with self._io_lock:
                if self._cancel_event.is_set():
                    rec.status = "cancelled"
                    return
                self._start_agent_server()

            base_override: dict[str, Any] = {
                "Session_InitConfig": {
                    "custom_action_param": {
                        "diamond_budget": rec.diamond_budget,
                        "vip_no_ads": bool(vip_no_ads),
                    }
                }
            }
            for k, v in user_overrides.items():
                base_override[k] = v
            report_dir = self.project_root / "runtime"
            rep_json = report_dir / f"report_{rec.job_id}.json"
            rep_html = rep_json.with_suffix(".html")
            base_override["Task_SessionReport"] = {"custom_action_param": {
                "event": "flush_summary",
                "report_path": str(rep_json),
                "html_path": str(rep_html),
            }}

            for task_key in rec.tasks:
                if self._cancel_event.is_set():
                    rec.status = "cancelled"
                    rec.message = f"任务已在 {task_key} 前取消"
                    break

                entry, label = TASK_ENTRY_MAP[task_key]
                rec.current_task = f"{task_key} ({label})"
                rec.elapsed_seconds = round(time.monotonic() - t0, 1)

                with self._io_lock:
                    with self._job_lock:
                        if self._cancel_event.is_set():
                            rec.status = "cancelled"
                            break
                        job = self._tasker.post_task(entry, base_override)
                    job.wait()
                    succeeded = bool(job.succeeded)

                if self._cancel_event.is_set():
                    rec.status = "cancelled"
                    rec.message = f"任务已在 {task_key} 中途取消"
                    break

                if succeeded:
                    rec.completed_tasks.append(task_key)
                else:
                    rec.failed_task = task_key
                    rec.message = f"任务 {task_key} ({entry}) 返回未成功"
                    # 继续生成最终战报，不丢审计信息
                    if task_key != "session_report" and "session_report" in rec.tasks:
                        continue
                    rec.status = "failed"
                    break

            final_status = rec.status
            if final_status == "running":
                final_status = "failed" if rec.failed_task else "completed"
            if final_status != "cancelled" and "session_report" in rec.completed_tasks and rep_json.is_file():
                try:
                    summary = json.loads(rep_json.read_text(encoding="utf-8"))
                    if isinstance(summary, dict) and summary.get("run_id") == rec.run_id:
                        rec.report_path = str(rep_json)
                        rec.report_summary = summary
                        rep_json.with_suffix(".partial.json").unlink(missing_ok=True)
                        self._publish_report(rep_json, report_dir / "last_report.json")
                        if rep_html.is_file():
                            rec.html_report_path = str(rep_html)
                            self._publish_report(rep_html, report_dir / "last_report.html")
                except (OSError, json.JSONDecodeError) as exc:
                    logger.warning("解析或发布战报失败：%s", exc)
            with self._job_lock:
                if not rec.message:
                    rec.message = f"已完成 {len(rec.completed_tasks)}/{len(rec.tasks)} 个任务"
                rec.current_task = ""
                rec.finished_at = datetime.now().isoformat(timespec="seconds")
                rec.elapsed_seconds = round(time.monotonic() - t0, 1)
                rec.status = final_status
        except Exception as exc:
            logger.exception("MCP 异步任务执行异常")
            with self._job_lock:
                rec.status = "cancelled" if self._cancel_event.is_set() else "failed"
                rec.message = "任务已停止" if rec.status == "cancelled" else f"运行异常：{exc}"
                rec.current_task = ""
                rec.finished_at = datetime.now().isoformat(timespec="seconds")
                rec.elapsed_seconds = round(time.monotonic() - t0, 1)
        finally:
            with self._job_lock:
                rec.current_task = ""
                if not rec.finished_at:
                    rec.finished_at = datetime.now().isoformat(timespec="seconds")
                rec.elapsed_seconds = round(time.monotonic() - t0, 1)

    @staticmethod
    def _publish_report(source: Path, target: Path) -> None:
        temp = target.with_name(f"{target.name}.tmp.{os.getpid()}.{threading.get_ident()}")
        shutil.copyfile(source, temp)
        temp.replace(target)

    def get_job_status(self, job_id: str | None = None) -> dict[str, Any]:
        with self._job_lock:
            target = self._jobs.get(job_id) if job_id else self._active_job
            if target is None:
                return {"found": False, "busy": False, "message": "尚无运行记录"}
            out = target.to_dict()
            out["found"] = True
            out["busy"] = self.is_busy()
            out["takeover_pending"] = self._takeover_pending
            return out

    def _request_tasker_stop(self) -> None:
        tasker = self._tasker
        if tasker is None or not (tasker.running or tasker.stopping):
            return
        if self._stop_thread and self._stop_thread.is_alive():
            return

        def stop() -> None:
            try:
                job = tasker.post_stop()
                self._stop_posted.set()
                if not job.wait().succeeded:
                    self._stop_error = "MaaFramework 未确认停止"
            except Exception as exc:
                self._stop_error = str(exc)

        self._stop_error = ""
        self._stop_posted.clear()
        self._stop_thread = threading.Thread(target=stop, daemon=True, name="leiting-stop")
        self._stop_thread.start()

    def _kill_agent_worker(self) -> bool:
        proc = self._agent_proc
        if proc is None or proc.poll() is not None:
            return False
        if os.name == "nt":
            # The Windows venv launcher can have a second Python process.
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True,
                timeout=3, creationflags=subprocess.CREATE_NO_WINDOW, check=False,
            )
        else:
            proc.terminate()
        try:
            proc.wait(timeout=0.6)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=1)
        return True

    @staticmethod
    def _join_threads(seconds: float, *threads: threading.Thread | None) -> bool:
        deadline = time.monotonic() + seconds
        for thread in threads:
            if thread and thread.is_alive():
                thread.join(timeout=max(0.0, deadline - time.monotonic()))
        return not any(thread and thread.is_alive() for thread in threads)

    def _wait_for_stop(self, seconds: float) -> bool:
        deadline = time.monotonic() + max(0.0, float(seconds))
        atomic_ok = self._atomic_done.wait(timeout=max(0.0, deadline - time.monotonic()))
        rem = max(0.0, deadline - time.monotonic())
        return (
            atomic_ok
            and self._join_threads(rem, self._worker_thread, self._watcher_thread, self._stop_thread)
            and not (self._tasker and (self._tasker.running or self._tasker.stopping))
        )

    def _retire_stopped_engine(self) -> bool:
        """Discard a Maa engine whose stop acknowledgement hung after the worker exited."""
        if not self._join_threads(0, self._worker_thread, self._watcher_thread):
            return False
        if not self._stop_posted.is_set() or self._agent_proc is None or self._agent_proc.poll() is None:
            return False
        self._retired_engines = [engine for engine in self._retired_engines if engine[0].is_alive()]
        if self._stop_thread and self._stop_thread.is_alive():
            # Keep the native handles valid for the existing wait call. New
            # operations receive a new Tasker and a new controller queue.
            self._retired_engines.append((
                self._stop_thread, self._tasker, self._controller, self._resource, self._agent_client,
            ))
        self._stop_thread = None
        self._tasker = self._controller = self._resource = self._agent_client = self._agent_proc = None
        self._screencap_backend = "unconnected"
        return True

    def take_control(self, job_id: str | None = None, *, return_screen: bool = True) -> dict[str, Any]:
        """Stop old inputs, release contacts, then observe the actual handoff frame."""
        if not self._control_lock.acquire(timeout=1.0):
            return {"ok": False, "can_control": False, "reason": "另一个控制操作仍在收尾"}
        try:
            with self._job_lock:
                active = self._active_job
                if job_id is not None and (active is None or active.job_id != job_id):
                    return {"ok": False, "can_control": False, "reason": "目标任务已不是当前任务"}
                self._takeover_pending = True
                self._cancel_event.set()
                self._watcher_enabled = False
                self._watcher_stop_event.set()
                self._watcher_battle_stop.set()

            self._stop_flag.parent.mkdir(parents=True, exist_ok=True)
            self._stop_flag.write_text("stop", encoding="utf-8")
            # Let the Director leave its in-flight reverse call before Maa
            # stops the controller it is currently waiting on.
            self._join_threads(0.65, self._worker_thread, self._watcher_thread)
            self._request_tasker_stop()
            forced = False
            retired = False
            stopped = self._wait_for_stop(HANDOFF_TIMEOUT_SECONDS)
            if not stopped:
                forced = self._kill_agent_worker()
                self._request_tasker_stop()
                stopped = self._wait_for_stop(HANDOFF_TIMEOUT_SECONDS)
                if not stopped:
                    stopped = retired = self._retire_stopped_engine()

            result = {
                "ok": False,
                "can_control": False,
                "job_id": active.job_id if active else None,
                "run_id": self._mcp_session.run_id if self._mcp_session.ledger else None,
                "forced_agent_stop": forced,
                "retired_engine": retired,
            }
            if not stopped:
                result["reason"] = self._stop_error or "旧任务或触控队列仍在停止中，可继续看屏并重试接管"
                return result

            from agent.combat.mumu_fast_io import release_game_touches

            if retired:
                self._ensure_connected(need_agent=False)
            if self._controller is not None:
                release_game_touches(self._controller, mumu_path=self.mumu_path)
            if return_screen:
                screen, image = self.get_screen()
                result.update(screen=screen, _image=image)
            self._stop_flag.unlink(missing_ok=True)
            self._takeover_pending = False
            result.update(ok=True, can_control=True, contacts_released=True)
            return result
        except Exception as exc:
            logger.exception("MCP 控制权交接失败")
            return {"ok": False, "can_control": False, "reason": str(exc)}
        finally:
            self._control_lock.release()

    def cancel_job(self) -> dict[str, Any]:
        return self.take_control(return_screen=False)

    def get_last_report(self, job_id: str | None = None) -> dict[str, Any]:
        with self._job_lock:
            record = self._jobs.get(job_id) if job_id else self._active_job
            if record and record.report_summary is not None:
                return {
                    "found": True, "job_id": record.job_id,
                    "json_path": record.report_path, "html_path": record.html_report_path,
                    "report": record.report_summary,
                }
            requested = job_id or (record.job_id if record else "")
            if re.fullmatch(r"job_\d{6}_[0-9a-f]{6}", requested):
                base = self.project_root / "runtime" / f"report_{requested}"
                for path in (base.with_suffix(".json"), base.with_suffix(".partial.json")):
                    if not path.is_file():
                        continue
                    try:
                        data = json.loads(path.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        continue
                    partial = path.name.endswith(".partial.json")
                    if partial and (record is None or record.status in ("cancelled", "failed", "completed")):
                        for task in data["tasks"]:
                            if task["status"] == "running":
                                task.update(status="incomplete", message=task["message"] or "模块中断，尚未确认结果")
                    html = base.with_suffix(".html")
                    return {"found": True, "partial": partial, "job_id": requested,
                            "json_path": str(path), "html_path": str(html) if html.exists() else "",
                            "report": data}
            if job_id or record:
                return {"found": False, "job_id": job_id or record.job_id, "message": "该任务无本轮战报"}
        rep_json = self.project_root / "runtime" / "last_report.json"
        rep_html = self.project_root / "runtime" / "last_report.html"
        if not rep_json.is_file():
            return {"found": False, "message": "尚未生成过战报"}
        try:
            data = json.loads(rep_json.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return {"found": False, "message": f"最近战报文件损坏或不可读：{exc}"}
        return {
            "found": True,
            "json_path": str(rep_json),
            "html_path": str(rep_html) if rep_html.is_file() else "",
            "report": data,
        }

    def get_combat_telemetry(self) -> dict[str, Any]:
        if not TELEMETRY_FILE.exists():
            return {"found": False, "active": False, "message": "尚未运行过 YOLO 实时避弹战斗"}
        try:
            data = json.loads(TELEMETRY_FILE.read_text(encoding="utf-8"))
            data["found"] = True
            return data
        except Exception as exc:
            return {"found": False, "active": False, "message": f"读取遥测失败：{exc}"}

    def _resolve_model_path(self, model_path: str | None) -> str:
        from agent.combat.yolo_detector import DEFAULT_MODEL_PATH

        if not model_path:
            return str(DEFAULT_MODEL_PATH)
        models_root = (self.project_root / "models").resolve()
        raw_p = Path(model_path)
        resolved = (raw_p if raw_p.is_absolute() else (models_root / raw_p)).resolve()
        if not resolved.is_relative_to(models_root):
            raise ValueError("model_path 必须位于项目 models/ 目录内")
        if resolved.suffix.lower() not in (".pt", ".onnx"):
            raise ValueError("model_path 仅支持 .pt 或 .onnx 模型文件")
        if not resolved.is_file():
            raise ValueError(f"模型文件不存在：{resolved.name}")
        return str(resolved)

    def _get_warm_yolo_detector(self, model_path: str | None = None) -> Any:
        from agent.combat.yolo_detector import get_shared_yolo_detector

        target = self._resolve_model_path(model_path)
        with self._yolo_lock:
            det = get_shared_yolo_detector(model_path=target, allow_fallback=True)
            self._yolo_detector = det
            self._yolo_detector_path = target
            return det

    def prewarm_yolo_async(self) -> None:
        """后台异步预热 RTX 5060 Ti YOLO11n 模型，保证首次 start_yolo_combat 也能 <50ms 秒启。"""
        from agent.combat.yolo_detector import DEFAULT_MODEL_PATH

        if not DEFAULT_MODEL_PATH.exists():
            return

        def _bg() -> None:
            try:
                self._get_warm_yolo_detector(str(DEFAULT_MODEL_PATH))
                logger.info("后台 YOLO11n GPU 模型预热完成")
            except Exception as exc:
                logger.warning("后台 YOLO 预热异常：%s", exc)

        threading.Thread(target=_bg, name="mcp-yolo-prewarm", daemon=True).start()

    @staticmethod
    def _is_pvp_combat_hud(items: list[dict[str, Any]]) -> bool:
        if not items:
            return False
        merged = "".join(it["text"] for it in items).replace(" ", "")
        if any(
            k in merged
            for k in (
                "自由匹配", "战神之力", "锁定战力", "本期最高", "首页", "闯关模式",
                "复活机会", "免费复活", "认输了", "已被击毁", "本次得分", "战斗结算",
                "竞赛结果", "作恶成功", "选择复仇方程", "给对手使坏", "剩余可选次数",
                "匹配中", "SEARCHING",
            )
        ):
            return False
        top_merged = "".join(it["text"] for it in items if it["box"][1] < 145).replace(" ", "")
        return bool(re.search(r"VS|PVP|Lv[0-9O]|LV\.?[0-9]", top_merged))

    @classmethod
    def _in_combat_hud(cls, bgr: Any, items: list[dict[str, Any]]) -> bool:
        if any(re.search(r"复活机会|本次得分|战斗结算", item["text"]) for item in items):
            return False
        score = any(item["box"][1] < 65 and "得分" in item["text"] and item["score"] >= .7 for item in items)
        return cls._hp_metrics(bgr)[0] or (score and battle_badge_visible_bgr(bgr)) or cls._is_pvp_combat_hud(items)

    @staticmethod
    def _hp_metrics(bgr: Any) -> tuple[bool, float, bool]:
        return read_combat_hud_metrics_bgr(bgr)

    @staticmethod
    def _write_telemetry(t_obj: Any) -> None:
        try:
            TELEMETRY_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = TELEMETRY_FILE.with_name(f"{TELEMETRY_FILE.name}.tmp.{os.getpid()}.{threading.get_ident()}")
            tmp.write_text(json.dumps(t_obj.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(TELEMETRY_FILE)
        except Exception:
            pass

    def _charge(
        self, kind: str, expected_price: int, *, action_kind: str | None = None,
        stopped: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        if kind == "revive":
            result = handle_revive(
                self._mcp_session, self._capture_revive(), self._capture_revive,
                lambda point: bool(self._controller.post_click(*point).wait().succeeded),
                action_kind=action_kind or "revive", stopped=stopped or (lambda: False),
                allow_paid=True, expected_price=expected_price, auto_decline=False,
            )
            return {
                "ok": result.kind == "paid_revive", "price": result.price,
                "pending": result.kind == "pending", "reason": result.reason,
                "run_id": self._mcp_session.run_id,
                "paid_revives_used": self._mcp_session.paid_revives_used,
                "remaining_budget": self._mcp_session.diamonds_remaining_budget,
            }
        spec = MCP_PURCHASES.get(kind)
        if spec is None or expected_price not in spec[0]:
            return {"ok": False, "reason": "此场景或价格没有经过校准"}
        _, keywords, context_roi, price_roi, target = spec
        frames: list[OfferFrame] = []
        for index in range(2):
            if index:
                time.sleep(0.30)
            frame = self._observer.capture()
            context = self._observer.recognize(frame, roi=context_roi)
            price = self._observer.recognize(frame, roi=price_roi)
            keyword_scores = [max((item["score"] for item in context if word in item["text"]), default=0) for word in keywords]
            frames.append(OfferFrame(
                tuple(item["text"] for item in context),
                tuple(item["text"] for item in price),
                min(*keyword_scores, min((item["score"] for item in price), default=0)),
            ))
        before_diamonds = None
        if kind == "boss_single":
            top_items = self._observer.recognize(frame, roi=[400, 5, 165, 60])
            d_nums = extract_integers(" ".join(it["text"] for it in top_items))
            before_diamonds = max(d_nums) if d_nums else None
            if before_diamonds is None or before_diamonds < expected_price:
                return {"ok": False, "reason": "未确认当前顶部钻石余额充足"}
        remaining = None
        if kind == "stamina":
            count = self._observer.recognize(frame, roi=[70, 685, 270, 55])
            remaining = parse_remaining_count(" ".join(item["text"] for item in count))
            if remaining is None or remaining <= 0:
                return {"ok": False, "reason": "未确认有可购买的体力次数"}
        ledger = self._mcp_session
        reservation, reason = AssetSafetyGuard(ledger).reserve_purchase(
            frames, action_kind=action_kind or kind, allowed_costs=[expected_price],
            required_keywords=keywords,
        )
        if reservation is None:
            return {"ok": False, "reason": reason}
        if stopped and stopped():
            ledger.resolve_spend(reservation, clicked=False)
            return {"ok": False, "reason": "已停止"}

        click_target = target
        if kind == "boss_single":
            btn_hits = self._observer.recognize(frame, roi=[360, 680, 260, 120], expected=r"^确\s*[认定]$")
            if btn_hits:
                click_target = tuple(btn_hits[0]["center"])
        if not self._controller.post_click(*click_target).wait().succeeded:
            return {"ok": False, "pending": True, "reason": "扣钻触控未获确认"}
        for _ in range(4):
            time.sleep(0.55)
            if stopped and stopped():
                return {"ok": False, "pending": True, "reason": "交接后须核对已发出的扣钻操作"}
            after = self._observer.capture()
            if kind in ("stamina", "boss_single"):
                overlay_items = self._observer.recognize(after, roi=[120, 140, 480, 260])
                overlay_texts = [it["text"] for it in overlay_items]
                if any(k in "".join(overlay_texts) for k in ("恭喜获得", "获得奖励", "扫荡完成")) and not screen_has_spend_risk(
                    overlay_texts, image=after.bgr
                ):
                    self._controller.post_click(360, 1185).wait()
                    time.sleep(0.55)
                    after = self._observer.capture()
            if kind == "stamina":
                items = self._observer.recognize(after, roi=[70, 685, 270, 55])
                count = parse_remaining_count(" ".join(item["text"] for item in items))
                verified = count is not None and remaining is not None and count < remaining
            elif kind == "boss_single":
                top_after = self._observer.recognize(after, roi=[400, 5, 165, 60])
                d_after_nums = extract_integers(" ".join(it["text"] for it in top_after))
                after_dia = max(d_after_nums) if d_after_nums else None
                verified = (
                    before_diamonds is not None
                    and after_dia is not None
                    and (before_diamonds - after_dia) == expected_price
                )
            else:
                items = self._observer.recognize(after, roi=price_roi)
                verified = any("已激活" in item["text"] for item in items)
            if verified:
                ledger.resolve_spend(reservation, clicked=True)
                return {
                    "ok": True, "price": reservation.amount, "run_id": ledger.run_id,
                    "remaining_budget": ledger.diamonds_remaining_budget, "paid_revives_used": ledger.paid_revives_used,
                }
        return {"ok": False, "pending": True, "reason": "已点击，结果待核实，账本保留本笔预算"}

    def guarded_spend(
        self, kind: str, expected_price: int, *, run_id: str, return_screen: bool = True,
    ) -> dict[str, Any]:
        with self._idle_input():
            self._open_run(run_id, None, self._mcp_session.config.vip_no_ads)
            frame = self._observer.capture()
            items = self._observer.recognize(frame) if return_screen else []
            result = self._charge(kind, expected_price)
            return self._with_action_screen(result, frame, items, return_screen)

    def _capture_revive(self) -> ReviveScreen:
        frame = self._observer.capture()
        return ReviveScreen(self._observer.recognize(frame), self._hp_metrics(frame.bgr)[0])

    def _handle_mcp_revive_popup(
        self,
        items: list[dict[str, Any]],
        *,
        mode: str,
        allow_free_revive: bool,
        allow_40_revive: bool,
        paid_revives_used: int,
        stop_predicate: Callable[[], bool] | None = None,
    ) -> str:
        def _is_stopped() -> bool:
            return (
                self._cancel_event.is_set()
                or self._stop_flag.exists()
                or (stop_predicate is not None and stop_predicate())
            )

        result = handle_revive(
            self._mcp_session, ReviveScreen(items), self._capture_revive,
            lambda point: bool(self._controller.post_click(*point).wait().succeeded),
            action_kind=f"{mode}_revive", stopped=_is_stopped,
            allow_free=allow_free_revive, allow_paid=allow_40_revive,
            paid_revives_used=paid_revives_used,
        )
        return result.kind

    def _run_mcp_yolo_battle_loop(
        self,
        *,
        mode: str,
        timeout_seconds: float,
        target_fps: float,
        allow_free_revive: bool,
        allow_40_revive: bool,
        model_path: str | None = None,
        wait_start_s: float = 25.0,
        initial_combat_started: bool = False,
        stop_predicate: Callable[[], bool] | None = None,
        on_progress: Callable[[Any], None] | None = None,
    ) -> Any:
        from agent.combat.dodge_planner import BulletVelocityTracker, DodgeConfig, SafetyGridDodgePlanner
        from agent.combat.mumu_fast_io import FingerDragController
        from agent.combat.types import CombatFrameState, CombatTelemetry, Detection

        t0 = time.monotonic()
        tel = CombatTelemetry(active=True, mode=mode, started_at=time.time(), result="running")
        tel.paid_revives_used = self._mcp_session.paid_revives_used

        detector = self._get_warm_yolo_detector(model_path)
        tel.backend = detector.backend_name
        tel.model_path = str(detector.model_path)
        self._write_telemetry(tel)

        tracker = BulletVelocityTracker()
        planner = SafetyGridDodgePlanner(config=DodgeConfig())
        drag = FingerDragController(self._controller, mumu_path=self.mumu_path)
        tel.extra["touch_backend"] = drag.touch_backend
        tel.extra["screencap_backend"] = self._screencap_backend
        tel.extra["free_revives_used"] = 0

        min_dt = 1.0 / max(5.0, min(60.0, float(target_fps)))
        combat_started = bool(initial_combat_started)
        if combat_started:
            planner.reset_life(t0)
            tracker.reset()
            detector.reset()
        non_hp_streak = 0
        pvp_hud_live = False
        last_pvp_probe_ts = 0.0
        pre_confirm_clicks = 0
        last_ocr_ts = 0.0
        last_flush_ts = 0.0
        player_pos = (360.0, 960.0)
        infer_sum = 0.0
        dodge_frames = 0
        dodge_t0: float | None = t0 if combat_started else None

        try:
            while (time.monotonic() - t0) < timeout_seconds:
                if (
                    self._cancel_event.is_set()
                    or self._stop_flag.exists()
                    or (stop_predicate is not None and stop_predicate())
                ):
                    tel.result = "cancelled"
                    tel.note = "收到停止指令"
                    break

                loop_ts = time.monotonic()
                tel.elapsed_seconds = round(loop_ts - t0, 1)
                if on_progress is not None:
                    on_progress(tel)
                if (loop_ts - last_flush_ts) >= 0.45:
                    self._write_telemetry(tel)
                    last_flush_ts = loop_ts

                self._controller.post_screencap().wait()
                img = self._controller.cached_image
                hp_ok, hp_ratio, boss_active = self._hp_metrics(img)
                tel.hp_ratio = hp_ratio
                tel.boss_active = boss_active
                if not hp_ok and pvp_hud_live and (loop_ts - last_pvp_probe_ts) >= 1.15:
                    last_pvp_probe_ts = loop_ts
                    probe_items = self._run_ocr_boxes(roi=[0, 0, 720, 150]) + self._run_ocr_boxes(roi=[100, 750, 520, 130])
                    probe_merged = "".join(it["text"] for it in probe_items).replace(" ", "")
                    if any(
                        k in probe_merged
                        for k in ("免费复活", "认输了", "已被击毁", "选择复仇方程", "给对手使坏", "剩余可选次数", "作恶成功", "战斗结算")
                    ) or not self._is_pvp_combat_hud(probe_items):
                        pvp_hud_live = False
                        last_ocr_ts = 0.0

                if hp_ok or pvp_hud_live:
                    if not combat_started:
                        combat_started = True
                        planner.reset_life(loop_ts)
                        tracker.reset()
                        detector.reset()
                        logger.info(
                            "MCP 热模型 YOLO 自动战斗启动：%s (backend=%s, touch=%s)",
                            mode,
                            tel.backend,
                            drag.touch_backend,
                        )
                    non_hp_streak = 0
                    if dodge_t0 is None:
                        dodge_t0 = loop_ts

                    dets, infer_ms = detector.detect(img, player_hint=player_pos)
                    infer_sum += infer_ms
                    dodge_frames += 1
                    tel.frames_processed = dodge_frames
                    tel.avg_infer_ms = round(infer_sum / max(1, dodge_frames), 2)
                    tel.avg_fps = round(dodge_frames / max(0.05, time.monotonic() - dodge_t0), 1)

                    p_dets: list[Detection] = []
                    b_dets: list[Detection] = []
                    l_dets: list[Detection] = []
                    e_dets: list[Detection] = []
                    u_dets: list[Detection] = []
                    g_dets: list[Detection] = []
                    for d in dets:
                        if d.cls_id == 0:
                            p_dets.append(d)
                        elif d.cls_id == 1:
                            b_dets.append(d)
                        elif d.cls_id == 2:
                            l_dets.append(d)
                        elif d.cls_id == 3:
                            e_dets.append(d)
                        elif d.cls_id == 4:
                            u_dets.append(d)
                        elif d.cls_id == 5:
                            g_dets.append(d)

                    if p_dets:
                        best_p = max(p_dets, key=lambda d: d.conf)
                        player_pos = (
                            0.70 * best_p.cx + 0.30 * player_pos[0],
                            0.70 * best_p.cy + 0.30 * player_pos[1],
                        )
                    tel.last_player_pos = (round(player_pos[0], 1), round(player_pos[1], 1))

                    tracked_b = tracker.update(loop_ts, b_dets, player_pos=player_pos)
                    tel.bullets_detected_total += len(tracked_b)
                    tel.max_bullets_in_frame = max(tel.max_bullets_in_frame, len(tracked_b))
                    tel.lasers_detected_total += len(l_dets)

                    fstate = CombatFrameState(
                        timestamp=loop_ts,
                        player_pos=player_pos,
                        bullets=tuple(tracked_b),
                        lasers=tuple(l_dets),
                        enemies=tuple(e_dets),
                        powerups=tuple(u_dets),
                        gems=tuple(g_dets),
                        boss_active=boss_active,
                        hp_ratio=hp_ratio,
                    )
                    cmd = planner.plan(fstate)
                    tel.last_threat_score = cmd.threat_score

                    if cmd.trigger_shield:
                        drag.tap_skill("shield")
                        tel.shields_used += 1
                    elif cmd.trigger_bomb:
                        drag.tap_skill("bomb")
                        tel.bombs_used += 1

                    if abs(cmd.dx) >= 1.0 or abs(cmd.dy) >= 1.0:
                        drag.move_delta(cmd.dx, cmd.dy)
                        tel.dodges_issued += 1
                        player_pos = (cmd.target_x, cmd.target_y)
                        if "增益" in cmd.reason:
                            tel.powerups_chased += 1

                    step_dt = time.monotonic() - loop_ts
                    if step_dt < min_dt:
                        time.sleep(min_dt - step_dt)
                    continue

                # 非战斗血条阶段：先松手，低频 OCR 检查结算/复活/弹窗/大厅
                drag.release_all()
                if (loop_ts - last_ocr_ts) < 0.65:
                    time.sleep(0.1)
                    continue
                last_ocr_ts = loop_ts
                non_hp_streak += 1

                items = self._run_ocr_boxes()
                merged = "".join(it["text"] for it in items)
                if self._is_pvp_combat_hud(items):
                    pvp_hud_live = True
                    combat_started = True
                    non_hp_streak = 0
                    last_pvp_probe_ts = loop_ts
                    if dodge_t0 is None:
                        dodge_t0 = loop_ts
                    continue
                if any(k in merged for k in ("选择复仇方程", "给对手使坏", "剩余可选次数")):
                    tel.result = "settled"
                    tel.note = "已出现 PVP 方程/使坏选卡界面，交还给调用方选卡"
                    break
                if allow_free_revive and "免费复活" in merged:
                    pvp_free = next(
                        (
                            it
                            for it in items
                            if 330 <= it["center"][0] <= 630
                            and 760 <= it["center"][1] <= 890
                            and it["score"] >= 0.65
                            and "免费复活" in it["text"].replace(" ", "")
                            and not re.search(r"\d|钻石|购买|元", it["text"])
                            and not any(
                                other is not it
                                and abs(other["center"][0] - it["center"][0]) <= 120
                                and abs(other["center"][1] - it["center"][1]) <= 45
                                and re.search(r"\d|钻石|购买|元", other["text"])
                                for other in items
                            )
                        ),
                        None,
                    )
                    if pvp_free is not None:
                        combat_started = True
                        self._controller.post_click(*pvp_free["center"]).wait()
                        tel.extra["free_revives_used"] = int(tel.extra.get("free_revives_used", 0)) + 1
                        planner.reset_life(time.monotonic())
                        tracker.reset()
                        detector.reset()
                        time.sleep(0.85)
                        continue
                score_page = any(
                    210 <= it["center"][1] <= 415 and it["text"].strip() in ("本次得分", "战斗结算", "竞赛结果")
                    and it["score"] >= .8
                    for it in items
                )
                if not combat_started and (score_page or revive_chances(ReviveScreen(items)) is not None):
                    combat_started = True
                if combat_started:
                    revive_res = self._handle_mcp_revive_popup(
                        items,
                        mode=mode,
                        allow_free_revive=allow_free_revive,
                        allow_40_revive=allow_40_revive,
                        paid_revives_used=tel.paid_revives_used,
                        stop_predicate=stop_predicate,
                    )
                    if revive_res != "none":
                        if revive_res in ("pending", "unconfirmed"):
                            tel.result = "awaiting_confirmation"
                            tel.note = "复活操作后画面或扣钻待核实"
                            break
                        if revive_res == "free_revive":
                            tel.extra["free_revives_used"] = int(tel.extra.get("free_revives_used", 0)) + 1
                        elif revive_res == "paid_revive":
                            tel.paid_revives_used = self._mcp_session.paid_revives_used
                        if revive_res in ("free_revive", "paid_revive"):
                            planner.reset_life(time.monotonic())
                            tracker.reset()
                            detector.reset()
                        continue

                    # 巡航战后出现增益方程三选一：交还控制权给 AI 或人工决策
                    if any(k in merged for k in ("选择增益方程", "增益方程", "选择方程")):
                        tel.result = "settled"
                        tel.note = "已出现增益方程三选一界面，交还给调用方选择"
                        break

                    # 若已退回带「普通挑战/超限挑战/无尽排行/闯关模式/首页」的大厅
                    if non_hp_streak >= 3 and not score_page and any(
                        k in merged for k in ("普通挑战", "超限挑战", "无尽排行", "闯关模式", "好友竞赛", "首页")
                    ):
                        tel.result = "returned_lobby"
                        tel.note = "已返回关卡大厅"
                        break

                    # 结算按钮：继续 / 确定 / 确认 / 领取 / 返回队伍（避免误点大厅右下角返回或付费弹窗）
                    all_txts = [it["text"] for it in items]
                    has_spend_risk = screen_has_spend_risk(all_txts, image=img)
                    is_def = has_defeat_message(merged) or "失败" in merged
                    is_vic = (not is_def) and any(
                        k in merged for k in ("战斗胜利", "挑战成功", "通关成功", "过关成功", "挑战获得奖励", "伤害统计", "VICTORY")
                    )
                    is_settle_ctx = (not has_spend_risk) and (
                        is_vic or is_def or any(k in merged for k in ("本次得分", "战斗结算", "竞赛结果", "奖励"))
                    )
                    settle_btn = next(
                        (
                            it
                            for it in items
                            if it["box"][1] >= 720 and it["text"].strip() == "返回队伍"
                        ),
                        None,
                    ) or next(
                        (
                            it
                            for it in items
                            if it["box"][1] >= 720
                            and (
                                it["text"].strip() in ("继续", "确定", "确认", "领取", "退出队伍", "点击继续", "点击屏幕继续")
                                or (it["text"].strip() == "返回" and (is_settle_ctx or it["box"][0] <= 520))
                            )
                        ),
                        None,
                    )
                    if is_settle_ctx and settle_btn is not None and not self._cancel_event.is_set():
                        cx, cy = settle_btn["center"]
                        self._controller.post_click(cx, cy).wait()
                        time.sleep(1.0)
                        after = self._run_ocr_boxes()
                        if not after or any(
                            it["text"].strip() == settle_btn["text"].strip()
                            and abs(it["center"][1] - cy) < 40 for it in after
                        ):
                            tel.note = "结算按钮已点击，等待画面离开结算页"
                            continue
                        tel.result = "defeat" if is_def else ("victory" if is_vic else "settled")
                        tel.note = f"战斗结算（点击 {settle_btn['text']}）"
                        break

                    if (
                        non_hp_streak % 8 == 0
                        and not has_spend_risk
                        and not any(k in merged for k in ("复活", "购买", "钻石", "消耗", "确认"))
                    ):
                        self._controller.post_click(360, 1120).wait()
                        time.sleep(0.5)
                else:
                    # 开战前自动点掉「预设原晶失效 / 预设装备失效 / 方案异常 -> 继续战斗」阻断弹窗（严格整词 + 按钮区 y>=680 + 最多 4 次）
                    if pre_confirm_clicks < 4 and any(
                        k in merged for k in ("原晶失效", "方案异常", "失效原晶", "预设装备失效", "失效装备")
                    ):
                        cont_btn = next(
                            (
                                it
                                for it in items
                                if 680 <= it["box"][1] <= 1040
                                and re.fullmatch(r"继\s*续\s*战\s*斗|继\s*续\s*出\s*击|直\s*接\s*出\s*击", it["text"].strip())
                            ),
                            None,
                        )
                        if cont_btn is not None:
                            pre_confirm_clicks += 1
                            self._controller.post_click(*cont_btn["center"]).wait()
                            time.sleep(1.3)
                            continue
                    if (loop_ts - t0) >= wait_start_s:
                        tel.result = "never_started"
                        tel.note = "等待开战超时，未检测到战斗血条"
                        break
                    time.sleep(0.2)
            else:
                tel.result = "timeout"
                tel.note = f"达到限时 {timeout_seconds:.0f}s，已安全松手退出"
                if combat_started:
                    self._controller.post_click(48, 34).wait()
                    time.sleep(1.1)
                    p_items = self._run_ocr_boxes(roi=[0, 360, 720, 560])
                    for it in p_items:
                        if any(k in it["text"] for k in ("立即结算", "退出战斗", "退出关卡", "退出", "放弃")):
                            self._controller.post_click(*it["center"]).wait()
                            time.sleep(1.2)
                            c_items = self._run_ocr_boxes(roi=[100, 560, 520, 400])
                            c_img = getattr(self._controller, "cached_image", None)
                            if not screen_has_spend_risk([cit["text"] for cit in c_items], image=c_img):
                                for cit in c_items:
                                    if cit["text"].strip() in ("确定", "确认"):
                                        self._controller.post_click(*cit["center"]).wait()
                                        time.sleep(1.2)
                                        break
                            break
        finally:
            drag.release_all()
            tel.started = combat_started
            if (
                combat_started
                and tel.result in ("victory", "defeat", "returned_lobby", "settled", "timeout", "cancelled")
                and not self._mcp_session.has_pending_spend
            ):
                self._mcp_session.finish_battle()
            tel.active = False
            tel.elapsed_seconds = round(time.monotonic() - t0, 1)
            self._write_telemetry(tel)

        return tel

    def start_yolo_combat(
        self,
        *,
        mode: str = "standalone_yolo",
        timeout_seconds: float = 300.0,
        allow_free_revive: bool = True,
        allow_40_revive: bool = False,
        target_fps: float = 30.0,
        model_path: str | None = None,
        run_id: str | None = None,
    ) -> McpJobRecord:
        """在当前 Session 1 MCP 进程内以常驻热 GPU 模型秒启 30+ FPS YOLO 实时避弹战斗。"""
        validated_model = self._resolve_model_path(model_path) if model_path else None
        with self._control_lock, self._job_lock:
            self._require_handoff_complete()
            if self._atomic_op:
                raise RuntimeError(f"当前正在执行独占操作（{self._atomic_op}），请稍候或先调用 take_control")
            if self.is_busy():
                assert self._active_job is not None
                raise RuntimeError(
                    f"已有任务 {self._active_job.job_id} 正在运行（{self._active_job.current_task}），"
                    "请先等待结束或调用 cancel_job。"
                )
            if self._watcher_in_battle:
                raise RuntimeError("战斗守护仍在运行，请先调用 take_control")
            if run_id is None and self._mcp_session.ledger:
                run_id = self._mcp_session.run_id
            budget = (200 if allow_40_revive else 0) if run_id is None else None
            session = self._open_run(run_id, budget, allow_free_revive)
            self._clear_stop()
            job_id = f"yolo_{datetime.now().strftime('%H%M%S')}_{uuid.uuid4().hex[:6]}"
            rec = McpJobRecord(
                job_id=job_id,
                tasks=["yolo_auto_combat"],
                status="queued",
                current_task=f"yolo_auto_combat ({mode})",
                started_at=datetime.now().isoformat(timespec="seconds"),
                diamond_budget=session.config.diamond_budget,
                run_id=session.run_id,
            )
            self._active_job = rec
            self._jobs[job_id] = rec
            self._prune_job_history_locked()

            t = threading.Thread(
                target=self._run_yolo_combat_worker,
                args=(rec, mode, float(timeout_seconds), bool(allow_free_revive), bool(allow_40_revive), float(target_fps), validated_model),
                name=f"mcp-{job_id}",
                daemon=True,
            )
            self._worker_thread = t
            t.start()
            return rec

    def _run_yolo_combat_worker(
        self,
        rec: McpJobRecord,
        mode: str,
        timeout_seconds: float,
        allow_free_revive: bool,
        allow_40_revive: bool,
        target_fps: float,
        model_path: str | None,
    ) -> None:
        t0 = time.monotonic()
        rec.status = "running"
        try:
            self._ensure_connected(need_agent=False)
            with self._io_lock:
                tel = self._run_mcp_yolo_battle_loop(
                    mode=mode,
                    timeout_seconds=timeout_seconds,
                    target_fps=target_fps,
                    allow_free_revive=allow_free_revive,
                    allow_40_revive=allow_40_revive,
                    model_path=model_path,
                    wait_start_s=25.0,
                    initial_combat_started=False,
                    on_progress=lambda cur_tel: setattr(rec, "elapsed_seconds", cur_tel.elapsed_seconds),
                )
            msg = (
                f"YOLO 自动战斗结束：{tel.result}（{tel.backend}, 平均 {tel.avg_fps} FPS, "
                f"推理 {tel.avg_infer_ms}ms, 识弹 {tel.bullets_detected_total}, 激光 {tel.lasers_detected_total}, "
                f"躲避 {tel.dodges_issued}）"
            )
            with self._job_lock:
                rec.message = msg
                rec.current_task = ""
                rec.finished_at = datetime.now().isoformat(timespec="seconds")
                rec.elapsed_seconds = round(time.monotonic() - t0, 1)
                if tel.result == "cancelled":
                    rec.status = "cancelled"
                elif tel.result in ("never_started", "timeout", "awaiting_confirmation"):
                    rec.failed_task = "yolo_auto_combat"
                    rec.status = "failed"
                else:
                    rec.completed_tasks.append("yolo_auto_combat")
                    rec.status = "completed"
        except Exception as exc:
            logger.exception("MCP 热模型 YOLO 自动战斗异常")
            with self._job_lock:
                rec.failed_task = "yolo_auto_combat"
                rec.message = f"YOLO 战斗异常：{exc}"
                rec.current_task = ""
                rec.finished_at = datetime.now().isoformat(timespec="seconds")
                rec.elapsed_seconds = round(time.monotonic() - t0, 1)
                rec.status = "failed"
        finally:
            with self._job_lock:
                rec.current_task = ""
                if not rec.finished_at:
                    rec.finished_at = datetime.now().isoformat(timespec="seconds")
                rec.elapsed_seconds = round(time.monotonic() - t0, 1)

    def set_auto_combat_watcher(
        self,
        enabled: bool,
        *,
        allow_free_revive: bool = True,
        allow_40_revive: bool = False,
        target_fps: float = 30.0,
        poll_interval: float = 0.6,
    ) -> dict[str, Any]:
        """开启或关闭「进战自动接管」守护模式：空闲时低频巡检画面，一旦进入任意战斗即秒启 GPU YOLO 接管。"""
        with self._control_lock, self._watcher_lock:
            self._watcher_allow_free_revive = bool(allow_free_revive)
            self._watcher_allow_40_revive = bool(allow_40_revive)
            self._watcher_target_fps = max(10.0, min(60.0, float(target_fps)))
            self._watcher_poll_interval = max(0.25, min(5.0, float(poll_interval)))

            if enabled:
                self._require_handoff_complete()
                if not self.is_busy() and not self._watcher_in_battle:
                    if not self._mcp_session.ledger:
                        self._open_run(None, 200 if allow_40_revive else 0, allow_free_revive)
                    self._clear_stop()
                old_stop = self._watcher_stop_event
                self._watcher_enabled = True
                self._watcher_battle_stop.clear()
                if self._watcher_thread is None or not self._watcher_thread.is_alive() or old_stop.is_set():
                    old_stop.set()
                    new_stop = threading.Event()
                    self._watcher_stop_event = new_stop
                    t = threading.Thread(
                        target=self._watcher_loop, args=(new_stop,), name="mcp-combat-watcher", daemon=True
                    )
                    self._watcher_thread = t
                    t.start()
            else:
                self._watcher_enabled = False
                self._watcher_stop_event.set()
                self._watcher_battle_stop.set()

        return self.get_watcher_status()

    def get_watcher_status(self) -> dict[str, Any]:
        with self._watcher_lock:
            return {
                "enabled": self._watcher_enabled,
                "in_battle": self._watcher_in_battle,
                "allow_free_revive": self._watcher_allow_free_revive,
                "allow_40_revive": self._watcher_allow_40_revive,
                "target_fps": self._watcher_target_fps,
                "poll_interval": self._watcher_poll_interval,
                "battles_handled": self._watcher_battles_handled,
                "last_battle": self._watcher_last_battle,
                "last_error": self._watcher_last_error,
                "thread_alive": bool(self._watcher_thread is not None and self._watcher_thread.is_alive()),
            }

    def _watcher_loop(self, stop_event: threading.Event | None = None) -> None:
        stop_evt = stop_event or self._watcher_stop_event
        combat_streak = 0
        while not stop_evt.is_set() and self._watcher_enabled:
            if self.is_busy():
                combat_streak = 0
                stop_evt.wait(self._watcher_poll_interval)
                continue

            acquired = self._io_lock.acquire(blocking=False)
            if not acquired:
                stop_evt.wait(0.15)
                continue

            had_error = False
            try:
                if self.is_busy() or not self._watcher_enabled or stop_evt.is_set():
                    combat_streak = 0
                    continue
                self._ensure_connected(need_agent=False)
                self._controller.post_screencap().wait()
                img = self._controller.cached_image
                hp_ok, _, _ = self._hp_metrics(img)
                if hp_ok:
                    combat_streak += 1
                else:
                    combat_streak = 0

                if combat_streak >= 2:
                    with self._job_lock:
                        if self.is_busy() or not self._watcher_enabled or stop_evt.is_set():
                            combat_streak = 0
                            continue
                        self._watcher_in_battle = True
                        self._watcher_battle_stop.clear()
                    logger.info("进战自动接管守护：连续 2 帧检测到战斗 HUD，立刻接管实时避弹战斗")
                    tel = self._run_mcp_yolo_battle_loop(
                        mode="auto_watcher",
                        timeout_seconds=360.0,
                        target_fps=self._watcher_target_fps,
                        allow_free_revive=self._watcher_allow_free_revive,
                        allow_40_revive=self._watcher_allow_40_revive,
                        initial_combat_started=True,
                        stop_predicate=lambda: (not self._watcher_enabled)
                        or stop_evt.is_set()
                        or self._watcher_battle_stop.is_set()
                        or self.is_busy(),
                    )
                    with self._watcher_lock:
                        self._watcher_battles_handled += 1
                        self._watcher_last_battle = tel.to_dict()
                        self._watcher_last_error = ""
                    combat_streak = 0
            except Exception as exc:
                had_error = True
                with self._watcher_lock:
                    self._watcher_last_error = str(exc)
                logger.warning("进战自动接管守护轮询异常：%s", exc)
                combat_streak = 0
            finally:
                self._watcher_in_battle = False
                self._io_lock.release()

            stop_evt.wait(1.5 if had_error else self._watcher_poll_interval)

    def record_combat_frames(
        self,
        *,
        seconds: float = 40.0,
        fps: float = 12.0,
        clear_existing: bool = False,
        gentle_steer: bool = True,
    ) -> dict[str, Any]:
        """在当前运行会话（Session 1 下 60~70 FPS mumu_ipc）高频录制战斗画面供 YOLO 训练。"""
        import math
        import cv2
        import numpy as np
        from agent.combat.auto_labeler import is_sprint_animation_frame
        from agent.combat.mumu_fast_io import FingerDragController

        raw_dir = self.project_root / "runtime" / "combat_dataset" / "raw_frames"
        raw_dir.mkdir(parents=True, exist_ok=True)

        interval = 1.0 / max(2.0, min(30.0, float(fps)))
        prefix = datetime.now().strftime("%H%M%S")
        saved = 0
        non_hp = 0
        step = 0
        sprint_skipped = 0
        max_total_wait = float(seconds) + 80.0
        rec_start_ts: float | None = None
        with self._idle_input("record_combat_frames"):
            if clear_existing:
                for old in raw_dir.glob("*.jpg"):
                    old.unlink()
            drag = FingerDragController(self._controller, mumu_path=self.mumu_path)
            t0 = time.monotonic()
            try:
                while (time.monotonic() - t0) < max_total_wait:
                    if self._cancel_event.is_set() or self._stop_flag.exists():
                        break
                    if rec_start_ts is not None and (time.monotonic() - rec_start_ts) >= float(seconds):
                        break
                    step_t0 = time.monotonic()
                    self._controller.post_screencap().wait()
                    img = self._controller.cached_image
                    if self._hp_metrics(img)[0]:
                        non_hp = 0
                        if is_sprint_animation_frame(img):
                            sprint_skipped += 1
                            time.sleep(0.25)
                            continue
                        if rec_start_ts is None:
                            rec_start_ts = step_t0
                        cv2.imwrite(
                            str(raw_dir / f"s1_{prefix}_{saved:05d}.jpg"),
                            img,
                            [int(cv2.IMWRITE_JPEG_QUALITY), 92],
                        )
                        saved += 1
                        if gentle_steer:
                            el = step_t0 - rec_start_ts
                            drag.move_delta(36.0 * math.cos(el * 1.5), 8.0 * math.sin(el * 0.9))
                            if step % 80 == 35:
                                drag.tap_skill("shield")
                    else:
                        drag.release_all()
                        non_hp += 1
                        if saved >= 40 and non_hp >= 18:
                            break
                        if saved == 0 and (time.monotonic() - t0) >= 30.0 and sprint_skipped == 0:
                            break
                    step += 1
                    dt = time.monotonic() - step_t0
                    if dt < interval:
                        time.sleep(interval - dt)
            finally:
                drag.release_all()

        rec_elapsed = round((time.monotonic() - rec_start_ts) if rec_start_ts else 0.0, 1)
        return {
            "ok": True,
            "screencap_backend": self._screencap_backend,
            "frames_saved": saved,
            "sprint_skipped": sprint_skipped,
            "elapsed_seconds": rec_elapsed,
            "effective_fps": round(saved / max(0.1, rec_elapsed), 1) if rec_elapsed > 0 else 0.0,
            "raw_dir": str(raw_dir),
        }


def _import_mcp_classes() -> tuple[Any, Any]:
    """兼容 mcp 2.x（MCPServer）与 mcp 1.x（FastMCP）。"""
    try:
        from mcp.server.mcpserver import Image as McpImage, MCPServer

        return MCPServer, McpImage
    except ImportError:
        from mcp.server.fastmcp import FastMCP, Image as McpImage  # type: ignore[import-not-found]

        return FastMCP, McpImage


def create_mcp_server(runtime: LeitingMcpRuntime | None = None, *, prewarm_yolo: bool = False) -> Any:
    """构建标准 MCP Server（兼容 mcp 2.x/1.x，支持 streamable-http / stdio / sse，供 dsh 直接接入）。"""
    ServerCls, _McpImage = _import_mcp_classes()

    rt = runtime or LeitingMcpRuntime()
    if prewarm_yolo:
        rt.prewarm_yolo_async()
    atexit.register(rt.shutdown)
    mcp = ServerCls(
        "leiting-assistant",
        instructions=(
            "《雷霆战机：集结》安卓模拟器（MuMu 12）AI 编排与自动化 MCP 服务。\n"
            "推荐三层协同策略：\n"
            "1) 机械重复模块优先调用 `start_task`（英雄扫荡、仓库合成、无尽 6 次闪击、活动/BOSS 扫荡、邮箱领奖等）；\n"
            "2) 流程规划、弹窗救场与限时新活动优先用 `get_screen` + `click_text(return_screen=True)` / `tap(return_screen=True)` / `dismiss_popups`；\n"
            "3) 手动或 AI 引导进入任意战斗前，可开启 `set_auto_combat_watcher(enabled=True)` 启用「进战自动接管」，或直接调 `start_yolo_combat` 由本地 RTX 5060 Ti YOLO11n 秒级接管躲弹幕与自动结算。\n"
            "安全提示：所有原子操作默认开启服务端防误扣钻护栏；使用本 MCP 时请勿与 MFAAvalonia GUI 同时执行任务，避免抢占模拟器。"
        ),
    )

    def _format_action_result(res: dict[str, Any], *, return_screen: bool) -> list[Any]:
        from mcp.types import ImageContent, TextContent

        if not return_screen:
            return [TextContent(type="text", text=json.dumps(res, ensure_ascii=False))]
        jpeg_bytes = res.pop("_image", None)
        screen = res.pop("screen", None)
        if jpeg_bytes is None:
            screen, jpeg_bytes = rt.get_screen(with_ocr=True)
        merged = {"action_result": res, "screen": screen}
        return [
            TextContent(type="text", text=json.dumps(merged, ensure_ascii=False)),
            ImageContent(
                type="image",
                data=base64.b64encode(jpeg_bytes).decode("ascii"),
                mimeType="image/jpeg",
            ),
        ]

    @mcp.tool()
    def plan_equipment_growth(equipped: list[EquippedGear], shop: list[ExchangeItem], starlight: int | None = None) -> dict:
        """根据实机确认的主队战神、两件配方本体阶数与同品质库存、星辉商品出养成目标。owned / needed 使用四星蓝装等价件数；未知填 null。"""
        return plan_growth(equipped, shop, starlight)

    @mcp.tool()
    def list_tasks() -> dict[str, Any]:
        """列出所有可执行的日常/扫荡/挑战任务、当前模拟器占用状态与默认 YOLO 模型状态。"""
        from agent.combat.yolo_detector import DEFAULT_MODEL_PATH

        return {
            "tasks": {k: {"entry": v[0], "label": v[1]} for k, v in TASK_ENTRY_MAP.items()},
            "presets": {
                "daily_full": [
                    "startup_and_home",
                    "warehouse_maintain",
                    "daily_stamina_friends",
                    "sweep_events_and_boss",
                    "challenge_overlimit",
                    "challenge_cruise",
                    "challenge_void_rift",
                    "challenge_star_tower",
                    "daily_equipment_growth",
                    "daily_treasure_hunt",
                    "daily_shop_explore",
                    "sweep_hero_and_levels",
                    "sweep_advance_materials",
                    "team_daily",
                    "challenge_endless",
                    "challenge_endless_group",
                    "challenge_endless_championship",
                    "daily_rotating_events",
                    "daily_mail_and_rewards",
                    "challenge_evil_arena",
                    "session_report",
                ],
                "quick_daily": [
                    "startup_and_home",
                    "daily_stamina_friends",
                    "sweep_hero_and_levels",
                    "sweep_advance_materials",
                    "sweep_events_and_boss",
                    "challenge_endless",
                    "daily_rotating_events",
                    "daily_mail_and_rewards",
                    "session_report",
                ],
            },
            "busy": rt.is_busy(),
            "watcher": rt.get_watcher_status(),
            "yolo_model_ready": DEFAULT_MODEL_PATH.exists(),
            "yolo_model_path": str(DEFAULT_MODEL_PATH),
        }

    @mcp.tool()
    async def start_task(
        task_names: list[str],
        diamond_budget: int | None = None,
        vip_no_ads: bool = True,
        pipeline_overrides: dict[str, Any] | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        """异步启动一个或多个游戏自动化任务（立刻返回 job_id，不会超时）。
        每日定时使用 run_id="daily_stamina_YYYYMMDD"（本地日期），首次显式传入预算，同日买体力、转盘、BOSS 扫荡与超限模式共用。
        建议每次按单模块或小批次派发并在战报返回 incomplete/failed 时看屏排障补跑。
        """
        rec = await asyncio.to_thread(
            rt.start_tasks,
            task_names,
            diamond_budget=diamond_budget,
            vip_no_ads=vip_no_ads,
            pipeline_overrides=pipeline_overrides,
            run_id=run_id,
        )
        return rec.to_dict()

    @mcp.tool()
    def get_job_status(job_id: str | None = None) -> dict[str, Any]:
        """查询当前或指定异步任务的运行进度、耗时、完成明细与审计战报。"""
        return rt.get_job_status(job_id)

    @mcp.tool()
    async def cancel_job() -> dict[str, Any]:
        """停止当前任务及触控。仅 can_control=true 表示已完成交接。"""
        return await asyncio.to_thread(rt.cancel_job)

    @mcp.tool(structured_output=False)
    async def take_control(job_id: str | None = None) -> list[Any]:
        """停止指定当前任务或战斗、松手并返回交接后截图。仅 can_control=true 可以继续操作。"""
        res = await asyncio.to_thread(rt.take_control, job_id)
        return _format_action_result(res, return_screen=bool(res.get("can_control")))

    @mcp.tool(structured_output=False)
    async def get_screen(
        with_ocr: bool = True,
        return_image: bool = True,
        save_path: str | None = None,
    ) -> list[Any]:
        """实时截取 MuMu 12 游戏画面，返回顶部资源（体力/金币/钻石）、全屏 OCR 坐标与画面图像，用于看屏排障或玩新活动。"""
        from mcp.types import ImageContent, TextContent

        payload, jpeg_bytes = await asyncio.to_thread(rt.get_screen, with_ocr=with_ocr, save_path=save_path)
        result: list[Any] = [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))]
        if return_image:
            result.append(
                ImageContent(
                    type="image",
                    data=base64.b64encode(jpeg_bytes).decode("ascii"),
                    mimeType="image/jpeg",
                )
            )
        return result

    @mcp.tool(structured_output=False)
    async def tap(
        x: int,
        y: int,
        wait_ms: int = 800,
        allow_diamond_spend: bool = False,
        return_screen: bool = False,
        expect_text: str | None = None,
    ) -> list[Any]:
        """点击 720x1280 逻辑坐标系中的 (x, y)。默认开启防误扣钻护栏；传 return_screen=True 可一步拿回点击后的新画面与 OCR。"""
        res = await asyncio.to_thread(
            rt.tap, x, y, wait_ms=wait_ms, allow_diamond_spend=allow_diamond_spend,
            expect_text=expect_text, return_screen=return_screen,
        )
        return _format_action_result(res, return_screen=return_screen)

    @mcp.tool(structured_output=False)
    async def swipe(
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration_ms: int = 400,
        wait_ms: int = 800,
        return_screen: bool = False,
        expect_text: str | None = None,
    ) -> list[Any]:
        """在 720x1280 逻辑坐标系中滑动屏幕；传 return_screen=True 可直接返回滑动后的画面与 OCR。"""
        res = await asyncio.to_thread(
            rt.swipe, x1, y1, x2, y2, duration_ms=duration_ms, wait_ms=wait_ms,
            expect_text=expect_text, return_screen=return_screen,
        )
        return _format_action_result(res, return_screen=return_screen)

    @mcp.tool(structured_output=False)
    async def click_text(
        pattern: str,
        roi: list[int] | None = None,
        wait_ms: int = 1000,
        allow_diamond_spend: bool = False,
        return_screen: bool = False,
        expect_text: str | None = None,
    ) -> list[Any]:
        """按正则在屏幕上查找文字并点击其中心点（可选 roi=[x,y,w,h]）。默认开启防误扣钻护栏；传 return_screen=True 可一步返回新画面。"""
        res = await asyncio.to_thread(
            rt.click_text, pattern, roi=roi, wait_ms=wait_ms, allow_diamond_spend=allow_diamond_spend,
            expect_text=expect_text, return_screen=return_screen,
        )
        return _format_action_result(res, return_screen=return_screen)

    @mcp.tool(structured_output=False)
    async def guarded_spend(
        kind: str, expected_price: int, run_id: str, return_screen: bool = True,
    ) -> list[Any]:
        """显式扣钻。支持 stamina、overlimit_max、boss_single、revive，按双帧价格、场景和既有 run_id 的预算核对。"""
        res = await asyncio.to_thread(
            rt.guarded_spend, kind, expected_price, run_id=run_id, return_screen=return_screen,
        )
        return _format_action_result(res, return_screen=return_screen)

    @mcp.tool(structured_output=False)
    async def dismiss_popups(
        max_clicks: int = 4,
        cancel_paid_prompts: bool = False,
        return_screen: bool = False,
    ) -> list[Any]:
        """受防误扣钻护栏保护，自动连续点掉「我知道了 / 稍后参与 / 恭喜获得 / 继续战斗 / 领取」等无风险弹窗；cancel_paid_prompts=True 时可安全点击付费弹窗上的「取消」键清障。"""
        res = await asyncio.to_thread(
            rt.dismiss_popups,
            max_clicks=max_clicks,
            cancel_paid_prompts=cancel_paid_prompts,
            return_screen=return_screen,
        )
        return _format_action_result(res, return_screen=return_screen)

    @mcp.tool()
    async def ensure_home() -> dict[str, Any]:
        """自动清理常见弹窗并安全返回游戏首页。"""
        return await asyncio.to_thread(rt.ensure_home)

    @mcp.tool()
    def get_last_report(job_id: str | None = None) -> dict[str, Any]:
        """获取最近一次运行的完整实效审计战报 JSON、资源净变化与 HTML 报告路径。"""
        return rt.get_last_report(job_id)

    @mcp.tool()
    async def get_spend_ledger(run_id: str | None = None) -> dict[str, Any]:
        """查看指定或当前 run_id 的钻石预算、已核实支出与待核销 pending 记录。"""
        return await asyncio.to_thread(rt.get_spend_ledger, run_id)

    @mcp.tool()
    async def reconcile_pending_spend(
        run_id: str,
        reservation_id: str,
        actual_amount: int,
        reason: str,
    ) -> dict[str, Any]:
        """人工或看屏确认后，按实际扣钻金额核销指定 pending 账本记录（0 表示未扣钻释放预算）。"""
        return await asyncio.to_thread(rt.reconcile_pending_spend, run_id, reservation_id, actual_amount, reason)

    @mcp.tool()
    async def start_yolo_combat(
        mode: str = "standalone_yolo",
        timeout_seconds: float = 300.0,
        allow_free_revive: bool = True,
        allow_40_revive: bool = False,
        target_fps: float = 30.0,
        model_path: str | None = None,
        run_id: str | None = None,
        allow_paid_revive: bool | None = None,
    ) -> dict[str, Any]:
        """启动本地 GPU（RTX 5060 Ti）YOLO11n 弹幕识别与多点拖拽实时避弹自动战斗（常驻热模型 <50ms 秒启，支持优先免费复活与自动处理继续战斗弹窗）。"""
        rec = await asyncio.to_thread(
            rt.start_yolo_combat,
            mode=mode,
            timeout_seconds=float(timeout_seconds),
            allow_free_revive=bool(allow_free_revive),
            allow_40_revive=allow_40_revive if allow_paid_revive is None else allow_paid_revive,
            target_fps=float(target_fps),
            model_path=model_path,
            run_id=run_id,
        )
        return rec.to_dict()

    @mcp.tool()
    async def set_auto_combat_watcher(
        enabled: bool,
        allow_free_revive: bool = True,
        allow_40_revive: bool = False,
        target_fps: float = 30.0,
        poll_interval: float = 0.6,
        allow_paid_revive: bool | None = None,
    ) -> dict[str, Any]:
        """开启或关闭「进战自动接管」守护模式：只要检测到进入任意战斗（无论是 AI 点进、手动点进还是新活动关卡），自动用热模型接管躲弹幕并在战后松手返还控制权。"""
        return await asyncio.to_thread(
            rt.set_auto_combat_watcher,
            bool(enabled),
            allow_free_revive=bool(allow_free_revive),
            allow_40_revive=allow_40_revive if allow_paid_revive is None else allow_paid_revive,
            target_fps=float(target_fps),
            poll_interval=float(poll_interval),
        )

    @mcp.tool()
    def get_watcher_status() -> dict[str, Any]:
        """查看「进战自动接管」守护模式的运行状态、已接管场次与最近一次自动战斗战果。"""
        return rt.get_watcher_status()

    @mcp.tool()
    def get_combat_telemetry() -> dict[str, Any]:
        """读取实时 YOLO 弹幕自动战斗遥测（当前帧率 FPS、推理耗时 ms、识别敌弹数、躲避次数、护盾/爆弹与血量）。"""
        return rt.get_combat_telemetry()

    @mcp.tool()
    async def record_combat_frames(
        seconds: float = 40.0,
        fps: float = 12.0,
        clear_existing: bool = False,
        gentle_steer: bool = True,
    ) -> dict[str, Any]:
        """在战斗界面以高帧率（mumu_ipc 无损彩色）录制有效战斗帧至 runtime/combat_dataset/raw_frames，用于增量训练 YOLO 模型。"""
        return await asyncio.to_thread(
            rt.record_combat_frames,
            seconds=seconds,
            fps=fps,
            clear_existing=clear_existing,
            gentle_steer=gentle_steer,
        )

    mcp._leiting_runtime = rt
    return mcp


def _is_loopback_host(host_header: str) -> bool:
    raw = (host_header or "").strip().lower()
    if not raw:
        return True
    if raw.startswith("["):
        host = raw.split("]", 1)[0].lstrip("[")
    else:
        host = raw.split(":", 1)[0]
    return host in ("127.0.0.1", "localhost", "::1")


def build_http_app(
    mcp_server: Any,
    *,
    bearer_token: str = "",
    transport: str = "streamable-http",
    host: str = "127.0.0.1",
) -> Any:
    """包装 Streamable HTTP / SSE ASGI 应用：提供 `/health` 探针、Host/Origin 校验、Bearer 鉴权与关闭清理。"""
    inner = mcp_server.sse_app() if transport == "sse" else mcp_server.streamable_http_app()
    expected = (bearer_token or "").strip()
    loopback_only = _is_loopback_host(host)
    rt = getattr(mcp_server, "_leiting_runtime", None)

    async def asgi_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            async def _wrapped_send(message: dict[str, Any]) -> None:
                if message.get("type") == "lifespan.shutdown.complete" and rt is not None:
                    try:
                        await asyncio.to_thread(rt.shutdown)
                    except Exception:
                        pass
                await send(message)

            await inner(scope, receive, _wrapped_send)
            return

        if scope["type"] == "http":
            path = scope.get("path", "")
            headers = {k.lower(): v.decode("latin1") for k, v in scope.get("headers", [])}
            if loopback_only and not expected:
                req_host = headers.get(b"host", "")
                req_origin = headers.get(b"origin", "")
                origin_host = urlparse(req_origin).hostname if req_origin else ""
                if (req_host and not _is_loopback_host(req_host)) or (
                    origin_host and not _is_loopback_host(origin_host)
                ):
                    body = b'{"error":"forbidden_host_or_origin"}'
                    await send(
                        {
                            "type": "http.response.start",
                            "status": 403,
                            "headers": [(b"content-type", b"application/json")],
                        }
                    )
                    await send({"type": "http.response.body", "body": body})
                    return
            if path == "/health":
                body = json.dumps({"status": "ok", "service": "leiting-assistant-mcp"}).encode("utf-8")
                await send(
                    {
                        "type": "http.response.start",
                        "status": 200,
                        "headers": [(b"content-type", b"application/json")],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return
            if expected:
                auth = headers.get(b"authorization", "")
                if not hmac.compare_digest(auth, f"Bearer {expected}"):
                    body = b'{"error":"unauthorized"}'
                    await send(
                        {
                            "type": "http.response.start",
                            "status": 401,
                            "headers": [(b"content-type", b"application/json")],
                        }
                    )
                    await send({"type": "http.response.body", "body": body})
                    return
        await inner(scope, receive, send)

    return asgi_app

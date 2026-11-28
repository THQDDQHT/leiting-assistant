from __future__ import annotations

import base64
import io
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from PIL import Image as PilImage

from agent.core.audit_logger import parse_stamina_text
from agent.core.ocr_utils import extract_integers
from agent.core.runtime_state import RuntimeSession
from agent.core.safety_guard import AssetSafetyGuard, OfferFrame

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TELEMETRY_FILE = PROJECT_ROOT / "runtime" / "combat_telemetry.json"
STOP_FLAG_FILE = PROJECT_ROOT / "runtime" / "combat_stop.flag"

# 对外暴露的语义任务名 -> MaaFramework Pipeline 入口节点映射
TASK_ENTRY_MAP: dict[str, tuple[str, str]] = {
    "startup_and_home": ("Task_StartupAndHome", "启动游戏并到达首页"),
    "daily_shop_explore": ("Task_ShopAndInterstellar", "商城免费 & 星际探索"),
    "daily_stamina_friends": ("Task_StaminaAndFriends", "体力获取 & 好友收赠"),
    "daily_treasure_hunt": ("Task_TreasureHunt", "免费夺宝（宝箱与转盘）"),
    "warehouse_maintain": ("Task_WarehouseMaintain", "仓库维护（装备合成与经验合成）"),
    "sweep_hero_and_levels": ("Task_HeroAndLevelSweep", "英雄材料 & 主线扫荡"),
    "sweep_events_and_boss": ("Task_EventsAndBoss", "三大活动关卡 & BOSS 高两档扫荡"),
    "team_daily": ("Task_TeamDaily", "战队日常（捐献与征讨）"),
    "challenge_overlimit": ("Task_OverlimitMode", "超限模式（四星座目标补满）"),
    "challenge_endless": ("Task_EndlessMode", "无尽好友模式（超频换装+买齐6道具+6次闪击）"),
    "challenge_cruise": ("Task_DeepSpaceCruise", "星域巡航 & 深空巡航"),
    "daily_mail_and_rewards": ("Task_MailAndDailyRewards", "邮箱、活跃度与日常领奖"),
    "session_report": ("Task_SessionReport", "生成图文审计战报"),
    "yolo_auto_combat": ("Task_YoloAutoCombat", "实时 GPU YOLO 弹幕躲避自动战斗"),
}

# 原子点击/识字点击时的扣钻风险关键词（服务端硬防线，不完全信任上层 LLM）
DIAMOND_RISK_KEYWORDS = ("钻石", "充值", "购买", "消费", "花费", "立即支付", "首充", "特惠礼包")


def check_atomic_diamond_guard(
    ocr_texts: list[str],
    *,
    allow_diamond_spend: bool,
    target_text: str = "",
) -> tuple[bool, str]:
    """核验原子操作（tap / click_text / dismiss_popups）是否处于扣钻付费弹窗风险中。"""
    if allow_diamond_spend:
        return True, "ok"
    merged = "".join(ocr_texts) + (target_text or "")
    # 排除无害的日常页面标题（如「商城」「每日免费」），仅在出现价格/扣钻/充值/确认消费语境下拦截
    strong_risk = any(k in merged for k in ("充值", "立即支付", "花费钻石", "消耗钻石", "是否消耗", "确认购买"))
    if strong_risk or ("钻石" in merged and any(k in merged for k in ("购买", "确认", "确定", "花费"))):
        return (
            False,
            "服务端安全护栏拦截：当前界面检测到扣钻/付费风险语境，"
            "原子点击默认禁止花钻。若确认属于授权操作，请改用结构化任务或显式传 allow_diamond_spend=True。",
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
        self._mcp_session.update_config(vip_no_ads=True, diamond_budget=5000)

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
        proc = subprocess.Popen(
            [py_exec, str(agent_main), sock_id],
            cwd=str(self.project_root),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if not client.connect():
            proc.terminate()
            raise RuntimeError("连接内部 AgentServer 失败，请检查 agent/main.py 日志")
        self._agent_client = client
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
                self._agent_proc.terminate()
                self._agent_proc.wait(timeout=4)
            except Exception:
                try:
                    self._agent_proc.kill()
                except Exception:
                    pass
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

    def _run_ocr_boxes(self, roi: list[int] | None = None, expected: str | None = None) -> list[dict[str, Any]]:
        if self._tasker is None:
            return []
        node: dict[str, Any] = {"recognition": "OCR", "action": "DoNothing", "timeout": 1500}
        if roi:
            node["roi"] = roi
        if expected:
            node["expected"] = expected
        detail = self._tasker.post_task("McpOcrProbe", {"McpOcrProbe": node}).wait().get()
        if not detail or not detail.nodes:
            return []
        rec = detail.nodes[0].recognition
        if not rec:
            return []
        # 指定 expected 时必须只取 filtered_results（避免 all_results 把同 ROI 内无关文本混进来）
        raw_results = (
            getattr(rec, "filtered_results", None)
            if expected
            else getattr(rec, "all_results", None)
        )
        if not raw_results:
            return []
        items: list[dict[str, Any]] = []
        for r in raw_results:
            txt = str(getattr(r, "text", "") or "").strip()
            box = list(getattr(r, "box", []) or [])
            score = round(float(getattr(r, "score", 0.0) or 0.0), 3)
            if not txt or len(box) != 4:
                continue
            items.append(
                {
                    "text": txt,
                    "box": [int(v) for v in box],
                    "center": [int(box[0] + box[2] // 2), int(box[1] + box[3] // 2)],
                    "score": score,
                }
            )
        items.sort(key=lambda it: (it["box"][1], it["box"][0]))
        return items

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
        """截屏并返回结构化 OCR/顶部资源栏 + 压缩 JPEG 字节流（供 MCP Image 返回给 AI 看图）。"""
        self._ensure_connected(need_agent=False)
        with self._io_lock:
            self._controller.post_screencap().wait()
            bgr = self._controller.cached_image
            h, w = bgr.shape[:2]
            ocr_items = self._run_ocr_boxes() if with_ocr else []
            resources = self._parse_top_resources(ocr_items) if with_ocr else {}

            rgb = bgr[:, :, ::-1]
            pil_img = PilImage.fromarray(rgb)
            if save_path:
                out_p = Path(save_path)
                out_p.parent.mkdir(parents=True, exist_ok=True)
                pil_img.save(str(out_p))

            if pil_img.height > max_height:
                scale = max_height / float(pil_img.height)
                pil_img = pil_img.resize(
                    (int(round(pil_img.width * scale)), max_height),
                    PilImage.Resampling.BILINEAR,
                )
            buf = io.BytesIO()
            pil_img.save(buf, format="JPEG", quality=jpeg_quality)
            jpeg_bytes = buf.getvalue()

        payload = {
            "resolution": [int(w), int(h)],
            "screencap_backend": self._screencap_backend,
            "resources": resources,
            "busy": self.is_busy(),
            "active_job_id": self._active_job.job_id if self._active_job else None,
            "watcher_enabled": self._watcher_enabled,
            "watcher_in_battle": self._watcher_in_battle,
            "ocr_count": len(ocr_items),
            "ocr": ocr_items[:120],
            "saved_to": save_path or "",
        }
        return payload, jpeg_bytes

    def tap(
        self,
        x: int,
        y: int,
        *,
        wait_ms: int = 800,
        allow_diamond_spend: bool = False,
    ) -> dict[str, Any]:
        self._require_idle_for_atomic()
        self._ensure_connected(need_agent=False)
        with self._io_lock:
            ocr_items = self._run_ocr_boxes()
            ok, reason = check_atomic_diamond_guard(
                [it["text"] for it in ocr_items],
                allow_diamond_spend=allow_diamond_spend,
            )
            if not ok:
                return {"ok": False, "blocked": True, "reason": reason}
            self._controller.post_click(int(x), int(y)).wait()
            if wait_ms > 0:
                time.sleep(wait_ms / 1000.0)
        return {"ok": True, "clicked": [int(x), int(y)]}

    def swipe(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        *,
        duration_ms: int = 400,
        wait_ms: int = 800,
    ) -> dict[str, Any]:
        self._require_idle_for_atomic()
        self._ensure_connected(need_agent=False)
        with self._io_lock:
            self._controller.post_swipe(int(x1), int(y1), int(x2), int(y2), int(duration_ms)).wait()
            if wait_ms > 0:
                time.sleep(wait_ms / 1000.0)
        return {"ok": True, "swiped": [[int(x1), int(y1)], [int(x2), int(y2)]], "duration_ms": int(duration_ms)}

    def click_text(
        self,
        pattern: str,
        *,
        roi: list[int] | None = None,
        wait_ms: int = 1000,
        allow_diamond_spend: bool = False,
    ) -> dict[str, Any]:
        self._require_idle_for_atomic()
        self._ensure_connected(need_agent=False)
        with self._io_lock:
            all_items = self._run_ocr_boxes()
            ok, reason = check_atomic_diamond_guard(
                [it["text"] for it in all_items],
                allow_diamond_spend=allow_diamond_spend,
                target_text=pattern,
            )
            if not ok:
                return {"ok": False, "blocked": True, "reason": reason}
            hits = self._run_ocr_boxes(roi=roi, expected=pattern)
            if not hits:
                return {"ok": False, "matched": False, "pattern": pattern, "roi": roi}
            hit = hits[0]
            cx, cy = hit["center"]
            self._controller.post_click(cx, cy).wait()
            if wait_ms > 0:
                time.sleep(wait_ms / 1000.0)
            return {"ok": True, "matched": True, "hit": hit}

    def dismiss_popups(self, *, max_clicks: int = 4) -> dict[str, Any]:
        """受防误扣钻护栏保护，自动清理「我知道了 / 稍后参与 / 恭喜获得 / 继续战斗」等常见弹窗。"""
        self._require_idle_for_atomic()
        self._ensure_connected(need_agent=False)
        clicked: list[dict[str, Any]] = []
        stopped_by_guard = False
        guard_reason = ""
        safe_patterns = (
            r"我知道了|知道了|稍后参与|^继\s*续\s*战\s*斗$|点击继续|点击屏幕继续",
            r"领取奖励|全部领取|一键领取",
            r"^领\s*取$|^确\s*定$|^确\s*认$|^继\s*续$",
        )
        with self._io_lock:
            for _ in range(max(1, min(10, int(max_clicks)))):
                items = self._run_ocr_boxes()
                texts = [it["text"] for it in items]
                ok, reason = check_atomic_diamond_guard(texts, allow_diamond_spend=False)
                if not ok:
                    stopped_by_guard = True
                    guard_reason = reason
                    break

                chosen: dict[str, Any] | None = None
                for pat_idx, pat in enumerate(safe_patterns):
                    regex = re.compile(pat)
                    for it in items:
                        txt = it["text"].strip()
                        if not regex.search(txt):
                            continue
                        if re.search(r"\d", txt) or any(k in txt for k in DIAMOND_RISK_KEYWORDS):
                            continue
                        # 通用短词仅点弹窗/底部区域 (y >= 620)，且「领取」限居中弹窗位置避免误点面板右侧按钮
                        if pat_idx == 2:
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
                    self._controller.post_click(360, 1080).wait()
                    clicked.append({"text": "<overlay_blank>", "pos": [360, 1080]})
                    time.sleep(0.75)
                    continue
                break

        return {
            "ok": True,
            "clicks": len(clicked),
            "clicked": clicked,
            "stopped_by_guard": stopped_by_guard,
            "reason": guard_reason,
        }

    def ensure_home(self) -> dict[str, Any]:
        self._require_idle_for_atomic()
        self._ensure_connected(need_agent=True)
        with self._io_lock:
            job = self._tasker.post_task("Router_EnsureHome").wait()
            return {"ok": bool(job.succeeded), "entry": "Router_EnsureHome"}

    def start_tasks(
        self,
        task_names: list[str],
        *,
        diamond_budget: int = 5000,
        vip_no_ads: bool = True,
        pipeline_overrides: dict[str, Any] | None = None,
        append_report: bool = True,
    ) -> McpJobRecord:
        if not task_names:
            raise ValueError("task_names 不能为空")
        unknown = [t for t in task_names if t not in TASK_ENTRY_MAP]
        if unknown:
            raise ValueError(f"未知任务名：{unknown}，可选：{list(TASK_ENTRY_MAP.keys())}")

        with self._job_lock:
            if self.is_busy():
                assert self._active_job is not None
                raise RuntimeError(
                    f"已有任务 {self._active_job.job_id} 正在运行（{self._active_job.current_task}），"
                    "请先等待结束或调用 cancel_job。"
                )
            if self._watcher_in_battle:
                self._watcher_battle_stop.set()

            plan = list(task_names)
            if append_report and "session_report" not in plan and "yolo_auto_combat" not in plan:
                plan.append("session_report")

            job_id = f"job_{datetime.now().strftime('%H%M%S')}_{uuid.uuid4().hex[:6]}"
            rec = McpJobRecord(
                job_id=job_id,
                tasks=plan,
                status="queued",
                started_at=datetime.now().isoformat(timespec="seconds"),
                diamond_budget=max(0, int(diamond_budget)),
            )
            self._active_job = rec
            self._jobs[job_id] = rec
            self._cancel_event.clear()

            t = threading.Thread(
                target=self._run_job_worker,
                args=(rec, vip_no_ads, pipeline_overrides or {}),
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
            # 每次新异步任务重启干净 AgentServer 会话，确保 SESSION 账本与 run_id 全新
            self._ensure_connected(need_agent=True)
            with self._io_lock:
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

            for task_key in rec.tasks:
                if self._cancel_event.is_set():
                    rec.status = "cancelled"
                    rec.message = f"任务已在 {task_key} 前取消"
                    break

                entry, label = TASK_ENTRY_MAP[task_key]
                rec.current_task = f"{task_key} ({label})"
                rec.elapsed_seconds = round(time.monotonic() - t0, 1)

                with self._io_lock:
                    job = self._tasker.post_task(entry, base_override).wait()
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

            if rec.status == "running":
                rec.status = "failed" if rec.failed_task else "completed"
                if not rec.message:
                    rec.message = f"已完成 {len(rec.completed_tasks)}/{len(rec.tasks)} 个任务"

            rep_json = self.project_root / "runtime" / "last_report.json"
            rep_html = self.project_root / "runtime" / "last_report.html"
            if rep_json.exists():
                rec.report_path = str(rep_json)
                rec.report_summary = json.loads(rep_json.read_text(encoding="utf-8"))
            if rep_html.exists():
                rec.html_report_path = str(rep_html)
        except Exception as exc:
            logger.exception("MCP 异步任务执行异常")
            rec.status = "failed"
            rec.message = f"运行异常：{exc}"
        finally:
            rec.current_task = ""
            rec.finished_at = datetime.now().isoformat(timespec="seconds")
            rec.elapsed_seconds = round(time.monotonic() - t0, 1)

    def get_job_status(self, job_id: str | None = None) -> dict[str, Any]:
        with self._job_lock:
            target = self._jobs.get(job_id) if job_id else self._active_job
            if target is None:
                return {"found": False, "busy": False, "message": "尚无运行记录"}
            out = target.to_dict()
            out["found"] = True
            out["busy"] = self.is_busy()
            return out

    def cancel_job(self) -> dict[str, Any]:
        self._cancel_event.set()
        self._watcher_battle_stop.set()
        watcher_paused = False
        if self._watcher_in_battle:
            self._watcher_enabled = False
            watcher_paused = True
        try:
            STOP_FLAG_FILE.parent.mkdir(parents=True, exist_ok=True)
            STOP_FLAG_FILE.write_text("stop", encoding="utf-8")
        except Exception:
            pass
        if self._tasker is not None:
            try:
                self._tasker.post_stop().wait()
            except Exception:
                pass
        msg = "已下发任务停止与松手信号" + ("（已暂停守护接管）" if watcher_paused else "")
        return {"ok": True, "message": msg, "watcher_paused": watcher_paused}

    def get_last_report(self) -> dict[str, Any]:
        rep_json = self.project_root / "runtime" / "last_report.json"
        rep_html = self.project_root / "runtime" / "last_report.html"
        if not rep_json.exists():
            return {"found": False, "message": "尚未生成过战报"}
        return {
            "found": True,
            "json_path": str(rep_json),
            "html_path": str(rep_html) if rep_html.exists() else "",
            "report": json.loads(rep_json.read_text(encoding="utf-8")),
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

    def _get_warm_yolo_detector(self, model_path: str | None = None) -> Any:
        from agent.combat.yolo_detector import DEFAULT_MODEL_PATH, get_shared_yolo_detector

        target = str(Path(model_path) if model_path else DEFAULT_MODEL_PATH)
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
    def _hp_metrics(bgr: Any) -> tuple[bool, float, bool]:
        import numpy as np

        if not isinstance(bgr, np.ndarray) or bgr.ndim != 3 or bgr.shape[0] < 200 or bgr.shape[1] < 640:
            return False, 1.0, False
        # 双重护栏：顶部血条黄/绿像素 + 左上角战斗暂停键「||」青蓝高亮像素，杜绝把结算页金横幅误判成血条
        pc = bgr[16:54, 16:86]
        pb = pc[:, :, 0].astype(np.float32)
        pg = pc[:, :, 1].astype(np.float32)
        pr = pc[:, :, 2].astype(np.float32)
        pause_px = (pb > 155.0) & (pg > 120.0) & ((pb - pr) > 55.0)
        pause_visible = (float(np.count_nonzero(pause_px)) / float(pause_px.size)) >= 0.08

        hc = bgr[30:62, 115:520]
        b = hc[:, :, 0].astype(np.float32)
        g = hc[:, :, 1].astype(np.float32)
        r = hc[:, :, 2].astype(np.float32)
        hp_px = ((r > 170.0) | (g > 150.0)) & ((np.maximum(r, g) - b) > 55.0)
        hp_visible = pause_visible and ((float(np.count_nonzero(hp_px)) / float(hp_px.size)) >= 0.12)
        hp_ratio = 1.0
        if hp_visible:
            col_has = np.any(hp_px, axis=0)
            filled = np.nonzero(col_has)[0]
            if filled.size > 0:
                hp_ratio = max(0.0, min(1.0, float(filled[-1] + 1) / float(hc.shape[1])))
        bc = bgr[88:116, 90:630]
        bb = bc[:, :, 0].astype(np.float32)
        bg = bc[:, :, 1].astype(np.float32)
        br = bc[:, :, 2].astype(np.float32)
        boss_px = (br > 175.0) & ((br - bg) > 55.0) & ((br - bb) > 55.0)
        boss_active = pause_visible and ((float(np.count_nonzero(boss_px)) / float(boss_px.size)) >= 0.08)
        return hp_visible, round(hp_ratio, 3), boss_active

    @staticmethod
    def _write_telemetry(t_obj: Any) -> None:
        try:
            TELEMETRY_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = TELEMETRY_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(t_obj.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(TELEMETRY_FILE)
        except Exception:
            pass

    def _handle_mcp_revive_popup(
        self,
        items: list[dict[str, Any]],
        *,
        mode: str,
        allow_free_revive: bool,
        allow_40_revive: bool,
        paid_revives_used: int,
    ) -> str:
        """在 MCP 战斗循环中处理坠机复活弹窗（优先 VIP/免费复活 -> 可选双帧 40 钻护栏 -> 蓝 X 放弃）。"""
        has_revive = any("复活" in it["text"] and 440 <= it["box"][1] <= 880 for it in items)
        if not has_revive:
            return "none"

        if allow_free_revive:
            for it in items:
                x, y, _w, _h = it["box"]
                txt = it["text"].strip()
                if not (100 <= x <= 620 and 540 <= y <= 880):
                    continue
                if re.search(r"(免费复活|免广告|观看广告|看广告|^免费$)", txt):
                    if re.search(r"\d", txt) or any(k in txt for k in ("钻石", "购买", "充值")):
                        continue
                    cx, cy = it["center"]
                    self._controller.post_click(cx, cy).wait()
                    time.sleep(1.5)
                    return "free_revive"

        if allow_40_revive and paid_revives_used < 1:
            guard = AssetSafetyGuard(self._mcp_session, required_frames=2)
            frames: list[OfferFrame] = []
            for idx in range(2):
                if idx > 0:
                    time.sleep(0.35)
                ctx_items = self._run_ocr_boxes(roi=[120, 440, 480, 440])
                price_items = self._run_ocr_boxes(roi=[210, 585, 300, 145])
                if not ctx_items or not price_items:
                    frames = []
                    break
                min_conf = min(min(it["score"] for it in ctx_items), min(it["score"] for it in price_items))
                frames.append(
                    OfferFrame(
                        context_texts=tuple(it["text"] for it in ctx_items),
                        price_texts=tuple(it["text"] for it in price_items),
                        min_confidence=min_conf,
                    )
                )
            decision = guard.evaluate_purchase(
                frames,
                allowed_costs=[40],
                required_keywords=["复活"],
                min_confidence=0.90,
            )
            if decision.approved and decision.price is not None:
                self._controller.post_click(360, 658).wait()
                time.sleep(1.2)
                self._mcp_session.record_spend(f"{mode}_revive", decision.price, reason="MCP 战斗复活双帧确认通过")
                return "paid_revive"

        # 放弃复活：优先文字按钮，否则点击蓝 X (614, 558)
        for it in items:
            if 660 <= it["box"][1] <= 980 and re.search(r"放弃|取消|不复活", it["text"]):
                cx, cy = it["center"]
                self._controller.post_click(cx, cy).wait()
                time.sleep(1.0)
                return "declined"
        self._controller.post_click(614, 558).wait()
        time.sleep(1.0)
        return "declined"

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
        try:
            if STOP_FLAG_FILE.exists():
                STOP_FLAG_FILE.unlink()
        except Exception:
            pass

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
                    or STOP_FLAG_FILE.exists()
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

                if hp_ok:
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
                non_hp_streak += 1
                if (loop_ts - last_ocr_ts) < 0.65:
                    time.sleep(0.1)
                    continue
                last_ocr_ts = loop_ts

                items = self._run_ocr_boxes()
                merged = "".join(it["text"] for it in items)
                if combat_started:
                    revive_res = self._handle_mcp_revive_popup(
                        items,
                        mode=mode,
                        allow_free_revive=allow_free_revive,
                        allow_40_revive=allow_40_revive,
                        paid_revives_used=tel.paid_revives_used,
                    )
                    if revive_res != "none":
                        if revive_res == "free_revive":
                            tel.extra["free_revives_used"] = int(tel.extra.get("free_revives_used", 0)) + 1
                        elif revive_res == "paid_revive":
                            tel.paid_revives_used += 1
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
                    if non_hp_streak >= 3 and any(
                        k in merged for k in ("普通挑战", "超限挑战", "无尽排行", "闯关模式", "好友竞赛", "首页")
                    ):
                        tel.result = "returned_lobby"
                        tel.note = "已返回关卡大厅"
                        break

                    # 结算按钮：继续 / 确定 / 确认 / 领取（避免误点大厅右下角返回）
                    is_vic = any(k in merged for k in ("胜利", "过关", "通关", "挑战用时", "击败"))
                    is_def = any(k in merged for k in ("失败", "阵亡", "战败"))
                    is_settle_ctx = is_vic or is_def or any(k in merged for k in ("本次得分", "战斗结算", "竞赛结果", "奖励"))
                    settle_btn = next(
                        (
                            it
                            for it in items
                            if it["box"][1] >= 720
                            and (
                                it["text"].strip() in ("继续", "确定", "确认", "领取", "点击继续", "点击屏幕继续")
                                or (it["text"].strip() == "返回" and (is_settle_ctx or it["box"][0] <= 520))
                            )
                        ),
                        None,
                    )
                    if settle_btn is not None:
                        cx, cy = settle_btn["center"]
                        self._controller.post_click(cx, cy).wait()
                        time.sleep(1.0)
                        tel.result = "victory" if is_vic else ("defeat" if is_def else "settled")
                        tel.note = f"战斗结算（点击 {settle_btn['text']}）"
                        break

                    if non_hp_streak % 8 == 0:
                        self._controller.post_click(360, 1120).wait()
                        time.sleep(0.5)
                else:
                    # 开战前自动点掉「预设原晶失效 / 方案异常 -> 继续战斗」阻断弹窗（严格整词 + 按钮区 y>=680 + 最多 4 次）
                    if pre_confirm_clicks < 4 and any(k in merged for k in ("原晶失效", "方案异常", "失效原晶")):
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
                            for cit in c_items:
                                if cit["text"].strip() in ("确定", "确认"):
                                    self._controller.post_click(*cit["center"]).wait()
                                    time.sleep(1.2)
                                    break
                            break
        finally:
            drag.release_all()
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
    ) -> McpJobRecord:
        """在当前 Session 1 MCP 进程内以常驻热 GPU 模型秒启 30+ FPS YOLO 实时避弹战斗。"""
        with self._job_lock:
            if self.is_busy():
                assert self._active_job is not None
                raise RuntimeError(
                    f"已有任务 {self._active_job.job_id} 正在运行（{self._active_job.current_task}），"
                    "请先等待结束或调用 cancel_job。"
                )
            if self._watcher_in_battle:
                self._watcher_battle_stop.set()
            job_id = f"yolo_{datetime.now().strftime('%H%M%S')}_{uuid.uuid4().hex[:6]}"
            rec = McpJobRecord(
                job_id=job_id,
                tasks=["yolo_auto_combat"],
                status="queued",
                current_task=f"yolo_auto_combat ({mode})",
                started_at=datetime.now().isoformat(timespec="seconds"),
                diamond_budget=200 if allow_40_revive else 0,
            )
            self._active_job = rec
            self._jobs[job_id] = rec
            self._cancel_event.clear()

            t = threading.Thread(
                target=self._run_yolo_combat_worker,
                args=(rec, mode, float(timeout_seconds), bool(allow_free_revive), bool(allow_40_revive), float(target_fps), model_path),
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
            rec.completed_tasks.append("yolo_auto_combat")
            rec.status = "cancelled" if tel.result == "cancelled" else "completed"
            rec.message = (
                f"YOLO 自动战斗结束：{tel.result}（{tel.backend}, 平均 {tel.avg_fps} FPS, "
                f"推理 {tel.avg_infer_ms}ms, 识弹 {tel.bullets_detected_total}, 激光 {tel.lasers_detected_total}, "
                f"躲避 {tel.dodges_issued}）"
            )
        except Exception as exc:
            logger.exception("MCP 热模型 YOLO 自动战斗异常")
            rec.status = "failed"
            rec.failed_task = "yolo_auto_combat"
            rec.message = f"YOLO 战斗异常：{exc}"
        finally:
            rec.current_task = ""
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
        with self._watcher_lock:
            self._watcher_allow_free_revive = bool(allow_free_revive)
            self._watcher_allow_40_revive = bool(allow_40_revive)
            self._watcher_target_fps = max(10.0, min(60.0, float(target_fps)))
            self._watcher_poll_interval = max(0.25, min(5.0, float(poll_interval)))

            if enabled:
                self._watcher_stop_event.clear()
                self._watcher_battle_stop.clear()
                self._watcher_enabled = True
                if self._watcher_thread is None or not self._watcher_thread.is_alive():
                    t = threading.Thread(target=self._watcher_loop, name="mcp-combat-watcher", daemon=True)
                    self._watcher_thread = t
                    t.start()
            else:
                self._watcher_enabled = False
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

    def _watcher_loop(self) -> None:
        combat_streak = 0
        while not self._watcher_stop_event.is_set() and self._watcher_enabled:
            if self.is_busy():
                combat_streak = 0
                time.sleep(self._watcher_poll_interval)
                continue

            acquired = self._io_lock.acquire(blocking=False)
            if not acquired:
                time.sleep(0.15)
                continue

            try:
                if self.is_busy() or not self._watcher_enabled:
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
                    logger.info("进战自动接管守护：连续 2 帧检测到战斗 HUD，立刻接管实时避弹战斗")
                    self._watcher_in_battle = True
                    self._watcher_battle_stop.clear()
                    try:
                        if STOP_FLAG_FILE.exists():
                            STOP_FLAG_FILE.unlink()
                    except Exception:
                        pass
                    tel = self._run_mcp_yolo_battle_loop(
                        mode="auto_watcher",
                        timeout_seconds=360.0,
                        target_fps=self._watcher_target_fps,
                        allow_free_revive=self._watcher_allow_free_revive,
                        allow_40_revive=self._watcher_allow_40_revive,
                        initial_combat_started=True,
                        stop_predicate=lambda: (not self._watcher_enabled)
                        or self._watcher_battle_stop.is_set()
                        or self.is_busy(),
                    )
                    with self._watcher_lock:
                        self._watcher_battles_handled += 1
                        self._watcher_last_battle = tel.to_dict()
                        self._watcher_last_error = ""
                    combat_streak = 0
            except Exception as exc:
                with self._watcher_lock:
                    self._watcher_last_error = str(exc)
                logger.warning("进战自动接管守护轮询异常：%s", exc)
                combat_streak = 0
                time.sleep(1.5)
            finally:
                self._watcher_in_battle = False
                self._io_lock.release()

            time.sleep(self._watcher_poll_interval)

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

        self._require_idle_for_atomic()
        self._ensure_connected(need_agent=False)
        raw_dir = self.project_root / "runtime" / "combat_dataset" / "raw_frames"
        raw_dir.mkdir(parents=True, exist_ok=True)
        if clear_existing:
            for old in raw_dir.glob("*.jpg"):
                old.unlink()

        def hp_ok(bgr: Any) -> bool:
            if not isinstance(bgr, np.ndarray) or bgr.ndim != 3:
                return False
            crop = bgr[30:62, 115:520]
            b = crop[:, :, 0].astype(np.float32)
            g = crop[:, :, 1].astype(np.float32)
            r = crop[:, :, 2].astype(np.float32)
            px = ((r > 170) | (g > 150)) & ((np.maximum(r, g) - b) > 55)
            return (float(np.count_nonzero(px)) / float(px.size)) >= 0.12

        interval = 1.0 / max(2.0, min(30.0, float(fps)))
        prefix = datetime.now().strftime("%H%M%S")
        saved = 0
        non_hp = 0
        step = 0
        sprint_skipped = 0
        max_total_wait = float(seconds) + 80.0
        rec_start_ts: float | None = None
        with self._io_lock:
            drag = FingerDragController(self._controller)
            t0 = time.monotonic()
            try:
                while (time.monotonic() - t0) < max_total_wait:
                    if rec_start_ts is not None and (time.monotonic() - rec_start_ts) >= float(seconds):
                        break
                    step_t0 = time.monotonic()
                    self._controller.post_screencap().wait()
                    img = self._controller.cached_image
                    if hp_ok(img):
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


def create_mcp_server(runtime: LeitingMcpRuntime | None = None) -> Any:
    """构建标准 MCP Server（兼容 mcp 2.x/1.x，支持 streamable-http / stdio / sse，供 dsh 直接接入）。"""
    ServerCls, _McpImage = _import_mcp_classes()

    rt = runtime or LeitingMcpRuntime()
    rt.prewarm_yolo_async()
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
        payload, jpeg_bytes = rt.get_screen(with_ocr=True)
        merged = {"action_result": res, "screen": payload}
        return [
            TextContent(type="text", text=json.dumps(merged, ensure_ascii=False)),
            ImageContent(
                type="image",
                data=base64.b64encode(jpeg_bytes).decode("ascii"),
                mimeType="image/jpeg",
            ),
        ]

    @mcp.tool()
    def list_tasks() -> dict[str, Any]:
        """列出所有可执行的日常/扫荡/挑战任务、当前模拟器占用状态与默认 YOLO 模型状态。"""
        from agent.combat.yolo_detector import DEFAULT_MODEL_PATH

        return {
            "tasks": {k: {"entry": v[0], "label": v[1]} for k, v in TASK_ENTRY_MAP.items()},
            "presets": {
                "daily_full": [
                    "startup_and_home",
                    "daily_shop_explore",
                    "daily_stamina_friends",
                    "daily_treasure_hunt",
                    "warehouse_maintain",
                    "sweep_hero_and_levels",
                    "sweep_events_and_boss",
                    "team_daily",
                    "challenge_overlimit",
                    "challenge_endless",
                    "challenge_cruise",
                    "daily_mail_and_rewards",
                    "session_report",
                ],
                "quick_daily": [
                    "startup_and_home",
                    "daily_stamina_friends",
                    "sweep_hero_and_levels",
                    "sweep_events_and_boss",
                    "challenge_endless",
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
    def start_task(
        task_names: list[str],
        diamond_budget: int = 5000,
        vip_no_ads: bool = True,
        pipeline_overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """异步启动一个或多个游戏自动化任务（立刻返回 job_id，不会超时）。
        例如 task_names=["startup_and_home", "sweep_events_and_boss", "challenge_endless"]。
        """
        rec = rt.start_tasks(
            task_names,
            diamond_budget=diamond_budget,
            vip_no_ads=vip_no_ads,
            pipeline_overrides=pipeline_overrides,
        )
        return rec.to_dict()

    @mcp.tool()
    def get_job_status(job_id: str | None = None) -> dict[str, Any]:
        """查询当前或指定异步任务的运行进度、耗时、完成明细与审计战报。"""
        return rt.get_job_status(job_id)

    @mcp.tool()
    def cancel_job() -> dict[str, Any]:
        """立刻安全中止当前正在运行的任务或 YOLO 自动战斗，松开所有触控并释放模拟器锁。"""
        return rt.cancel_job()

    @mcp.tool(structured_output=False)
    def get_screen(
        with_ocr: bool = True,
        return_image: bool = True,
        save_path: str | None = None,
    ) -> list[Any]:
        """实时截取 MuMu 12 游戏画面，返回顶部资源（体力/金币/钻石）、全屏 OCR 坐标与画面图像，用于看屏排障或玩新活动。"""
        from mcp.types import ImageContent, TextContent

        payload, jpeg_bytes = rt.get_screen(with_ocr=with_ocr, save_path=save_path)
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
    def tap(
        x: int,
        y: int,
        wait_ms: int = 800,
        allow_diamond_spend: bool = False,
        return_screen: bool = False,
    ) -> list[Any]:
        """点击 720x1280 逻辑坐标系中的 (x, y)。默认开启防误扣钻护栏；传 return_screen=True 可一步拿回点击后的新画面与 OCR。"""
        res = rt.tap(x, y, wait_ms=wait_ms, allow_diamond_spend=allow_diamond_spend)
        return _format_action_result(res, return_screen=return_screen)

    @mcp.tool(structured_output=False)
    def swipe(
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration_ms: int = 400,
        wait_ms: int = 800,
        return_screen: bool = False,
    ) -> list[Any]:
        """在 720x1280 逻辑坐标系中滑动屏幕；传 return_screen=True 可直接返回滑动后的画面与 OCR。"""
        res = rt.swipe(x1, y1, x2, y2, duration_ms=duration_ms, wait_ms=wait_ms)
        return _format_action_result(res, return_screen=return_screen)

    @mcp.tool(structured_output=False)
    def click_text(
        pattern: str,
        roi: list[int] | None = None,
        wait_ms: int = 1000,
        allow_diamond_spend: bool = False,
        return_screen: bool = False,
    ) -> list[Any]:
        """按正则在屏幕上查找文字并点击其中心点（可选 roi=[x,y,w,h]）。默认开启防误扣钻护栏；传 return_screen=True 可一步返回新画面。"""
        res = rt.click_text(pattern, roi=roi, wait_ms=wait_ms, allow_diamond_spend=allow_diamond_spend)
        return _format_action_result(res, return_screen=return_screen)

    @mcp.tool(structured_output=False)
    def dismiss_popups(
        max_clicks: int = 4,
        return_screen: bool = False,
    ) -> list[Any]:
        """受防误扣钻护栏保护，自动连续点掉「我知道了 / 稍后参与 / 恭喜获得 / 继续战斗 / 领取」等无风险弹窗；遇到扣钻付费框立刻停手。"""
        res = rt.dismiss_popups(max_clicks=max_clicks)
        return _format_action_result(res, return_screen=return_screen)

    @mcp.tool()
    def ensure_home() -> dict[str, Any]:
        """自动清理常见弹窗并安全返回游戏首页。"""
        return rt.ensure_home()

    @mcp.tool()
    def get_last_report() -> dict[str, Any]:
        """获取最近一次运行的完整实效审计战报 JSON、资源净变化与 HTML 报告路径。"""
        return rt.get_last_report()

    @mcp.tool()
    def start_yolo_combat(
        mode: str = "standalone_yolo",
        timeout_seconds: float = 300.0,
        allow_free_revive: bool = True,
        allow_40_revive: bool = False,
        target_fps: float = 30.0,
        model_path: str | None = None,
    ) -> dict[str, Any]:
        """启动本地 GPU（RTX 5060 Ti）YOLO11n 弹幕识别与多点拖拽实时避弹自动战斗（常驻热模型 <50ms 秒启，支持优先免费复活与自动处理继续战斗弹窗）。"""
        rec = rt.start_yolo_combat(
            mode=mode,
            timeout_seconds=float(timeout_seconds),
            allow_free_revive=bool(allow_free_revive),
            allow_40_revive=bool(allow_40_revive),
            target_fps=float(target_fps),
            model_path=model_path,
        )
        return rec.to_dict()

    @mcp.tool()
    def set_auto_combat_watcher(
        enabled: bool,
        allow_free_revive: bool = True,
        allow_40_revive: bool = False,
        target_fps: float = 30.0,
        poll_interval: float = 0.6,
    ) -> dict[str, Any]:
        """开启或关闭「进战自动接管」守护模式：只要检测到进入任意战斗（无论是 AI 点进、手动点进还是新活动关卡），自动用热模型接管躲弹幕并在战后松手返还控制权。"""
        return rt.set_auto_combat_watcher(
            bool(enabled),
            allow_free_revive=bool(allow_free_revive),
            allow_40_revive=bool(allow_40_revive),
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
    def record_combat_frames(
        seconds: float = 40.0,
        fps: float = 12.0,
        clear_existing: bool = False,
        gentle_steer: bool = True,
    ) -> dict[str, Any]:
        """在战斗界面以高帧率（mumu_ipc 无损彩色）录制有效战斗帧至 runtime/combat_dataset/raw_frames，用于增量训练 YOLO 模型。"""
        return rt.record_combat_frames(
            seconds=seconds,
            fps=fps,
            clear_existing=clear_existing,
            gentle_steer=gentle_steer,
        )

    return mcp


def build_http_app(mcp_server: Any, *, bearer_token: str = "") -> Any:
    """包装 Streamable HTTP ASGI 应用：提供 `/health` 探针与可选 Bearer Token 鉴权（供 dsh 挂载）。"""
    inner = mcp_server.streamable_http_app()
    expected = (bearer_token or "").strip()

    async def asgi_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            path = scope.get("path", "")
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
                headers = {k.lower(): v.decode("latin1") for k, v in scope.get("headers", [])}
                auth = headers.get(b"authorization", "")
                if auth != f"Bearer {expected}":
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

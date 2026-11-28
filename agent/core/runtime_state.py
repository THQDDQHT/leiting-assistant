from __future__ import annotations

import json
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

# 终态严重度：用于防止流程末尾的通用 task_completed 覆盖更精确的 skipped/incomplete/warning/failed
_STATUS_PRIORITY = {
    "running": 0,
    "completed": 1,
    "skipped": 2,
    "incomplete": 3,
    "warning": 4,
    "failed": 5,
}


@dataclass
class SpendRecord:
    timestamp: str
    action_kind: str
    amount: int
    reason: str


@dataclass
class TaskResultRecord:
    task_name: str
    status: str  # running | completed | skipped | incomplete | warning | failed
    message: str = ""
    label: str = ""
    started_at: str = ""
    updated_at: str = ""
    elapsed_seconds: Optional[float] = None
    metrics: dict[str, Any] = field(default_factory=dict)
    resources_before: Optional[dict[str, int | None]] = None
    resources_after: Optional[dict[str, int | None]] = None
    before_image: str = ""
    evidence_image: str = ""
    after_image: str = ""


@dataclass
class SessionConfig:
    vip_no_ads: bool = True
    diamond_budget: int = 5000
    webhook_url: str = ""
    combat_mode: str = "yolo_dodge"  # yolo_dodge | classic_sweep


class RuntimeSession:
    """单次 Agent 进程的线程安全会话状态：配置、钻石账本、资源前后对照与可视审计战报。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.run_id: str = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.started_at: str = datetime.now().isoformat(timespec="seconds")
        self.config: SessionConfig = SessionConfig()
        self.spend_records: list[SpendRecord] = []
        self.task_results: dict[str, TaskResultRecord] = {}
        self._task_start_monotonic: dict[str, float] = {}
        self.resources_before: Optional[dict[str, int | None]] = None
        self.resources_after: Optional[dict[str, int | None]] = None
        self.notes: list[str] = []

    def reset(self) -> None:
        with self._lock:
            self.run_id = datetime.now().strftime("%Y%m%d_%H%M%S")
            self.started_at = datetime.now().isoformat(timespec="seconds")
            self.config = SessionConfig()
            self.spend_records.clear()
            self.task_results.clear()
            self._task_start_monotonic.clear()
            self.resources_before = None
            self.resources_after = None
            self.notes.clear()

    def update_config(
        self,
        *,
        vip_no_ads: Optional[bool] = None,
        diamond_budget: Optional[int] = None,
        webhook_url: Optional[str] = None,
        combat_mode: Optional[str] = None,
    ) -> SessionConfig:
        with self._lock:
            if vip_no_ads is not None:
                self.config.vip_no_ads = bool(vip_no_ads)
            if diamond_budget is not None:
                self.config.diamond_budget = max(0, int(diamond_budget))
            if webhook_url is not None:
                self.config.webhook_url = str(webhook_url).strip()
            if combat_mode is not None:
                mode_norm = str(combat_mode).strip()
                if mode_norm in ("yolo_dodge", "classic_sweep"):
                    self.config.combat_mode = mode_norm
            return SessionConfig(**asdict(self.config))

    @property
    def diamonds_spent(self) -> int:
        with self._lock:
            return sum(r.amount for r in self.spend_records)

    @property
    def diamonds_remaining_budget(self) -> int:
        with self._lock:
            return max(0, self.config.diamond_budget - self.diamonds_spent)

    def can_spend(self, amount: int) -> bool:
        if amount < 0:
            return False
        with self._lock:
            return (self.diamonds_spent + amount) <= self.config.diamond_budget

    def record_spend(self, action_kind: str, amount: int, reason: str = "") -> SpendRecord:
        if amount < 0:
            raise ValueError(f"支出金额不能为负数: {amount}")
        with self._lock:
            if (self.diamonds_spent + amount) > self.config.diamond_budget:
                raise RuntimeError(
                    f"钻石支出超预算：本次 {amount}，已花 {self.diamonds_spent}，"
                    f"预算上限 {self.config.diamond_budget}"
                )
            record = SpendRecord(
                timestamp=datetime.now().isoformat(timespec="seconds"),
                action_kind=action_kind,
                amount=int(amount),
                reason=reason,
            )
            self.spend_records.append(record)
            return record

    def start_task(
        self,
        task_name: str,
        *,
        label: str = "",
        resources: Optional[dict[str, int | None]] = None,
        before_image: str = "",
    ) -> TaskResultRecord:
        with self._lock:
            now_iso = datetime.now().isoformat(timespec="seconds")
            self._task_start_monotonic[task_name] = time.monotonic()
            item = TaskResultRecord(
                task_name=task_name,
                status="running",
                label=label or task_name,
                started_at=now_iso,
                updated_at=now_iso,
                resources_before=dict(resources) if resources else None,
                before_image=before_image,
            )
            self.task_results[task_name] = item
            if resources and any(v is not None for v in resources.values()):
                if self.resources_before is None:
                    self.resources_before = dict(resources)
            return item

    def update_task_evidence(
        self,
        task_name: str,
        *,
        metrics: Optional[dict[str, Any]] = None,
        status: Optional[str] = None,
        message: Optional[str] = None,
        evidence_image: str = "",
    ) -> TaskResultRecord:
        with self._lock:
            item = self.task_results.get(task_name)
            if item is None:
                item = TaskResultRecord(
                    task_name=task_name,
                    status=status or "running",
                    label=task_name,
                    started_at=datetime.now().isoformat(timespec="seconds"),
                )
                self.task_results[task_name] = item
            if metrics:
                item.metrics.update(metrics)
            if status:
                item.status = status
            if message:
                item.message = message
            if evidence_image:
                item.evidence_image = evidence_image
            item.updated_at = datetime.now().isoformat(timespec="seconds")
            return item

    def record_task(
        self,
        task_name: str,
        status: str,
        message: str = "",
        *,
        label: str = "",
        metrics: Optional[dict[str, Any]] = None,
        resources_after: Optional[dict[str, int | None]] = None,
        after_image: str = "",
        preserve_more_specific: bool = False,
    ) -> TaskResultRecord:
        with self._lock:
            now_iso = datetime.now().isoformat(timespec="seconds")
            prev = self.task_results.get(task_name)
            if prev is None:
                item = TaskResultRecord(
                    task_name=task_name,
                    status=status,
                    message=message,
                    label=label or task_name,
                    started_at=now_iso,
                    updated_at=now_iso,
                    metrics=dict(metrics or {}),
                    resources_after=dict(resources_after) if resources_after else None,
                    after_image=after_image,
                )
            else:
                final_status = status
                if preserve_more_specific and _STATUS_PRIORITY.get(prev.status, 0) > _STATUS_PRIORITY.get(status, 0):
                    final_status = prev.status
                final_message = message if message else prev.message
                if preserve_more_specific and prev.message and not message:
                    final_message = prev.message
                merged_metrics = dict(prev.metrics)
                if metrics:
                    merged_metrics.update(metrics)
                t0 = self._task_start_monotonic.get(task_name)
                elapsed = round(time.monotonic() - t0, 1) if t0 is not None else prev.elapsed_seconds
                item = TaskResultRecord(
                    task_name=task_name,
                    status=final_status,
                    message=final_message,
                    label=label or prev.label or task_name,
                    started_at=prev.started_at or now_iso,
                    updated_at=now_iso,
                    elapsed_seconds=elapsed,
                    metrics=merged_metrics,
                    resources_before=prev.resources_before,
                    resources_after=dict(resources_after) if resources_after else prev.resources_after,
                    before_image=prev.before_image,
                    evidence_image=prev.evidence_image,
                    after_image=after_image or prev.after_image,
                )

            if resources_after and any(v is not None for v in resources_after.values()):
                self.resources_after = dict(resources_after)
                if self.resources_before is None:
                    self.resources_before = dict(resources_after)

            self.task_results[task_name] = item
            return item

    def add_note(self, text: str) -> None:
        with self._lock:
            self.notes.append(f"[{datetime.now().strftime('%H:%M:%S')}] {text}")

    def build_summary_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "run_id": self.run_id,
                "started_at": self.started_at,
                "finished_at": datetime.now().isoformat(timespec="seconds"),
                "config": {
                    "vip_no_ads": self.config.vip_no_ads,
                    "diamond_budget": self.config.diamond_budget,
                    "webhook_configured": bool(self.config.webhook_url),
                },
                "resources_before": self.resources_before,
                "resources_after": self.resources_after,
                "diamonds_spent": self.diamonds_spent,
                "diamonds_remaining_budget": self.diamonds_remaining_budget,
                "spend_records": [asdict(r) for r in self.spend_records],
                "tasks": [asdict(t) for t in self.task_results.values()],
                "notes": list(self.notes),
            }

    def format_markdown_summary(self) -> str:
        summary = self.build_summary_dict()
        lines = [
            f"### 雷霆战机助手运行战报 ({summary['finished_at']})",
            f"- 钻石消耗：`{summary['diamonds_spent']}` / 预算 `{summary['config']['diamond_budget']}`",
        ]
        if summary["tasks"]:
            lines.append("- 任务实效：")
            for task in summary["tasks"]:
                extra = f" — {task['message']}" if task["message"] else ""
                metrics = task.get("metrics") or {}
                m_str = (
                    " [" + ", ".join(f"{k}={v}" for k, v in metrics.items()) + "]"
                    if metrics
                    else ""
                )
                lines.append(f"  - `{task['task_name']}`: **{task['status']}**{m_str}{extra}")
        if summary["spend_records"]:
            lines.append("- 扣钻明细：")
            for item in summary["spend_records"]:
                lines.append(
                    f"  - {item['timestamp']} `{item['action_kind']}` -{item['amount']} 钻 ({item['reason']})"
                )
        if summary["notes"]:
            lines.append("- 备注：")
            for note in summary["notes"][-12:]:
                lines.append(f"  - {note}")
        return "\n".join(lines)

    def save_report(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        summary = self.build_summary_dict()
        target.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return target


# 全局会话单例（AgentServer 进程生命周期内共享）
SESSION = RuntimeSession()

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from uuid import uuid4

from agent.core.spend_ledger import SharedSpendLedger, SpendRecord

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

    def __init__(
        self, *, run_id: str | None = None, ledger_path: Path | None = None, diamond_budget: int = 5000
    ) -> None:
        self._lock = threading.RLock()
        self.checkpoint_path: Path | None = None
        self.run_id = run_id or datetime.now().strftime("%Y%m%d_%H%M%S")
        self.started_at: str = datetime.now().isoformat(timespec="seconds")
        self.ledger = SharedSpendLedger(ledger_path, diamond_budget) if ledger_path is not None else None
        self.config = SessionConfig(diamond_budget=self.ledger.budget if self.ledger else diamond_budget)
        self._spend_records: list[SpendRecord] = []
        self._battle_id = ""
        self.task_results: dict[str, TaskResultRecord] = {}
        self._task_start_monotonic: dict[str, float] = {}
        self._task_params: dict[str, dict[str, Any]] = {}
        self.resources_before: Optional[dict[str, int | None]] = None
        self.resources_after: Optional[dict[str, int | None]] = None
        self.notes: list[str] = []

    def reset(self) -> None:
        with self._lock:
            if not self.ledger:
                self.run_id = datetime.now().strftime("%Y%m%d_%H%M%S")
            self.started_at = datetime.now().isoformat(timespec="seconds")
            self.config = SessionConfig(diamond_budget=self.ledger.budget) if self.ledger else SessionConfig()
            self._spend_records.clear()
            self._battle_id = ""
            self.task_results.clear()
            self._task_start_monotonic.clear()
            self._task_params.clear()
            self.resources_before = None
            self.resources_after = None
            self.notes.clear()

    def update_config(
        self,
        *,
        vip_no_ads: Optional[bool] = None,
        diamond_budget: Optional[int] = None,
        diamond_budget_cap: Optional[int] = None,
        webhook_url: Optional[str] = None,
        combat_mode: Optional[str] = None,
    ) -> SessionConfig:
        with self._lock:
            if vip_no_ads is not None:
                self.config.vip_no_ads = bool(vip_no_ads)
            if diamond_budget is not None and self.ledger is None:
                self.config.diamond_budget = max(0, int(diamond_budget))
            if diamond_budget_cap is not None and self.ledger is None:
                self.config.diamond_budget = min(self.config.diamond_budget, max(0, int(diamond_budget_cap)))
            if webhook_url is not None:
                self.config.webhook_url = str(webhook_url).strip()
            if combat_mode is not None:
                mode_norm = str(combat_mode).strip()
                if mode_norm in ("yolo_dodge", "classic_sweep"):
                    self.config.combat_mode = mode_norm
            return SessionConfig(**asdict(self.config))

    @property
    def spend_records(self) -> list[SpendRecord]:
        with self._lock:
            return self.ledger.records() if self.ledger else list(self._spend_records)

    @property
    def diamonds_spent(self) -> int:
        with self._lock:
            return sum(r.amount for r in self.spend_records)

    @property
    def diamonds_remaining_budget(self) -> int:
        with self._lock:
            return max(0, self.config.diamond_budget - self.diamonds_spent)

    def allows_spend(self, action_kind: str) -> bool:
        """Daily runs share one budget for the explicitly enabled game purchases."""
        if not self.run_id.startswith("daily_stamina_"):
            return True
        if action_kind in {
            "stamina",
            "treasure_wheel",
            "boss_sweep",
            "boss_single",
            "overlimit_max",
            "deep_space_cruise_revive",
        }:
            return True
        if action_kind.startswith("overlimit_max_"):
            return True
        if action_kind.startswith("overlimit_") and action_kind.endswith("_revive"):
            return True
        return False

    def can_spend(self, amount: int) -> bool:
        if amount < 0:
            return False
        with self._lock:
            return (self.diamonds_spent + amount) <= self.config.diamond_budget

    def record_spend(self, action_kind: str, amount: int, reason: str = "") -> SpendRecord:
        record = self.reserve_spend(action_kind, amount, reason)
        self.resolve_spend(record, clicked=True)
        return record

    def reserve_spend(
        self, action_kind: str, amount: int, reason: str = "", *, max_revives: int | None = None
    ) -> SpendRecord:
        if amount < 0:
            raise ValueError(f"支出金额不能为负数: {amount}")
        if not self.allows_spend(action_kind):
            raise RuntimeError(f"本轮钻石仅限购买体力、转盘、BOSS 扫荡、超限模式与巡航复活，已跳过 {action_kind}")
        record = SpendRecord(
            timestamp=datetime.now().isoformat(timespec="seconds"),
            action_kind=action_kind,
            amount=int(amount),
            reason=reason,
            reservation_id=uuid4().hex,
            status="pending",
        )
        with self._lock:
            if self.ledger:
                self.ledger.reserve(record, max_revives)
                return record
            if not self.can_spend(amount):
                raise RuntimeError(
                    f"钻石支出超预算：本次 {amount}，已花 {self.diamonds_spent}，"
                    f"预算上限 {self.config.diamond_budget}"
                )
            if any(item.status == "pending" for item in self._spend_records):
                raise RuntimeError("上一笔扣钻待核实")
            if max_revives is not None:
                if self.paid_revives_used >= max_revives:
                    raise RuntimeError(f"本局已达 {max_revives} 次付费复活上限")
                self._battle_id = self._battle_id or uuid4().hex
                record.battle_id = self._battle_id
            self._spend_records.append(record)
            return record

    def resolve_spend(self, record: SpendRecord, *, clicked: bool) -> None:
        with self._lock:
            if self.ledger:
                self.ledger.resolve(record.reservation_id, clicked=clicked)
            elif not clicked:
                if record in self._spend_records:
                    self._spend_records.remove(record)
            if clicked:
                record.status = "confirmed"
            else:
                record.status = "cancelled"

    def reconcile_spend(self, record: SpendRecord, actual_amount: int, reason: str | None = None) -> None:
        actual = int(actual_amount)
        if actual < 0:
            raise ValueError(f"实扣金额不能为负数: {actual}")
        if actual > record.amount:
            raise ValueError(f"实扣金额 {actual} 超过预留金额 {record.amount}")
        with self._lock:
            if self.ledger:
                outcome = self.ledger.reconcile(record.reservation_id, actual, reason)
                if outcome is not None:
                    record.amount, record.status = outcome
                    if reason is not None and record.status == "confirmed":
                        record.reason = reason
                return
            if actual == 0:
                if record in self._spend_records and record.status == "pending":
                    self._spend_records.remove(record)
                    record.amount = 0
                    record.status = "cancelled"
                return
            record.amount = actual
            if reason is not None:
                record.reason = reason
            record.status = "confirmed"

    def reconcile_pending_by_id(
        self, reservation_id: str, actual_amount: int, reason: str | None = None
    ) -> tuple[int, str] | None:
        with self._lock:
            if self.ledger:
                return self.ledger.reconcile(reservation_id, actual_amount, reason)
            target = next((r for r in self._spend_records if r.reservation_id == reservation_id), None)
            if target is None:
                return None
            self.reconcile_spend(target, actual_amount, reason)
            return target.amount, target.status

    @property
    def diamonds_reserved(self) -> int:
        with self._lock:
            if self.ledger:
                return sum(int(r.amount) for r in self.ledger.pending_records())
            return sum(r.amount for r in self._spend_records if r.status == "pending")

    @property
    def has_pending_spend(self) -> bool:
        with self._lock:
            if self.ledger:
                return bool(self.ledger.pending_records())
            return any(r.status == "pending" for r in self._spend_records)

    @property
    def paid_revives_used(self) -> int:
        with self._lock:
            if self.ledger:
                return self.ledger.paid_revives()
            return sum(1 for record in self._spend_records if self._battle_id and record.battle_id == self._battle_id)

    def finish_battle(self) -> None:
        with self._lock:
            if self.ledger:
                self.ledger.finish_battle()
            self._battle_id = ""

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
            self._checkpoint()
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
            self._checkpoint()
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
            self._checkpoint()
            return item

    def set_task_params(self, task_name: str, params: dict[str, Any]) -> None:
        if not task_name or not isinstance(params, dict):
            return
        with self._lock:
            bucket = self._task_params.setdefault(task_name, {})
            bucket.update(params)

    def consume_task_params(self, task_name: str) -> dict[str, Any]:
        with self._lock:
            return dict(self._task_params.pop(task_name, {}))

    def add_note(self, text: str) -> None:
        with self._lock:
            self.notes.append(f"[{datetime.now().strftime('%H:%M:%S')}] {text}")
            self._checkpoint()

    def _checkpoint(self) -> None:
        if self.checkpoint_path is None:
            return
        temporary = self.checkpoint_path.with_name(
            f"{self.checkpoint_path.name}.tmp.{os.getpid()}.{threading.get_ident()}"
        )
        try:
            self.save_report(temporary)
            for attempt in range(3):
                try:
                    temporary.replace(self.checkpoint_path)
                    return
                except OSError:
                    if attempt == 2:
                        break
                    time.sleep(0.04)
        except OSError:
            pass
        finally:
            try:
                if temporary.exists():
                    temporary.unlink()
            except OSError:
                pass

    def build_summary_dict(self) -> dict[str, Any]:
        with self._lock:
            spend_records = self.spend_records
            spent = sum(record.amount for record in spend_records if record.status == "confirmed")
            pending = sum(record.amount for record in spend_records if record.status == "pending")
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
                "diamonds_spent": spent,
                "diamonds_pending": pending,
                "diamonds_remaining_budget": max(0, self.config.diamond_budget - spent - pending),
                "spend_records": [asdict(r) for r in spend_records],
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
_ledger_path = os.environ.get("LEITING_RUN_LEDGER")
SESSION = RuntimeSession(
    run_id=os.environ.get("LEITING_RUN_ID"),
    ledger_path=Path(_ledger_path) if _ledger_path else None,
    diamond_budget=int(os.environ.get("LEITING_RUN_DIAMOND_BUDGET", "5000")),
)
if checkpoint := os.environ.get("LEITING_JOB_CHECKPOINT"):
    SESSION.checkpoint_path = Path(checkpoint)

from __future__ import annotations

import difflib
import json
import logging
import re
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

from agent.actions.combat_pilot import PilotConfig, run_single_battle
from agent.actions.guarded_purchase import execute_guarded_purchase
from agent.actions.session_reporter import capture_task_evidence_image
from agent.actions.sweep_planner import _collect_ocr_boxes, is_orange_button_active_bgr
from agent.core.ocr_utils import parse_progress_fraction
from agent.core.runtime_state import SESSION
from agent.core.stop import stop_requested
from agent.core.ui_guards import get_controller, is_modal_safe_to_confirm, screen_has_spend_risk
from agent.recognitions.diamond_price_reco import ocr_region_texts

logger = logging.getLogger(__name__)

# 四星座超限空间站精确配置（720x1280 实测：F3_overlimit_stations_720x1280.png）
# key -> (显示名, OCR 容错正则, 点击中心, 进度条「完成挑战: X/12」ROI)
OVERLIMIT_STATIONS: dict[str, tuple[str, str, tuple[int, int], list[int]]] = {
    "draco": ("天龙座", "天龙座", (200, 440), [85, 490, 260, 65]),
    "cygnus": ("白鸟座", "白[鸟乌]座", (535, 600), [430, 650, 260, 65]),
    "pegasus": ("天马座", "天[马乌]座", (200, 880), [85, 930, 260, 65]),
    "andromeda": ("仙女座", "仙女座", (535, 1020), [430, 1070, 260, 65]),
}

BOARD_DISPLAY_NAMES = {k: v[0] for k, v in OVERLIMIT_STATIONS.items()}
TIME_LOCK_KEYWORDS = ("开启时间", "未开启", "暂未开放", "尚未开启", "解锁时间")
DEFAULT_BREAKER_PATH = Path(__file__).resolve().parents[2] / "runtime" / "overlimit_breaker.json"
_SEASON_DATE_RE = re.compile(
    r"(\d{1,2}\s*月\s*\d{1,2}\s*日)\s*[-—–~至]+\s*(\d{1,2}\s*月\s*\d{1,2}\s*日)"
)
_STAGE_STATUS_NOISE_RE = re.compile(
    r"(超限通关|普通通关|挑战目标|未完成挑战|已完成挑战|完成挑战|未通关|挑战成功|挑战失败|"
    r"未完成|已完成|未挑战|未开启|已开启|申普通通|普通通|普通|超限|[-—:：·\s]+)"
)


def normalize_stage_key(raw: str) -> str:
    """清洗超限关卡标题中的状态词与空白噪声，保证熔断账本与右墙去重键稳定一致。"""
    text = unicodedata.normalize("NFKC", raw or "")
    cleaned = _STAGE_STATUS_NOISE_RE.sub("", text)
    return cleaned.strip()


def parse_overlimit_season_dates(texts: Sequence[str]) -> tuple[str, str, str]:
    """解析超限总览页顶部的赛季范围（如『活动时间: 11月23日 - 12月08日』）。"""
    merged = unicodedata.normalize("NFKC", "".join(t.strip() for t in texts if t))
    m = _SEASON_DATE_RE.search(merged)
    if not m:
        return "", "", ""
    start_d = re.sub(r"\s+", "", m.group(1))
    end_d = re.sub(r"\s+", "", m.group(2))
    return f"{start_d}-{end_d}", start_d, end_d


class OverlimitBreakerLedger:
    """按赛季持久化记录每个星座小关的满配连败次数，达到阈值后熔断转为仅 0 钻免费试打。"""

    def __init__(self, path: Path | None = None, *, max_paid_defeats: int = 2):
        self.path = Path(path) if path is not None else DEFAULT_BREAKER_PATH
        self.max_paid_defeats = max(1, int(max_paid_defeats))
        self.data: dict[str, Any] = {
            "season_id": "",
            "start_date": "",
            "end_date": "",
            "updated_at": "",
            "board_max_slots": {},
            "stages": {},
        }
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                self.data.update(loaded)
                if not isinstance(self.data.get("stages"), dict):
                    self.data["stages"] = {}
                if not isinstance(self.data.get("board_max_slots"), dict):
                    self.data["board_max_slots"] = {}
                self._deduplicate_stages()
        except Exception as exc:
            logger.warning("读取超限止损账本失败，将重新初始化 (%s): %s", self.path, exc)

    def _deduplicate_stages(self) -> None:
        """自动清洗并合并因历史 OCR 状态后缀（如『未完成挑战』）劈裂的同关记录。"""
        raw_stages = self.data.get("stages") or {}
        merged: dict[str, dict[str, Any]] = {}
        for old_key, rec in raw_stages.items():
            if not isinstance(rec, dict):
                continue
            board = str(rec.get("board") or (old_key.split(":", 1)[0] if ":" in old_key else ""))
            raw_stage = str(rec.get("stage_key") or (old_key.split(":", 1)[1] if ":" in old_key else old_key))
            norm = normalize_stage_key(raw_stage) or re.sub(r"\s+", "", raw_stage)
            canon_key = f"{board}:{norm}"
            existing = merged.get(canon_key)
            if existing is None:
                item = dict(rec)
                item["board"] = board
                item["stage_key"] = norm
                item["paid_defeats"] = int(item.get("paid_defeats", 0))
                item["cleared"] = bool(item.get("cleared", False))
                item["circuit_broken"] = (
                    (not item["cleared"]) and item["paid_defeats"] >= self.max_paid_defeats
                )
                merged[canon_key] = item
            else:
                existing["paid_defeats"] = max(
                    int(existing.get("paid_defeats", 0)),
                    int(rec.get("paid_defeats", 0)),
                )
                existing["cleared"] = bool(existing.get("cleared")) or bool(rec.get("cleared"))
                existing["circuit_broken"] = (
                    (not existing["cleared"]) and existing["paid_defeats"] >= self.max_paid_defeats
                )
                existing["last_try_date"] = max(
                    str(existing.get("last_try_date") or ""),
                    str(rec.get("last_try_date") or ""),
                )
                existing["last_free_try_date"] = max(
                    str(existing.get("last_free_try_date") or ""),
                    str(rec.get("last_free_try_date") or ""),
                )
        self.data["stages"] = merged

    def save(self) -> None:
        self.data["updated_at"] = datetime.now().isoformat(timespec="seconds")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(self.data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(self.path)

    def sync_season(
        self,
        season_info: tuple[str, str, str],
        board_slots: dict[str, int] | None = None,
    ) -> bool:
        """检测是否跨入新一期超限（起止日期双变，或多站点进度同时归零回退），新赛季自动清空熔断记录。"""
        season_id, start_d, end_d = season_info
        old_start = str(self.data.get("start_date") or "")
        old_end = str(self.data.get("end_date") or "")
        reset = False

        if start_d and end_d and old_start and old_end:
            # 仅当起止日期双双变化时判定为真换期，避免单字 OCR 抖动误清账本
            if start_d != old_start and end_d != old_end:
                reset = True
        elif board_slots and self.data.get("board_max_slots"):
            prev_max = self.data["board_max_slots"]
            dropped_boards = sum(
                1
                for b, cur in board_slots.items()
                if isinstance(prev_max.get(b), int) and prev_max[b] - cur >= 3
            )
            if dropped_boards >= 2:
                reset = True

        if reset:
            logger.info(
                "检测到新一期超限赛季 (%s -> %s)，自动重置上期止损熔断记录",
                self.data.get("season_id") or "unknown",
                season_id or "progress_reset",
            )
            self.data["stages"] = {}
            self.data["board_max_slots"] = {}
            self.data["season_id"] = season_id
            self.data["start_date"] = start_d
            self.data["end_date"] = end_d
        else:
            if season_id and not self.data.get("season_id"):
                self.data["season_id"] = season_id
                self.data["start_date"] = start_d
                self.data["end_date"] = end_d

        if board_slots:
            bmax = self.data.setdefault("board_max_slots", {})
            for b, cur in board_slots.items():
                bmax[b] = max(int(bmax.get(b, 0)), int(cur))

        self.save()
        return reset

    def _resolve_entry_key(self, board: str, stage_key: str) -> str:
        norm = normalize_stage_key(stage_key) or re.sub(r"\s+", "", stage_key or "")
        exact = f"{board}:{norm}"
        stages: dict[str, Any] = self.data.setdefault("stages", {})
        if exact in stages or len(norm) < 2:
            return exact
        prefix = f"{board}:"
        best_key = exact
        best_ratio = 0.0
        for k in stages:
            if not k.startswith(prefix):
                continue
            cand = normalize_stage_key(k[len(prefix) :]) or k[len(prefix) :]
            if len(cand) < 2:
                continue
            if norm == cand:
                return k
            if min(len(norm), len(cand)) >= 3 and (norm in cand or cand in norm):
                return k
            ratio = difflib.SequenceMatcher(None, norm, cand).ratio()
            if ratio >= 0.75 and ratio > best_ratio:
                best_ratio = ratio
                best_key = k
        return best_key

    def get_stage(self, board: str, stage_key: str) -> dict[str, Any] | None:
        if not stage_key:
            return None
        key = self._resolve_entry_key(board, stage_key)
        return self.data.get("stages", {}).get(key)

    def is_broken(self, board: str, stage_key: str) -> bool:
        rec = self.get_stage(board, stage_key)
        if not rec or rec.get("cleared"):
            return False
        return int(rec.get("paid_defeats", 0)) >= self.max_paid_defeats

    def already_free_tried_today(self, board: str, stage_key: str, today: str) -> bool:
        rec = self.get_stage(board, stage_key)
        if not rec:
            return False
        return str(rec.get("last_free_try_date") or "") == today

    def broken_stage_count(self) -> int:
        return sum(
            1
            for rec in self.data.get("stages", {}).values()
            if not rec.get("cleared") and int(rec.get("paid_defeats", 0)) >= self.max_paid_defeats
        )

    def record_battle(
        self,
        board: str,
        stage_key: str,
        *,
        cleared: bool,
        full_paid_attempt: bool,
        free_breaker_attempt: bool,
        today: str,
    ) -> dict[str, Any]:
        norm = normalize_stage_key(stage_key) or re.sub(r"\s+", "", stage_key or "unknown")
        key = self._resolve_entry_key(board, norm)
        stages = self.data.setdefault("stages", {})
        rec = stages.get(key) or {
            "board": board,
            "stage_key": norm,
            "paid_defeats": 0,
            "circuit_broken": False,
            "cleared": False,
            "last_try_date": "",
            "last_free_try_date": "",
        }
        rec["last_try_date"] = today
        if cleared:
            rec["cleared"] = True
            rec["circuit_broken"] = False
        elif full_paid_attempt:
            rec["cleared"] = False
            rec["paid_defeats"] = int(rec.get("paid_defeats", 0)) + 1
            rec["circuit_broken"] = rec["paid_defeats"] >= self.max_paid_defeats
        elif free_breaker_attempt:
            rec["cleared"] = False
            rec["last_free_try_date"] = today
        stages[key] = rec
        self.save()
        return rec


def is_stage_time_locked(texts: Sequence[str]) -> bool:
    """判断超限关卡是否处于未来日期定时解锁状态（如「开启时间：11月27日」）。"""
    merged = "".join(t.strip() for t in texts if t)
    return any(tok in merged for tok in TIME_LOCK_KEYWORDS)


@dataclass(frozen=True)
class StationPlan:
    board: str
    current_slots: int
    target_slots: int
    normal_needed: int
    overlimit_needed: int
    estimated_max_diamond_cost: int

    @property
    def already_reached(self) -> bool:
        return self.current_slots >= self.target_slots


def plan_station_runs(
    *,
    board: str,
    current_slots: int,
    target_slots: int = 9,
    stages_per_board: int = 6,
    remaining_normal_stages: int | None = None,
    use_max_trial: bool = True,
    max_trial_cost: int = 200,
) -> StationPlan:
    """计算单个空间站达到目标槽位（如 9/12）所需的最优普通/超限场次分配。

    优先消耗免费的普通挑战槽位；仅当剩余普通挑战不足以补齐目标时，
    才安排超限挑战（并按配置计算 MAX 试用预计钻石成本）。
    """
    max_total_slots = stages_per_board * 2
    clamped_current = max(0, min(current_slots, max_total_slots))
    clamped_target = max(0, min(target_slots, max_total_slots))
    deficit = max(0, clamped_target - clamped_current)

    if deficit == 0:
        return StationPlan(
            board=board,
            current_slots=clamped_current,
            target_slots=clamped_target,
            normal_needed=0,
            overlimit_needed=0,
            estimated_max_diamond_cost=0,
        )

    avail_normal = (
        max(0, min(stages_per_board, remaining_normal_stages))
        if remaining_normal_stages is not None
        else max(0, stages_per_board - clamped_current)
    )
    normal_needed = min(deficit, avail_normal)
    overlimit_needed = max(0, deficit - normal_needed)
    estimated_cost = (overlimit_needed * max_trial_cost) if use_max_trial else 0

    return StationPlan(
        board=board,
        current_slots=clamped_current,
        target_slots=clamped_target,
        normal_needed=normal_needed,
        overlimit_needed=overlimit_needed,
        estimated_max_diamond_cost=estimated_cost,
    )


try:
    from maa.agent.agent_server import AgentServer
    from maa.context import Context
    from maa.custom_action import CustomAction

    @AgentServer.custom_action("LtOverlimitDirectorAction")
    class LtOverlimitDirectorAction(CustomAction):
        """四星座超限模式实机调度器：自动识别定时锁关、先打免费普通挑战、再按需双帧 200 钻 MAX 试用超限挑战。"""

        def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
            param = json.loads(argv.custom_action_param or "{}") or {}
            param.update(SESSION.consume_task_params("challenge_overlimit"))
            boards: Sequence[str] = param.get(
                "boards", ["draco", "cygnus", "pegasus", "andromeda"]
            )
            target_slots = int(param.get("target_slots_per_board", 12))
            stages_per_board = int(param.get("stages_per_board", 6))
            use_max_trial = bool(param.get("use_max_trial", True))
            max_trial_cost = int(param.get("max_trial_cost", 200))
            max_purchase_attempts = int(param.get("max_purchase_attempts", 24))
            max_battles_per_run = int(param.get("max_battles_per_run", 36))
            allow_40_revive = bool(param.get("allow_40_diamond_revive", True))
            battle_timeout_s = float(param.get("battle_timeout_seconds", 180.0))
            max_paid_defeats_per_stage = int(param.get("max_paid_defeats_per_stage", 2))
            allow_free_retry_after_break = bool(param.get("allow_free_retry_after_break", True))
            today_str = datetime.now().strftime("%Y-%m-%d")
            breaker = OverlimitBreakerLedger(max_paid_defeats=max_paid_defeats_per_stage)
            season_synced = False

            controller = get_controller(context)
            purchases_used = 0
            battles_done = 0
            wins_total = 0
            free_breaker_tries = 0
            skipped_breaker_stages = 0
            had_time_lock = False
            failed_boards: list[str] = []
            station_summaries: list[str] = []

            for board in boards:
                if stop_requested():
                    break
                if battles_done >= max_battles_per_run:
                    break
                meta = OVERLIMIT_STATIONS.get(board)
                if not meta:
                    continue
                display_name, ocr_pattern, fallback_xy, progress_roi = meta

                if not self._ensure_at_overlimit_hub(context, controller):
                    failed_boards.append(display_name)
                    SESSION.add_note(f"超限-{display_name}：未能回到超限四站总览，已跳过")
                    break

                if not season_synced:
                    controller.post_screencap().wait()
                    hub_img = controller.cached_image
                    hdr_texts, _ = ocr_region_texts(context, hub_img, [100, 170, 520, 130])
                    season_info = parse_overlimit_season_dates(hdr_texts)
                    hub_slots_snapshot: dict[str, int] = {}
                    for b_key, b_meta in OVERLIMIT_STATIONS.items():
                        b_txts, _ = ocr_region_texts(context, hub_img, b_meta[3])
                        b_frac = parse_progress_fraction(" ".join(b_txts), max_total=stages_per_board * 2)
                        if b_frac is not None:
                            hub_slots_snapshot[b_key] = b_frac.current
                    breaker.sync_season(season_info, hub_slots_snapshot)
                    season_synced = True

                current_slots_opt = self._read_hub_progress(context, controller, progress_roi, stages_per_board * 2)
                if current_slots_opt is None:
                    failed_boards.append(display_name)
                    SESSION.add_note(f"超限-{display_name}：未能读清总览进度，保守跳过防误刷")
                    continue
                current_slots = current_slots_opt
                breaker.sync_season(("", "", ""), {board: current_slots})
                plan = plan_station_runs(
                    board=board,
                    current_slots=current_slots,
                    target_slots=target_slots,
                    stages_per_board=stages_per_board,
                    use_max_trial=use_max_trial,
                    max_trial_cost=max_trial_cost,
                )
                logger.info(
                    "超限站点 %s 当前 %d/%d -> 目标 %d（计划普通 %d + 超限 %d）",
                    display_name,
                    plan.current_slots,
                    stages_per_board * 2,
                    plan.target_slots,
                    plan.normal_needed,
                    plan.overlimit_needed,
                )
                if plan.already_reached:
                    station_summaries.append(f"{display_name}:{current_slots}/{stages_per_board * 2}(已达标)")
                    continue

                normal_wins = 0
                normal_locked = False
                if plan.normal_needed > 0:
                    # 阶段 1：优先打当前已开放的免费「普通挑战」
                    if not self._enter_station(context, controller, ocr_pattern, fallback_xy):
                        failed_boards.append(display_name)
                        continue
                    normal_wins, b_cnt, normal_locked = self._run_station_normal_phase(
                        context,
                        controller,
                        board=board,
                        display_name=display_name,
                        stages_per_board=stages_per_board,
                        needed=plan.normal_needed,
                        remaining_battle_budget=max_battles_per_run - battles_done,
                        battle_timeout_s=battle_timeout_s,
                        allow_40_revive=allow_40_revive,
                    )
                    battles_done += b_cnt
                    wins_total += normal_wins
                    had_time_lock = had_time_lock or normal_locked
                    if any(record.status == "pending" for record in SESSION.spend_records):
                        return False
                    # 返回总览核对真实「完成挑战: X/12」，绝不盲花 200 钻
                    self._exit_station_to_hub(context, controller)
                    updated_slots = self._read_hub_progress(context, controller, progress_roi, stages_per_board * 2)
                    if updated_slots is not None:
                        current_slots = updated_slots

                # 阶段 2：若仍未达到目标槽位，进入打当前已开放的「超限挑战」
                overlimit_wins = 0
                ol_locked = False
                stopped_reason = ""
                b_free_tries = 0
                b_skipped_broken = 0
                if current_slots < target_slots and battles_done < max_battles_per_run:
                    need_overlimit = target_slots - current_slots
                    if self._enter_station(context, controller, ocr_pattern, fallback_xy):
                        overlimit_wins, b_cnt, p_used, ol_locked, stopped_reason = self._run_station_overlimit_phase(
                            context,
                            controller,
                            board=board,
                            display_name=display_name,
                            stages_per_board=stages_per_board,
                            needed=need_overlimit,
                            remaining_battle_budget=max_battles_per_run - battles_done,
                            use_max_trial=use_max_trial,
                            max_trial_cost=max_trial_cost,
                            remaining_purchase_budget=max(0, max_purchase_attempts - purchases_used),
                            battle_timeout_s=battle_timeout_s,
                            allow_40_revive=allow_40_revive,
                            breaker=breaker,
                            allow_free_retry_after_break=allow_free_retry_after_break,
                            today_str=today_str,
                        )
                        b_free_tries = getattr(self, "_last_free_breaker_tries", 0)
                        b_skipped_broken = getattr(self, "_last_skipped_broken", 0)
                        free_breaker_tries += b_free_tries
                        skipped_breaker_stages += b_skipped_broken
                        battles_done += b_cnt
                        wins_total += overlimit_wins
                        purchases_used += p_used
                        had_time_lock = had_time_lock or ol_locked
                        if any(record.status == "pending" for record in SESSION.spend_records):
                            return False
                        self._exit_station_to_hub(context, controller)
                        updated_slots = self._read_hub_progress(
                            context, controller, progress_roi, stages_per_board * 2
                        )
                        if updated_slots is not None:
                            current_slots = updated_slots
                            breaker.sync_season(("", "", ""), {board: current_slots})
                        if stopped_reason:
                            SESSION.add_note(f"超限-{display_name}：{stopped_reason}")
                    else:
                        failed_boards.append(display_name)

                if current_slots < target_slots and not (normal_locked or ol_locked) and stopped_reason:
                    failed_boards.append(display_name)
                if current_slots < target_slots and (normal_locked or ol_locked) and not stopped_reason:
                    tag = "(已清当前开放关)"
                elif current_slots < target_slots and (b_free_tries > 0 or b_skipped_broken > 0) and not stopped_reason:
                    tag = "(余关止损0钻)"
                else:
                    tag = ""
                station_summaries.append(
                    f"{display_name}:{current_slots}/{stages_per_board * 2}(普通+{normal_wins},超限+{overlimit_wins}){tag}"
                )

            evidence_img = capture_task_evidence_image(controller, "challenge_overlimit", "hub")
            summary_msg = (
                f"共战 {battles_done} 场（胜 {wins_total} 场），MAX 试用 {purchases_used} 次｜"
                + ("；".join(station_summaries) if station_summaries else "无站点操作")
            )
            SESSION.add_note(f"超限模式执行汇总：{summary_msg}")

            if failed_boards:
                status = "incomplete"
            elif battles_done == 0:
                status = "skipped"
                if had_time_lock:
                    summary_msg = f"当前已开放关卡均已通关（其余关卡未到开启时间）｜{summary_msg}"
                elif skipped_breaker_stages > 0:
                    summary_msg = f"未通关关卡均已触发本期止损熔断且今日已免费试打｜{summary_msg}"
            else:
                status = "completed"

            SESSION.update_task_evidence(
                "challenge_overlimit",
                metrics={
                    "参战场次": battles_done,
                    "胜利场次": wins_total,
                    "MAX试用次数": purchases_used,
                    "止损0钻试打场次": free_breaker_tries,
                    "本期已熔断关卡数": breaker.broken_stage_count(),
                },
                status=status,
                message=summary_msg,
                evidence_image=evidence_img,
            )
            return True

        @staticmethod
        def _is_at_overlimit_hub(context: Any, img: Any) -> bool:
            """兼容 PP-OCRv5 把「超限模式」误识为「稻限模式」，结合「完成挑战」进度条双重确认总览页。"""
            hdr, _ = ocr_region_texts(context, img, [140, 170, 440, 120])
            hdr_merged = "".join(hdr)
            if "超限模式" in hdr_merged or "限模式" in hdr_merged or "活动时间" in hdr_merged:
                return True
            mid, _ = ocr_region_texts(context, img, [60, 460, 620, 660])
            if "完成挑战" in "".join(mid):
                return True
            return False

        @classmethod
        def _ensure_at_overlimit_hub(cls, context: Any, controller: Any) -> bool:
            for _ in range(8):
                if stop_requested():
                    break
                controller.post_screencap().wait()
                img = controller.cached_image
                if cls._is_at_overlimit_hub(context, img):
                    return True
                # 若仍在 BOSS 模式总览，点底部「超限模式」
                ol = _collect_ocr_boxes(context, img, "超限模式", [160, 1130, 400, 115])
                if ol:
                    x, y, w, h, _ = ol[0]
                    controller.post_click(x + w // 2, y + h // 2).wait()
                    time.sleep(1.3)
                    continue
                # 若不慎多退一步到了闯关模式，先点「BOSS模式」再进超限模式
                boss_btn = _collect_ocr_boxes(context, img, "BOSS模式", [155, 1140, 210, 110])
                if boss_btn:
                    x, y, w, h, _ = boss_btn[0]
                    controller.post_click(x + w // 2, y + h // 2).wait()
                    time.sleep(1.1)
                    continue
                # 关闭可能残留的「超限挑战」弹窗
                popup_hdr, _ = ocr_region_texts(context, img, [200, 375, 320, 75])
                if "超限挑战" in "".join(popup_hdr):
                    controller.post_click(654, 412).wait()
                    time.sleep(0.8)
                    continue
                # 清理安全弹窗或返回（严禁在含付费/双键确认框上点确认）
                body_txts, _ = ocr_region_texts(context, img, [50, 280, 620, 440])
                all_btns = _collect_ocr_boxes(context, img, ".+", [60, 620, 600, 520])
                if screen_has_spend_risk(body_txts, image=img):
                    cancel = _collect_ocr_boxes(context, img, "^取\\s*消$|放弃|关闭", [60, 620, 320, 260])
                    if cancel:
                        x, y, w, h, _ = cancel[0]
                        controller.post_click(x + w // 2, y + h // 2).wait()
                        time.sleep(0.8)
                        continue
                elif is_modal_safe_to_confirm(body_txts, image=img, all_boxes=all_btns):
                    pop = _collect_ocr_boxes(
                        context, img, "^确\\s*定$|^确\\s*认$|^继\\s*续$|^领\\s*取$|知道了", [100, 660, 560, 520]
                    )
                    if pop:
                        x, y, w, h, _ = pop[0]
                        controller.post_click(x + w // 2, y + h // 2).wait()
                        time.sleep(0.8)
                        continue
                back = _collect_ocr_boxes(context, img, "返\\s*回", [540, 1170, 180, 110])
                if back:
                    x, y, w, h, _ = back[0]
                    controller.post_click(x + w // 2, y + h // 2).wait()
                    time.sleep(1.1)
                    continue
                time.sleep(0.5)
            return False

        @staticmethod
        def _read_hub_progress(context: Any, controller: Any, roi: list[int], max_total: int) -> int | None:
            for idx in range(2):
                if idx > 0:
                    time.sleep(0.35)
                controller.post_screencap().wait()
                texts, _ = ocr_region_texts(context, controller.cached_image, roi)
                frac = parse_progress_fraction(" ".join(texts), max_total=max_total)
                if frac is not None:
                    return frac.current
            return None

        @staticmethod
        def _enter_station(
            context: Any,
            controller: Any,
            ocr_pattern: str,
            fallback_xy: tuple[int, int],
        ) -> bool:
            for attempt in range(2):
                if stop_requested():
                    return False
                controller.post_screencap().wait()
                img = controller.cached_image
                if _collect_ocr_boxes(context, img, "普通挑战|超限挑战", [140, 1135, 440, 105]):
                    return True
                hits = _collect_ocr_boxes(context, img, ocr_pattern, [20, 260, 680, 860])
                if hits:
                    x, y, w, h, _ = hits[0]
                    controller.post_click(x + w // 2, y + h // 2).wait()
                else:
                    controller.post_click(fallback_xy[0], fallback_xy[1]).wait()
                for _ in range(4):
                    time.sleep(0.75)
                    controller.post_screencap().wait()
                    btns = _collect_ocr_boxes(
                        context, controller.cached_image, "普通挑战|超限挑战", [140, 1135, 440, 105]
                    )
                    if btns:
                        return True
                logger.info("超限进入空间站 (%s) 第 %d 次点击未见详情页按钮，准备重试", ocr_pattern, attempt + 1)
            return False

        @classmethod
        def _exit_station_to_hub(cls, context: Any, controller: Any) -> None:
            for _ in range(6):
                if stop_requested():
                    break
                controller.post_screencap().wait()
                img = controller.cached_image
                if cls._is_at_overlimit_hub(context, img):
                    return
                # 先关可能未关的「超限挑战」弹窗 (654, 412)
                popup_hdr, _ = ocr_region_texts(context, img, [200, 375, 320, 75])
                if "超限挑战" in "".join(popup_hdr):
                    controller.post_click(654, 412).wait()
                    time.sleep(0.8)
                    continue
                # 若仍在结算页（「继续」），先确认无付费风险再点击返回关卡页
                exit_body, _ = ocr_region_texts(context, img, [50, 280, 620, 440])
                if not screen_has_spend_risk(exit_body, image=img):
                    cont = _collect_ocr_boxes(context, img, "^继\\s*续$|^确\\s*定$|^确\\s*认$|^领\\s*取$", [160, 960, 400, 220])
                    if cont:
                        x, y, w, h, _ = cont[0]
                        controller.post_click(x + w // 2, y + h // 2).wait()
                        time.sleep(1.1)
                        continue
                back = _collect_ocr_boxes(context, img, "返\\s*回", [540, 1170, 180, 110])
                if back:
                    x, y, w, h, _ = back[0]
                    controller.post_click(x + w // 2, y + h // 2).wait()
                    time.sleep(1.2)
                    continue
                controller.post_click(630, 1225).wait()
                time.sleep(1.0)

        @staticmethod
        def _read_stage_header(context: Any, img: Any) -> tuple[str, bool, bool]:
            """读取关卡详情页左上角标题栏（如『银河残响 普通通关』），返回 (规范化关卡名key, 普通已通关, 超限已通关)。"""
            texts, _ = ocr_region_texts(context, img, [75, 200, 270, 65])
            raw = unicodedata.normalize("NFKC", "".join(t.strip() for t in texts if t))
            overlimit_cleared = "超限通关" in raw
            normal_cleared = ("普通通关" in raw) or overlimit_cleared
            name_parts: list[str] = []
            for t in texts:
                cleaned = normalize_stage_key(t)
                if cleaned:
                    name_parts.append(cleaned)
            stage_key = normalize_stage_key("".join(name_parts) if name_parts else raw)
            return stage_key, normal_cleared, overlimit_cleared

        def _run_station_normal_phase(
            self,
            context: Any,
            controller: Any,
            *,
            board: str,
            display_name: str,
            stages_per_board: int,
            needed: int,
            remaining_battle_budget: int,
            battle_timeout_s: float,
            allow_40_revive: bool,
        ) -> tuple[int, int, bool]:
            wins = 0
            battles = 0
            hit_time_lock = False
            visited_stages: set[str] = set()
            for stage_idx in range(stages_per_board):
                if stop_requested():
                    break
                if wins >= needed or battles >= remaining_battle_budget:
                    break

                controller.post_screencap().wait()
                img = controller.cached_image
                stage_key, normal_cleared, _ = self._read_stage_header(context, img)

                if stage_idx > 0 and (len(stage_key) < 2 or stage_key in visited_stages):
                    controller.post_click(685, 560).wait()
                    time.sleep(0.9)
                    controller.post_screencap().wait()
                    img = controller.cached_image
                    stage_key, normal_cleared, _ = self._read_stage_header(context, img)
                    if len(stage_key) >= 2 and stage_key in visited_stages:
                        logger.info(
                            "超限站点 %s 普通阶段已达最右关卡 (%s)，结束遍历",
                            display_name,
                            stage_key,
                        )
                        break

                if len(stage_key) >= 2:
                    visited_stages.add(stage_key)

                # 优先检查是否未到日期开启时间（如「开启时间：11月29日」），覆盖中下部至按钮区
                stage_info_texts, _ = ocr_region_texts(context, img, [30, 480, 660, 760])
                if is_stage_time_locked(stage_info_texts):
                    logger.info("超限站点 %s 第 %d 关未到开启时间，结束普通阶段遍历", display_name, stage_idx + 1)
                    hit_time_lock = True
                    break

                if normal_cleared:
                    continue

                normal_roi = [155, 1145, 205, 85]
                left_card_texts, _ = ocr_region_texts(context, img, [25, 840, 330, 290])
                left_merged = "".join(left_card_texts)
                if any(k in left_merged for k in ("已完成", "已通过", "已领取", "挑战成功", "已通关", "成功")):
                    continue
                if not is_orange_button_active_bgr(img, normal_roi):
                    continue

                controller.post_click(260, 1190).wait()
                time.sleep(1.6)
                # 若弹出二次确认框则点「挑战/确定」
                self._click_optional_start_confirm(context, controller)

                effective_norm_revive = bool(
                    allow_40_revive and SESSION.allows_spend(f"overlimit_normal_{board}_revive")
                )
                outcome = run_single_battle(
                    context,
                    controller=controller,
                    mode=f"overlimit_normal_{board}",
                    battle_timeout_seconds=battle_timeout_s,
                    wait_combat_start_seconds=16.0,
                    poll_hz=5.0,
                    cfg=PilotConfig(),
                    allow_40_revive=effective_norm_revive,
                )
                if outcome.result == "awaiting_confirmation":
                    break
                if outcome.started:
                    self._wait_return_to_station_detail(context, controller)
                    battles += 1
                    controller.post_screencap().wait()
                    _, post_norm_cleared, _ = self._read_stage_header(context, controller.cached_image)
                    if outcome.result == "victory" or post_norm_cleared:
                        wins += 1
                else:
                    # 未能开战（例如关卡锁住或异常弹窗），不要乱点 (360, 1120)，直接跳出防空耗
                    logger.info("超限站点 %s 第 %d 关普通挑战未触发开战，停止后续尝试", display_name, stage_idx + 1)
                    break
            return wins, battles, hit_time_lock

        def _run_station_overlimit_phase(
            self,
            context: Any,
            controller: Any,
            *,
            board: str,
            display_name: str,
            stages_per_board: int,
            needed: int,
            remaining_battle_budget: int,
            use_max_trial: bool,
            max_trial_cost: int,
            remaining_purchase_budget: int,
            battle_timeout_s: float,
            allow_40_revive: bool,
            breaker: OverlimitBreakerLedger | None = None,
            allow_free_retry_after_break: bool = True,
            today_str: str = "",
        ) -> tuple[int, int, int, bool, str]:
            wins = 0
            battles = 0
            purchases = 0
            hit_time_lock = False
            stopped_reason = ""
            visited_stages: set[str] = set()
            self._last_free_breaker_tries = 0
            self._last_skipped_broken = 0
            active_today = today_str or datetime.now().strftime("%Y-%m-%d")

            for stage_idx in range(stages_per_board):
                if stop_requested():
                    break
                if wins >= needed or battles >= remaining_battle_budget:
                    break

                controller.post_screencap().wait()
                img = controller.cached_image
                stage_key, _, overlimit_cleared = self._read_stage_header(context, img)

                if stage_idx > 0 and (len(stage_key) < 2 or stage_key in visited_stages):
                    controller.post_click(685, 560).wait()
                    time.sleep(0.9)
                    controller.post_screencap().wait()
                    img = controller.cached_image
                    stage_key, _, overlimit_cleared = self._read_stage_header(context, img)
                    if len(stage_key) >= 2 and stage_key in visited_stages:
                        logger.info(
                            "超限站点 %s 超限阶段已达最右关卡 (%s)，结束遍历",
                            display_name,
                            stage_key,
                        )
                        break

                if len(stage_key) >= 2:
                    visited_stages.add(stage_key)

                stage_info_texts, _ = ocr_region_texts(context, img, [30, 480, 660, 760])
                if is_stage_time_locked(stage_info_texts):
                    logger.info("超限站点 %s 第 %d 关未到开启时间，结束超限阶段遍历", display_name, stage_idx + 1)
                    hit_time_lock = True
                    break

                if overlimit_cleared:
                    continue

                right_card_texts, _ = ocr_region_texts(context, img, [365, 840, 330, 290])
                right_merged = "".join(right_card_texts)
                if any(k in right_merged for k in ("已完成", "已通过", "已领取", "挑战成功", "已通关", "成功")):
                    continue

                ol_roi = [365, 1145, 205, 85]
                if not is_orange_button_active_bgr(img, ol_roi):
                    continue

                effective_stage_id = stage_key if len(stage_key) >= 2 else f"slot_{stage_idx + 1}"
                stage_broken = bool(breaker and breaker.is_broken(board, effective_stage_id))
                if stage_broken and (
                    not allow_free_retry_after_break
                    or (breaker and breaker.already_free_tried_today(board, effective_stage_id, active_today))
                ):
                    self._last_skipped_broken += 1
                    logger.info(
                        "超限站点 %s 关卡 [%s] 本期已触发止损熔断且今日已免费试打，跳过",
                        display_name,
                        effective_stage_id,
                    )
                    continue

                # 点击「超限挑战」打开弹窗（确认弹窗标题「超限挑战」确实展开后再核价，防止切关动画吞点击导致 0.000 置信度早退）
                popup_opened = False
                for open_try in range(2):
                    controller.post_click(465, 1190).wait()
                    for _ in range(4):
                        time.sleep(0.6)
                        controller.post_screencap().wait()
                        hdr_txts, _ = ocr_region_texts(context, controller.cached_image, [180, 360, 360, 95])
                        if "超限挑战" in "".join(hdr_txts):
                            popup_opened = True
                            break
                    if popup_opened:
                        break
                    logger.info("超限站点 %s 第 %d 关第 %d 次点击未展开弹窗，重试点击", display_name, stage_idx + 1, open_try + 1)
                if not popup_opened:
                    logger.warning("超限站点 %s 第 %d 关未能打开超限挑战弹窗，继续检查下一关", display_name, stage_idx + 1)
                    continue

                if len(stage_key) < 2:
                    retry_key, _, _ = self._read_stage_header(context, controller.cached_image)
                    if len(retry_key) >= 2:
                        stage_key = retry_key
                        effective_stage_id = stage_key
                        visited_stages.add(stage_key)
                        stage_broken = bool(breaker and breaker.is_broken(board, effective_stage_id))
                        if stage_broken and (
                            not allow_free_retry_after_break
                            or (breaker and breaker.already_free_tried_today(board, effective_stage_id, active_today))
                        ):
                            controller.post_click(654, 412).wait()
                            time.sleep(0.7)
                            self._last_skipped_broken += 1
                            logger.info(
                                "超限站点 %s 关卡 [%s] 延迟核名命中本期熔断且今日已免费试打，跳过",
                                display_name,
                                effective_stage_id,
                            )
                            continue

                effective_use_max = bool(
                    not stage_broken
                    and use_max_trial
                    and SESSION.allows_spend(f"overlimit_max_{board}")
                    and SESSION.diamonds_remaining_budget >= max_trial_cost
                )
                already_unlocked = False
                used_max_gear = False
                bought_max_this_stage = False

                if effective_use_max:
                    # 仅在明确读到正面的已激活/已试用标签时才跳过购买，防止单帧漏识 200 误判已解锁
                    controller.post_screencap().wait()
                    trial_bar, _ = ocr_region_texts(context, controller.cached_image, [30, 890, 660, 115])
                    trial_merged = "".join(trial_bar).replace(" ", "")
                    already_unlocked = any(
                        k in trial_merged for k in ("已激活", "已购买", "已试用", "试用中", "已启用", "取消试用")
                    )
                    if not already_unlocked:
                        if purchases >= remaining_purchase_budget:
                            controller.post_click(654, 412).wait()
                            time.sleep(0.7)
                            stopped_reason = "已达单次运行 MAX 试用购买次数上限"
                            break

                        ok, _, reason = execute_guarded_purchase(
                            context,
                            action_kind=f"overlimit_max_{board}",
                            allowed_costs=[max_trial_cost],
                            required_keywords=["超限挑战", "试用"],
                            context_roi=[30, 380, 660, 620],
                            price_roi=[500, 915, 175, 75],
                            buy_target=[585, 952],
                            post_click_wait=1.5,
                            controller=controller,
                        )
                        if not ok:
                            controller.post_click(654, 412).wait()
                            time.sleep(0.7)
                            stopped_reason = f"第 {stage_idx + 1} 关 MAX 护栏未通过：{reason}"
                            logger.warning("超限站点 %s %s，跳过本关继续后续关卡", display_name, stopped_reason)
                            if any(r.status == "pending" for r in SESSION.spend_records):
                                break
                            continue
                        purchases += 1
                        bought_max_this_stage = True
                    used_max_gear = True

                    # 买完（或已拥有）MAX 试用后，若仍停在「超限挑战」弹窗，必须点击中间黄色「挑战」(360, 800) 开战！
                    controller.post_screencap().wait()
                    ch_hits = _collect_ocr_boxes(context, controller.cached_image, "^挑\\s*战$", [210, 740, 300, 120])
                    if ch_hits:
                        cx, cy, cw, ch, _ = ch_hits[0]
                        controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                        time.sleep(1.5)
                    else:
                        hdr_still, _ = ocr_region_texts(context, controller.cached_image, [180, 360, 360, 95])
                        if "超限挑战" in "".join(hdr_still):
                            controller.post_click(359, 796).wait()
                            time.sleep(1.5)
                    self._click_optional_start_confirm(context, controller)
                else:
                    # 止损熔断态或不花钻模式：绝不买 200 钻 MAX，直接点弹窗中间「挑战」（若此前已激活 MAX 则自动 0 钻沿用）
                    controller.post_screencap().wait()
                    ch_hits = _collect_ocr_boxes(context, controller.cached_image, "^挑\\s*战$", [210, 740, 300, 120])
                    if ch_hits:
                        cx, cy, cw, ch, _ = ch_hits[0]
                        controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                    else:
                        controller.post_click(359, 796).wait()
                    time.sleep(1.5)
                    self._click_optional_start_confirm(context, controller)

                # 未熔断关卡：VIP 免费复活 + 单局最多两次付费复活（20/40 钻）；已熔断关卡：严格 0 钻仅用 VIP 免费复活试打
                revive_mode_prefix = (
                    f"overlimit_max_{board}"
                    if (effective_use_max and not stage_broken)
                    else f"overlimit_free_{board}"
                )
                effective_40_revive = bool(
                    not stage_broken
                    and allow_40_revive
                    and SESSION.allows_spend(f"{revive_mode_prefix}_revive")
                )
                if stage_broken:
                    self._last_free_breaker_tries += 1
                    SESSION.add_note(
                        f"超限-{display_name}[{effective_stage_id}] 已熔断止损：执行今日 0 钻免费复活试打"
                    )

                logger.info(
                    "超限站点 %s 关卡 [%s] 准备启动自动战斗 (broken=%s, paid_revive=%s)",
                    display_name,
                    effective_stage_id,
                    stage_broken,
                    effective_40_revive,
                )
                outcome = run_single_battle(
                    context,
                    controller=controller,
                    mode=revive_mode_prefix,
                    battle_timeout_seconds=battle_timeout_s,
                    wait_combat_start_seconds=18.0,
                    poll_hz=5.0,
                    cfg=PilotConfig(),
                    allow_40_revive=effective_40_revive,
                )
                if outcome.result == "awaiting_confirmation":
                    stopped_reason = "复活扣钻待核实"
                    break
                if outcome.started:
                    self._wait_return_to_station_detail(context, controller)
                    battles += 1
                    controller.post_screencap().wait()
                    _, _, post_ol_cleared = self._read_stage_header(context, controller.cached_image)
                    right_after, _ = ocr_region_texts(context, controller.cached_image, [365, 840, 330, 290])
                    right_after_ok = any(k in "".join(right_after) for k in ("已完成", "已通过", "已领取", "挑战成功", "已通关"))
                    cleared_now = bool(outcome.result == "victory" or post_ol_cleared or right_after_ok)
                    paid_attempt_now = bool(
                        not stage_broken
                        and outcome.result in ("defeat", "timeout", "settled")
                        and (bought_max_this_stage or used_max_gear or effective_40_revive)
                    )
                    if cleared_now:
                        wins += 1
                    if breaker is not None:
                        rec = breaker.record_battle(
                            board,
                            effective_stage_id,
                            cleared=cleared_now,
                            full_paid_attempt=paid_attempt_now,
                            free_breaker_attempt=stage_broken,
                            today=active_today,
                        )
                        if not cleared_now and paid_attempt_now:
                            cnt = int(rec.get("paid_defeats", 0))
                            if rec.get("circuit_broken"):
                                SESSION.add_note(
                                    f"超限-{display_name}[{effective_stage_id}] 满配连败 {cnt}/{breaker.max_paid_defeats} 次，"
                                    "已触发本期止损熔断（后续仅 0 钻免费复活尝试）"
                                )
                            else:
                                SESSION.add_note(
                                    f"超限-{display_name}[{effective_stage_id}] 满配战败 ({cnt}/{breaker.max_paid_defeats})"
                                )
                else:
                    # 关闭可能仍打开的超限弹窗
                    controller.post_click(654, 412).wait()
                    time.sleep(0.7)
                    stopped_reason = f"第 {stage_idx + 1} 关超限挑战未触发开战"
                    break

            return wins, battles, purchases, hit_time_lock, stopped_reason

        @staticmethod
        def _click_optional_start_confirm(context: Any, controller: Any) -> None:
            for _ in range(2):
                if stop_requested():
                    break
                controller.post_screencap().wait()
                cur_img = controller.cached_image
                # 仅在弹窗按钮区 (y >= 680) 精确匹配整词按钮标签，避免命中正文「是否以预设方案继续出击？」(y≈636)
                hits = _collect_ocr_boxes(
                    context,
                    cur_img,
                    "^继\\s*续\\s*战\\s*斗$|^继\\s*续\\s*出\\s*击$|^直\\s*接\\s*出\\s*击$|^仍\\s*要\\s*挑\\s*战$|^确\\s*定$|^确\\s*认$|^开\\s*始\\s*挑\\s*战$|^出\\s*击$",
                    [40, 680, 640, 400],
                )
                if not hits:
                    break
                hits.sort(key=lambda b: (0 if "继续战斗" in b[4].replace(" ", "") else 1, -b[1]))
                x, y, w, h, txt = hits[0]
                if re.fullmatch(r"确定|确认", txt.replace(" ", "")):
                    body_txts, _ = ocr_region_texts(context, cur_img, [50, 300, 620, 400])
                    if screen_has_spend_risk(body_txts, image=cur_img):
                        logger.warning("超限开战确认检测到扣钻风险，拒绝点击「%s」", txt)
                        break
                logger.info("超限开战确认弹窗点击：%s @ (%d, %d)", txt, x + w // 2, y + h // 2)
                controller.post_click(x + w // 2, y + h // 2).wait()
                time.sleep(1.3)

        @staticmethod
        def _wait_return_to_station_detail(context: Any, controller: Any) -> None:
            # 实测战斗胜利飞离 + 得分滚动动画需 10-14s 才弹出「继续」按钮，必须耐心等回关卡详情页！
            for step in range(22):
                if stop_requested():
                    break
                controller.post_screencap().wait()
                img = controller.cached_image
                if _collect_ocr_boxes(context, img, "普通挑战|超限挑战", [140, 1135, 440, 105]):
                    return
                wait_body, _ = ocr_region_texts(context, img, [50, 280, 620, 440])
                wait_btns = _collect_ocr_boxes(context, img, ".+", [60, 620, 600, 520])
                if is_modal_safe_to_confirm(wait_body, image=img, all_boxes=wait_btns):
                    btn = _collect_ocr_boxes(
                        context, img, "^确\\s*定$|^确\\s*认$|^继\\s*续$|^领\\s*取$|领取奖励|知道了", [100, 660, 560, 520]
                    )
                    if btn:
                        x, y, w, h, _ = btn[0]
                        controller.post_click(x + w // 2, y + h // 2).wait()
                        time.sleep(1.1)
                        continue
                if step % 2 == 0:
                    controller.post_click(360, 1120).wait()
                time.sleep(1.0)

except ImportError:  # pragma: no cover
    LtOverlimitDirectorAction = None  # type: ignore[assignment]

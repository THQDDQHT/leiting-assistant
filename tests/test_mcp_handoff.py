from __future__ import annotations

import io
import threading
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pytest
from PIL import Image

from agent.core.runtime_state import RuntimeSession
from agent.mcp_observer import ScreenFrame
from agent.mcp_server import LeitingMcpRuntime, McpJobRecord


def _frame(frame_id: int) -> ScreenFrame:
    return ScreenFrame(frame_id, "2026-11-28T12:34:56.000+08:00", np.zeros((1280, 720, 3), dtype=np.uint8))


def _observer(runtime: LeitingMcpRuntime, *frames: ScreenFrame) -> MagicMock:
    observer = MagicMock()
    observer.capture.side_effect = frames
    observer.recognize.return_value = [{"text": "兑换", "box": [12, 30, 36, 12], "center": [30, 36], "score": 0.98}]
    observer.backend = "raw_with_gzip"
    runtime._observer = observer
    return observer


def test_live_screen_uses_its_own_frame_and_skips_gameplay_queue(tmp_path: Path) -> None:
    rt = LeitingMcpRuntime(project_root=tmp_path)
    frame = _frame(5)
    observer = _observer(rt, frame)
    acquired = threading.Event()
    release = threading.Event()

    def blocked_pipeline() -> None:
        with rt._io_lock:
            acquired.set()
            assert release.wait(3)

    worker = threading.Thread(target=blocked_pipeline)
    worker.start()
    assert acquired.wait(1)
    rt._active_job = McpJobRecord("job", ["challenge_overlimit"], status="running")
    rt._tasker = MagicMock()
    try:
        screen, png = rt.get_screen()
        assert screen["busy"] and screen["frame_id"] == 5
        assert screen["click_coord_space"] == [720, 1280]
        assert screen["image_size"] == [540, 960]
        assert not screen["in_combat_hud"]
        assert Image.open(io.BytesIO(png)).size == (540, 960)
        observer.recognize.assert_called_once_with(frame)
        rt._tasker.post_task.assert_not_called()
        assert worker.is_alive()
    finally:
        release.set()
        worker.join(2)


def test_takeover_waits_for_worker_stops_and_releases_before_new_frame(tmp_path: Path, monkeypatch) -> None:
    rt = LeitingMcpRuntime(project_root=tmp_path)
    rt._controller = MagicMock()
    order = []
    ready = threading.Event()

    class Tasker:
        @property
        def running(self):
            return not ready.is_set()

        stopping = False

        def post_stop(self):
            assert rt._stop_flag.is_file()
            ready.set()
            order.append("tasker")
            return MagicMock(wait=MagicMock(return_value=MagicMock(succeeded=True)))

    rt._tasker = Tasker()

    def job():
        assert ready.wait(2)
        rt._active_job.status = "cancelled"

    rt._active_job = McpJobRecord("job", ["challenge_overlimit"], status="running")
    rt._worker_thread = threading.Thread(target=job)
    rt._worker_thread.start()
    rt._stop_flag.parent.mkdir(parents=True)
    (rt._stop_flag.parent / "last_report.json").write_text('{"run_id":"old"}')
    monkeypatch.setattr("agent.combat.mumu_fast_io.release_game_touches", lambda *_a, **_k: order.append("release"))
    rt.get_screen = lambda: (order.append("screen") or {"frame_id": 7}, b"img")
    data = rt.take_control("job")
    assert order == ["tasker", "release", "screen"]
    assert data["can_control"] and data["screen"]["frame_id"] == 7
    assert not rt.get_last_report("job")["found"] and not rt.get_last_report()["found"]


def test_takeover_cannot_allow_inputs_until_worker_is_gone(tmp_path: Path, monkeypatch) -> None:
    rt = LeitingMcpRuntime(project_root=tmp_path)
    monkeypatch.setattr(rt, "_wait_for_stop", lambda *_: False)
    kill = MagicMock(return_value=True)
    monkeypatch.setattr(rt, "_kill_agent_worker", kill)
    response = rt.take_control(return_screen=False)
    assert not response["can_control"] and response["forced_agent_stop"]
    kill.assert_called_once()
    with pytest.raises(RuntimeError, match="交接未完成"):
        rt._require_idle_for_atomic()


def test_takeover_retires_maa_stop_wait_after_agent_is_dead(tmp_path: Path, monkeypatch) -> None:
    rt = LeitingMcpRuntime(project_root=tmp_path)
    tasker = MagicMock(running=True, stopping=True)
    rt._tasker = tasker
    rt._agent_proc = MagicMock()
    rt._agent_proc.poll.return_value = 1
    rt._stop_posted.set()
    release = threading.Event()
    waiting = threading.Thread(target=release.wait)
    waiting.start()
    rt._stop_thread = waiting
    monkeypatch.setattr(rt, "_wait_for_stop", lambda *_: False)
    monkeypatch.setattr(rt, "_ensure_connected", lambda **_kwargs: None)
    try:
        result = rt.take_control(return_screen=False)
        assert result["can_control"] and result["retired_engine"]
        assert rt._tasker is None and rt._retired_engines[0][1] is tasker
    finally:
        release.set()
        waiting.join(2)


def test_expect_text_rejects_input_and_success_returns_its_next_frame(tmp_path: Path) -> None:
    rt = LeitingMcpRuntime(project_root=tmp_path)
    _observer(rt, _frame(1), _frame(2), _frame(3))
    rt._controller = MagicMock()
    rt._ensure_connected = MagicMock()
    assert not rt.tap(30, 36, expect_text="活动关卡", wait_ms=0)["ok"]
    rt._controller.post_click.assert_not_called()
    response = rt.tap(30, 36, expect_text="^兑换$", wait_ms=0, return_screen=True)
    assert response["ok"] and response["screen"]["frame_id"] == 3
    assert response["change"]["before_frame_id"] == 2
    rt._controller.post_click.assert_called_once_with(30, 36)


def test_shared_run_budget_and_battle_counter_survive_handoff(tmp_path: Path) -> None:
    path = tmp_path / "ledger.sqlite3"
    agent = RuntimeSession(run_id="test", ledger_path=path, diamond_budget=100)
    mcp = RuntimeSession(run_id="test", ledger_path=path, diamond_budget=5000)
    payment = agent.reserve_spend("overlimit_revive", 40, max_revives=1)
    assert mcp.paid_revives_used == 1 and mcp.diamonds_remaining_budget == 60
    with pytest.raises(RuntimeError, match="待核实"):
        mcp.reserve_spend("stamina", 50)
    agent.resolve_spend(payment, clicked=True)
    with pytest.raises(RuntimeError, match="复活上限"):
        mcp.reserve_spend("mcp_revive", 40, max_revives=1)
    mcp.finish_battle()
    mcp.record_spend("stamina", 50)
    assert agent.diamonds_remaining_budget == 10
    with pytest.raises(RuntimeError, match="预算不足"):
        agent.reserve_spend("overlimit_revive", 40, max_revives=1)

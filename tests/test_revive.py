from __future__ import annotations

from agent.core.revive import ReviveScreen, handle_revive
from agent.core.runtime_state import RuntimeSession


def _item(text, x, y, score=.99):
    return {"text": text, "center": [x, y], "score": score}


def _offer(chances, *items):
    return ReviveScreen([_item(f"本局还有{chances}次复活机会", 358, 554), *items])


def test_revives_follow_observed_price_buttons_and_decline_third(monkeypatch, tmp_path):
    monkeypatch.setattr("agent.core.revive.time.sleep", lambda _: None)
    path = tmp_path / "ledger.sqlite3"
    agent = RuntimeSession(ledger_path=path, diamond_budget=120)
    mcp = RuntimeSession(ledger_path=path)
    first = _offer(4, _item("复活20", 226, 654), _item("4", 242, 653, .067))
    second = _offer(3, _item("复活", 339, 654), _item("40", 397, 655))
    clicks = []

    def press(point):
        clicks.append(point)
        return True

    for session, screen, price in ((agent, first, 20), (mcp, second, 40)):
        frames = iter((screen, screen, ReviveScreen([], hud=True)))
        result = handle_revive(
            session, screen, lambda: next(frames), press,
            action_kind="revive", stopped=lambda: False, allow_paid=True,
        )
        assert result.kind == "paid_revive" and result.price == price

    third = _offer(2, _item("复活80", 366, 653))
    result = handle_revive(
        mcp, third, lambda: ReviveScreen([_item("本次得分", 360, 315)]), press,
        action_kind="revive", stopped=lambda: False, allow_paid=True,
    )
    assert result.kind == "declined"
    assert clicks == [(226, 654), (397, 655), (614, 558)]
    assert mcp.paid_revives_used == 2 and agent.diamonds_spent == 60


def test_revive_price_mismatch_never_sends_input(monkeypatch):
    monkeypatch.setattr("agent.core.revive.time.sleep", lambda _: None)
    session = RuntimeSession()
    initial = _offer(4, _item("复活20", 226, 654))
    changed = _offer(4, _item("复活200", 229, 655))
    capture = iter((initial, changed))
    clicks = []
    result = handle_revive(
        session, initial, lambda: next(capture), clicks.append, action_kind="revive",
        stopped=lambda: False, allow_paid=True, auto_decline=False,
    )
    assert result.kind == "none" and not clicks and session.diamonds_spent == 0

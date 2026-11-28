from agent.core.runtime_state import RuntimeSession
from agent.core.safety_guard import AssetSafetyGuard, OfferFrame


def test_two_frame_exact_price_approved_within_budget():
    session = RuntimeSession()
    session.update_config(diamond_budget=500)
    guard = AssetSafetyGuard(session, required_frames=2)

    frames = [
        OfferFrame(context_texts=("超限挑战", "试用[MAX]装备"), price_texts=("200",), min_confidence=0.96),
        OfferFrame(context_texts=("超限挑战", "试用[MAX]装备"), price_texts=("200",), min_confidence=0.94),
    ]
    decision = guard.evaluate_purchase(
        frames,
        allowed_costs=[200],
        required_keywords=["超限挑战", "试用"],
    )
    assert decision.approved is True
    assert decision.price == 200


def test_mismatched_frames_or_low_confidence_or_zero_budget_rejected():
    session = RuntimeSession()
    session.update_config(diamond_budget=500)
    guard = AssetSafetyGuard(session, required_frames=2)

    # 两帧价格不一致 -> 拒绝
    mismatch = [
        OfferFrame(context_texts=("复活",), price_texts=("40",), min_confidence=0.95),
        OfferFrame(context_texts=("复活",), price_texts=("60",), min_confidence=0.95),
    ]
    assert not guard.evaluate_purchase(mismatch, allowed_costs=[40, 60], required_keywords=["复活"]).approved

    # 置信度不足 -> 拒绝
    low_conf = [
        OfferFrame(context_texts=("复活",), price_texts=("40",), min_confidence=0.95),
        OfferFrame(context_texts=("复活",), price_texts=("40",), min_confidence=0.72),
    ]
    assert not guard.evaluate_purchase(low_conf, allowed_costs=[40], required_keywords=["复活"]).approved

    # 预算为 0 -> 拒绝
    session.update_config(diamond_budget=0)
    valid = [
        OfferFrame(context_texts=("复活",), price_texts=("40",), min_confidence=0.98),
        OfferFrame(context_texts=("复活",), price_texts=("40",), min_confidence=0.97),
    ]
    decision = guard.evaluate_purchase(valid, allowed_costs=[40], required_keywords=["复活"])
    assert decision.approved is False
    assert "预算" in decision.reason


def test_wreck_sale_requires_flag_and_whitelist():
    wl = ["small_enemy_wreck_lv1", "small_enemy_wreck_lv2"]
    assert not AssetSafetyGuard.is_wreck_sale_allowed("small_enemy_wreck_lv1", sale_enabled=False, whitelist=wl)
    assert AssetSafetyGuard.is_wreck_sale_allowed("small_enemy_wreck_lv1", sale_enabled=True, whitelist=wl)
    assert not AssetSafetyGuard.is_wreck_sale_allowed("boss_wreck_lv7", sale_enabled=True, whitelist=wl)

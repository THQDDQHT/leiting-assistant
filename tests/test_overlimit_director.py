from agent.actions.overlimit_director import plan_station_runs


def test_station_already_at_target_needs_zero_runs():
    plan = plan_station_runs(board="draco", current_slots=9, target_slots=9)
    assert plan.already_reached is True
    assert plan.normal_needed == 0
    assert plan.overlimit_needed == 0
    assert plan.estimated_max_diamond_cost == 0


def test_station_uses_free_normal_first_before_paid_overlimit():
    # 从 0/12 补到 9/12：6 次免费普通 + 3 次超限（3 * 200 = 600 钻）
    plan = plan_station_runs(
        board="cygnus",
        current_slots=0,
        target_slots=9,
        stages_per_board=6,
        use_max_trial=True,
        max_trial_cost=200,
    )
    assert plan.normal_needed == 6
    assert plan.overlimit_needed == 3
    assert plan.estimated_max_diamond_cost == 600


def test_station_skips_overlimit_when_remaining_normal_suffices():
    plan = plan_station_runs(
        board="pegasus",
        current_slots=6,
        target_slots=9,
        remaining_normal_stages=3,
        use_max_trial=True,
    )
    assert plan.normal_needed == 3
    assert plan.overlimit_needed == 0
    assert plan.estimated_max_diamond_cost == 0

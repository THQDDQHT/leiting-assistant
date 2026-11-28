from agent.actions.combat_pilot import CombatDecisionEngine, PilotConfig


def test_combat_pilot_priority_drop_shield_bomb_and_move():
    engine = CombatDecisionEngine(
        config=PilotConfig(
            shield_retry_seconds=10.0,
            bomb_initial_delay_seconds=5.0,
            bomb_min_interval_seconds=15.0,
            max_bombs_per_life=3,
            reserve_bombs_for_boss=True,
            move_interval_seconds=1.0,
        )
    )
    engine.reset_life(100.0)

    # 1. 开局优先下移到底部
    c1 = engine.next_command(100.1, boss_active=False, hp_ratio=1.0)
    assert c1.kind == "drop_start"

    # 2. 紧接着尝试开护盾
    c2 = engine.next_command(100.5, boss_active=False, hp_ratio=1.0)
    assert c2.kind == "shield"

    # 3. 移动间隔到达后横移
    c3 = engine.next_command(101.6, boss_active=False, hp_ratio=1.0)
    assert c3.kind == "move"

    # 4. 5 秒后放第一枚清屏爆弹
    c4 = engine.next_command(105.5, boss_active=False, hp_ratio=1.0)
    assert c4.kind == "bomb"
    assert engine.bombs_used_this_life == 1

    # 5. 非 BOSS 且满血时，第二枚爆弹保留不放（触发周期护盾或移动）
    c5 = engine.next_command(125.0, boss_active=False, hp_ratio=0.95)
    assert c5.kind == "shield"
    c6 = engine.next_command(126.5, boss_active=False, hp_ratio=0.95)
    assert c6.kind == "move"
    assert engine.bombs_used_this_life == 1

    # 6. 低血量时立刻优先放救命爆弹（不被护盾推迟）
    c7 = engine.next_command(140.0, boss_active=False, hp_ratio=0.45)
    assert c7.kind == "bomb"
    assert engine.bombs_used_this_life == 2

    # 7. BOSS 出现时允许放第 3 枚爆弹
    c8 = engine.next_command(160.0, boss_active=True, hp_ratio=0.80)
    assert c8.kind == "shield"
    c9 = engine.next_command(160.5, boss_active=True, hp_ratio=0.80)
    assert c9.kind == "bomb"
    assert engine.bombs_used_this_life == 3

import numpy as np

from agent.actions.advance_materials import next_material, tab_active
from agent.actions.daily_panel import toggle_on
from agent.core.growth_plan import plan_growth
from agent.core.runtime_state import RuntimeSession


def test_lowest_stock_across_all_star_levels():
    stock = {(3,0):100, (4,0):98, (5,2):19, (5,0):None}
    assert next_material(stock,set()) == (5,2)
    assert next_material(stock,{(5,2)}) == (4,0)
    assert next_material({(3,0):100,(4,1):250},set()) is None


def test_wheel_switch_has_observable_on_off_states():
    frame = np.zeros((1280,720,3), dtype="uint8")
    frame[1068:1089,328:336] = [250,180,30]
    assert toggle_on(frame,332)
    assert not toggle_on(frame,153)
    assert toggle_on(frame[:300],332) is None


def test_growth_targets_only_needed_components_and_observed_shop_offers():
    gear = {"slot":"副武器","name":"集束光刃","rank":5,"parts":[
        {"name":"超导激光","pool":"曙光","boss_name":"高能激光","rank":2,"owned":2,"needed":5},
        {"name":"纳米分裂弹","pool":"异形","rank":3,"owned":1,"needed":10},
    ]}
    shop = [{"name":"高能激光","stars":4,"price":8,"remaining":1}]
    result=plan_growth([gear],shop,14)
    assert (result["合成UP"],result["BOSS模式UP"]) == ("曙光","高能激光")
    assert result["星辉兑换"]["单价"] == 8
    assert plan_growth([gear],shop,7)["星辉兑换"] is None
    assert plan_growth([dict(gear,rank=4)],shop,14)["可进阶"]


def test_named_daily_budget_only_allows_approved_spending():
    run=RuntimeSession(run_id="daily_stamina_20261203")
    for kind in ("stamina","treasure_wheel","boss_sweep","boss_single","overlimit_max","overlimit_max_draco","overlimit_max_draco_revive","deep_space_cruise_revive"):
        assert run.allows_spend(kind)
    for kind in ("revive","refresh_wheel","endless_supply","team_donate","challenge_endless_group_revive"):
        assert not run.allows_spend(kind)

def test_unknown_stock_allows_reversible_up_but_leaves_starlight_unspent():
    gear={"slot":"副武器","name":"集束光刃","rank":5,"parts":[
        {"name":"超导激光","rank":2,"pool":"曙光","boss_name":"高能激光","synth_name":"雷达激光","owned":None,"needed":None},
        {"name":"纳米分裂弹","rank":3,"pool":"","owned":None,"needed":None}]}
    plan=plan_growth([gear],[{"name":"高能激光","stars":4,"remaining":1,"price":8}],14)
    assert (plan["目标本体"],plan["合成卡片"],plan["BOSS模式UP"])==("超导激光","雷达激光","高能激光")
    assert plan["星辉兑换"] is None


def test_material_font_recognizes_four_star_eight_without_guessing_unknown_digits():
    from agent.actions.advance_materials import digit_samples,stock_digits
    samples=digit_samples()
    line=np.zeros((14,26),dtype="uint8")
    for x,digit in [(0,8),(14,4)]:
        glyph=samples[digit][0]
        line[:glyph.shape[0],x:x+glyph.shape[1]]=glyph
    assert stock_digits(line)==84
    assert stock_digits(np.ones((14,25),dtype="uint8")) is None


def test_boss_quote_requires_global_quota_and_unambiguous_currency(monkeypatch):
    import cv2
    from agent.actions import boss_daily
    from agent.actions.daily_panel import Panel
    page=object.__new__(Panel)
    page.context=None
    page.image=np.zeros((1280,720,3),dtype="uint8")
    icon=cv2.imread(str(boss_daily.COST_ICON))
    page.image[859:859+icon.shape[0],467:467+icon.shape[1]]=icon
    page.items=[(190,253,335,39,"扫荡-猎杀原型体极难"),(285,740,145,43,"扫荡3次"),
                (42,798,637,33,"当前BOSS今日还可挑战3次,BOSS模式今日还可挑战3次"),
                (169,854,150,34,"扫荡需要花费：")]
    monkeypatch.setattr(boss_daily,"ocr_region_items",lambda *args:[("250",.99)])
    assert boss_daily.read_quote(page,icon)[1:4]==(3,3,250)
    monkeypatch.setattr(boss_daily,"ocr_region_items",lambda *args:[("250",.99),("50",.99)])
    assert boss_daily.read_quote(page,icon) is None
    page.items[2]=(42,798,637,33,"当前BOSS今日还可挑战3次,BOSS模式今日还可挑战2次")
    assert boss_daily.read_quote(page,icon) is None


def test_event_currency_is_read_only_on_current_event_draw_panel():
    from agent.actions.daily_panel import Panel
    from agent.actions.rotating_events import vortex_count
    page=object.__new__(Panel)
    page.items=[(135,1095,150,50,"寻宝一次"),(440,1095,150,50,"寻宝十次"),(349,810,26,32,"0")]
    assert vortex_count(page)==0
    page.items.pop(1)
    assert vortex_count(page) is None

def test_boss_reward_slots_cover_primary_and_two_newest_distinct():
    from agent.actions.boss_daily import reward_order
    assert reward_order("高能激光",["电涌离子束","斩钢碎裂弹","震击驱逐弹"])==["高能激光","电涌离子束","斩钢碎裂弹"]
    assert reward_order("电涌离子束",["电涌离子束","斩钢碎裂弹","震击驱逐弹"])==["电涌离子束","斩钢碎裂弹","震击驱逐弹"]
    assert reward_order("高能激光",["高能激光","电涌离子束"])==[]



def test_first_fleet_can_equip_from_storage_and_keep_a_different_growth_target():
    from agent.core.fleet_plan import first_fleet
    held={"群星意志":10,"守月魔殇":6,"流影永锢":5,"集束光刃":5,"彻翼巡星":10,"斩夜流萤":0}
    result=first_fleet(held,{"战机":"其他战机","装甲":"守月魔殇","副武器":"集束光刃"})
    assert result["当前上阵"]=={"战机":"群星意志","装甲":"守月魔殇","副武器":"彻翼巡星"}
    assert result["长期养成"]=={"战机":"群星意志","装甲":"流影永锢","副武器":"斩夜流萤"}


def test_quick_evolution_distinguishes_purple_result_and_tracks_all_five_ranks():
    from agent.actions.quick_evolution import PURPLE_COPIES,purple_output
    image=np.zeros((1280,720,3),dtype=np.uint8)
    image[960:982,326:350]=[60,18,45]
    assert purple_output(image)
    image[960:982,326:350]=[100,65,10]
    assert not purple_output(image)
    assert PURPLE_COPIES==(1,1,1,2,3) and 1+sum(PURPLE_COPIES)==9

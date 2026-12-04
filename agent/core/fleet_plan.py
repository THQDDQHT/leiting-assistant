from __future__ import annotations

# Guide names use different characters for the same units in some versions.
# Use the strings verified on the account for all game actions.
FIXED_AIRCRAFT = "群星意志"
FIRST_FLEET = {
    "装甲": ("流影永锢","守月魔殇","织命天衍","月华之轮","余烬潮汐"),
    "副武器": ("斩夜流萤","回光崩解","彻翼巡星","星光爆裂","裂空星陨","集束光刃"),
    "僚机": ("量子磁流炮","环能湮灭炮","极速守卫","超旋奇点","熔铁飞流","终末涡旋炮"),
}
FLEET_SOURCES = [
    "https://www.taptap.cn/moment/721055493878974633",
    "https://www.taptap.cn/moment/677867168733334992",
    "https://www.taptap.cn/moment/677442498070578387",
]


def first_fleet(inventory, equipped, preferences=None):
    """Match guide-backed alternatives to actual ownership, keeping the aircraft as the only lock."""
    preferences=FIRST_FLEET if preferences is None else preferences
    current={"战机":FIXED_AIRCRAFT}
    target={"战机":FIXED_AIRCRAFT}
    comparisons={}
    for slot in FIRST_FLEET:
        order=preferences.get(slot,FIRST_FLEET[slot])
        choices=[n for n in dict.fromkeys(order) if n in inventory]
        comparisons[slot]={n:inventory[n] for n in choices}
        if not choices:
            if slot in equipped:
                current[slot]=equipped[slot]
            continue
        # Use the most developed compatible piece immediately. At equal rank use the guide's preference.
        current[slot]=max(choices,key=inventory.get)
        target[slot]=choices[0]
    return {"固定战机":FIXED_AIRCRAFT,"当前上阵":current,"长期养成":target,
            "仓库候选":comparisons,"参考攻略":FLEET_SOURCES}


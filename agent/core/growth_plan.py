from __future__ import annotations

try:
    from typing_extensions import TypedDict, NotRequired
except ImportError:
    from typing import TypedDict, NotRequired


class GrowthPart(TypedDict):
    name: str
    pool: str
    rank: int
    owned: int | None
    needed: int | None
    boss_name: NotRequired[str]
    synth_name: NotRequired[str]


class EquippedGear(TypedDict):
    slot: str
    name: str
    rank: int
    parts: list[GrowthPart]


class ExchangeItem(TypedDict):
    name: str
    stars: int
    price: int
    remaining: int


def plan_growth(equipped: list[EquippedGear], shop: list[ExchangeItem], starlight: int | None) -> dict:
    """Turn the equipped war gods' two component ranks and verified stocks into one daily target."""
    if len({g['slot'] for g in equipped}) != len(equipped):
        raise ValueError("同一栏位只能输入一件第一队养成目标")
    protected = set()
    progress, candidates, missing = [], [], []
    provisional = []
    for gear in equipped:
        protected.add(gear["name"])
        rank = gear["rank"]
        if not 0 <= rank <= 10:
            raise ValueError("战神阶数应为 0 到 10")
        parts = gear["parts"]
        protected.update(p["name"] for p in parts)
        if rank == 10:
            continue
        if len(parts) != 2 or any(not 0 <= p["rank"] <= 5 for p in parts):
            missing.append(gear["name"] + "：需核对两件配方本体及阶数")
            continue
        cap = sum(p["rank"] for p in parts)
        if rank > cap:
            missing.append(gear["name"] + "：本体阶数与战神阶数不符")
            continue
        if cap > rank:
            progress.append({"装备":gear["name"], "当前阶数":rank, "已解锁上限":cap})
            continue
        for part in parts:
            if part["rank"] == 5:
                continue
            owned, needed = part["owned"], part["needed"]
            if owned is None or needed is None or owned < 0 or needed <= 0 or not part["pool"]:
                if part["pool"] and part.get("boss_name"):
                    provisional.append((rank, part["rank"], part["name"], part["pool"], gear["name"]))
                missing.append(part["name"] + "：需核对同品质本体持有数、下一阶用量及所属 UP")
                continue
            deficit = max(0, needed-owned)
            if not deficit:
                progress.append({"装备":part["name"], "用于":gear["name"], "下一阶用量":needed})
                continue
            candidates.append((rank, deficit, part["rank"], part["name"], part["pool"], gear["name"]))
    candidates.sort()
    result = {"可进阶":progress, "保留":sorted(protected), "待核实":missing,
              "合成UP":None, "BOSS模式UP":None, "星辉兑换":None, "候选":[]}
    for rank, deficit, _, part_name, pool, gear_name in candidates:
        result["候选"].append({"装备":gear_name,"当前阶数":rank,"缺少本体":part_name,"缺件数":deficit,"装备池":pool})
    parts_by_name={p["name"]:p for g in equipped for p in g["parts"]}
    if provisional and (not candidates or min(provisional)[0]<candidates[0][0]):
        rank,_,part_name,pool,gear_name=min(provisional)
        part=parts_by_name[part_name]
        result.update({"合成UP":pool,"合成卡片":part.get("synth_name"),"BOSS模式UP":part["boss_name"],
                       "养成部位":gear_name,"目标本体":part_name,"目标依据":"第一队培养目标及配方阶数，兑换前核对备件库存"})
    elif candidates:
        rank, deficit, _, part_name, pool, gear_name = candidates[0]
        part=parts_by_name[part_name]
        result.update({"合成UP":pool,"合成卡片":part.get("synth_name"),"BOSS模式UP":part.get("boss_name"),
                       "养成部位":gear_name,"目标本体":part_name,"目标依据":"已核对同品质库存差额"})
        # Costs and owned counts have to refer to the same base item's quality.
        matches=[i for i in shop if i["name"] == (part.get("boss_name") or part_name) and i["stars"] == 4 and
                 i["remaining"] > 0 and i["price"] > 0 and starlight is not None and i["price"] <= starlight]
        if len(matches)==1:
            result["星辉兑换"]={"名称":matches[0]["name"],"单价":matches[0]["price"],"数量":1,"兑换后":"重新盘点"}
    return result

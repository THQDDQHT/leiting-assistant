from agent.core.ocr_utils import (
    contains_all_keywords,
    extract_integers,
    extract_single_exact_price,
    parse_fighter_power,
    parse_progress_fraction,
    parse_remaining_count,
)


def test_extract_integers_handles_commas_and_fullwidth_spaces():
    assert extract_integers("战力 12,345　金币 6，789") == [12345, 6789]


def test_extract_single_exact_price_rejects_ambiguous_or_unexpected():
    assert extract_single_exact_price(["200"], [200]) == 200
    assert extract_single_exact_price(["40钻"], [40]) == 40
    # 出现多个数字必须拒绝
    assert extract_single_exact_price(["40", "60"], [40, 60]) is None
    # 价格不在白名单必须拒绝
    assert extract_single_exact_price(["60"], [40]) is None
    assert extract_single_exact_price(["免费"], [40]) is None


def test_parse_progress_fraction():
    frac = parse_progress_fraction("完成挑战 9 / 12")
    assert frac is not None
    assert (frac.current, frac.total, frac.remaining) == (9, 12, 3)
    assert parse_progress_fraction("15/12") is None


def test_parse_remaining_count():
    assert parse_remaining_count("今日剩余：3") == 3
    assert parse_remaining_count("剩余次数 0") == 0
    assert parse_remaining_count("次数用尽") == 0
    assert parse_remaining_count("2/3") == 2


def test_parse_fighter_power_and_keywords():
    assert parse_fighter_power("LV.90 战力 185,420") == 185420
    assert parse_fighter_power("LV.90") is None
    assert contains_all_keywords(["超限挑战", "试用[MAX]装备"], ["超限挑战", "试用"])
    assert not contains_all_keywords(["普通挑战"], ["超限挑战"])

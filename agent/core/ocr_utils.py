from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Optional, Sequence


@dataclass(frozen=True)
class ProgressFraction:
    current: int
    total: int

    @property
    def remaining(self) -> int:
        return max(0, self.total - self.current)


def extract_integers(text: str) -> list[int]:
    """从 OCR 文本中提取所有非负整数，自动清理千分位逗号与常见全角空格。"""
    if not text:
        return []
    cleaned = text.replace(",", "").replace("，", "").replace("\u3000", " ")
    return [int(match.group(0)) for match in re.finditer(r"\d+", cleaned)]


def extract_single_exact_price(
    texts: Sequence[str],
    allowed_costs: Sequence[int],
) -> Optional[int]:
    """仅当文本集合中唯一且精确地出现一个允许的价格时返回该价格，否则返回 None。

    用于买体力、200 钻 MAX 试用、40 钻复活等扣钻确认场景：
    - 出现多个不同数字 -> 返回 None（防误读）
    - 出现的数字不在 allowed_costs -> 返回 None（防价格阶梯变化或读错）
    """
    allowed_set = {int(c) for c in allowed_costs}
    found: set[int] = set()
    for text in texts:
        for value in extract_integers(text):
            found.add(value)
    if len(found) != 1:
        return None
    price = next(iter(found))
    return price if price in allowed_set else None


def parse_progress_fraction(text: str, *, max_total: int = 999) -> Optional[ProgressFraction]:
    """解析形如 `9/12`、`完成挑战 6 / 12`、`今日剩余 2/3` 的进度分数。"""
    if not text:
        return None
    match = re.search(r"(\d{1,3})\s*[/／]\s*(\d{1,3})", text)
    if not match:
        return None
    current = int(match.group(1))
    total = int(match.group(2))
    if total <= 0 or total > max_total or current > total:
        return None
    return ProgressFraction(current=current, total=total)


def parse_remaining_count(text: str) -> Optional[int]:
    """解析类似 `今日剩余：3`、`本周剩余 1 次`、`剩余次数 2`、`次数用尽` 的剩余次数。"""
    if not text:
        return None
    normalized = re.sub(r"\s+", "", text)
    if any(token in normalized for token in ("次数用尽", "已用完", "已用尽", "今日已满", "关闭时间")):
        return 0
    match = re.search(r"(?:今日|本周)?剩余(?:次数)?[:：]?(\d{1,3})", normalized)
    if match:
        return int(match.group(1))
    frac = parse_progress_fraction(normalized, max_total=99)
    if frac is not None:
        return frac.current
    return None


def parse_ticket_count(text: str) -> Optional[int]:
    """解析类似 `x 4`、`×4`、`X 0` 的挑战门票/入场券数量，自动忽略「0点重置」噪声。"""
    if not text:
        return None
    cleaned = re.sub(r"每日凌晨\s*0\s*点重置|0\s*点重置|0\s*点", "", text)
    normalized = re.sub(r"\s+", "", cleaned)
    match = re.search(r"[xX×\*](\d{1,3})", normalized)
    if match:
        return int(match.group(1))
    nums = extract_integers(normalized)
    if len(nums) == 1 and 0 <= nums[0] <= 99:
        return nums[0]
    return None


def parse_fighter_power(
    text: str,
    *,
    minimum: int = 1000,
    maximum: int = 9_999_999,
) -> Optional[int]:
    """解析巡航战机战力，过滤明显噪声数字。"""
    candidates = [n for n in extract_integers(text) if minimum <= n <= maximum]
    if not candidates:
        return None
    return max(candidates)


def contains_all_keywords(texts: Iterable[str], required_keywords: Sequence[str]) -> bool:
    """检查合并后的 OCR 文本是否包含全部必须语义词条。"""
    if not required_keywords:
        return True
    merged = "".join(t.strip() for t in texts if t)
    return all(keyword in merged for keyword in required_keywords)

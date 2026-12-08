from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Sequence

import numpy as np

from agent.actions.combat_pilot import PilotConfig, run_single_battle
from agent.actions.session_reporter import capture_task_evidence_image
from agent.actions.sweep_planner import _collect_ocr_boxes, is_orange_button_active_bgr
from agent.combat.dodge_planner import DodgeConfig
from agent.core.ocr_utils import extract_integers
from agent.core.runtime_state import SESSION
from agent.core.stop import stop_requested
from agent.core.ui_guards import get_controller, is_modal_safe_to_confirm, screen_has_spend_risk
from agent.recognitions.cruise_equation_reco import (
    QUALITY_RANK,
    EquationCardCandidate,
    estimate_card_quality_bgr,
)
from agent.recognitions.diamond_price_reco import ocr_region_texts

logger = logging.getLogger(__name__)

TASK = "challenge_evil_arena"

# 全员恶人（恶人竞技场）主流终极 debuff 方程合成配方（来源：TapTap 玩家实测合成表）
# 每个终极方程定义：
# - ultimate: 终极方程关键词
# - tier2: 合成终极所需的二阶组件及需要数量
# - tier1: 解锁二阶组件所需的一阶前置及需要数量
# - priority: 路线基础优先级（磁力干扰最快成型 Lv7，其次扣血三件套与彗星陨石流）
@dataclass(frozen=True)
class DebuffRecipeChain:
    name: str
    ultimate: str
    tier2: dict[str, int]
    tier1: dict[str, int]
    priority: int


DEBUFF_RECIPE_CHAINS: tuple[DebuffRecipeChain, ...] = (
    DebuffRecipeChain(
        name="磁力干扰流",
        ultimate="磁力干扰",
        tier2={"暴走衰变": 2, "护盾衰变": 2},
        tier1={"战机变大": 1, "导弹": 1},
        priority=108,
    ),
    DebuffRecipeChain(
        name="弹幕重复神技",
        ultimate="弹幕重复",
        tier2={"弹幕滞留": 2},
        tier1={},
        priority=104,
    ),
    DebuffRecipeChain(
        name="彗星陨石流",
        ultimate="彗星",
        tier2={"一排陨石": 1, "陨石分裂": 1},
        tier1={"陨石": 1, "陨石数量": 2, "陨石血量": 2, "陨石CD": 1},
        priority=100,
    ),
    DebuffRecipeChain(
        name="终极魔神流",
        ultimate="终极魔神",
        tier2={"BOSS血量": 3, "暴走衰变": 2},
        tier1={"小兵血量": 2, "陨石": 1, "战机变大": 1},
        priority=96,
    ),
    DebuffRecipeChain(
        name="精准制导流",
        ultimate="精准制导",
        tier2={"横向导弹": 2, "导弹追踪": 1},
        tier1={"导弹": 1, "导弹数量": 2, "导弹CD": 2},
        priority=88,
    ),
    DebuffRecipeChain(
        name="错误进化流",
        ultimate="错误进化",
        tier2={"毒奶": 2, "副武器减攻击": 3},
        tier1={"重伤": 1, "爆弹CD": 1},
        priority=83,
    ),
    DebuffRecipeChain(
        name="静滞打击流",
        ultimate="静滞打击",
        tier2={"毒奶": 2, "战机减攻击": 3},
        tier1={"重伤": 1, "爆弹CD": 1, "弹幕": 1},
        priority=80,
    ),
    DebuffRecipeChain(
        name="引擎过载流",
        ultimate="引擎过载",
        tier2={"毒奶": 2, "僚机减攻击": 3},
        tier1={"重伤": 1, "爆弹CD": 1, "激光": 1},
        priority=78,
    ),
    DebuffRecipeChain(
        name="激光生死门流",
        ultimate="激光生死门",
        tier2={"激光长度": 2, "激光速度": 2},
        tier1={"激光": 1, "激光伤害": 2, "激光数量": 2, "激光CD": 1},
        priority=75,
    ),
    DebuffRecipeChain(
        name="暗黑再现流",
        ultimate="暗黑再现",
        tier2={"毒奶": 2, "BOSS血量": 3, "黑暗侵扰": 1},
        tier1={"黑水晶": 1, "黑磁力": 1, "重伤": 1, "小兵血量": 2},
        priority=70,
    ),
)

# 别名归一化（基于 2026-12-06 实机全员恶人 maafw.log 抓取的真实卡名 + 描述关键词 + OCR 异体字）
DEBUFF_ALIASES: dict[str, tuple[str, ...]] = {
    "磁力干扰": ("磁力干扰",),
    "错误进化": ("错误进化", "暴走扣血"),
    "静滞打击": ("静滞打击", "不动扣血"),
    "引擎过载": ("引擎过载", "移动扣血"),
    "彗星": ("彗星",),
    "精准制导": ("精准制导",),
    "终极魔神": ("终极魔神",),
    "激光生死门": ("激光生死门", "生死门"),
    "暗黑再现": ("暗黑再现",),
    "弹幕重复": ("弹幕重复", "重复一轮", "额外重复"),
    "暴走衰变": ("暴走衰变", "暴走时间-"),
    "护盾衰变": ("护盾衰变", "量子熵减", "量子护盾时间"),
    "毒奶": ("毒奶", "腐化", "污染水晶", "恢复变为", "恢复生命时扣", "治疗反噬", "反向恢复"),
    "副武器减攻击": ("副武器减攻击", "副武器降攻", "副武减攻", "副武器攻击", "虚弱副武器"),
    "战机减攻击": ("战机减攻击", "战机降攻", "战机攻击", "虚弱战机"),
    "僚机减攻击": ("僚机减攻击", "僚机降攻", "僚机攻击", "虚弱僚机"),
    "一排陨石": ("一排陨石", "陨石潮", "发射一排陨石"),
    "陨石分裂": ("陨石分裂", "被摧毁后会分裂", "摧毁后会分裂"),
    "横向导弹": ("横向导弹", "两侧发射导弹", "横向发射"),
    "导弹追踪": ("导弹追踪", "追踪导弹", "制导导弹"),
    "BOSS血量": ("巨型首领", "装甲首领", "对手的boss血量", "boss血量", "首领血量"),
    "激光长度": ("激光长度", "激光延长", "超长激光"),
    "激光速度": ("激光速度", "激光加速", "极速激光"),
    "黑暗侵扰": ("黑暗侵扰",),
    "战机变大": ("战机变大", "战机放大", "体积变大", "畸变战机", "骑变战机", "琦变战机", "奇变战机", "使对手战机放"),
    "重伤": ("重伤", "生命值恢复效果"),
    "爆弹CD": ("爆弹cd", "爆弹冷却", "炸弹冷却", "爆弹迟滞", "爆弾迟滞"),
    "导弹CD": ("导弹冷却", "导弹cd", "导弹频增", "导弹发射间隔"),
    "导弹数量": ("导弹数量", "导弹群"),
    "陨石CD": ("陨石cd", "陨石冷却", "陨石频增", "陨石发射间隔", "陨发射间隔"),
    "陨石数量": ("陨石数量", "陨石群"),
    "陨石血量": ("陨石血量", "陨石装甲"),
    "激光CD": ("激光cd", "激光冷却", "激光频增", "激光发射间隔"),
    "激光伤害": ("激光伤害", "激光强化", "强能激光"),
    "激光数量": ("激光数量", "激光群"),
    "小兵血量": ("小兵血量", "敌机血量", "装甲敌机", "普通敌机血量"),
    "黑磁力": ("黑磁力",),
    "黑水晶": ("黑水晶",),
    "弹幕滞留": ("弹幕滞留", "弾幕滞留", "弹幕迟滞", "弹幕移速"),
    "弹幕": ("精神攻击", "弹幕群", "弾幕群", "向对手发射3条"),
    "导弹": ("导弹每20秒", "向对手发射2枚", "向对发射2枚"),
    "陨石": ("陨石每15秒", "向对手发射2颗", "向对发射2颗"),
    "激光": ("激光每15秒", "向对手发射2道", "向对发射2道"),
}

# 复仇方程（「选择复仇方程」，复活后三选一强力反击增益）优先级表：
# 恶魔契约（每击败2次BOSS恢复1次复活，上限3次）是高上限核心翻盘神卡，排 T0 第一顺位；
# 残军首领（BOSS登场掉50%血）与恶魔契约绝配，排 T0 第二顺位；其次高效暴走/医疗水晶/龙套克星。
REVENGE_EQUATION_RULES: tuple[tuple[str, tuple[str, ...], int, str], ...] = (
    ("恶魔契约", ("恶魔契约", "每击败2次boss", "败2次boss", "上限3次", "复活次数归0"), 1000, "T0核心：恶魔契约（击杀BOSS刷复活）"),
    ("残军首领", ("残军首领", "损失50%血量", "boss登场"), 930, "T0强推：残军首领（BOSS半血登场）"),
    ("高效暴走", ("高效暴走", "基础武器等级", "暴走时间+"), 860, "T1强攻：高效暴走"),
    ("医疗水晶", ("医疗水晶", "拾取100个水晶", "恢复30%血量"), 800, "T1续航：医疗水晶"),
    ("龙套克星", ("龙套克星", "对普通敌机伤害"), 740, "T1速升：龙套克星"),
    ("量子爆弹", ("量子爆弹", "量子爆弾", "10秒量子护盾", "爆弹会激活10秒"), 660, "T2保命：量子爆弹"),
    ("武器升级", ("武器升级",), 640, "T2火力：武器升级"),
    ("陨石克星", ("陨石克星", "对所有陨石伤害"), 620, "T2清障：陨石克星"),
    ("隐形战机", ("隐形战机", "不再被导弹跟踪"), 580, "T2防导：隐形战机"),
)


def identify_revenge_key(text: str) -> tuple[str, int, str]:
    cleaned = re.sub(r"\s+", "", text or "").lower()
    if not cleaned:
        return ("", 0, "")
    for canon, aliases, score, reason in REVENGE_EQUATION_RULES:
        if any(a.lower() in cleaned for a in aliases):
            return (canon, score, reason)
    return ("", 0, "")


def choose_revenge_card(candidates: Sequence[EquationCardCandidate]) -> tuple[EquationCardCandidate, str, str]:
    if not candidates:
        raise ValueError("复仇方程候选卡不能为空")
    scored: list[tuple[tuple[int, int, int], str, str, EquationCardCandidate]] = []
    for c in candidates:
        key, base_score, reason = identify_revenge_key(c.text)
        qual = QUALITY_RANK.get(c.quality, 0) * 15
        total = base_score + qual
        if not key:
            reason = f"未收录复仇方程({c.text[:14] or c.quality})"
        scored.append(((total, len(c.text.strip()), -c.index), key or "复仇方程", reason, c))
    scored.sort(key=lambda item: item[0], reverse=True)
    _, key, reason, chosen = scored[0]
    return chosen, key, reason

# 按关键词长度降序匹配，避免「导弹数量」被「导弹」截胡、「陨石分裂」被「陨石」截胡
_SORTED_CANONICAL_PATTERNS: list[tuple[str, str]] = sorted(
    [(alias.lower(), canon) for canon, aliases in DEBUFF_ALIASES.items() for alias in aliases],
    key=lambda pair: len(pair[0]),
    reverse=True,
)


def identify_debuff_key(text: str) -> str:
    """将卡牌 OCR 文本归一化为标准 debuff 组件键。

    注意：对基础召唤词（「导弹/陨石/激光/弹幕」）严格限制为整词或基础发射句式，
    防止未收录高阶紫/金卡因描述中提到「陨石/导弹/激光」被误判为已满的一阶卡！
    """
    cleaned = re.sub(r"\s+", "", text or "").lower()
    if not cleaned:
        return ""
    for alias, canon in _SORTED_CANONICAL_PATTERNS:
        if alias in cleaned:
            return canon
    if cleaned in ("导弹", "陨石", "激光", "弹幕"):
        return cleaned
    if m := re.match(r"^\d*(导弹|陨石|激光)每\d+秒", cleaned):
        return m.group(1)
    return ""


@dataclass
class EvilArenaEquationPlanner:
    """局内有状态的「全员恶人」debuff 方程合成规划器。

    - 实时记录本局已选各组件次数；
    - 出现终极合成方程必优先秒选；
    - 优先补齐当前已有进展的合成链所缺二阶/一阶前置；
    - 已满足上限的前置不再重复浪费卡位，自动转向其他强力干扰 debuff。
    """

    picked: dict[str, int] = field(default_factory=dict)
    history: list[str] = field(default_factory=list)

    def reset(self) -> None:
        self.picked.clear()
        self.history.clear()

    def record_pick(self, key: str) -> None:
        if key:
            self.picked[key] = self.picked.get(key, 0) + 1
            self.history.append(key)

    def _chain_progress(self, chain: DebuffRecipeChain) -> int:
        score = 0
        for comp, req in chain.tier2.items():
            score += min(self.picked.get(comp, 0), req) * 90
        for comp, req in chain.tier1.items():
            score += min(self.picked.get(comp, 0), req) * 40
        return score

    def score_candidate(self, card: EquationCardCandidate) -> tuple[int, str, str]:
        """返回 (分值, 识别键, 理由)。按合成链完成度比例聚焦加权，并给短合成链（如 2 卡弹幕重复、6 卡磁力干扰）紧凑度加成。"""
        key = identify_debuff_key(card.text)
        qual_bonus = QUALITY_RANK.get(card.quality, 0) * 12
        if not key:
            # 未收录的高品质紫/金卡给予保底权重，避免输给已满上限的一阶重复卡（25分）
            rarity_fallback = 520 if card.quality == "gold" else (240 if card.quality == "purple" else 0)
            return (rarity_fallback + qual_bonus, "", f"未收录词条回退({card.text[:16] or card.quality})")

        best_score = qual_bonus
        best_reason = f"通用干扰({key})"

        # 神级非终极方程：弹幕重复一轮（全召唤物双倍，必拿）
        if key == "弹幕重复":
            best_score = max(best_score, 1480 + qual_bonus)
            best_reason = "神级方程：弹幕重复（全召唤物双倍）"

        have = self.picked.get(key, 0)
        for chain in DEBUFF_RECIPE_CHAINS:
            prog = self._chain_progress(chain)
            total_req = sum(chain.tier1.values()) + sum(chain.tier2.values())
            done_req = sum(min(self.picked.get(c, 0), r) for c, r in chain.tier1.items()) + sum(
                min(self.picked.get(c, 0), r) for c, r in chain.tier2.items()
            )
            ratio = (done_req / total_req) if total_req > 0 else 0.0
            focus_bonus = (int(round(260 * ratio)) + (120 if done_req >= 2 else 0)) if done_req > 0 else 0
            compact_bonus = max(0, (8 - total_req) * 22) if total_req > 0 else 0

            if key == chain.ultimate:
                s = 1550 + chain.priority + prog + qual_bonus
                if s > best_score:
                    best_score = s
                    best_reason = f"终极方程成型：{chain.ultimate}"
            elif key in chain.tier2:
                req = chain.tier2[key]
                if have < req:
                    s = 680 + chain.priority + prog + focus_bonus + compact_bonus + qual_bonus
                    if s > best_score:
                        best_score = s
                        best_reason = f"补齐{chain.name}二阶前置：{key}({have + 1}/{req})"
                else:
                    s = 45 + qual_bonus
                    if s > best_score:
                        best_score = s
                        best_reason = f"{key}已满前置，保留备选"
            elif key in chain.tier1:
                req = chain.tier1[key]
                if have < req:
                    s = 300 + chain.priority + prog + focus_bonus + compact_bonus + qual_bonus
                    if s > best_score:
                        best_score = s
                        best_reason = f"补齐{chain.name}一阶前置：{key}({have + 1}/{req})"
                else:
                    s = 25 + qual_bonus
                    if s > best_score:
                        best_score = s
                        best_reason = f"{key}已达前置要求"

        return (best_score, key, best_reason)

    def choose(self, candidates: Sequence[EquationCardCandidate]) -> tuple[EquationCardCandidate, str, str]:
        if not candidates:
            raise ValueError("候选卡列表不能为空")
        non_empty = [c for c in candidates if c.text.strip() or c.quality != "unknown"]
        pool = non_empty if non_empty else list(candidates)
        scored = [(self.score_candidate(c), c) for c in pool]
        # 按评分降序 -> 文本丰富度降序 -> 卡位左到右自然序（不再固定偏中间卡位 1）
        scored.sort(key=lambda item: (item[0][0], len(item[1].text.strip()), -item[1].index), reverse=True)
        (_, key, reason), chosen = scored[0]
        return chosen, key, reason


def try_pick_evil_arena_card(
    context: Any,
    controller: Any,
    image: Any,
    planner: EvilArenaEquationPlanner,
    drag: Any = None,
) -> bool:
    """识别并选择「全员恶人」局内三选一弹窗：

    - 实机顶部标题位于 [100, 15, 520, 130]：
      1) 「选择复仇方程」（复活后强力增益，优先恶魔契约/残军首领/高效暴走/医疗水晶）
      2) 「给对手使坏」（恶行 debuff 方程合成，含剩余可选次数）
    - 交互严格两步：先等进场动画稳态再读三卡 -> 点卡面 (cx, 440) -> 严格点正下方对应列「选择」按钮 (y≈686)。
    """
    top_hdr_texts, _ = ocr_region_texts(context, image, [100, 15, 520, 130])
    top_merged = "".join(top_hdr_texts).replace(" ", "")
    is_revenge = any(tok in top_merged for tok in ("选择复仇方程", "复仇方程"))
    is_debuff_hdr = any(
        tok in top_merged
        for tok in (
            "给对手使坏",
            "选择恶行",
            "恶行方程",
            "选择方程",
            "选择干扰",
            "干扰方程",
            "施加恶行",
            "剩余可选次数",
        )
    )

    # 实机校准（2026-12-06 maafw.log）：三张卡位于 y≈310..570，卡名 y≈365，描述 y≈476..525，点击中心 y=440
    card_rois = [[15, 310, 225, 260], [247, 310, 225, 260], [480, 310, 225, 260]]

    def _read_three_cards(frame: Any) -> list[EquationCardCandidate]:
        boxes = _collect_ocr_boxes(context, frame, "", [15, 310, 690, 270])
        buckets: list[list[str]] = [[], [], []]
        for bx, _by, bw, _bh, btxt in boxes:
            cx_box = bx + bw // 2
            col = 0 if cx_box < 245 else (1 if cx_box < 475 else 2)
            buckets[col].append(btxt)
        out: list[EquationCardCandidate] = []
        for idx, roi in enumerate(card_rois):
            x, y, w, h = roi
            crop = frame[y : y + h, x : x + w] if isinstance(frame, np.ndarray) else None
            quality = estimate_card_quality_bgr(crop) if crop is not None else "unknown"
            out.append(
                EquationCardCandidate(
                    index=idx,
                    roi=(x, y, w, h),
                    text="".join(buckets[idx]),
                    quality=quality,
                )
            )
        return out

    if not is_revenge and not is_debuff_hdr:
        # 若顶部明确为 PVP 激战 HUD（VS / Lv / 得分），绝不对战场弹幕区跑三卡 OCR（避免拖慢避弹帧率）
        if any(hud_tok in top_merged for hud_tok in ("VS", "vs", "Lv", "LV", "得分")):
            return False
        # 仅在非激战 HUD 且标题偶发漏字时，单次扫卡区确认至少 2 列命中已知复仇/恶行卡词条
        probe_cards = _read_three_cards(image)
        rev_hits = sum(1 for c in probe_cards if identify_revenge_key(c.text)[0])
        deb_hits = sum(1 for c in probe_cards if identify_debuff_key(c.text))
        if rev_hits >= 2:
            is_revenge = True
        elif deb_hits >= 2:
            is_debuff_hdr = True
        else:
            return False

    if drag is not None:
        drag.release_all()

    # 关键防抖：刚切出选卡界面或连选切换时等待 0.28s 让三张卡滑入落定，再重新截屏读取清晰卡面
    time.sleep(0.28)
    controller.post_screencap().wait()
    stable_img = controller.cached_image
    # 二次核对顶部标题（避免正好处于从「选择复仇方程」切到「给对手使坏」的过渡帧！）
    stable_hdr, _ = ocr_region_texts(context, stable_img, [100, 15, 520, 130])
    stable_hdr_merged = "".join(stable_hdr).replace(" ", "")
    if any(tok in stable_hdr_merged for tok in ("选择复仇方程", "复仇方程")):
        is_revenge = True
    elif any(tok in stable_hdr_merged for tok in ("给对手使坏", "选择恶行", "恶行方程")):
        is_revenge = False

    candidates = _read_three_cards(stable_img)
    # 至少 2 张卡面有有效文本，避免最后一张卡收起动画残影被重复计次
    if sum(1 for c in candidates if c.text.strip()) < 2:
        return False

    if is_revenge:
        chosen, key, reason = choose_revenge_card(candidates)
        kind_tag = "复仇方程"
    else:
        chosen, key, reason = planner.choose(candidates)
        kind_tag = "恶行debuff"

    cx = chosen.roi[0] + chosen.roi[2] // 2
    cy = chosen.roi[1] + chosen.roi[3] // 2
    before_joined = "".join(c.text for c in candidates)
    card_brief = " | ".join(f"[{c.index}]{c.text[:14]}" for c in candidates)

    # 第一步：点击目标卡面放大选中
    controller.post_click(cx, cy).wait()
    time.sleep(0.45)

    # 第二步：严格在所选卡正下方对应列 [cx-115, 600, 230, 160] 寻找「选择」按钮（实测 y≈686）
    controller.post_screencap().wait()
    col_x = max(0, cx - 115)
    col_w = min(720 - col_x, 230)
    confirm_hits = _collect_ocr_boxes(
        context,
        controller.cached_image,
        r"^选\s*择$|确认选择|^确\s*定$|^确\s*认$",
        [col_x, 600, col_w, 175],
    )
    clicked_confirm = False
    if confirm_hits:
        bx, by, bw, bh, _ = confirm_hits[0]
        controller.post_click(bx + bw // 2, by + bh // 2).wait()
        clicked_confirm = True
        time.sleep(0.65)
    else:
        # 若该列尚未弹出「选择」（偶发进场动画未落定），补点一次卡面再查正下方「选择」
        controller.post_click(cx, cy).wait()
        time.sleep(0.45)
        controller.post_screencap().wait()
        confirm_hits2 = _collect_ocr_boxes(
            context,
            controller.cached_image,
            r"^选\s*择$|确认选择|^确\s*定$|^确\s*认$",
            [col_x, 600, col_w, 175],
        )
        if confirm_hits2:
            bx, by, bw, bh, _ = confirm_hits2[0]
            controller.post_click(bx + bw // 2, by + bh // 2).wait()
            clicked_confirm = True
            time.sleep(0.65)
    if not clicked_confirm:
        after_cards = _read_three_cards(controller.cached_image)
        after_joined = "".join(c.text for c in after_cards)
        if not after_joined or after_joined == before_joined:
            logger.warning("全员恶人[%s]点击卡位 %d (%d,%d) 未出现对应列「选择」按钮，跳过计次（三卡：%s）", kind_tag, chosen.index, cx, cy, card_brief)
            return False

    if not is_revenge:
        planner.record_pick(key)
        logger.info("全员恶人[恶行]选卡卡位 %d：%s（已选 %d 张；三卡：%s）", chosen.index, reason, len(planner.history), card_brief)
    else:
        logger.info("全员恶人[复仇]选卡卡位 %d：%s（三卡：%s）", chosen.index, reason, card_brief)
    return True


def _is_evil_arena_lobby(context: Any, img: Any) -> bool:
    top, _ = ocr_region_texts(context, img, [0, 20, 720, 320])
    bot, _ = ocr_region_texts(context, img, [130, 1115, 460, 130])
    top_merged = "".join(top)
    bot_merged = "".join(bot)
    has_top = any(
        k in top_merged
        for k in (
            "战神之力",
            "本期最高",
            "活动时间",
            "全员恶人",
            "全员怒",
            "全员惑",
            "全领恶人",
            "全恶人",
            "诸神之战",
            "竞技场",
            "亮技场",
        )
    )
    has_bot = any(k in bot_merged for k in ("自由匹配", "锁定战力", "当前战力", "友谊"))
    return has_top and has_bot


def _enter_evil_arena_from_home(context: Any, controller: Any) -> bool:
    """从首页右侧展开活动栏并进入「诸神之战 · 全员恶人竞技场」。"""
    for attempt in range(4):
        if stop_requested():
            return False
        controller.post_screencap().wait()
        img = controller.cached_image
        if _is_evil_arena_lobby(context, img):
            # 若误弹出「类型 / 介绍」物品详情提示窗（如钻石详情），优先点右上蓝 X (608, 274) 关闭
            tip, _ = ocr_region_texts(context, img, [150, 290, 420, 250])
            if "类型" in "".join(tip) and "介绍" in "".join(tip):
                controller.post_click(608, 274).wait()
                time.sleep(0.6)
                continue
            return True
        # 检查右侧展开区是否已有「全员恶人 / 诸神之战」（PP-OCRv5 常将花体字识为「全员怒 / 全员惑 / 诸之战」）
        hits = _collect_ocr_boxes(context, img, "全员恶人|全员怒|全员惑|全领恶人|诸神之战|诸之战", [470, 170, 250, 355])
        if hits:
            hx, hy, hw, hh, _ = hits[-1]
            controller.post_click(hx + hw // 2, hy + hh // 2).wait()
            time.sleep(2.2)
            controller.post_screencap().wait()
            if _is_evil_arena_lobby(context, controller.cached_image):
                return True
            continue
        # 若未展开，先点右上角活动横幅 (595, 240) 展开下拉卡，再立刻核对并点击下方「诸神之战 全员恶人」
        if attempt < 3:
            controller.post_click(595, 240).wait()
            time.sleep(0.95)
            controller.post_screencap().wait()
            expanded_img = controller.cached_image
            if _is_evil_arena_lobby(context, expanded_img):
                return True
            hits2 = _collect_ocr_boxes(context, expanded_img, "全员恶人|全员怒|全员惑|全领恶人|诸神之战|诸之战", [470, 385, 250, 140])
            if hits2:
                hx, hy, hw, hh, _ = hits2[0]
                controller.post_click(hx + hw // 2, hy + hh // 2).wait()
                time.sleep(2.2)
                controller.post_screencap().wait()
                if _is_evil_arena_lobby(context, controller.cached_image):
                    return True
    return False


def _read_arena_score(context: Any, img: Any) -> int | None:
    texts, _ = ocr_region_texts(context, img, [20, 240, 175, 100])
    nums = extract_integers(" ".join(texts))
    return nums[0] if nums else None


def _dismiss_arena_popups(context: Any, controller: Any, max_steps: int = 6) -> None:
    for _ in range(max_steps):
        if stop_requested():
            break
        controller.post_screencap().wait()
        img = controller.cached_image
        if _is_evil_arena_lobby(context, img):
            # 若误弹出「类型 / 介绍」物品详情提示窗（如钻石详情），优先点右上蓝 X (608, 274) 关闭
            tip, _ = ocr_region_texts(context, img, [150, 290, 420, 250])
            if "类型" in "".join(tip) and "介绍" in "".join(tip):
                controller.post_click(608, 274).wait()
                time.sleep(0.6)
                continue
            return
        body, _ = ocr_region_texts(context, img, [60, 300, 600, 420])
        if screen_has_spend_risk(body, image=img):
            cancel = _collect_ocr_boxes(context, img, "取\\s*消", [60, 620, 320, 260])
            if cancel:
                cx, cy, cw, ch, _ = cancel[0]
                controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                time.sleep(0.8)
                continue
            break
        safe_btn = _collect_ocr_boxes(
            context,
            img,
            r"^领\s*取$|^继\s*续$|点击屏幕继续|知道了|返回大厅",
            [80, 660, 560, 560],
        )
        if safe_btn:
            bx, by, bw, bh, _ = safe_btn[0]
            controller.post_click(bx + bw // 2, by + bh // 2).wait()
            time.sleep(0.9)
            continue
        conf_btn = _collect_ocr_boxes(context, img, r"^确\s*定$|^确\s*认$", [80, 660, 560, 560])
        if conf_btn:
            all_btns = _collect_ocr_boxes(context, img, r"^取\s*消$|^确\s*定$|^确\s*认$", [60, 620, 600, 320])
            if is_modal_safe_to_confirm(body, image=img, all_boxes=all_btns):
                bx, by, bw, bh, _ = conf_btn[0]
                controller.post_click(bx + bw // 2, by + bh // 2).wait()
                time.sleep(0.9)
                continue
            break
        mid, _ = ocr_region_texts(context, img, [80, 180, 560, 520])
        if any(k in "".join(mid) for k in ("恭喜获得", "获得奖励", "战斗胜利", "战斗失败", "胜利", "失败", "结算", "名次", "声望")):
            controller.post_click(360, 1110).wait()
            time.sleep(0.9)
            continue
        break


def _claim_arena_milestones(context: Any, controller: Any, *, score: int | None = None) -> int:
    """仅尝试领取顶部声望里程碑条中「已达成（score >= 目标分）且未打绿勾」的奖励，绝不点击未达标格子弹物品说明框。"""
    if score is None or score <= 0:
        return 0
    claimed = 0
    controller.post_screencap().wait()
    img = controller.cached_image
    if not _is_evil_arena_lobby(context, img):
        return 0
    # 实测里程碑槽位位于 y≈282，下方数字位于 y≈300..345；按槽位中心逐格读出目标分数并严格核对 score >= target
    for x in (225, 323, 424, 524, 624):
        if stop_requested():
            break
        controller.post_screencap().wait()
        img = controller.cached_image
        if not _is_evil_arena_lobby(context, img):
            break
        lbl_txt, _ = ocr_region_texts(context, img, [x - 42, 298, 84, 50])
        nums = extract_integers(" ".join(lbl_txt))
        if not nums or score < nums[0]:
            continue
        # 跳过已打绿色对勾的格子
        if not isinstance(img, np.ndarray) or img.ndim != 3 or img.shape[0] < 310 or img.shape[1] < x + 18:
            continue
        patch = img[262:302, x - 18 : x + 18].astype(int)
        b, g, r = patch.transpose(2, 0, 1)
        if ((g > 155) & (g - r > 55) & (g - b > 55)).mean() > 0.08:
            continue
        controller.post_click(x, 282).wait()
        time.sleep(0.75)
        controller.post_screencap().wait()
        after = controller.cached_image
        tip, _ = ocr_region_texts(context, after, [150, 290, 420, 250])
        if "类型" in "".join(tip) and "介绍" in "".join(tip):
            controller.post_click(608, 274).wait()
            time.sleep(0.55)
            continue
        if _collect_ocr_boxes(context, after, "恭喜获得|获得奖励|领取", [100, 170, 520, 960]):
            claimed += 1
            _dismiss_arena_popups(context, controller, max_steps=3)
    return claimed


try:
    from maa.agent.agent_server import AgentServer
    from maa.context import Context
    from maa.custom_action import CustomAction

    @AgentServer.custom_action("LtEvilArenaDirectorAction")
    class LtEvilArenaDirectorAction(CustomAction):
        """「诸神之战 · 全员恶人竞技场」零钻自动对局调度器：

        1. 首页展开活动入口进入全员恶人竞技场（未开放则安全跳过）；
        2. 按有状态 debuff 合成公式（磁力干扰 / 错误进化 / 静滞打击 / 引擎过载 / 彗星 / 精准制导等）自动选卡；
        3. 免费「自由匹配」+ GPU YOLO 实时避弹实战，0 钻支出、不改用户装备预设，赛后顺手领顶部声望奖励。
        """

        def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
            param = json.loads(argv.custom_action_param or "{}") or {}
            max_matches = max(1, int(param.get("max_matches", 2)))
            battle_timeout_s = float(param.get("battle_timeout_seconds", 1800.0))
            match_wait_s = float(param.get("match_wait_seconds", 60.0))
            controller = get_controller(context)

            if not _enter_evil_arena_from_home(context, controller):
                msg = "全员恶人竞技场当前未开放或入口未出现，已安全跳过"
                SESSION.add_note(msg)
                SESSION.update_task_evidence(
                    TASK,
                    status="skipped",
                    message=msg,
                    metrics={"活动状态": "未开放"},
                )
                return True

            controller.post_screencap().wait()
            score_before = _read_arena_score(context, controller.cached_image)
            milestones_claimed = _claim_arena_milestones(context, controller, score=score_before)

            matches_played = 0
            wins = 0
            equations_total = 0
            picked_summary: list[str] = []
            incomplete_reason = ""

            for match_idx in range(1, max_matches + 1):
                if stop_requested():
                    break
                _dismiss_arena_popups(context, controller, max_steps=6)
                controller.post_screencap().wait()
                img = controller.cached_image
                if not _is_evil_arena_lobby(context, img):
                    incomplete_reason = f"第 {match_idx} 场前未能回到全员恶人大厅"
                    break

                # 点击底部右侧黄色「自由匹配」按钮（严禁花钻）
                match_roi = [360, 1140, 210, 95]
                match_hits = _collect_ocr_boxes(context, img, "自由匹配|匹配", match_roi)
                if match_hits:
                    mx, my, mw, mh, _ = match_hits[0]
                    controller.post_click(mx + mw // 2, my + mh // 2).wait()
                elif is_orange_button_active_bgr(img, match_roi):
                    controller.post_click(460, 1188).wait()
                else:
                    SESSION.add_note("全员恶人「自由匹配」按钮不可用，停止本轮")
                    break
                time.sleep(1.5)

                # 处理可能的「预设装备失效 / 方案异常 -> 继续战斗」提示，付费提示仅点取消并中止外层循环
                aborted_pre = False
                for _ in range(2):
                    controller.post_screencap().wait()
                    pre_img = controller.cached_image
                    pre_txt, _ = ocr_region_texts(context, pre_img, [50, 360, 620, 480])
                    merged_pre = "".join(pre_txt)
                    if screen_has_spend_risk(pre_txt, image=pre_img):
                        cancel = _collect_ocr_boxes(context, pre_img, "取\\s*消", [60, 620, 320, 260])
                        if cancel:
                            cx, cy, cw, ch, _ = cancel[0]
                            controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                        SESSION.add_note("全员恶人匹配前弹出付费提示，已取消并停止")
                        aborted_pre = True
                        break
                    if any(k in merged_pre for k in ("次数不足", "今日已达上限")):
                        ack = _collect_ocr_boxes(context, pre_img, "取\\s*消|知道了|^确\\s*定$|^确\\s*认$", [60, 620, 600, 260])
                        if ack:
                            cx, cy, cw, ch, _ = ack[0]
                            controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                        SESSION.add_note("全员恶人今日匹配次数已达上限，安全停止")
                        aborted_pre = True
                        break
                    if any(k in merged_pre for k in ("预设装备失效", "失效装备", "方案异常", "原晶失效", "继续战斗", "继续出击")):
                        cont = _collect_ocr_boxes(
                            context,
                            pre_img,
                            r"^继\s*续\s*战\s*斗$|^继\s*续\s*出\s*击$|^直\s*接\s*出\s*击$|^确\s*认$|^确\s*定$",
                            [300, 680, 380, 260],
                        )
                        if cont:
                            cx, cy, cw, ch, _ = cont[0]
                            controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                            time.sleep(1.3)
                            continue
                    break
                if aborted_pre:
                    break

                planner = EvilArenaEquationPlanner()

                def _eq_handler(ctx: Any, ctrl: Any, frame: Any, drag: Any) -> bool:
                    return try_pick_evil_arena_card(ctx, ctrl, frame, planner, drag=drag)

                outcome = run_single_battle(
                    context,
                    controller=controller,
                    mode="evil_arena",
                    battle_timeout_seconds=battle_timeout_s,
                    wait_combat_start_seconds=match_wait_s,
                    poll_hz=5.0,
                    cfg=PilotConfig(bomb_enabled=False),  # 全员恶人禁买爆弹
                    dodge_config=DodgeConfig(bomb_enabled=False),
                    allow_free_revive=True,
                    allow_40_revive=False,
                    custom_equation_handler=_eq_handler,
                )
                _dismiss_arena_popups(context, controller, max_steps=10)

                if outcome.result == "cancelled" or stop_requested():
                    incomplete_reason = f"第 {match_idx} 场收到停止指令中止"
                    equations_total += outcome.equations_picked
                    if planner.history:
                        picked_summary.append(f"局{match_idx}:" + "→".join(planner.history[:12]))
                    break

                if not outcome.started:
                    # 匹配超时：尝试点「取消匹配」并安全结束
                    controller.post_screencap().wait()
                    cancel_q = _collect_ocr_boxes(context, controller.cached_image, "取消匹配|取消|返回", [160, 820, 400, 380])
                    if cancel_q:
                        cx, cy, cw, ch, _ = cancel_q[0]
                        controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                        time.sleep(1.0)
                    incomplete_reason = f"第 {match_idx} 场匹配超时或未开战（{outcome.note}）"
                    SESSION.add_note(f"全员恶人{incomplete_reason}，已停止")
                    break

                if outcome.result in ("timeout", "cancelled", "awaiting_confirmation"):
                    incomplete_reason = f"第 {match_idx} 场未正常结算（{outcome.result}）"
                    equations_total += outcome.equations_picked
                    if planner.history:
                        picked_summary.append(f"局{match_idx}:" + "→".join(planner.history[:12]))
                    SESSION.add_note(f"全员恶人{incomplete_reason}，已停止继续匹配")
                    break

                matches_played += 1
                equations_total += outcome.equations_picked
                if outcome.result == "victory":
                    wins += 1
                if planner.history:
                    picked_summary.append(f"局{match_idx}:" + "→".join(planner.history[:12]))

            _dismiss_arena_popups(context, controller, max_steps=8)
            controller.post_screencap().wait()
            in_lobby_after = _is_evil_arena_lobby(context, controller.cached_image)
            score_after = _read_arena_score(context, controller.cached_image) if in_lobby_after else None
            if in_lobby_after:
                milestones_claimed += _claim_arena_milestones(context, controller, score=score_after)
                controller.post_screencap().wait()
                fresh_score = _read_arena_score(context, controller.cached_image)
                if fresh_score is not None:
                    score_after = fresh_score
            ev_img = capture_task_evidence_image(controller, TASK, "done")

            # 返回首页
            if in_lobby_after:
                ret = _collect_ocr_boxes(context, controller.cached_image, "返\\s*回", [520, 1140, 200, 140])
                if ret:
                    rx, ry, rw, rh, _ = ret[0]
                    controller.post_click(rx + rw // 2, ry + rh // 2).wait()
                    time.sleep(1.1)

            tail = f"；{incomplete_reason}" if incomplete_reason else ""
            msg = (
                f"完成 {matches_played} 场（胜 {wins}），选卡 {equations_total} 次，"
                f"声望 {score_before} -> {score_after}，领里程碑 {milestones_claimed} 次{tail}"
            )
            if incomplete_reason or (matches_played > 0 and not in_lobby_after):
                status = "incomplete"
            elif matches_played > 0 or milestones_claimed > 0:
                status = "completed"
            else:
                status = "skipped"
            SESSION.add_note(f"全员恶人竞技场：{msg}")
            SESSION.update_task_evidence(
                TASK,
                status=status,
                message=msg,
                metrics={
                    "对战局数": matches_played,
                    "胜场": wins,
                    "选卡次数": equations_total,
                    "声望变化": f"{score_before}->{score_after}",
                    "里程碑领取": milestones_claimed,
                    "选卡轨迹": picked_summary,
                },
                evidence_image=ev_img,
            )
            return True

except ImportError:  # pragma: no cover
    LtEvilArenaDirectorAction = None  # type: ignore[assignment]

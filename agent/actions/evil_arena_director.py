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
from agent.core.ocr_utils import extract_integers
from agent.core.runtime_state import SESSION
from agent.core.stop import stop_requested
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
        priority=100,
    ),
    DebuffRecipeChain(
        name="错误进化流",
        ultimate="错误进化",
        tier2={"毒奶": 2, "副武器减攻击": 3},
        tier1={"重伤": 1, "爆弹CD": 1},
        priority=95,
    ),
    DebuffRecipeChain(
        name="静滞打击流",
        ultimate="静滞打击",
        tier2={"毒奶": 2, "战机减攻击": 3},
        tier1={"重伤": 1, "爆弹CD": 1, "弹幕": 1},
        priority=92,
    ),
    DebuffRecipeChain(
        name="引擎过载流",
        ultimate="引擎过载",
        tier2={"毒奶": 2, "僚机减攻击": 3},
        tier1={"重伤": 1, "爆弹CD": 1, "激光": 1},
        priority=90,
    ),
    DebuffRecipeChain(
        name="彗星陨石流",
        ultimate="彗星",
        tier2={"一排陨石": 1, "陨石分裂": 1},
        tier1={"陨石": 1, "陨石数量": 2, "陨石血量": 2, "陨石CD": 1},
        priority=88,
    ),
    DebuffRecipeChain(
        name="精准制导流",
        ultimate="精准制导",
        tier2={"横向导弹": 2, "导弹追踪": 1},
        tier1={"导弹": 1, "导弹数量": 2, "导弹CD": 2},
        priority=82,
    ),
    DebuffRecipeChain(
        name="终极魔神流",
        ultimate="终极魔神",
        tier2={"BOSS血量": 3, "暴走衰变": 2},
        tier1={"小兵血量": 2, "陨石": 1, "战机变大": 1},
        priority=78,
    ),
    DebuffRecipeChain(
        name="激光生死门流",
        ultimate="激光生死门",
        tier2={"激光长度": 2, "激光速度": 2},
        tier1={"激光": 1, "激光伤害": 2, "激光数量": 2, "激光CD": 1},
        priority=74,
    ),
    DebuffRecipeChain(
        name="暗黑再现流",
        ultimate="暗黑再现",
        tier2={"毒奶": 2, "BOSS血量": 3, "黑暗侵扰": 1},
        tier1={"黑水晶": 1, "黑磁力": 1, "重伤": 1, "小兵血量": 2},
        priority=70,
    ),
)

# 别名归一化（兼容游戏实测文案与 OCR 大小写/同义词差异）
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
    "暴走衰变": ("暴走衰变",),
    "护盾衰变": ("护盾衰变",),
    "毒奶": ("毒奶",),
    "副武器减攻击": ("副武器减攻击", "副武器降攻", "副武减攻"),
    "战机减攻击": ("战机减攻击", "战机降攻"),
    "僚机减攻击": ("僚机减攻击", "僚机降攻"),
    "一排陨石": ("一排陨石",),
    "陨石分裂": ("陨石分裂",),
    "横向导弹": ("横向导弹",),
    "导弹追踪": ("导弹追踪",),
    "BOSS血量": ("boss血量", "BOSS血量", "首领血量"),
    "激光长度": ("激光长度",),
    "激光速度": ("激光速度",),
    "黑暗侵扰": ("黑暗侵扰",),
    "战机变大": ("战机变大", "战机放大", "体积变大", "畸变战机"),
    "重伤": ("重伤",),
    "爆弹CD": ("爆弹cd", "爆弹冷却", "炸弹冷却", "爆弹迟滞"),
    "导弹CD": ("导弹冷却", "导弹cd"),
    "导弹数量": ("导弹数量",),
    "陨石CD": ("陨石cd", "陨石冷却"),
    "陨石数量": ("陨石数量",),
    "陨石血量": ("陨石血量",),
    "激光CD": ("激光cd", "激光冷却"),
    "激光伤害": ("激光伤害",),
    "激光数量": ("激光数量",),
    "小兵血量": ("小兵血量", "敌机血量", "装甲敌机"),
    "黑磁力": ("黑磁力",),
    "黑水晶": ("黑水晶",),
    "弹幕重复": ("弹幕重复", "重复一轮"),
    "弹幕": ("弹幕", "精神攻击"),
    "导弹": ("导弹",),
    "陨石": ("陨石",),
    "激光": ("激光",),
}

# 按关键词长度降序匹配，避免「导弹数量」被「导弹」截胡、「陨石分裂」被「陨石」截胡
_SORTED_CANONICAL_PATTERNS: list[tuple[str, str]] = sorted(
    [(alias.lower(), canon) for canon, aliases in DEBUFF_ALIASES.items() for alias in aliases],
    key=lambda pair: len(pair[0]),
    reverse=True,
)


def identify_debuff_key(text: str) -> str:
    """将卡牌 OCR 文本归一化为标准 debuff 组件键。"""
    cleaned = re.sub(r"\s+", "", text or "").lower()
    if not cleaned:
        return ""
    for alias, canon in _SORTED_CANONICAL_PATTERNS:
        if alias in cleaned:
            return canon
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
            score += min(self.picked.get(comp, 0), req) * 45
        for comp, req in chain.tier1.items():
            score += min(self.picked.get(comp, 0), req) * 18
        return score

    def score_candidate(self, card: EquationCardCandidate) -> tuple[int, str, str]:
        """返回 (分值, 识别键, 理由)。"""
        key = identify_debuff_key(card.text)
        qual_bonus = QUALITY_RANK.get(card.quality, 0) * 12
        if not key:
            return (qual_bonus, "", f"按品质回退({card.quality})")

        best_score = qual_bonus
        best_reason = f"通用干扰({key})"

        # 特殊强力通用词条加分（如弹幕重复一轮）
        if key == "弹幕重复":
            best_score = max(best_score, 420 + qual_bonus)
            best_reason = "高优干扰：弹幕重复"

        have = self.picked.get(key, 0)
        for chain in DEBUFF_RECIPE_CHAINS:
            prog = self._chain_progress(chain)
            if key == chain.ultimate:
                s = 1200 + chain.priority + qual_bonus
                if s > best_score:
                    best_score = s
                    best_reason = f"终极方程成型：{chain.ultimate}"
            elif key in chain.tier2:
                req = chain.tier2[key]
                if have < req:
                    s = 540 + chain.priority + prog + qual_bonus
                    if s > best_score:
                        best_score = s
                        best_reason = f"补齐{chain.name}二阶前置：{key}({have + 1}/{req})"
                else:
                    s = 40 + qual_bonus
                    if s > best_score:
                        best_score = s
                        best_reason = f"{key}已满前置，保留备选"
            elif key in chain.tier1:
                req = chain.tier1[key]
                if have < req:
                    s = 260 + chain.priority + prog + qual_bonus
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
        scored.sort(key=lambda item: (item[0][0], -abs(item[1].index - 1)), reverse=True)
        (_, key, reason), chosen = scored[0]
        return chosen, key, reason


def try_pick_evil_arena_card(
    context: Any,
    controller: Any,
    image: Any,
    planner: EvilArenaEquationPlanner,
    drag: Any = None,
) -> bool:
    """识别并选择「全员恶人」局内 debuff 方程三选一弹窗（兼容标题命中与无标题三卡内容直识）。"""
    header_texts, _ = ocr_region_texts(context, image, [70, 145, 580, 200])
    merged = "".join(header_texts).replace(" ", "")
    header_matched = any(
        tok in merged
        for tok in (
            "选择恶行",
            "恶行方程",
            "选择方程",
            "选择增益",
            "选择减益",
            "干扰方程",
            "施加恶行",
            "选择干扰",
            "选择效果",
            "选择强化",
            "三选一",
            "施加给对手",
            "恶人技能",
        )
    )

    # 实机校准（2026-12-06 maafw.log）：全员恶人局内三选一卡牌位于 y≈310..570
    # 卡名 y≈365，描述 y≈476..525；点击中心必须落在卡面 y≈440（y=625 位于卡面下方空白处！）
    card_rois = [[15, 310, 225, 260], [247, 310, 225, 260], [480, 310, 225, 260]]
    candidates: list[EquationCardCandidate] = []
    if header_matched:
        if drag is not None:
            drag.release_all()
        for idx, roi in enumerate(card_rois):
            x, y, w, h = roi
            texts, _ = ocr_region_texts(context, image, roi)
            crop = image[y : y + h, x : x + w] if isinstance(image, np.ndarray) else None
            quality = estimate_card_quality_bgr(crop) if crop is not None else "unknown"
            candidates.append(
                EquationCardCandidate(
                    index=idx,
                    roi=(x, y, w, h),
                    text="".join(texts),
                    quality=quality,
                )
            )
    else:
        # 兜底：若游戏使用美术字标题导致标题未命中，单次扫三卡区 [15, 310, 690, 270]；
        # 仅当识别到至少 2 张已知 debuff 配方词条卡时才触发选卡，避免误触战斗画面！
        boxes = _collect_ocr_boxes(context, image, "", [15, 310, 690, 270])
        if not boxes:
            return False
        buckets: list[list[str]] = [[], [], []]
        for bx, _by, bw, _bh, btxt in boxes:
            cx_box = bx + bw // 2
            col = 0 if cx_box < 245 else (1 if cx_box < 475 else 2)
            buckets[col].append(btxt)
        matched_cols = sum(1 for b in buckets if identify_debuff_key("".join(b)))
        if matched_cols < 2:
            return False
        if drag is not None:
            drag.release_all()
        for idx, roi in enumerate(card_rois):
            x, y, w, h = roi
            crop = image[y : y + h, x : x + w] if isinstance(image, np.ndarray) else None
            quality = estimate_card_quality_bgr(crop) if crop is not None else "unknown"
            candidates.append(
                EquationCardCandidate(
                    index=idx,
                    roi=(x, y, w, h),
                    text="".join(buckets[idx]),
                    quality=quality,
                )
            )

    if not any(c.text for c in candidates):
        return False

    chosen, key, reason = planner.choose(candidates)
    cx = chosen.roi[0] + chosen.roi[2] // 2
    cy = chosen.roi[1] + chosen.roi[3] // 2
    before_tokens = {c.text.strip() for c in candidates if c.text.strip()}
    before_joined = "".join(c.text for c in candidates)
    controller.post_click(cx, cy).wait()
    time.sleep(0.55)

    controller.post_screencap().wait()
    confirm_hits = _collect_ocr_boxes(
        context,
        controller.cached_image,
        r"^选\s*择$|确认选择|^确\s*定$|^确\s*认$",
        [15, 560, 690, 480],
    )
    if confirm_hits:
        bx, by, bw, bh, _ = confirm_hits[0]
        controller.post_click(bx + bw // 2, by + bh // 2).wait()
        time.sleep(0.6)
    else:
        # 仅当同一组三卡界面仍未关闭时补点一次卡面确认（绝不误点下一波新卡）
        after_boxes = _collect_ocr_boxes(context, controller.cached_image, "", [15, 310, 690, 270])
        same_screen = bool(after_boxes) and (
            sum(1 for b in after_boxes if b[4] and b[4] in before_joined) >= max(2, len(after_boxes) // 2)
        )
        if same_screen:
            controller.post_click(cx, cy).wait()
            time.sleep(0.55)
            controller.post_screencap().wait()
            after_boxes2 = _collect_ocr_boxes(context, controller.cached_image, "", [15, 310, 690, 270])
            still_same = bool(after_boxes2) and (
                sum(1 for b in after_boxes2 if b[4] and b[4] in before_joined) >= max(2, len(after_boxes2) // 2)
            )
            if still_same and before_tokens:
                logger.warning("全员恶人选卡点击 (%d, %d) 后卡面未关闭，本帧不重复计次", cx, cy)
                return False

    planner.record_pick(key)
    logger.info("全员恶人选卡卡位 %d：%s（已选 %d 张）", chosen.index, reason, len(planner.history))
    return True


def _is_evil_arena_lobby(context: Any, img: Any) -> bool:
    top, _ = ocr_region_texts(context, img, [0, 20, 720, 230])
    bot, _ = ocr_region_texts(context, img, [130, 1115, 460, 130])
    merged = "".join(top) + "".join(bot)
    return ("全员恶人" in merged or "全员怒" in merged or "诸神之战" in merged) and (
        "自由匹配" in merged or "锁定战力" in merged or "友谊" in merged
    )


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
        # 检查右侧展开区是否已有「全员恶人 / 诸神之战」（PP-OCRv5 常把「恶」识为「怒」）
        hits = _collect_ocr_boxes(context, img, "全员恶人|全员怒|诸神之战", [470, 170, 250, 355])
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
            hits2 = _collect_ocr_boxes(context, expanded_img, "全员恶人|全员怒|诸神之战", [470, 385, 250, 140])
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
        if any(k in "".join(body) for k in ("钻石", "购买", "充值", "元")):
            cancel = _collect_ocr_boxes(context, img, "取\\s*消", [60, 620, 320, 260])
            if cancel:
                cx, cy, cw, ch, _ = cancel[0]
                controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                time.sleep(0.8)
                continue
            break
        btn = _collect_ocr_boxes(
            context,
            img,
            r"^领\s*取$|^确\s*定$|^确\s*认$|^继\s*续$|点击屏幕继续|知道了|返回大厅",
            [80, 660, 560, 560],
        )
        if btn:
            bx, by, bw, bh, _ = btn[0]
            controller.post_click(bx + bw // 2, by + bh // 2).wait()
            time.sleep(0.9)
            continue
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
            battle_timeout_s = float(param.get("battle_timeout_seconds", 240.0))
            match_wait_s = float(param.get("match_wait_seconds", 50.0))
            controller = context.tasker.controller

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

            for match_idx in range(1, max_matches + 1):
                if stop_requested():
                    break
                _dismiss_arena_popups(context, controller, max_steps=5)
                controller.post_screencap().wait()
                img = controller.cached_image
                if not _is_evil_arena_lobby(context, img):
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

                # 处理可能的「预设装备失效 / 方案异常 -> 继续战斗」提示，严格只点右侧确认按钮，绝不点修改预设或扣钻按钮
                for _ in range(2):
                    controller.post_screencap().wait()
                    pre_img = controller.cached_image
                    pre_txt, _ = ocr_region_texts(context, pre_img, [50, 360, 620, 480])
                    merged_pre = "".join(pre_txt)
                    if any(k in merged_pre for k in ("钻石", "购买", "充值", "次数不足", "今日已达上限")):
                        cancel = _collect_ocr_boxes(context, pre_img, "取\\s*消|确\\s*定|知道了", [60, 620, 600, 260])
                        if cancel:
                            cx, cy, cw, ch, _ = cancel[0]
                            controller.post_click(cx + cw // 2, cy + ch // 2).wait()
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
                    allow_free_revive=True,
                    allow_40_revive=False,
                    custom_equation_handler=_eq_handler,
                )
                _dismiss_arena_popups(context, controller, max_steps=6)

                if not outcome.started:
                    # 匹配超时：尝试点「取消匹配」并安全结束
                    controller.post_screencap().wait()
                    cancel_q = _collect_ocr_boxes(context, controller.cached_image, "取消匹配|取消|返回", [160, 820, 400, 380])
                    if cancel_q:
                        cx, cy, cw, ch, _ = cancel_q[0]
                        controller.post_click(cx + cw // 2, cy + ch // 2).wait()
                        time.sleep(1.0)
                    SESSION.add_note(f"全员恶人第 {match_idx} 场匹配超时或未开战（{outcome.note}），已停止")
                    break

                matches_played += 1
                equations_total += outcome.equations_picked
                if outcome.result == "victory":
                    wins += 1
                if planner.history:
                    picked_summary.append(f"局{match_idx}:" + "→".join(planner.history[:10]))

            _dismiss_arena_popups(context, controller, max_steps=5)
            controller.post_screencap().wait()
            score_after = _read_arena_score(context, controller.cached_image)
            milestones_claimed += _claim_arena_milestones(context, controller, score=score_after)
            controller.post_screencap().wait()
            score_after = _read_arena_score(context, controller.cached_image) or score_after
            ev_img = capture_task_evidence_image(controller, TASK, "done")

            # 返回首页
            ret = _collect_ocr_boxes(context, controller.cached_image, "返\\s*回", [520, 1140, 200, 140])
            if ret:
                rx, ry, rw, rh, _ = ret[0]
                controller.post_click(rx + rw // 2, ry + rh // 2).wait()
                time.sleep(1.1)

            msg = (
                f"完成 {matches_played} 场（胜 {wins}），选卡 {equations_total} 次，"
                f"声望 {score_before} -> {score_after}，领里程碑 {milestones_claimed} 次"
            )
            status = "completed" if (matches_played > 0 or milestones_claimed > 0) else "skipped"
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

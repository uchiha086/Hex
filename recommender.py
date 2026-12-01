"""Recommendation engine with tier, stage shift, matchup delta, reroll gain, item prices, and benchmarks."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from data_loader import HexDataset


TIER_BASE_SCORE = {
    1: 92.0,
    2: 84.0,
    3: 75.0,
    4: 66.0,
    5: 57.0,
}

RARITY_LABEL = {
    "棱彩": "棱彩",
    "黄金": "黄金",
    "白银": "白银",
    "prismatic": "棱彩",
    "gold": "黄金",
    "silver": "白银",
}

COMP_LABELS = {
    "balanced": "均衡阵容",
    "physical": "偏物理(AD)",
    "magic": "偏魔法(AP)",
}


@dataclass
class AugmentRecommendation:
    """Scored recommendation for a single detected augment card."""

    slot_index: int
    augment_name: str
    rarity: str
    tier: int
    stage_shift: float
    matchup_delta: float
    enemy_comp: str
    score: float
    match_confidence: float
    raw_ocr_text: str
    insight_url: str | None = None
    is_best: bool = False


@dataclass
class RerollAdvice:
    """Estimated value of rerolling the current augment offer."""

    best_score: float
    rarity: str
    pool_size: int
    better_prob: float
    expected_gain: float
    recommend_reroll: bool
    summary: str


@dataclass
class HeroGuide:
    """Champion summary including win rate, priced formula items, skill order, and insight link."""

    hero_name: str
    win_rate: float | None
    pick_rate: float | None
    starter_items: list[dict[str, Any]] = field(default_factory=list)
    core_items: list[dict[str, Any]] = field(default_factory=list)
    core_total_gold: int = 0
    skill_order: str = "-"
    skill_seq: str = "-"
    insight_url: str | None = None


@dataclass
class PostgameEval:
    """Percentile evaluation of per-minute damage, taken, and heal."""

    hero_name: str
    games: int
    dmg_per_min: float
    dmg_percentile: int | None
    taken_per_min: float
    taken_percentile: int | None
    heal_per_min: float
    heal_percentile: int | None


def classify_enemy_comp(dataset: HexDataset, enemy_champions: list[str]) -> str:
    """Infer enemy damage profile ('physical', 'magic', or 'balanced') from enemy roster."""
    phys_list: list[float] = []
    magic_list: list[float] = []
    for name in enemy_champions:
        prof = dataset.hero_damage_profile.get(name)
        if prof:
            phys_list.append(prof["physical"])
            magic_list.append(prof["magic"])
    if not phys_list:
        return "balanced"
    avg_phys = sum(phys_list) / len(phys_list)
    avg_magic = sum(magic_list) / len(magic_list)
    if avg_phys - avg_magic >= 0.15:
        return "physical"
    if avg_magic - avg_phys >= 0.15:
        return "magic"
    return "balanced"


def _compute_single_score(
    dataset: HexDataset,
    augment_name: str,
    stage: int,
    hero_name: str,
    enemy_comp: str,
) -> tuple[int, str, float, float, float]:
    info = dataset.augments.get(augment_name, {})
    tier = int(info.get("tier", 3))
    rarity = RARITY_LABEL.get(str(info.get("rarity", "黄金")), str(info.get("rarity", "黄金")))
    shift = dataset.stage_shifts.get((augment_name, stage), 0.0)
    deltas = dataset.matchup_deltas.get((hero_name, augment_name), {})
    matchup_delta = float(deltas.get(enemy_comp, 0.0))
    base = TIER_BASE_SCORE.get(tier, 70.0)
    score = round(base + shift * 100.0 + matchup_delta * 100.0, 2)
    return tier, rarity, shift, matchup_delta, score


def score_augments(
    dataset: HexDataset,
    matched_cards: list[dict[str, Any]],
    stage: int = 1,
    hero_name: str = "",
    enemy_comp: str = "balanced",
) -> list[AugmentRecommendation]:
    """Rank detected augment cards using base tier, stage shift, and enemy comp matchup delta."""
    results: list[AugmentRecommendation] = []
    for idx, card in enumerate(matched_cards):
        name = card["augment_name"]
        tier, rarity, shift, matchup_delta, score = _compute_single_score(
            dataset, name, stage, hero_name, enemy_comp
        )
        results.append(
            AugmentRecommendation(
                slot_index=card.get("slot_index", idx),
                augment_name=name,
                rarity=rarity,
                tier=tier,
                stage_shift=shift,
                matchup_delta=matchup_delta,
                enemy_comp=enemy_comp,
                score=score,
                match_confidence=float(card.get("confidence", 0.0)),
                raw_ocr_text=str(card.get("raw_text", "")),
                insight_url=dataset.augment_insight_urls.get(name),
            )
        )

    if results:
        best_idx = max(range(len(results)), key=lambda i: results[i].score)
        results[best_idx].is_best = True
    return sorted(results, key=lambda r: r.score, reverse=True)


def estimate_reroll_gain(
    dataset: HexDataset,
    recs: list[AugmentRecommendation],
    stage: int,
    hero_name: str,
    enemy_comp: str,
    picked_augments: list[str] | None = None,
) -> RerollAdvice | None:
    """Estimate probability of rolling a better augment in the same rarity pool."""
    if not recs:
        return None
    best = max(recs, key=lambda r: r.score)
    target_rarity = best.rarity
    excluded = {r.augment_name for r in recs} | set(picked_augments or [])

    pool_scores: list[float] = []
    for name, info in dataset.augments.items():
        rarity = RARITY_LABEL.get(str(info.get("rarity", "")), str(info.get("rarity", "")))
        if rarity == target_rarity and name not in excluded:
            _, _, _, _, s = _compute_single_score(dataset, name, stage, hero_name, enemy_comp)
            pool_scores.append(s)

    if not pool_scores:
        return None

    better = [s for s in pool_scores if s > best.score]
    better_prob = round(len(better) / len(pool_scores) * 100.0, 1)
    avg_pool = sum(pool_scores) / len(pool_scores)
    expected_gain = round(avg_pool - best.score, 2)
    recommend_reroll = better_prob >= 45.0 and best.score < 85.0
    summary = (
        f"建议重掷（{target_rarity}池 {len(pool_scores)} 个候选中 {better_prob}% 更高分）"
        if recommend_reroll
        else f"建议直接拿取（超越同稀有度 {round(100.0 - better_prob, 1)}% 选项）"
    )
    return RerollAdvice(
        best_score=best.score,
        rarity=target_rarity,
        pool_size=len(pool_scores),
        better_prob=better_prob,
        expected_gain=expected_gain,
        recommend_reroll=recommend_reroll,
        summary=summary,
    )


def get_hero_guide(dataset: HexDataset, hero_name: str) -> HeroGuide:
    """Return champion ARAM stats, priced starter/core items, skill order, and insight URL."""
    champ = dataset.champions.get(hero_name, {})
    formula = dataset.formula_items.get(hero_name, {})
    skill = dataset.skill_orders.get(hero_name, {})

    starter = [
        {
            "id": str(x.get("id", "")),
            "name": x.get("name", ""),
            "price": dataset.item_prices.get(str(x.get("id", "")), 0),
        }
        for x in formula.get("starterItems", [])
        if x.get("name")
    ]
    core = [
        {
            "id": str(x.get("id", "")),
            "name": x.get("name", ""),
            "price": dataset.item_prices.get(str(x.get("id", "")), 0),
        }
        for x in formula.get("coreItems", [])
        if x.get("name")
    ]
    core_total = sum(int(i["price"]) for i in core)

    return HeroGuide(
        hero_name=hero_name,
        win_rate=champ.get("win_rate"),
        pick_rate=champ.get("pick_rate"),
        starter_items=starter,
        core_items=core,
        core_total_gold=core_total,
        skill_order=str(skill.get("order", "-")),
        skill_seq=str(skill.get("seq", "-")),
        insight_url=dataset.hero_insight_urls.get(hero_name),
    )


def _estimate_percentile(val: float, curve: list[float], quantiles: list[float]) -> int | None:
    if not curve or not quantiles or len(curve) != len(quantiles):
        return None
    if val <= curve[0]:
        return int(round(quantiles[0] * 100))
    for q, threshold in zip(quantiles, curve):
        if val <= threshold:
            return int(round(q * 100))
    return int(round(quantiles[-1] * 100))


def evaluate_postgame_benchmark(
    dataset: HexDataset,
    hero_name: str,
    minutes: float,
    total_damage: float,
    total_taken: float,
    total_heal: float,
) -> PostgameEval | None:
    """Compare player's per-minute stats against global quantile benchmarks."""
    bench = dataset.postgame_benchmarks.get(hero_name)
    if not bench or minutes <= 0:
        return None
    dpm = total_damage / minutes
    tpm = total_taken / minutes
    hpm = total_heal / minutes
    qs = dataset.benchmark_quantiles
    return PostgameEval(
        hero_name=hero_name,
        games=int(bench.get("games", 0)),
        dmg_per_min=round(dpm, 1),
        dmg_percentile=_estimate_percentile(dpm, bench.get("damage", []), qs),
        taken_per_min=round(tpm, 1),
        taken_percentile=_estimate_percentile(tpm, bench.get("taken", []), qs),
        heal_per_min=round(hpm, 1),
        heal_percentile=_estimate_percentile(hpm, bench.get("heal", []), qs),
    )

"""Recommendation engine with tier, stage shift, enemy matchup delta, insights, and postgame benchmarks."""

from __future__ import annotations

from dataclasses import dataclass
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
class HeroGuide:
    """Champion summary including win rate, formula items, skill order, and insight link."""

    hero_name: str
    win_rate: float | None
    pick_rate: float | None
    starter_items: list[str]
    core_items: list[str]
    skill_order: str
    skill_seq: str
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
        info = dataset.augments.get(name, {})
        tier = int(info.get("tier", 3))
        rarity = RARITY_LABEL.get(str(info.get("rarity", "黄金")), str(info.get("rarity", "黄金")))
        shift = dataset.stage_shifts.get((name, stage), 0.0)
        deltas = dataset.matchup_deltas.get((hero_name, name), {})
        matchup_delta = float(deltas.get(enemy_comp, 0.0))

        base = TIER_BASE_SCORE.get(tier, 70.0)
        score = round(base + shift * 100.0 + matchup_delta * 100.0, 2)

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


def get_hero_guide(dataset: HexDataset, hero_name: str) -> HeroGuide:
    """Return champion ARAM stats, starter/core items, skill order, and insight URL."""
    champ = dataset.champions.get(hero_name, {})
    formula = dataset.formula_items.get(hero_name, {})
    skill = dataset.skill_orders.get(hero_name, {})

    starter = [x.get("name", "") for x in formula.get("starterItems", []) if x.get("name")]
    core = [x.get("name", "") for x in formula.get("coreItems", []) if x.get("name")]

    return HeroGuide(
        hero_name=hero_name,
        win_rate=champ.get("win_rate"),
        pick_rate=champ.get("pick_rate"),
        starter_items=starter,
        core_items=core,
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

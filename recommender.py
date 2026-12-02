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
    hero_win_rate: float | None = None
    synergy_bonus: float = 0.0
    synergy_note: str = ""
    tags: list[str] = field(default_factory=list)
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
    hero_id: str | None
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


@dataclass
class PregameHeroInsights:
    """Pre-game win-rate factors: hero rank, damage profile, comp impacts, top augments, and bench comparison."""

    hero_name: str
    win_rate: float | None
    pick_rate: float | None
    win_rate_rank: int | None
    total_champions: int
    damage_profile: dict[str, float] = field(default_factory=dict)
    comp_impacts: list[dict[str, Any]] = field(default_factory=list)
    top_augments: list[dict[str, Any]] = field(default_factory=list)
    bench_ranking: list[dict[str, Any]] = field(default_factory=list)
    ally_champions: list[str] = field(default_factory=list)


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


SYNERGY_RULES: dict[str, tuple[str, ...]] = {
    "暴击/攻速": ("暴击", "攻速", "攻击速度", "飓风", "射手", "普攻", "致死", "迅捷", "狂暴", "双刀"),
    "技能急速": ("急速", "冷却", "技能", "施法", "刷新", "面包", "递归", "秘术", "尤里卡"),
    "护盾/治疗": ("治疗", "护盾", "圣杯", "急救", "复苏", "吸血", "全能", "奶"),
    "坦度/生命": ("生命", "护甲", "魔抗", "巨人", "心之钢", "坦克", "格挡", "韧性", "歌利亚"),
    "法强/灼烧": ("法术", "法强", "灼烧", "炼狱", "珠光", "巫师", "魔导", "大魔法"),
    "移速/位移": ("移速", "移动速度", "冲刺", "闪现", "灵巧", "幽灵", "跑"),
}


def extract_synergy_tags(augment_name: str, info: dict[str, Any] | None = None) -> list[str]:
    """Extract build-archetype synergy tags from augment name and optional metadata."""
    blob = augment_name
    if info:
        blob += " " + str(info.get("desc", "")) + " " + str(info.get("category", ""))
    return [tag for tag, kws in SYNERGY_RULES.items() if any(kw in blob for kw in kws)]


def _compute_synergy_bonus(
    dataset: HexDataset,
    augment_name: str,
    picked_augments: list[str] | None,
) -> tuple[float, str, list[str]]:
    tags = extract_synergy_tags(augment_name, dataset.augments.get(augment_name))
    if not picked_augments:
        return 0.0, "", tags

    # Priority 1: Real statistical synergy pairs synced from online datasets (Blitz trios / etc.)
    stat_deltas: list[tuple[float, str]] = []
    for picked in picked_augments:
        if picked == augment_name:
            continue
        delta = dataset.augment_synergies.get((picked, augment_name))
        if delta is not None:
            stat_deltas.append((float(delta), picked))
    if stat_deltas:
        stat_deltas.sort(key=lambda x: x[0], reverse=True)
        best_delta, best_partner = stat_deltas[0]
        bonus = round(max(-6.0, min(10.0, best_delta * 100.0)), 2)
        sign = "+" if best_delta >= 0 else ""
        note = f"✦ 实测协同 {sign}{best_delta * 100:.1f}% ({best_partner})"
        return bonus, note, tags

    # Priority 2: Build-archetype keyword synergy fallback
    if not tags:
        return 0.0, "", tags
    matched_pairs: list[str] = []
    shared_tags: set[str] = set()
    for picked in picked_augments:
        if picked == augment_name:
            continue
        p_tags = set(extract_synergy_tags(picked, dataset.augments.get(picked)))
        overlap = [t for t in tags if t in p_tags]
        if overlap:
            shared_tags.update(overlap)
            matched_pairs.append(f"{overlap[0]}({picked})")
    if not shared_tags:
        return 0.0, "", tags
    bonus = min(7.0, round(len(shared_tags) * 3.5, 2))
    note = "✦ 协同: " + "、".join(matched_pairs[:2])
    return bonus, note, tags


def _estimate_hero_pick_win_rate(
    dataset: HexDataset,
    hero_name: str,
    augment_name: str,
    stage_shift: float,
    matchup_delta: float,
) -> float | None:
    """Estimate current hero's win rate when picking an augment (prefers real hero x augment WR if cached)."""
    base_wr = dataset.champions.get(hero_name, {}).get("win_rate")
    ha = dataset.hero_augment_stats.get((hero_name, augment_name))
    if ha and ha.get("win_rate") is not None:
        ha_wr = float(ha["win_rate"])
        games = int(ha.get("games") or 40)
        if base_wr is not None:
            w = games / (games + 25.0)
            blended = w * ha_wr + (1.0 - w) * float(base_wr)
        else:
            blended = ha_wr
        return round(max(0.0, min(1.0, blended + stage_shift * 0.5 + matchup_delta * 0.5)), 4)

    if base_wr is None:
        return None
    est = max(0.0, min(1.0, float(base_wr) + matchup_delta + stage_shift))
    return round(est, 4)


def _shrink_stage_shift(shift: float, shift_var: float | None) -> float:
    """Empirical Bayes shrinkage using shiftVar so noisy low-sample shifts cannot inflate weak cards."""
    if shift_var is None or shift_var <= 0.0:
        return max(-0.12, min(0.12, shift))
    prior_var = 0.0025  # ~5% std prior
    weight = prior_var / (prior_var + float(shift_var))
    return max(-0.12, min(0.12, shift * weight))


def _compute_single_score(
    dataset: HexDataset,
    augment_name: str,
    stage: int,
    hero_name: str,
    enemy_comp: str,
) -> tuple[int, str, float, float, float]:
    info = dataset.augments.get(augment_name, {})
    ha = dataset.hero_augment_stats.get((hero_name, augment_name))
    tier = int(ha["tier"]) if (ha and ha.get("tier") in (1, 2, 3, 4, 5)) else int(info.get("tier", 3))
    rarity = RARITY_LABEL.get(str(info.get("rarity", "黄金")), str(info.get("rarity", "黄金")))
    raw_shift = dataset.stage_shifts.get((augment_name, stage), 0.0)
    shift_var = dataset.stage_shift_vars.get((augment_name, stage))
    shift = _shrink_stage_shift(raw_shift, shift_var)
    deltas = dataset.matchup_deltas.get((hero_name, augment_name), {})
    matchup_delta = max(-0.10, min(0.10, float(deltas.get(enemy_comp, 0.0))))

    hero_lift = 0.0
    if ha and ha.get("win_rate") is not None:
        base_wr = float(dataset.champions.get(hero_name, {}).get("win_rate") or 0.50)
        games = int(ha.get("games") or 40)
        conf = games / (games + 30.0)
        hero_lift = max(-12.0, min(12.0, (float(ha["win_rate"]) - base_wr) * conf * 100.0))

    base = TIER_BASE_SCORE.get(tier, 70.0)
    score = round(base + shift * 100.0 + matchup_delta * 100.0 + hero_lift, 2)
    return tier, rarity, shift, matchup_delta, score


def score_augments(
    dataset: HexDataset,
    matched_cards: list[dict[str, Any]],
    stage: int = 1,
    hero_name: str = "",
    enemy_comp: str = "balanced",
    picked_augments: list[str] | None = None,
) -> list[AugmentRecommendation]:
    """Rank detected augment cards using base tier, stage shift, enemy comp matchup delta, and synergy."""
    results: list[AugmentRecommendation] = []
    for idx, card in enumerate(matched_cards):
        name = card["augment_name"]
        tier, rarity, shift, matchup_delta, base_score = _compute_single_score(
            dataset, name, stage, hero_name, enemy_comp
        )
        syn_bonus, syn_note, tags = _compute_synergy_bonus(dataset, name, picked_augments)
        score = round(base_score + syn_bonus, 2)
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
                hero_win_rate=_estimate_hero_pick_win_rate(dataset, hero_name, name, shift, matchup_delta),
                synergy_bonus=syn_bonus,
                synergy_note=syn_note,
                tags=tags,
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
    # Option-value expected upside E[max(0, X - best)] when rerolling a weaker slot while keeping current best
    expected_gain = round(sum(max(0.0, s - best.score) for s in pool_scores) / len(pool_scores), 2)
    recommend_reroll = better_prob >= 45.0 and expected_gain >= 2.5
    summary = (
        f"建议换卡（{target_rarity}池 {len(pool_scores)} 个候选中 {better_prob}% 概率更高，期望 +{expected_gain} 分）"
        if recommend_reroll
        else f"建议直接拿取（已超越同稀有度 {round(100.0 - better_prob, 1)}% 选项，换卡期望仅 +{expected_gain} 分）"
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
        hero_id=dataset.hero_name_to_id.get(hero_name),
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


def get_pregame_hero_insights(
    dataset: HexDataset,
    hero_name: str,
    stage: int = 1,
    enemy_comp: str = "balanced",
    bench_champions: list[str] | None = None,
    ally_champions: list[str] | None = None,
) -> PregameHeroInsights:
    """Compute pre-game win-rate factors and bench champion comparison."""
    champ = dataset.champions.get(hero_name, {})
    wr = champ.get("win_rate")
    pr = champ.get("pick_rate")

    ranked_heroes = sorted(
        (
            (name, float(info["win_rate"]))
            for name, info in dataset.champions.items()
            if info.get("win_rate") is not None
        ),
        key=lambda x: x[1],
        reverse=True,
    )
    wr_rank = next((idx + 1 for idx, (name, _) in enumerate(ranked_heroes) if name == hero_name), None)

    dmg_prof = dict(dataset.hero_damage_profile.get(hero_name, {}))

    # Top augments for this hero under the selected stage & enemy comp
    aug_rows: list[dict[str, Any]] = []
    for aug_name in dataset.augments:
        tier, rarity, shift, matchup_delta, score = _compute_single_score(
            dataset, aug_name, stage, hero_name, enemy_comp
        )
        aug_rows.append(
            {
                "augment_name": aug_name,
                "tier": tier,
                "rarity": rarity,
                "stage_shift": shift,
                "matchup_delta": matchup_delta,
                "score": score,
                "hero_win_rate": _estimate_hero_pick_win_rate(dataset, hero_name, aug_name, shift, matchup_delta),
                "insight_url": dataset.augment_insight_urls.get(aug_name),
            }
        )
    aug_rows.sort(key=lambda r: (r["matchup_delta"], r["score"]), reverse=True)
    top_augments = aug_rows[:6]

    # Average top-10 augment matchup delta across each enemy comp
    comp_impacts: list[dict[str, Any]] = []
    for comp_key, comp_label in COMP_LABELS.items():
        deltas = sorted(
            (
                float(d.get(comp_key, 0.0))
                for (h, _aug), d in dataset.matchup_deltas.items()
                if h == hero_name
            ),
            reverse=True,
        )
        avg_top = round((sum(deltas[:10]) / len(deltas[:10])) * 100.0, 2) if deltas else 0.0
        comp_impacts.append({"comp": comp_key, "label": comp_label, "avg_delta_pct": avg_top})

    # Bench + current hero win-rate ranking (if in ChampSelect with bench)
    bench_pool: list[str] = []
    for name in [hero_name, *(bench_champions or [])]:
        if name and name in dataset.champions and name not in bench_pool:
            bench_pool.append(name)

    bench_ranking: list[dict[str, Any]] = []
    if len(bench_pool) > 1:
        for name in bench_pool:
            info = dataset.champions.get(name, {})
            b_wr = info.get("win_rate")
            b_pr = info.get("pick_rate")
            bench_ranking.append(
                {
                    "hero_name": name,
                    "win_rate": float(b_wr) if b_wr is not None else None,
                    "pick_rate": float(b_pr) if b_pr is not None else None,
                    "is_current": name == hero_name,
                }
            )
        bench_ranking.sort(key=lambda x: x["win_rate"] if x["win_rate"] is not None else -1.0, reverse=True)

    return PregameHeroInsights(
        hero_name=hero_name,
        win_rate=float(wr) if wr is not None else None,
        pick_rate=float(pr) if pr is not None else None,
        win_rate_rank=wr_rank,
        total_champions=len(ranked_heroes),
        damage_profile=dmg_prof,
        comp_impacts=comp_impacts,
        top_augments=top_augments,
        bench_ranking=bench_ranking,
        ally_champions=list(ally_champions or []),
    )

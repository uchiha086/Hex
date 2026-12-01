"""End-to-end verification test for all Hex Demo features."""

from __future__ import annotations

from pathlib import Path
from PIL import Image

from data_loader import load_dataset
from generate_test_shot import create_mock_screenshot
from lcu_client import fetch_live_game_state, infer_stage_from_level
from ocr_engine import AugmentOcrEngine
from recommender import (
    classify_enemy_comp,
    evaluate_postgame_benchmark,
    get_hero_guide,
    score_augments,
)


def run_test() -> None:
    dataset = load_dataset()
    assert len(dataset.augments) > 0, "Augments dataset should not be empty"
    assert len(dataset.champions) > 0, "Champions dataset should not be empty"
    assert len(dataset.resolution_presets) > 0, "Resolution presets should be loaded"
    assert len(dataset.postgame_benchmarks) > 0, "Postgame benchmarks should be loaded"
    assert len(dataset.hero_insight_urls) > 0, "Hero insight URLs should be loaded"

    live = fetch_live_game_state(timeout=0.2)
    assert infer_stage_from_level(8) == 2
    print(f"Live Client check: in_game={live.in_game}, enemies={live.enemy_champions}")

    comp = classify_enemy_comp(dataset, ["黑暗之女", "光辉女郎", "邪恶小法师", "虚空先知", "堕落天使"])
    assert comp == "magic", f"Expected magic comp, got {comp}"
    print(f"Enemy comp classification check: {comp}")

    mock_path = Path(__file__).resolve().parent / "test_cards.png"
    create_mock_screenshot(mock_path)

    engine = AugmentOcrEngine(dataset)
    img = Image.open(mock_path).convert("RGB")
    matched, boxes = engine.recognize_image(img, min_confidence=65.0, title_crop_only=True)
    print(f"Detected boxes: {len(boxes)} (source={boxes[0].source if boxes else 'none'})")

    expected = {"回归基本功", "面包和奶酪", "重量级打击手"}
    got = {item["augment_name"] for item in matched}
    assert expected == got, f"Expected {expected}, got {got}"

    recs = score_augments(dataset, matched, stage=2, hero_name="寒冰射手", enemy_comp=comp)
    print("Ranked recommendations (Stage 2 vs magic comp):")
    for r in recs:
        print(f"  {'[BEST]' if r.is_best else '      '} {r.augment_name} | T{r.tier} | shift={r.stage_shift:+.4f} | matchup={r.matchup_delta:+.4f} | score={r.score}")

    guide = get_hero_guide(dataset, "寒冰射手")
    assert guide.core_items and guide.insight_url
    print(f"Hero guide: {guide.hero_name} | url={guide.insight_url} | core={guide.core_items}")

    bench = evaluate_postgame_benchmark(dataset, "寒冰射手", 18.0, 42000.0, 25000.0, 4500.0)
    assert bench is not None and bench.dmg_percentile is not None
    print(f"Benchmark check: dpm={bench.dmg_per_min} (top {bench.dmg_percentile}%), tpm={bench.taken_per_min}, hpm={bench.heal_per_min}")
    print("ALL FULL-FEATURE E2E CHECKS PASSED")


if __name__ == "__main__":
    run_test()

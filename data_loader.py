"""Data loader for HexBox-compatible ARAM datasets (augments, presets, matchup, benchmarks, insights)."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


DEFAULT_HEXBOX_DATA_DIR = Path(os.environ.get("LOCALAPPDATA", "")) / "HexBox" / "data"


@dataclass
class HexDataset:
    """Container for parsed ARAM augments, champions, presets, matchups, and benchmarks."""

    data_dir: Path
    patch: str = "unknown"
    augments: dict[str, dict[str, Any]] = field(default_factory=dict)
    aliases: dict[str, str] = field(default_factory=dict)
    champions: dict[str, dict[str, Any]] = field(default_factory=dict)
    hero_name_to_id: dict[str, str] = field(default_factory=dict)
    hero_id_to_name: dict[str, str] = field(default_factory=dict)
    stage_shifts: dict[tuple[str, int], float] = field(default_factory=dict)
    stage_shift_vars: dict[tuple[str, int], float] = field(default_factory=dict)
    formula_items: dict[str, dict[str, Any]] = field(default_factory=dict)
    skill_orders: dict[str, dict[str, Any]] = field(default_factory=dict)
    item_prices: dict[str, int] = field(default_factory=dict)
    resolution_presets: dict[tuple[int, int], list[tuple[int, int, int, int]]] = field(default_factory=dict)
    resolution_presets_4: dict[tuple[int, int], list[tuple[int, int, int, int]]] = field(default_factory=dict)
    hero_damage_profile: dict[str, dict[str, float]] = field(default_factory=dict)
    matchup_deltas: dict[tuple[str, str], dict[str, float]] = field(default_factory=dict)
    postgame_benchmarks: dict[str, dict[str, Any]] = field(default_factory=dict)
    benchmark_quantiles: list[float] = field(default_factory=list)
    hero_insight_urls: dict[str, str] = field(default_factory=dict)
    augment_insight_urls: dict[str, str] = field(default_factory=dict)
    hero_augment_stats: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    augment_synergies: dict[tuple[str, str], float] = field(default_factory=dict)

    @property
    def augment_names(self) -> list[str]:
        return list(self.augments.keys())

    @property
    def champion_names(self) -> list[str]:
        return list(self.champions.keys())


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def resolve_data_dir(custom_dir: str | Path | None = None) -> Path:
    """Prefer explicit dir, then local HexBox/data, then PyInstaller bundled_data, then sample_data."""
    candidates = []
    if custom_dir:
        candidates.append(Path(custom_dir))
    base_dir = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    exe_dir = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
    try:
        if DEFAULT_HEXBOX_DATA_DIR.exists():
            candidates.append(DEFAULT_HEXBOX_DATA_DIR)
    except Exception:
        pass
    candidates.extend([
        base_dir / "bundled_data",
        exe_dir / "bundled_data",
        base_dir / "sample_data",
    ])

    for candidate in candidates:
        try:
            if candidate.exists() and (candidate / "augments.json").exists():
                return candidate
        except Exception:
            continue
    raise FileNotFoundError("No valid data directory containing augments.json was found.")


def load_dataset(custom_dir: str | Path | None = None) -> HexDataset:
    """Load all HexBox runtime JSON datasets."""
    data_dir = resolve_data_dir(custom_dir)
    manifest = _read_json(data_dir / "manifest.json", {})
    dataset = HexDataset(data_dir=data_dir, patch=str(manifest.get("version", "demo")))

    for row in _read_json(data_dir / "augments.json", []):
        name = row.get("augment_name") or row.get("normalized_name")
        if name:
            dataset.augments[name] = row

    aliases_raw = _read_json(data_dir / "augment_aliases.json", {})
    if isinstance(aliases_raw, dict):
        for alias, target in aliases_raw.items():
            if isinstance(target, str):
                dataset.aliases[alias] = target
    elif isinstance(aliases_raw, list):
        for row in aliases_raw:
            alias = row.get("alias") or row.get("raw")
            target = row.get("augment_name") or row.get("target")
            if alias and target:
                dataset.aliases[alias] = target

    for row in _read_json(data_dir / "champions.json", []):
        hero = row.get("hero") or row.get("full_name")
        if hero:
            dataset.champions[hero] = row
            cid = row.get("hero_id") or row.get("heroId") or row.get("champion_id") or row.get("id")
            if cid is not None and str(cid).isdigit():
                dataset.hero_id_to_name.setdefault(str(cid), hero)
                dataset.hero_name_to_id.setdefault(hero, str(cid))

    stage_data = _read_json(data_dir / "augment_stage_value_v1.json", {})
    for row in stage_data.get("rows", []):
        name = row.get("name")
        stage = row.get("stage")
        shift = row.get("shift")
        shift_var = row.get("shiftVar")
        if name and isinstance(stage, int) and isinstance(shift, (int, float)):
            dataset.stage_shifts[(name, stage)] = float(shift)
            if isinstance(shift_var, (int, float)):
                dataset.stage_shift_vars[(name, stage)] = float(shift_var)

    formula_raw = _read_json(data_dir / "hero_formula_items.json", {})
    skill_raw = _read_json(data_dir / "hero_skill_orders.json", {}).get("champions", {})
    for item in formula_raw.get("items", []):
        hero_name = item.get("heroName")
        hero_id = str(item.get("heroId", ""))
        if hero_name:
            dataset.formula_items[hero_name] = item
            if hero_id:
                dataset.hero_name_to_id[hero_name] = hero_id
                dataset.hero_id_to_name[hero_id] = hero_name
                if hero_id in skill_raw:
                    dataset.skill_orders[hero_name] = skill_raw[hero_id]

    prices_raw = _read_json(data_dir / "item_prices_v1.json", {})
    for item_id, pinfo in prices_raw.get("items", {}).items():
        if isinstance(pinfo, dict) and "total" in pinfo:
            dataset.item_prices[str(item_id)] = int(pinfo["total"])

    # Resolution presets for exact augment title box coordinates (supports both 3-card and 4-card layouts)
    for preset in _read_json(data_dir / "augment_presets.json", []):
        w = int(preset.get("width", 0))
        h = int(preset.get("height", 0))
        rects = preset.get("augment_rects", [])
        if w > 0 and h > 0 and len(rects) == 3 and (w, h) not in dataset.resolution_presets:
            dataset.resolution_presets[(w, h)] = [
                (int(r["x"]), int(r["y"]), int(r["x"] + r["width"]), int(r["y"] + r["height"]))
                for r in rects
            ]
        elif w > 0 and h > 0 and len(rects) == 4 and (w, h) not in dataset.resolution_presets_4:
            dataset.resolution_presets_4[(w, h)] = [
                (int(r["x"]), int(r["y"]), int(r["x"] + r["width"]), int(r["y"] + r["height"]))
                for r in rects
            ]

    # Augment matchup deltas (physical / magic / balanced enemy comp adjustments)
    matchup_raw = _read_json(data_dir / "augment_matchup_v1.json", {})
    for _hid, hinfo in matchup_raw.get("heroDamage", {}).items():
        hname = hinfo.get("name")
        if hname:
            if str(_hid).isdigit():
                dataset.hero_id_to_name.setdefault(str(_hid), hname)
                dataset.hero_name_to_id.setdefault(hname, str(_hid))
            dataset.hero_damage_profile[hname] = {
                "physical": float(hinfo.get("physical", 0.5)),
                "magic": float(hinfo.get("magic", 0.5)),
            }
    for _hid, hdata in matchup_raw.get("heroes", {}).items():
        hname = hdata.get("name")
        if not hname:
            continue
        for _aid, ainfo in hdata.get("augments", {}).items():
            aname = ainfo.get("name")
            if not aname:
                continue
            deltas: dict[str, float] = {}
            for key in ("physical", "magic", "balanced"):
                val = ainfo.get(key)
                if isinstance(val, list) and val:
                    deltas[key] = float(val[0])
            if deltas:
                dataset.matchup_deltas[(hname, aname)] = deltas

    # Postgame per-minute quantile benchmarks
    bench_raw = _read_json(data_dir / "hero_postgame_benchmarks_v1.json", {})
    dataset.benchmark_quantiles = [float(q) for q in bench_raw.get("method", {}).get("quantiles", [])]
    for _hid, binfo in bench_raw.get("heroes", {}).items():
        hname = binfo.get("name")
        if hname:
            dataset.postgame_benchmarks[hname] = binfo

    # Hexdata insight detail URLs
    insights_raw = _read_json(data_dir / "hexdata_insights.json", {})
    for h in insights_raw.get("heroes", []):
        if h.get("name") and h.get("detailUrl"):
            dataset.hero_insight_urls[h["name"]] = str(h["detailUrl"])
    for a in insights_raw.get("augments", []):
        if a.get("name") and a.get("detailUrl"):
            dataset.augment_insight_urls[a["name"]] = str(a["detailUrl"])

    # Load locally cached online hero x augment stats and synergy pairs (if synced previously)
    cache_dir = (Path(os.environ.get("LOCALAPPDATA", "")) if os.environ.get("LOCALAPPDATA") else Path.home()) / "Hex" / "cache" / "online"
    cached_ha = _read_json(cache_dir / "hero_augment_stats.json", {})
    if isinstance(cached_ha, dict):
        for key, val in cached_ha.items():
            if "|" in key and isinstance(val, dict):
                hname, aname = key.split("|", 1)
                dataset.hero_augment_stats[(hname, aname)] = val
    cached_syn = _read_json(cache_dir / "augment_synergies.json", {})
    if isinstance(cached_syn, dict):
        for key, val in cached_syn.items():
            if "|" in key and isinstance(val, (int, float)):
                a1, a2 = key.split("|", 1)
                dataset.augment_synergies[(a1, a2)] = float(val)
                dataset.augment_synergies[(a2, a1)] = float(val)

    return dataset

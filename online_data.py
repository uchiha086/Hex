"""Multi-source online ARAM Mayhem data sync (czgreat/aramhex-data, Blitz API, arammeta.com)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
import urllib.request

from data_loader import HexDataset


CACHE_DIR = (Path(os.environ.get("LOCALAPPDATA", "")) if os.environ.get("LOCALAPPDATA") else Path.home()) / "Hex" / "cache" / "online"

ARAMHEX_URLS = (
    "https://cdn.jsdelivr.net/gh/czgreat/aramhex-data@main/latest.json",
    "https://raw.githubusercontent.com/czgreat/aramhex-data/main/latest.json",
)


def _http_get_json(url: str, timeout: float = 4.0) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "HexBox-Demo/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="ignore"))


def _normalize_wr(raw: Any) -> float | None:
    if raw is None:
        return None
    try:
        v = float(raw)
        if v > 1.0:
            v = v / 100.0
        if 0.0 <= v <= 1.0:
            return round(v, 4)
    except Exception:
        pass
    return None


def _resolve_aug_name(dataset: HexDataset, raw_name: str) -> str | None:
    if not raw_name:
        return None
    cleaned = raw_name.strip()
    if cleaned in dataset.augments:
        return cleaned
    if cleaned in dataset.aliases and dataset.aliases[cleaned] in dataset.augments:
        return dataset.aliases[cleaned]
    return None


def _save_cache(dataset: HexDataset) -> None:
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        ha_payload = {f"{h}|{a}": v for (h, a), v in dataset.hero_augment_stats.items()}
        (CACHE_DIR / "hero_augment_stats.json").write_text(
            json.dumps(ha_payload, ensure_ascii=False), encoding="utf-8"
        )
        syn_payload: dict[str, float] = {}
        for (a1, a2), delta in dataset.augment_synergies.items():
            key = f"{min(a1, a2)}|{max(a1, a2)}"
            syn_payload[key] = round(float(delta), 4)
        (CACHE_DIR / "augment_synergies.json").write_text(
            json.dumps(syn_payload, ensure_ascii=False), encoding="utf-8"
        )
    except Exception:
        pass


def _sync_from_aramhex(dataset: HexDataset) -> tuple[bool, int, str]:
    """Pull Chinese server hero x augment stats from czgreat/aramhex-data."""
    data = None
    last_err = ""
    for url in ARAMHEX_URLS:
        try:
            data = _http_get_json(url, timeout=4.5)
            if data:
                break
        except Exception as exc:
            last_err = str(exc)

    if not isinstance(data, dict):
        return False, 0, f"aramhex不可达({last_err[:40]})"

    added = 0
    champions_blob = data.get("champions") or data.get("heroes") or data.get("data") or {}
    items = champions_blob.items() if isinstance(champions_blob, dict) else enumerate(champions_blob)
    for k, entry in items:
        if not isinstance(entry, dict):
            continue
        cid = str(entry.get("championId") or entry.get("heroId") or entry.get("id") or k)
        hname = entry.get("name") or entry.get("heroName") or dataset.hero_id_to_name.get(cid)
        if not hname or hname not in dataset.champions:
            continue
        augs = entry.get("augments") or entry.get("augmentStats") or []
        aug_iter = augs.values() if isinstance(augs, dict) else augs
        for a in aug_iter:
            if not isinstance(a, dict):
                continue
            aname = _resolve_aug_name(dataset, str(a.get("name") or a.get("augment_name") or ""))
            if not aname:
                continue
            wr = _normalize_wr(a.get("winRate") or a.get("win_rate") or a.get("wr"))
            if wr is None:
                continue
            games = int(a.get("games") or a.get("matches") or a.get("picks") or 50)
            tier = a.get("tier")
            dataset.hero_augment_stats[(hname, aname)] = {
                "win_rate": wr,
                "games": games,
                "tier": int(tier) if isinstance(tier, (int, float)) else None,
                "source": "aramhex",
            }
            added += 1
    return True, added, f"aramhex(+{added})"


def _sync_from_blitz(dataset: HexDataset, hero_name: str | None) -> tuple[bool, int, int, str]:
    """Pull per-champion augment stats and augment trios/synergies from Blitz public API."""
    if not hero_name:
        return False, 0, 0, "未指定英雄"
    hero_id = dataset.hero_name_to_id.get(hero_name)
    if not hero_id or not hero_id.isdigit():
        return False, 0, 0, "缺少英雄ID"

    url = f"https://data.v2.iesdev.com/api/v1/query_objects/prod/lol/aram_mayhem_champion?champion_id={hero_id}"
    try:
        raw = _http_get_json(url, timeout=4.0)
    except Exception as exc:
        return False, 0, 0, f"blitz不可达({str(exc)[:35]})"

    added_stats = 0
    added_syns = 0
    payload = raw.get("data") if isinstance(raw, dict) and "data" in raw else raw
    if not isinstance(payload, dict):
        return False, 0, 0, "blitz返回格式不匹配"

    base_wr = float(dataset.champions.get(hero_name, {}).get("win_rate") or 0.50)

    # Parse per-champion augment stats
    augs = payload.get("augments") or payload.get("augment_stats") or []
    aug_iter = augs.values() if isinstance(augs, dict) else augs
    for a in aug_iter:
        if not isinstance(a, dict):
            continue
        aname = _resolve_aug_name(dataset, str(a.get("name") or a.get("augment_name") or ""))
        if not aname:
            continue
        wr = _normalize_wr(a.get("win_rate") or a.get("winRate"))
        if wr is None:
            wins = a.get("wins")
            games_v = a.get("games") or a.get("matches")
            if wins is not None and games_v and int(games_v) > 0:
                wr = round(float(wins) / float(games_v), 4)
        if wr is None:
            continue
        games = int(a.get("games") or a.get("matches") or 40)
        tier = a.get("tier")
        dataset.hero_augment_stats[(hero_name, aname)] = {
            "win_rate": wr,
            "games": games,
            "tier": int(tier) if isinstance(tier, (int, float)) else None,
            "source": "blitz",
        }
        added_stats += 1

    # Parse augment trios / synergy pairs
    trios = payload.get("trios") or payload.get("augment_trios") or payload.get("synergies") or []
    if isinstance(trios, list):
        for t in trios:
            if not isinstance(t, dict):
                continue
            names_raw = t.get("augments") or t.get("names") or []
            resolved = [_resolve_aug_name(dataset, str(x)) for x in names_raw]
            valid = [x for x in resolved if x]
            wr = _normalize_wr(t.get("win_rate") or t.get("winRate"))
            if len(valid) >= 2 and wr is not None:
                delta = round(wr - base_wr, 4)
                for i in range(len(valid)):
                    for j in range(i + 1, len(valid)):
                        a1, a2 = valid[i], valid[j]
                        if a1 != a2:
                            dataset.augment_synergies[(a1, a2)] = delta
                            dataset.augment_synergies[(a2, a1)] = delta
                            added_syns += 1

    return True, added_stats, added_syns, f"blitz(+{added_stats}卡/+ {added_syns}协同)"


def _sync_from_arammeta(dataset: HexDataset, hero_name: str | None) -> tuple[bool, int, str]:
    """Fallback per-champion augment stats from arammeta.com static JSON."""
    if not hero_name:
        return False, 0, "未指定英雄"
    hero_id = dataset.hero_name_to_id.get(hero_name)
    if not hero_id or not hero_id.isdigit():
        return False, 0, "缺少英雄ID"

    url = f"https://arammeta.com/api/champions/{hero_id}.json"
    try:
        raw = _http_get_json(url, timeout=4.0)
    except Exception as exc:
        return False, 0, f"arammeta不可达({str(exc)[:35]})"

    if not isinstance(raw, dict):
        return False, 0, "arammeta返回空"

    added = 0
    augs = raw.get("augments") or raw.get("recommendedAugments") or []
    for a in (augs.values() if isinstance(augs, dict) else augs):
        if not isinstance(a, dict):
            continue
        aname = _resolve_aug_name(dataset, str(a.get("name") or a.get("title") or ""))
        if not aname:
            continue
        wr = _normalize_wr(a.get("winRate") or a.get("win_rate"))
        if wr is None:
            continue
        games = int(a.get("games") or a.get("sampleSize") or 30)
        dataset.hero_augment_stats.setdefault(
            (hero_name, aname),
            {"win_rate": wr, "games": games, "tier": None, "source": "arammeta"},
        )
        added += 1
    return True, added, f"arammeta(+{added})"


def sync_online_hero_augment_data(dataset: HexDataset, hero_name: str | None = None) -> dict[str, Any]:
    """Sync hero x augment stats and synergy trios from all configured public sources and cache locally."""
    ok_ah, n_ah, msg_ah = _sync_from_aramhex(dataset)
    ok_bz, n_bz, n_syn, msg_bz = _sync_from_blitz(dataset, hero_name)
    ok_am, n_am, msg_am = _sync_from_arammeta(dataset, hero_name)

    if n_ah > 0 or n_bz > 0 or n_syn > 0 or n_am > 0:
        _save_cache(dataset)

    return {
        "aramhex": {"ok": ok_ah, "added": n_ah, "detail": msg_ah},
        "blitz": {"ok": ok_bz, "added_stats": n_bz, "added_synergies": n_syn, "detail": msg_bz},
        "arammeta": {"ok": ok_am, "added": n_am, "detail": msg_am},
        "total_hero_augment_stats": len(dataset.hero_augment_stats),
        "total_synergies": len(dataset.augment_synergies) // 2,
    }

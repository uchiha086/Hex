"""LCU lobby scout: ally/enemy recent match history, premade squad detection, and estimated hidden MMR."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
import time
from typing import Any

from lcu_client import LcuCredentials, _lcu_request, discover_lcu_credentials


TIER_BASE_MMR: dict[str, int] = {
    "IRON": 850,
    "BRONZE": 1000,
    "SILVER": 1180,
    "GOLD": 1380,
    "PLATINUM": 1580,
    "EMERALD": 1780,
    "DIAMOND": 2050,
    "MASTER": 2350,
    "GRANDMASTER": 2600,
    "CHALLENGER": 2850,
}

TIER_CN: dict[str, str] = {
    "IRON": "黑铁",
    "BRONZE": "青铜",
    "SILVER": "白银",
    "GOLD": "黄金",
    "PLATINUM": "铂金",
    "EMERALD": "翡翠",
    "DIAMOND": "钻石",
    "MASTER": "大师",
    "GRANDMASTER": "宗师",
    "CHALLENGER": "王者",
    "NONE": "未定级",
}

DIV_OFFSET: dict[str, int] = {"IV": 0, "III": 45, "II": 90, "I": 135}

_PLAYER_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_CACHE_TTL_SEC = 60.0


@dataclass
class PlayerScoutInfo:
    """Scout summary for a single ally or enemy player."""

    side: str  # "ally" or "enemy"
    puuid: str
    summoner_name: str
    hero_name: str
    is_local: bool = False
    rank_label: str = "未定级"
    estimated_mmr: int = 1250
    strength_tag: str = "中等马"
    games_checked: int = 0
    wins: int = 0
    losses: int = 0
    win_rate: float | None = None
    avg_kda: float = 0.0
    kda_text: str = "-"
    streak_text: str = ""
    premade_group: str = ""
    premade_size: int = 1
    recent_game_ids: list[int] = field(default_factory=list)


def estimate_hidden_mmr(
    tier: str,
    division: str,
    win_rate: float | None,
    avg_kda: float,
    games_checked: int,
) -> tuple[int, str, str]:
    """Estimate hidden MMR from ranked tier + recent ARAM/match performance."""
    t_up = (tier or "NONE").upper()
    if t_up in TIER_BASE_MMR:
        base = TIER_BASE_MMR[t_up] + DIV_OFFSET.get((division or "").upper(), 0)
        rank_label = f"{TIER_CN.get(t_up, t_up)}{division}" if t_up not in ("MASTER", "GRANDMASTER", "CHALLENGER") else TIER_CN[t_up]
    else:
        base = 1280
        rank_label = "未定级"

    perf_delta = 0.0
    if games_checked >= 3 and win_rate is not None:
        perf_delta += (win_rate - 0.50) * 320.0
        perf_delta += max(-1.5, min(3.0, avg_kda - 2.5)) * 32.0

    mmr = int(round(max(700, min(3200, base + perf_delta))))
    if mmr >= 1900 or (win_rate is not None and win_rate >= 0.70 and avg_kda >= 3.5):
        tag = "大腿"
    elif mmr >= 1550 or (win_rate is not None and win_rate >= 0.58):
        tag = "上等马"
    elif mmr >= 1220:
        tag = "中等马"
    else:
        tag = "下等马"
    return mmr, rank_label, tag


def detect_premade_groups(players: list[PlayerScoutInfo]) -> None:
    """Group players on the same side who share recent match gameIds into premade squads."""
    n = len(players)
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    game_sets = [set(p.recent_game_ids) for p in players]
    for i in range(n):
        if not game_sets[i]:
            continue
        for j in range(i + 1, n):
            if players[i].side != players[j].side:
                continue
            if game_sets[i] & game_sets[j]:
                union(i, j)

    groups: dict[int, list[int]] = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)

    labels = ["A", "B", "C", "D"]
    label_idx = 0
    for members in groups.values():
        if len(members) >= 2:
            code = labels[label_idx % len(labels)]
            label_idx += 1
            tag = f"{len(members)}排·{code}"
            for m in members:
                players[m].premade_group = tag
                players[m].premade_size = len(members)


def _fetch_player_profile(creds: LcuCredentials, puuid: str) -> dict[str, Any]:
    now = time.monotonic()
    cached = _PLAYER_CACHE.get(puuid)
    if cached and (now - cached[0]) < _CACHE_TTL_SEC:
        return cached[1]

    tier, division = "NONE", ""
    try:
        ranked = _lcu_request(creds, "GET", f"/lol-ranked/v1/ranked-stats/{puuid}", timeout=1.0) or {}
        qmap = ranked.get("queueMap") or {}
        solo = qmap.get("RANKED_SOLO_5x5") or {}
        flex = qmap.get("RANKED_FLEX_SR") or {}
        chosen = solo if solo.get("tier") and solo.get("tier") != "NONE" else flex
        tier = str(chosen.get("tier") or "NONE")
        division = str(chosen.get("division") or "")
    except Exception:
        pass

    wins = 0
    losses = 0
    total_k = 0
    total_d = 0
    total_a = 0
    recent_game_ids: list[int] = []
    outcomes: list[bool] = []
    try:
        mh = _lcu_request(
            creds,
            "GET",
            f"/lol-match-history/v1/products/lol/{puuid}/matches?begIndex=0&endIndex=9",
            timeout=1.5,
        ) or {}
        games = (mh.get("games") or {}).get("games") or []
        for g in games:
            gid = g.get("gameId")
            if isinstance(gid, int):
                recent_game_ids.append(gid)
            parts = g.get("participants") or []
            if not parts:
                continue
            stats = parts[0].get("stats") or {}
            won = bool(stats.get("win", False))
            outcomes.append(won)
            if won:
                wins += 1
            else:
                losses += 1
            total_k += int(stats.get("kills") or 0)
            total_d += int(stats.get("deaths") or 0)
            total_a += int(stats.get("assists") or 0)
    except Exception:
        pass

    games_checked = wins + losses
    win_rate = round(wins / games_checked, 4) if games_checked > 0 else None
    avg_kda = round((total_k + total_a) / max(1, total_d), 2) if games_checked > 0 else 0.0
    kda_text = (
        f"{total_k / games_checked:.1f}/{total_d / games_checked:.1f}/{total_a / games_checked:.1f}"
        if games_checked > 0
        else "-"
    )

    streak_text = ""
    if outcomes:
        first = outcomes[0]
        cnt = 0
        for o in outcomes:
            if o == first:
                cnt += 1
            else:
                break
        if cnt >= 2:
            streak_text = f"{cnt}连胜" if first else f"{cnt}连败"

    mmr, rank_label, strength_tag = estimate_hidden_mmr(tier, division, win_rate, avg_kda, games_checked)
    profile = {
        "rank_label": rank_label,
        "estimated_mmr": mmr,
        "strength_tag": strength_tag,
        "games_checked": games_checked,
        "wins": wins,
        "losses": losses,
        "win_rate": win_rate,
        "avg_kda": avg_kda,
        "kda_text": kda_text,
        "streak_text": streak_text,
        "recent_game_ids": recent_game_ids,
    }
    _PLAYER_CACHE[puuid] = (now, profile)
    return profile


def _resolve_summoner(creds: LcuCredentials, summoner_id: Any, puuid: str) -> tuple[str, str]:
    """Return (puuid, display_name) for a player."""
    if puuid:
        try:
            s = _lcu_request(creds, "GET", f"/lol-summoner/v2/summoners/puuid/{puuid}", timeout=0.8) or {}
            name = s.get("gameName") or s.get("displayName") or ""
            if name:
                return puuid, str(name)
        except Exception:
            pass
    if summoner_id:
        try:
            s = _lcu_request(creds, "GET", f"/lol-summoner/v1/summoners/{summoner_id}", timeout=0.8) or {}
            p = str(s.get("puuid") or puuid or "")
            name = s.get("gameName") or s.get("displayName") or f"召唤师#{summoner_id}"
            return p, str(name)
        except Exception:
            pass
    return puuid, "未知玩家"


def scout_current_lobby(hero_id_to_name: dict[str, str] | None = None) -> dict[str, Any]:
    """Scout all allies (ChampSelect) or allies + enemies (InProgress/Loading) via LCU."""
    creds = discover_lcu_credentials()
    if creds is None:
        return {"ok": False, "message": "未检测到运行中的《英雄联盟》客户端", "phase": "None", "allies": [], "enemies": []}

    try:
        phase = str(_lcu_request(creds, "GET", "/lol-gameflow/v1/gameflow-phase", timeout=0.8) or "None")
    except Exception:
        return {"ok": False, "message": "LCU 连接失败", "phase": "None", "allies": [], "enemies": []}

    me = {}
    try:
        me = _lcu_request(creds, "GET", "/lol-summoner/v1/current-summoner", timeout=0.8) or {}
    except Exception:
        pass
    my_puuid = str(me.get("puuid") or "")
    my_sid = me.get("summonerId")

    raw_players: list[tuple[str, str, Any, str, str, bool]] = []  # (side, puuid, sid, name, hero, is_local)

    if phase == "ChampSelect":
        try:
            cs = _lcu_request(creds, "GET", "/lol-champ-select/v1/session", timeout=1.0) or {}
            local_cell = cs.get("localPlayerCellId")
            for p in cs.get("myTeam", []):
                cid = str(p.get("championId") or "")
                hname = (hero_id_to_name.get(cid) if hero_id_to_name else None) or (f"英雄#{cid}" if cid else "未选")
                raw_players.append((
                    "ally",
                    str(p.get("puuid") or ""),
                    p.get("summonerId"),
                    str(p.get("gameName") or ""),
                    hname,
                    p.get("cellId") == local_cell,
                ))
        except Exception:
            pass
    elif phase in ("InProgress", "GameStart", "WaitingForStats", "PreEndOfGame", "EndOfGame"):
        try:
            gf = _lcu_request(creds, "GET", "/lol-gameflow/v1/session", timeout=1.0) or {}
            gdata = gf.get("gameData") or {}
            t1 = gdata.get("teamOne") or []
            t2 = gdata.get("teamTwo") or []
            in_t1 = any(
                (my_puuid and str(p.get("puuid") or "") == my_puuid)
                or (my_sid and p.get("summonerId") == my_sid)
                for p in t1
            )
            ally_raw, enemy_raw = (t1, t2) if in_t1 else (t2, t1)
            for side, group in (("ally", ally_raw), ("enemy", enemy_raw)):
                for p in group:
                    cid = str(p.get("championId") or "")
                    hname = (hero_id_to_name.get(cid) if hero_id_to_name else None) or (f"英雄#{cid}" if cid else "-")
                    p_puuid = str(p.get("puuid") or "")
                    p_sid = p.get("summonerId")
                    is_local = (bool(my_puuid) and p_puuid == my_puuid) or (bool(my_sid) and p_sid == my_sid)
                    raw_players.append((
                        side,
                        p_puuid,
                        p_sid,
                        str(p.get("summonerName") or p.get("gameName") or ""),
                        hname,
                        is_local,
                    ))
        except Exception:
            pass
    else:
        return {
            "ok": True,
            "message": f"当前阶段为 {phase}（进入选人或对局后可查全员战绩与隐藏分）",
            "phase": phase,
            "allies": [],
            "enemies": [],
        }

    players: list[PlayerScoutInfo] = []
    for side, puuid, sid, name, hname, is_local in raw_players:
        if not puuid or not name:
            puuid, resolved_name = _resolve_summoner(creds, sid, puuid)
            if not name:
                name = resolved_name
        prof = _fetch_player_profile(creds, puuid) if puuid else {}
        players.append(
            PlayerScoutInfo(
                side=side,
                puuid=puuid,
                summoner_name=name or "未知玩家",
                hero_name=hname,
                is_local=is_local,
                rank_label=prof.get("rank_label", "未定级"),
                estimated_mmr=int(prof.get("estimated_mmr", 1250)),
                strength_tag=prof.get("strength_tag", "中等马"),
                games_checked=int(prof.get("games_checked", 0)),
                wins=int(prof.get("wins", 0)),
                losses=int(prof.get("losses", 0)),
                win_rate=prof.get("win_rate"),
                avg_kda=float(prof.get("avg_kda", 0.0)),
                kda_text=str(prof.get("kda_text", "-")),
                streak_text=str(prof.get("streak_text", "")),
                recent_game_ids=list(prof.get("recent_game_ids", [])),
            )
        )

    detect_premade_groups(players)

    allies = [asdict(p) for p in players if p.side == "ally"]
    enemies = [asdict(p) for p in players if p.side == "enemy"]
    ally_avg_mmr = int(round(sum(p["estimated_mmr"] for p in allies) / len(allies))) if allies else 0
    enemy_avg_mmr = int(round(sum(p["estimated_mmr"] for p in enemies) / len(enemies))) if enemies else 0

    return {
        "ok": True,
        "phase": phase,
        "message": (
            f"选人阶段：已查询我方 {len(allies)} 人（进入载入/对局后将自动解锁敌方 5 人）"
            if phase == "ChampSelect"
            else f"对局中：我方均分 {ally_avg_mmr} vs 敌方均分 {enemy_avg_mmr}"
        ),
        "ally_avg_mmr": ally_avg_mmr,
        "enemy_avg_mmr": enemy_avg_mmr,
        "allies": allies,
        "enemies": enemies,
    }


def _score_single_match(won: bool, k: int, d: int, a: int, dmg: int, duration_min: float) -> float:
    kda = (k + a) / max(1, d)
    dpm = dmg / max(1.0, duration_min)
    raw = 42.0 + (12.0 if won else -4.0) + min(26.0, kda * 5.2) + min(20.0, dpm / 160.0)
    return round(max(15.0, min(99.5, raw)), 1)


def fetch_my_match_history(hero_id_to_name: dict[str, str] | None = None, limit: int = 30) -> dict[str, Any]:
    """Fetch local summoner's recent ARAM / Hextech ARAM match history via LCU."""
    creds = discover_lcu_credentials()
    if creds is None:
        return {"ok": False, "message": "未检测到运行中的《英雄联盟》客户端", "matches": []}

    try:
        me = _lcu_request(creds, "GET", "/lol-summoner/v1/current-summoner", timeout=1.0) or {}
    except Exception as exc:
        return {"ok": False, "message": f"获取召唤师信息失败: {exc}", "matches": []}

    puuid = str(me.get("puuid") or "")
    gname = str(me.get("gameName") or me.get("displayName") or "召唤师")
    tag = str(me.get("tagLine") or "")
    summoner_label = f"{gname}#{tag}" if tag else gname
    if not puuid:
        return {"ok": False, "message": "未能获取当前召唤师 PUUID", "matches": []}

    tier, division = "NONE", ""
    try:
        ranked = _lcu_request(creds, "GET", f"/lol-ranked/v1/ranked-stats/{puuid}", timeout=1.0) or {}
        qmap = ranked.get("queueMap") or {}
        solo = qmap.get("RANKED_SOLO_5x5") or {}
        flex = qmap.get("RANKED_FLEX_SR") or {}
        chosen = solo if solo.get("tier") and solo.get("tier") != "NONE" else flex
        tier = str(chosen.get("tier") or "NONE")
        division = str(chosen.get("division") or "")
    except Exception:
        pass

    try:
        mh = _lcu_request(
            creds,
            "GET",
            f"/lol-match-history/v1/products/lol/{puuid}/matches?begIndex=0&endIndex={max(9, limit - 1)}",
            timeout=2.0,
        ) or {}
        games = (mh.get("games") or {}).get("games") or []
    except Exception as exc:
        return {"ok": False, "message": f"拉取历史战绩失败: {exc}", "matches": []}

    today_str = datetime.now().strftime("%Y-%m-%d")
    matches: list[dict[str, Any]] = []
    hero_stats: dict[str, dict[str, Any]] = {}
    total_k = total_d = total_a = total_dmg = total_taken = total_gold = 0
    total_cs = 0.0
    total_min = 0.0
    wins = losses = 0

    for g in games:
        qid = int(g.get("queueId") or 0)
        gmode = str(g.get("gameMode") or "")
        # Prioritize ARAM / Hextech ARAM (450=ARAM, 2400/1700/KIWI=Hextech/Arena/Special ARAM)
        is_aram = qid in (450, 2400, 920) or "ARAM" in gmode.upper() or "KIWI" in gmode.upper()
        parts = g.get("participants") or []
        if not parts:
            continue
        p0 = parts[0]
        stats = p0.get("stats") or {}
        cid = str(p0.get("championId") or "")
        hname = (hero_id_to_name.get(cid) if hero_id_to_name else None) or f"英雄#{cid}"
        dur_sec = int(g.get("gameDuration") or 0)
        dur_min = max(1.0, dur_sec / 60.0)
        dur_str = f"{dur_sec // 60}:{dur_sec % 60:02d}"

        created_ms = int(g.get("gameCreation") or 0)
        if created_ms > 0:
            dt = datetime.fromtimestamp(created_ms / 1000.0)
            date_str = "今天" if dt.strftime("%Y-%m-%d") == today_str else dt.strftime("%m-%d")
        else:
            date_str = "-"

        won = bool(stats.get("win", False))
        k = int(stats.get("kills") or 0)
        d = int(stats.get("deaths") or 0)
        a = int(stats.get("assists") or 0)
        dmg = int(stats.get("totalDamageDealtToChampions") or 0)
        taken = int(stats.get("totalDamageTaken") or 0)
        gold = int(stats.get("goldEarned") or 0)
        cs = int(stats.get("totalMinionsKilled") or 0) + int(stats.get("neutralMinionsKilled") or 0)
        items = [int(stats.get(f"item{i}") or 0) for i in range(6) if int(stats.get(f"item{i}") or 0) > 0]
        score = _score_single_match(won, k, d, a, dmg, dur_min)

        mode_label = "海克斯大乱斗" if qid == 2400 or "KIWI" in gmode.upper() else ("极地大乱斗" if is_aram else gmode or f"模式{qid}")

        matches.append({
            "game_id": g.get("gameId"),
            "hero_id": cid,
            "hero_name": hname,
            "won": won,
            "is_aram": is_aram,
            "mode_label": mode_label,
            "date_str": date_str,
            "duration_str": dur_str,
            "kills": k,
            "deaths": d,
            "assists": a,
            "kda_text": f"{k} / {d} / {a}",
            "score": score,
            "damage": dmg,
            "taken": taken,
            "gold": gold,
            "items": items,
        })

        if won:
            wins += 1
        else:
            losses += 1
        total_k += k
        total_d += d
        total_a += a
        total_dmg += dmg
        total_taken += taken
        total_gold += gold
        total_cs += cs
        total_min += dur_min

        hs = hero_stats.setdefault(hname, {"hero_name": hname, "hero_id": cid, "games": 0, "wins": 0, "k": 0, "d": 0, "a": 0})
        hs["games"] += 1
        if won:
            hs["wins"] += 1
        hs["k"] += k
        hs["d"] += d
        hs["a"] += a

    # If user has ARAM matches, default to showing ARAM matches first (still keeping all available)
    n = len(matches)
    win_rate = round(wins / n, 4) if n else None
    avg_kda = round((total_k + total_a) / max(1, total_d), 2) if n else 0.0
    avg_score = round(sum(m["score"] for m in matches) / n, 1) if n else 0.0
    mmr, rank_label, _ = estimate_hidden_mmr(tier, division, win_rate, avg_kda, n)

    top_heroes = sorted(hero_stats.values(), key=lambda x: (x["games"], x["wins"]), reverse=True)[:8]
    for h in top_heroes:
        h["losses"] = h["games"] - h["wins"]
        h["win_rate"] = round(h["wins"] / h["games"] * 100.0, 0)
        h["kda"] = round((h["k"] + h["a"]) / max(1, h["d"]), 2)

    return {
        "ok": True,
        "summoner_name": summoner_label,
        "rank_label": rank_label,
        "estimated_mmr": mmr,
        "games": n,
        "wins": wins,
        "losses": losses,
        "win_rate": round(win_rate * 100.0, 1) if win_rate is not None else 0.0,
        "avg_kda": avg_kda,
        "avg_score": avg_score,
        "avg_damage": int(total_dmg / n) if n else 0,
        "avg_taken": int(total_taken / n) if n else 0,
        "avg_gold": int(total_gold / n) if n else 0,
        "cs_per_min": round(total_cs / max(1.0, total_min), 2) if n else 0.0,
        "top_heroes": top_heroes,
        "matches": matches,
    }

"""Auto-detect current champion, enemy team, and game time from Riot Live Client Data API."""

from __future__ import annotations

import json
import ssl
import urllib.request
from dataclasses import dataclass, field


LIVE_CLIENT_URL = "https://127.0.0.1:2999/liveclientdata/allgamedata"


@dataclass
class LiveGameState:
    """Snapshot of the active League of Legends match."""

    in_game: bool
    champion_name: str | None = None
    game_time_sec: float = 0.0
    level: int = 1
    enemy_champions: list[str] = field(default_factory=list)


def fetch_live_game_state(timeout: float = 0.4) -> LiveGameState:
    """Query local Riot Live Client API (port 2999). Returns in_game=False when idle."""
    ctx = ssl._create_unverified_context()
    req = urllib.request.Request(LIVE_CLIENT_URL, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return LiveGameState(in_game=False)

    active = data.get("activePlayer") or {}
    game_data = data.get("gameData") or {}
    all_players = data.get("allPlayers") or []

    champion_name = active.get("championName")
    my_team = None
    summoner = active.get("summonerName")
    for player in all_players:
        if player.get("summonerName") == summoner or (champion_name and player.get("championName") == champion_name):
            my_team = player.get("team")
            if not champion_name:
                champion_name = player.get("championName")
            break

    enemies = [
        str(p["championName"])
        for p in all_players
        if my_team and p.get("team") and p.get("team") != my_team and p.get("championName")
    ]

    return LiveGameState(
        in_game=True,
        champion_name=champion_name,
        game_time_sec=float(game_data.get("gameTime", 0.0)),
        level=int(active.get("level", 1)),
        enemy_champions=enemies,
    )


def infer_stage_from_level(level: int) -> int:
    """Approximate ARAM augment stage (1..4) from champion level."""
    if level < 7:
        return 1
    if level < 11:
        return 2
    if level < 15:
        return 3
    return 4

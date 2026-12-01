"""Riot Live Client API + LCU (lockfile/process) integration with gameflow and item_set_sync."""

from __future__ import annotations

import base64
import json
import re
import ssl
import subprocess
import time
import urllib.request
from dataclasses import dataclass, field
from typing import Any


LIVE_CLIENT_URL = "https://127.0.0.1:2999/liveclientdata/allgamedata"
_CREDS_CACHE: tuple[float, LcuCredentials | None] = (0.0, None)
_CREDS_TTL_SEC = 5.0


@dataclass
class LcuCredentials:
    port: int
    token: str

    @property
    def auth_header(self) -> str:
        raw = f"riot:{self.token}".encode("utf-8")
        return "Basic " + base64.b64encode(raw).decode("ascii")


@dataclass
class LiveGameState:
    """Combined snapshot from Live Client API and LCU."""

    in_game: bool
    signal_source: str = "none"
    gameflow_phase: str = "None"
    lcu_connected: bool = False
    champion_name: str | None = None
    champion_id: str | None = None
    game_time_sec: float = 0.0
    level: int = 1
    enemy_champions: list[str] = field(default_factory=list)


def discover_lcu_credentials(force_refresh: bool = False) -> LcuCredentials | None:
    """Find LeagueClientUx.exe --app-port and --remoting-auth-token via CIM (cached)."""
    global _CREDS_CACHE
    now = time.monotonic()
    cached_at, cached_creds = _CREDS_CACHE
    if not force_refresh and (now - cached_at) < _CREDS_TTL_SEC:
        return cached_creds

    cmd = [
        "powershell",
        "-NoProfile",
        "-Command",
        "Get-CimInstance Win32_Process -Filter \"Name='LeagueClientUx.exe'\" | Select-Object -ExpandProperty CommandLine",
    ]
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1.5, creationflags=creationflags)
        cmdline = proc.stdout or ""
    except Exception:
        _CREDS_CACHE = (now, None)
        return None
    port_m = re.search(r"--app-port=(\d+)", cmdline)
    tok_m = re.search(r"--remoting-auth-token=([\w-]+)", cmdline)
    if not port_m or not tok_m:
        _CREDS_CACHE = (now, None)
        return None
    creds = LcuCredentials(port=int(port_m.group(1)), token=tok_m.group(1))
    _CREDS_CACHE = (now, creds)
    return creds


def _lcu_request(creds: LcuCredentials, method: str, path: str, payload: Any = None, timeout: float = 1.0) -> Any:
    ctx = ssl._create_unverified_context()
    url = f"https://127.0.0.1:{creds.port}{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Authorization": creds.auth_header}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw else None


def fetch_live_game_state(timeout: float = 0.4, hero_id_to_name: dict[str, str] | None = None) -> LiveGameState:
    """Query Riot Live Client API (2999) and fallback/enrich with LCU gameflow."""
    ctx = ssl._create_unverified_context()
    req = urllib.request.Request(LIVE_CLIENT_URL, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            data = json.loads(resp.read().decode("utf-8"))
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
            signal_source="direct_live_client",
            gameflow_phase="InProgress",
            lcu_connected=True,
            champion_name=champion_name,
            game_time_sec=float(game_data.get("gameTime", 0.0)),
            level=int(active.get("level", 1)),
            enemy_champions=enemies,
        )
    except Exception:
        pass

    # Fallback to LCU (ChampSelect / Lobby / EndOfGame)
    creds = discover_lcu_credentials()
    if creds is None:
        return LiveGameState(in_game=False)
    try:
        phase = str(_lcu_request(creds, "GET", "/lol-gameflow/v1/gameflow-phase") or "None")
        champ_id: str | None = None
        champ_name: str | None = None
        if phase == "ChampSelect":
            session = _lcu_request(creds, "GET", "/lol-champ-select/v1/session") or {}
            local_cell = session.get("localPlayerCellId")
            for p in session.get("myTeam", []):
                if p.get("cellId") == local_cell and p.get("championId"):
                    champ_id = str(p["championId"])
                    if hero_id_to_name:
                        champ_name = hero_id_to_name.get(champ_id)
                    break
        return LiveGameState(
            in_game=phase == "InProgress",
            signal_source="direct_lcu",
            gameflow_phase=phase,
            lcu_connected=True,
            champion_name=champ_name,
            champion_id=champ_id,
        )
    except Exception:
        return LiveGameState(in_game=False)


def sync_item_set_to_lcu(
    hero_name: str,
    hero_id: str | None,
    starter_items: list[dict[str, Any]],
    core_items: list[dict[str, Any]],
) -> tuple[bool, str]:
    """Write recommended ARAM build into League Client item sets via LCU API."""
    creds = discover_lcu_credentials()
    if creds is None:
        return False, "未检测到运行中的《英雄联盟》客户端 (LeagueClientUx.exe)"
    try:
        summoner = _lcu_request(creds, "GET", "/lol-summoner/v1/current-summoner") or {}
        summoner_id = summoner.get("summonerId")
        if not summoner_id:
            return False, "无法获取当前召唤师 ID"

        existing = _lcu_request(creds, "GET", f"/lol-item-sets/v1/item-sets/{summoner_id}/sets") or {}
        item_sets = list(existing.get("itemSets", []))
        # Remove previous HexBox entry for this hero to keep sets clean
        item_sets = [s for s in item_sets if not str(s.get("uid", "")).startswith("hexbox-demo-")]

        blocks = []
        if starter_items:
            blocks.append({
                "type": "HexBox 出门装",
                "items": [{"id": str(i["id"]), "count": 1} for i in starter_items if i.get("id")],
            })
        if core_items:
            blocks.append({
                "type": "HexBox 核心公式装",
                "items": [{"id": str(i["id"]), "count": 1} for i in core_items if i.get("id")],
            })

        new_set = {
            "uid": f"hexbox-demo-{hero_id or hero_name}",
            "title": f"HexBox · {hero_name} (大乱斗)",
            "type": "custom",
            "map": "HA",
            "mode": "ARAM",
            "sortrank": 0,
            "associatedChampions": [int(hero_id)] if hero_id and hero_id.isdigit() else [],
            "associatedMaps": [12],
            "blocks": blocks,
        }
        item_sets.insert(0, new_set)
        payload = {"itemSets": item_sets, "accountId": summoner.get("accountId"), "timestamp": existing.get("timestamp", 0)}
        _lcu_request(creds, "PUT", f"/lol-item-sets/v1/item-sets/{summoner_id}/sets", payload=payload)
        return True, f"已同步「{hero_name}」推荐出装到客户端装备集"
    except Exception as exc:
        return False, f"写入客户端装备集失败: {exc}"


def infer_stage_from_level(level: int) -> int:
    """Approximate ARAM augment stage (1..4) from champion level."""
    if level < 7:
        return 1
    if level < 11:
        return 2
    if level < 15:
        return 3
    return 4

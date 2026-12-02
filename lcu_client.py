"""Riot Live Client API + LCU (lockfile/process) integration with gameflow and item_set_sync."""

from __future__ import annotations

import base64
import ctypes
import json
import re
import ssl
import subprocess
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import winreg
except ImportError:  # pragma: no cover
    winreg = None


LIVE_CLIENT_URL = "https://127.0.0.1:2999/liveclientdata/allgamedata"
_CREDS_CACHE: tuple[float, LcuCredentials | None] = (0.0, None)
_CREDS_TTL_SEC = 5.0
_REG_LOCKFILES_CACHE: list[Path] | None = None
_LAST_LCU_DEBUG: dict[str, Any] = {}


def get_lcu_debug_info() -> dict[str, Any]:
    return dict(_LAST_LCU_DEBUG)


def _read_shared_file(path: Path) -> str:
    """Read a file on Windows with FILE_SHARE_READ|WRITE|DELETE so locked League lockfile never fails with WinError 32."""
    try:
        kernel32 = ctypes.windll.kernel32
        GENERIC_READ = 0x80000000
        FILE_SHARE_ALL = 0x00000001 | 0x00000002 | 0x00000004  # READ | WRITE | DELETE
        OPEN_EXISTING = 3
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        kernel32.CreateFileW.restype = ctypes.c_void_p
        handle = kernel32.CreateFileW(str(path), GENERIC_READ, FILE_SHARE_ALL, None, OPEN_EXISTING, 0, None)
        if handle == INVALID_HANDLE_VALUE or not handle:
            raise OSError(f"CreateFileW failed: {ctypes.GetLastError()}")
        try:
            buf = ctypes.create_string_buffer(4096)
            read_bytes = ctypes.c_ulong(0)
            ok = kernel32.ReadFile(ctypes.c_void_p(handle), buf, 4096, ctypes.byref(read_bytes), None)
            if not ok:
                raise OSError(f"ReadFile failed: {ctypes.GetLastError()}")
            return buf.raw[: read_bytes.value].decode("utf-8", errors="ignore")
        finally:
            kernel32.CloseHandle(ctypes.c_void_p(handle))
    except Exception:
        return path.read_text(encoding="utf-8", errors="ignore")


def _discover_lockfiles_from_registry() -> list[Path]:
    """Read Tencent/WeGame/Riot LoL install paths from Windows Registry (no admin required)."""
    global _REG_LOCKFILES_CACHE
    if _REG_LOCKFILES_CACHE is not None:
        return _REG_LOCKFILES_CACHE

    found: list[Path] = []
    seen: set[str] = set()

    def _add_dir(raw_dir: str) -> None:
        cleaned = raw_dir.strip().strip('"')
        if not cleaned:
            return
        base = Path(cleaned)
        for cand in (base / "LeagueClient" / "lockfile", base / "lockfile", base.parent / "LeagueClient" / "lockfile"):
            key = str(cand).lower()
            if key not in seen:
                seen.add(key)
                found.append(cand)

    if winreg is not None:
        reg_queries = [
            (winreg.HKEY_CURRENT_USER, r"Software\Tencent\LOL", ("InstallPath", "InstallLocation")),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Tencent\LOL", ("InstallPath", "InstallLocation")),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Tencent\LOL", ("InstallPath", "InstallLocation")),
            (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall\英雄联盟", ("InstallLocation", "DisplayIcon")),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\英雄联盟", ("InstallLocation", "DisplayIcon")),
            (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall\Riot Game league_of_legends.live", ("InstallLocation",)),
        ]
        for root, subkey, val_names in reg_queries:
            try:
                with winreg.OpenKey(root, subkey) as k:
                    for vname in val_names:
                        try:
                            val, _ = winreg.QueryValueEx(k, vname)
                            if isinstance(val, str) and val.strip():
                                p = Path(val.strip().strip('"'))
                                _add_dir(str(p.parent if p.suffix.lower() == ".exe" else p))
                        except OSError:
                            pass
            except OSError:
                pass

    # Also check Riot Global product_settings.yaml / RiotClientInstalls.json
    riot_meta = Path("C:/ProgramData/Riot Games/Metadata/league_of_legends.live/league_of_legends.live.product_settings.yaml")
    try:
        if riot_meta.exists():
            txt = riot_meta.read_text(encoding="utf-8", errors="ignore")
            m = re.search(r'product_install_full_path:\s*"?([^"\r\n]+)"?', txt)
            if m:
                _add_dir(m.group(1))
    except Exception:
        pass

    _REG_LOCKFILES_CACHE = found
    return found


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
    bench_champions: list[str] = field(default_factory=list)
    ally_champions: list[str] = field(default_factory=list)
    my_team_slots: list[dict[str, Any]] = field(default_factory=list)


def _discover_from_ux_logs(lockfile_paths: list[Path]) -> LcuCredentials | None:
    """Fallback for Tencent/WeGame non-admin mode: parse latest LeagueClientUx.log for port & token."""
    log_dirs: list[Path] = []
    seen: set[str] = set()
    for lf in lockfile_paths:
        ldir = lf.parent / "Logs" / "LeagueClient Logs"
        key = str(ldir).lower()
        if key not in seen:
            seen.add(key)
            log_dirs.append(ldir)

    candidates: list[Path] = []
    for ldir in log_dirs:
        try:
            if ldir.exists():
                candidates.extend(ldir.glob("*_LeagueClientUx.log"))
                candidates.extend(ldir.glob("*_LeagueClient.log"))
        except Exception:
            pass

    if not candidates:
        return None
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    for log_path in candidates[:5]:
        try:
            with log_path.open("r", encoding="utf-8", errors="ignore") as f:
                head = f.read(131072)
            m_url = re.search(r"https://riot:([\w-]+)@127\.0\.0\.1:(\d+)", head)
            if m_url:
                creds = LcuCredentials(port=int(m_url.group(2)), token=m_url.group(1))
            else:
                pm = re.search(r"--app-port=(\d+)", head)
                tm = re.search(r"--remoting-auth-token=([\w-]+)", head)
                if not pm or not tm:
                    continue
                creds = LcuCredentials(port=int(pm.group(1)), token=tm.group(1))
            # Verify this log belongs to the currently running client
            _lcu_request(creds, "GET", "/lol-gameflow/v1/gameflow-phase", timeout=0.6)
            return creds
        except Exception:
            continue
    return None


def discover_lcu_credentials(force_refresh: bool = False) -> LcuCredentials | None:
    """Find LCU port & token via lockfile -> LeagueClientUx.log -> CIM (cached, non-admin friendly)."""
    global _CREDS_CACHE, _LAST_LCU_DEBUG
    now = time.monotonic()
    cached_at, cached_creds = _CREDS_CACHE
    if not force_refresh and (now - cached_at) < _CREDS_TTL_SEC:
        return cached_creds

    reg_lockfiles = list(_discover_lockfiles_from_registry())
    candidate_lockfiles: list[Path] = list(reg_lockfiles)
    for drive in ("C", "D", "E", "F", "G"):
        candidate_lockfiles.extend([
            Path(f"{drive}:/WeGameApps/英雄联盟/LeagueClient/lockfile"),
            Path(f"{drive}:/Program Files/Tencent/英雄联盟/LeagueClient/lockfile"),
            Path(f"{drive}:/Program Files (x86)/Tencent/英雄联盟/LeagueClient/lockfile"),
            Path(f"{drive}:/英雄联盟/LeagueClient/lockfile"),
            Path(f"{drive}:/Riot Games/League of Legends/lockfile"),
        ])

    debug: dict[str, Any] = {
        "reg_lockfiles": [str(p) for p in reg_lockfiles[:3]],
        "lockfile_hit": None,
        "ux_log_hit": False,
        "cim_hit": False,
        "cim_error": None,
    }

    # 1) Fast path: read lockfile directly with FILE_SHARE_ALL (no admin, no PowerShell)
    for lockfile in candidate_lockfiles:
        try:
            if lockfile.exists():
                parts = _read_shared_file(lockfile).strip().split(":")
                if len(parts) >= 4 and parts[2].isdigit():
                    creds = LcuCredentials(port=int(parts[2]), token=parts[3])
                    _lcu_request(creds, "GET", "/lol-gameflow/v1/gameflow-phase", timeout=0.6)
                    debug["lockfile_hit"] = str(lockfile)
                    _LAST_LCU_DEBUG = debug
                    _CREDS_CACHE = (now, creds)
                    return creds
        except Exception as exc:
            debug["lockfile_error"] = f"{lockfile}: {exc}"

    # 2) Non-admin Tencent/WeGame path: parse latest LeagueClientUx.log
    log_creds = _discover_from_ux_logs(candidate_lockfiles)
    if log_creds is not None:
        debug["ux_log_hit"] = True
        _LAST_LCU_DEBUG = debug
        _CREDS_CACHE = (now, log_creds)
        return log_creds

    # 3) Fallback: query LeagueClientUx.exe CommandLine via PowerShell CIM
    cmd = [
        "powershell",
        "-NoProfile",
        "-Command",
        "$p = Get-CimInstance Win32_Process -Filter \"Name='LeagueClientUx.exe'\" | Select-Object -First 1 CommandLine, ExecutablePath; "
        "if ($p) { Write-Output ($p.CommandLine); Write-Output ('EXE=' + $p.ExecutablePath) }",
    ]
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    cmdline = ""
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3.0, creationflags=creationflags)
        cmdline = proc.stdout or ""
    except Exception as exc:
        debug["cim_error"] = str(exc)

    port_m = re.search(r"--app-port=(\d+)", cmdline)
    tok_m = re.search(r"--remoting-auth-token=([\w-]+)", cmdline)
    if port_m and tok_m:
        creds = LcuCredentials(port=int(port_m.group(1)), token=tok_m.group(1))
        debug["cim_hit"] = True
        _LAST_LCU_DEBUG = debug
        _CREDS_CACHE = (now, creds)
        return creds

    _LAST_LCU_DEBUG = debug
    _CREDS_CACHE = (now, None)
    return None


def _lcu_request(creds: LcuCredentials, method: str, path: str, payload: Any = None, timeout: float = 1.0) -> Any:
    ctx = ssl._create_unverified_context()
    url = f"https://127.0.0.1:{creds.port}{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Authorization": creds.auth_header}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=ctx),
    )
    with opener.open(req, timeout=timeout) as resp:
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
        bench_names: list[str] = []
        ally_names: list[str] = []
        team_slots: list[dict[str, Any]] = []
        if phase == "ChampSelect":
            session = _lcu_request(creds, "GET", "/lol-champ-select/v1/session") or {}
            local_cell = session.get("localPlayerCellId")
            for idx, p in enumerate(session.get("myTeam", [])):
                cid = p.get("championId")
                cid_str = str(cid) if cid else ""
                cname = hero_id_to_name.get(cid_str) if (hero_id_to_name and cid_str) else None
                is_local = p.get("cellId") == local_cell
                team_slots.append({"slot_index": idx, "hero_name": cname, "is_local": is_local})
                if is_local and cid_str:
                    champ_id = cid_str
                    champ_name = cname
                elif cname:
                    ally_names.append(cname)
            raw_bench = session.get("benchChampions") or session.get("benchChampionIds") or []
            for b in raw_bench:
                bcid = b.get("championId") if isinstance(b, dict) else b
                if bcid:
                    bname = (hero_id_to_name.get(str(bcid)) if hero_id_to_name else None) or f"英雄#{bcid}"
                    if bname not in bench_names:
                        bench_names.append(bname)
        return LiveGameState(
            in_game=phase == "InProgress",
            signal_source="direct_lcu",
            gameflow_phase=phase,
            lcu_connected=True,
            champion_name=champ_name,
            champion_id=champ_id,
            bench_champions=bench_names,
            ally_champions=ally_names,
            my_team_slots=team_slots,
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


def fetch_postgame_stats(hero_id_to_name: dict[str, str] | None = None) -> dict[str, Any] | None:
    """Fetch local player's end-of-game stats from LCU /lol-end-of-game/v1/eog-stats-block."""
    creds = discover_lcu_credentials()
    if creds is None:
        return None
    try:
        block = _lcu_request(creds, "GET", "/lol-end-of-game/v1/eog-stats-block", timeout=1.2)
        if not isinstance(block, dict):
            return None
        game_len_sec = float(block.get("gameLength") or 0.0)
        if game_len_sec <= 60.0:
            return None
        local = block.get("localPlayer") or {}
        stats = local.get("stats") or {}
        cid = str(local.get("championId") or "")
        hero_name = hero_id_to_name.get(cid) if (hero_id_to_name and cid) else None
        return {
            "game_id": block.get("gameId"),
            "hero_name": hero_name,
            "minutes": round(game_len_sec / 60.0, 2),
            "damage": float(stats.get("TOTAL_DAMAGE_DEALT_TO_CHAMPIONS") or 0.0),
            "taken": float(stats.get("TOTAL_DAMAGE_TAKEN") or 0.0),
            "heal": float(stats.get("TOTAL_HEAL") or 0.0),
        }
    except Exception:
        return None


_ARAM_RUNE_PRESETS: dict[str, dict[str, Any]] = {
    "physical": {
        "primaryStyleId": 8000,   # Precision
        "subStyleId": 8100,       # Domination
        "selectedPerkIds": [8008, 9111, 9104, 8014, 8139, 8106, 5005, 5008, 5001],
        "label": "致命节奏 · 精密/主宰",
    },
    "magic": {
        "primaryStyleId": 8200,   # Sorcery
        "subStyleId": 8000,       # Precision
        "selectedPerkIds": [8229, 8226, 8210, 8237, 8009, 8014, 5008, 5008, 5001],
        "label": "奥术彗星 · 巫术/精密",
    },
    "balanced": {
        "primaryStyleId": 8100,   # Domination
        "subStyleId": 8000,       # Precision
        "selectedPerkIds": [8128, 8126, 8138, 8106, 9111, 8014, 5008, 5008, 5001],
        "label": "黑暗收割 · 主宰/精密",
    },
}


def sync_runes_to_lcu(
    hero_name: str,
    damage_profile: dict[str, float] | None = None,
) -> tuple[bool, str]:
    """Create or update an ARAM rune page in the League Client via LCU /lol-perks/v1/pages."""
    creds = discover_lcu_credentials()
    if creds is None:
        return False, "未检测到运行中的《英雄联盟》客户端 (LeagueClientUx.exe)"

    profile_key = "balanced"
    if damage_profile:
        phys = float(damage_profile.get("physical", 0.5))
        magic = float(damage_profile.get("magic", 0.5))
        if phys - magic >= 0.15:
            profile_key = "physical"
        elif magic - phys >= 0.15:
            profile_key = "magic"

    preset = _ARAM_RUNE_PRESETS[profile_key]
    try:
        pages = _lcu_request(creds, "GET", "/lol-perks/v1/pages") or []
        for p in pages:
            if p.get("isDeletable") and str(p.get("name", "")).startswith("HexBox · "):
                try:
                    _lcu_request(creds, "DELETE", f"/lol-perks/v1/pages/{p['id']}")
                except Exception:
                    pass

        payload = {
            "name": f"HexBox · {hero_name}",
            "primaryStyleId": preset["primaryStyleId"],
            "subStyleId": preset["subStyleId"],
            "selectedPerkIds": preset["selectedPerkIds"],
            "current": True,
        }
        _lcu_request(creds, "POST", "/lol-perks/v1/pages", payload=payload)
        return True, f"已为「{hero_name}」写入符文页（{preset['label']}）"
    except Exception as exc:
        return False, f"写入符文页失败: {exc}"

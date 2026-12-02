"""Local Starlette API server, LCU/LiveClient watcher, item-set sync, and telemetry."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
import urllib.request
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable

import anyio
import uvicorn
from PIL import Image
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from config_store import load_config, save_config
from data_loader import load_dataset
from generate_test_shot import create_mock_screenshot
from lcu_client import (
    fetch_live_game_state,
    fetch_postgame_stats,
    get_lcu_debug_info,
    infer_stage_from_level,
    sync_item_set_to_lcu,
    sync_runes_to_lcu,
)
from lobby_scout import fetch_my_match_history, scout_current_lobby
from ocr_engine import AugmentOcrEngine, capture_game_or_fullscreen
from online_data import sync_online_hero_augment_data
from recommender import (
    classify_enemy_comp,
    estimate_reroll_gain,
    evaluate_postgame_benchmark,
    get_hero_guide,
    get_pregame_hero_insights,
    score_augments,
)
from window_tracker import is_lol_game_foreground


_BASE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
WEB_DIR = _BASE_DIR / "web"


class HexServiceState:
    """Thread-safe shared state between background watcher, LCU, and Web UI."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self._engine_lock = threading.Lock()
        self.dataset = load_dataset()
        self.ocr_engine: AugmentOcrEngine | None = None
        self.hero_name = (
            "寒冰射手"
            if "寒冰射手" in self.dataset.champions
            else (self.dataset.champion_names[0] if self.dataset.champion_names else "未知英雄")
        )
        self.stage = 1
        self.enemy_comp = "balanced"
        self.enemy_champions: list[str] = []
        self.bench_champions: list[str] = []
        self.ally_champions: list[str] = []
        self.picked_augments: list[str] = []
        self.in_game = False
        self.lcu_connected = False
        self.gameflow_phase = "None"
        self.signal_source = "manual"
        cfg = load_config()
        self.auto_watch = bool(cfg.get("auto_watch", True))
        self.auto_collapse = bool(cfg.get("auto_collapse", True))
        self.overlay_enabled = bool(cfg.get("overlay_enabled", True))
        self.only_in_game_watch = bool(cfg.get("only_in_game_watch", True))
        self.overlay_alpha = float(cfg.get("overlay_alpha", 0.90))
        self.state_version = 1
        self.recommendations: list[dict[str, Any]] = []
        self.reroll_advice: dict[str, Any] | None = None
        self.last_postgame_eval: dict[str, Any] | None = None
        self._last_eog_game_id: Any = None
        self.detector_source = "-"
        self.status_text = f"自动监听中 · 数据包 v{self.dataset.patch}"
        self.last_signature: tuple[str, ...] | None = None
        self.hit_streak = 0
        self.miss_streak = 0
        self.busy = False
        self.popup_callback: Callable[[bool], None] | None = None
        self.overlay_callback: Callable[..., None] | None = None
        self.champ_select_overlay_callback: Callable[[list[dict[str, Any]], list[dict[str, Any]]], None] | None = None
        self.scout_popup_callback: Callable[[dict[str, Any]], None] | None = None
        self.alpha_callback: Callable[[float], None] | None = None
        self._scout_shown_match = False

        ranked_heroes = sorted(
            (
                (name, float(info["win_rate"]))
                for name, info in self.dataset.champions.items()
                if info.get("win_rate") is not None
            ),
            key=lambda x: x[1],
            reverse=True,
        )
        self.hero_wr_rank: dict[str, int] = {name: idx + 1 for idx, (name, _) in enumerate(ranked_heroes)}

        # Telemetry metrics
        self.scan_count = 0
        self.empty_frames = 0
        self.last_ocr_ms = 0.0
        self.ocr_backend = "unknown"

    def get_engine(self) -> AugmentOcrEngine:
        with self._engine_lock:
            if self.ocr_engine is None:
                self.ocr_engine = AugmentOcrEngine(self.dataset)
                self.ocr_backend = self.ocr_engine.backend_name
            return self.ocr_engine

    def _recompute_reroll(self, recs_dicts: list[dict[str, Any]]) -> dict[str, Any] | None:
        if not recs_dicts:
            return None
        from recommender import AugmentRecommendation

        rec_objs = [AugmentRecommendation(**r) for r in recs_dicts]
        adv = estimate_reroll_gain(
            self.dataset,
            rec_objs,
            stage=self.stage,
            hero_name=self.hero_name,
            enemy_comp=self.enemy_comp,
            picked_augments=self.picked_augments,
        )
        return asdict(adv) if adv else None

    def snapshot(self, include_champions: bool = True) -> dict[str, Any]:
        with self.lock:
            guide = get_hero_guide(self.dataset, self.hero_name)
            pregame = get_pregame_hero_insights(
                self.dataset,
                self.hero_name,
                stage=self.stage,
                enemy_comp=self.enemy_comp,
                bench_champions=self.bench_champions,
                ally_champions=self.ally_champions,
            )
            empty_rate = round((self.empty_frames / self.scan_count) * 100.0, 1) if self.scan_count else 0.0
            payload = {
                "state_version": self.state_version,
                "patch": self.dataset.patch,
                "hero_name": self.hero_name,
                "stage": self.stage,
                "enemy_comp": self.enemy_comp,
                "enemy_champions": self.enemy_champions,
                "bench_champions": self.bench_champions,
                "ally_champions": self.ally_champions,
                "picked_augments": self.picked_augments,
                "in_game": self.in_game,
                "lcu_connected": self.lcu_connected,
                "gameflow_phase": self.gameflow_phase,
                "signal_source": self.signal_source,
                "auto_watch": self.auto_watch,
                "auto_collapse": self.auto_collapse,
                "overlay_enabled": self.overlay_enabled,
                "only_in_game_watch": self.only_in_game_watch,
                "overlay_alpha": self.overlay_alpha,
                "recommendations": self.recommendations,
                "reroll_advice": self.reroll_advice,
                "last_postgame_eval": self.last_postgame_eval,
                "detector_source": self.detector_source,
                "status_text": self.status_text,
                "hero_guide": asdict(guide),
                "pregame_insights": asdict(pregame),
                "telemetry": {
                    "scan_count": self.scan_count,
                    "empty_frames": self.empty_frames,
                    "empty_rate": empty_rate,
                    "last_ocr_ms": round(self.last_ocr_ms, 1),
                    "ocr_backend": self.ocr_backend,
                },
            }
            if include_champions:
                payload["champions"] = self.dataset.champion_names
            return payload

    def run_ocr_on_image(
        self,
        img: Image.Image,
        min_confidence: float = 45.0,
        title_crop_only: bool = False,
        auto_popup: bool = False,
        origin: tuple[int, int] = (0, 0),
        bound_to_game: bool = False,
    ) -> list[dict[str, Any]]:
        t0 = time.perf_counter()
        engine = self.get_engine()
        matched, boxes = engine.recognize_image(img, min_confidence=min_confidence, title_crop_only=title_crop_only)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        with self.lock:
            self.scan_count += 1
            self.last_ocr_ms = elapsed_ms
            if not matched:
                self.empty_frames += 1
            hero = self.hero_name
            stage = self.stage
            comp = self.enemy_comp
            picked = list(self.picked_augments)

        recs = score_augments(
            self.dataset, matched, stage=stage, hero_name=hero, enemy_comp=comp, picked_augments=picked
        )
        rec_dicts = [asdict(r) for r in recs]
        source = boxes[0].source if boxes else "grid"
        with self.lock:
            self.recommendations = rec_dicts
            self.reroll_advice = self._recompute_reroll(rec_dicts)
            reroll_adv = self.reroll_advice
            overlay_on = self.overlay_enabled
            self.detector_source = source
            self.status_text = (
                f"{'自动弹窗' if auto_popup else '识别完成'}（{source} · {elapsed_ms:.0f}ms）· 匹配 {len(rec_dicts)} 张卡片"
            )
            self.state_version += 1
        if self.overlay_callback and overlay_on:
            box_dicts = [{"slot_index": b.slot_index, "x1": b.x1, "y1": b.y1, "x2": b.x2, "y2": b.y2} for b in boxes]
            self.overlay_callback(rec_dicts, box_dicts, img.size, origin, bound_to_game, reroll_adv)
        if auto_popup and rec_dicts and self.popup_callback and not overlay_on:
            self.popup_callback(True)
        return rec_dicts


STATE = HexServiceState()
_STOP_EVENT = threading.Event()


def _watcher_loop() -> None:
    while not _STOP_EVENT.is_set():
        time.sleep(1.0)
        if _STOP_EVENT.is_set():
            break
        live = fetch_live_game_state(hero_id_to_name=STATE.dataset.hero_id_to_name)
        with STATE.lock:
            changed = (
                STATE.in_game != live.in_game
                or STATE.lcu_connected != live.lcu_connected
                or STATE.gameflow_phase != live.gameflow_phase
                or STATE.bench_champions != live.bench_champions
                or (live.champion_name and live.champion_name in STATE.dataset.champions and STATE.hero_name != live.champion_name)
            )
            STATE.in_game = live.in_game
            STATE.lcu_connected = live.lcu_connected
            STATE.gameflow_phase = live.gameflow_phase
            if live.signal_source != "none":
                STATE.signal_source = live.signal_source
            if live.champion_name and live.champion_name in STATE.dataset.champions:
                STATE.hero_name = live.champion_name
            STATE.bench_champions = live.bench_champions
            STATE.ally_champions = live.ally_champions
            if live.in_game:
                STATE.stage = infer_stage_from_level(live.level)
                STATE.enemy_champions = live.enemy_champions
                STATE.enemy_comp = classify_enemy_comp(STATE.dataset, live.enemy_champions)
            if changed:
                STATE.state_version += 1
            auto_watch = STATE.auto_watch
            auto_collapse = STATE.auto_collapse
            overlay_on = STATE.overlay_enabled
            only_in_game = STATE.only_in_game_watch
            busy = STATE.busy

        # ChampSelect on-client win-rate pills (teammates + ARAM bench)
        if STATE.champ_select_overlay_callback:
            if live.gameflow_phase == "ChampSelect" and overlay_on:
                team_items = []
                for slot in live.my_team_slots:
                    hname = slot.get("hero_name")
                    wr = STATE.dataset.champions.get(hname, {}).get("win_rate") if hname else None
                    team_items.append({
                        "slot_index": slot.get("slot_index", 0),
                        "hero_name": hname,
                        "win_rate": float(wr) if wr is not None else None,
                        "rank": STATE.hero_wr_rank.get(hname) if hname else None,
                        "is_local": bool(slot.get("is_local", False)),
                    })
                bench_items = []
                for bname in live.bench_champions:
                    wr = STATE.dataset.champions.get(bname, {}).get("win_rate")
                    bench_items.append({
                        "hero_name": bname,
                        "win_rate": float(wr) if wr is not None else None,
                        "rank": STATE.hero_wr_rank.get(bname),
                    })
                STATE.champ_select_overlay_callback(team_items, bench_items)
            else:
                STATE.champ_select_overlay_callback([], [])

        # Auto-popup full-lobby scout (MMR, premades, recent stats) once per match on GameStart/InProgress
        if live.gameflow_phase in ("GameStart", "InProgress") or live.in_game:
            if not STATE._scout_shown_match and STATE.scout_popup_callback:
                STATE._scout_shown_match = True

                def _auto_scout() -> None:
                    res = scout_current_lobby(STATE.dataset.hero_id_to_name)
                    if res.get("ok") and (res.get("allies") or res.get("enemies")) and STATE.scout_popup_callback:
                        STATE.scout_popup_callback(res)

                threading.Thread(target=_auto_scout, daemon=True).start()
        elif live.gameflow_phase in ("None", "Lobby", "Matchmaking", "ChampSelect", "EndOfGame"):
            STATE._scout_shown_match = False

        # Auto-fetch post-game stats once when entering EndOfGame / PreEndOfGame
        if live.gameflow_phase in ("EndOfGame", "PreEndOfGame"):
            eog = fetch_postgame_stats(hero_id_to_name=STATE.dataset.hero_id_to_name)
            if eog and eog.get("game_id") != STATE._last_eog_game_id:
                STATE._last_eog_game_id = eog.get("game_id")
                eog_hero = eog.get("hero_name") or STATE.hero_name
                ev = evaluate_postgame_benchmark(
                    STATE.dataset,
                    eog_hero,
                    eog["minutes"],
                    eog["damage"],
                    eog["taken"],
                    eog["heal"],
                )
                if ev is not None:
                    with STATE.lock:
                        STATE.last_postgame_eval = asdict(ev)
                        STATE.status_text = f"已自动同步赛后表现分位 · {ev.hero_name}"

        if not auto_watch or busy:
            continue
        if only_in_game and not live.in_game and not is_lol_game_foreground():
            continue
        try:
            t0 = time.perf_counter()
            img, origin, bound_to_game = capture_game_or_fullscreen()
            engine = STATE.get_engine()
            matched, boxes = engine.recognize_image(img, min_confidence=68.0, title_crop_only=True)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            distinct_count = len({m["augment_name"] for m in matched})
            with STATE.lock:
                STATE.scan_count += 1
                STATE.last_ocr_ms = elapsed_ms
                if distinct_count < 2:
                    STATE.empty_frames += 1

            if distinct_count >= 2:
                STATE.miss_streak = 0
                sig = tuple(m["augment_name"] for m in matched)
                if sig == STATE.last_signature:
                    STATE.hit_streak += 1
                else:
                    STATE.last_signature = sig
                    STATE.hit_streak = 1

                if STATE.hit_streak == 2:
                    with STATE.lock:
                        hero = STATE.hero_name
                        stage = STATE.stage
                        comp = STATE.enemy_comp
                        picked = list(STATE.picked_augments)
                    recs = [
                        asdict(r)
                        for r in score_augments(
                            STATE.dataset, matched, stage=stage, hero_name=hero, enemy_comp=comp, picked_augments=picked
                        )
                    ]
                    source = boxes[0].source if boxes else "grid"
                    with STATE.lock:
                        STATE.recommendations = recs
                        STATE.reroll_advice = STATE._recompute_reroll(recs)
                        reroll_adv = STATE.reroll_advice
                        STATE.detector_source = source
                        STATE.status_text = f"自动识别弹窗（{source} · {elapsed_ms:.0f}ms）· 匹配 {len(recs)} 张卡片"
                        STATE.state_version += 1
                    if STATE.overlay_callback and overlay_on:
                        box_dicts = [{"slot_index": b.slot_index, "x1": b.x1, "y1": b.y1, "x2": b.x2, "y2": b.y2} for b in boxes]
                        STATE.overlay_callback(recs, box_dicts, img.size, origin, bound_to_game, reroll_adv)
                    if STATE.popup_callback and not overlay_on:
                        STATE.popup_callback(True)
            else:
                STATE.hit_streak = 0
                if STATE.last_signature is not None:
                    # If at least 1 card from the active offer is still visible, keep badges steady (no flicker).
                    active_names = set(STATE.last_signature)
                    still_visible = any(m["augment_name"] in active_names for m in matched)
                    if still_visible:
                        STATE.miss_streak = 0
                    else:
                        STATE.miss_streak += 1
                        if auto_collapse and STATE.miss_streak >= 3:
                            STATE.last_signature = None
                            if STATE.overlay_callback:
                                STATE.overlay_callback([], [], img.size, origin, bound_to_game, None)
                            if STATE.popup_callback:
                                STATE.popup_callback(False)
        except Exception:
            pass


async def index_page(_request: Request) -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


async def api_state(_request: Request) -> JSONResponse:
    return JSONResponse(STATE.snapshot())


async def api_settings(request: Request) -> JSONResponse:
    body = await request.json()
    with STATE.lock:
        if "hero_name" in body and body["hero_name"] in STATE.dataset.champions:
            STATE.hero_name = body["hero_name"]
        if "stage" in body and int(body["stage"]) in (1, 2, 3, 4):
            STATE.stage = int(body["stage"])
        if "enemy_comp" in body and body["enemy_comp"] in ("balanced", "physical", "magic"):
            STATE.enemy_comp = body["enemy_comp"]
        if "auto_watch" in body:
            STATE.auto_watch = bool(body["auto_watch"])
        if "auto_collapse" in body:
            STATE.auto_collapse = bool(body["auto_collapse"])
        if "overlay_enabled" in body:
            STATE.overlay_enabled = bool(body["overlay_enabled"])
            if not STATE.overlay_enabled:
                if STATE.overlay_callback:
                    STATE.overlay_callback([], [], (1, 1), (0, 0), False, None)
                if STATE.champ_select_overlay_callback:
                    STATE.champ_select_overlay_callback([], [])
        if "only_in_game_watch" in body:
            STATE.only_in_game_watch = bool(body["only_in_game_watch"])
        if "overlay_alpha" in body:
            try:
                STATE.overlay_alpha = round(max(0.4, min(1.0, float(body["overlay_alpha"]))), 2)
                if STATE.alpha_callback:
                    STATE.alpha_callback(STATE.overlay_alpha)
            except Exception:
                pass
        if any(k in body for k in ("auto_watch", "auto_collapse", "overlay_enabled", "only_in_game_watch", "overlay_alpha")):
            save_config({
                "auto_watch": STATE.auto_watch,
                "auto_collapse": STATE.auto_collapse,
                "overlay_enabled": STATE.overlay_enabled,
                "only_in_game_watch": STATE.only_in_game_watch,
                "overlay_alpha": STATE.overlay_alpha,
            })
        if STATE.recommendations:
            matched = [
                {
                    "slot_index": r["slot_index"],
                    "augment_name": r["augment_name"],
                    "confidence": r["match_confidence"],
                    "raw_text": r["raw_ocr_text"],
                }
                for r in STATE.recommendations
            ]
            recs = score_augments(
                STATE.dataset,
                matched,
                stage=STATE.stage,
                hero_name=STATE.hero_name,
                enemy_comp=STATE.enemy_comp,
                picked_augments=STATE.picked_augments,
            )
            STATE.recommendations = [asdict(r) for r in recs]
            STATE.reroll_advice = STATE._recompute_reroll(STATE.recommendations)
        STATE.state_version += 1
    return JSONResponse(STATE.snapshot())


async def api_pick_augment(request: Request) -> JSONResponse:
    body = await request.json()
    action = body.get("action", "toggle")
    name = str(body.get("augment_name", ""))
    with STATE.lock:
        if action == "clear":
            STATE.picked_augments = []
        elif name and name in STATE.dataset.augments:
            if name in STATE.picked_augments:
                STATE.picked_augments.remove(name)
            elif len(STATE.picked_augments) < 4:
                STATE.picked_augments.append(name)
                if STATE.stage < min(4, len(STATE.picked_augments) + 1):
                    STATE.stage = min(4, len(STATE.picked_augments) + 1)
        if STATE.recommendations:
            matched = [
                {
                    "slot_index": r["slot_index"],
                    "augment_name": r["augment_name"],
                    "confidence": r["match_confidence"],
                    "raw_text": r["raw_ocr_text"],
                }
                for r in STATE.recommendations
            ]
            recs = score_augments(
                STATE.dataset,
                matched,
                stage=STATE.stage,
                hero_name=STATE.hero_name,
                enemy_comp=STATE.enemy_comp,
                picked_augments=STATE.picked_augments,
            )
            STATE.recommendations = [asdict(r) for r in recs]
        STATE.reroll_advice = STATE._recompute_reroll(STATE.recommendations)
        STATE.state_version += 1
    return JSONResponse(STATE.snapshot())


async def api_sync_items(_request: Request) -> JSONResponse:
    with STATE.lock:
        hero = STATE.hero_name
        hero_id = STATE.dataset.hero_name_to_id.get(hero)
        guide = get_hero_guide(STATE.dataset, hero)
    ok, msg = await anyio.to_thread.run_sync(
        sync_item_set_to_lcu, hero, hero_id, guide.starter_items, guide.core_items
    )
    with STATE.lock:
        STATE.status_text = msg
    return JSONResponse({"ok": ok, "message": msg, "state": STATE.snapshot()})


async def api_scan(request: Request) -> JSONResponse:
    body = await request.json()
    mode = body.get("mode", "capture")
    with STATE.lock:
        STATE.busy = True
    try:
        def _do_scan() -> None:
            if mode == "mock":
                mock_path = Path(__file__).resolve().parent / "test_cards.png"
                create_mock_screenshot(mock_path)
                img = Image.open(mock_path).convert("RGB")
                STATE.run_ocr_on_image(img, min_confidence=45.0, title_crop_only=False, auto_popup=True)
            else:
                img, origin, bound_to_game = capture_game_or_fullscreen()
                STATE.run_ocr_on_image(
                    img,
                    min_confidence=45.0,
                    title_crop_only=False,
                    auto_popup=False,
                    origin=origin,
                    bound_to_game=bound_to_game,
                )

        await anyio.to_thread.run_sync(_do_scan)
    finally:
        with STATE.lock:
            STATE.busy = False
    return JSONResponse(STATE.snapshot())


async def api_benchmark(request: Request) -> JSONResponse:
    body = await request.json()
    hero = str(body.get("hero_name") or STATE.hero_name)
    ev = evaluate_postgame_benchmark(
        STATE.dataset,
        hero,
        float(body.get("minutes", 18)),
        float(body.get("damage", 42000)),
        float(body.get("taken", 25000)),
        float(body.get("heal", 4500)),
    )
    if ev is None:
        return JSONResponse({"error": "未找到该英雄的基准数据或时长无效"}, status_code=400)
    return JSONResponse(asdict(ev))


async def api_sync_runes(_request: Request) -> JSONResponse:
    with STATE.lock:
        hero = STATE.hero_name
        prof = STATE.dataset.hero_damage_profile.get(hero)
    ok, msg = await anyio.to_thread.run_sync(sync_runes_to_lcu, hero, prof)
    with STATE.lock:
        STATE.status_text = msg
        STATE.state_version += 1
    return JSONResponse({"ok": ok, "message": msg, "state": STATE.snapshot()})


async def api_events(_request: Request) -> StreamingResponse:
    """Server-Sent Events stream pushing incremental state snapshots on version change."""
    async def _gen():
        last_ver = -1
        while not _STOP_EVENT.is_set():
            ver = STATE.state_version
            if ver != last_ver:
                last_ver = ver
                snap = STATE.snapshot(include_champions=(ver <= 1))
                yield f"data: {json.dumps(snap, ensure_ascii=False)}\n\n"
            await asyncio.sleep(0.2)

    return StreamingResponse(_gen(), media_type="text/event-stream")


_ICON_CACHE_DIR = (Path(os.environ.get("LOCALAPPDATA", "")) if os.environ.get("LOCALAPPDATA") else Path.home()) / "Hex" / "cache" / "icons"
_DDRAGON_VERSION: str | None = None


def _get_ddragon_version() -> str:
    global _DDRAGON_VERSION
    if _DDRAGON_VERSION:
        return _DDRAGON_VERSION
    try:
        with urllib.request.urlopen("https://ddragon.leagueoflegends.com/api/versions.json", timeout=2.0) as resp:
            vers = json.loads(resp.read().decode("utf-8"))
            if isinstance(vers, list) and vers:
                _DDRAGON_VERSION = str(vers[0])
                return _DDRAGON_VERSION
    except Exception:
        pass
    _DDRAGON_VERSION = "15.2.1"
    return _DDRAGON_VERSION


def _fetch_or_cache_icon(kind: str, icon_id: str) -> Path | None:
    if kind not in ("item", "champion", "champ", "splash") or not icon_id or "/" in icon_id or "\\" in icon_id:
        return None
    _ICON_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    ext = "jpg" if kind == "splash" else "png"
    cached = _ICON_CACHE_DIR / f"{kind}_{icon_id}.{ext}"
    if cached.exists() and cached.stat().st_size > 0:
        return cached
    if kind == "splash":
        if not icon_id.isdigit():
            return None
        url = (
            f"https://raw.communitydragon.org/latest/plugins/rcp-be-lol-game-data/"
            f"global/default/v1/champion-splashes/{icon_id}/{icon_id}000.jpg"
        )
    elif kind == "champ":
        if not icon_id.isdigit():
            return None
        url = (
            f"https://raw.communitydragon.org/latest/plugins/rcp-be-lol-game-data/"
            f"global/default/v1/champion-icons/{icon_id}.png"
        )
    else:
        ver = _get_ddragon_version()
        url = f"https://ddragon.leagueoflegends.com/cdn/{ver}/img/{kind}/{icon_id}.png"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "HexBox-Demo/1.0"})
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            data = resp.read()
        if data:
            cached.write_bytes(data)
            return cached
    except Exception:
        return None
    return None


async def api_icon(request: Request) -> Response:
    kind = request.path_params.get("kind", "")
    icon_id = request.path_params.get("icon_id", "")
    path = await anyio.to_thread.run_sync(_fetch_or_cache_icon, kind, icon_id)
    if path and path.exists():
        media = "image/jpeg" if path.suffix.lower() == ".jpg" else "image/png"
        return FileResponse(path, media_type=media)
    return Response(status_code=404)


async def api_scout(_request: Request) -> JSONResponse:
    result = await anyio.to_thread.run_sync(scout_current_lobby, STATE.dataset.hero_id_to_name)
    return JSONResponse(result)


async def api_my_history(_request: Request) -> JSONResponse:
    result = await anyio.to_thread.run_sync(fetch_my_match_history, STATE.dataset.hero_id_to_name, 30)
    return JSONResponse(result)


def _build_catalog_payload() -> dict[str, Any]:
    with STATE.lock:
        ds = STATE.dataset
        heroes = []
        for name, info in ds.champions.items():
            wr = info.get("win_rate")
            pr = info.get("pick_rate")
            heroes.append({
                "hero_name": name,
                "hero_id": ds.hero_name_to_id.get(name),
                "win_rate": round(float(wr) * 100.0, 2) if wr is not None else None,
                "pick_rate": round(float(pr) * 100.0, 2) if pr is not None else None,
            })
        heroes.sort(key=lambda x: x["win_rate"] if x["win_rate"] is not None else -1.0, reverse=True)
        for idx, h in enumerate(heroes):
            h["rank"] = idx + 1

        augments = []
        for name, info in ds.augments.items():
            tier = int(info.get("tier", 3))
            rarity = str(info.get("rarity", "黄金"))
            s1 = round(ds.stage_shifts.get((name, 1), 0.0) * 100.0, 2)
            s2 = round(ds.stage_shifts.get((name, 2), 0.0) * 100.0, 2)
            s3 = round(ds.stage_shifts.get((name, 3), 0.0) * 100.0, 2)
            s4 = round(ds.stage_shifts.get((name, 4), 0.0) * 100.0, 2)
            augments.append({
                "augment_name": name,
                "tier": tier,
                "rarity": rarity,
                "s1": s1,
                "s2": s2,
                "s3": s3,
                "s4": s4,
                "insight_url": ds.augment_insight_urls.get(name),
            })
        augments.sort(key=lambda x: (x["tier"], -x["s1"]))
        return {
            "patch": ds.patch,
            "hero_count": len(heroes),
            "augment_count": len(augments),
            "heroes": heroes,
            "augments": augments,
        }


async def api_catalog(_request: Request) -> JSONResponse:
    return JSONResponse(_build_catalog_payload())


async def api_reload_data(_request: Request) -> JSONResponse:
    def _reload() -> tuple[str, dict[str, Any]]:
        new_ds = load_dataset()
        with STATE.lock:
            cur_hero = STATE.hero_name
        online_report = sync_online_hero_augment_data(new_ds, hero_name=cur_hero)
        ranked = sorted(
            ((n, float(i["win_rate"])) for n, i in new_ds.champions.items() if i.get("win_rate") is not None),
            key=lambda x: x[1],
            reverse=True,
        )
        with STATE.lock:
            STATE.dataset = new_ds
            STATE.hero_wr_rank = {n: idx + 1 for idx, (n, _) in enumerate(ranked)}
            STATE.ocr_engine = None
            STATE.status_text = (
                f"已刷新数据 v{new_ds.patch}（英雄专属卡 {online_report['total_hero_augment_stats']} 条 / 协同 {online_report['total_synergies']} 组）"
            )
            STATE.state_version += 1
            return new_ds.patch, online_report

    patch, online_report = await anyio.to_thread.run_sync(_reload)
    payload = _build_catalog_payload()
    payload["reloaded"] = True
    payload["online_sync"] = online_report
    payload["message"] = f"已刷新至版本 v{patch}"
    return JSONResponse(payload)


async def api_diagnostics(_request: Request) -> JSONResponse:
    snap = STATE.snapshot()
    return JSONResponse({
        "patch": snap["patch"],
        "lcu_connected": snap["lcu_connected"],
        "gameflow_phase": snap["gameflow_phase"],
        "signal_source": snap["signal_source"],
        "detector_source": snap["detector_source"],
        "bench_champions": snap["bench_champions"],
        "ally_champions": snap["ally_champions"],
        "lcu_debug": get_lcu_debug_info(),
        "telemetry": snap["telemetry"],
        "hotkeys": {"toggle_overlay": "F8", "manual_scan": "F9"},
    })


app = Starlette(
    routes=[
        Route("/", index_page),
        Route("/api/state", api_state),
        Route("/api/events", api_events),
        Route("/api/settings", api_settings, methods=["POST"]),
        Route("/api/pick_augment", api_pick_augment, methods=["POST"]),
        Route("/api/sync_items", api_sync_items, methods=["POST"]),
        Route("/api/sync_runes", api_sync_runes, methods=["POST"]),
        Route("/api/scan", api_scan, methods=["POST"]),
        Route("/api/benchmark", api_benchmark, methods=["POST"]),
        Route("/api/scout", api_scout),
        Route("/api/my_history", api_my_history),
        Route("/api/catalog", api_catalog),
        Route("/api/reload_data", api_reload_data, methods=["POST"]),
        Route("/api/icon/{kind}/{icon_id}", api_icon),
        Route("/api/diagnostics", api_diagnostics),
    ]
)


def start_background_server(host: str = "127.0.0.1", port: int = 18923) -> None:
    threading.Thread(target=_watcher_loop, daemon=True).start()
    config = uvicorn.Config(app, host=host, port=port, log_level="warning")
    server = uvicorn.Server(config)
    threading.Thread(target=server.run, daemon=True).start()


def stop_background_watcher() -> None:
    _STOP_EVENT.set()


if __name__ == "__main__":
    threading.Thread(target=_watcher_loop, daemon=True).start()
    uvicorn.run(app, host="127.0.0.1", port=18923, log_level="info")

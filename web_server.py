"""Local Starlette API server & background auto-watcher for HexBox Web UI."""

from __future__ import annotations

import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable

import uvicorn
from PIL import Image
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Route

from data_loader import load_dataset
from generate_test_shot import create_mock_screenshot
from lcu_client import fetch_live_game_state, infer_stage_from_level
from ocr_engine import AugmentOcrEngine, capture_fullscreen
from recommender import (
    classify_enemy_comp,
    evaluate_postgame_benchmark,
    get_hero_guide,
    score_augments,
)


WEB_DIR = Path(__file__).resolve().parent / "web"


class HexServiceState:
    """Thread-safe shared state between background watcher and Web UI."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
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
        self.in_game = False
        self.auto_watch = True
        self.auto_collapse = True
        self.recommendations: list[dict[str, Any]] = []
        self.detector_source = "-"
        self.status_text = f"自动监听中 · 数据包 v{self.dataset.patch}"
        self.last_signature: tuple[str, ...] | None = None
        self.miss_streak = 0
        self.busy = False
        self.popup_callback: Callable[[bool], None] | None = None

    def get_engine(self) -> AugmentOcrEngine:
        if self.ocr_engine is None:
            self.ocr_engine = AugmentOcrEngine(self.dataset)
        return self.ocr_engine

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            guide = get_hero_guide(self.dataset, self.hero_name)
            return {
                "patch": self.dataset.patch,
                "hero_name": self.hero_name,
                "champions": self.dataset.champion_names,
                "stage": self.stage,
                "enemy_comp": self.enemy_comp,
                "enemy_champions": self.enemy_champions,
                "in_game": self.in_game,
                "auto_watch": self.auto_watch,
                "auto_collapse": self.auto_collapse,
                "recommendations": self.recommendations,
                "detector_source": self.detector_source,
                "status_text": self.status_text,
                "hero_guide": asdict(guide),
            }

    def run_ocr_on_image(self, img: Image.Image, min_confidence: float = 45.0, title_crop_only: bool = False, auto_popup: bool = False) -> list[dict[str, Any]]:
        engine = self.get_engine()
        matched, boxes = engine.recognize_image(img, min_confidence=min_confidence, title_crop_only=title_crop_only)
        with self.lock:
            hero = self.hero_name
            stage = self.stage
            comp = self.enemy_comp
        recs = score_augments(self.dataset, matched, stage=stage, hero_name=hero, enemy_comp=comp)
        rec_dicts = [asdict(r) for r in recs]
        source = boxes[0].source if boxes else "grid"
        with self.lock:
            self.recommendations = rec_dicts
            self.detector_source = source
            self.status_text = f"{'自动弹窗' if auto_popup else '识别完成'}（{source}）· 匹配 {len(rec_dicts)} 张卡片"
        if auto_popup and rec_dicts and self.popup_callback:
            self.popup_callback(True)
        return rec_dicts


STATE = HexServiceState()
_STOP_EVENT = threading.Event()


def _watcher_loop() -> None:
    while not _STOP_EVENT.is_set():
        time.sleep(1.0)
        if _STOP_EVENT.is_set():
            break
        live = fetch_live_game_state()
        with STATE.lock:
            STATE.in_game = live.in_game
            if live.in_game and live.champion_name:
                if live.champion_name in STATE.dataset.champions:
                    STATE.hero_name = live.champion_name
                STATE.stage = infer_stage_from_level(live.level)
                STATE.enemy_champions = live.enemy_champions
                STATE.enemy_comp = classify_enemy_comp(STATE.dataset, live.enemy_champions)
            auto_watch = STATE.auto_watch
            auto_collapse = STATE.auto_collapse
            busy = STATE.busy

        if not auto_watch or busy:
            continue
        try:
            img = capture_fullscreen()
            engine = STATE.get_engine()
            matched, boxes = engine.recognize_image(img, min_confidence=65.0, title_crop_only=True)
            if len(matched) >= 2:
                STATE.miss_streak = 0
                sig = tuple(m["augment_name"] for m in matched)
                if sig != STATE.last_signature:
                    STATE.last_signature = sig
                    with STATE.lock:
                        hero = STATE.hero_name
                        stage = STATE.stage
                        comp = STATE.enemy_comp
                    recs = [asdict(r) for r in score_augments(STATE.dataset, matched, stage=stage, hero_name=hero, enemy_comp=comp)]
                    source = boxes[0].source if boxes else "grid"
                    with STATE.lock:
                        STATE.recommendations = recs
                        STATE.detector_source = source
                        STATE.status_text = f"自动识别弹窗（{source}）· 匹配 {len(recs)} 张卡片"
                    if STATE.popup_callback:
                        STATE.popup_callback(True)
            else:
                if STATE.last_signature is not None:
                    STATE.miss_streak += 1
                    if auto_collapse and STATE.miss_streak >= 3:
                        STATE.last_signature = None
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
        # Re-score existing recommendations if stage/hero/comp changed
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
            recs = score_augments(STATE.dataset, matched, stage=STATE.stage, hero_name=STATE.hero_name, enemy_comp=STATE.enemy_comp)
            STATE.recommendations = [asdict(r) for r in recs]
    return JSONResponse(STATE.snapshot())


async def api_scan(request: Request) -> JSONResponse:
    body = await request.json()
    mode = body.get("mode", "capture")
    with STATE.lock:
        STATE.busy = True
    try:
        import anyio

        def _do_scan() -> None:
            if mode == "mock":
                mock_path = Path(__file__).resolve().parent / "test_cards.png"
                create_mock_screenshot(mock_path)
                img = Image.open(mock_path).convert("RGB")
                STATE.run_ocr_on_image(img, min_confidence=45.0, title_crop_only=False, auto_popup=True)
            else:
                img = capture_fullscreen()
                STATE.run_ocr_on_image(img, min_confidence=45.0, title_crop_only=False, auto_popup=False)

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


app = Starlette(
    routes=[
        Route("/", index_page),
        Route("/api/state", api_state),
        Route("/api/settings", api_settings, methods=["POST"]),
        Route("/api/scan", api_scan, methods=["POST"]),
        Route("/api/benchmark", api_benchmark, methods=["POST"]),
    ]
)


def start_background_server(host: str = "127.0.0.1", port: int = 18923) -> None:
    """Start background watcher thread and Uvicorn server thread."""
    threading.Thread(target=_watcher_loop, daemon=True).start()
    config = uvicorn.Config(app, host=host, port=port, log_level="warning")
    server = uvicorn.Server(config)
    threading.Thread(target=server.run, daemon=True).start()


def stop_background_watcher() -> None:
    _STOP_EVENT.set()


if __name__ == "__main__":
    threading.Thread(target=_watcher_loop, daemon=True).start()
    uvicorn.run(app, host="127.0.0.1", port=18923, log_level="info")

"""Persistent user configuration stored in %LOCALAPPDATA%/Hex/config.json."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


DEFAULT_CONFIG: dict[str, Any] = {
    "auto_watch": True,
    "auto_collapse": True,
    "overlay_enabled": True,
    "only_in_game_watch": True,
}


def _config_path() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA", "")) if os.environ.get("LOCALAPPDATA") else Path.home()
    return base / "Hex" / "config.json"


def load_config() -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    try:
        path = _config_path()
        if path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k in DEFAULT_CONFIG:
                    if k in raw:
                        cfg[k] = bool(raw[k])
    except Exception:
        pass
    return cfg


def save_config(cfg: dict[str, Any]) -> None:
    try:
        path = _config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {k: bool(cfg.get(k, v)) for k, v in DEFAULT_CONFIG.items()}
        path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass

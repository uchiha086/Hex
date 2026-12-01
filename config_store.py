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
    "overlay_alpha": 0.90,
}


def _config_path() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA", "")) if os.environ.get("LOCALAPPDATA") else Path.home()
    return base / "Hex" / "config.json"


def _coerce_value(key: str, val: Any) -> Any:
    if key == "overlay_alpha":
        try:
            return round(max(0.4, min(1.0, float(val))), 2)
        except Exception:
            return 0.90
    return bool(val)


def load_config() -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    try:
        path = _config_path()
        if path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k in DEFAULT_CONFIG:
                    if k in raw:
                        cfg[k] = _coerce_value(k, raw[k])
    except Exception:
        pass
    return cfg


def save_config(cfg: dict[str, Any]) -> None:
    try:
        path = _config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {k: _coerce_value(k, cfg.get(k, v)) for k, v in DEFAULT_CONFIG.items()}
        path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass

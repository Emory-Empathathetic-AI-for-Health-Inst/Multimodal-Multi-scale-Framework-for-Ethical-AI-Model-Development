"""Shared JSON configuration helpers; paths resolve relative to the config file."""
from __future__ import annotations

import json
from pathlib import Path


def load_config(path):
    path = Path(path).expanduser().resolve()
    cfg = json.loads(path.read_text(encoding="utf-8"))
    cfg["_config_path"] = str(path)
    cfg["_config_dir"] = str(path.parent)
    return cfg


def config_path(cfg, value):
    if value is None:
        return None
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = Path(cfg["_config_dir"]) / path
    return path.resolve()

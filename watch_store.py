#!/usr/bin/env python3
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

log = logging.getLogger("price-agent")

BASE_DIR = Path("/opt/price-agent")
CONFIG_PATH = BASE_DIR / "config.json"
CUSTOM_WATCHES_PATH = BASE_DIR / "custom_watches.json"


class WatchStoreError(Exception):
    pass


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        return {}
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def load_custom_watches(*, strict: bool = False) -> list[dict]:
    if not CUSTOM_WATCHES_PATH.exists():
        return []
    try:
        raw_text = CUSTOM_WATCHES_PATH.read_text(encoding="utf-8")
    except Exception as exc:
        msg = f"custom_watches.json konnte nicht gelesen werden: {exc}"
        log.error(msg)
        if strict:
            raise WatchStoreError(msg) from exc
        return []

    try:
        raw = json.loads(raw_text)
    except Exception as exc:
        msg = f"custom_watches.json ist beschädigt/kein gültiges JSON: {exc}"
        log.error(msg)
        if strict:
            raise WatchStoreError(msg) from exc
        return []

    if isinstance(raw, dict):
        items = raw.get("watches")
    elif isinstance(raw, list):
        items = raw
    else:
        msg = f"custom_watches.json hat ungültiges Format ({type(raw).__name__})"
        log.error(msg)
        if strict:
            raise WatchStoreError(msg)
        return []

    if not isinstance(items, list):
        msg = "custom_watches.json: 'watches' ist keine Liste"
        log.error(msg)
        if strict:
            raise WatchStoreError(msg)
        return []

    cleaned: list[dict] = []
    for i, w in enumerate(items):
        if isinstance(w, dict):
            cleaned.append(w)
        else:
            log.warning("custom_watches.json: Eintrag %d ignoriert (kein Objekt).", i)
    return cleaned


def save_custom_watches_atomic(watches: list[dict]) -> None:
    CUSTOM_WATCHES_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CUSTOM_WATCHES_PATH.with_suffix(".json.tmp")
    payload = {"watches": watches}
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, CUSTOM_WATCHES_PATH)


def merge_watches(config_watches: list[dict], custom_watches: list[dict]) -> list[dict]:
    merged: list[dict] = [w for w in config_watches if isinstance(w, dict)]
    by_id = {w.get("id"): i for i, w in enumerate(merged) if w.get("id")}
    for cw in custom_watches:
        if not isinstance(cw, dict):
            continue
        cid = cw.get("id")
        if cid and cid in by_id:
            merged[by_id[cid]] = cw
        else:
            merged.append(cw)
            if cid:
                by_id[cid] = len(merged) - 1
    return merged


def load_merged_config(*, strict_custom: bool = False) -> tuple[dict, list[dict], list[dict]]:
    """Returns (merged_raw_config, config_watches, custom_watches)."""
    cfg = load_config()
    config_watches = [w for w in (cfg.get("watches") or []) if isinstance(w, dict)]
    custom_watches = load_custom_watches(strict=strict_custom)
    merged = dict(cfg)
    merged["watches"] = merge_watches(config_watches, custom_watches)
    return merged, config_watches, custom_watches


def get_custom_watch_ids() -> set[str]:
    return {str(w.get("id")) for w in load_custom_watches() if w.get("id")}

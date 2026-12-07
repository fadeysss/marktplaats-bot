"""Loads config.yaml, watchlist.yaml, seed_prices.yaml and .env."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent


def _load_yaml(name: str, default):
    path = ROOT / name
    if not path.exists():
        return default
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f)
    return default if data is None else data


@dataclass
class Item:
    name: str
    type: str
    query: str
    match: list[str] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)
    category: list[str] = field(default_factory=list)
    require: str | None = None      # regex the title must match (e.g. capacity "32gb|2x16")
    max_value: float | None = None
    min_price: float = 0
    max_price: float = 1e9
    radius_km: float | None = None
    min_profit: float | None = None
    enabled: bool = True
    specs: dict = field(default_factory=dict)
    priority: str | None = None     # high = poll every round, low = poll every `cold_every` rounds,
                                    # unset = decided automatically from alerts and sell speed
    export: bool | None = None      # also price it on eBay (bot/ebay.py); unset = by type (export.types)
    export_query: str | None = None # search words for eBay if `query` doesn't work there

    @classmethod
    def from_dict(cls, d: dict) -> "Item":
        known = {k: d[k] for k in cls.__dataclass_fields__ if k in d}
        item = cls(**known)
        item.match = [m.lower() for m in (item.match or [])]
        item.exclude = [m.lower() for m in (item.exclude or [])]
        item.category = [m.lower() for m in (item.category or [])]
        return item


def load_config() -> dict:
    load_dotenv(ROOT / ".env")
    cfg = _load_yaml("config.yaml", {})
    cfg["telegram_token"] = os.getenv("TELEGRAM_TOKEN", "").strip()
    cfg["telegram_chat_id"] = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    # personal values live in .env (never committed), so config.yaml can be shared as-is
    if os.getenv("POSTCODE", "").strip():
        cfg.setdefault("location", {})["postcode"] = os.getenv("POSTCODE").strip()
    if os.getenv("YOUR_NAME", "").strip():
        cfg.setdefault("offer", {})["your_name"] = os.getenv("YOUR_NAME").strip()
    return cfg


def load_watchlist() -> list[Item]:
    raw = _load_yaml("watchlist.yaml", [])
    items, seen = [], set()
    for d in raw:
        it = Item.from_dict(d)
        if it.name in seen:
            raise ValueError(f"Duplicate item name in watchlist.yaml: {it.name}")
        seen.add(it.name)
        items.append(it)
    return items


def load_seed_prices() -> dict[str, float]:
    return {str(k): float(v) for k, v in _load_yaml("seed_prices.yaml", {}).items()}


def path(rel: str) -> Path:
    p = ROOT / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    return p

"""eBay as a second market: what the same item sells for abroad (default eBay.de).

Many items cost less on Marktplaats than on eBay.de, where there are ~10x more buyers. This module
fetches comparable eBay listings through the official Browse API, turns them into an "export
value" per watchlist item, and lets the bot alert when buying here and selling there pays more
than reselling on Marktplaats.

Keys: create a free app at https://developer.ebay.com (Production keyset) and put
EBAY_CLIENT_ID and EBAY_CLIENT_SECRET in .env. Without them this module stays off.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import time
from dataclasses import dataclass

import httpx

from .extract import norm
from .pricing import trimmed_median

log = logging.getLogger(__name__)

TOKEN_URL = "https://api.ebay.com/identity/v1/oauth2/token"
SEARCH_URL = "https://api.ebay.com/buy/browse/v1/item_summary/search"
SCOPE = "https://api.ebay.com/oauth/api_scope"

# German (and English) title words that mean "not a working, complete item"
JUNK = [
    "defekt", "kaputt", "bastler", "ersatzteil", "für teile", "fur teile", "for parts", "spares",
    "leerkarton", "nur karton", "nur ovp", "nur verpackung", "ovp leer", "leere ovp", "empty box",
    "box only", "suche", "gesucht", "tausch", "gesperrt", "sperre", "icloud", "hülle", "hulle",
    "tasche", "schutzfolie", "displayschutz", "skin", "aufkleber", "sticker", "attrappe", "dummy",
    "replik", "fälschung", "broken", "faulty", "locked",
]


@dataclass
class Comparable:
    title: str
    price: float          # item price
    shipping: float       # what the buyer pays for shipping
    url: str = ""
    condition: str = ""

    @property
    def total(self) -> float:
        return self.price + self.shipping


class EbayClient:
    def __init__(self, cfg: dict, http: httpx.Client | None = None):
        e = cfg.get("export") or {}
        self.marketplace = e.get("marketplace", "EBAY_DE")
        self.country = e.get("item_country", "DE")
        self.client_id = os.getenv("EBAY_CLIENT_ID", "").strip()
        self.client_secret = os.getenv("EBAY_CLIENT_SECRET", "").strip()
        self.http = http or httpx.Client(timeout=20)
        self._token, self._token_until = "", 0.0

    @property
    def configured(self) -> bool:
        return bool(self.client_id and self.client_secret)

    def token(self) -> str:
        """Application token (client-credentials grant), cached until shortly before it expires."""
        if self._token and time.time() < self._token_until:
            return self._token
        basic = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()
        r = self.http.post(TOKEN_URL, headers={"Authorization": f"Basic {basic}",
                                               "Content-Type": "application/x-www-form-urlencoded"},
                           data={"grant_type": "client_credentials", "scope": SCOPE})
        r.raise_for_status()
        d = r.json()
        self._token = d["access_token"]
        self._token_until = time.time() + int(d.get("expires_in", 7200)) - 300
        return self._token

    def search(self, query: str, min_price: float = 0, max_price: float = 0, limit: int = 200) -> list[Comparable]:
        """Used, fixed-price listings located in the target country."""
        flt = ["conditions:{USED}", "buyingOptions:{FIXED_PRICE}", f"itemLocationCountry:{self.country}"]
        if min_price or max_price:
            hi = f"{max_price:.0f}" if max_price else ""
            flt += [f"price:[{min_price:.0f}..{hi}]", "priceCurrency:EUR"]
        r = self.http.get(SEARCH_URL, params={"q": query, "limit": min(limit, 200), "filter": ",".join(flt)},
                          headers={"Authorization": f"Bearer {self.token()}",
                                   "X-EBAY-C-MARKETPLACE-ID": self.marketplace})
        r.raise_for_status()
        return [c for c in (parse_summary(s) for s in r.json().get("itemSummaries") or []) if c]


def parse_summary(s: dict) -> Comparable | None:
    try:
        price = s["price"]
        if price.get("currency", "EUR") != "EUR":
            return None
        ship = 0.0
        opts = s.get("shippingOptions") or []
        if opts and opts[0].get("shippingCost"):
            ship = float(opts[0]["shippingCost"].get("value") or 0)
        return Comparable(s.get("title", ""), float(price["value"]), ship,
                          s.get("itemWebUrl", ""), s.get("condition", ""))
    except (KeyError, TypeError, ValueError):
        return None


def title_ok(title: str, item) -> bool:
    """Same title rules as for Marktplaats listings, plus German junk words."""
    t = norm(title)
    if item.match and not any(m in t for m in item.match):
        return False
    if item.require and not re.search(item.require, t):
        return False
    if any(w in t for w in item.exclude):
        return False
    return not any(w in t for w in JUNK)


def enabled_for(item, cfg) -> bool:
    e = cfg.get("export") or {}
    if not e.get("enabled", False):
        return False
    if getattr(item, "export", None) is not None:
        return bool(item.export)
    return item.type in (e.get("types") or [])


def summarize(comps: list[Comparable], item, cfg) -> dict | None:
    """Trimmed median of matching comparables (item price + buyer's shipping)."""
    keep = [c for c in comps if title_ok(c.title, item) and c.price >= item.min_price]
    if len(keep) < int((cfg.get("export") or {}).get("min_listings", 8)):
        return None
    totals = sorted(c.total for c in keep)
    med = trimmed_median(totals, cfg["pricing"].get("trim_fraction", 0.1))
    return {"median": round(med, 2), "n": len(keep), "low": totals[len(totals) // 4],
            "high": totals[(3 * len(totals)) // 4],
            "sample": json.dumps([[c.title[:80], c.total, c.url] for c in keep[:5]])}


def net_sale(total: float, cfg) -> dict:
    """What lands in your pocket when an item with this eBay asking total sells.

    sold = asking total x asking_to_sold; minus final-value fee, the fixed fee per order and
    your real shipping cost (you charge the buyer shipping, it's part of the total)."""
    e = cfg.get("export") or {}
    sold = total * float(e.get("asking_to_sold", 0.85))
    fee = sold * float(e.get("fee_pct", 0.13)) + float(e.get("fee_fixed", 0.35))
    ship = float(e.get("shipping_cost", 15))
    return {"sold": round(sold, 2), "fee": round(fee, 2), "shipping": ship,
            "net": round(sold - fee - ship, 2)}

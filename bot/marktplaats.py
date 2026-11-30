"""Marktplaats search client.

Uses the JSON endpoint the website itself calls (find it in DevTools -> Network
while searching). Field names are read defensively because they're not documented;
run `python -m bot probe "sym fiddle"` to dump a raw response and check them.
"""
from __future__ import annotations

import html
import logging
import random
import re
import time
from dataclasses import dataclass, field

import httpx

log = logging.getLogger(__name__)

BASE = "https://www.marktplaats.nl"
SEARCH_URL = BASE + "/lrp/api/search"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "nl-NL,nl;q=0.9,en;q=0.8",
}


@dataclass
class Listing:
    id: str
    title: str
    description: str
    price_cents: int | None
    price_type: str
    url: str
    city: str = ""
    distance_m: int | None = None
    posted_at: str = ""
    images: list[str] = field(default_factory=list)
    attributes: dict[str, str] = field(default_factory=dict)
    seller: str = ""
    category_id: str = ""
    seller_info: dict = field(default_factory=dict, repr=False)
    raw: dict = field(default_factory=dict, repr=False)

    @property
    def price(self) -> float | None:
        return None if self.price_cents is None else self.price_cents / 100

    @property
    def category_path(self) -> str:
        """Category part of the listing URL, e.g. 'fietsen-en-brommers/scooters-sym'."""
        parts = self.url.split("/v/", 1)
        if len(parts) < 2:
            return ""
        segs = parts[1].split("/")
        return "/".join(segs[:-1]).lower()

    @property
    def text(self) -> str:
        return f"{self.title}\n{self.description}"


def _abs_url(u: str) -> str:
    if not u:
        return ""
    if u.startswith("//"):
        return "https:" + u
    if u.startswith("/"):
        return BASE + u
    return u


def _images(d: dict) -> list[str]:
    out = []
    for p in d.get("pictures") or []:
        if isinstance(p, dict):
            for key in ("extraExtraLargeUrl", "largeUrl", "mediumUrl", "url"):
                if p.get(key):
                    out.append(_abs_url(p[key]))
                    break
    if not out:
        for u in d.get("imageUrls") or []:
            out.append(_abs_url(u))
    return out


def _attributes(d: dict) -> dict[str, str]:
    out: dict[str, str] = {}
    for key in ("attributes", "extendedAttributes"):
        for a in d.get(key) or []:
            if isinstance(a, dict) and a.get("key") is not None:
                v = a.get("value")
                if isinstance(v, list):
                    v = ", ".join(map(str, v))
                out[str(a["key"])] = "" if v is None else str(v)
    return out


def parse_listing(d: dict) -> Listing | None:
    lid = d.get("itemId") or d.get("id")
    if not lid:
        return None
    price_info = d.get("priceInfo") or {}
    cents = price_info.get("priceCents")
    if cents is None and price_info.get("price") is not None:
        try:
            cents = int(float(price_info["price"]) * 100)
        except (TypeError, ValueError):
            cents = None
    loc = d.get("location") or {}
    seller = d.get("sellerInformation") or {}
    return Listing(
        id=str(lid),
        title=(d.get("title") or "").strip(),
        description=html.unescape(
            d.get("description") or d.get("categorySpecificDescription") or ""
        ).strip(),
        price_cents=int(cents) if cents is not None else None,
        price_type=str(price_info.get("priceType") or "UNKNOWN"),
        url=_abs_url(d.get("vipUrl") or ""),
        city=loc.get("cityName") or "",
        distance_m=loc.get("distanceMeters"),
        posted_at=str(d.get("date") or ""),
        images=_images(d),
        attributes=_attributes(d),
        seller=seller.get("sellerName") or "",
        category_id=str(d.get("categoryId") or ""),
        seller_info=seller,
        raw=d,
    )


class Client:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.http = httpx.Client(headers=HEADERS, timeout=30, follow_redirects=True)
        self._last = 0.0

    def _wait(self):
        lo, hi = self.cfg["polling"].get("request_delay_s", [2, 5])
        gap = random.uniform(lo, hi)
        elapsed = time.monotonic() - self._last
        if elapsed < gap:
            time.sleep(gap - elapsed)
        self._last = time.monotonic()

    def _get(self, url: str, params: dict | None = None) -> httpx.Response:
        for attempt in range(4):
            self._wait()
            try:
                r = self.http.get(url, params=params)
            except httpx.HTTPError as e:
                log.warning("Request error %s (attempt %d)", e, attempt + 1)
                time.sleep(10 * (attempt + 1))
                continue
            if r.status_code in (429, 500, 502, 503, 504):
                wait = 30 * (attempt + 1)
                log.warning("HTTP %s from Marktplaats, backing off %ss", r.status_code, wait)
                time.sleep(wait)
                continue
            r.raise_for_status()
            return r
        raise RuntimeError(f"Giving up on {url}")

    def search_raw(self, query: str, offset: int = 0, radius_km: float | None = None) -> dict:
        loc = self.cfg["location"]
        radius = loc["radius_km"] if radius_km is None else radius_km
        params = {
            "query": query,
            "limit": self.cfg["polling"].get("page_size", 30),
            "offset": offset,
            "postcode": loc["postcode"],
            "sortBy": "SORT_INDEX",
            "sortOrder": "DECREASING",
            "searchInTitleAndDescription": "true",
            "viewOptions": "list-view",
        }
        if radius:  # 0 = whole country
            params["distanceMeters"] = int(radius * 1000)
        return self._get(SEARCH_URL, params).json()

    def search(self, query: str, pages: int = 1, radius_km: float | None = None) -> list[Listing]:
        size = self.cfg["polling"].get("page_size", 30)
        results: list[Listing] = []
        seen: set[str] = set()
        self.last_complete = False  # True when every matching listing was fetched
        for page in range(pages):
            data = self.search_raw(query, offset=page * size, radius_km=radius_km)
            raw_listings = data.get("listings") or []
            for d in raw_listings:
                lst = parse_listing(d)
                if lst and lst.id not in seen:
                    seen.add(lst.id)
                    results.append(lst)
            total = data.get("totalResultCount")
            max_page = data.get("maxAllowedPageNumber")
            if len(raw_listings) < size or (total is not None and (page + 1) * size >= total):
                self.last_complete = True
                break
            if max_page is not None and page + 1 >= int(max_page):
                break
        return results

    def full_description(self, listing: Listing) -> str:
        """Best effort: search results can truncate the description, so read the listing page."""
        if not listing.url:
            return listing.description
        try:
            page = self._get(listing.url).text
        except Exception as e:  # noqa: BLE001
            log.info("Could not fetch listing page %s: %s", listing.url, e)
            return listing.description
        m = re.search(r'"description"\s*:\s*"((?:[^"\\]|\\.)*)"', page)
        if m:
            try:
                import json
                text = json.loads(f'"{m.group(1)}"')
                text = re.sub(r"<br\s*/?>", "\n", text)
                text = re.sub(r"<[^>]+>", "", text)
                if len(text) > len(listing.description):
                    return html.unescape(text).strip()
            except ValueError:
                pass
        m = re.search(r'<meta[^>]+property="og:description"[^>]+content="([^"]*)"', page)
        if m and len(m.group(1)) > len(listing.description):
            return html.unescape(m.group(1)).strip()
        return listing.description

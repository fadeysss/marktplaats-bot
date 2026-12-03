"""SQLite storage: listings, price estimates, small key/value state."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta

SCHEMA = """
CREATE TABLE IF NOT EXISTS listings (
    id TEXT NOT NULL,
    item TEXT NOT NULL,
    title TEXT,
    description TEXT,
    price_cents INTEGER,
    price_type TEXT,
    url TEXT,
    city TEXT,
    distance_m INTEGER,
    posted_at TEXT,
    images TEXT,
    attributes TEXT,
    year INTEGER,
    km INTEGER,
    plate TEXT,
    damaged INTEGER DEFAULT 0,
    clean INTEGER DEFAULT 0,      -- usable for price statistics
    bucket TEXT,
    first_seen TEXT,
    last_seen TEXT,
    gone_at TEXT,
    status TEXT,                  -- new / skipped:<reason> / alerted / vetoed
    ai TEXT,
    seller TEXT,
    posted_raw TEXT,
    deal TEXT,                    -- json: profit, value, tier at alert time
    PRIMARY KEY (id, item)
);
CREATE INDEX IF NOT EXISTS idx_listings_item ON listings(item, bucket);

CREATE TABLE IF NOT EXISTS prices (
    item TEXT NOT NULL,
    bucket TEXT NOT NULL,
    seed REAL,
    seed_source TEXT,             -- snapshot / manual
    median REAL,
    n INTEGER DEFAULT 0,
    estimate REAL,                -- blended asking price
    updated_at TEXT,
    PRIMARY KEY (item, bucket)
);

CREATE TABLE IF NOT EXISTS state (
    key TEXT PRIMARY KEY,
    value TEXT
);

-- your own buys and sales (Telegram /bought, /cost, /sold): real profit instead of estimates
CREATE TABLE IF NOT EXISTS flips (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id TEXT,
    item TEXT,
    title TEXT,
    url TEXT,
    bought_price REAL NOT NULL,
    bought_at TEXT NOT NULL,
    est_value REAL,               -- the bot's value estimate when you bought it
    extra_costs REAL DEFAULT 0,   -- repairs, fuel, transfer ... added with /cost
    sold_price REAL,
    sold_at TEXT,
    notes TEXT
);

-- what the same item sells for on eBay (bot/ebay.py): asking total = item price + buyer's shipping
CREATE TABLE IF NOT EXISTS export_prices (
    item TEXT PRIMARY KEY,
    marketplace TEXT,
    median REAL,
    n INTEGER,
    low REAL,
    high REAL,
    sample TEXT,
    fetched_at TEXT
);
"""


_MONTHS = {"jan": 1, "feb": 2, "mrt": 3, "maa": 3, "apr": 4, "mei": 5, "jun": 6, "jul": 7,
           "aug": 8, "sep": 9, "okt": 10, "nov": 11, "dec": 12}


def _iso_date(value: str) -> str | None:
    """Marktplaats shows 'Vandaag', 'Gisteren', '28 nov 26' ... -> 'YYYY-MM-DD' (or ISO if given)."""
    if not value:
        return None
    v = str(value).strip()
    try:
        return datetime.fromisoformat(v.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        pass
    low = v.lower()
    today = datetime.now().date()
    if low.startswith("vandaag"):
        return today.isoformat()
    if low.startswith("eergisteren"):
        return (today - timedelta(days=2)).isoformat()
    if low.startswith("gisteren"):
        return (today - timedelta(days=1)).isoformat()
    import re as _re
    m = _re.match(r"(\d{1,2})\s+([a-z]{3})[a-z.]*\s*'?(\d{2,4})?", low)
    if m and m.group(2) in _MONTHS:
        day, month = int(m.group(1)), _MONTHS[m.group(2)]
        year = m.group(3)
        if year:
            year = int(year) + (2000 if len(year) == 2 else 0)
        else:
            year = today.year if (month, day) <= (today.month, today.day) else today.year - 1
        try:
            return datetime(year, month, day).date().isoformat()
        except ValueError:
            return None
    return None


def now() -> str:
    return datetime.now().isoformat(timespec="microseconds")


def _is_fresh(row) -> bool:
    """Posted at most a day before the bot first saw it, i.e. not an old listing found by a snapshot."""
    if not row["posted_at"] or not row["first_seen"]:
        return False
    day_before = (datetime.fromisoformat(row["first_seen"][:19]) - timedelta(days=1)).date().isoformat()
    return row["posted_at"][:10] >= day_before


class DB:
    def __init__(self, path: str):
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(listings)")}
        for col in ("seller", "posted_raw", "deal"):
            if col not in cols:  # older database
                self.conn.execute(f"ALTER TABLE listings ADD COLUMN {col} TEXT")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_listings_seller ON listings(seller)")
        self.conn.commit()

    # ---------- listings ----------
    def upsert_listing(self, item: str, lst, ex: dict) -> bool:
        """Insert or refresh a listing. Returns True if it is new for this item."""
        t = now()
        row = self.conn.execute(
            "SELECT price_cents FROM listings WHERE id=? AND item=?", (lst.id, item)
        ).fetchone()
        fields = dict(
            title=lst.title,
            description=lst.description,
            price_cents=lst.price_cents,
            price_type=lst.price_type,
            url=lst.url,
            city=lst.city,
            distance_m=lst.distance_m,
            posted_at=_iso_date(lst.posted_at),
            posted_raw=str(lst.posted_at)[:40],
            seller=lst.seller or None,
            images=json.dumps(lst.images),
            attributes=json.dumps(lst.attributes, ensure_ascii=False),
            year=ex.get("year"),
            km=ex.get("km"),
            plate=ex.get("plate"),
            damaged=int(bool(ex.get("damaged"))),
            clean=int(bool(ex.get("clean"))),
            bucket=ex.get("bucket"),
            last_seen=t,
        )
        if row is None:
            fields.update(id=lst.id, item=item, first_seen=t, status="new")
            cols = ",".join(fields)
            self.conn.execute(
                f"INSERT INTO listings ({cols}) VALUES ({','.join('?' * len(fields))})",
                list(fields.values()),
            )
            self.conn.commit()
            return True
        fields["gone_at"] = None
        sets = ",".join(f"{k}=?" for k in fields)
        self.conn.execute(
            f"UPDATE listings SET {sets} WHERE id=? AND item=?",
            [*fields.values(), lst.id, item],
        )
        self.conn.commit()
        return False

    def get_price_cents(self, item: str, listing_id: str) -> int | None:
        r = self.conn.execute(
            "SELECT price_cents FROM listings WHERE id=? AND item=?", (listing_id, item)
        ).fetchone()
        return None if r is None else r["price_cents"]

    def set_status(self, item: str, listing_id: str, status: str, ai: dict | None = None):
        self.conn.execute(
            "UPDATE listings SET status=?, ai=COALESCE(?, ai) WHERE id=? AND item=?",
            (status, json.dumps(ai, ensure_ascii=False) if ai else None, listing_id, item),
        )
        self.conn.commit()

    def set_deal(self, item: str, listing_id: str, deal: dict):
        self.conn.execute("UPDATE listings SET deal=? WHERE id=? AND item=?",
                          (json.dumps(deal), listing_id, item))
        self.conn.commit()

    def open_deals(self, limit: int = 10):
        rows = self.conn.execute(
            "SELECT item, title, url, price_cents, deal FROM listings "
            "WHERE status='alerted' AND gone_at IS NULL AND deal IS NOT NULL").fetchall()
        out = [(r, json.loads(r["deal"])) for r in rows]
        order = {"great": 0, "good": 1, "ok": 2}
        out.sort(key=lambda x: (order.get(x[1].get("tier"), 3), -x[1].get("profit", 0)))
        return out[:limit]

    def get_status(self, item: str, listing_id: str) -> str | None:
        r = self.conn.execute(
            "SELECT status FROM listings WHERE id=? AND item=?", (listing_id, item)
        ).fetchone()
        return None if r is None else r["status"]

    def mark_gone(self, item: str, scan_started: str, min_posted: str | None = None,
                  max_distance_m: int | None = None) -> int:
        """Listings not seen since scan_started are gone. When the scan didn't fetch every
        result, only listings posted after the oldest one fetched (min_posted) can be judged."""
        q = "UPDATE listings SET gone_at=? WHERE item=? AND gone_at IS NULL AND last_seen < ?"
        args = [now(), item, scan_started]
        if min_posted is not None:
            q += " AND posted_at >= ?"
            args.append(min_posted)
        if max_distance_m is not None:
            q += " AND distance_m IS NOT NULL AND distance_m <= ?"
            args.append(max_distance_m)
        cur = self.conn.execute(q, args)
        self.conn.commit()
        return cur.rowcount

    def dealer_sellers(self, min_listings: int) -> set[str]:
        """Sellers with many listings at once are businesses, whatever the text says."""
        rows = self.conn.execute(
            "SELECT seller FROM listings WHERE seller IS NOT NULL AND gone_at IS NULL "
            "GROUP BY seller HAVING COUNT(DISTINCT id) >= ?", (min_listings,)
        )
        return {r[0] for r in rows}

    def clean_prices(self, item: str, bucket: str | None = None,
                     factors: dict[str, float] | None = None,
                     exclude_sellers: set[str] | None = None, window_days: float = 0,
                     stale_days: float = 0) -> list[tuple[float, bool]]:
        """(expected sale price, gone_fast) for clean listings, optionally one bucket.
        factors converts each price type (FIXED asking / MIN_BID) to an expected sale price.
        window_days: only listings seen in the last N days (prices drift; 0 = all history).
        stale_days: skip listings that are still online after N days: nobody buys at that
        price, so they pull the median up (0 = keep them)."""
        factors = factors or {}
        exclude_sellers = exclude_sellers or set()
        q = ("SELECT price_cents, price_type, seller, first_seen, gone_at, posted_at FROM listings "
             "WHERE item=? AND clean=1 AND price_cents IS NOT NULL")
        args: list = [item]
        if bucket is not None:
            q += " AND bucket=?"
            args.append(bucket)
        if window_days:
            q += " AND last_seen >= ?"
            args.append((datetime.now() - timedelta(days=window_days)).isoformat())
        stale_before = (datetime.now() - timedelta(days=stale_days)).date().isoformat() if stale_days else None
        out = []
        for r in self.conn.execute(q, args):
            if r["seller"] in exclude_sellers:
                continue
            if stale_before and not r["gone_at"]:
                online_since = min(filter(None, [r["posted_at"], (r["first_seen"] or "")[:10]]), default=None)
                if online_since and online_since < stale_before:
                    continue
            fast = False
            if r["gone_at"]:
                try:
                    dt = datetime.fromisoformat(r["gone_at"]) - datetime.fromisoformat(r["first_seen"])
                    fast = dt.total_seconds() < 48 * 3600
                except ValueError:
                    pass
            out.append((r["price_cents"] / 100 * factors.get(r["price_type"], 1.0), fast))
        return out

    def buckets(self, item: str) -> list[str]:
        rows = self.conn.execute(
            "SELECT DISTINCT bucket FROM listings WHERE item=? AND clean=1 AND bucket IS NOT NULL",
            (item,),
        )
        return [r["bucket"] for r in rows]

    def count_listings(self, item: str) -> tuple[int, int]:
        r = self.conn.execute(
            "SELECT COUNT(*) AS total, SUM(clean) AS clean FROM listings WHERE item=?", (item,)
        ).fetchone()
        return r["total"] or 0, r["clean"] or 0

    def sell_speed(self, item: str, days: int = 30) -> dict:
        """How fast listings for this item disappear (a proxy for how fast they sell)."""
        rows = self.conn.execute(
            "SELECT first_seen, gone_at, price_cents FROM listings WHERE item=? AND gone_at IS NOT NULL "
            "AND gone_at >= ?",
            (item, (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")),
        ).fetchall()
        hours = []
        for r in rows:
            try:
                d = datetime.fromisoformat(r["gone_at"]) - datetime.fromisoformat(r["first_seen"])
                hours.append(d.total_seconds() / 3600)
            except ValueError:
                pass
        active = self.conn.execute(
            "SELECT COUNT(*) FROM listings WHERE item=? AND gone_at IS NULL", (item,)
        ).fetchone()[0]
        hours.sort()
        med = hours[len(hours) // 2] if hours else None
        return {"gone": len(rows), "active": active, "median_hours": med}

    # ---------- prices ----------
    def save_price(self, item: str, bucket: str, *, median, n, estimate, seed=None, seed_source=None):
        existing = self.get_price(item, bucket)
        if seed is None and existing is not None:
            seed, seed_source = existing["seed"], existing["seed_source"]
        self.conn.execute(
            "INSERT OR REPLACE INTO prices (item,bucket,seed,seed_source,median,n,estimate,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (item, bucket, seed, seed_source, median, n, estimate, now()),
        )
        self.conn.commit()

    def get_price(self, item: str, bucket: str):
        return self.conn.execute(
            "SELECT * FROM prices WHERE item=? AND bucket=?", (item, bucket)
        ).fetchone()

    def all_prices(self, item: str | None = None):
        if item:
            return self.conn.execute(
                "SELECT * FROM prices WHERE item=? ORDER BY bucket", (item,)
            ).fetchall()
        return self.conn.execute("SELECT * FROM prices ORDER BY item, bucket").fetchall()

    # ---------- state ----------
    def get_state(self, key: str, default=None):
        r = self.conn.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return default if r is None else json.loads(r["value"])

    def set_state(self, key: str, value):
        self.conn.execute(
            "INSERT OR REPLACE INTO state (key, value) VALUES (?, ?)", (key, json.dumps(value))
        )
        self.conn.commit()

    # ---------- flips (your own buys and sales) ----------
    def find_listing(self, listing_id: str):
        return self.conn.execute(
            "SELECT * FROM listings WHERE id=? ORDER BY last_seen DESC LIMIT 1", (listing_id,)
        ).fetchone()

    def add_flip(self, *, listing_id, item, title, url, bought_price, est_value) -> int:
        cur = self.conn.execute(
            "INSERT INTO flips (listing_id,item,title,url,bought_price,bought_at,est_value) "
            "VALUES (?,?,?,?,?,?,?)",
            (listing_id, item, title, url, bought_price, now(), est_value))
        self.conn.commit()
        return cur.lastrowid

    def get_flip(self, flip_id: int):
        return self.conn.execute("SELECT * FROM flips WHERE id=?", (flip_id,)).fetchone()

    def add_flip_cost(self, flip_id: int, amount: float, note: str = ""):
        self.conn.execute(
            "UPDATE flips SET extra_costs=COALESCE(extra_costs,0)+?, "
            "notes=TRIM(COALESCE(notes,'') || ' ' || ?) WHERE id=?", (amount, note, flip_id))
        self.conn.commit()

    def sell_flip(self, flip_id: int, price: float):
        self.conn.execute("UPDATE flips SET sold_price=?, sold_at=? WHERE id=?", (price, now(), flip_id))
        self.conn.commit()

    def flips(self):
        return self.conn.execute("SELECT * FROM flips ORDER BY id").fetchall()

    def recent_alerts(self, item: str, days: int = 30, fresh_only: bool = False) -> list[dict]:
        """Deals alerted for this item in the last N days (by first_seen), with their deal json.
        fresh_only: only listings that were new when the bot saw them (not backfill of old ones)."""
        since = (datetime.now() - timedelta(days=days)).isoformat()
        q = "SELECT deal, first_seen, posted_at FROM listings WHERE item=? AND status='alerted' AND first_seen >= ?"
        out = []
        for r in self.conn.execute(q, (item, since)):
            if fresh_only and not _is_fresh(r):
                continue
            out.append(json.loads(r["deal"]) if r["deal"] else {})
        return out

    def new_local_per_day(self, item: str, max_distance_m: int, days: int = 7) -> float:
        """How many genuinely new listings appear near you per day: the chances of a deal."""
        first = self.conn.execute("SELECT MIN(first_seen) FROM listings WHERE item=?", (item,)).fetchone()[0]
        if not first:
            return 0.0
        start = max(datetime.fromisoformat(first), datetime.now() - timedelta(days=days))
        span = max((datetime.now() - start).total_seconds() / 86400, 0.5)
        rows = self.conn.execute(
            "SELECT first_seen, posted_at FROM listings WHERE item=? AND first_seen >= ? "
            "AND distance_m IS NOT NULL AND distance_m <= ?",
            (item, start.isoformat(), max_distance_m)).fetchall()
        return sum(1 for r in rows if _is_fresh(r)) / span

    # ---------- export market (eBay) ----------
    def save_export(self, item: str, marketplace: str, stats: dict | None):
        stats = stats or {}
        self.conn.execute(
            "INSERT OR REPLACE INTO export_prices (item, marketplace, median, n, low, high, sample, fetched_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (item, marketplace, stats.get("median"), stats.get("n", 0), stats.get("low"), stats.get("high"),
             stats.get("sample"), now()))
        self.conn.commit()

    def get_export(self, item: str):
        return self.conn.execute("SELECT * FROM export_prices WHERE item=?", (item,)).fetchone()

    def paused(self) -> set[str]:
        return set(self.get_state("paused", []))

    def set_paused(self, name: str, paused: bool):
        p = self.paused()
        (p.add if paused else p.discard)(name)
        self.set_state("paused", sorted(p))

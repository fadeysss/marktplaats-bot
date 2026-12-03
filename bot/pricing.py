"""Market value estimation: seed values blended with what the bot sees on Marktplaats."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date
from statistics import median

log = logging.getLogger(__name__)


def trimmed_median(values: list[float], trim: float) -> float | None:
    if not values:
        return None
    v = sorted(values)
    cut = int(len(v) * trim)
    if cut and len(v) - 2 * cut >= 3:
        v = v[cut:len(v) - cut]
    return float(median(v))


def blend(seed: float | None, observed: float | None, n: int, k: float) -> float | None:
    if seed is None:
        return observed
    if observed is None or n == 0:
        return seed
    return (k * seed + n * observed) / (k + n)


def price_factors(cfg) -> dict[str, float]:
    p = cfg["pricing"]
    return {"FIXED": p.get("asking_to_sold", 0.88), "MIN_BID": p.get("min_bid_to_sold", 1.0)}


def _stats(db, item_name: str, bucket: str | None, trim: float, factors, dealers,
           window_days: float = 0, stale_days: float = 0) -> tuple[float | None, int]:
    rows = db.clean_prices(item_name, bucket, factors=factors, exclude_sellers=dealers,
                           window_days=window_days, stale_days=stale_days)
    values = []
    for price, gone_fast in rows:
        values.append(price)
        if gone_fast:  # listings that disappeared fast are closest to real sale prices
            values.append(price)
    return trimmed_median(values, trim), len(rows)


def recompute_item(db, item, cfg, manual_seeds: dict[str, float], set_seed_from_data: bool = False):
    """Recalculate every bucket for one item. With set_seed_from_data (bulk snapshot),
    buckets without a seed get today's median as their seed."""
    p = cfg["pricing"]
    k, trim, min_n = p["seed_weight_k"], p["trim_fraction"], p["min_listings"]
    factors = price_factors(cfg)
    dealers = db.dealer_sellers(p.get("dealer_min_listings", 3))
    buckets = set(db.buckets(item.name)) | {"all"}
    for b in sorted(buckets):
        med, n = _stats(db, item.name, None if b == "all" else b, trim, factors, dealers,
                        p.get("stats_window_days", 0), p.get("stale_days", 0))
        key = item.name if b == "all" else f"{item.name}|{b}"
        existing = db.get_price(item.name, b)
        seed, source = None, None
        if key in manual_seeds:
            seed, source = manual_seeds[key], "manual"
        elif existing is not None and existing["seed"] is not None and existing["seed_source"] != "manual":
            seed, source = existing["seed"], existing["seed_source"]
        elif set_seed_from_data and med is not None and n >= max(3, min_n // 2):
            seed, source = med, "snapshot"
        est = blend(seed, med, n, k)
        if seed is None and n < min_n:
            est = None  # not enough data and no seed: don't trust this bucket
        db.save_price(item.name, b, median=med, n=n, estimate=est, seed=seed, seed_source=source)


def recompute_all(db, items, cfg, manual_seeds, set_seed_from_data=False):
    for it in items:
        recompute_item(db, it, cfg, manual_seeds, set_seed_from_data)


def km_multiplier(km: int | None, cfg) -> float:
    if km is None:
        return 1.0
    table = sorted((int(k), float(v)) for k, v in cfg["pricing"]["km_multipliers"].items())
    for upper, mult in table:
        if km <= upper:
            return mult
    return table[-1][1]


def km_suspicious(year: int | None, km: int | None, cfg) -> bool:
    s = cfg["pricing"].get("suspicious_km") or {}
    if not year or km is None:
        return False
    return (date.today().year - year) >= s.get("min_age_years", 99) and km <= s.get("max_km", -1)


@dataclass
class Valuation:
    asking_estimate: float     # expected sale price for this item/bucket (before km adjustment)
    market_value: float        # realistic resale value after adjustments
    basis: str                 # which bucket + how many listings
    km_mult: float = 1.0
    km_flag: bool = False


def value_listing(db, item, ex: dict, cfg) -> Valuation | None:
    min_n = cfg["pricing"]["min_listings"]
    bucket = ex.get("bucket") or "all"
    row = db.get_price(item.name, bucket) if bucket != "all" else None
    use = None
    if row is not None and row["estimate"] is not None and (row["n"] >= min_n or row["seed"] is not None):
        use = row
    if use is None:
        allrow = db.get_price(item.name, "all")
        if allrow is not None and allrow["estimate"] is not None:
            use = allrow
    if use is None:
        return None
    asking = float(use["estimate"])
    value = asking  # stats are already expected sale prices
    mult, flag = 1.0, False
    if item.type == "scooter":
        flag = km_suspicious(ex.get("year"), ex.get("km"), cfg)
        mult = 1.0 if flag else km_multiplier(ex.get("km"), cfg)
        value *= mult
    capped = ""
    if item.max_value is not None and value > item.max_value:
        value, capped = float(item.max_value), f", capped at €{item.max_value:.0f}"
    seed_txt = f", seed {use['seed']:.0f} ({use['seed_source']})" if use["seed"] is not None else ""
    basis = f"{use['bucket']}: n={use['n']}{seed_txt}{capped}"
    return Valuation(asking, value, basis, mult, flag)


@dataclass
class Deal:
    price: float               # what you'd likely pay
    market_value: float
    repair: float
    profit: float              # net: value - price - repair - costs
    ratio: float               # price / market value
    ok: bool
    why_not: str = ""
    min_profit: float = 0
    costs: float = 0           # travel to pick it up + fixed costs (transfer fee, selling fee ...)
    max_pay: float = 0         # walk-away price: the most you can pay and still hit the profit target


def deal_costs(listing, item, value: float, cfg) -> float:
    """Money a flip costs besides the purchase and repairs.

    travel: round trip to the seller (distance is known for every listing);
    fixed: per item type, e.g. the ownership transfer of a scooter;
    sell_fee_pct: share of the sale price lost when reselling (promotion, shipping, payment fees)."""
    c = cfg.get("costs") or {}
    km = (listing.distance_m or 0) / 1000 * 2
    travel = km * float(c.get("travel_per_km", 0))
    fixed = float((c.get("fixed") or {}).get(item.type, 0))
    fee = value * float(c.get("sell_fee_pct", 0))
    return round(travel + fixed + fee, 2)


def evaluate_deal(listing, item, ex, val: Valuation, cfg) -> Deal:
    t = cfg["types"].get(item.type, {})
    pay = listing.price
    if listing.price_type == "MIN_BID":
        pay = listing.price * cfg["pricing"].get("min_bid_markup", 1.0)
    repair = t.get("repair_budget_damaged", 0) if ex.get("damaged") else t.get("repair_budget_clean", 0)
    repair += ex.get("extra_repair", 0)
    costs = deal_costs(listing, item, val.market_value, cfg)
    profit = val.market_value - pay - repair - costs
    ratio = pay / val.market_value if val.market_value else 9.9
    floor = item.min_profit if item.min_profit is not None else t.get("min_profit", 0)
    pct = t.get("min_profit_pct", 0)
    min_profit = max(floor, pct * pay)
    max_ratio = t.get("max_discount_ratio", 1.0)
    # walk-away price: the highest price where profit >= max(floor, pct * price) and ratio still passes
    net = val.market_value - repair - costs
    max_pay = max(0.0, min(net - floor, net / (1 + pct), max_ratio * val.market_value))
    why = []
    if profit < min_profit:
        why.append(f"profit €{profit:.0f} < €{min_profit:.0f}")
    if ratio > max_ratio:
        why.append(f"price is {ratio:.0%} of value (> {max_ratio:.0%})")
    return Deal(pay, val.market_value, repair, profit, ratio, not why, "; ".join(why), min_profit,
                costs, max_pay)


def export_valuation(db, item, cfg) -> tuple[Valuation, dict] | None:
    """Value of the item when sold on eBay (bot/ebay.py), net of eBay fees and your shipping cost.
    None if there's no recent eBay price for it."""
    from datetime import datetime, timedelta

    from .ebay import enabled_for, net_sale
    if not enabled_for(item, cfg):
        return None
    row = db.get_export(item.name)
    if row is None or row["median"] is None or not row["fetched_at"]:
        return None
    max_age = float((cfg.get("export") or {}).get("max_age_hours", 72))
    if datetime.fromisoformat(row["fetched_at"]) < datetime.now() - timedelta(hours=max_age):
        return None  # too old to bet on
    sale = net_sale(float(row["median"]), cfg)
    sale.update(market=row["marketplace"], median=float(row["median"]), n=row["n"])
    site = {"EBAY_DE": "eBay.de", "EBAY_NL": "eBay.nl", "EBAY_BE": "eBay.be", "EBAY_FR": "eBay.fr",
            "EBAY_GB": "eBay.co.uk"}.get(row["marketplace"], row["marketplace"])
    sale["site"] = site
    basis = f"{site}: n={row['n']}, median asking €{row['median']:.0f} incl. shipping"
    return Valuation(sale["sold"], sale["net"], basis), sale


def evaluate_export_deal(listing, item, ex, val: Valuation, cfg) -> Deal:
    """Same deal rules, but the value is the eBay net (fees and shipping already taken off),
    so the local resale fee doesn't apply; pick-up travel still does."""
    c = dict(cfg.get("costs") or {})
    c["sell_fee_pct"] = 0.0
    return evaluate_deal(listing, item, ex, val, {**cfg, "costs": c})


def best_deal(db, listing, item, ex, cfg):
    """Value the listing on Marktplaats and (if set up) on eBay; return the channel that pays most.

    -> (val, deal, export) where export is None for Marktplaats, or the eBay breakdown plus
       'local_profit' (what Marktplaats resale would have made, for comparison). val is None if
       neither market has a price yet."""
    local_val = value_listing(db, item, ex, cfg)
    local = evaluate_deal(listing, item, ex, local_val, cfg) if local_val else None
    exp = export_valuation(db, item, cfg)
    if exp is None:
        return local_val, local, None
    ev, sale = exp
    remote = evaluate_export_deal(listing, item, ex, ev, cfg)
    min_gain = float((cfg.get("export") or {}).get("min_extra_profit", 25))
    # eBay is more work (photos, packing, a buyer far away): only pick it when it clearly pays more
    if local is None or (remote.ok and remote.profit >= local.profit + min_gain):
        sale["local_profit"] = round(local.profit) if local else None
        return ev, remote, sale
    return local_val, local, None


def relist_price(value: float, cfg) -> int:
    """Asking price to put on your own listing so it sells for about `value` after haggling."""
    ratio = cfg["pricing"].get("asking_to_sold", 0.88) or 1.0
    return int(round(value / ratio / 5) * 5)


TIERS = {"great": "🟢🟢🟢 GREAT DEAL", "good": "🟡 GOOD DEAL", "ok": "⚪ OK DEAL"}


def deal_tier(deal: Deal, val, notes: list[str], ai_result: dict | None, dealer: bool,
              slow: bool = False) -> str:
    """great / good / ok, from margin size and how much could go wrong.
    slow = this item usually takes long to sell: your money is stuck, so it can't be 'great'."""
    score = deal.profit / max(deal.min_profit, 1)
    risky = bool(
        val.km_flag or dealer or slow
        or (ai_result and (ai_result.get("red_flags") or ai_result.get("condition", 3) < 3))
        or any("ask for a video" in n or "tuned" in n or "untested" in n for n in notes)
    )
    if score >= 2 and deal.ratio <= 0.65 and not risky:
        return "great"
    if score >= 1.4 and not (risky and score < 2):
        return "good"
    return "ok"

"""Main loop: poll, evaluate, alert, handle Telegram commands, daily rescan."""
from __future__ import annotations

import json
import logging
import random
import re
import time
import zlib
from datetime import datetime, timedelta
from statistics import mean

from . import ai, ebay, offer, pricing, rdw
from .config import load_seed_prices, load_watchlist, path
from .db import DB, now
from .extract import extract_all
from .marktplaats import Client, Listing
from .rules import alert_checks, is_clean_for_stats
from .telegram import Telegram, esc

log = logging.getLogger(__name__)


# only these count as a reason to drop a listing; scratches, dents in plastics etc. don't
import re as _re
STRUCTURAL_RE = _re.compile(
    r"fork|frame|chassis|handlebar|wheel|rim|axle|engine|motor|exhaust (?:torn|broken|missing)|"
    r"leak|oil|crack(?:ed)? (?:screen|panel|display)|screen crack|dead pixel|lines on|burn.?in|water damage|"
    r"won'?t (?:start|turn on)|not working|broken (?:screen|display|port)")


def _iso(value: str) -> str | None:
    """Normalise a listing date to 'YYYY-MM-DD', or None if it can't be read."""
    from .db import _iso_date
    return _iso_date(value)


class Bot:
    def __init__(self, cfg: dict, client: Client | None = None, tg: Telegram | None = None,
                 ebay_client=None):
        self.cfg = cfg
        self._ebay = ebay_client
        self.db = DB(str(path(cfg.get("database", "deals.db"))))
        self.client = client or Client(cfg)
        self.tg = tg or Telegram(cfg)
        self.items = load_watchlist()
        from . import rules as _rules
        _rules.ALLOWED_REPAIRS.clear()
        _rules.ALLOWED_REPAIRS.update({k: float(v) for k, v in (cfg.get("repairs") or {}).items()})
        self.ai_ok = False
        self.force_scan = False

    # ------------------------------------------------------------------ helpers
    def reload_watchlist(self):
        try:
            self.items = load_watchlist()
        except Exception as e:  # noqa: BLE001
            log.error("watchlist.yaml has an error, keeping the old list: %s", e)

    def active_items(self):
        paused = self.db.paused()
        return [i for i in self.items if i.enabled and i.name not in paused]

    def find_item(self, name: str):
        name = name.strip().lower()
        for i in self.items:
            if i.name.lower() == name:
                return i
        matches = [i for i in self.items if name in i.name.lower()]
        return matches[0] if len(matches) == 1 else None

    def _analyse(self, listing: Listing, item) -> dict:
        ex = extract_all(listing, item, self.cfg)
        ex["clean"] = is_clean_for_stats(listing, item, ex)
        return ex

    @staticmethod
    def _row_listing(r, images: bool = True) -> Listing:
        """Rebuild a Listing from a stored database row."""
        return Listing(id=r["id"], title=r["title"] or "", description=r["description"] or "",
                       price_cents=r["price_cents"], price_type=r["price_type"] or "UNKNOWN",
                       url=r["url"] or "", city=r["city"] or "", distance_m=r["distance_m"],
                       images=json.loads(r["images"] or "[]") if images else [],
                       attributes=json.loads(r["attributes"] or "{}"), seller=r["seller"] or "")

    # ------------------------------------------------------------------ liquidity / priority
    def liquidity(self, item) -> dict:
        """sell_speed() for an item, cached for 30 minutes (it scans the table)."""
        cache = self.__dict__.setdefault("_liq", {})
        hit = cache.get(item.name)
        if hit and time.monotonic() - hit[0] < 1800:
            return hit[1]
        s = self.db.sell_speed(item.name)
        cache[item.name] = (time.monotonic(), s)
        return s

    def is_slow(self, item) -> bool:
        """This item usually sits online for a long time: buying one ties up your money."""
        p = self.cfg["pricing"]
        s = self.liquidity(item)
        return (s["gone"] >= p.get("liquidity_min_gone", 8) and s["median_hours"] is not None
                and s["median_hours"] > p.get("slow_sell_hours", 168))

    def is_hot(self, item) -> bool:
        """Hot items are polled every round, the rest every `cold_every` rounds."""
        if item.priority == "high":
            return True
        if item.priority == "low":
            return False
        pol = self.cfg["polling"]
        cache = self.__dict__.setdefault("_hot", {})
        hit = cache.get(item.name)
        if hit and time.monotonic() - hit[0] < 1800:
            return hit[1]
        radius = item.radius_km or self.cfg["location"]["radius_km"]
        hot = bool(
            # a fresh listing (not an old one from the backfill) turned out to be a deal lately
            self.db.recent_alerts(item.name, pol.get("hot_alert_days", 14), fresh_only=True)
            # or many new listings appear nearby: more chances of a deal
            or self.db.new_local_per_day(item.name, int(radius * 1000)) >= pol.get("hot_new_per_day", 2)
        )
        cache[item.name] = (time.monotonic(), hot)
        return hot

    def interval_minutes(self) -> float:
        """Normal interval, or the slower one during quiet hours (few listings are posted at night)."""
        pol = self.cfg["polling"]
        q = pol.get("quiet_hours")
        if q and len(q) == 2:
            h, (a, b) = datetime.now().hour, q
            inside = a <= h < b if a < b else (h >= a or h < b)
            if inside:
                return pol.get("quiet_interval_minutes", pol.get("interval_minutes", 4))
        return pol.get("interval_minutes", 4)

    # ------------------------------------------------------------------ core
    def in_alert_radius(self, listing: Listing, item) -> bool:
        radius = item.radius_km or self.cfg["location"]["radius_km"]
        return listing.distance_m is not None and listing.distance_m <= radius * 1000

    def process(self, listing: Listing, item, alerts: bool = True) -> str:
        """Store a listing and alert on it if it's a deal. Returns the status."""
        ex = self._analyse(listing, item)
        old_cents = self.db.get_price_cents(item.name, listing.id)
        old_status = self.db.get_status(item.name, listing.id)
        is_new = self.db.upsert_listing(item.name, listing, ex)
        if not alerts:
            return "stored"
        if is_new and self.in_alert_radius(listing, item):
            self.new_this_round = getattr(self, "new_this_round", 0) + 1
        if not self.in_alert_radius(listing, item):
            return "stored:outside radius"

        dropped = (
            not is_new and old_cents and listing.price_cents
            and listing.price_cents < old_cents and (old_status or "").startswith("skipped")
        )
        if not (is_new or dropped):
            return "seen"

        status = self.evaluate(listing, item, ex, price_drop=bool(dropped))
        self.db.set_status(item.name, listing.id, status["status"], status.get("ai"))
        return status["status"]

    def evaluate(self, listing: Listing, item, ex: dict, price_drop: bool = False) -> dict:
        reasons, notes = alert_checks(listing, item, ex)
        if reasons:
            return {"status": "skipped:" + "; ".join(reasons)}

        val, deal, export = pricing.best_deal(self.db, listing, item, ex, self.cfg)
        if val is None:
            return {"status": "skipped:no price estimate yet"}
        if not deal.ok:
            return {"status": "skipped:" + deal.why_not}

        # Looks like a deal: read the full description and check the rules again
        full = self.client.full_description(listing)
        if full and len(full) > len(listing.description):
            listing.description = full
            ex = self._analyse(listing, item)
            reasons, notes = alert_checks(listing, item, ex)
            if reasons:
                return {"status": "skipped:" + "; ".join(reasons)}
            nv, nd, ne = pricing.best_deal(self.db, listing, item, ex, self.cfg)
            if nv is not None:
                val, deal, export = nv, nd, ne
            if not deal.ok:
                return {"status": "skipped:" + deal.why_not}

        # The AI check takes 20-90 s. On a cheap listing that's long enough to lose it, so a
        # short "fast ping" goes out first and the full alert follows (or a "skip it" note).
        use_ai = self.ai_ok and self.cfg["ai"].get("enabled", True)
        pinged = False
        if use_ai and self.cfg.get("alerts", {}).get("fast_ping", True):
            pinged = self.send_fast_ping(listing, item, deal, price_drop, export)

        def veto(status: dict) -> dict:
            if pinged:
                self.tg.send(f"❌ <b>Skip:</b> {esc(listing.title)}\n"
                             f"{esc(status['status'].split(':', 1)[-1])}", silent=True)
            return status

        # AI condition check
        result = None
        if use_ai:
            log.info("AI check: %s", listing.title)
            result = ai.check_listing(listing, item.type, self.cfg)
            if result:
                if not ex.get("km") and result.get("km_seen"):
                    ex["km"] = int(result["km_seen"])
                    notes.append("km read by AI")
                    nv, nd, ne = pricing.best_deal(self.db, listing, item, ex, self.cfg)
                    if nv is not None:
                        val, deal, export = nv, nd, ne
                if not ex.get("plate") and result.get("plate_seen"):
                    ex["plate"] = result["plate_seen"].upper()
                if self.cfg["ai"].get("veto", True):
                    structural = [d for d in result.get("damage", []) if STRUCTURAL_RE.search(d.lower())]
                    if not result.get("cosmetic_only", True) and structural:
                        return veto({"status": "vetoed:AI says not cosmetic: " + ", ".join(structural), "ai": result})
                    if not result.get("cosmetic_only", True):
                        notes.append("AI unsure if damage is only cosmetic, check in person")
                    if result.get("matches_title") is False:
                        return veto({"status": "vetoed:AI says photos don't match title", "ai": result})
                if not deal.ok:
                    return veto({"status": "skipped:" + deal.why_not, "ai": result})

        rdw_txt = None
        if item.type == "scooter" and ex.get("plate"):
            rdw_txt = self.rdw_check(ex["plate"], item)

        self.send_alert(listing, item, ex, val, deal, notes, result, rdw_txt, price_drop, export)
        return {"status": "alerted", "ai": result}

    def send_fast_ping(self, listing, item, deal, price_drop: bool = False, export: dict | None = None) -> bool:
        """Price, value, profit and link, sent before the slow AI check."""
        try:
            self.tg.send(
                f"⚡ <b>Possible deal</b>{' 📉' if price_drop else ''}: {esc(listing.title)}\n"
                f"€{deal.price:.0f} → value ≈ €{deal.market_value:.0f} · profit ≈ <b>€{deal.profit:.0f}</b>"
                f" · max €{deal.max_pay:.0f}\n"
                + (f"🇩🇪 resell on {export['site']}\n" if export else "")
                + f"{esc(listing.city)}"
                + (f" · {listing.distance_m / 1000:.1f} km" if listing.distance_m else "")
                + "\n<i>Checking photos with AI, full alert follows…</i>",
                buttons=[("Open listing", listing.url)] if listing.url else None)
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("Fast ping failed: %s", e)
            return False

    def rdw_check(self, plate: str, item) -> str:
        try:
            row = rdw.lookup(plate)
        except Exception as e:  # noqa: BLE001
            return f"RDW lookup failed: {e}"
        if row is None:
            return f"⚠️ RDW: plate {plate} not found"
        make = (row.get("merk") or "").lower()
        expected = item.name.split()[0].lower()
        flag = "" if expected in make or make in expected else f" ⚠️ expected {item.name.split()[0]}"
        year = (row.get("datum_eerste_toelating") or "")[:4]
        speed = row.get("maximale_constructiesnelheid", "?")
        return (f"RDW {plate}: {row.get('merk', '?')} {row.get('handelsbenaming', '')}, {year}, "
                f"{speed} km/h, insured: {row.get('wam_verzekerd', '?')}{flag}")

    def send_alert(self, listing, item, ex, val, deal, notes, result, rdw_txt, price_drop, export=None):
        slow = self.is_slow(item)
        tier = pricing.deal_tier(deal, val, notes, result, bool(ex.get("dealer")), slow=slow)
        draft = offer.draft(listing, item, ex, self.cfg, tier, deal.max_pay)
        draft_en = offer.draft_en(listing, item, ex, self.cfg, tier, deal.max_pay)
        desc_en = (result or {}).get("description_en") or None
        if not desc_en and self.ai_ok and listing.description:
            desc_en = ai.translate(listing.description, self.cfg)

        lines = [
            f"<b>{pricing.TIERS[tier]}</b>" + ("  📉 price drop" if price_drop else ""),
            f"<b>{esc(listing.title)}</b>",
            f"{esc(item.name)} · {esc(listing.city)}"
            + (f" · {listing.distance_m / 1000:.1f} km" if listing.distance_m else ""),
            "",
            (f"Price: <b>bieden vanaf €{listing.price:.0f}</b> (assuming you pay ≈ €{deal.price:.0f})"
             if listing.price_type == "MIN_BID" else f"Price: <b>€{deal.price:.0f}</b>")
            + f"  →  value ≈ €{deal.market_value:.0f}" + (" (eBay net)" if export else ""),
            f"Repair budget: €{deal.repair:.0f}"
            + (f"  ·  costs €{deal.costs:.0f}" if deal.costs else "")
            + f"  ·  net profit ≈ <b>€{deal.profit:.0f}</b> ({deal.ratio:.0%} of value)",
            f"🛑 Walk-away price: <b>€{deal.max_pay:.0f}</b>"
            + (f"  ·  relist at ≈ €{pricing.relist_price(deal.market_value, self.cfg)}" if not export else ""),
            f"<i>Estimate from {esc(val.basis)}</i>",
        ]
        if export:
            lines[0] += "  🇩🇪 EXPORT"
            local = (f"Marktplaats resale would make ≈ €{export['local_profit']}"
                     if export.get("local_profit") is not None else "no Marktplaats price yet")
            lines[5:5] = [
                f"🇩🇪 <b>Sell on {export['site']}</b>: list at ≈ €{export['median']:.0f} incl. shipping, "
                f"expect ≈ €{export['sold']:.0f}",
                f"   − eBay fees €{export['fee']:.0f} − shipping €{export['shipping']:.0f} = "
                f"<b>€{export['net']:.0f}</b> to you  ({local})",
            ]
        liq = self.liquidity(item)
        if liq["gone"] >= 3 and liq["median_hours"] is not None:
            hrs = liq["median_hours"]
            speed = f"{hrs:.0f} h" if hrs < 48 else f"{hrs / 24:.0f} days"
            lines.append(f"⏱ Similar listings sell in ≈ {speed} (median of {liq['gone']})"
                         + ("  🐢 slow seller" if slow else ""))
        if offer.pays_asking(listing, tier, self.cfg):
            lines.append("⚡ Underpriced: the offer below takes it at asking price, don't haggle")
        if item.type == "scooter":
            bits = [f"year {ex['year']}" if ex.get("year") else "year ?",
                    f"{ex['km']:,} km".replace(",", ".") if ex.get("km") is not None else "km ?"]
            if ex.get("plate_color"):
                bits.append(f"{ex['plate_color']} plate")
            lines.append(" · ".join(bits) + (" ⚠️ low km for its age, odometer swapped?" if val.km_flag else ""))
        if item.type == "monitor" and ex.get("specs"):
            sp = ex["specs"]
            lines.append(f"{sp.get('size', '?')}\" · {sp.get('resolution', '?')} · {sp.get('hz', '?')}Hz")
        if ex.get("damage_words"):
            cosmetic = result is not None and result.get("cosmetic_only")
            badge = "🔧 Cosmetic damage only (AI-checked)" if cosmetic else "🔧 Damaged"
            lines.append(f"{badge}: " + esc(", ".join(ex["damage_words"])))
        if notes:
            lines.append("Notes: " + esc("; ".join(notes)))
        if result:
            lines.append("")
            lines.append(f"🤖 AI {result.get('condition', '?')}/5: {esc(result.get('summary', ''))}")
            if result.get("damage"):
                lines.append("Damage: " + esc(", ".join(result["damage"])))
            if result.get("red_flags"):
                lines.append("⚠️ Red flags: " + esc(", ".join(result["red_flags"])))
        elif self.cfg["ai"].get("enabled", True):
            lines.append("🤖 AI check not available")
        if rdw_txt:
            lines.append(esc(rdw_txt))
        if desc_en:
            lines += ["", "🇬🇧 <b>Description (English):</b>", f"<i>{esc(desc_en[:900])}</i>"]
        lines += ["", "✉️ Offer (tap to copy):", f"<code>{esc(draft)}</code>",
                  "", "🇬🇧 <b>What it says:</b>", f"<i>{esc(draft_en)}</i>"]

        silent = tier == "ok"  # OK deals arrive without a notification sound
        self.tg.send_photos(listing.images, limit=self.cfg["ai"].get("max_images", 4), silent=silent)
        msg = self.tg.send("\n".join(lines), buttons=[("Open listing", listing.url)] if listing.url else None,
                           silent=silent)
        if tier == "great":
            self.tg.pin(msg)
        self.db.set_deal(item.name, listing.id, {
            "tier": tier, "profit": round(deal.profit), "value": round(deal.market_value),
            "pay": round(deal.price), "ratio": round(deal.ratio, 2),
            "max_pay": round(deal.max_pay), "costs": round(deal.costs),
            "channel": export["site"] if export else "marktplaats"})
        log.info("ALERT [%s] %s €%.0f profit≈€%.0f", tier.upper(), listing.title, deal.price, deal.profit)

    def current_deals(self, limit: int = 15, only_items: set[str] | None = None):
        """Every listing near you that's online now and passes the rules (no AI, no downloading)."""
        import json as _json
        names = {i.name: i for i in self.active_items() if only_items is None or i.name in only_items}
        radius = self.cfg["location"]["radius_km"] * 1000
        out = []
        for r in self.db.conn.execute(
                "SELECT * FROM listings WHERE gone_at IS NULL AND distance_m IS NOT NULL AND distance_m <= ?",
                (radius,)):
            it = names.get(r["item"])
            if it is None:
                continue
            lst = Listing(id=r["id"], title=r["title"] or "", description=r["description"] or "",
                          price_cents=r["price_cents"], price_type=r["price_type"] or "", url=r["url"] or "",
                          city=r["city"] or "", distance_m=r["distance_m"],
                          images=_json.loads(r["images"] or "[]"),
                          attributes=_json.loads(r["attributes"] or "{}"), seller=r["seller"] or "")
            ex = self._analyse(lst, it)
            reasons, notes = alert_checks(lst, it, ex)
            if reasons:
                continue
            val = pricing.value_listing(self.db, it, ex, self.cfg)
            if val is None:
                continue
            deal = pricing.evaluate_deal(lst, it, ex, val, self.cfg)
            if not deal.ok:
                continue
            tier = pricing.deal_tier(deal, val, notes, None, bool(ex.get("dealer")))
            out.append((tier, deal, lst, it, notes))
        order = {"great": 0, "good": 1, "ok": 2}
        out.sort(key=lambda x: (order[x[0]], -x[1].profit))
        return out[:limit]

    def backfill(self, items, resend_previous: bool = False):
        """Full alerts (photos, AI, translation, offer) for good deals that were already listed
        before the bot saw them. Runs once per item. With resend_previous, listings that were
        alerted before are re-checked and re-sent in the current format."""
        names = {i.name for i in items}
        if not names:
            return
        cap = self.cfg.get("alerts", {}).get("backfill_max", 20)
        prev = {}
        if resend_previous:
            for r in self.db.conn.execute("SELECT id, item, title, url FROM listings WHERE status='alerted'"):
                if r["item"] in names:
                    prev[(r["id"], r["item"])] = r
        deals = self.current_deals(limit=10_000, only_items=names)
        if not resend_previous:  # don't repeat alerts you already have
            deals = [x for x in deals if self.db.get_status(x[3].name, x[2].id) != "alerted"]
        if deals:
            self.tg.send(f"📦 <b>Checking {min(len(deals), cap)} deal(s) that were already listed</b>"
                         f" (best first, with AI). This takes a few minutes.")
        still_deal, sent = set(), 0
        for tier, d, lst, it, notes in deals[:cap]:
            ex = self._analyse(lst, it)
            try:
                status = self.evaluate(lst, it, ex)
            except Exception:  # noqa: BLE001
                log.exception("Backfill failed for %s", lst.id)
                continue
            self.db.set_status(it.name, lst.id, status["status"], status.get("ai"))
            if status["status"] == "alerted":
                sent += 1
                still_deal.add((lst.id, it.name))
            elif (lst.id, it.name) in prev:
                prev[(lst.id, it.name)] = (prev[(lst.id, it.name)], status["status"].split(":", 1)[-1])
        for tier, d, lst, it, notes in deals[cap:]:
            still_deal.add((lst.id, it.name))
        if len(deals) > cap:
            self.tg.send("📋 <b>More deals that were already listed</b> (not checked by AI):\n"
                         + self.deals_text(deals[cap:cap + 15]).split("\n", 1)[1])
        if resend_previous:
            dropped = []
            for key, val in prev.items():
                if key in still_deal:
                    continue
                row, why = val if isinstance(val, tuple) else (val, self._why_not_deal(key))
                dropped.append(f"❌ <a href=\"{esc(row['url'])}\">{esc(row['title'][:45])}</a>: {esc(why[:120])}")
            if dropped:
                self.tg.send("<b>Earlier alerts that are no longer a deal with the new rules:</b>\n"
                             + "\n".join(dropped[:25]))
        for i in items:
            self.db.set_state(f"backfill_done:{i.name}", now())
        log.info("Backfill: %d alert(s) for %s", sent, ", ".join(sorted(names)))

    def _why_not_deal(self, key) -> str:
        """Short reason why a stored listing isn't a deal (anymore)."""
        import json as _json
        lid, item_name = key
        r = self.db.conn.execute("SELECT * FROM listings WHERE id=? AND item=?", (lid, item_name)).fetchone()
        it = next((i for i in self.items if i.name == item_name), None)
        if r is None or it is None:
            return "unknown"
        if r["gone_at"]:
            return "no longer online"
        radius = (it.radius_km or self.cfg["location"]["radius_km"]) * 1000
        if r["distance_m"] is None or r["distance_m"] > radius:
            return "outside your area"
        lst = Listing(id=r["id"], title=r["title"] or "", description=r["description"] or "",
                      price_cents=r["price_cents"], price_type=r["price_type"] or "", url=r["url"] or "",
                      city=r["city"] or "", distance_m=r["distance_m"], images=[],
                      attributes=_json.loads(r["attributes"] or "{}"), seller=r["seller"] or "")
        ex = self._analyse(lst, it)
        reasons, _ = alert_checks(lst, it, ex)
        if reasons:
            return "; ".join(reasons)
        val = pricing.value_listing(self.db, it, ex, self.cfg)
        if val is None:
            return "no price estimate"
        return pricing.evaluate_deal(lst, it, ex, val, self.cfg).why_not or "not a deal"

    def send_digest(self, header: str, only_items: set[str] | None = None):
        """One message listing deals that existed before the bot saw them (no single alerts for those)."""
        deals = [d for d in self.current_deals(limit=50) if only_items is None or d[3].name in only_items]
        if deals:
            self.tg.send(f"📋 <b>{esc(header)}</b>\n" + self.deals_text(deals[:15]).split("\n", 1)[1])

    def deals_text(self, deals=None) -> str:
        deals = self.current_deals() if deals is None else deals
        if not deals:
            return "No deals online near you right now."
        icons = {"great": "🟢", "good": "🟡", "ok": "⚪"}
        out = ["<b>Deals online now</b> (no AI check, open the listing before messaging)"]
        for tier, d, lst, it, notes in deals:
            note = f" – <i>{esc('; '.join(notes))}</i>" if notes else ""
            out.append(f"{icons[tier]} <a href=\"{esc(lst.url)}\">{esc(lst.title[:45])}</a> · {esc(lst.city)}\n"
                       f"    pay ≈ €{d.price:.0f} → value ≈ €{d.market_value:.0f}, profit ≈ <b>€{d.profit:.0f}</b>{note}")
        return "\n".join(out)

    def top_text(self) -> str:
        deals = self.db.open_deals(10)
        if not deals:
            return "No open deals right now."
        out = ["<b>Best open deals</b> (still online)"]
        icons = {"great": "🟢", "good": "🟡", "ok": "⚪"}
        for r, d in deals:
            out.append(f"{icons.get(d.get('tier'), '⚪')} <a href=\"{esc(r['url'])}\">{esc(r['title'][:50])}</a>"
                       f" – pay ≈ €{d['pay']}, value ≈ €{d['value']}, profit ≈ <b>€{d['profit']}</b>")
        return "\n".join(out)

    # ------------------------------------------------------------------ scans
    def scan_item(self, item, pages: int, alerts: bool, radius_km=None) -> int:
        self.last_scan_ok, self.last_scan_min_posted = False, None
        try:
            listings = self.client.search(item.query, pages=pages,
                                          radius_km=item.radius_km if radius_km is None else radius_km)
        except Exception as e:  # noqa: BLE001
            log.error("Search failed for %s: %s", item.name, e)
            return 0
        self.last_scan_ok = True
        complete = getattr(self.client, "last_complete", True)
        if not complete:
            posted = sorted(p for p in (_iso(l.posted_at) for l in listings) if p)
            if posted:
                # dates are per day: listings from the oldest day may be just past the page cap
                oldest = datetime.fromisoformat(posted[0]).date()
                self.last_scan_min_posted = (oldest + timedelta(days=1)).isoformat()
            else:
                self.last_scan_ok = False  # no dates: can't tell what disappeared, mark nothing
        alerts_sent = 0
        for lst in listings:
            try:
                if self.process(lst, item, alerts=alerts) == "alerted":
                    alerts_sent += 1
            except Exception:  # noqa: BLE001
                log.exception("Error processing %s", lst.id)
        return alerts_sent

    def _mark_gone(self, item, started) -> int:
        if not self.last_scan_ok:
            return 0
        return self.db.mark_gone(item.name, started, self.last_scan_min_posted)

    def snapshot(self, items=None):
        """Bulk snapshot: fetch everything, store without alerts, set seed prices."""
        items = items or self.active_items()
        pages = self.cfg["polling"].get("snapshot_max_pages", 10)
        stats_radius = self.cfg["pricing"].get("stats_radius_km", 0)
        seeds = load_seed_prices()
        for it in items:
            log.info("Snapshot: %s (up to %d pages)", it.name, pages)
            started = now()
            self.scan_item(it, pages, alerts=False, radius_km=stats_radius)
            self._mark_gone(it, started)
            self.scan_item(it, pages, alerts=False, radius_km=None)  # local radius, no alerts
            pricing.recompute_item(self.db, it, self.cfg, seeds, set_seed_from_data=True)
            self.db.set_state(f"snapshot_done:{it.name}", now())
            total, clean = self.db.count_listings(it.name)
            log.info("  %s: %d listings stored, %d clean", it.name, total, clean)
        if self.db.get_state("last_rescan") is None:
            self.db.set_state("last_rescan", datetime.now().date().isoformat())

    def daily_rescan(self):
        log.info("Daily rescan")
        pages = self.cfg["polling"].get("snapshot_max_pages", 10)
        stats_radius = self.cfg["pricing"].get("stats_radius_km", 0)
        seeds = load_seed_prices()
        gone_total = 0
        for it in self.active_items():
            started = now()
            self.scan_item(it, pages, alerts=True, radius_km=stats_radius)
            gone_total += self._mark_gone(it, started)
            pricing.recompute_item(self.db, it, self.cfg, seeds)
        self.db.set_state("last_rescan", datetime.now().date().isoformat())
        self.tg.send("📊 Daily update\n" + self.prices_text(compact=True)
                     + f"\n\n{gone_total} listings disappeared since yesterday.")

    def poll_round(self):
        self.reload_watchlist()
        todo = [i for i in self.active_items() if not self.db.get_state(f"snapshot_done:{i.name}")]
        if todo:
            log.info("New items without snapshot: %s", ", ".join(i.name for i in todo))
            self.snapshot(todo)
            if self.cfg.get("alerts", {}).get("alert_existing", True):
                self.backfill(todo)
        pages = self.cfg["polling"].get("pages_per_poll", 3)
        sent = 0
        self.new_this_round = 0
        n = int(self.db.get_state("round_no", "0") or 0) + 1
        self.db.set_state("round_no", str(n))
        due = self.items_due(n)
        skipped = len(self.active_items()) - len(due)
        for it in due:
            started = now()
            sent += self.scan_item(it, pages, alerts=True)
            if self.last_scan_ok and getattr(self.client, "last_complete", True):
                # every listing in the radius was fetched, so anything missing is really gone
                radius = it.radius_km or self.cfg["location"]["radius_km"]
                self.db.mark_gone(it.name, started, max_distance_m=int(radius * 1000))
        self.db.set_state("last_round", now())
        try:
            self.refresh_export_prices()
        except Exception as e:  # noqa: BLE001
            log.warning("eBay refresh failed: %s", e)
        log.info("Round %d done: %d item(s) scanned, %d cold item(s) skipped, %d new listing(s) nearby, "
                 "%d alert(s)", n, len(due), skipped, self.new_this_round, sent)

    # ------------------------------------------------------------------ export market (eBay)
    def export_client(self):
        if self._ebay is None:
            self._ebay = ebay.EbayClient(self.cfg)
            if (self.cfg.get("export") or {}).get("enabled") and not self._ebay.configured:
                log.warning("export.enabled is on but EBAY_CLIENT_ID / EBAY_CLIENT_SECRET are missing in .env")
        return self._ebay

    def refresh_export_prices(self, force: bool = False, limit: int | None = None) -> int:
        """Fetch eBay prices for items whose data is older than export.refresh_hours.
        A few items per round, so a round never waits long on eBay."""
        e = self.cfg.get("export") or {}
        if not e.get("enabled"):
            return 0
        client = self.export_client()
        if not client.configured:
            return 0
        cutoff = datetime.now() - timedelta(hours=float(e.get("refresh_hours", 12)))
        budget = limit if limit is not None else int(e.get("refresh_per_round", 2))
        done = 0
        for it in self.active_items():
            if done >= budget:
                break
            if not ebay.enabled_for(it, self.cfg):
                continue
            row = self.db.get_export(it.name)
            if not force and row and row["fetched_at"] and datetime.fromisoformat(row["fetched_at"]) > cutoff:
                continue
            hi = it.max_price * 2 if it.max_price < 1e8 else 0
            comps = client.search(it.export_query or it.query, it.min_price, hi)
            stats = ebay.summarize(comps, it, self.cfg)
            self.db.save_export(it.name, client.marketplace, stats)
            done += 1
            log.info("eBay %s: %s", it.name,
                     f"median €{stats['median']:.0f} incl. shipping (n={stats['n']} of {len(comps)})"
                     if stats else f"too few matching listings ({len(comps)} found)")
        return done

    def gaps_text(self) -> str:
        """Marktplaats value vs what the same item nets on eBay: where export pays."""
        rows = []
        for it in self.items:
            if not ebay.enabled_for(it, self.cfg):
                continue
            ex = self.db.get_export(it.name)
            loc = self.db.get_price(it.name, "all")
            local = float(loc["estimate"]) if loc is not None and loc["estimate"] is not None else None
            if ex is None or ex["median"] is None:
                rows.append((-1e9, f"⚪ {esc(it.name)}: no eBay data yet"))
                continue
            sale = ebay.net_sale(float(ex["median"]), self.cfg)
            if local is None:
                rows.append((-1e8, f"⚪ {esc(it.name)}: eBay nets €{sale['net']:.0f}, no Marktplaats price yet"))
                continue
            gap = sale["net"] - local
            icon = "🟢" if gap >= float((self.cfg.get("export") or {}).get("min_extra_profit", 25)) else (
                "🟡" if gap > 0 else "🔴")
            rows.append((gap, f"{icon} <b>{esc(it.name)}</b>: Marktplaats €{local:.0f} · eBay nets "
                              f"<b>€{sale['net']:.0f}</b> ({gap:+.0f}) · listed ≈ €{ex['median']:.0f}, n={ex['n']}"))
        if not rows:
            return ("No items are set up for eBay. Turn on <code>export.enabled</code> in config.yaml "
                    "and add EBAY_CLIENT_ID / EBAY_CLIENT_SECRET to .env.")
        rows.sort(key=lambda r: -r[0])
        head = ("<b>Where eBay.de pays more</b>\n<i>eBay net = expected sale − fees − your shipping. "
                "Gap = how much more than Marktplaats resale.</i>")
        return head + "\n" + "\n".join(r[1] for r in rows)

    def items_due(self, round_no: int) -> list:
        """Hot items every round; cold items every `cold_every` rounds, spread over the rounds
        (by a hash of the name) so each round costs about the same number of requests."""
        every = max(1, int(self.cfg["polling"].get("cold_every", 1)))
        items = self.active_items()
        if every == 1 or getattr(self, "force_all", False):
            return items
        return [i for i in items
                if self.is_hot(i) or (round_no + zlib.crc32(i.name.encode())) % every == 0]

    def due_for_rescan(self) -> bool:
        if any(not self.db.get_state(f"snapshot_done:{i.name}") for i in self.active_items()):
            return False  # first run: the snapshot comes first and counts as today's rescan
        hour = self.cfg["polling"].get("daily_rescan_hour", 4)
        today = datetime.now().date().isoformat()
        return datetime.now().hour >= hour and self.db.get_state("last_rescan") != today

    # ------------------------------------------------------------------ telegram commands
    def prices_text(self, name: str | None = None, compact: bool = False) -> str:
        items = [self.find_item(name)] if name else self.items
        items = [i for i in items if i]
        if not items:
            return f"No item called '{esc(name)}'. Try /list"
        out = ["<i>Expected private sale price (dealers excluded)</i>"]
        for it in items:
            rows = self.db.all_prices(it.name)
            paused = " (paused)" if (not it.enabled or it.name in self.db.paused()) else ""
            cap = f" (max €{it.max_value:.0f})" if it.max_value is not None else ""
            out.append(f"<b>{esc(it.name)}</b>{cap}{paused}")
            if not rows:
                out.append("  no data yet")
                continue
            for r in rows:
                if compact and r["bucket"] != "all":
                    continue
                est = f"€{r['estimate']:.0f}" if r["estimate"] is not None else "–"
                med = f"€{r['median']:.0f}" if r["median"] is not None else "–"
                seed = f"€{r['seed']:.0f} {r['seed_source']}" if r["seed"] is not None else "–"
                out.append(f"  {esc(r['bucket'])}: <b>{est}</b> (median {med}, n={r['n']}, seed {seed})")
        return "\n".join(out)

    def movers_text(self) -> str:
        rows = []
        for it in self.items:
            s = self.db.sell_speed(it.name)
            rows.append((s["gone"], it.name, s))
        rows.sort(key=lambda r: -r[0])
        out = ["<b>Sell speed, last 30 days</b> (gone = disappeared from Marktplaats)"]
        for gone, name, s in rows:
            med = s["median_hours"]
            speed = "–" if med is None else (f"{med:.0f}h" if med < 72 else f"{med / 24:.0f}d")
            out.append(f"{esc(name)}: {gone} gone, median {speed} online, {s['active']} active")
        out.append("<i>Note: listings that existed before the first snapshot look slower than they are.</i>")
        return "\n".join(out)

    # ------------------------------------------------------------------ flip tracking
    def flip_command(self, cmd: str, arg: str) -> str:
        """/bought, /cost, /sold, /profit: your real results, to see what actually pays."""
        nums = re.findall(r"(?<![\w/])\d+(?:[.,]\d+)?", arg)
        money = lambda x: float(x.replace(",", "."))  # noqa: E731
        if cmd == "/bought":
            m = re.search(r"\b(m\d{6,})\b", arg)
            if not m or not nums:
                return "Usage: /bought m2471350016 120   (listing id or link, then what you paid)"
            row = self.db.find_listing(m.group(1))
            price = money(nums[-1])
            est = None
            if row:
                deal = json.loads(row["deal"]) if row["deal"] else {}
                est = deal.get("value")
                if est is None:
                    it = self.find_item(row["item"])
                    if it:
                        lst = self._row_listing(row, images=False)
                        val = pricing.value_listing(self.db, it, self._analyse(lst, it), self.cfg)
                        est = round(val.market_value) if val else None
            fid = self.db.add_flip(listing_id=m.group(1), item=row["item"] if row else None,
                                   title=row["title"] if row else None, url=row["url"] if row else None,
                                   bought_price=price, est_value=est)
            return (f"✅ Flip #{fid}: bought {esc(row['title'] if row else m.group(1))} for €{price:.0f}"
                    + (f", bot's value ≈ €{est:.0f}" if est else "")
                    + f"\nAdd costs with /cost {fid} 25 fuel, log the sale with /sold {fid} 250")
        if cmd in ("/cost", "/sold"):
            if len(nums) < 2:
                return f"Usage: {cmd} FLIP# amount" + (" [note]" if cmd == "/cost" else "")
            fid, amount = int(nums[0]), money(nums[1])
            f = self.db.get_flip(fid)
            if not f:
                return f"No flip #{fid}. /profit lists them."
            if cmd == "/cost":
                note = re.sub(r"^\s*\d+\s+\d+(?:[.,]\d+)?\s*", "", arg)
                self.db.add_flip_cost(fid, amount, note)
                return f"Added €{amount:.0f} costs to flip #{fid}"
            self.db.sell_flip(fid, amount)
            f = self.db.get_flip(fid)
            profit = f["sold_price"] - f["bought_price"] - (f["extra_costs"] or 0)
            return f"💰 Flip #{fid} sold for €{amount:.0f}: profit <b>€{profit:.0f}</b>"
        return self.profit_text()

    def profit_text(self) -> str:
        flips = self.db.flips()
        if not flips:
            return "No flips logged yet. After buying something: /bought ID-or-link price"
        out, sold, open_ = ["<b>Your flips</b>"], [], []
        for f in flips:
            cost = f["bought_price"] + (f["extra_costs"] or 0)
            name = esc((f["title"] or f["listing_id"] or "?")[:40])
            if f["sold_price"] is None:
                open_.append(f)
                days = (datetime.now() - datetime.fromisoformat(f["bought_at"])).days
                out.append(f"#{f['id']} ⏳ {name}: in €{cost:.0f}, holding {days} d"
                           + (f", est. €{f['est_value']:.0f}" if f["est_value"] else ""))
            else:
                sold.append(f)
                p = f["sold_price"] - cost
                days = (datetime.fromisoformat(f["sold_at"]) - datetime.fromisoformat(f["bought_at"])).days
                out.append(f"#{f['id']} ✅ {name}: €{cost:.0f} → €{f['sold_price']:.0f} = <b>€{p:+.0f}</b> in {days} d")
        if sold:
            invested = sum(f["bought_price"] + (f["extra_costs"] or 0) for f in sold)
            profit = sum(f["sold_price"] for f in sold) - invested
            out += ["", f"Sold {len(sold)}: profit <b>€{profit:.0f}</b>, ROI {profit / invested:.0%}"
                    if invested else f"Sold {len(sold)}"]
            est = [f["sold_price"] / f["est_value"] for f in sold if f["est_value"]]
            if est:
                out.append(f"Sale price vs bot's estimate: {mean(est):.0%} on average"
                           + ("  (estimates too high: lower pricing.asking_to_sold)" if mean(est) < 0.93 else "")
                           + ("  (estimates too low: you can bid higher)" if mean(est) > 1.07 else ""))
        if open_:
            out.append(f"Open: {len(open_)}, €{sum(f['bought_price'] + (f['extra_costs'] or 0) for f in open_):.0f} tied up")
        return "\n".join(out)

    def handle_command(self, text: str) -> str:
        parts = text.strip().split(maxsplit=1)
        cmd = parts[0].split("@")[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        if cmd in ("/start", "/help"):
            return ("/list – items on the watchlist\n"
                    "/prices [name] – price estimates\n"
                    "/movers – which items sell fastest\n"
                    "/top – best alerted deals that are still online\n"
                    "/deals – every deal online now (incl. ones from before the bot started)\n"
                    "/pause name, /resume name\n"
                    "/scan – run a round now\n"
                    "/status – bot status\n"
                    "/rdw PLATE – RDW lookup\n"
                    "\n<b>Your flips</b>\n"
                    "/bought ID|link price – log a purchase\n"
                    "/cost FLIP# amount [note] – add repair/fuel/transfer costs\n"
                    "/sold FLIP# price – log the sale\n"
                    "/profit – real profit, ROI and how good the estimates were\n"
                    "/hot – which items are polled every round\n"
                    "/gaps – which items sell for more on eBay.de than on Marktplaats")
        if cmd == "/list":
            paused = self.db.paused()
            lines = []
            for i in self.items:
                state = "⏸" if (not i.enabled or i.name in paused) else "✅"
                total, clean = self.db.count_listings(i.name)
                lines.append(f"{state} {esc(i.name)} – max €{i.max_price:.0f}, {total} seen ({clean} clean)")
            return "\n".join(lines) or "Watchlist is empty"
        if cmd == "/prices":
            return self.prices_text(arg or None)
        if cmd == "/movers":
            return self.movers_text()
        if cmd == "/top":
            return self.top_text()
        if cmd == "/deals":
            return self.deals_text()
        if cmd in ("/pause", "/resume"):
            it = self.find_item(arg) if arg else None
            if not it:
                return "Which item? Use the name from /list"
            self.db.set_paused(it.name, cmd == "/pause")
            return f"{'Paused' if cmd == '/pause' else 'Resumed'} {esc(it.name)}"
        if cmd == "/scan":
            self.force_scan = True
            return "Scanning now…"
        if cmd in ("/bought", "/cost", "/sold", "/profit"):
            return self.flip_command(cmd, arg)
        if cmd == "/gaps":
            if arg.lower() == "refresh":
                n = self.refresh_export_prices(force=True, limit=99)
                return f"Refreshed {n} item(s) from eBay.\n\n" + self.gaps_text()
            return self.gaps_text()
        if cmd == "/hot":
            hot = [i.name for i in self.active_items() if self.is_hot(i)]
            cold = [i.name for i in self.active_items() if i.name not in hot]
            every = self.cfg["polling"].get("cold_every", 1)
            return (f"🔥 <b>Every round</b> ({len(hot)}): " + esc(", ".join(hot) or "–")
                    + f"\n🧊 <b>Every {every} rounds</b> ({len(cold)}): " + esc(", ".join(cold) or "–"))
        if cmd == "/status":
            return (f"Items active: {len(self.active_items())}/{len(self.items)}\n"
                    f"Last round: {self.db.get_state('last_round', 'never')}\n"
                    f"Last daily rescan: {self.db.get_state('last_rescan', 'never')}\n"
                    f"AI: {'on (' + self.cfg['ai']['model'] + ')' if self.ai_ok else 'off'}")
        if cmd == "/rdw":
            if not arg:
                return "Usage: /rdw AB-123-C"
            try:
                return esc(rdw.format_result(arg, rdw.lookup(arg)))
            except Exception as e:  # noqa: BLE001
                return f"RDW lookup failed: {esc(e)}"
        return "Unknown command. /help"

    def check_commands(self, timeout: int):
        offset = self.db.get_state("tg_offset")
        for u in self.tg.updates(offset, timeout=timeout):
            self.db.set_state("tg_offset", u["update_id"] + 1)
            msg = u.get("message") or {}
            chat = str((msg.get("chat") or {}).get("id", ""))
            text = msg.get("text") or ""
            if chat != self.tg.chat_id:
                log.warning("Ignoring message from unknown chat %s", chat)
                continue
            if text.startswith("/"):
                self.tg.send(self.handle_command(text))

    # ------------------------------------------------------------------ re-analysis
    RULES_VERSION = 10  # bump when extraction/rules change, so stored listings get re-checked

    def reanalyse(self):
        """Re-run extraction and rules on stored listings (no downloading), then recompute prices."""
        import json as _json
        n = 0
        names = {i.name: i for i in self.items}
        rows = self.db.conn.execute("SELECT * FROM listings").fetchall()
        for r in rows:
            it = names.get(r["item"])
            if it is None:
                continue
            lst = Listing(
                id=r["id"], title=r["title"] or "", description=r["description"] or "",
                price_cents=r["price_cents"], price_type=r["price_type"] or "UNKNOWN",
                url=r["url"] or "", city=r["city"] or "", distance_m=r["distance_m"],
                images=_json.loads(r["images"] or "[]"), attributes=_json.loads(r["attributes"] or "{}"),
                seller=r["seller"] or "",
            )
            ex = self._analyse(lst, it)
            self.db.conn.execute(
                "UPDATE listings SET clean=?, damaged=?, bucket=?, year=?, km=? WHERE id=? AND item=?",
                (int(ex["clean"]), int(ex["damaged"]), ex.get("bucket"), ex.get("year"), ex.get("km"),
                 r["id"], r["item"]),
            )
            n += 1
        self.db.conn.commit()
        pricing.recompute_all(self.db, self.items, self.cfg, load_seed_prices(), set_seed_from_data=False)
        # snapshot seeds were taken with the old rules: replace them with today's medians
        self.db.conn.execute("UPDATE prices SET seed=median, estimate=median WHERE seed_source='snapshot'")
        self.db.conn.commit()
        self.db.set_state("rules_version", self.RULES_VERSION)
        log.info("Re-analysed %d stored listings with the new rules", n)

    # ------------------------------------------------------------------ run
    def run(self):
        if self.db.get_state("rules_version") != self.RULES_VERSION:
            if any(self.db.get_state(f"snapshot_done:{i.name}") for i in self.items):
                # make sure every listing near you is known before alerts start again
                log.info("Catch-up: storing all local listings without alerts")
                pages = self.cfg["polling"].get("snapshot_max_pages", 10)
                for it in self.active_items():
                    self.scan_item(it, pages, alerts=False, radius_km=None)
            self.reanalyse()
            # rules changed: listings that only qualify now should still get their one full alert
            self.db.conn.execute("DELETE FROM state WHERE key LIKE 'backfill_done:%'")
            self.db.conn.commit()
        self.ai_ok = self.cfg["ai"].get("enabled", True) and ai.available(self.cfg)
        log.info("AI check: %s", "on" if self.ai_ok else "off")
        self.tg.send(f"🤖 Marktplaats bot started. {len(self.active_items())} items active. /help")
        if self.cfg.get("alerts", {}).get("alert_existing", True):
            todo = [i for i in self.active_items()
                    if self.db.get_state(f"snapshot_done:{i.name}") and not self.db.get_state(f"backfill_done:{i.name}")]
            resend = not self.db.get_state("resend_done")
            if todo:
                self.backfill(todo, resend_previous=resend)
            self.db.set_state("resend_done", now())
        while True:
            try:
                if self.due_for_rescan():
                    self.daily_rescan()
                self.force_all = getattr(self, "force_scan", False)  # /scan checks every item
                self.poll_round()
            except Exception:  # noqa: BLE001
                log.exception("Round failed")
            interval = self.interval_minutes() * 60
            wait_until = time.monotonic() + interval * random.uniform(0.8, 1.25)
            self.force_scan = False
            while time.monotonic() < wait_until and not self.force_scan:
                remaining = int(wait_until - time.monotonic())
                if self.tg.dry_run:
                    time.sleep(max(1, min(remaining, 30)))
                else:
                    self.check_commands(timeout=max(1, min(remaining, 25)))

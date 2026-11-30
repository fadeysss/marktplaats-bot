"""Main loop: poll, evaluate, alert, handle Telegram commands, daily rescan."""
from __future__ import annotations

import logging
import random
import time
from datetime import datetime, timedelta

from . import ai, offer, pricing, rdw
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
    def __init__(self, cfg: dict, client: Client | None = None, tg: Telegram | None = None):
        self.cfg = cfg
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

        val = pricing.value_listing(self.db, item, ex, self.cfg)
        if val is None:
            return {"status": "skipped:no price estimate yet"}
        deal = pricing.evaluate_deal(listing, item, ex, val, self.cfg)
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
            val = pricing.value_listing(self.db, item, ex, self.cfg) or val
            deal = pricing.evaluate_deal(listing, item, ex, val, self.cfg)
            if not deal.ok:
                return {"status": "skipped:" + deal.why_not}

        # AI condition check
        result = None
        if self.ai_ok and self.cfg["ai"].get("enabled", True):
            log.info("AI check: %s", listing.title)
            result = ai.check_listing(listing, item.type, self.cfg)
            if result:
                if not ex.get("km") and result.get("km_seen"):
                    ex["km"] = int(result["km_seen"])
                    notes.append("km read by AI")
                    val = pricing.value_listing(self.db, item, ex, self.cfg) or val
                    deal = pricing.evaluate_deal(listing, item, ex, val, self.cfg)
                if not ex.get("plate") and result.get("plate_seen"):
                    ex["plate"] = result["plate_seen"].upper()
                if self.cfg["ai"].get("veto", True):
                    structural = [d for d in result.get("damage", []) if STRUCTURAL_RE.search(d.lower())]
                    if not result.get("cosmetic_only", True) and structural:
                        return {"status": "vetoed:AI says not cosmetic: " + ", ".join(structural), "ai": result}
                    if not result.get("cosmetic_only", True):
                        notes.append("AI unsure if damage is only cosmetic, check in person")
                    if result.get("matches_title") is False:
                        return {"status": "vetoed:AI says photos don't match title", "ai": result}
                if not deal.ok:
                    return {"status": "skipped:" + deal.why_not, "ai": result}

        rdw_txt = None
        if item.type == "scooter" and ex.get("plate"):
            rdw_txt = self.rdw_check(ex["plate"], item)

        self.send_alert(listing, item, ex, val, deal, notes, result, rdw_txt, price_drop)
        return {"status": "alerted", "ai": result}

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

    def send_alert(self, listing, item, ex, val, deal, notes, result, rdw_txt, price_drop):
        tier = pricing.deal_tier(deal, val, notes, result, bool(ex.get("dealer")))
        draft = offer.draft(listing, item, ex, self.cfg)
        draft_en = offer.draft_en(listing, item, ex, self.cfg)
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
            + f"  →  value ≈ €{deal.market_value:.0f}",
            f"Repair budget: €{deal.repair:.0f}  ·  profit ≈ <b>€{deal.profit:.0f}</b> ({deal.ratio:.0%} of value)",
            f"<i>Estimate from {esc(val.basis)}</i>",
        ]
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
            "pay": round(deal.price), "ratio": round(deal.ratio, 2)})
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
        for it in self.active_items():
            started = now()
            sent += self.scan_item(it, pages, alerts=True)
            if self.last_scan_ok and getattr(self.client, "last_complete", True):
                # every listing in the radius was fetched, so anything missing is really gone
                radius = it.radius_km or self.cfg["location"]["radius_km"]
                self.db.mark_gone(it.name, started, max_distance_m=int(radius * 1000))
        self.db.set_state("last_round", now())
        log.info("Round done: %d new listing(s) nearby, %d alert(s)", self.new_this_round, sent)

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
                    "/rdw PLATE – RDW lookup")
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
    RULES_VERSION = 9  # bump when extraction/rules change, so stored listings get re-checked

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
                self.poll_round()
            except Exception:  # noqa: BLE001
                log.exception("Round failed")
            interval = self.cfg["polling"].get("interval_minutes", 4) * 60
            wait_until = time.monotonic() + interval * random.uniform(0.8, 1.25)
            self.force_scan = False
            while time.monotonic() < wait_until and not self.force_scan:
                remaining = int(wait_until - time.monotonic())
                if self.tg.dry_run:
                    time.sleep(max(1, min(remaining, 30)))
                else:
                    self.check_commands(timeout=max(1, min(remaining, 25)))

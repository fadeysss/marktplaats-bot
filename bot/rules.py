"""Keyword rules: decide which listings are worth looking at, and which count for price stats."""
from __future__ import annotations

import re

from .extract import has_any, norm

PRICED_TYPES = {"FIXED", "MIN_BID"}  # FAST_BID ("Bieden") has no price; SEE_DESCRIPTION/FREE neither

SCOOTER_REJECT = [
    "loopt niet", "rijdt niet", "motor kapot", "motor defect", "motorschade", "geen compressie",
    "compressie weg", "rookt", "lekt olie", "olielek", "overhaul nodig", "toe aan overhaul",
    "toe aan een overhaul", "revisie nodig", "toe aan revisie", "toe aan een revisie",
    "moet gereviseerd",
    "zuiger vast", "vastgelopen", "koppeling kapot", "voor onderdelen", "voor de onderdelen",
    "sloop", "in onderdelen", "als onderdelen", "voor parts", "geen papieren", "zonder papieren", "geen kenteken", "zonder kenteken",
    "kentekenbewijs kwijt", "papieren kwijt", "frame krom", "voorvork krom", "vork krom",
    "frame gescheurd", "frame gebroken", "ingeleverd", "geschorst",
    "frame zonder", "zonder motor", "zonder blok", "zonder motorblok", "los frame", "alleen frame",
    "alleen het frame", "kaal frame", "rolling chassis", "motorblok ontbreekt",
]
SCOOTER_RUNS = [
    "rijdt goed", "rijdt prima", "rijdt perfect", "rijdt top", "rijdt nog goed",
    "loopt goed", "loopt prima", "loopt perfect", "loopt als een zonnetje", "loopt top",
    "start goed", "start direct", "start makkelijk", "start in 1x", "start meteen",
    "technisch goed", "technisch in orde", "technisch perfect", "technisch prima",
    "rijd goed", "rijd perfect", "rijd prima", "rijdt super", "rijdt nog prima", "rijdt als een zonnetje",
    "start zowel", "start elektrisch", "start electrisch", "start op de knop", "start altijd",
    "loopt ongeveer", "loopt nog goed", "loopt nog prima", "werkt alles", "alles werkt",
    "verder prima", "technisch prima in orde",
    "motorisch goed", "motorisch in orde", "rijdt en remt",
]
SCOOTER_NOSTART = ["start niet", "wil niet starten", "slaat niet aan"]
SCOOTER_BATTERY = ["accu leeg", "accu op", "accu kapot", "accu vervangen", "nieuwe accu nodig", "accu is leeg"]

MONITOR_REJECT = [
    "strepen", "streep", "lijnen in beeld", "lijn in beeld", "lijnen op", "geen beeld",
    "dode pixel", "dead pixel", "pixel defect", "barst", "gebarsten", "scherm kapot",
    "kapot scherm", "inbranding", "burn-in", "burn in", "flikkert", "flikkeren",
    "geen voeding", "gaat niet aan", "defect", "voor onderdelen", "zonder voet",
]

ELECTRONICS_REJECT = [
    "defect", "kapot", "werkt niet", "doet het niet", "gaat niet aan", "geen beeld",
    "voor onderdelen", "icloud", "activation lock", "geblokkeerd", "gebarsten",
    "barst", "scherm kapot", "waterschade", "lege doos", "alleen doos", "alleen de doos",
    "replica", "namaak", "banned", "verbannen", "drift", "controller drift",
]

# repairs you're OK doing yourself: label from SCOOTER_REJECT_RE -> euros added to the repair budget
# (set from config.yaml -> repairs)
ALLOWED_REPAIRS: dict[str, float] = {}

UNTESTED = ["niet getest", "ongetest", "weet niet of", "weet ik niet of", "onbekend of",
            "don't know if", "dont know if", "not tested", "untested", "zonder garantie op werking"]

# phrases that contain a reject word but mean the opposite
NEGATIONS = [
    "rookt niet", "rookt geen", "geen olielek", "lekt geen olie", "lekt niet", "niet defect",
    "geen defect", "geen defecten", "geen strepen", "geen dode pixels", "geen dead pixels",
    "geen inbranding", "geen burn-in", "geen burn in", "flikkert niet", "geen barst",
    "geen barsten", "papieren aanwezig", "kenteken aanwezig", "niet kapot", "nooit kapot",
    "geen drift", "zonder drift", "geen waterschade", "niet locked", "niet geblokkeerd",
    "geen icloud", "icloud vrij", "icloud-vrij", "geen nep",
    "loopt niet te hard", "loopt niet harder", "rijdt niet harder", "rijdt niet te hard",
    "loopt niet meer dan", "rijdt niet meer dan",
]


def _rule_text(text: str) -> str:
    t = norm(text)
    for n in NEGATIONS:
        t = t.replace(n, " ")
    return t


def category_ok(listing, item) -> bool:
    """item.category entries match the last part of the category path exactly,
    or as a prefix when they end with '*' (e.g. 'scooters-*')."""
    if not item.category:
        return True
    cat = listing.category_path.rsplit("/", 1)[-1]
    if not cat:
        return True  # unknown category: let the other rules decide
    for c in item.category:
        if c.endswith("*") and cat.startswith(c[:-1]):
            return True
        if cat == c:
            return True
    return False


def basic_checks(listing, item, ex) -> list[str]:
    """Problems that make a listing useless both for alerts and for stats."""
    reasons = []
    if not category_ok(listing, item):
        reasons.append(f"wrong category ({listing.category_path.rsplit('/', 1)[-1]})")
    title = norm(listing.title)
    if item.match and not any(m in title for m in item.match):
        reasons.append("title doesn't match model")
    if item.require and not re.search(item.require, title):
        reasons.append(f"title doesn't match required pattern ({item.require})")
    hit = [w for w in item.exclude if w in title]
    if hit:
        reasons.append("excluded word in title: " + ", ".join(hit))
    if listing.price is None or listing.price_type not in PRICED_TYPES or listing.price <= 0:
        reasons.append(f"no usable price ({listing.price_type})")
    elif listing.price < item.min_price:
        reasons.append(f"price below min ({listing.price:.0f})")
    if ex.get("wanted_ad"):
        reasons.append("wanted ad")
    if ex.get("parts"):
        reasons.append("parts listing")
    return reasons


# patterns that catch phrasing the plain word lists miss
SCOOTER_REJECT_RE = [
    (re.compile(r"\b(?:loopt|rijdt|draait)\s+(?:\w+\s+){0,2}niet\b(?!\s+(?:meer\s+)?(?:te\s+)?hard)"), "doesn't run"),
    (re.compile(r"\b(?:loopt|draait)\s+(?:niet\s+)?(?:slecht|onregelmatig|niet lekker|niet goed)"), "runs badly"),
    (re.compile(r"(?:andere|nieuwe)\s+carburateur|carburateur\s+(?:moet|is\s+kapot|vervangen)"), "needs carburettor"),
    (re.compile(r"(?:aandrijf)?riem\s+(?:moet|dient)|(?:moet|dient)\s+(?:\w+\s+){0,3}(?:riem|variateur|koppeling)"), "needs drivetrain work"),
    (re.compile(r"oorzaak\s+(?:is\s+)?onbekend|weet niet wat (?:er\s+)?(?:mis|kapot)"), "unknown fault"),
]
SCOOTER_TUNED_RE = re.compile(r"\b(?:7\d|8\d)\s*cc\b|malossi|polini|airsal|loopt\s+(?:5\d|6\d|7\d)")


def type_checks(listing, item, ex) -> tuple[list[str], list[str]]:
    """(reject_reasons, notes) from the type-specific keyword rules."""
    text = _rule_text(listing.text)
    reasons, notes = [], []
    if item.type == "scooter":
        bad = has_any(text, SCOOTER_REJECT)
        if bad:
            reasons.append("reject words: " + ", ".join(bad))
        for rx, label in SCOOTER_REJECT_RE:
            if rx.search(text):
                if label in ALLOWED_REPAIRS:  # a fix you're willing to do: costs money, not a reject
                    ex["extra_repair"] = ex.get("extra_repair", 0) + ALLOWED_REPAIRS[label]
                    notes.append(f"{label} (≈€{ALLOWED_REPAIRS[label]:.0f} added to repair budget)")
                else:
                    reasons.append(label)
        if SCOOTER_TUNED_RE.search(text):
            ex["tuned"] = True
        nostart = has_any(text, SCOOTER_NOSTART)
        if nostart:
            if has_any(text, SCOOTER_BATTERY):
                notes.append("doesn't start, but says battery is flat")
            else:
                reasons.append("doesn't start (no battery mention)")
        runs = has_any(text, SCOOTER_RUNS)
        if not runs and not nostart:
            notes.append("doesn't say it runs, ask for a video")
        if ex.get("tuned"):
            notes.append("tuned (opgevoerd)")
    elif item.type == "monitor":
        bad = has_any(text, MONITOR_REJECT)
        if bad:
            reasons.append("reject words: " + ", ".join(bad))
        if not ex.get("spec_ok", True):
            reasons.append("specs don't match: " + ", ".join(ex.get("spec_notes", [])))
        else:
            notes.extend(ex.get("spec_notes", []))
    elif item.type == "electronics":
        bad = has_any(text, ELECTRONICS_REJECT)
        if bad:
            reasons.append("reject words: " + ", ".join(bad))
    if item.type in ("electronics", "monitor") and has_any(text, UNTESTED):
        notes.append("untested / seller doesn't know if it works")
    return reasons, notes


def is_clean_for_stats(listing, item, ex) -> bool:
    """Listings that represent the normal resale price: no damage, no defects, real price."""
    if basic_checks(listing, item, ex):
        return False
    reasons, _ = type_checks(listing, item, ex)
    if reasons or ex.get("damaged") or ex.get("dealer"):
        return False  # dealers ask more than you can get selling privately
    # very expensive listings still count (that's the market), but drop absurd ones
    if listing.price > item.max_price * 3:
        return False
    return True


def alert_checks(listing, item, ex) -> tuple[list[str], list[str]]:
    reasons = basic_checks(listing, item, ex)
    if listing.price is not None and listing.price > item.max_price:
        reasons.append(f"above max price ({listing.price:.0f} > {item.max_price:.0f})")
    r2, notes = type_checks(listing, item, ex)
    if ex.get("dealer"):
        notes.append("probably a dealer")
    return reasons + r2, notes

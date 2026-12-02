"""Pull structured info out of listing titles, descriptions and attributes."""
from __future__ import annotations

import re
from datetime import date

THIS_YEAR = date.today().year

DAMAGE_WORDS = [
    "valschade", "schade", "kappen kapot", "kap kapot", "kappen gebroken", "kap gebroken",
    "plaatwerk", "beschadigd", "ongeluk", "gevallen", "omgevallen", "kuip kapot",
    "gebroken kap", "barst in", "val schade",
]

WANTED_WORDS = ["gezocht", "gevraagd", "ik zoek", "zoek ", "zoekende", "inkoop", "wij kopen", "te koop gevraagd"]

PARTS_TITLE_WORDS = [
    "onderdelen", "onderdeel", "uitlaat", "cilinderkit", "cilinder", "spiegels", "spiegel",
    "velgen", "velg", "helm", "koplamp", "achterlicht", "variateur", "carburateur",
    "kuipdelen", "kappenset", "kappen set", "windscherm", "topkoffer", "dashboard",
]
# a parts word right after one of these is an extra, not the thing being sold ("incl helm")
_EXTRA_BEFORE = ("met", "incl", "incl.", "inclusief", "+", "en", "nieuwe", "nieuw", "plus", "&")

# phrases that mention damage words but mean the opposite
NEGATED_DAMAGE = [
    "geen schade", "zonder schade", "schadevrij", "geen valschade", "zonder valschade",
    "geen krassen", "zonder krassen", "geen kras", "nooit gevallen", "niet gevallen",
    "geen beschadiging", "onbeschadigd", "geen ongeluk",
]

ATTR_YEAR_KEYS = ("constructionYear", "bouwjaar", "year", "buildYear")
ATTR_KM_KEYS = ("mileage", "kilometerstand", "km", "odometer")


def norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").lower())


def has_any(text: str, words) -> list[str]:
    t = norm(text)
    return [w for w in words if w in t]


_NEG_DAMAGE_RE = re.compile(r"(?:schade|kras)[\w\s\-&]{0,15}?vrij|zonder (?:schade|krassen|deuken)[\w\s,&]{0,25}")


def damage_words(text: str) -> list[str]:
    t = norm(text)
    t = _NEG_DAMAGE_RE.sub(" ", t)  # "schade- en krasvrij", "zonder schade en krassen"
    for neg in NEGATED_DAMAGE:
        t = t.replace(neg, " ")
    return [w for w in DAMAGE_WORDS if w in t]


def is_parts_title(title: str) -> bool:
    tokens = norm(title).split()
    for i, tok in enumerate(tokens):
        for w in PARTS_TITLE_WORDS:
            if " " in w:
                continue
            if tok.strip(",.!()") == w and not (i > 0 and tokens[i - 1] in _EXTRA_BEFORE):
                return True
    t = norm(title)
    return any(w in t for w in PARTS_TITLE_WORDS if " " in w)


def _attr(attrs: dict, keys) -> str | None:
    low = {k.lower(): v for k, v in (attrs or {}).items()}
    for k in keys:
        v = low.get(k.lower())
        if v not in (None, ""):
            return v
    return None


def _to_int(num: str) -> int | None:
    digits = re.sub(r"[^\d]", "", num)
    return int(digits) if digits else None


# ---------- year ----------
def extract_year(text: str, attrs: dict | None = None) -> int | None:
    v = _attr(attrs or {}, ATTR_YEAR_KEYS)
    if v:
        m = re.search(r"(19[89]\d|20\d\d)", str(v))
        if m:
            return int(m.group(1))
    t = norm(text)
    patterns = [
        r"bouwjaar\s*[:\-]?\s*(19[89]\d|20\d\d)",
        r"\bbj\.?\s*[:\-]?\s*(19[89]\d|20\d\d)",
        r"\bbj\.?\s*'?(\d\d)\b",
        r"\b(?:uit|van|model|jaar)\s+(19[89]\d|20\d\d)\b",
        r"\b(20[0-3]\d)\b",
    ]
    for p in patterns:
        m = re.search(p, t)
        if m:
            y = int(m.group(1))
            if y < 100:
                y += 2000 if y <= THIS_YEAR % 100 else 1900
            if 1985 <= y <= THIS_YEAR:
                return y
    return None


# ---------- km ----------
_SPEED_AFTER = re.compile(r"^\s*(?:/|p/|per\s*uur|p\.u|pu\b|u\b|h\b)")


def extract_km(text: str, attrs: dict | None = None) -> int | None:
    v = _attr(attrs or {}, ATTR_KM_KEYS)
    if v:
        n = _to_int(str(v))
        if n is not None and 0 <= n < 300_000:
            return n
    t = norm(text)

    # "12k km", "12.5k km"
    m = re.search(r"(\d{1,3}(?:[.,]\d)?)\s*k\s*(?:km|kilometer)", t)
    if m:
        return int(float(m.group(1).replace(",", ".")) * 1000)

    # "km stand: 12.345" / "kilometerstand 12345" / "tellerstand 12345"
    m = re.search(r"(?:km[\s\-]?stand|kilometerstand|tellerstand|teller)\s*[:\-]?\s*(?:van\s*)?(\d{1,3}(?:[.,]\d{3})+|\d{1,6})", t)
    if m:
        n = _to_int(m.group(1))
        if n is not None and n < 300_000:
            return n

    # "12.345 km" (but not "25 km/h", "45 km/u", "3 km afstand")
    for m in re.finditer(r"(\d{1,3}(?:[.,]\d{3})+|\d{1,6})\s*(?:km|kilometer)(?:s)?\b", t):
        after = t[m.end():m.end() + 12]
        if _SPEED_AFTER.match(after) or after.strip().startswith(("afstand", "verderop", "van ", "rijden")):
            continue
        n = _to_int(m.group(1))
        if n is None or n in (25, 45) or n >= 300_000:
            continue
        if n < 50:  # "5 km" is more likely a distance than an odometer
            continue
        return n
    return None


# ---------- plate ----------
def extract_plate_color(text: str) -> str | None:
    t = norm(text)
    if re.search(r"blauw[e]?\s*(?:kenteken|plaat)|snorfiets|snor\b|25\s*km", t):
        return "blue"
    if re.search(r"ge[el]{1,2}e?\s*(?:kenteken|plaat)|bromfiets|brommer|45\s*km", t):
        return "yellow"
    return None


def is_tuned(text: str) -> bool:
    return bool(has_any(text, ["opgevoerd", "70cc", "70 cc", "sportkit", "tuning", "getuned"]))


_PLATE_RE = re.compile(r"\b([A-Z0-9]{1,3}-[A-Z0-9]{2,3}-[A-Z0-9]{1,3})\b")


def extract_plate_number(text: str) -> str | None:
    for m in _PLATE_RE.finditer((text or "").upper()):
        p = m.group(1)
        if re.search(r"[A-Z]", p) and re.search(r"\d", p) and len(p.replace("-", "")) == 6:
            return p
    return None


# ---------- monitors ----------
def extract_monitor_specs(text: str) -> dict:
    t = norm(text).replace("”", '"').replace("''", '"')
    out: dict = {}
    m = re.search(r"\b(\d{2}(?:[.,]\d)?)\s*(?:\"|inch\b|-inch\b|in\b|duim\b)", t)
    if m:
        out["size"] = float(m.group(1).replace(",", "."))
    if re.search(r"3840\s*[x×]\s*2160|\b4k\b|\buhd\b|2160p", t):
        out["resolution"] = "4k"
    elif re.search(r"3440\s*[x×]\s*1440|\buwqhd\b", t):
        out["resolution"] = "uw1440"
    elif re.search(r"2560\s*[x×]\s*1080|\buw-?fhd\b", t) or (
            re.search(r"ultra\s*-?\s*wide", t) and re.search(r"1080|full\s*hd|\bfhd\b", t)):
        # 2560x1080 ultrawides are a cheaper class: don't value them as 3440x1440
        out["resolution"] = "uw1080"
    elif re.search(r"ultra\s*-?\s*wide", t):
        out["resolution"] = "uw1440"
    elif re.search(r"2560\s*[x×]\s*1440|1440p|\bw?qhd\b|\b2k\b", t):
        out["resolution"] = "1440p"
    elif re.search(r"1920\s*[x×]\s*1080|1080p|\bfull\s*hd\b|\bfhd\b", t):
        out["resolution"] = "1080p"
    hz = [int(x) for x in re.findall(r"\b(\d{2,3})\s*hz\b", t)]
    if hz:
        out["hz"] = max(hz)
    return out


def monitor_matches(specs: dict, wanted: dict) -> tuple[bool, list[str]]:
    """Returns (ok, notes). Missing size/resolution = no match; missing Hz = ok with a note."""
    notes = []
    sizes = wanted.get("size") or []
    if sizes:
        if "size" not in specs:
            return False, ["size not stated"]
        if not any(abs(specs["size"] - float(s)) <= 0.3 for s in sizes):
            return False, [f"size {specs['size']}\""]
    if wanted.get("resolution"):
        if specs.get("resolution") != wanted["resolution"]:
            return False, [f"resolution {specs.get('resolution', 'unknown')}"]
    if wanted.get("min_hz"):
        if "hz" not in specs:
            notes.append("refresh rate not stated")
        elif specs["hz"] < wanted["min_hz"]:
            return False, [f"{specs['hz']}Hz"]
    return True, notes


# ---------- buckets ----------
def year_bucket(year: int | None, width: int) -> str:
    if not year:
        return "unknown-year"
    start = year - (year - 2000) % width
    return f"{start}-{start + width - 1}"


# one of these is enough to call it a dealer
DEALER_STRONG = [
    "showroom", "bovag", "inruil mogelijk", "inruil is mogelijk", "financiering", "in3",
    "betaal met", "achteraf betalen", "afleverklaar", "incl. garantie", "inclusief garantie",
    "maanden garantie", "mnd garantie", "jaar garantie", "garantie", "openingstijden",
    "incl. btw", "excl. btw", "scooterhandel", "scootershop", "webshop", "bezoek onze",
]
# two of these are needed
DEALER_WEAK = ["occasion", "onze winkel", "onze website", "bezorgen mogelijk", "afhalen in de winkel",
               "nieuw binnen", "binnengekomen", "nu in de", "inruil"]
_NO_GUARANTEE = re.compile(
    r"(?:geen|zonder|niet)\s+(?:enige\s+)?garantie|garantie\s+(?:is\s+)?(?:niet|geen)"
    r"|garantie\s+tot\s+(?:aan\s+)?(?:het|de)\s+(?:hek|deur|stoep|poort)"
)
PARTS_CATEGORY_WORDS = ["onderdelen", "accessoires", "toebehoren", "kleding", "helmen"]


def is_parts(listing) -> bool:
    """The category in the URL is the most reliable signal; the title is only a fallback."""
    cat = listing.category_path
    if cat:
        return any(w in cat for w in PARTS_CATEGORY_WORDS)
    return is_parts_title(listing.title)


def is_dealer(listing) -> bool:
    info = listing.seller_info or {}
    for key in ("isBusiness", "isProfessional", "professional", "showWebsiteUrl"):
        if info.get(key) is True:
            return True
    if (listing.raw or {}).get("priorityProduct") not in (None, "", "NONE"):
        # paid promotion: almost always a business
        return True
    t = _NO_GUARANTEE.sub(" ", norm(listing.text))
    if any(re.search(r"(?<![a-z0-9])" + re.escape(w) + r"(?![a-z0-9])", t) for w in DEALER_STRONG):
        return True
    weak = sum(1 for w in DEALER_WEAK if w in t)
    # dealer-style prices: 1349, 899, 1295 ...
    if listing.price and listing.price >= 400 and int(listing.price) % 100 in (49, 95, 99):
        weak += 1
    return weak >= 2


def extract_all(listing, item, cfg) -> dict:
    """Everything the rest of the bot needs to know about one listing."""
    text = listing.text
    ex: dict = {
        "damage_words": damage_words(text),
        "wanted_ad": bool(has_any(listing.title + " ", WANTED_WORDS)),
        "parts": is_parts(listing),
        "dealer": is_dealer(listing),
    }
    ex["damaged"] = bool(ex["damage_words"])
    if item.type == "scooter":
        ex["year"] = extract_year(text, listing.attributes)
        ex["km"] = extract_km(text, listing.attributes)
        ex["plate_color"] = extract_plate_color(text)
        ex["tuned"] = is_tuned(text)
        ex["plate"] = extract_plate_number(text)
        ex["bucket"] = year_bucket(ex["year"], cfg["pricing"].get("scooter_year_bucket", 3))
    elif item.type == "monitor":
        ex["specs"] = extract_monitor_specs(text)
        ex["spec_ok"], ex["spec_notes"] = monitor_matches(ex["specs"], item.specs or {})
        ex["bucket"] = "all"
    else:
        ex["bucket"] = "all"
    return ex

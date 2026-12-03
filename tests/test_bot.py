"""Offline tests with fake Marktplaats data. Run: python -m pytest -q"""
import copy

import pytest

from bot import pricing
from bot.config import Item, load_config
from bot.extract import extract_all, extract_km, extract_monitor_specs, extract_year, extract_plate_color, is_parts_title, damage_words
from bot.marktplaats import parse_listing
from bot.rules import alert_checks, is_clean_for_stats
from bot.watcher import Bot


def raw(id_, title, price, desc="", attrs=None, ptype="FIXED"):
    return {
        "itemId": id_,
        "title": title,
        "description": desc,
        "priceInfo": {"priceCents": int(price * 100), "priceType": ptype},
        "location": {"cityName": "Enschede", "distanceMeters": 3200},
        "date": "2026-11-30T10:00:00Z",
        "vipUrl": f"/v/motoren/scooters/{id_}-x",
        "pictures": [{"extraExtraLargeUrl": f"//images.example/{id_}.jpg"}],
        "attributes": [{"key": k, "value": v} for k, v in (attrs or {}).items()],
        "categoryId": 123,
    }


FIDDLE = Item.from_dict({"name": "Sym Fiddle", "type": "scooter", "query": "sym fiddle",
                         "match": ["fiddle"], "min_price": 150, "max_price": 1200})
MON27 = Item.from_dict({"name": "Monitor 27 1440p 144Hz", "type": "monitor", "query": "x",
                        "match": ["monitor", "scherm"], "min_price": 60, "max_price": 250,
                        "specs": {"size": [27], "resolution": "1440p", "min_hz": 144}})


@pytest.fixture
def cfg(tmp_path):
    c = load_config()
    c = copy.deepcopy(c)
    c["database"] = str(tmp_path / "t.db")
    c["dry_run"] = True
    c["telegram_token"] = ""
    c["ai"]["enabled"] = False
    c["polling"]["cold_every"] = 1  # scan every item every round unless a test says otherwise
    c["export"]["enabled"] = False  # no eBay calls unless a test sets a fake client
    return c


# ---------------- extraction ----------------
def test_parse_listing():
    lst = parse_listing(raw("m1", "Sym Fiddle 2", 650, attrs={"constructionYear": "2017", "mileage": "12.345"}))
    assert lst.price == 650 and lst.url.startswith("https://www.marktplaats.nl/v/")
    assert lst.images == ["https://images.example/m1.jpg"]
    assert lst.attributes["mileage"] == "12.345"


@pytest.mark.parametrize("text,expected", [
    ("Sym fiddle bouwjaar 2016", 2016),
    ("bj 2019 rijdt goed", 2019),
    ("sym mio uit 2014", 2014),
    ("bj '18", 2018),
    ("geen jaartal", None),
])
def test_year(text, expected):
    assert extract_year(text) == expected


@pytest.mark.parametrize("text,expected", [
    ("km stand 12.345", 12345),
    ("kilometerstand: 8500", 8500),
    ("heeft 15.000 km gereden", 15000),
    ("12k km op de teller", 12000),
    ("blauw kenteken 25 km/h, 7.800 km", 7800),
    ("45 km/u geel kenteken", None),
    ("woon op 5 km van station", None),
])
def test_km(text, expected):
    assert extract_km(text) == expected


def test_km_from_attributes():
    assert extract_km("", {"mileage": "21.000"}) == 21000


def test_plate_color():
    assert extract_plate_color("blauw kenteken") == "blue"
    assert extract_plate_color("snorfiets") == "blue"
    assert extract_plate_color("gele kenteken") == "yellow"


def test_negated_damage():
    assert damage_words("geen schade, nooit gevallen") == []
    assert damage_words("valschade aan de kappen") != []


def test_parts_title():
    assert is_parts_title("Sym fiddle uitlaat")
    assert not is_parts_title("Sym fiddle 2 met helm")
    assert not is_parts_title("Sym Fiddle 3 incl topkoffer")


def test_monitor_specs():
    s = extract_monitor_specs('Dell 27" S2721DGF 2560x1440 165Hz')
    assert s == {"size": 27.0, "resolution": "1440p", "hz": 165}
    s = extract_monitor_specs("LG 24 inch full hd 144 hz")
    assert s == {"size": 24.0, "resolution": "1080p", "hz": 144}


# ---------------- rules ----------------
def ex_for(lst, item, cfg):
    return extract_all(lst, item, cfg)


def test_rules_scooter(cfg):
    ok = parse_listing(raw("a", "Sym Fiddle 2 valschade", 300, "kappen kapot, rijdt goed"))
    ex = ex_for(ok, FIDDLE, cfg)
    reasons, _ = alert_checks(ok, FIDDLE, ex)
    assert reasons == [] and ex["damaged"]
    assert not is_clean_for_stats(ok, FIDDLE, ex)  # damaged -> not in price stats

    engine = parse_listing(raw("b", "Sym Fiddle 2", 300, "motor kapot, geen compressie"))
    assert alert_checks(engine, FIDDLE, ex_for(engine, FIDDLE, cfg))[0]

    battery = parse_listing(raw("c", "Sym Fiddle 2", 300, "start niet, accu leeg"))
    reasons, notes = alert_checks(battery, FIDDLE, ex_for(battery, FIDDLE, cfg))
    assert reasons == [] and any("battery" in n for n in notes)

    damaged_silent = parse_listing(raw("d", "Sym Fiddle 2 schade", 300, "kappen kapot"))
    reasons, notes = alert_checks(damaged_silent, FIDDLE, ex_for(damaged_silent, FIDDLE, cfg))
    assert reasons == [] and any("ask for a video" in n for n in notes)

    nosmoke = parse_listing(raw("e", "Sym Fiddle 2", 700, "rookt niet, rijdt goed"))
    assert alert_checks(nosmoke, FIDDLE, ex_for(nosmoke, FIDDLE, cfg))[0] == []

    wanted = parse_listing(raw("f", "Gezocht sym fiddle", 500))
    assert alert_checks(wanted, FIDDLE, ex_for(wanted, FIDDLE, cfg))[0]


def test_rules_monitor(cfg):
    good = parse_listing(raw("m", 'Monitor 27" 1440p 144hz', 120, "werkt perfect"))
    assert alert_checks(good, MON27, ex_for(good, MON27, cfg))[0] == []
    wrong = parse_listing(raw("n", 'Monitor 24" 1080p 144hz', 80))
    assert alert_checks(wrong, MON27, ex_for(wrong, MON27, cfg))[0]
    broken = parse_listing(raw("o", 'Monitor 27" 1440p 144hz', 50, "strepen in beeld"))
    assert alert_checks(broken, MON27, ex_for(broken, MON27, cfg))[0]


# ---------------- pricing ----------------
def test_blend():
    assert pricing.blend(1000, None, 0, 10) == 1000
    assert pricing.blend(1000, 800, 10, 10) == 900
    assert pricing.blend(None, 800, 3, 10) == 800


def test_trimmed_median():
    assert pricing.trimmed_median([1, 500, 600, 700, 800, 900, 5000, 600, 650, 700], 0.1) == 675


def test_km_multiplier(cfg):
    assert pricing.km_multiplier(3000, cfg) == 1.05
    assert pricing.km_multiplier(20000, cfg) == 0.90
    assert pricing.km_multiplier(None, cfg) == 1.0


# ---------------- full flow ----------------
class FakeClient:
    def __init__(self, pages):
        self.pages = pages

    def search(self, query, pages=1, radius_km=None):
        return [parse_listing(d) for d in self.pages.get(query, [])]

    def full_description(self, listing):
        return listing.description


class CaptureTG:
    dry_run = True
    chat_id = "1"

    def __init__(self):
        self.sent = []

    def send(self, text, buttons=None, chat_id=None, silent=False):
        self.sent.append(text)
        return {"message_id": len(self.sent)}

    def send_photos(self, urls, limit=4, silent=False):
        pass

    def pin(self, message):
        self.pinned = getattr(self, "pinned", []) + [message]

    def updates(self, offset, timeout=20):
        return []


def market(n=12):
    out = []
    for i in range(n):
        y = 2017 + (i % 3)
        out.append(raw(f"mk{i}", f"Sym Fiddle 2 {y}", 800 + (i % 5) * 50,
                       f"bouwjaar {y}, rijdt goed, km stand {8000 + i * 1000}"))
    return out


def test_snapshot_then_alert(cfg, monkeypatch):
    monkeypatch.setattr("bot.watcher.load_watchlist", lambda: [FIDDLE])
    monkeypatch.setattr("bot.watcher.load_seed_prices", lambda: {})
    data = {"sym fiddle": market()}
    tg = CaptureTG()
    bot = Bot(cfg, client=FakeClient(data), tg=tg)

    bot.poll_round()  # first round -> snapshot, no alerts
    assert tg.sent == []
    allrow = bot.db.get_price("Sym Fiddle", "all")
    assert allrow["seed_source"] == "snapshot" and 740 <= allrow["estimate"] <= 800  # 875 asking x 0.88

    # a crashed but running Fiddle shows up cheap
    data["sym fiddle"] = [raw("deal1", "Sym Fiddle 2 2018 valschade", 300,
                              "bouwjaar 2018, kappen kapot door valschade, rijdt goed, km stand 9.000")]
    bot.poll_round()
    assert len(tg.sent) == 1, tg.sent
    # GREAT deal: the draft takes it at the asking price instead of haggling (offer.full_price_tiers)
    assert "profit" in tg.sent[0] and "vraagprijs (€300)" in tg.sent[0]
    assert "Walk-away price" in tg.sent[0]
    assert bot.db.get_status("Sym Fiddle", "deal1") == "alerted"

    # same listing again -> no second alert
    bot.poll_round()
    assert len(tg.sent) == 1

    # overpriced one -> skipped, then a price drop makes it a deal
    data["sym fiddle"] = [raw("drop1", "Sym Fiddle 2 2018", 850, "bouwjaar 2018, rijdt goed, 9000 km")]
    bot.poll_round()
    assert bot.db.get_status("Sym Fiddle", "drop1").startswith("skipped")
    data["sym fiddle"] = [raw("drop1", "Sym Fiddle 2 2018", 450, "bouwjaar 2018, rijdt goed, 9000 km")]
    bot.poll_round()
    assert len(tg.sent) == 2 and "price drop" in tg.sent[1]


def test_commands(cfg, monkeypatch):
    monkeypatch.setattr("bot.watcher.load_watchlist", lambda: [FIDDLE, MON27])
    monkeypatch.setattr("bot.watcher.load_seed_prices", lambda: {})
    bot = Bot(cfg, client=FakeClient({"sym fiddle": market()}), tg=CaptureTG())
    bot.snapshot([FIDDLE])
    assert "Sym Fiddle" in bot.handle_command("/list")
    assert "median" in bot.handle_command("/prices fiddle")
    assert "Paused" in bot.handle_command("/pause fiddle")
    assert FIDDLE.name not in [i.name for i in bot.active_items()]
    assert "Resumed" in bot.handle_command("/resume Sym Fiddle")
    assert "Unknown" in bot.handle_command("/nope")


# ---------------- added: electronics, exclude, % profit, movers ----------------
PS5 = Item.from_dict({"name": "PS5", "type": "electronics", "query": "ps5", "match": ["ps5", "playstation 5"],
                      "exclude": ["ps5 pro", "hoes"], "min_price": 200, "max_price": 1000})


def test_electronics_rules(cfg):
    ok = parse_listing(raw("p1", "PS5 disc met 2 controllers", 350, "werkt perfect, nooit kapot geweest"))
    assert alert_checks(ok, PS5, ex_for(ok, PS5, cfg))[0] == []
    pro = parse_listing(raw("p2", "PS5 Pro 2TB", 600))
    assert any("excluded" in r for r in alert_checks(pro, PS5, ex_for(pro, PS5, cfg))[0])
    broken = parse_listing(raw("p3", "PS5", 250, "hdmi poort defect"))
    assert alert_checks(broken, PS5, ex_for(broken, PS5, cfg))[0]


def test_ultrawide():
    assert extract_monitor_specs('34" ultrawide 3440x1440 100hz')["resolution"] == "uw1440"


def test_profit_percentage(cfg):
    from bot.pricing import Valuation, evaluate_deal
    item = Item.from_dict({"name": "PS5", "type": "electronics", "query": "x"})
    lst = parse_listing(raw("q", "PS5", 400))
    cfg["costs"] = {}  # this test is about the percentage rule only
    # value 480 -> profit 80, needs max(30, 20% of 400 = 80) -> just ok
    assert evaluate_deal(lst, item, {}, Valuation(545, 480, "t"), cfg).ok
    bad = evaluate_deal(lst, item, {}, Valuation(545, 475, "t"), cfg)  # profit 75 < 80
    assert not bad.ok and "profit" in bad.why_not and "of value" not in bad.why_not


def test_movers(cfg, monkeypatch):
    monkeypatch.setattr("bot.watcher.load_watchlist", lambda: [FIDDLE])
    monkeypatch.setattr("bot.watcher.load_seed_prices", lambda: {})
    data = {"sym fiddle": market()}
    bot = Bot(cfg, client=FakeClient(data), tg=CaptureTG())
    bot.snapshot([FIDDLE])
    data["sym fiddle"] = market()[:8]   # 4 listings disappear
    bot.snapshot([FIDDLE])
    s = bot.db.sell_speed("Sym Fiddle")
    assert s["gone"] == 4 and s["active"] == 8
    assert "4 gone" in bot.handle_command("/movers")


# ---------------- added after first real probe ----------------
def test_damage_free_phrases():
    assert damage_words("in perfecte staat, schade en krasvrij") == []
    assert damage_words("schade- en krasvrij") == []
    assert damage_words("zonder schade en krassen") == []
    assert damage_words("kleine schade aan kap") != []


def test_parts_category_from_url(cfg):
    d = raw("pc", "Sym Fiddle 2 kap", 40)
    d["vipUrl"] = "/v/fietsen-en-brommers/brommeronderdelen-algemeen/pc-sym-fiddle-2-kap"
    lst = parse_listing(d)
    assert lst.category_path == "fietsen-en-brommers/brommeronderdelen-algemeen"
    assert ex_for(lst, FIDDLE, cfg)["parts"]
    d2 = raw("sc", "Sym Fiddle 2 onderdelen nieuw", 700)  # slug words must not count
    d2["vipUrl"] = "/v/fietsen-en-brommers/scooters-sym/sc-sym-fiddle-2"
    assert parse_listing(d2).category_path == "fietsen-en-brommers/scooters-sym"


def test_dealer_not_in_stats(cfg):
    lst = parse_listing(raw("dl", "SYM Fiddle E5 + Garantie", 1599,
                            "nu in de showroom, sym occasion, rijdt perfect, garantie"))
    ex = ex_for(lst, FIDDLE, cfg)
    assert ex["dealer"] and not is_clean_for_stats(lst, FIDDLE, ex)


def test_no_alert_outside_radius(cfg, monkeypatch):
    monkeypatch.setattr("bot.watcher.load_watchlist", lambda: [FIDDLE])
    monkeypatch.setattr("bot.watcher.load_seed_prices", lambda: {})
    data = {"sym fiddle": market()}
    tg = CaptureTG()
    bot = Bot(cfg, client=FakeClient(data), tg=tg)
    bot.poll_round()
    far = raw("far", "Sym Fiddle 2 2018 valschade", 300, "bouwjaar 2018, kappen kapot, rijdt goed")
    far["location"]["distanceMeters"] = 120000
    data["sym fiddle"] = [far]
    bot.poll_round()
    assert tg.sent == []


def test_incomplete_scan_gone_logic(cfg, monkeypatch):
    monkeypatch.setattr("bot.watcher.load_watchlist", lambda: [FIDDLE])
    monkeypatch.setattr("bot.watcher.load_seed_prices", lambda: {})
    old = [raw(f"o{i}", "Sym Fiddle 2", 800) for i in range(3)]
    new = [raw(f"n{i}", "Sym Fiddle 2", 800) for i in range(3)]
    for d in old:
        d["date"] = "2026-10-01T10:00:00Z"
    for d, day in zip(new, ["2026-11-29", "2026-11-27", "Gisteren"]):
        d["date"] = day
    client = FakeClient({"sym fiddle": old + new})
    bot = Bot(cfg, client=client, tg=CaptureTG())
    bot.snapshot([FIDDLE])
    # next scan hits the page cap: n0 (29 nov) and n1 (27 nov) come back. n2 (yesterday) is
    # newer than the oldest day returned, so it really disappeared; the old ones can't be judged
    client.pages["sym fiddle"] = new[:2]
    client.last_complete = False
    bot.snapshot([FIDDLE])
    assert bot.db.sell_speed("Sym Fiddle")["gone"] == 1


# ---------------- added after first real run ----------------
def test_dealer_words_real_examples(cfg):
    for title, price, desc in [
        ("SYM Fiddle 2 45 km Rose Gold Windscherm Hoog BETAAL met in3", 1049, ""),
        ("Sym Fiddle 2 | 45KM | Klapdrager | Incl. garantie", 895, ""),
        ("Sym Fiddle Metallic light brown bromscooter 1349", 1349, "nieuw binnen"),
    ]:
        lst = parse_listing(raw("x", title, price, desc))
        assert ex_for(lst, FIDDLE, cfg)["dealer"], title
    private = parse_listing(raw("y", "Sym fiddle 2", 750, "geen garantie, garantie tot het hek, rijdt goed"))
    assert not ex_for(private, FIDDLE, cfg)["dealer"]


def test_windscreen_scooter_not_parts(cfg):
    d = raw("w", "SYM Fiddle 2 Windscherm Hoog", 900)
    d["vipUrl"] = "/v/fietsen-en-brommers/scooters-sym/w-sym-fiddle-2"
    assert not ex_for(parse_listing(d), FIDDLE, cfg)["parts"]


def test_scratches_not_damage():
    assert damage_words("paar krasjes, verder netjes") == []
    assert damage_words("heeft wat val schade") != []


def test_fast_bid_zero_has_no_price(cfg):
    lst = parse_listing(raw("fb", "Sym Fiddle 2", 0, ptype="FAST_BID"))
    assert any("no usable price" in r for r in alert_checks(lst, FIDDLE, ex_for(lst, FIDDLE, cfg))[0])


def test_min_bid_valuation_and_offer(cfg):
    from bot.offer import draft
    from bot.pricing import Valuation, evaluate_deal
    lst = parse_listing(raw("mb", "Sym Fiddle 2", 400, ptype="MIN_BID"))
    deal = evaluate_deal(lst, FIDDLE, {}, Valuation(800, 800, "t"), cfg)
    assert deal.price == 400 * cfg["pricing"]["min_bid_markup"]
    assert "€400 " in draft(lst, FIDDLE, {}, cfg)


def test_multi_listing_seller_excluded_from_stats(cfg, monkeypatch):
    monkeypatch.setattr("bot.watcher.load_watchlist", lambda: [FIDDLE])
    monkeypatch.setattr("bot.watcher.load_seed_prices", lambda: {})
    rows = market(8)
    for i in range(4):  # one seller with 4 expensive listings = dealer
        d = raw(f"dd{i}", "Sym Fiddle 2 2018", 1800, "bouwjaar 2018, rijdt goed")
        d["sellerInformation"] = {"sellerName": "Scooterzaak X"}
        rows.append(d)
    bot = Bot(cfg, client=FakeClient({"sym fiddle": rows}), tg=CaptureTG())
    bot.snapshot([FIDDLE])
    assert bot.db.get_price("Sym Fiddle", "all")["n"] == 8


def test_dutch_dates():
    from datetime import date, timedelta
    from bot.db import _iso_date
    assert _iso_date("Vandaag") == date.today().isoformat()
    assert _iso_date("Gisteren") == (date.today() - timedelta(days=1)).isoformat()
    assert _iso_date("28 nov '25") == "2025-11-28"
    assert _iso_date("3 mrt 26") == "2026-03-03"
    assert _iso_date("2026-11-29T10:00:00Z") == "2026-11-29"
    assert _iso_date("onzin") is None


def test_category_whitelist(cfg):
    ps5 = Item.from_dict({"name": "PS5", "type": "electronics", "query": "ps5", "match": ["ps5"],
                          "category": ["spelcomputers-sony-playstation-5"], "min_price": 200})
    d = raw("g", "PS5 GTA 6", 70)
    d["vipUrl"] = "/v/spelcomputers-en-games/games-sony-playstation-5/g-gta"
    assert any("wrong category" in r for r in alert_checks(parse_listing(d), ps5, ex_for(parse_listing(d), ps5, cfg))[0])
    sc = Item.from_dict({"name": "Zip", "type": "scooter", "query": "zip", "match": ["zip"],
                         "category": ["scooters-*", "snorfietsen-en-snorscooters"]})
    ok = raw("z", "Piaggio Zip", 700, "rijdt goed")
    ok["vipUrl"] = "/v/fietsen-en-brommers/scooters-piaggio/z-zip"
    bad = raw("y", "Piaggio Zip voorspatbord", 190)
    bad["vipUrl"] = "/v/fietsen-en-brommers/brommers-tuning-en-styling/y-zip"
    assert alert_checks(parse_listing(ok), sc, ex_for(parse_listing(ok), sc, cfg))[0] == []
    assert alert_checks(parse_listing(bad), sc, ex_for(parse_listing(bad), sc, cfg))[0]


def test_max_value_cap(cfg, monkeypatch):
    from bot.pricing import value_listing
    monkeypatch.setattr("bot.watcher.load_watchlist", lambda: [FIDDLE])
    monkeypatch.setattr("bot.watcher.load_seed_prices", lambda: {})
    bot = Bot(cfg, client=FakeClient({"sym fiddle": market()}), tg=CaptureTG())
    bot.snapshot([FIDDLE])
    capped = Item.from_dict({**FIDDLE.__dict__, "max_value": 500})
    v = value_listing(bot.db, capped, {"bucket": "all"}, cfg)
    assert v.market_value == 500 and "capped" in v.basis


def test_reanalyse(cfg, monkeypatch):
    monkeypatch.setattr("bot.watcher.load_watchlist", lambda: [FIDDLE])
    monkeypatch.setattr("bot.watcher.load_seed_prices", lambda: {})
    bot = Bot(cfg, client=FakeClient({"sym fiddle": market()}), tg=CaptureTG())
    bot.snapshot([FIDDLE])
    bot.db.conn.execute("UPDATE listings SET clean=0")
    bot.reanalyse()
    assert bot.db.count_listings("Sym Fiddle")[1] == 12
    assert bot.db.get_state("rules_version") == Bot.RULES_VERSION


def test_ai_retries_text_only(cfg, monkeypatch):
    import json as _json
    from bot import ai
    calls = []

    class R:
        def __init__(self, code, body):
            self.status_code, self._b, self.text = code, body, _json.dumps(body)
        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError("bad")
        def json(self):
            return self._b

    def fake_post(url, json=None, timeout=None):
        calls.append("images" in json["messages"][0])
        if "images" in json["messages"][0]:
            return R(400, {"error": "image: unknown format"})
        return R(200, {"message": {"content": _json.dumps({"condition": 4, "cosmetic_only": True})}})

    monkeypatch.setattr(ai, "_fetch_images", lambda urls, limit: ["aGk="])
    monkeypatch.setattr(ai.httpx, "post", fake_post)
    res = ai.check_listing(parse_listing(raw("a", "Sym Fiddle", 300)), "scooter", cfg)
    assert calls == [True, False] and res["condition"] == 4 and res["images_used"] == 0


def test_snapshot_includes_local_scan(cfg, monkeypatch):
    monkeypatch.setattr("bot.watcher.load_watchlist", lambda: [FIDDLE])
    monkeypatch.setattr("bot.watcher.load_seed_prices", lambda: {})
    radii = []

    class C(FakeClient):
        def search(self, query, pages=1, radius_km=None):
            radii.append(radius_km)
            return super().search(query, pages, radius_km)

    bot = Bot(cfg, client=C({"sym fiddle": market()}), tg=CaptureTG())
    bot.snapshot([FIDDLE])
    assert radii == [0, None]  # nationwide for prices, then local radius



# ---------------- translations, tiers, /top, regex rejects ----------------
def test_alert_has_english_and_tier(cfg, monkeypatch):
    monkeypatch.setattr("bot.watcher.load_watchlist", lambda: [FIDDLE])
    monkeypatch.setattr("bot.watcher.load_seed_prices", lambda: {})
    data = {"sym fiddle": market()}
    tg = CaptureTG()
    bot = Bot(cfg, client=FakeClient(data), tg=tg)
    bot.poll_round()
    data["sym fiddle"] = [raw("g1", "Sym Fiddle 2 2018", 300, "bouwjaar 2018, rijdt goed, km stand 9.000")]
    bot.poll_round()
    msg = tg.sent[-1]
    assert "GREAT DEAL" in msg and "take it for the asking price (€300)" in msg
    assert getattr(tg, "pinned", [])
    assert "GREAT" not in bot.handle_command("/top") and "profit" in bot.handle_command("/top")


def test_tiers():
    from bot.pricing import Deal, Valuation, deal_tier
    v = Valuation(800, 800, "t")
    great = Deal(300, 800, 0, 500, 0.375, True, "", 100)
    assert deal_tier(great, v, [], {"condition": 4, "red_flags": []}, False) == "great"
    assert deal_tier(great, v, [], {"condition": 4, "red_flags": ["no plate"]}, False) == "good"
    ok = Deal(600, 800, 0, 110, 0.75, True, "", 100)
    assert deal_tier(ok, v, [], None, False) == "ok"


@pytest.mark.parametrize("desc", [
    "De scooter heeft een jaar stilgestaan en loopt momenteel niet; de exacte oorzaak is onbekend.",
    "de aandrijfriem dient vervangen te worden",
])
def test_regex_rejects(cfg, desc):
    lst = parse_listing(raw("r", "Sym Fiddle 2", 300, desc))
    assert alert_checks(lst, FIDDLE, ex_for(lst, FIDDLE, cfg))[0]


def test_runs_fine_not_rejected(cfg):
    lst = parse_listing(raw("r2", "Sym Fiddle 2", 600, "rijdt goed, loopt niet te hard (25 km)"))
    assert alert_checks(lst, FIDDLE, ex_for(lst, FIDDLE, cfg))[0] == []


def test_offer_translation_matches():
    from bot.offer import draft, draft_en
    import copy as _c
    from bot.config import load_config as _lc
    c = _c.deepcopy(_lc())
    lst = parse_listing(raw("o", "Sym Fiddle 2", 500))
    nl, en = draft(lst, FIDDLE, {}, c).splitlines(), draft_en(lst, FIDDLE, {}, c).splitlines()
    assert len(nl) == len(en) and "€450" in nl[1] and "€450" in en[1]


def test_require_regex_and_untested(cfg):
    ram = Item.from_dict({"name": "DDR5", "type": "electronics", "query": "ddr5", "match": ["ddr5"],
                          "require": r"32\s*gb|2\s*x\s*16", "min_price": 60})
    single = parse_listing(raw("s", "Corsair DDR5 6000MHz 16GB RAM module", 250))
    assert alert_checks(single, ram, ex_for(single, ram, cfg))[0]
    kit = parse_listing(raw("k", "G.Skill DDR5 2x16GB 6000", 250, "niet getest"))
    reasons, notes = alert_checks(kit, ram, ex_for(kit, ram, cfg))
    assert reasons == [] and any("untested" in n for n in notes)


def test_more_runs_phrases(cfg):
    lst = parse_listing(raw("rp", "Sym Fiddle 2", 300, "start zowel electrisch als met kickstart"))
    assert not any("ask for a video" in n for n in alert_checks(lst, FIDDLE, ex_for(lst, FIDDLE, cfg))[1])


def test_deals_command(cfg, monkeypatch):
    monkeypatch.setattr("bot.watcher.load_watchlist", lambda: [FIDDLE])
    monkeypatch.setattr("bot.watcher.load_seed_prices", lambda: {})
    rows = market() + [raw("cheap", "Sym Fiddle 2 2018", 300, "bouwjaar 2018, rijdt goed")]
    bot = Bot(cfg, client=FakeClient({"sym fiddle": rows}), tg=CaptureTG())
    bot.snapshot([FIDDLE])
    txt = bot.handle_command("/deals")
    assert "Sym Fiddle 2 2018" in txt and "profit" in txt


def test_digest_after_new_item_snapshot(cfg, monkeypatch):
    monkeypatch.setattr("bot.watcher.load_watchlist", lambda: [FIDDLE])
    monkeypatch.setattr("bot.watcher.load_seed_prices", lambda: {})
    rows = market() + [raw("old1", "Sym Fiddle 2 2018", 300, "bouwjaar 2018, rijdt goed")]
    tg = CaptureTG()
    bot = Bot(cfg, client=FakeClient({"sym fiddle": rows}), tg=tg)
    bot.poll_round()
    assert "already listed" in tg.sent[0]
    assert len(tg.sent) == 2 and "DEAL" in tg.sent[1] and "Sym Fiddle 2 2018" in tg.sent[1]
    assert bot.db.get_status("Sym Fiddle", "old1") == "alerted"
    bot.poll_round()  # backfill only happens once
    assert len(tg.sent) == 2


def test_scratches_dont_veto(cfg, monkeypatch):
    from bot import ai
    monkeypatch.setattr("bot.watcher.load_watchlist", lambda: [FIDDLE])
    monkeypatch.setattr("bot.watcher.load_seed_prices", lambda: {})
    data = {"sym fiddle": market()}
    tg = CaptureTG()
    bot = Bot(cfg, client=FakeClient(data), tg=tg)
    bot.poll_round()
    bot.ai_ok = True
    cfg["ai"]["enabled"] = True
    answers = iter([
        {"condition": 3, "cosmetic_only": False, "damage": ["scratches on the body"], "red_flags": [],
         "matches_title": True, "km_seen": 0, "plate_seen": "", "summary": "ok", "description_en": "x"},
        {"condition": 2, "cosmetic_only": False, "damage": ["bent front fork"], "red_flags": [],
         "matches_title": True, "km_seen": 0, "plate_seen": "", "summary": "bad", "description_en": "x"},
    ])
    monkeypatch.setattr(ai, "check_listing", lambda *a, **k: next(answers))
    data["sym fiddle"] = [raw("s1", "Sym Fiddle 2 2018", 300, "bouwjaar 2018, rijdt goed"),
                          raw("s2", "Sym Fiddle 2 2018", 310, "bouwjaar 2018, rijdt goed")]
    bot.poll_round()
    assert bot.db.get_status("Sym Fiddle", "s1") == "alerted"
    assert bot.db.get_status("Sym Fiddle", "s2").startswith("vetoed")



def test_resend_previous_alerts(cfg, monkeypatch):
    monkeypatch.setattr("bot.watcher.load_watchlist", lambda: [FIDDLE])
    monkeypatch.setattr("bot.watcher.load_seed_prices", lambda: {})
    rows = market() + [raw("good", "Sym Fiddle 2 2018", 300, "bouwjaar 2018, rijdt goed"),
                       raw("bad", "Sym Fiddle 2 2018", 320, "bouwjaar 2018, loopt momenteel niet")]
    tg = CaptureTG()
    bot = Bot(cfg, client=FakeClient({"sym fiddle": rows}), tg=tg)
    bot.snapshot([FIDDLE])
    # pretend both were alerted by an older version of the bot
    bot.db.set_status("Sym Fiddle", "good", "alerted")
    bot.db.set_status("Sym Fiddle", "bad", "alerted")
    bot.backfill([FIDDLE], resend_previous=True)
    full = [m for m in tg.sent if "DEAL" in m]
    assert len(full) == 1 and "Sym Fiddle 2 2018" in full[0]
    assert "no longer a deal" in tg.sent[-1] and "doesn't run" in tg.sent[-1]



def test_carburettor_repair_allowed_or_rejected(cfg, monkeypatch):
    from bot import rules
    lst = parse_listing(raw("c", "Sym Fiddle 2", 300, "Er moet een andere carburateur op zodat die goed loopt."))
    monkeypatch.setattr(rules, "ALLOWED_REPAIRS", {})
    assert alert_checks(lst, FIDDLE, ex_for(lst, FIDDLE, cfg))[0]
    monkeypatch.setattr(rules, "ALLOWED_REPAIRS", {"needs carburettor": 60.0})
    ex = ex_for(lst, FIDDLE, cfg)
    reasons, notes = alert_checks(lst, FIDDLE, ex)
    assert reasons == [] and ex["extra_repair"] == 60 and any("carburettor" in n for n in notes)


def test_friend_case_cosmetic_damage_alerts(cfg, monkeypatch):
    """Crashed scooter, broken side plastics, everything else works -> alert with repair budget."""
    monkeypatch.setattr("bot.watcher.load_watchlist", lambda: [FIDDLE])
    monkeypatch.setattr("bot.watcher.load_seed_prices", lambda: {})
    data = {"sym fiddle": market()}
    tg = CaptureTG()
    bot = Bot(cfg, client=FakeClient(data), tg=tg)
    bot.poll_round()
    data["sym fiddle"] = [raw("fr", "Sym Fiddle 2 2018 gevallen", 200,
                              "bouwjaar 2018, is gevallen, zijkappen gebroken, verder werkt alles")]
    bot.poll_round()
    assert bot.db.get_status("Sym Fiddle", "fr") == "alerted"
    assert "Damaged" in tg.sent[-1] and "Repair budget: €150" in tg.sent[-1]


# ---------------- improvements (Dec 2026) ----------------
def test_ultrawide_1080_is_not_1440():
    # the LG 34WK850 alert that was valued as a 3440x1440 screen
    assert extract_monitor_specs("LG 34WK850-W 34 inch ultrawide 2560x1080 75hz")["resolution"] == "uw1080"
    assert extract_monitor_specs("Samsung 29 inch ultra wide full hd")["resolution"] == "uw1080"
    assert extract_monitor_specs("34 inch ultrawide 3440x1440 144hz")["resolution"] == "uw1440"
    assert extract_monitor_specs("34 inch ultrawide curved")["resolution"] == "uw1440"


def test_costs_and_walk_away_price(cfg):
    from bot.pricing import Valuation, evaluate_deal
    cfg["costs"] = {"travel_per_km": 0.25, "fixed": {"scooter": 13}, "sell_fee_pct": 0}
    lst = parse_listing(raw("c1", "Sym Fiddle 2", 400))  # 3.2 km away -> 6.4 km round trip
    d = evaluate_deal(lst, FIDDLE, {}, Valuation(900, 800, "t"), cfg)
    assert d.costs == pytest.approx(6.4 * 0.25 + 13)
    assert d.profit == pytest.approx(800 - 400 - 30 - d.costs)
    # paying exactly the walk-away price leaves exactly the required profit
    at_max = parse_listing(raw("c2", "Sym Fiddle 2", d.max_pay))
    d2 = evaluate_deal(at_max, FIDDLE, {}, Valuation(900, 800, "t"), cfg)
    assert d2.profit == pytest.approx(d2.min_profit, abs=0.02)
    over = parse_listing(raw("c3", "Sym Fiddle 2", d.max_pay + 5))
    assert not evaluate_deal(over, FIDDLE, {}, Valuation(900, 800, "t"), cfg).ok


def test_haggle_offer_never_above_walk_away(cfg):
    from bot import offer
    cfg["offer"]["full_price_tiers"] = []
    lst = parse_listing(raw("o1", "PS5", 400))
    item = Item.from_dict({"name": "PS5", "type": "electronics", "query": "x"})
    assert "€360" in offer.draft(lst, item, {}, cfg, "good", max_pay=1000)  # normal 90 % offer
    assert "€330" in offer.draft(lst, item, {}, cfg, "good", max_pay=335)   # capped at walk-away
    cfg["offer"]["full_price_tiers"] = ["great"]
    assert "vraagprijs (€400)" in offer.draft(lst, item, {}, cfg, "great", max_pay=335)


def test_fast_ping_then_veto_followup(cfg, monkeypatch):
    monkeypatch.setattr("bot.watcher.load_watchlist", lambda: [FIDDLE])
    monkeypatch.setattr("bot.watcher.load_seed_prices", lambda: {})
    monkeypatch.setattr("bot.watcher.ai.check_listing", lambda *a, **k: {
        "condition": 2, "cosmetic_only": False, "damage": ["bent fork"], "red_flags": [],
        "matches_title": True, "km_seen": 0, "plate_seen": "", "summary": "", "description_en": ""})
    cfg["ai"]["enabled"] = True
    data = {"sym fiddle": market()}
    tg = CaptureTG()
    bot = Bot(cfg, client=FakeClient(data), tg=tg)
    bot.ai_ok = True
    bot.poll_round()
    data["sym fiddle"] = [raw("fp", "Sym Fiddle 2 2018", 300, "bouwjaar 2018, rijdt goed, km stand 9.000")]
    bot.poll_round()
    assert tg.sent[0].startswith("⚡") and "€300" in tg.sent[0]
    assert "Skip" in tg.sent[1] and "bent fork" in tg.sent[1]
    assert bot.db.get_status("Sym Fiddle", "fp").startswith("vetoed")


def test_ai_bad_json_retries_text_only(cfg, monkeypatch):
    from bot import ai

    class R:
        status_code = 200
        text = ""

        def __init__(self, content):
            self.content = content

        def raise_for_status(self):
            pass

        def json(self):
            return {"message": {"content": self.content}}

    calls = []

    def post(url, json=None, timeout=None):
        calls.append(bool(json["messages"][0].get("images")))
        return R('{"summary": "aaaa' if len(calls) == 1 else '{"condition": 4}')

    monkeypatch.setattr(ai, "_fetch_images", lambda urls, limit: ["aW1n"])
    monkeypatch.setattr(ai.httpx, "post", post)
    res = ai.check_listing(parse_listing(raw("j", "PS5", 300)), "electronics", cfg)
    assert res == {"condition": 4, "images_used": 0}
    assert calls == [True, False]


def test_flip_tracking(cfg, monkeypatch):
    monkeypatch.setattr("bot.watcher.load_watchlist", lambda: [FIDDLE])
    monkeypatch.setattr("bot.watcher.load_seed_prices", lambda: {})
    data = {"sym fiddle": market() + [raw("m2471350016", "Sym Fiddle 2 2018", 500, "rijdt goed")]}
    bot = Bot(cfg, client=FakeClient(data), tg=CaptureTG())
    bot.poll_round()
    r = bot.handle_command("/bought https://www.marktplaats.nl/v/x/m2471350016-sym-fiddle-2-euro-5 450")
    assert "Flip #1" in r and "€450" in r
    assert "Added €20" in bot.handle_command("/cost 1 20 fuel")
    assert "profit <b>€230</b>" in bot.handle_command("/sold 1 700")
    txt = bot.handle_command("/profit")
    assert "ROI 49%" in txt and "Sale price vs bot's estimate" in txt
    assert "No flip #9" in bot.handle_command("/sold 9 100")


def test_cold_items_polled_less_often(cfg, monkeypatch):
    hot = Item.from_dict({"name": "Hot", "type": "electronics", "query": "a", "priority": "high"})
    cold = Item.from_dict({"name": "Cold", "type": "electronics", "query": "b", "priority": "low"})
    monkeypatch.setattr("bot.watcher.load_watchlist", lambda: [hot, cold])
    cfg["polling"]["cold_every"] = 3
    bot = Bot(cfg, client=FakeClient({}), tg=CaptureTG())
    rounds = [[i.name for i in bot.items_due(n)] for n in range(1, 7)]
    assert all("Hot" in r for r in rounds)
    assert sum("Cold" in r for r in rounds) == 2
    bot.force_all = True
    assert len(bot.items_due(1)) == 2


def test_quiet_hours_interval(cfg):
    bot = Bot(cfg, client=FakeClient({}), tg=CaptureTG())
    cfg["polling"].update(quiet_hours=[0, 24], quiet_interval_minutes=15, interval_minutes=4)
    assert bot.interval_minutes() == 15
    cfg["polling"]["quiet_hours"] = None
    assert bot.interval_minutes() == 4


def test_stale_listings_left_out_of_stats(cfg, monkeypatch):
    monkeypatch.setattr("bot.watcher.load_watchlist", lambda: [FIDDLE])
    monkeypatch.setattr("bot.watcher.load_seed_prices", lambda: {})
    bot = Bot(cfg, client=FakeClient({"sym fiddle": market()}), tg=CaptureTG())
    bot.poll_round()
    assert len(bot.db.clean_prices("Sym Fiddle")) == 12
    # every test listing was posted 2026-11-30; pretend they're far older than stale_days
    bot.db.conn.execute("UPDATE listings SET posted_at='2020-01-01'")
    assert bot.db.clean_prices("Sym Fiddle", stale_days=30) == []
    bot.db.conn.execute("UPDATE listings SET gone_at='2020-02-01' WHERE id='mk1'")  # sold ones stay
    assert len(bot.db.clean_prices("Sym Fiddle", stale_days=30)) == 1


# ---------------- eBay as a second market (bot/ebay.py) ----------------
from bot import ebay  # noqa: E402


class FakeEbay:
    configured = True
    marketplace = "EBAY_DE"

    def __init__(self, comps):
        self.comps, self.calls = comps, []

    def search(self, query, min_price=0, max_price=0, limit=200):
        self.calls.append(query)
        return self.comps


def ebay_comps(n=12, price=450):
    return [ebay.Comparable(f"Sony PlayStation 5 Konsole Disc {i}", price + (i % 3) * 10, 6.0, f"https://ebay.de/itm/{i}")
            for i in range(n)]


def test_ebay_parse_and_filters(cfg):
    c = ebay.parse_summary({"title": "PS5 Konsole", "price": {"value": "420.00", "currency": "EUR"},
                            "shippingOptions": [{"shippingCost": {"value": "6.99", "currency": "EUR"}}],
                            "itemWebUrl": "https://ebay.de/itm/1"})
    assert c.total == pytest.approx(426.99)
    assert ebay.parse_summary({"title": "x", "price": {"value": "5", "currency": "GBP"}}) is None
    assert ebay.title_ok("Sony PS5 Konsole mit Controller", PS5)
    assert not ebay.title_ok("PS5 Konsole defekt", PS5)          # German junk word
    assert not ebay.title_ok("PS5 Leerkarton OVP", PS5)
    assert not ebay.title_ok("PS5 Pro 2TB", PS5)                 # item's own exclude
    assert not ebay.title_ok("Xbox Series X", PS5)               # no match word
    s = ebay.summarize(ebay_comps(12) + [ebay.Comparable("PS5 defekt", 90, 5)], PS5, cfg)
    assert s["n"] == 12 and 455 <= s["median"] <= 467
    assert ebay.summarize(ebay_comps(3), PS5, cfg) is None       # too few listings


def test_ebay_net_sale(cfg):
    sale = ebay.net_sale(400, cfg)
    assert sale["sold"] == 340                                   # 400 x 0.85
    assert sale["fee"] == pytest.approx(340 * 0.13 + 0.35, abs=0.01)
    assert sale["net"] == pytest.approx(340 - sale["fee"] - 15, abs=0.01)


def test_ebay_enabled_for(cfg):
    cfg["export"]["enabled"] = True
    assert ebay.enabled_for(PS5, cfg) and not ebay.enabled_for(FIDDLE, cfg)
    off = Item.from_dict({**{"name": "X", "type": "electronics", "query": "x", "match": ["x"]}, "export": False})
    assert not ebay.enabled_for(off, cfg)
    cfg["export"]["enabled"] = False
    assert not ebay.enabled_for(PS5, cfg)


def ps5_market(n=12):
    return [raw(f"p{i}", "PS5 disc edition", 280 + (i % 5) * 15, "werkt perfect, met controller")
            for i in range(n)]


def test_export_alert_when_ebay_pays_more(cfg, monkeypatch):
    cfg["export"]["enabled"] = True
    monkeypatch.setattr("bot.watcher.load_watchlist", lambda: [PS5])
    monkeypatch.setattr("bot.watcher.load_seed_prices", lambda: {})
    data = {"ps5": ps5_market()}
    tg, fe = CaptureTG(), FakeEbay(ebay_comps())
    bot = Bot(cfg, client=FakeClient(data), tg=tg, ebay_client=fe)
    bot.poll_round()                                             # snapshot + eBay refresh
    row = bot.db.get_export("PS5")
    assert row is not None and row["n"] == 12 and fe.calls == ["ps5"]
    gaps = bot.handle_command("/gaps")
    assert "PS5" in gaps and "eBay nets" in gaps and "🟢" in gaps

    data["ps5"] = [raw("cheap1", "PS5 disc edition", 210, "werkt perfect, met controller")]
    bot.poll_round()
    assert fe.calls == ["ps5"]                                   # fresh data: no second eBay call
    alert = [t for t in tg.sent if "cheap" in t or "PS5" in t][-1]
    assert "Sell on eBay.de" in alert and "EXPORT" in alert and "Marktplaats resale would make" in alert


def test_marktplaats_kept_when_ebay_not_better(cfg, monkeypatch):
    cfg["export"]["enabled"] = True
    monkeypatch.setattr("bot.watcher.load_watchlist", lambda: [PS5])
    monkeypatch.setattr("bot.watcher.load_seed_prices", lambda: {})
    data = {"ps5": ps5_market()}
    tg = CaptureTG()
    bot = Bot(cfg, client=FakeClient(data), tg=tg, ebay_client=FakeEbay(ebay_comps(price=300)))
    bot.poll_round()
    data["ps5"] = [raw("cheap2", "PS5 disc edition", 210, "werkt perfect, met controller")]
    bot.poll_round()
    assert tg.sent and "Sell on eBay" not in tg.sent[-1] and "relist at" in tg.sent[-1]


def test_no_ebay_keys_means_off(cfg, monkeypatch):
    cfg["export"]["enabled"] = True
    monkeypatch.delenv("EBAY_CLIENT_ID", raising=False)
    monkeypatch.delenv("EBAY_CLIENT_SECRET", raising=False)
    monkeypatch.setattr("bot.watcher.load_watchlist", lambda: [PS5])
    bot = Bot(cfg, client=FakeClient({}), tg=CaptureTG())
    assert bot.refresh_export_prices() == 0
    assert "no eBay data yet" in bot.gaps_text()

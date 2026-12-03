# Marktplaats deal bot

Watches Marktplaats for the items in `watchlist.yaml` within 15 km. It estimates market value from
what it sees, filters with keyword rules, checks photos and text with a local AI model (Ollama),
and sends you deals on Telegram with a ready-to-copy Dutch offer. **You send the offer yourself.**

## Setup (Windows)

1. **Python 3.10+**: `python --version`
2. In this folder:
   ```
   python -m venv .venv
   .venv\Scripts\activate
   pip install -r requirements.txt
   ```
3. **Telegram**
   - Message @BotFather → `/newbot` → copy the token
   - Send any message to your new bot, then open
     `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy `"chat":{"id": ...}`
   - Copy `.env.example` to `.env` and fill in both values
   - Test: `python -m bot test-telegram`
4. **Ollama** (optional, but needed for the AI check)
   - Install from ollama.com, then: `ollama pull qwen2.5vl:7b` (fits the RTX 5060 Laptop's 8GB)
   - Too slow, or out of memory: `ollama pull gemma3:4b` and set `ai.model` in `config.yaml`
   - Test: `python -m bot test-ai "sym fiddle"`
   - No GPU or Ollama: set `ai.enabled: false`. Everything else still works.
5. **Check that Marktplaats parsing works**: `python -m bot probe "sym fiddle"`
   - Shows the first 3 listings as parsed and saves the raw response to `probe.json`
   - Check that price, city, images, attributes (year/mileage) look right. If not, send me `probe.json`.
6. **Run**: `python -m bot run` (or double-click `run.bat`)
   - First run does a bulk snapshot of every item (a few minutes, no alerts), then starts polling

## Daily use

| What | How |
|---|---|
| Add/remove/change items | edit `watchlist.yaml` (applies next round, no restart) |
| Pause an item | `enabled: false`, or `/pause sym fiddle` in Telegram |
| See price estimates | `/prices` or `/prices fiddle` in Telegram, or `python -m bot prices` |
| See what sells fastest | `/movers` (how quickly listings disappear, per item) |
| Fix a wrong estimate | put a value in `seed_prices.yaml` |
| Check a plate | `/rdw AB-123-C` |
| Force a scan | `/scan` (checks every item, hot and cold) |
| See which items are polled every round | `/hot`; force one with `priority: high` (or `low`) in `watchlist.yaml` |
| Log a purchase / costs / sale | `/bought m2471350016 120`, `/cost 1 25 fuel`, `/sold 1 260` |
| Your real profit and ROI | `/profit` (also shows how accurate the bot's value estimates were) |
| Where eBay.de pays more than Marktplaats | `/gaps` (`/gaps refresh` fetches eBay prices now), or `python -m bot gaps` |
| Settings (radius, thresholds, offer %, costs) | `config.yaml` (restart needed) |

What changed in December 2026, and why: see `IMPROVEMENTS.md`.

New items in the watchlist get their own snapshot automatically on the next round.

## How a listing becomes an alert

1. Title matches the item, price between `min_price` and `max_price`, not a wanted ad or parts
2. Keyword rules
   - Scooters: no engine problems or missing papers. If damaged, it must say it runs. "Doesn't start" is only OK when it says the battery is flat.
   - Monitors: no stripes, dead pixels, cracks; size, resolution and Hz must match
   - Electronics (consoles etc.): no defects, locks, box-only or replica listings; `exclude` words in the title are skipped
3. Value = blended asking price × `asking_to_sold` × km multiplier (scooters)
4. Net profit = value − price − repair budget − costs (round-trip travel, scooter ownership transfer, resale fees; see `costs:` in `config.yaml`). It must be ≥ max(`min_profit`, `min_profit_pct` × price) (default: 20% of what you pay, at least €100 for scooters and €30 for the rest), and the price ≤ `max_discount_ratio` × value.
5. The full description is fetched and the rules checked again
6. ⚡ Fast ping (price, value, profit, walk-away price, link) goes out right away, because the AI step takes 20-90 s
7. AI check: it vetoes if damage isn't cosmetic or the photos don't match the title. It also reads km and plate when it can.
   If it vetoes after a fast ping, a "❌ Skip" follow-up is sent.
8. If a plate is known: automatic RDW check (make/model/year)
9. Telegram alert with photos, numbers, walk-away price, relist price, sell speed, AI notes and an offer draft (GREAT deals: offer the asking price). A price drop on a skipped listing triggers a re-check.

## Price estimates

- Price data comes from **all of NL** (`pricing.stats_radius_km: 0`); alerts only within 15 km
- Dealer listings (showroom, garantie, paid promotion) are left out of the price stats
- Each scooter model is split into year ranges (`2018-2020`…), plus an `all` bucket per item
- Bulk snapshot: today's median becomes the **seed**
- Each night (default 04:00): full rescan, listings that disappeared are marked, and prices are recomputed:
  `estimate = (k·seed + n·median) / (k + n)`, with `k = 10`
- Only clean listings count: no damage, no defects, a real price. Top/bottom 10% are trimmed, and listings that sold within 48h count double.
- Buckets with too little data fall back to the item's `all` bucket

## Selling abroad on eBay (optional)

Many electronics sell for more on eBay.de (Germany has about 10x more buyers) than on Marktplaats.
With eBay keys set, the bot also prices every electronics item on eBay.de. When buying here and
selling there pays at least €25 more than reselling on Marktplaats (after eBay fees and shipping),
the alert is marked **🇩🇪 EXPORT** and shows the eBay numbers.

1. Sign up (free) at https://developer.ebay.com → *My Account → Application Keys* → create a
   **Production** keyset.
2. Put the *App ID (Client ID)* and *Cert ID (Client Secret)* in `.env`:
   ```
   EBAY_CLIENT_ID=...
   EBAY_CLIENT_SECRET=...
   ```
3. Restart the bot. `python -m bot gaps refresh` fetches all items right away. After that the bot
   refreshes 2 items per round, each item every 12 h.
4. **Check the costs in `config.yaml` → `export:`.** `fee_pct` (eBay's fee: 0% for private sellers in
   some countries, ~11-13% for business sellers) and `shipping_cost` (your real PostNL/DHL price to
   Germany) decide everything.

Which items: `export.types` (default electronics). Per item in `watchlist.yaml`: `export: true/false`,
and `export_query: "playstation 5 konsole"` if a German search term finds better matches.

Without keys nothing changes: the feature stays off.

## Notes

- Marktplaats' terms don't allow scraping or bots. Keep the polling slow (default ~4 min, 2–5 s between requests) and send offers by hand.
- Search field names aren't documented. If Marktplaats changes its site, `probe` is the first thing to run.
- Tests (no internet needed): `pip install pytest` then `python -m pytest -q`

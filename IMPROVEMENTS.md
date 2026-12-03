# Improvements: December 2026

This file lists what was added to the bot, what each change does, and why. The "why" comes from
the bot's own data: 2.5 days of running, 11,478 listings stored, 41 alerts sent.

A copy of the bot from before these changes is in `_backup_2026-12-02/` (code, config and `deals.db`).

**To use the new version, restart the bot** (close the window, then `run.bat`). On the first start it
re-checks all stored listings once (`RULES_VERSION` went from 9 to 10), so the first round takes longer.

---

## 1. Faster alerts

The data showed what slows alerts down most:

- A full round took **6.1 minutes** (median): about 29 search requests with a 2-5 s pause between
  each, plus the 4-minute wait.
- When a listing looked like a deal, the alert waited for the **AI photo check (20-90 s)**, and
  sometimes for a translation too.

Cheap listings go within hours (electronics typically disappear in 17-21 h, 50cc scooters in about
38 h). The really good ones go much faster. Every minute counts.

### 1a. ⚡ Fast ping before the AI check
**What:** as soon as a listing passes the price rules and the full-description recheck, you get a short
Telegram message right away. It holds the price, value, net profit, walk-away price, location and an "Open listing"
button. The full alert (photos, AI verdict, offer draft) follows when the AI is done. If the AI rejects the
listing (structural damage, photos don't match), you get a silent **"❌ Skip: reason"** message instead.

**Why:** you can open the listing and message the seller while the AI is still working. The AI step used
to delay every alert by up to 1.5 minutes.

**Setting:** `alerts.fast_ping: true` in `config.yaml`. Set it to `false` for the old behaviour.

### 1b. Hot and cold items
**What:** every round now scans only the **hot** items. **Cold** items are scanned every 3rd round
(`polling.cold_every`). Cold items are spread over the rounds, so they don't all land in the same one.
An item is hot when:
- a **fresh** listing for it was a deal in the last 14 days (old listings found by the backfill don't count), or
- at least 2 **genuinely new** listings per day appear inside your radius (`hot_new_per_day`), or
- you set `priority: high` on it in `watchlist.yaml`. `priority: low` forces it cold.

`/hot` in Telegram shows the current split. `/scan` still scans everything.

**Why:** on today's data, 9 of 27 items get almost no new local listings. Examples are Sym Jet 4, Honda PCX,
NMAX, Kymco Agility 125, the 24" and 27"-1440p monitors and Dyson: 0-1 new listings per day nearby. Scanning
them every 4 minutes cost requests and made every round longer. With 18 hot and 9 cold items a round does
about 21 item scans instead of 27, roughly 22% shorter, so new listings on the items that matter are seen sooner.
Hot/cold is recomputed every 30 minutes, so an item that starts producing deals moves up by itself.

*(Sell speed is not used for this yet. With only 2.5 days of history, every listing that has
disappeared did so within 60 hours, so "median time to sell" can't tell items apart yet.)*

### 1c. Quiet hours
**What:** between 01:00 and 07:00 the bot waits 12 minutes between rounds instead of 4
(`polling.quiet_hours`, `polling.quiet_interval_minutes`).

**Why:** very few listings are posted at night. Polling less then means fewer requests to Marktplaats,
and less chance of being rate-limited or blocked, at almost no cost in speed. If you want to spend the
saved requests during the day, lower `interval_minutes` (for example to 3).

---

## 2. Profit you can trust (net profit)

### 2a. Costs are now subtracted
**What:** the profit in every alert is now **net**:
`value − price − repair budget − costs`, where costs (section `costs:` in `config.yaml`) are:
- `travel_per_km: 0.15`: the round trip to the seller (the bot knows the distance of every listing)
- `fixed.scooter: 13`: the RDW ownership transfer (overschrijving) when you buy a scooter
- `sell_fee_pct: 0`: set this if you pay for promotion ("bovenaan"), shipping or payment fees when reselling

**Why:** a €100 "profit" that needs a 36 km round trip and a €13 transfer is really about €80. Before, the
bot ranked a far-away deal the same as one around the corner. Now nearby deals rank higher.
Re-running the 41 past alerts with costs: 32 still pass and 9 were borderline (net profit below the minimum).
Those are the ones that weren't worth the drive.

### 2b. Walk-away price in every alert
**What:** a new line: `🛑 Walk-away price: €X · relist at ≈ €Y`.
- **Walk-away price** = the most you can pay and still make your minimum profit (it accounts for
  repairs, costs, the 20% rule and the max price/value ratio).
- **Relist at** = the asking price to put on your own ad so it sells for about the estimated value after
  buyers haggle (value ÷ `asking_to_sold`).

**Why:** when the seller counters, you know right away whether to say yes. The relist price stops you
asking too little when you resell.

### 2c. Smarter offer drafts
**What:**
- **GREAT deals:** the draft now offers the **asking price** ("Ik neem hem graag voor de vraagprijs…"),
  and the alert says "Underpriced: don't haggle".
- Other deals: the usual 90% offer, but **never above the walk-away price**.

**Why:** on a clearly underpriced listing the seller gets many messages. Haggling over €20 usually loses
it to someone who just says "yes". On a thin deal, offering more than the walk-away price makes no sense.
To always haggle, set `offer.full_price_tiers: []`.

### 2d. Slow sellers can't be "GREAT"
**What:** if an item's median time to sell is over a week (`pricing.slow_sell_hours: 168`, once at least 8 sold
listings were seen), its deals are capped at GOOD. The alert shows `⏱ Similar listings sell in ≈ N h/days`.

**Why:** money stuck in an item that takes three weeks to sell can't be used for the next flip. The sell-speed
line also shows how long you'll hold the item.

---

## 3. Better price estimates

### 3a. Stale listings are left out of the median
**What:** listings still online after 45 days (`pricing.stale_days`) no longer count toward the median.
Listings that sold (disappeared) always count. Prices older than 90 days are dropped too (`pricing.stats_window_days`).

**Why:** a scooter that sits online for two months is overpriced: nobody buys it at that price. Counting
it pulled the estimated value up, which made overpriced listings look like deals. On today's data this removes
9% of the sample and moved 8 estimates by more than 2%. Examples: Sym Jet 4 went €1509 → €1406, the 34" ultrawide €191 → €179,
Sym Fiddle €791 → €834. Over time, as more history builds up, this matters more.

### 3b. Bug fix: 2560×1080 ultrawides were valued as 3440×1440
**What:** the resolution detection checked the word "ultrawide" before the actual resolution. So
*"LG 34WK850-W Ultrawide 2560x1080"* was treated as a 1440p ultrawide, and it **was alerted** as a deal.
Now 2560×1080 / UW-FHD screens get their own class (`uw1080`). They no longer match the
"Monitor 34 ultrawide 1440p" item and no longer pollute its price.

**Why:** a 1080p ultrawide is worth much less than a 1440p one. This was a false alert that could have
lost you money.

---

## 4. More reliable AI check

**What:**
- The AI's answer is capped at 1200 tokens (`ai.max_output_tokens`) with a repeat penalty.
- If the answer is still broken JSON, the check retries once **text-only** instead of giving up.

**Why:** the log showed the model sometimes repeating a phrase until its answer was 18 KB of broken JSON. The
alert then went out without an AI verdict. Since the context fix on Dec 1 this happened about 1 in 17 checks.

---

## 5. Flip tracker: real profit instead of estimates

**What:** new Telegram commands:

| command | does |
|---|---|
| `/bought m2471350016 120` (or paste the link) | logs a purchase. It stores the bot's value estimate at that moment |
| `/cost 1 25 fuel` | adds costs to flip #1 (repairs, parts, fuel, transfer…) |
| `/sold 1 260` | logs the sale and shows the profit |
| `/profit` | every flip, total profit, **ROI**, days held, money still tied up, and **how close the bot's estimates were** to what you really sold for |

Data lives in a new `flips` table in `deals.db`.

**Why:** this is the most important part for making more money over time. After 5-10 flips, `/profit` tells you:
- **Which items really pay** (keep them, add similar ones) and which don't (remove them from the watchlist).
- **Whether the bot is too optimistic.** If you sell for, say, 85% of the bot's estimate on average, lower
  `pricing.asking_to_sold` (now 0.88). `/profit` gives this hint itself. If you sell above the estimate, you
  can afford to bid higher.

---

## 6. Ways to make it more profitable (strategy, not code)

1. **Seasonality: buy scooters now, sell in spring.** December-February is the cheapest time to buy a
   scooter. Demand and prices peak March-May. A clean Fiddle or Zip bought now and sold in April can make
   much more than a quick flip. Consider lowering `types.scooter.min_profit` a bit over the winter, since you
   gain on the season as well. The reverse goes for consoles and electronics: they sell best in November-December
   (Sinterklaas/Christmas), so sell electronics quickly now rather than holding them into January.
2. **Use `/profit` and `/movers` to prune the watchlist.** Drop items that rarely give deals or sell
   slowly. Every item you remove makes the rounds faster for the rest.
3. **Act on the fast ping.** Message the seller the moment the ⚡ arrives. GREAT deals already
   tell you to offer the asking price. Being first matters more than saving €20.
4. **Bundle buys.** Sellers with several items (e.g. a PS5 plus games and controllers) often sell the lot below the
   sum of its parts. Split it and sell separately.
5. **Present your relists well.** Clean the item, take good daylight photos, and use the "relist at" price.
   A clean, well-photographed listing sells faster and closer to asking, which is where the profit is.
6. **Track every flip.** The bot's estimates are only as good as the feedback you give it.

---

## 7. Second market: buy on Marktplaats, sell on eBay.de

**What:** the bot now knows two prices per electronics item: what it resells for on Marktplaats, and
what it nets on **eBay.de**. It gets eBay prices through eBay's official Browse API (free keys, see README).
For each item it:

1. searches eBay.de for used, fixed-price listings located in Germany (`bot/ebay.py`);
2. drops listings that aren't the item: same `match`/`exclude` rules as on Marktplaats, plus German junk
   words (*defekt, Bastler, Ersatzteil, Leerkarton, gesperrt, Hülle…*);
3. takes the trimmed median of price + buyer's shipping (needs ≥ 8 matching listings);
4. turns that into **what lands in your pocket**: × 0.85 (asking → sold), − eBay fee (13% + €0.35),
   − your shipping cost (€15).

Every alert now compares both channels. eBay wins only if it makes **at least €25 more** (`min_extra_profit`),
because selling abroad is more work: photos, packing, a buyer you can't meet. When eBay wins, the alert shows:

```
🟢🟢🟢 GREAT DEAL  🇩🇪 EXPORT
Price: €210  →  value ≈ €329 (eBay net)
🇩🇪 Sell on eBay.de: list at ≈ €466 incl. shipping, expect ≈ €396
   − eBay fees €52 − shipping €15 = €329 to you  (Marktplaats resale would make ≈ €55)
```

A listing that isn't a deal on Marktplaats can still be a deal through eBay, so you'll see **more** alerts.
That's the point: margins the Marktplaats-only bot couldn't see.

**`/gaps`** (or `python -m bot gaps`) lists every electronics item, Marktplaats value vs eBay net, sorted by the gap.
🟢 = eBay pays ≥ €25 more, 🟡 = a bit more, 🔴 = Marktplaats is better. Use it to decide **which items to add to
the watchlist**. An item with a big gap is worth watching even when Marktplaats margins are thin.

**Why:** the bot could only profit from listings priced below the *Marktplaats* market. But the Dutch
market for many electronics is small and cheaper than the German one. The same PS5 or Steam Deck often lists
for €50-150 more on eBay.de. That price gap between two markets is profit the bot couldn't see before.

**Caveats (read before relying on it):**
- eBay only gives free API access to **active** listings, not sold prices. Asking prices are higher than
  what things sell for, which is why the estimate takes 85% (`export.asking_to_sold`). Once you've sold a few
  items on eBay, compare and tune it (`/profit` logs your real sale prices).
- **Check `fee_pct` and `shipping_cost`.** They decide everything. eBay charges private sellers in
  some countries no final-value fee (set `fee_pct: 0`), while business sellers pay ~11-13%. A PS5 parcel to Germany
  costs about €13-20 with PostNL/DHL.
- Only for things you can ship: scooters are off, and monitors are off by default (bulky, fragile).
- eBay allows 5,000 searches a day. The bot uses about 2 per round at most and re-fetches each item every 12 h:
  roughly 30-60 a day.
- Without `EBAY_CLIENT_ID` / `EBAY_CLIENT_SECRET` in `.env` nothing changes.

**Files:** `bot/ebay.py` (new), `bot/pricing.py` (`export_valuation`, `best_deal`), `bot/db.py`
(`export_prices` table), `bot/watcher.py` (eBay refresh per round, export lines in alerts and fast ping, `/gaps`),
`bot/config.py` (`export`, `export_query` per item), `bot/__main__.py` (`gaps`), `config.yaml` (`export:`),
6 new tests (75 in total).

---

## Files changed

| file | change |
|---|---|
| `bot/pricing.py` | `deal_costs`, walk-away price (`max_pay`), `relist_price`, slow-seller cap on tier, recency/stale window in stats |
| `bot/db.py` | `flips` table and helpers, stale/window filter in `clean_prices`, `recent_alerts`, `new_local_per_day` |
| `bot/watcher.py` | fast ping and veto follow-up, hot/cold scheduler (`items_due`, `is_hot`), quiet hours, liquidity line, walk-away and relist lines in alerts, `/bought /cost /sold /profit /hot` |
| `bot/offer.py` | asking-price offer on GREAT deals, offers capped at the walk-away price |
| `bot/ai.py` | output cap and repeat penalty, text-only retry on broken JSON |
| `bot/extract.py` | 2560×1080 ultrawide detection (`uw1080`) |
| `bot/config.py` | `priority` field for watchlist items |
| `config.yaml` | new keys: `polling.cold_every / hot_* / quiet_*`, `pricing.stats_window_days / stale_days / slow_sell_hours`, `costs:`, `ai.max_output_tokens`, `offer.full_price_tiers`, `alerts.fast_ping` |
| `tests/test_bot.py` | 9 new tests (69 in total, all passing) |
| `README.md` | new commands and alert steps |

Run the tests with: `.venv\Scripts\python.exe -m pytest -q tests`

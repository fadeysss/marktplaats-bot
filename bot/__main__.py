"""Command line entry point.

    python -m bot run                 start the bot (snapshot happens automatically on first run)
    python -m bot snapshot [name]     (re)run the bulk snapshot for all items or one item
    python -m bot prices [name]       show price estimates
    python -m bot movers              which items sell fastest
    python -m bot deals               every deal online near you right now
    python -m bot gaps [refresh]      Marktplaats vs eBay.de per item ("refresh" fetches eBay prices now)
    python -m bot resend              forget which items were back-filled: next start re-sends all deals
    python -m bot probe "query"       dump a raw Marktplaats response to probe.json and show parsing
    python -m bot test-telegram       send a test message
    python -m bot test-ai "query"     run the AI check on the newest listing for a query
    python -m bot rdw AB-123-C        RDW lookup
"""
from __future__ import annotations

import json
import logging
import re
import sys
from logging.handlers import RotatingFileHandler

from .config import load_config, path


def setup_logging(cfg):
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.addHandler(sh)
    fh = RotatingFileHandler(path(cfg.get("log_file", "logs/bot.log")), maxBytes=2_000_000,
                             backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def _strip_html(s: str) -> str:
    return re.sub(r"<[^>]+>", "", s)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        return
    cmd, args = argv[0], argv[1:]
    cfg = load_config()
    setup_logging(cfg)

    if cmd == "rdw":
        from . import rdw
        plate = " ".join(args)
        print(rdw.format_result(plate, rdw.lookup(plate)))
        return

    if cmd == "test-telegram":
        from .telegram import Telegram
        if not cfg["telegram_token"] or not cfg["telegram_chat_id"]:
            print("TELEGRAM_TOKEN / TELEGRAM_CHAT_ID missing in .env")
            return
        tg = Telegram({**cfg, "dry_run": False})
        ok = tg.send("✅ Telegram works. Marktplaats bot can reach you.")
        print("Sent!" if ok else "Failed, check the token / chat ID (see logs above)")
        return

    if cmd == "probe":
        from .marktplaats import Client, parse_listing
        q = " ".join(args) or "sym fiddle"
        c = Client(cfg)
        data = c.search_raw(q)
        out = path("probe.json")
        out.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        listings = data.get("listings") or []
        print(f"Top-level keys: {list(data.keys())}")
        print(f"{len(listings)} listings, totalResultCount={data.get('totalResultCount')}")
        for d in listings[:3]:
            lst = parse_listing(d)
            print("\n---")
            print("raw keys:", list(d.keys()))
            print(f"id={lst.id} price={lst.price} ({lst.price_type}) city={lst.city} dist={lst.distance_m}")
            print("title:", lst.title)
            print("url:", lst.url)
            print("images:", lst.images[:2])
            print("attributes:", lst.attributes)
            print("date field:", repr(d.get("date")))
            print("seller:", json.dumps(d.get("sellerInformation"), ensure_ascii=False)[:300])
            print("category:", lst.category_path)
            print("description:", lst.description[:200])
        print(f"\nFull response saved to {out}")
        return

    from .watcher import Bot
    bot = Bot(cfg)

    if cmd == "run":
        bot.run()
    elif cmd == "snapshot":
        items = [bot.find_item(" ".join(args))] if args else None
        if items == [None]:
            print("Unknown item. Names:", ", ".join(i.name for i in bot.items))
            return
        bot.snapshot(items)
        print(_strip_html(bot.prices_text(" ".join(args) or None)))
    elif cmd == "resend":
        bot.db.conn.execute("DELETE FROM state WHERE key LIKE 'backfill_done:%' OR key='resend_done'")
        bot.db.conn.commit()
        print("Done. The next start sends full alerts for all current deals again.")
    elif cmd == "deals":
        print(_strip_html(bot.deals_text()))
    elif cmd == "movers":
        print(_strip_html(bot.movers_text()))
    elif cmd == "gaps":
        if args and args[0] == "refresh":
            if not bot.export_client().configured:
                print("No eBay keys: add EBAY_CLIENT_ID and EBAY_CLIENT_SECRET to .env (see README)")
            else:
                print(f"Refreshed {bot.refresh_export_prices(force=True, limit=99)} item(s) from eBay")
        print(_strip_html(bot.gaps_text()))
    elif cmd == "prices":
        print(_strip_html(bot.prices_text(" ".join(args) or None)))
    elif cmd == "test-ai":
        from . import ai
        if not ai.available(cfg):
            print("Ollama/model not available, see the warning above")
            return
        q = " ".join(args) or "sym fiddle"
        lst = bot.client.search(q, pages=1)
        if not lst:
            print("No listings found")
            return
        first = lst[0]
        first.description = bot.client.full_description(first)
        print("Checking:", first.title, first.url)
        kind = "monitor" if "monitor" in q.lower() else ("scooter" if args and args[0].lower() in
                ("sym", "piaggio", "vespa", "kymco", "peugeot") else "electronics")
        print(json.dumps(ai.check_listing(first, kind, cfg), indent=2, ensure_ascii=False))
    else:
        print(f"Unknown command {cmd}\n{__doc__}")


if __name__ == "__main__":
    main()

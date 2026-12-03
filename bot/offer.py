"""Dutch offer message drafts."""
from __future__ import annotations

import math


def offer_price(asking: float, cfg) -> int:
    o = cfg["offer"]
    step = o.get("round_to", 10)
    return int(math.floor(asking * o.get("offer_ratio", 0.9) / step) * step)


def pays_asking(listing, tier: str | None, cfg) -> bool:
    """On a clearly underpriced listing, haggling loses it to the next buyer: offer the asking price."""
    return listing.price_type != "MIN_BID" and tier in (cfg["offer"].get("full_price_tiers") or [])


def _lines(listing, item, ex: dict, cfg, tier: str | None = None,
           max_pay: float | None = None) -> list[tuple[str, str]]:
    """(Dutch, English) pairs, so the translation always matches the message exactly."""
    name = cfg["offer"].get("your_name", "")
    if pays_asking(listing, tier, cfg):
        price = int(listing.price)
        pickup = (f"Ik neem hem graag voor de vraagprijs (€{price}). Ik kan vandaag nog ophalen en contant betalen.",
                  f"I'd like to take it for the asking price (€{price}). I can pick it up today and pay cash.")
    else:
        # "Bieden vanaf": bidding below the minimum isn't possible, so offer the minimum
        price = int(listing.price) if listing.price_type == "MIN_BID" else offer_price(listing.price, cfg)
        if max_pay and listing.price_type != "MIN_BID":
            step = cfg["offer"].get("round_to", 10)
            price = min(price, int(math.floor(max_pay / step) * step)) or price
        pickup = (f"Zou je €{price} accepteren? Ik kan vandaag nog ophalen en contant betalen.",
                  f"Would you accept €{price}? I can pick it up today and pay cash.")
    if item.type == "scooter":
        lines = [
            (f"Hoi! Ik heb interesse in je {item.name}.", f"Hi! I'm interested in your {item.name}."),
            pickup,
            ("Kun je eerst een kort filmpje sturen van een koude start en een stukje rijden?",
             "Could you first send a short video of a cold start and a short ride?"),
        ]
        if not ex.get("plate"):
            lines.append(("En wat is het kenteken?", "And what's the license plate?"))
        if ex.get("km") is None:
            lines.append(("Hoeveel kilometer staat erop?", "How many km does it have?"))
    elif item.type == "monitor":
        lines = [
            ("Hoi! Is de monitor nog beschikbaar?", "Hi! Is the monitor still available?"),
            pickup,
            ("Zitten er geen dode pixels of strepen in beeld?", "Are there no dead pixels or lines on screen?"),
        ]
    else:
        lines = [
            (f"Hoi! Is de {item.name} nog beschikbaar?", f"Hi! Is the {item.name} still available?"),
            pickup,
            ("Werkt alles naar behoren? Dan test ik hem even bij het ophalen.",
             "Does everything work properly? I'll test it quickly at pickup."),
        ]
    if name:
        lines.append((f"Groetjes, {name}", f"Regards, {name}"))
    return lines


def draft(listing, item, ex: dict, cfg, tier: str | None = None, max_pay: float | None = None) -> str:
    return "\n".join(nl for nl, _ in _lines(listing, item, ex, cfg, tier, max_pay))


def draft_en(listing, item, ex: dict, cfg, tier: str | None = None, max_pay: float | None = None) -> str:
    return "\n".join(en for _, en in _lines(listing, item, ex, cfg, tier, max_pay))

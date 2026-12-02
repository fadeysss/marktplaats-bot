"""Condition check with a local vision model through Ollama."""
from __future__ import annotations

import base64
import json
import logging

import httpx

log = logging.getLogger(__name__)

SCHEMA = {
    "type": "object",
    "properties": {
        "condition": {"type": "integer", "description": "1 = wreck, 5 = like new"},
        "cosmetic_only": {"type": "boolean"},
        "damage": {"type": "array", "items": {"type": "string"}},
        "red_flags": {"type": "array", "items": {"type": "string"}},
        "matches_title": {"type": "boolean"},
        "km_seen": {"type": "integer", "description": "odometer reading if visible or stated, else 0"},
        "plate_seen": {"type": "string", "description": "license plate if readable, else empty"},
        "summary": {"type": "string"},
        "description_en": {"type": "string", "description": "English translation of the description"},
    },
    "required": ["condition", "cosmetic_only", "damage", "red_flags", "matches_title",
                 "km_seen", "plate_seen", "summary", "description_en"],
}

PROMPTS = {
    "scooter": """You check second-hand 50cc scooter listings from Marktplaats (Dutch) for a buyer
who only does cosmetic repairs (plastics, mirrors, lights) and basic maintenance (battery, spark plug, oil).

Listing title: {title}
Asking price: EUR {price}
Description (Dutch):
{description}

Look at the photos and the text. Report:
- condition: 1 (wreck) to 5 (like new)
- cosmetic_only: true if all visible/described damage is cosmetic: scratches, scuffs, cracked or broken
  plastics/fairings, mirrors, lights, indicators, seat, stickers, normal wear. Scratches are ALWAYS cosmetic.
  Example: a scooter that fell over with cracked side panels but rides fine = cosmetic_only true. false if you see or read about anything structural or mechanical: bent fork,
  bent handlebar, damaged frame, damaged wheel/rim, exhaust torn off, leaking fluids, engine problems.
  If there is no damage at all, cosmetic_only = true.
- damage: short list of damage you see or read about (English)
- red_flags: things that suggest a scam, stolen vehicle, hidden problems, or a different model than the
  title (e.g. no plate visible anywhere, stock photos, ignition lock damaged, "no papers", odometer looks
  replaced). Empty list if none.
- matches_title: do the photos show the scooter model in the title?
- km_seen: odometer reading if visible in a photo or stated, else 0
- plate_seen: license plate text if readable, else ""
- summary: one short sentence in English.
- description_en: faithful English translation of the Dutch description (max 120 words, keep all numbers,
  defects and conditions; no opinions).
Be strict: if unsure whether damage is structural, set cosmetic_only to false.""",
    "monitor": """You check second-hand computer monitor listings from Marktplaats (Dutch).

Listing title: {title}
Asking price: EUR {price}
Description (Dutch):
{description}

Look at the photos and the text. Report:
- condition: 1 (broken) to 5 (like new)
- cosmetic_only: true if the panel itself looks undamaged (scratches on the stand/bezel are fine).
  false if you see cracks, lines, stripes, dead areas, burn-in, or a missing stand/power supply.
- damage: short list of damage you see or read about (English)
- red_flags: stock photos only, screen never shown turned on, model differs from title, etc.
- matches_title: does it look like the monitor in the title?
- km_seen: always 0
- plate_seen: always ""
- summary: one short sentence in English.
- description_en: faithful English translation of the Dutch description (max 120 words, keep numbers).""",
    "electronics": """You check second-hand electronics listings from Marktplaats (Dutch).

Listing title: {title}
Asking price: EUR {price}
Description (Dutch):
{description}

Look at the photos and the text. Report:
- condition: 1 (broken) to 5 (like new)
- cosmetic_only: true if the device looks fully working and any damage is only light wear/scratches.
  false if you see a cracked screen, missing parts, signs of water damage, or a described defect.
- damage: short list of damage you see or read about (English)
- red_flags: stock photos only, box only, device never shown, model differs from title, locked/banned
  hints, price far too low to be real.
- matches_title: does the item in the photos match the title?
- km_seen: always 0
- plate_seen: always ""
- summary: one short sentence in English.
- description_en: faithful English translation of the Dutch description (max 120 words, keep numbers).""",
}


def _to_jpeg(data: bytes) -> bytes | None:
    """Return JPEG/PNG bytes Ollama can read, downscaled to max 1024px. None if unreadable."""
    try:
        from io import BytesIO

        from PIL import Image  # optional: pip install pillow
        img = Image.open(BytesIO(data))
        img = img.convert("RGB")
        img.thumbnail((896, 896))
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=85)
        return buf.getvalue()
    except ImportError:
        # without Pillow, only pass formats Ollama reads natively
        if data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n":
            return data
        return None
    except Exception:  # noqa: BLE001
        return None


def _fetch_images(urls: list[str], limit: int) -> list[str]:
    out = []
    headers = {"User-Agent": "Mozilla/5.0", "Accept": "image/jpeg,image/png;q=0.9,*/*;q=0.5"}
    with httpx.Client(timeout=20, follow_redirects=True, headers=headers) as c:
        for u in urls[:limit]:
            try:
                r = c.get(u)
                r.raise_for_status()
            except httpx.HTTPError as e:
                log.info("Image download failed %s: %s", u, e)
                continue
            img = _to_jpeg(r.content)
            if img is None:
                log.info("Skipping image in unsupported format (%s): %s",
                         r.headers.get("content-type"), u)
                continue
            out.append(base64.b64encode(img).decode())
    return out


def available(cfg) -> bool:
    try:
        r = httpx.get(cfg["ai"]["url"] + "/api/tags", timeout=5)
        names = [m.get("name", "") for m in r.json().get("models", [])]
        want = cfg["ai"]["model"]
        if not any(n == want or n.split(":")[0] == want.split(":")[0] for n in names):
            log.warning("Ollama is running but model %s is not pulled. Run: ollama pull %s", want, want)
            return False
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("Ollama not reachable at %s (%s)", cfg["ai"]["url"], e)
        return False


def check_listing(listing, item_type: str, cfg) -> dict | None:
    a = cfg["ai"]
    prompt = PROMPTS.get(item_type, PROMPTS["scooter"]).format(
        title=listing.title,
        price=f"{listing.price:.0f}" if listing.price is not None else "?",
        description=(listing.description or "")[:3000],
    )
    images = _fetch_images(listing.images, a.get("max_images", 4))
    msg = {"role": "user", "content": prompt}
    if images:
        msg["images"] = images
    body = {
        "model": a["model"],
        "messages": [msg],
        "format": SCHEMA,
        "stream": False,
        # 4 photos + prompt need ~5k tokens; Ollama's default context (4096) is too small
        # num_predict caps the answer: small models sometimes repeat a phrase until the JSON breaks
        # (seen in the log: an 18 KB unterminated string). repeat_penalty makes that rarer.
        "options": {"temperature": 0, "num_ctx": a.get("num_ctx", 8192),
                    "num_predict": a.get("max_output_tokens", 1200), "repeat_penalty": 1.1},
    }
    for attempt in ("with images", "text only"):
        try:
            r = httpx.post(a["url"] + "/api/chat", json=body, timeout=a.get("timeout_s", 180))
            if r.status_code == 400 and msg.get("images"):
                log.warning("Ollama rejected the request with images (%s), retrying text only",
                            r.text[:200])
                msg.pop("images")
                continue
            r.raise_for_status()
            content = r.json()["message"]["content"]
            try:
                result = json.loads(content)
            except ValueError:
                if attempt == "with images":
                    log.warning("AI answer for %s was not valid JSON (%d chars), retrying text only",
                                listing.id, len(content))
                    msg.pop("images", None)
                    continue
                raise
            result["images_used"] = len(msg.get("images", []))
            return result
        except Exception as e:  # noqa: BLE001
            body_txt = getattr(getattr(e, "response", None), "text", "")[:200]
            log.warning("AI check failed for %s: %s %s", listing.id, e, body_txt)
            return None
    return None


def translate(text: str, cfg) -> str | None:
    """Plain Dutch -> English translation with the local model (used when the full check fails)."""
    if not text:
        return None
    a = cfg["ai"]
    body = {
        "model": a["model"],
        "messages": [{"role": "user", "content":
                      "Translate this Dutch Marktplaats listing text to English. Keep every number, "
                      "defect and condition. Max 120 words. Reply with the translation only.\n\n"
                      + text[:2500]}],
        "stream": False,
        "options": {"temperature": 0},
    }
    try:
        r = httpx.post(a["url"] + "/api/chat", json=body, timeout=a.get("timeout_s", 180))
        r.raise_for_status()
        return r.json()["message"]["content"].strip()
    except Exception as e:  # noqa: BLE001
        log.info("Translation failed: %s", e)
        return None

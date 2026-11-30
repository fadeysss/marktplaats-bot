"""RDW open data lookup (free, no key needed): check a plate matches the listing."""
from __future__ import annotations

import httpx

URL = "https://opendata.rdw.nl/resource/m9d7-ebf2.json"

FIELDS = [
    ("merk", "Make"),
    ("handelsbenaming", "Model"),
    ("voertuigsoort", "Vehicle type"),
    ("datum_eerste_toelating", "First registered"),
    ("datum_tenaamstelling", "Current owner since"),
    ("maximale_constructiesnelheid", "Max speed (25 = blue, 45 = yellow plate)"),
    ("cilinderinhoud", "Engine cc"),
    ("eerste_kleur", "Colour"),
    ("wam_verzekerd", "Insured (WAM)"),
    ("export_indicator", "Exported"),
    ("tenaamstellen_mogelijk", "Transfer possible"),
    ("openstaande_terugroepactie_indicator", "Open recall"),
]


def normalize_plate(plate: str) -> str:
    return "".join(ch for ch in plate.upper() if ch.isalnum())


def lookup(plate: str) -> dict | None:
    p = normalize_plate(plate)
    r = httpx.get(URL, params={"kenteken": p}, timeout=15)
    r.raise_for_status()
    rows = r.json()
    return rows[0] if rows else None


def format_result(plate: str, row: dict | None) -> str:
    if row is None:
        return f"RDW: no vehicle found for {plate}. Wrong plate, or it doesn't exist. Red flag if the seller gave it."
    lines = [f"RDW info for {normalize_plate(plate)}:"]
    for key, label in FIELDS:
        if key in row:
            v = row[key]
            if key.startswith("datum_") and len(v) == 8:
                v = f"{v[6:8]}-{v[4:6]}-{v[:4]}"
            lines.append(f"  {label}: {v}")
    lines.append("Check it matches the listing (make, model, year). Stolen check: stopheling.nl / politie.nl (manual).")
    return "\n".join(lines)

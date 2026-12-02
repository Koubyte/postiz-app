"""Select editorial subjects from the live storefront's /api/products snapshot."""

import math
import re
import unicodedata
from urllib.parse import urlsplit


def plain(value):
    text = unicodedata.normalize("NFKD", str(value or "").casefold())
    return "".join(ch for ch in text if not unicodedata.combining(ch)).replace("’", "'").strip()


GUITARS = {
    "guitares acoustiques", "guitares classiques", "guitares electriques",
    "guitares electro-acoustiques", "guitares a resonateur", "lapsteel",
}
PIANOS = {
    "pianos numeriques meubles", "pianos numeriques portables", "pianos de scene",
    "pianos droits", "pianos a queue", "pianos acoustiques",
}
SPEAKERS = {
    ("sonorisation", "enceintes actives"), ("sonorisation", "enceintes passives"),
    ("sonorisation", "sonorisation portable"), ("sonorisation", "retours de scene"),
    ("mixage", "monitoring studio"),
}

# A pair of drivers, stands or speaker outputs does not establish a pair of finished speakers.
PAIR_LABEL = re.compile(r"(?:\((?:la )?paire\)|\|\s*(?:la )?paire\s*$|\bspeaker pair\b)")
PAIR_CONTENTS = re.compile(
    r"^(?:contenu(?: du carton)?\s*:\s*)?(?:une?\s+)?(?:paire\s+(?:d[e']\s*)?|"
    r"(?:(?:lot|set) de )?(?:deux|2)\s+(?:x\s+)?)"
    r"(?:enceintes|moniteurs|monitors|speakers)\b"
)
SOLD_AS_PAIR = re.compile(r"\b(?:vendu(?:e)?s?|commercialise(?:e)?s?|livre(?:e)?s?) (?:par|a la|en) paire\b")
UNIT_SALE = re.compile(r"\b(?:a l'unite|vendu(?:e)?s? separement|prix (?:a l'unite|unitaire)|sold individually|per unit)\b")
NON_SPEAKER = re.compile(
    r"^(?:(?:lot de (?:2|deux)|paire)\s+(?:d[e']\s*)?)?"
    r"(?:pieds?|supports?|pochettes?|housses?|fixations?|adaptateurs?|grilles?|cables?|tweeters?|haut[- ]parleurs?)\b"
)
ACCESSORY = re.compile(r"^(?:(?:jeu|set) de )?(?:cordes?|pupitre|housse|stand|support|pedale|banquette|tabouret|meuble pour|etui|micro pour)\b")
BUNDLE = re.compile(r"\b(?:pack|bundle|kit)\b")

# Only discard recognized finishes. Size, handedness, pickup layout and other
# remaining qualifiers must survive even when combined with a finish in one field.
FINISH = {
    "black", "white", "noir", "noire", "blanc", "blanche", "naturel", "naturelle", "natural",
    "walnut", "noyer", "ivoire", "ivory", "silver", "gold", "bleu", "blue", "green", "vert",
    "red", "rouge", "pink", "rose", "cream", "creme", "yellow", "jaune", "grey", "gray", "gris",
    "aqua", "coral", "teal", "purple", "violet", "sunburst", "honey", "burst", "fiesta", "olympic",
    "transparent", "translucent", "daphne", "satin", "mat", "matte", "gloss", "glossy",
    "birch", "sea", "foam", "deep", "sonic", "lake", "placid", "midnight", "metallic", "candy",
    "apple", "cola", "shell", "cherry", "antique", "3-color", "2-color",
}
PAIR_SUFFIX = re.compile(r"\s*\((?:la )?paire\)\s*$")

# These four right-handed finishes have different supplier handle/SKU formats.
# Also verified in the storefront's catalog/verified-finishes.ts. The left-handed
# GRX70QAL is a different instrument and deliberately retains its own model key.
GRX70QA_FINISHES = {
    "ibanez-grx70qa-sb-gio", "ibanez-gio-grx70qa-transparent-black-burst",
    "ibanez-grx70qa-gio-transparent-blue-burst", "ibanez-grx70qa-tvt-gio",
}


def product_kind(product, name, description, specs):
    category = product.get("categorySlug")
    subcategory = plain(product.get("subcategory"))
    title = plain(name)
    summary = plain(description)
    title_parts = title.split("|")
    item_title = title_parts[1].strip() if len(title_parts) > 1 and title_parts[0].strip() == plain(product.get("brand")) else title
    if BUNDLE.search(title) or ACCESSORY.match(summary) or ACCESSORY.match(item_title):
        return None
    if category == "guitares-basses" and subcategory in GUITARS:
        if not re.search(r"\b(basse|bass guitar|ukulele|mandoline|banjo)\b", title) and not re.match(r"(guitare )?basse\b", summary):
            return "guitar"
    if category == "pianos-claviers" and subcategory in PIANOS:
        return "piano"
    if (category, subcategory) in SPEAKERS:
        evidence = [summary, *(plain(s) for s in specs)]
        if (NON_SPEAKER.match(summary) or any(NON_SPEAKER.match(part.strip()) for part in title_parts) or BUNDLE.match(summary) or " + " in title
                or re.match(r"systeme (?:amplifie|de sonorisation|sono)\b", summary)
                or any(UNIT_SALE.search(line) for line in [title, *evidence])):
            return None
        if PAIR_LABEL.search(title) or any(PAIR_CONTENTS.match(s) or SOLD_AS_PAIR.search(s) for s in evidence):
            return "speaker_pair"
    return None


def model_key(product, kind):
    brand = plain(product.get("brand"))
    handle = product["id"]
    if handle in GRX70QA_FINISHES and brand == "ibanez":
        return "guitar:ibanez:gio grx70qa"
    parts = [PAIR_SUFFIX.sub("", plain(part)).strip() for part in product["name"].split("|")]
    if len(parts) > 1 and parts[0] == brand:
        parts = parts[1:]
    if not brand or not parts or not parts[0]:
        return f"{kind}:ref:{handle}"

    first = parts[0].split()
    while len(first) > 1 and first[-1] in FINISH:
        first.pop()
    qualifiers = [word for part in parts[1:] if part not in ("paire", "la paire")
                  for word in part.split() if word not in FINISH]
    model = " ".join(first + qualifiers)
    model = re.sub(r"(?<=[a-z])\s+(?=[0-9])", "", model)
    return f"{kind}:{brand}:{model}"


def review_candidates(raw_products):
    """Return one candidate per active handle. group_key groups cosmetic finishes.

    Candidates on supplier stock or on order are valid for new listings. Only
    available=True candidates can occupy a physical-store fallback slot.
    """
    if not isinstance(raw_products, list):
        raise ValueError("Instantané catalogue invalide.")
    candidates = []
    for product in raw_products:
        if not isinstance(product, dict) or product.get("isActive") is False or product.get("isDiscontinued"):
            continue
        handle = product.get("id")
        name = product.get("name")
        if not isinstance(handle, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", handle) or not isinstance(name, str) or not name.strip():
            continue
        specs = [s for s in (product.get("specs") or []) if isinstance(s, str) and s.strip()]
        description = str(product.get("description") or "")
        kind = product_kind(product, name, description, specs)
        if not kind:
            continue
        category = product["categorySlug"]
        section = "sono-light" if kind == "speaker_pair" else "instruments"
        quantity = product.get("stockQuantity")
        local = product.get("stockStatus") == "instock" and type(quantity) in (int, float) and math.isfinite(quantity) and quantity > 0
        image = product.get("image") or product.get("thumbnail") or ""
        if not isinstance(image, str) or not image.startswith("https://") or not urlsplit(image).hostname:
            image = ""
        candidates.append({
            "id": handle, "group_key": model_key(product, kind), "kind": kind, "title": name,
            "category": category, "subcategory": product["subcategory"], "brand": product.get("brand") or "",
            "url": f"https://planetelaser.fr/{section}/{category}/{handle}",
            "ean": str(product.get("ean") or ""), "mpn": str(product.get("mpn") or ""),
            "description": description[:1000], "specs": specs[:40], "thumbnail": image,
            "image_mask_required": bool(product.get("supplierImageMaskRequired") or product.get("image_mask_required") or any(
                (v.get("dropship") or {}).get("image_mask_required") for v in (product.get("variants") or []) if isinstance(v, dict))),
            "stock_status": product.get("stockStatus"), "available": local,
            "stock_quantity": int(quantity) if local else 0, "external": False,
        })
    return sorted(candidates, key=lambda row: row["id"])

#!/usr/bin/env python3
"""
Official AI Model Catalog Updater
---------------------------------
Reads ONLY official sources from OpenAI, Google Gemini, and Anthropic to detect
new official model launches (no rumors, leaks, or third-party trackers):

1. OpenAI official RSS:        https://openai.com/news/rss.xml
2. Google Gemini official RSS: https://blog.google/products/gemini/rss/
3. Anthropic official News:    https://www.anthropic.com/news
   (Anthropic does not provide an official native RSS feed, so this script
    reads Anthropic's official newsroom page directly.)

Updates `models.json` ONLY when a genuinely new official model launch is
detected. When there are no new releases, `models.json` is left untouched so
GitHub Actions does not create empty commits.
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import re
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from email.utils import parsedate_to_datetime
from typing import Iterable

REPO_ROOT = Path(__file__).resolve().parent.parent
MODELS_JSON_PATH = REPO_ROOT / "models.json"

USER_AGENT = "TuGuiaDeIA-CatalogUpdater/1.0 (+https://github.com)"
HTTP_TIMEOUT_SECONDS = 20

# Verified official sources only
OPENAI_RSS_URL = "https://openai.com/news/rss.xml"
GEMINI_RSS_URL = "https://blog.google/products/gemini/rss/"
ANTHROPIC_NEWS_URL = "https://www.anthropic.com/news"

LAUNCH_KEYWORDS_RE = re.compile(
    r"\b(introducing|announcing|meet|launch(?:ing|ed)?|releas(?:ing|ed)?|"
    r"new\s+model|now\s+available|unveil(?:ing|ed)?|presenting)\b",
    re.IGNORECASE,
)

# Exclude non-launch articles, safety/policy posts, previews, or rumors
EXCLUDE_KEYWORDS_RE = re.compile(
    r"\b(rumor|leak|speculation|policy|safety\s+report|partnership|"
    r"funding|hiring|lawsuit|podcast|webinar|event|summit|economic\s+index|"
    r"system\s+card\s+addendum|deprecation|retiring)\b",
    re.IGNORECASE,
)

FAMILY_MODEL_PATTERNS: dict[str, list[re.Pattern[str]]] = {
    "chatgpt": [
        re.compile(r"\b(GPT-\d+(?:\.\d+)?(?:\s+(?:Pro|Mini|Nano|Turbo|Codex|[A-Z][a-z]{2,12}))?)\b"),
        re.compile(r"\b(o\d+(?:-(?:mini|pro|preview))?)\b"),
    ],
    "gemini": [
        re.compile(
            r"\b(Gemini\s+\d+(?:\.\d+)?(?:\s+(?:Pro|Flash-Lite|Flash|Ultra|Nano|Thinking|[A-Z][a-z]{2,12}))?)\b"
        ),
    ],
    "claude": [
        re.compile(
            r"\b(Claude\s+(?:Opus|Sonnet|Haiku|[A-Z][a-z]{2,12})\s+\d+(?:\.\d+)?)\b"
        ),
        re.compile(
            r"\b(Claude\s+\d+(?:\.\d+)?\s+(?:Opus|Sonnet|Haiku|[A-Z][a-z]{2,12}))\b"
        ),
    ],
}

# Words that should never be treated as part of a model's proper name
TRAILING_STOPWORDS = {
    "For", "With", "And", "The", "In", "On", "To", "From", "Is", "Now",
    "Available", "Model", "Models", "Update", "Release", "Preview", "Api",
}


# --- Strict current-catalog filter -------------------------------------------
# Old articles in official feeds mention retired models (GPT-2, GPT-3,
# GPT-4.5, ...). Never (re)add legacy models, and purge auto-detected legacy
# entries already present. Curated entries are never purged automatically.
LEGACY_MODEL_NAMES = {
    "gpt2", "gpt3", "gpt35", "gpt35turbo", "gpt4", "gpt4turbo", "gpt41",
    "gpt41mini", "gpt41nano", "gpt45", "gpt45system", "gpt4o", "gpt4omini",
    "o1", "o1mini", "o1pro", "o3", "o3mini", "o4mini",
}
# Minimum versions accepted for NEW auto-detected models, per family.
# Raise these as generations move on; anything below is treated as legacy.
MIN_GPT_VERSION = 6.3
MIN_O_VERSION = 5
MIN_GEMINI_VERSION = 4.0
MIN_CLAUDE_VERSION = 5.2
# Ignore launch announcements older than this (old feed items resurfacing).
MAX_ANNOUNCEMENT_AGE_DAYS = 180


def is_legacy_model(family_id: str, model_name: str) -> bool:
    norm = normalize_model_name(model_name)
    if norm in LEGACY_MODEL_NAMES or norm.endswith("system"):
        return True
    lower = model_name.lower()
    if family_id == "chatgpt":
        m = re.search(r"gpt-(\d+(?:\.\d+)?)", lower)
        if m:
            return float(m.group(1)) < MIN_GPT_VERSION
        m = re.search(r"\bo(\d+)\b", lower)
        if m:
            return int(m.group(1)) < MIN_O_VERSION
    elif family_id == "gemini":
        m = re.search(r"gemini\s+(\d+(?:\.\d+)?)", lower)
        if m:
            return float(m.group(1)) < MIN_GEMINI_VERSION
    elif family_id == "claude":
        m = re.search(r"(\d+(?:\.\d+)?)\s*$", lower)
        if m:
            return float(m.group(1)) < MIN_CLAUDE_VERSION
    return False


def is_auto_detected(model: dict) -> bool:
    tagline = model.get("tagline") or {}
    return "detectado automáticamente" in str(tagline.get("es", "")) or \
        "detected official" in str(tagline.get("en", ""))


@dataclass(frozen=True)
class OfficialItem:
    family_id: str
    title: str
    link: str
    summary: str = ""
    published: dt.datetime | None = None


class AnthropicNewsParser(HTMLParser):
    """Minimal stdlib HTML parser for https://www.anthropic.com/news links & headings."""

    def __init__(self) -> None:
        super().__init__()
        self.items: list[tuple[str, str]] = []
        self._current_href: str | None = None
        self._text_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            attr_map = dict(attrs)
            href = attr_map.get("href") or ""
            if href.startswith("/news/") and len(href) > len("/news/"):
                self._current_href = f"https://www.anthropic.com{href}"
                self._text_parts = []

    def handle_data(self, data: str) -> None:
        if self._current_href is not None:
            cleaned = data.strip()
            if cleaned:
                self._text_parts.append(cleaned)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._current_href is not None:
            text = " ".join(self._text_parts).strip()
            if text:
                self.items.append((text, self._current_href))
            self._current_href = None
            self._text_parts = []


def fetch_url(url: str) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/rss+xml, application/xml, text/xml, text/html;q=0.9",
        },
    )
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as response:
        charset = response.headers.get_content_charset() or "utf-8"
        return response.read().decode(charset, errors="replace")


def parse_rss_feed(xml_text: str, family_id: str) -> list[OfficialItem]:
    items: list[OfficialItem] = []
    root = ET.fromstring(xml_text)

    # Support both RSS 2.0 (<item>) and Atom (<entry>)
    for elem in root.iter():
        tag = elem.tag.rsplit("}", 1)[-1].lower()
        if tag not in {"item", "entry"}:
            continue

        title = ""
        link = ""
        summary = ""
        published = None
        for child in elem:
            child_tag = child.tag.rsplit("}", 1)[-1].lower()
            if child_tag == "title" and child.text:
                title = html.unescape(child.text.strip())
            elif child_tag == "link":
                if child.text and child.text.strip():
                    link = child.text.strip()
                elif child.attrib.get("href"):
                    link = child.attrib["href"].strip()
            elif child_tag in {"pubdate", "published", "updated", "date"} and child.text:
                try:
                    published = parsedate_to_datetime(child.text.strip())
                except (TypeError, ValueError):
                    try:
                        published = dt.datetime.fromisoformat(child.text.strip().replace("Z", "+00:00"))
                    except ValueError:
                        published = None
            elif child_tag in {"description", "summary"} and child.text:
                summary = html.unescape(re.sub(r"<[^>]+>", " ", child.text)).strip()

        if title:
            items.append(OfficialItem(family_id=family_id, title=title, link=link, summary=summary, published=published))

    return items


def fetch_official_items() -> tuple[list[OfficialItem], int]:
    collected: list[OfficialItem] = []
    successful_sources = 0

    sources = [
        ("chatgpt", OPENAI_RSS_URL, "rss"),
        ("gemini", GEMINI_RSS_URL, "rss"),
        ("claude", ANTHROPIC_NEWS_URL, "anthropic_html"),
    ]

    for family_id, url, kind in sources:
        try:
            raw = fetch_url(url)
            if kind == "rss":
                parsed = parse_rss_feed(raw, family_id)
            else:
                parser = AnthropicNewsParser()
                parser.feed(raw)
                parsed = [
                    OfficialItem(family_id=family_id, title=title, link=link)
                    for title, link in parser.items
                ]
            successful_sources += 1
            print(f"[INFO] {family_id}: read {len(parsed)} official items from {url}")
            collected.extend(parsed)
        except (urllib.error.URLError, TimeoutError, ET.ParseError, OSError) as exc:
            print(f"[WARN] Could not read official source {url}: {exc}", file=sys.stderr)

    return collected, successful_sources


def normalize_model_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", name.lower())


def clean_extracted_name(raw_name: str) -> str:
    tokens = raw_name.strip().split()
    while len(tokens) > 2 and tokens[-1].capitalize() in TRAILING_STOPWORDS:
        tokens.pop()
    return " ".join(tokens)


def extract_candidate_models(items: Iterable[OfficialItem]) -> list[tuple[str, str, OfficialItem]]:
    """
    Returns (family_id, model_name, source_item) for official launch announcements only.
    """
    candidates: list[tuple[str, str, OfficialItem]] = []
    seen_normalized: set[str] = set()

    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=MAX_ANNOUNCEMENT_AGE_DAYS)
    for item in items:
        if item.published is not None:
            published = item.published
            if published.tzinfo is None:
                published = published.replace(tzinfo=dt.timezone.utc)
            if published < cutoff:
                continue
        text_to_check = f"{item.title} {item.summary[:240]}"
        if EXCLUDE_KEYWORDS_RE.search(item.title):
            continue
        if not LAUNCH_KEYWORDS_RE.search(text_to_check):
            continue

        patterns = FAMILY_MODEL_PATTERNS.get(item.family_id, [])
        for pattern in patterns:
            for match in pattern.finditer(item.title):
                model_name = clean_extracted_name(match.group(1))
                norm = normalize_model_name(model_name)
                if len(norm) < 4 or norm in seen_normalized:
                    continue
                if is_legacy_model(item.family_id, model_name):
                    print(f"[SKIP] Legacy model ignored: {model_name}")
                    continue
                seen_normalized.add(norm)
                candidates.append((item.family_id, model_name, item))

    return candidates


def slugify_model_id(family_id: str, model_name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", model_name.lower()).strip("_")
    if not slug.startswith(family_id):
        slug = f"{family_id}_{slug}"
    return slug


def build_new_model_entry(family_id: str, model_name: str, item: OfficialItem) -> dict:
    """
    Builds a schema-compatible bilingual entry using conservative, factual defaults
    (never inventing unverified token limits, pricing tiers, or unconfirmed benchmarks).
    """
    lower_name = model_name.lower()

    if any(k in lower_name for k in ("mini", "nano", "haiku", "flash", "lite", "fast")):
        consumption = "LOW"
        reasoning = "FAST"
        consumption_label = {
            "es": "Consumo bajo · Modelo ágil de lanzamiento reciente",
            "en": "Low usage · Newly launched fast model",
        }
        reasoning_rec = {
            "es": "Pensado para respuestas rápidas y tareas cotidianas según el anuncio oficial.",
            "en": "Built for fast replies and everyday tasks per the official launch announcement.",
        }
        speed_desc = {
            "es": "Prioriza la rapidez y la eficiencia en consultas frecuentes.",
            "en": "Prioritizes speed and efficiency for frequent requests.",
        }
        tasks = ["daily_questions", "coding"]
    elif any(k in lower_name for k in ("opus", "ultra", "pro", "o3", "o4", "thinking")):
        consumption = "HIGH"
        reasoning = "DEEP"
        consumption_label = {
            "es": "Consumo alto · Nuevo modelo de máxima capacidad",
            "en": "High usage · Newly launched flagship model",
        }
        reasoning_rec = {
            "es": "Orientado a razonamiento avanzado y tareas exigentes según el anuncio oficial.",
            "en": "Designed for advanced reasoning and demanding tasks per the official announcement.",
        }
        speed_desc = {
            "es": "Prioriza la profundidad de análisis sobre la inmediatez.",
            "en": "Prioritizes analytical depth over instant speed.",
        }
        tasks = ["complex_architecture", "research", "coding"]
    else:
        consumption = "MEDIUM"
        reasoning = "BALANCED"
        consumption_label = {
            "es": "Consumo medio · Nuevo lanzamiento oficial",
            "en": "Medium usage · Newly announced official model",
        }
        reasoning_rec = {
            "es": "Equilibrio general para trabajo diario; revisa la ficha oficial para detalles de uso.",
            "en": "General everyday balance; check the official release post for detailed guidance.",
        }
        speed_desc = {
            "es": "Equilibrado: diseñado para combinar agilidad y calidad general.",
            "en": "Balanced: designed to combine responsiveness and overall quality.",
        }
        tasks = ["daily_questions", "coding", "research"]

    plans_by_family = {
        "gemini": {
            "es": "Consulta disponibilidad actual en los planes oficiales de Google Gemini.",
            "en": "Check current availability on official Google Gemini plans.",
        },
        "claude": {
            "es": "Consulta disponibilidad actual en los planes oficiales de Anthropic Claude.",
            "en": "Check current availability on official Anthropic Claude plans.",
        },
        "chatgpt": {
            "es": "Consulta disponibilidad actual en los planes oficiales de OpenAI ChatGPT.",
            "en": "Check current availability on official OpenAI ChatGPT plans.",
        },
    }

    return {
        "id": slugify_model_id(family_id, model_name),
        "familyId": family_id,
        "name": model_name,
        "access": "PAID",
        "tagline": {
            "es": "Lanzamiento oficial detectado automáticamente",
            "en": "Newly detected official model release",
        },
        "consumptionLevel": consumption,
        "consumptionLabel": consumption_label,
        "reasoningTier": reasoning,
        "reasoningRecommendation": reasoning_rec,
        "mainUse": {
            "es": f"Nuevo modelo anunciado oficialmente ({item.title}). Consulta la publicación oficial para conocer todos los casos de uso confirmados.",
            "en": f"Newly announced official model ({item.title}). Check the official release post for all confirmed use cases.",
        },
        "practicalExample": {
            "es": f"«Explícame en qué mejora {model_name} frente a las versiones anteriores y cuándo conviene usarlo.»",
            "en": f"\"Explain how {model_name} improves over previous versions and when it is best to use it.\"",
        },
        "supportedInputs": {
            "es": "Texto, imágenes y documentos (según las funciones oficiales activas en tu plan).",
            "en": "Text, images, and documents (depending on official features active in your plan).",
        },
        "contextCapacity": {
            "es": "Variable según el plan: consulta las especificaciones oficiales confirmadas.",
            "en": "Varies by plan: check confirmed official specifications.",
        },
        "speedDepthBalance": speed_desc,
        "availablePlans": plans_by_family[family_id],
        "honestTake": {
            "es": f"Punto fuerte: novedad oficial recién lanzada ({item.title}). Evítalo para tareas críticas hasta revisar los detalles completos en la documentación oficial.",
            "en": f"Strength: newly launched official release ({item.title}). Skip it for mission-critical work until you review full details in official docs.",
        },
        "recommendedTasks": tasks,
    }


def validate_catalog(catalog: dict) -> None:
    required_top_keys = {"schemaVersion", "lastVerified", "families", "models", "recommendations"}
    missing = required_top_keys - set(catalog.keys())
    if missing:
        raise ValueError(f"Catalog missing required keys: {sorted(missing)}")
    if not isinstance(catalog["models"], list) or not catalog["models"]:
        raise ValueError("Catalog 'models' must be a non-empty list.")
    seen_ids: set[str] = set()
    for model in catalog["models"]:
        model_id = model.get("id")
        if not model_id or model_id in seen_ids:
            raise ValueError(f"Invalid or duplicate model id: {model_id!r}")
        seen_ids.add(model_id)


def update_catalog(dry_run: bool = False) -> int:
    catalog = json.loads(MODELS_JSON_PATH.read_text(encoding="utf-8"))
    validate_catalog(catalog)

    before = len(catalog["models"])
    catalog["models"] = [
        m for m in catalog["models"]
        if not (is_auto_detected(m) and is_legacy_model(m.get("familyId", ""), m.get("name", "")))
    ]
    removed = before - len(catalog["models"])
    if removed:
        print(f"[PURGE] Removed {removed} legacy auto-detected model(s).")

    existing_names = {normalize_model_name(m["name"]) for m in catalog["models"]}
    existing_ids = {m["id"] for m in catalog["models"]}

    items, successful_sources = fetch_official_items()
    candidates = extract_candidate_models(items)

    added: list[dict] = []
    for family_id, model_name, source_item in candidates:
        norm_name = normalize_model_name(model_name)
        candidate_id = slugify_model_id(family_id, model_name)
        if norm_name in existing_names or candidate_id in existing_ids:
            continue

        entry = build_new_model_entry(family_id, model_name, source_item)
        catalog["models"].append(entry)
        existing_names.add(norm_name)
        existing_ids.add(candidate_id)
        added.append(entry)
        print(f"[NEW] Added {entry['name']} ({family_id}) from: {source_item.link}")

    today_str = dt.datetime.now(dt.timezone.utc).strftime("%d/%m/%Y")
    date_changed = successful_sources > 0 and catalog.get("lastVerified") != today_str

    if not added and not removed and not date_changed:
        print("[INFO] No new official model releases and lastVerified is already up to date.")
        return 0

    if successful_sources > 0:
        catalog["lastVerified"] = today_str
    validate_catalog(catalog)

    if dry_run:
        print(
            f"[DRY-RUN] Would remove {removed} legacy and add {len(added)} model(s) and set lastVerified={catalog['lastVerified']}."
        )
        return 0

    serialized = json.dumps(catalog, ensure_ascii=False, indent=2) + "\n"
    temp_path = MODELS_JSON_PATH.with_suffix(".json.tmp")
    temp_path.write_text(serialized, encoding="utf-8")
    temp_path.replace(MODELS_JSON_PATH)
    print(
        f"[OK] Updated {MODELS_JSON_PATH.name} "
        f"(removed legacy: {removed}, new models: {len(added)}, lastVerified: {catalog['lastVerified']})."
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Update models.json from official AI feeds.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Check official feeds without modifying models.json.",
    )
    args = parser.parse_args()
    return update_catalog(dry_run=args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())


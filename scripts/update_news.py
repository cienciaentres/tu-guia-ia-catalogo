#!/usr/bin/env python3
"""Actualiza news.json con novedades oficiales de Anthropic, Gemini y OpenAI.

Independiente de update_catalog.py / models.json: no los lee ni los toca.
Biblioteca estándar + deep-translator (gratuita, sin clave de API) para
añadir title_es/summary_es; si la librería falta o una traducción falla,
se deja el texto original en inglés y el script sigue.

Fuentes oficiales:
- OpenAI:    RSS https://openai.com/news/rss.xml
- Gemini:    RSS https://blog.google/products/gemini/rss/
             + DeepMind https://deepmind.google/blog/feed/basic/
               (anuncios de modelos; se guarda como company "gemini")
- Anthropic: no publica RSS (comprobado: /news/rss.xml y /rss.xml dan 404),
             así que se lee su página oficial https://www.anthropic.com/news
             y la fecha de cada noticia de su meta article:published_time.
"""
import gzip
import html
import json
import re
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "news.json"
MAX_ITEMS = 20
UA = {"User-Agent": "Mozilla/5.0 (compatible; tu-guia-ia-news/1.0)"}

RSS_SOURCES = [
    ("openai", "https://openai.com/news/rss.xml"),
    ("gemini", "https://blog.google/products/gemini/rss/"),
    ("gemini", "https://deepmind.google/blog/feed/basic/"),
]
ANTHROPIC_NEWS = "https://www.anthropic.com/news"

try:
    from deep_translator import GoogleTranslator
except Exception:  # sin la librería, title_es/summary_es = original
    GoogleTranslator = None


def translate_es(text):
    """Traduce a español; ante cualquier fallo devuelve el original."""
    if not text or GoogleTranslator is None:
        return text
    for attempt in range(2):
        try:
            result = GoogleTranslator(source="auto",
                                      target="es").translate(text)
            time.sleep(0.6)  # Google limita a ~5 peticiones/segundo
            return result.strip() if result and result.strip() else text
        except Exception as exc:
            if attempt == 1:
                print(f"Aviso: traducción falló, dejo original: {exc}",
                      file=sys.stderr)
                return text
            time.sleep(3)  # espera ante límite temporal


def add_spanish(items):
    fallbacks = 0
    for i, item in enumerate(items):
        title_es = translate_es(item["title"])
        summary_es = translate_es(item["summary"])
        if title_es == item["title"] and item["title"]:
            fallbacks += 1
        items[i] = {
            "title": item["title"],
            "title_es": title_es,
            "company": item["company"],
            "published_at": item["published_at"],
            "summary": item["summary"],
            "summary_es": summary_es,
            "url": item["url"],
        }
    if GoogleTranslator is None:
        print("Aviso: deep-translator no instalado; "
              "title_es/summary_es quedan en inglés.", file=sys.stderr)
    return fallbacks
# Categorías del listado de Anthropic que no son noticias
ANTHROPIC_SKIP = {
    "announcements", "features", "safeguards", "security", "policy",
    "partnerships", "product",
}


def fetch(url):
    req = urllib.request.Request(url, headers=UA)
    # Timeout corto por fuente: si una tarda o falla, las demás siguen.
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = resp.read()
        # DeepMind a veces sirve el feed en gzip sin avisar en cabeceras.
        if data[:2] == b"\x1f\x8b":
            data = gzip.decompress(data)
        return data.decode("utf-8", "ignore")


def clean(text, limit=240):
    text = html.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:") + "…"
    return text


def parse_date(value):
    value = (value or "").strip()
    if not value:
        return None
    try:  # RFC 822, típico de RSS: Wed, 17 Dec 2026 00:00:00 GMT
        dt = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        try:  # ISO 8601
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def from_rss(company, url):
    items = []
    root = ET.fromstring(fetch(url))
    for item in root.iter("item"):
        title = clean(item.findtext("title"))
        link = (item.findtext("link") or "").strip()
        date = parse_date(item.findtext("pubDate"))
        summary = clean(item.findtext("description"))
        if title and link and date:
            items.append({
                "title": title,
                "company": company,
                "published_at": date.isoformat().replace("+00:00", "Z"),
                "summary": summary,
                "url": link,
            })
    return items


def from_anthropic(limit=10):
    page = re.sub(r"<script.*?</script>", " ", fetch(ANTHROPIC_NEWS), flags=re.S)
    found = {}  # slug -> {"title":..., "summary":...}
    for href, body in re.findall(r'<a[^>]+href="(/news/[^"]+)"[^>]*>(.*?)</a>',
                                 page, flags=re.S):
        slug = href.rsplit("/", 1)[-1]
        if slug in ANTHROPIC_SKIP:
            continue
        text = clean(body, limit=1000)
        if len(text) < 15:
            continue
        entry = found.setdefault(slug, {"title": "", "summary": ""})
        # En el listado cada noticia aparece como título y como resumen;
        # el texto más corto es el título y el más largo el resumen.
        if not entry["title"] or len(text) < len(entry["title"]):
            if entry["title"] and len(entry["title"]) > len(entry["summary"]):
                entry["summary"] = entry["title"]
            entry["title"] = text
        elif len(text) > len(entry["summary"]):
            entry["summary"] = text

    items = []
    for slug, entry in list(found.items())[:limit]:
        url = f"https://www.anthropic.com/news/{slug}"
        try:
            article = fetch(url)
        except Exception as exc:  # una noticia caída no tumba el resto
            print(f"Aviso: no pude leer {url}: {exc}", file=sys.stderr)
            continue
        match = re.search(
            r'article:published_time"\s+content="([^"]+)"', article)
        date = parse_date(match.group(1)) if match else None
        if not date or not entry["title"]:
            continue
        summary = entry["summary"]
        if summary == entry["title"]:
            summary = ""
        items.append({
            "title": clean(entry["title"]),
            "company": "anthropic",
            "published_at": date.isoformat().replace("+00:00", "Z"),
            "summary": clean(summary),
            "url": url,
        })
    return items


def main():
    news, errors = [], []
    for company, url in RSS_SOURCES:
        try:
            news += from_rss(company, url)
        except Exception as exc:
            errors.append(f"{url}: {exc}")
    try:
        news += from_anthropic()
    except Exception as exc:
        errors.append(f"{ANTHROPIC_NEWS}: {exc}")

    for err in errors:
        print(f"Aviso: fuente no disponible: {err}", file=sys.stderr)
    if not news:
        print("Error: ninguna fuente devolvió noticias; no toco news.json.",
              file=sys.stderr)
        return 1

    # Sin duplicados (por URL) y ordenadas de más reciente a más antigua.
    # Primero las que traen resumen, para que al deduplicar por título
    # (p. ej. DeepMind y blog.google anuncian lo mismo) quede la completa.
    seen, unique = set(), []
    ordered = sorted(news, key=lambda n: (n["published_at"][:10],
                                           bool(n["summary"]),
                                           n["published_at"]), reverse=True)
    for item in ordered:
        key = re.sub(r"\W+", "", item["title"].lower())
        if item["url"] not in seen and key not in seen:
            seen.add(item["url"])
            seen.add(key)
            unique.append(item)
    unique.sort(key=lambda n: n["published_at"], reverse=True)
    unique = unique[:MAX_ITEMS]
    fallbacks = add_spanish(unique)
    if fallbacks:
        print(f"Aviso: {fallbacks} títulos quedaron sin traducir "
              "(respaldo en inglés).", file=sys.stderr)

    payload = {
        "updated_at": datetime.now(timezone.utc)
        .isoformat(timespec="seconds").replace("+00:00", "Z"),
        "count": len(unique),
        "news": unique,
    }
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    print(f"news.json actualizado: {len(unique)} noticias "
          f"({', '.join(sorted({n['company'] for n in unique}))}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())

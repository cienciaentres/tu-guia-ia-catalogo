#!/usr/bin/env python3
"""Actualiza news.json con novedades oficiales de Anthropic, Gemini y OpenAI.

Independiente de update_catalog.py / models.json: no los lee ni los toca.
Biblioteca estándar + traducción OFFLINE con el modelo en->es de Argos
Translate (ctranslate2 + sentencepiece, gratuito y sin clave) para añadir
title_es/summary_es. Se probó deep-translator/GoogleTranslator y MyMemory
y ambos devuelven 429 TooManyRequests desde IPs compartidas (VM y GitHub
Actions), así que se traduce en local con el modelo, sin depender de
límites de ningún servicio. Si faltan las librerías, el modelo no se puede
descargar o una traducción falla, se deja el texto original en inglés y
el script sigue.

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
import io
import json
import os
import re
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "news.json"
MAX_PER_COMPANY = 8  # al menos las 8 más recientes de cada compañía
UA = {"User-Agent": "Mozilla/5.0 (compatible; tu-guia-ia-news/1.0)"}

RSS_SOURCES = [
    ("openai", "https://openai.com/news/rss.xml"),
    ("gemini", "https://blog.google/products/gemini/rss/"),
    ("gemini", "https://deepmind.google/blog/feed/basic/"),
]
ANTHROPIC_NEWS = "https://www.anthropic.com/news"

# --- Traducción offline en->es (modelo de Argos Translate) -----------------
# Solo hacen falta ctranslate2 + sentencepiece (sin stanza/torch, que es lo
# que hace pesado a argostranslate completo). El paquete .argosmodel es un
# zip con el modelo ctranslate2 y el sentencepiece; se descarga una vez
# (~84 MB) a la caché y se reutiliza (en Actions, con actions/cache).
ARGOS_MODEL_URL = "https://argos-net.com/v1/translate-en_es-1_0.argosmodel"
ARGOS_CACHE = Path(os.environ.get(
    "ARGOS_MODEL_DIR",
    Path.home() / ".cache" / "tu-guia-ia" / "translate-en_es"))


class OfflineTranslator:
    """Traduce en->es en local; si algo falla, translate() devuelve None."""

    def __init__(self):
        import ctranslate2
        import sentencepiece as spm

        model_dir = self._ensure_model()
        self.sp = spm.SentencePieceProcessor(
            model_file=str(model_dir / "sentencepiece.model"))
        self.translator = ctranslate2.Translator(
            str(model_dir / "model"), device="cpu")

    @staticmethod
    def _ensure_model():
        model_dir = ARGOS_CACHE / "en_es"
        if (model_dir / "model" / "model.bin").exists():
            return model_dir
        print("Descargando modelo de traducción en->es (~84 MB)…",
              file=sys.stderr)
        req = urllib.request.Request(ARGOS_MODEL_URL, headers=UA)
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = resp.read()
        ARGOS_CACHE.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            # Solo el modelo y el sentencepiece; stanza/ no hace falta.
            for name in zf.namelist():
                if name.startswith("en_es/model/") or \
                        name == "en_es/sentencepiece.model":
                    zf.extract(name, ARGOS_CACHE)
        return model_dir

    def translate(self, text):
        if not text:
            return text
        # Por frases: el modelo rinde mejor con frases sueltas.
        pieces = [p for p in re.split(r"(?<=[.!?])\s+", text) if p.strip()]
        batch = [self.sp.encode(p, out_type=str) for p in pieces]
        results = self.translator.translate_batch(batch, beam_size=4)
        out = " ".join(
            self.sp.decode(r.hypotheses[0]).strip()
            for r in results if r.hypotheses)
        return out.strip() or None


# Glosario protegido: nombres y siglas que el traductor nunca debe tocar
# (Anthropic salía como «Antrópico», AI R&D y Class A quedaban destrozados).
# Se sustituyen por marcadores ZQXnZQX antes de traducir y se restauran
# (@@n@@ lo destroza el modelo; ZQXnZQX sobrevive intacto, probado)
# después; Class A se restaura ya en español como «Clase A».
PROTECTED_TERMS = [
    ("Google Gemini", "Google Gemini"),
    ("AI R&D", "AI R&D"),
    ("Class A", "Clase A"),
    ("Anthropic", "Anthropic"),
    ("OpenAI", "OpenAI"),
    ("DeepMind", "DeepMind"),
    ("ChatGPT", "ChatGPT"),
    ("Claude", "Claude"),
    ("Opus", "Opus"),
    ("Sonnet", "Sonnet"),
    ("Haiku", "Haiku"),
    ("PBC", "PBC"),
    ("IPO", "IPO"),
]
_PROTECTED_RE = [
    (re.compile(r"\b" + re.escape(term) + r"\b", re.IGNORECASE), restored)
    for term, restored in PROTECTED_TERMS
]
# Limpieza posterior por si algo se escapa: nunca «Antrópico».
_ANTHROPIC_FIX_RE = re.compile(r"\bantr[oó]pic[oa]s?\b", re.IGNORECASE)


def _protect(text):
    """Sustituye términos protegidos por ZQXnZQX; devuelve (texto, lista)."""
    found = []

    def repl(match, restored):
        found.append(restored)
        return f"ZQX{len(found) - 1}ZQX"

    for pattern, restored in _PROTECTED_RE:
        text = pattern.sub(lambda m, r=restored: repl(m, r), text)
    return text, found


def _restore(text, found):
    for i, restored in enumerate(found):
        # Insensible a mayúsculas: las variantes de reintento lo bajan.
        text = re.sub(r"ZQX\s*" + str(i) + r"\s*ZQX", restored, text,
                      flags=re.IGNORECASE)
    return _ANTHROPIC_FIX_RE.sub("Anthropic", text)


def _sentence_case(text):
    """'Advancing the Model Hardware Standard with Arm' ->
    'Advancing the model hardware standard with Arm' (conserva siglas)."""
    words = text.split()
    out = []
    for i, w in enumerate(words):
        core = w.strip(".,;:!?()\"'")
        if i and core[:1].isupper() and not core.isupper() and \
                core.lower() not in ("arm",):
            w = w[:1].lower() + w[1:]
        out.append(w)
    return " ".join(out)


def translate_with_retry(translator, original):
    """Traduce; si queda idéntico al inglés, reintenta con variantes
    (punto final, minúsculas tipo frase) tras una pausa breve antes de
    rendirse y dejar el inglés como respaldo."""
    protected, found = _protect(original)
    original, raw_original = protected, original
    variants = [original]
    if not original.rstrip().endswith((".", "!", "?")):
        variants.append(original.rstrip() + ".")
    sc = _sentence_case(original)
    if sc != original:
        variants.append(sc)
    if original.lower() != original:
        variants.append(original.lower())
    for attempt, variant in enumerate(variants):
        if attempt:
            time.sleep(0.3)
        try:
            result = translator.translate(variant)
        except Exception as exc:
            print(f"Aviso: traducción falló, reintento: {exc}",
                  file=sys.stderr)
            continue
        if not result:
            continue
        result = result.strip()
        # Quita el punto que añadimos nosotros si el original no lo tenía.
        if variant.endswith(".") and not original.rstrip().endswith(".") \
                and result.endswith("."):
            result = result[:-1].rstrip()
        if result.lower() != original.lower():
            # Recupera la mayúscula inicial si la variante iba en minúscula.
            if raw_original[:1].isupper() and result[:1].islower():
                result = result[:1].upper() + result[1:]
            return _restore(result, found)
    return None


def add_spanish(items):
    try:
        translator = OfflineTranslator()
    except Exception as exc:
        print(f"Aviso: sin traductor offline ({exc}); "
              "title_es/summary_es quedan en inglés.", file=sys.stderr)
        translator = None
    fallbacks = 0
    for i, item in enumerate(items):
        translated = {}
        for field in ("title", "summary"):
            original = item[field]
            result = None
            if translator is not None and original:
                result = translate_with_retry(translator, original)
            if original and not result:
                fallbacks += 1
            translated[field] = result or original
        items[i] = {
            "title": item["title"],
            "title_es": translated["title"],
            "company": item["company"],
            "published_at": item["published_at"],
            "summary": item["summary"],
            "summary_es": translated["summary"],
            "url": item["url"],
        }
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


def from_anthropic(limit=16):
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
    # Al menos las MAX_PER_COMPANY más recientes de CADA compañía por
    # separado (así Anthropic siempre tiene presencia), y luego todas
    # ordenadas de más reciente a más antigua.
    unique.sort(key=lambda n: n["published_at"], reverse=True)
    counts, selected = {}, []
    for item in unique:
        if counts.get(item["company"], 0) < MAX_PER_COMPANY:
            counts[item["company"]] = counts.get(item["company"], 0) + 1
            selected.append(item)
    unique = sorted(selected, key=lambda n: n["published_at"], reverse=True)
    fallbacks = add_spanish(unique)
    if fallbacks:
        print(f"Aviso: {fallbacks} textos quedaron sin traducir "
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

# Catálogo remoto de modelos IA

Este repositorio almacena el archivo `models.json` que descarga automáticamente la aplicación Android **Tu guía de IA** al abrirse.

## Archivos incluidos

- `models.json`: catálogo oficial en formato JSON (español e inglés).
- `scripts/update_catalog.py`: script en Python (solo biblioteca estándar, sin dependencias externas) que consulta únicamente fuentes oficiales:
  - **OpenAI (RSS oficial):** `https://openai.com/news/rss.xml`
  - **Google Gemini (RSS oficial):** `https://blog.google/products/gemini/rss/`
  - **Anthropic (Newsroom oficial):** `https://www.anthropic.com/news` *(Anthropic no publica un RSS oficial propio, por lo que se lee su página oficial de noticias directamente).*
- `.github/workflows/update-catalog.yml`: flujo de GitHub Actions que se ejecuta **una vez al día** (07:00 UTC) y también puede lanzarse manualmente desde la pestaña **Actions**. Solo hace `commit` y `push` si `models.json` tiene cambios reales.

## Cómo conectarlo con la app de Android

1. Sube el contenido de esta carpeta a un repositorio **público** nuevo en GitHub (por ejemplo `tu-guia-ia-catalogo`).
2. Abre `models.json` en GitHub y pulsa el botón **Raw**.
3. Copia la URL que aparece en el navegador (tendrá la forma `https://raw.githubusercontent.com/TU_USUARIO/tu-guia-ia-catalogo/main/models.json`).
4. Pégala en la constante `REMOTE_CATALOG_URL` dentro de `RemoteCatalogConfig.kt` en el proyecto Android.

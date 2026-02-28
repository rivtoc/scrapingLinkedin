"""
Test rapide du service en local.

Usage :
  # Scraper un profil individuel (sans serveur HTTP)
  python test_local.py direct https://www.linkedin.com/in/quelquun/

  # Scraper toutes les relations d'un profil + insérer dans Supabase (sans serveur)
  python test_local.py connections https://www.linkedin.com/in/quelquun/

  # Tester l'API /scrape via HTTP (uvicorn doit tourner)
  python test_local.py http https://www.linkedin.com/in/quelquun/

  # Tester l'API /scrape-connections via HTTP (uvicorn doit tourner)
  python test_local.py http-connections https://www.linkedin.com/in/quelquun/
"""

import asyncio
import json
import os
import sys
import urllib.error
import urllib.request

from dotenv import load_dotenv

load_dotenv()

MODES = ("direct", "connections", "http", "http-connections")


# ─── Mode direct : scraper un seul profil ─────────────────────────────────────


async def test_direct(url: str):
    from scraper import LinkedInScraper, ScraperError

    print(f"[direct] Scraping profil : {url}\n")
    scraper = LinkedInScraper()
    try:
        data = await scraper.scrape(url)
        print(json.dumps(data, ensure_ascii=False, indent=2))
    except ScraperError as e:
        print(f"[ERREUR SCRAPER] {e}")
    except Exception as e:
        print(f"[ERREUR INATTENDUE] {e}")


# ─── Mode connections : scraper toutes les relations ──────────────────────────


async def test_connections(url: str):
    from scraper import LinkedInScraper, ScraperError

    print(f"[connections] Scraping des relations de : {url}\n")
    print("Cette opération peut prendre plusieurs minutes...\n")
    scraper = LinkedInScraper()
    try:
        contacts = await scraper.scrape_connections(url)
        print(f"\n{len(contacts)} relations trouvées :\n")
        for c in contacts[:5]:  # Aperçu des 5 premiers
            print(f"  - {c['full_name']} | {c['job_title']} @ {c['company']}")
        if len(contacts) > 5:
            print(f"  ... et {len(contacts) - 5} autres")
        print(f"\nDonnées complètes ({len(contacts)} contacts) :")
        print(json.dumps(contacts[:3], ensure_ascii=False, indent=2))
        print("(seuls les 3 premiers affichés)")
    except ScraperError as e:
        print(f"[ERREUR SCRAPER] {e}")
    except Exception as e:
        print(f"[ERREUR INATTENDUE] {e}")


# ─── Mode HTTP ────────────────────────────────────────────────────────────────


def _http_post(endpoint: str, url: str, timeout: int = 60):
    api_key = os.getenv("API_KEY", "")
    payload = json.dumps({"url": url}).encode()
    full_url = f"http://localhost:8000{endpoint}"

    print(f"[http] POST {full_url}\n")
    req = urllib.request.Request(
        full_url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "x-api-key": api_key,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read())
            print(json.dumps(body, ensure_ascii=False, indent=2))
    except urllib.error.HTTPError as e:
        print(f"[HTTP {e.code}] {e.read().decode()}")
    except Exception as e:
        print(f"[ERREUR] {e}")


# ─── Entrée ───────────────────────────────────────────────────────────────────


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in MODES:
        print(__doc__)
        sys.exit(1)

    mode, profile_url = sys.argv[1], sys.argv[2]

    if mode == "direct":
        asyncio.run(test_direct(profile_url))
    elif mode == "connections":
        asyncio.run(test_connections(profile_url))
    elif mode == "http":
        _http_post("/scrape", profile_url, timeout=60)
    elif mode == "http-connections":
        print("Opération longue — timeout fixé à 10 minutes.")
        _http_post("/scrape-connections", profile_url, timeout=600)

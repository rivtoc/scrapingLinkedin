import asyncio
import logging
import os
import sys
from contextlib import asynccontextmanager

# Playwright nécessite ProactorEventLoop sur Windows pour lancer des sous-processus
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Header, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
from supabase import create_client, Client

from scraper import LinkedInScraper, ScraperError

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

API_KEY = os.getenv("API_KEY", "")


def get_supabase() -> Client:
    url = os.getenv("SUPABASE_URL")
    key = os.getenv("SUPABASE_SERVICE_KEY")
    if not url or not key:
        raise HTTPException(
            status_code=500,
            detail="SUPABASE_URL et SUPABASE_SERVICE_KEY ne sont pas configurés.",
        )
    return create_client(url, key)


limiter = Limiter(key_func=get_remote_address)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("LinkedIn Scraper service starting...")
    yield
    logger.info("LinkedIn Scraper service shutting down...")


app = FastAPI(title="LinkedIn Scraper API", version="1.0.0", lifespan=lifespan)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

app.add_middleware(
    CORSMiddleware,
    allow_origins=os.getenv("ALLOWED_ORIGINS", "*").split(","),
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)


# ─── Sécurité ─────────────────────────────────────────────────────────────────


def check_api_key(x_api_key: str):
    if API_KEY and x_api_key != API_KEY:
        raise HTTPException(status_code=401, detail="Clé API invalide.")


# ─── Modèles ──────────────────────────────────────────────────────────────────


class ScrapeRequest(BaseModel):
    url: str


class ProfileData(BaseModel):
    full_name: str | None = None
    company: str | None = None
    job_title: str | None = None
    email: str | None = None
    linkedin_url: str
    notes: str | None = None


class ScrapeResponse(BaseModel):
    success: bool
    data: ProfileData | None = None
    error: str | None = None


class ConnectionsResponse(BaseModel):
    success: bool
    total_scraped: int = 0
    inserted: int = 0
    skipped_duplicates: int = 0
    error: str | None = None


# ─── Routes ───────────────────────────────────────────────────────────────────


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/scrape", response_model=ScrapeResponse)
@limiter.limit("10/minute")
async def scrape_profile(
    request: Request,
    body: ScrapeRequest,
    x_api_key: str = Header(...),
):
    """Scrape un profil LinkedIn individuel et retourne les données."""
    check_api_key(x_api_key)

    url = body.url.strip()
    if "linkedin.com/in/" not in url:
        raise HTTPException(status_code=400, detail="URL doit être un profil LinkedIn (linkedin.com/in/...)")

    logger.info(f"Scraping profil : {url}")
    scraper = LinkedInScraper()
    try:
        data = await scraper.scrape(url)
        return ScrapeResponse(success=True, data=ProfileData(**data))
    except ScraperError as e:
        logger.warning(f"Erreur scraper pour {url}: {e}")
        return ScrapeResponse(success=False, error=str(e))
    except Exception as e:
        logger.error(f"Erreur inattendue pour {url}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Erreur interne du scraper.")


@app.post("/scrape-connections", response_model=ConnectionsResponse)
@limiter.limit("2/minute")
async def scrape_connections(
    request: Request,
    body: ScrapeRequest,
    x_api_key: str = Header(...),
):
    """
    Scrape toutes les relations d'un profil LinkedIn et les insère
    dans la table Supabase `contacts` (dédoublonnage sur linkedin_url).

    Opération longue : prévoir 2-5 min pour 200+ relations.
    """
    check_api_key(x_api_key)

    url = body.url.strip()
    if "linkedin.com/in/" not in url:
        raise HTTPException(status_code=400, detail="URL doit être un profil LinkedIn (linkedin.com/in/...)")

    logger.info(f"Scraping des relations de : {url}")

    # 1. Scraper toutes les relations
    scraper = LinkedInScraper()
    try:
        contacts = await scraper.scrape_connections(url)
    except ScraperError as e:
        logger.warning(f"Erreur scraper relations pour {url}: {e}")
        return ConnectionsResponse(success=False, error=str(e))
    except Exception as e:
        logger.error(f"Erreur inattendue relations pour {url}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Erreur interne du scraper.")

    if not contacts:
        return ConnectionsResponse(
            success=False,
            error="Aucune relation trouvée. Le profil est peut-être privé ou les relations masquées.",
        )

    # 2. Insérer dans Supabase en dédoublonnant sur linkedin_url
    try:
        supabase = get_supabase()
        inserted, skipped = _bulk_insert_contacts(supabase, contacts)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erreur Supabase : {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Erreur lors de l'insertion Supabase : {e}")

    logger.info(
        f"Relations : {len(contacts)} scrapées, {inserted} insérées, {skipped} doublons ignorés."
    )
    return ConnectionsResponse(
        success=True,
        total_scraped=len(contacts),
        inserted=inserted,
        skipped_duplicates=skipped,
    )


def _bulk_insert_contacts(supabase: Client, contacts: list[dict]) -> tuple[int, int]:
    """
    Insère les contacts en évitant les doublons sur linkedin_url.
    Retourne (nb_insérés, nb_doublons_ignorés).
    """
    if not contacts:
        return 0, 0

    all_urls = [c["linkedin_url"] for c in contacts]

    # Récupérer les URLs déjà présentes en base (par lots de 100)
    existing_urls: set[str] = set()
    for i in range(0, len(all_urls), 100):
        chunk = all_urls[i : i + 100]
        resp = supabase.table("contacts").select("linkedin_url").in_("linkedin_url", chunk).execute()
        existing_urls.update(row["linkedin_url"] for row in resp.data)

    # Garder uniquement les nouveaux
    new_contacts = [c for c in contacts if c["linkedin_url"] not in existing_urls]
    skipped = len(contacts) - len(new_contacts)

    # Insérer par lots de 50
    for i in range(0, len(new_contacts), 50):
        supabase.table("contacts").insert(new_contacts[i : i + 50]).execute()

    return len(new_contacts), skipped

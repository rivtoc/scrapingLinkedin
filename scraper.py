"""
LinkedIn scraper using Playwright.

Two public methods:
  - scrape(url)              → scrape a single profile, return dict
  - scrape_connections(url)  → scrape all connections of a profile, return list[dict]

Anti-detection strategy:
  - Stealth JS patches (hide webdriver, spoof plugins/languages)
  - Randomised user-agent, viewport, delays
  - Cookie persistence (re-login only when session expires)
  - Optional proxy via PROXY_URL env var
"""

import asyncio
import json
import logging
import os
import random
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncGenerator, Optional

from playwright.async_api import (
    BrowserContext,
    Page,
    TimeoutError as PlaywrightTimeout,
    async_playwright,
)

logger = logging.getLogger(__name__)

COOKIES_PATH = Path(os.getenv("COOKIES_PATH", "/tmp/linkedin_cookies.json"))

_USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
]

# Extraction JS des connexions — indépendant des classes CSS obfusquées de LinkedIn
_JS_EXTRACT_CONNECTIONS = """() => {
    const results = [];
    const seen = new Set();
    const links = document.querySelectorAll('a[href*="/in/"]');

    links.forEach(link => {
        const href = link.href || '';
        const m = href.match(/linkedin\\.com\\/in\\/([^/?#]+)/);
        if (!m) return;

        const cleanUrl = 'https://www.linkedin.com/in/' + m[1];
        if (seen.has(cleanUrl)) return;
        seen.add(cleanUrl);

        // Remonter le DOM pour trouver le conteneur de la carte
        let card = link;
        for (let i = 0; i < 8; i++) {
            if (!card.parentElement) break;
            card = card.parentElement;
            const tag = card.tagName.toLowerCase();
            if (tag === 'li' || tag === 'section') break;
            const rect = card.getBoundingClientRect();
            if (rect.height > 60 && rect.width > 200) break;
        }

        let name = '';
        let subtitle = '';

        // LinkedIn met aria-hidden="true" sur les spans visibles
        const ariaSpans = Array.from(card.querySelectorAll('span[aria-hidden="true"]'));
        if (ariaSpans.length >= 1) name = ariaSpans[0].textContent.trim();
        if (ariaSpans.length >= 2) subtitle = ariaSpans[1].textContent.trim();

        // Fallback : aria-label du lien
        if (!name) name = (link.getAttribute('aria-label') || '').trim();

        if (!name || name.length < 2) return;
        const lower = name.toLowerCase();
        if (lower === 'linkedin member' || lower === 'membre linkedin') return;

        results.push({ url: cleanUrl, name, subtitle });
    });

    return results;
}"""

_STEALTH_SCRIPT = """
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
window.chrome = {
    runtime: { id: undefined, connect: () => {}, sendMessage: () => {} },
};
const origQuery = window.navigator.permissions.query.bind(navigator.permissions);
window.navigator.permissions.query = (p) =>
    p.name === 'notifications'
        ? Promise.resolve({ state: Notification.permission })
        : origQuery(p);
Object.defineProperty(navigator, 'plugins', {
    get: () => [
        { name: 'Chrome PDF Plugin',  filename: 'internal-pdf-viewer' },
        { name: 'Chrome PDF Viewer',  filename: 'mhjfbmdgcfjbbpaeojofohoefgiehjai' },
        { name: 'Native Client',      filename: 'internal-nacl-plugin' },
    ],
});
Object.defineProperty(navigator, 'languages', { get: () => ['fr-FR', 'fr', 'en-US', 'en'] });
"""


class ScraperError(Exception):
    """Raised for expected, non-fatal scraping failures."""


class LinkedInScraper:
    def __init__(self):
        self.li_email: str | None = os.getenv("LINKEDIN_EMAIL")
        self.li_password: str | None = os.getenv("LINKEDIN_PASSWORD")
        self.proxy_url: str | None = os.getenv("PROXY_URL")
        self.headless: bool = os.getenv("HEADLESS", "true").lower() != "false"
        # Si défini, utilise le profil Chrome existant (déjà connecté à LinkedIn).
        # Chrome DOIT être fermé avant de lancer le scraper.
        # Exemple : C:/Users/vicgr/AppData/Local/Google/Chrome/User Data
        self.chrome_profile: str | None = os.getenv("CHROME_PROFILE")

    # ─── Public API ───────────────────────────────────────────────────────────

    async def scrape(self, url: str) -> dict:
        """Scrape un profil LinkedIn individuel."""
        async with self._browser_session() as (page, context):
            await self._navigate_authenticated(page, context, url)
            await self._dismiss_cookie_banner(page)
            return await self._extract_profile(page, url)

    async def scrape_connections(self, profile_url: str) -> list[dict]:
        """
        Scrape toutes les relations d'un profil LinkedIn.
        Retourne une liste de contacts avec : full_name, job_title, company, linkedin_url.
        L'email et les notes ne sont pas disponibles depuis la liste (nécessiterait
        de visiter chaque profil individuellement).
        """
        async with self._browser_session() as (page, context):
            await self._navigate_authenticated(page, context, profile_url)
            await self._dismiss_cookie_banner(page)

            connections_url = await self._get_connections_url(page, profile_url)
            logger.info(f"URL des relations : {connections_url}")

            await page.goto(connections_url, wait_until="domcontentloaded", timeout=30_000)
            await self._delay(2.0, 3.0)
            await self._dismiss_cookie_banner(page)

            return await self._scrape_all_connection_cards(page)

    # ─── Session navigateur partagée ──────────────────────────────────────────

    @asynccontextmanager
    async def _browser_session(self) -> AsyncGenerator[tuple[Page, BrowserContext], None]:
        common_args = [
            "--no-sandbox",
            "--disable-setuid-sandbox",
            "--disable-dev-shm-usage",
            "--disable-blink-features=AutomationControlled",
            "--disable-features=IsolateOrigins,site-per-process",
            "--disable-gpu",
        ]

        async with async_playwright() as pw:
            if self.chrome_profile:
                # ── Mode profil Chrome existant ───────────────────────────────
                # Utilise la session LinkedIn déjà ouverte dans Chrome.
                # Chrome doit être FERMÉ avant de lancer le scraper.
                logger.info(f"Utilisation du profil Chrome : {self.chrome_profile}")
                context = await pw.chromium.launch_persistent_context(
                    user_data_dir=self.chrome_profile,
                    headless=self.headless,
                    channel="chrome",          # utilise le Chrome installé
                    args=common_args,
                    locale="fr-FR",
                    timezone_id="Europe/Paris",
                )
                page = await context.new_page()
                await page.add_init_script(_STEALTH_SCRIPT)
                try:
                    yield page, context
                finally:
                    await context.close()
            else:
                # ── Mode Playwright standard avec cookies ─────────────────────
                launch_kwargs: dict = {"headless": self.headless, "args": common_args}
                if self.proxy_url:
                    launch_kwargs["proxy"] = {"server": self.proxy_url}

                browser = await pw.chromium.launch(**launch_kwargs)
                context = await browser.new_context(
                    user_agent=random.choice(_USER_AGENTS),
                    viewport={
                        "width": random.randint(1280, 1920),
                        "height": random.randint(768, 1080),
                    },
                    locale="fr-FR",
                    timezone_id="Europe/Paris",
                    extra_http_headers={"Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8"},
                )
                await self._load_cookies(context)
                page = await context.new_page()
                await page.add_init_script(_STEALTH_SCRIPT)
                try:
                    yield page, context
                finally:
                    await browser.close()

    # ─── Navigation authentifiée ──────────────────────────────────────────────

    async def _navigate_authenticated(self, page: Page, context: BrowserContext, url: str):
        await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
        await self._delay(2.0, 4.0)

        if self._blocked(page):
            await self._login(page, context)
            await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
            await self._delay(2.0, 4.0)

        if self._blocked(page):
            raise ScraperError(
                "Bloqué par LinkedIn après la tentative de login. "
                "Un checkpoint ou CAPTCHA requiert une vérification manuelle."
            )

        if "/404" in page.url or "unavailable" in page.url:
            raise ScraperError("Profil LinkedIn introuvable ou indisponible.")

    def _blocked(self, page: Page) -> bool:
        return any(x in page.url for x in ("login", "authwall", "checkpoint", "challenge"))

    # ─── Login ────────────────────────────────────────────────────────────────

    async def _login(self, page: Page, context: BrowserContext):
        if not self.li_email or not self.li_password:
            raise ScraperError(
                "Le profil nécessite une authentification mais "
                "LINKEDIN_EMAIL / LINKEDIN_PASSWORD ne sont pas configurés."
            )

        logger.info("Connexion à LinkedIn...")
        await page.goto("https://www.linkedin.com/login", wait_until="domcontentloaded")
        await self._delay(1.0, 2.0)
        await self._dismiss_cookie_banner(page)

        await page.locator("#username").fill(self.li_email)
        await self._delay(0.3, 0.7)
        await page.locator("#password").fill(self.li_password)
        await self._delay(0.3, 0.6)
        await page.locator('button[type="submit"]').click()

        try:
            await page.wait_for_url("**/feed/**", timeout=15_000)
        except PlaywrightTimeout:
            current = page.url
            if any(x in current for x in ("checkpoint", "challenge")):
                raise ScraperError(
                    "LinkedIn demande une vérification manuelle (challenge de sécurité). "
                    "Lance save_cookies.py pour te connecter manuellement une fois."
                )
            if "login" in current:
                raise ScraperError("Échec de connexion LinkedIn — vérifie tes identifiants.")

        await self._save_cookies(context)
        logger.info("Connexion réussie — cookies sauvegardés.")

    # ─── URL des relations ────────────────────────────────────────────────────

    async def _get_connections_url(self, page: Page, profile_url: str) -> str:
        """
        Trouve l'URL de la liste des relations.
        Stratégie par ordre de fiabilité :
          1. Lien direct trouvé sur la page de profil
          2. URN extrait du source HTML → URL de recherche correcte
          3. Page mynetwork (si c'est le propre profil de l'utilisateur connecté)
        """
        import re

        # 1. Chercher un lien direct sur la page
        for selector in (
            "a[href*='/connections/']",
            "a[href*='connectionOf']",
            "a[href*='facetConnectionOf']",
        ):
            link = page.locator(selector).first
            if await link.count() > 0:
                href = await link.get_attribute("href") or ""
                if href:
                    result = href if href.startswith("http") else f"https://www.linkedin.com{href}"
                    logger.info(f"Lien relations trouvé : {result}")
                    return result

        # 2. Extraire le profile URN depuis le source (plus fiable que le vanity name)
        try:
            content = await page.content()
            for pattern in (
                r'urn:li:fsd_profile:([A-Za-z0-9_-]+)',
                r'"fsd_profile:([A-Za-z0-9_-]+)"',
                r'"entityUrn":"urn:li:fsd_profile:([A-Za-z0-9_-]+)"',
                r'urn%3Ali%3Afsd_profile%3A([A-Za-z0-9_-]+)',
                r'profileUrn.*?fsd_profile%3A([A-Za-z0-9_-]+)',
            ):
                match = re.search(pattern, content)
                if match:
                    urn_id = match.group(1)
                    url = (
                        f"https://www.linkedin.com/search/results/people/"
                        f"?connectionOf=urn%3Ali%3Afsd_profile%3A{urn_id}"
                        f"&network=%5B%22F%22%5D"
                        f"&origin=MEMBER_PROFILE_CENTRIC_CONNECTIONS"
                    )
                    logger.info(f"URN extrait depuis le source : {urn_id}")
                    return url
        except Exception as e:
            logger.debug(f"Extraction URN échouée : {e}")

        # 3. Fallback : page mynetwork (fonctionne si le profil = compte connecté)
        logger.warning(
            "Impossible de trouver l'URL des relations via le profil. "
            "Fallback vers /mynetwork/invite-connect/connections/ "
            "(fonctionne uniquement pour vos propres relations)."
        )
        return "https://www.linkedin.com/mynetwork/invite-connect/connections/"

    # ─── Scraping de la liste des relations ───────────────────────────────────

    async def _scrape_all_connection_cards(self, page: Page) -> list[dict]:
        """
        Scrape toutes les relations via JavaScript.
        Indépendant des classes CSS obfusquées de LinkedIn.
        Gère mynetwork et les pages de recherche.
        """
        contacts: list[dict] = []
        seen_urls: set[str] = set()
        no_new_streak = 0

        try:
            await page.wait_for_selector("main", timeout=15_000)
        except PlaywrightTimeout:
            logger.warning("Timeout — la page principale n'a pas chargé.")
            return contacts

        await self._delay(3.0, 4.0)

        for scroll_num in range(60):  # max 60 scrolls
            items = await page.evaluate(_JS_EXTRACT_CONNECTIONS)

            new_count = 0
            for item in items:
                url = item.get("url", "").rstrip("/")
                name = item.get("name", "").strip()
                subtitle = item.get("subtitle", "").strip()
                if not url or not name or url in seen_urls:
                    continue
                seen_urls.add(url)
                job_title, company = self._parse_headline(subtitle) if subtitle else (None, None)
                contacts.append({
                    "linkedin_url": url,
                    "full_name": name,
                    "job_title": job_title,
                    "company": company,
                    "email": None,
                    "notes": None,
                })
                new_count += 1

            logger.info(f"Scroll {scroll_num + 1}: +{new_count} nouveaux ({len(contacts)} total)")

            if new_count == 0:
                no_new_streak += 1
                if no_new_streak >= 3:
                    logger.info("Aucun nouveau contact après 3 scrolls — fin.")
                    break
            else:
                no_new_streak = 0

            await page.keyboard.press("End")
            await self._delay(2.0, 3.5)

            # Chercher un bouton "Afficher plus" par texte (indépendant des classes)
            clicked = False
            for label in ("Afficher plus", "Afficher les résultats suivants", "Show more results", "Show more"):
                btn = page.get_by_role("button", name=label, exact=False)
                if await btn.count() > 0:
                    try:
                        await btn.first.scroll_into_view_if_needed()
                        await btn.first.click()
                        await self._delay(2.5, 4.0)
                        clicked = True
                        break
                    except Exception:
                        pass

            if not clicked:
                # Fallback JS pour cliquer le bouton "afficher plus"
                clicked = await page.evaluate("""() => {
                    const btns = Array.from(document.querySelectorAll('button'));
                    const more = btns.find(b =>
                        /afficher|show more|voir plus/i.test(b.textContent.trim())
                    );
                    if (more) { more.click(); return true; }
                    return false;
                }""")
                if clicked:
                    await self._delay(2.5, 4.0)

        logger.info(f"Total relations scrapées : {len(contacts)}")
        return contacts

    # ─── Extraction d'un profil individuel ───────────────────────────────────

    async def _extract_profile(self, page: Page, url: str) -> dict:
        try:
            await page.wait_for_selector("main", timeout=10_000)
        except PlaywrightTimeout:
            raise ScraperError("La page de profil n'a pas chargé correctement.")

        result: dict = {
            "linkedin_url": url.split("?")[0].rstrip("/"),
            "full_name": None,
            "job_title": None,
            "company": None,
            "email": None,
            "notes": None,
        }

        result["full_name"] = await self._text(page, [
            "main h1.text-heading-xlarge",
            ".pv-top-card h1",
            ".ph5 h1",
            "main h1",
        ])
        if not result["full_name"]:
            raise ScraperError(
                "Impossible de trouver le nom — la structure de la page a peut-être changé."
            )

        headline = await self._text(page, [
            ".text-body-medium.break-words",
            ".pv-text-details__left-panel .text-body-medium",
            "[data-generated-suggestion-target*='Headline'] span[aria-hidden='true']",
        ])
        if headline:
            result["job_title"], result["company"] = self._parse_headline(headline)

        if not result["company"]:
            result["company"] = await self._extract_company(page)

        result["email"] = await self._extract_email(page)
        result["notes"] = await self._extract_about(page)

        return result

    def _parse_headline(self, headline: str) -> tuple[Optional[str], Optional[str]]:
        for sep in (" at ", " chez ", " @ ", " · "):
            if sep in headline:
                parts = headline.rsplit(sep, 1)
                return parts[0].strip(), parts[1].strip()
        return headline.strip(), None

    # ─── Helpers d'extraction ─────────────────────────────────────────────────

    async def _dismiss_cookie_banner(self, page: Page):
        try:
            for selector in (
                'button[action-type="REJECT"]',
                'button[action-type="DENY"]',
                'button[data-test-id="cookie-policy-manage-dialog-reject"]',
            ):
                btn = page.locator(selector)
                if await btn.count() > 0:
                    await btn.first.click()
                    await self._delay(0.8, 1.5)
                    return
        except Exception as e:
            logger.debug(f"_dismiss_cookie_banner: {e}")

    async def _extract_company(self, page: Page) -> Optional[str]:
        try:
            if await page.locator("#experience").count() == 0:
                return None
            await page.locator("#experience").scroll_into_view_if_needed()
            await self._delay(0.5, 1.0)
            return await self._text(page, [
                "#experience + div li:first-child .t-14.t-normal span[aria-hidden='true']",
                "#experience ~ div li:first-child span.t-14.t-normal span[aria-hidden='true']",
            ])
        except Exception as e:
            logger.debug(f"_extract_company: {e}")
            return None

    async def _extract_email(self, page: Page) -> Optional[str]:
        try:
            contact = page.locator("a[href*='overlay/contact-info']")
            if await contact.count() == 0:
                return None
            await contact.first.click()
            await self._delay(1.5, 2.5)
            email_link = page.locator("a[href^='mailto:']")
            if await email_link.count() > 0:
                href = await email_link.first.get_attribute("href") or ""
                email = href.replace("mailto:", "").strip()
                if email:
                    close = page.locator(".artdeco-modal__dismiss, button[aria-label='Dismiss'], button[aria-label='Fermer']")
                    if await close.count() > 0:
                        await close.first.click()
                    return email
        except Exception as e:
            logger.debug(f"_extract_email: {e}")
        return None

    async def _extract_about(self, page: Page) -> Optional[str]:
        try:
            if await page.locator("#about").count() == 0:
                return None
            await page.locator("#about").scroll_into_view_if_needed()
            await self._delay(0.5, 1.0)
            see_more = page.locator("#about ~ * button.inline-show-more-text__button")
            if await see_more.count() > 0:
                await see_more.first.click()
                await self._delay(0.3, 0.5)
            text = await self._text(page, [
                "#about ~ div.pvs-list__outer-container span[aria-hidden='true']",
                "#about + div span[aria-hidden='true']",
            ])
            return text[:1000] if text else None
        except Exception as e:
            logger.debug(f"_extract_about: {e}")
            return None

    async def _text(self, page: Page, selectors: list[str]) -> Optional[str]:
        for sel in selectors:
            try:
                el = page.locator(sel).first
                if await el.count() > 0:
                    text = (await el.inner_text()).strip()
                    if text:
                        return text
            except Exception:
                continue
        return None

    async def _load_cookies(self, context: BrowserContext):
        # Priorité 1 : variable d'environnement LINKEDIN_COOKIES_JSON (pour le déploiement)
        cookies_json_env = os.getenv("LINKEDIN_COOKIES_JSON")
        if cookies_json_env:
            try:
                cookies = json.loads(cookies_json_env)
                await context.add_cookies(cookies)
                logger.info(f"Cookies chargés depuis LINKEDIN_COOKIES_JSON ({len(cookies)} cookies)")
                return
            except Exception as e:
                logger.warning(f"Impossible de charger les cookies depuis LINKEDIN_COOKIES_JSON : {e}")

        # Priorité 2 : fichier local
        if COOKIES_PATH.exists():
            try:
                cookies = json.loads(COOKIES_PATH.read_text())
                await context.add_cookies(cookies)
                logger.info(f"Cookies chargés depuis {COOKIES_PATH}")
            except Exception as e:
                logger.warning(f"Impossible de charger les cookies : {e}")

    async def _save_cookies(self, context: BrowserContext):
        try:
            cookies = await context.cookies()
            COOKIES_PATH.write_text(json.dumps(cookies))
            logger.info(f"Cookies sauvegardés dans {COOKIES_PATH}")
        except Exception as e:
            logger.warning(f"Impossible de sauvegarder les cookies : {e}")

    async def _delay(self, min_s: float = 0.5, max_s: float = 1.5):
        await asyncio.sleep(random.uniform(min_s, max_s))

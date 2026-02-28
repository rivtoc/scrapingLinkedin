"""
Script de debug — inspecte la page des relations pour trouver les bons sélecteurs.
Met HEADLESS=false dans .env pour voir le navigateur s'ouvrir.
"""
import asyncio
import logging
import sys
import traceback

from dotenv import load_dotenv

load_dotenv()

# Activer les logs du scraper
logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())


async def main():
    from playwright.async_api import async_playwright
    import json, os, random
    from pathlib import Path

    cookies_path = Path(os.getenv("COOKIES_PATH", "cookies.json"))
    headless = os.getenv("HEADLESS", "true").lower() != "false"

    print(f"HEADLESS={headless}")
    print(f"COOKIES_PATH={cookies_path} (existe: {cookies_path.exists()})\n")

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=headless,
            args=["--no-sandbox", "--disable-blink-features=AutomationControlled"],
        )
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
            locale="fr-FR",
        )

        if cookies_path.exists():
            cookies = json.loads(cookies_path.read_text())
            await context.add_cookies(cookies)
            print(f"✓ {len(cookies)} cookies chargés\n")
        else:
            print("✗ Aucun cookie trouvé — relance save_cookies.py d'abord\n")
            await browser.close()
            return

        page = await context.new_page()

        # 1. Aller sur le profil et extraire l'URL des connexions
        print("Navigation vers le profil...")
        await page.goto(
            "https://www.linkedin.com/in/victor-groisne-a896a625b/",
            wait_until="domcontentloaded",
            timeout=30_000,
        )
        await asyncio.sleep(3)

        print(f"URL actuelle : {page.url}\n")

        # Chercher l'URN dans la page (plusieurs patterns)
        import re
        content = await page.content()
        urn_match = None
        for urn_pattern in (
            r'urn:li:fsd_profile:([A-Za-z0-9_-]+)',
            r'"entityUrn":"urn:li:fsd_profile:([A-Za-z0-9_-]+)"',
            r'urn%3Ali%3Afsd_profile%3A([A-Za-z0-9_-]+)',
        ):
            urn_match = re.search(urn_pattern, content)
            if urn_match:
                print(f"✓ URN trouvé : {urn_match.group(1)}")
                break
        if urn_match:
            connections_url = (
                f"https://www.linkedin.com/search/results/people/"
                f"?connectionOf=urn%3Ali%3Afsd_profile%3A{urn_match.group(1)}"
                f"&network=%5B%22F%22%5D&origin=MEMBER_PROFILE_CENTRIC_CONNECTIONS"
            )
        else:
            print("✗ URN non trouvé, utilisation de mynetwork")
            connections_url = "https://www.linkedin.com/mynetwork/invite-connect/connections/"

        # 2. Naviguer vers la page des relations
        print(f"\nNavigation vers : {connections_url}")
        await page.goto(connections_url, wait_until="domcontentloaded", timeout=30_000)
        await asyncio.sleep(4)
        print(f"URL après navigation : {page.url}\n")

        # 3. Lister les 10 premiers éléments li de la page
        lis = page.locator("li")
        count = await lis.count()
        print(f"Nombre total de <li> sur la page : {count}")

        print("\nClasses CSS des 15 premiers <li> :")
        for i in range(min(15, count)):
            cls = await lis.nth(i).get_attribute("class") or "(sans classe)"
            print(f"  [{i}] {cls[:120]}")

        # 4. Chercher les sélecteurs connus
        print("\nTest des sélecteurs connus :")
        for sel in (
            "li.reusable-search__result-container",
            "li.mn-connection-card",
            ".entity-result",
            ".search-results-container",
            "[data-view-name='search-entity-result-universal-template']",
            "ul.reusable-search__entity-result-list > li",
            ".scaffold-finite-scroll__content li",
        ):
            n = await page.locator(sel).count()
            print(f"  {n:3d}  {sel}")

        # 5. Chercher les liens de profils /in/
        await asyncio.sleep(2)
        print("\nRecherche des liens de profils /in/ :")
        profile_links = page.locator("a[href*='/in/']")
        count_pl = await profile_links.count()
        print(f"  Total liens /in/ trouvés : {count_pl}")
        for i in range(min(10, count_pl)):
            href = await profile_links.nth(i).get_attribute("href") or ""
            text = (await profile_links.nth(i).inner_text()).strip()[:60]
            print(f"  [{i}] {href[:70]} | '{text}'")

        # 6. Test extraction JS
        print("\nTest extraction JS des contacts :")
        js_result = await page.evaluate("""() => {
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
                const ariaSpans = Array.from(card.querySelectorAll('span[aria-hidden="true"]'));
                if (ariaSpans.length >= 1) name = ariaSpans[0].textContent.trim();
                if (ariaSpans.length >= 2) subtitle = ariaSpans[1].textContent.trim();
                if (!name) name = (link.getAttribute('aria-label') || '').trim();
                if (!name || name.length < 2) return;
                const lower = name.toLowerCase();
                if (lower === 'linkedin member' || lower === 'membre linkedin') return;
                results.push({ url: cleanUrl, name, subtitle });
            });
            return results;
        }""")
        print(f"  {len(js_result)} contacts extraits :")
        for item in js_result[:10]:
            print(f"    {item['name']} | {item.get('subtitle', '')[:50]} → {item['url']}")

        if not headless:
            print("\nNavigateur ouvert — inspecte la page, puis appuie sur Entrée pour fermer.")
            await asyncio.get_event_loop().run_in_executor(None, input, "")

        await browser.close()


asyncio.run(main())

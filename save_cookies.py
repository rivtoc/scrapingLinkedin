"""
Ouvre LinkedIn dans un vrai navigateur (visible), tu te connectes manuellement
(y compris le code de vérification), puis les cookies sont sauvegardés.

Usage :
  python save_cookies.py
"""

import asyncio
import json
import os
from pathlib import Path

from dotenv import load_dotenv
from playwright.async_api import async_playwright

load_dotenv()

COOKIES_PATH = Path(os.getenv("COOKIES_PATH", "/tmp/linkedin_cookies.json"))


async def main():
    print("Ouverture du navigateur...")
    print("→ Connecte-toi à LinkedIn normalement (email, mot de passe, code de vérification).")
    print("→ Une fois sur le fil d'actualité (feed), appuie sur Entrée ici.\n")

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=False,
            args=["--start-maximized"],
        )
        context = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/122.0.0.0 Safari/537.36"
            ),
            no_viewport=True,
        )
        page = await context.new_page()
        await page.goto("https://www.linkedin.com/login")

        # Attendre que l'utilisateur finisse de se connecter
        await asyncio.get_event_loop().run_in_executor(
            None, input, "Appuie sur Entrée une fois connecté au feed LinkedIn... "
        )

        # Vérifier qu'on est bien connecté
        if "feed" not in page.url and "linkedin.com" in page.url:
            print(f"\nAttention : tu sembles ne pas être sur le feed ({page.url}).")
            print("Les cookies seront quand même sauvegardés.\n")

        cookies = await context.cookies()
        COOKIES_PATH.parent.mkdir(parents=True, exist_ok=True)
        COOKIES_PATH.write_text(json.dumps(cookies, indent=2))

        print(f"Cookies sauvegardés dans : {COOKIES_PATH}  ({len(cookies)} cookies)")
        await browser.close()

    print("\nTu peux maintenant relancer :")
    print("  python test_local.py direct https://www.linkedin.com/in/victor-groisne-a896a625b/")


asyncio.run(main())

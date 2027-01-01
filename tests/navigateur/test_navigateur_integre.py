"""Site ouvert dans une appli (Instagram, TikTok…), pas dans un vrai navigateur (01/01/2027).

Ces fenêtres n'isolent pas la page : pas de SharedArrayBuffer, donc pas de Stockfish. L'ordinateur ne jouait
jamais et les nouveaux joueurs venus d'Instagram abandonnaient leur première partie."""

import os

import pytest
import pytest_asyncio
from mongomock_motor import AsyncMongoMockClient

from conftest import attendre, couleur_du_joueur, dernier_plateau, ecouter_partie, id_partie, jouer_un_coup
from server import make_app

pytestmark = pytest.mark.asyncio

CAPTURES = os.environ.get("MATATAK_CAPTURES")
INSTAGRAM = {
    "iPhone 13": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
    "Mobile/22B83 Instagram 359.0.0.27.83 (iPhone15,2; iOS 18_1; fr_FR; fr; scale=3.00; 1179x2556; 670000000)",
    "Pixel 7": "Mozilla/5.0 (Linux; Android 14; Pixel 7 Build/UP1A.231005.007; wv) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Version/4.0 Chrome/131.0.6778.39 Mobile Safari/537.36 Instagram 359.0.0.59.89 Android (34/14; 420dpi; 1080x2400)",
}


@pytest_asyncio.fixture
async def site_non_isole(aiohttp_server):
    """Le site sans ses en-têtes d'isolation : Chromium refuse alors SharedArrayBuffer, comme une WebView."""

    async def sans_isolation(_request, response):
        for cle in ("Cross-Origin-Opener-Policy", "Cross-Origin-Embedder-Policy"):
            response.headers.pop(cle, None)

    app = make_app(db_client=AsyncMongoMockClient())
    app.on_response_prepare.append(sans_isolation)
    serveur = await aiohttp_server(app)
    return f"http://{serveur.host}:{serveur.port}"


async def ouvrir_dans_instagram(chromium, site, appareil):
    contexte = await chromium.new_context(**{**chromium.appareils[appareil], "user_agent": INSTAGRAM[appareil]})
    page = await contexte.new_page()
    page.erreurs = []
    page.on("pageerror", lambda e: page.erreurs.append(str(e)))
    await page.goto(site + "/confidentialite")
    await page.evaluate(
        "localStorage.setItem('matatak_tutoriel', 'connu'); localStorage.setItem('matatak_conseils', 'vus');"
        " localStorage.setItem('matatak_intro_vue', '1');"
        " localStorage.setItem('jouer_choix', JSON.stringify({adv: 'ia', variant: 'matatakmini'}))"
    )
    return page


async def l_ordinateur_repond(page, variant, tours):
    gid = id_partie(page)
    await ecouter_partie(page, gid)
    assert await attendre(page, "() => window.__msgs.some(m => m.type === 'board')")
    moi = await couleur_du_joueur(page)
    mon_tour = (
        "([n, moi]) => { const m = window.__msgs.slice(n).filter(m => m.type === 'board').pop();"
        " return m && (m.status >= 0 || m.fen.split(' ')[1] === moi); }"
    )
    assert await attendre(page, mon_tour, 15000, [0, moi]), "l'ordinateur n'a pas commencé"
    for _ in range(tours):
        plateau = await dernier_plateau(page)
        if plateau["status"] >= 0:
            break
        n = await page.evaluate("window.__msgs.length")
        await jouer_un_coup(page, gid, variant)
        # Le coup du joueur revient d'abord (à l'adversaire de jouer), puis celui de l'ordinateur
        assert await attendre(page, mon_tour, 15000, [n, moi]), "l'ordinateur n'a pas répondu"


@pytest.mark.parametrize("variant,niveau", [("matatakmini", 1), ("matatakmini", 12), ("matatak", 3)])
async def test_l_ordinateur_joue_sans_stockfish(site_non_isole, chromium, variant, niveau):
    page = await ouvrir_dans_instagram(chromium, site_non_isole, "iPhone 13")
    await page.goto(f"{site_non_isole}/jouer/solo?variant={variant}&level={niveau}")
    await page.wait_for_selector("cg-board")
    assert await page.evaluate("typeof SharedArrayBuffer") == "undefined"
    await l_ordinateur_repond(page, variant, 4)
    assert not page.erreurs, page.erreurs


async def test_l_ordinateur_joue_si_stockfish_ne_se_charge_pas(site, chromium):
    """Un vrai navigateur, mais le fichier du moteur n'arrive pas : même secours."""
    page = await ouvrir_dans_instagram(chromium, site, "Pixel 7")
    await page.route("**/static/stockfish.js", lambda route: route.abort())
    await page.goto(f"{site}/jouer/solo?variant=matatakmini&level=1")
    await page.wait_for_selector("cg-board")
    await l_ordinateur_repond(page, "matatakmini", 2)


@pytest.mark.parametrize("appareil", list(INSTAGRAM))
async def test_instagram_invite_a_ouvrir_le_navigateur(site_non_isole, chromium, appareil):
    page = await ouvrir_dans_instagram(chromium, site_non_isole, appareil)
    await page.goto(site_non_isole + "/jouer?utm_source=ig")
    bandeau = page.locator(".mt-bandeau-appli")
    assert "Instagram" in await bandeau.inner_text()
    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    if CAPTURES:
        await page.screenshot(path=os.path.join(CAPTURES, f"bandeau-{appareil}.png"))
    lien = await bandeau.locator("a").get_attribute("href")
    if appareil == "Pixel 7":
        assert lien.startswith("intent://") and "/jouer#Intent;scheme=http;" in lien, lien
    # iPhone : le geste expliqué tout de suite ; Android : si le navigateur ne s'est pas ouvert (ici, il n'y en a pas)
    await bandeau.locator("a").click()
    aide = page.locator("#aide-navigateur")
    await aide.wait_for(timeout=4000)
    assert "•••" in await aide.inner_text()
    await page.wait_for_timeout(300)
    if CAPTURES:
        await page.screenshot(path=os.path.join(CAPTURES, f"aide-{appareil}.png"))
    await aide.locator(".mt-btn-or").click()
    assert await attendre(page, "() => /Lien copié|http/.test(document.getElementById('aide-navigateur').innerText)", 3000)
    await aide.locator(".inst-fermer").click()
    # Fermé : il ne revient pas pendant cette visite
    await bandeau.locator("button").click()
    await page.reload()
    await page.wait_for_selector(".av-rois")
    assert await bandeau.count() == 0
    assert not page.erreurs, page.erreurs


async def test_pas_de_bandeau_dans_un_vrai_navigateur(site, chromium):
    page = await (await chromium.new_context(**chromium.appareils["iPhone 13"])).new_page()
    await page.goto(site + "/jouer")
    await page.wait_for_selector(".av-intro, .av-rois")
    assert await page.locator(".mt-bandeau-appli").count() == 0

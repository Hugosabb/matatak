# -*- coding: utf-8 -*-
"""Page des commandes dans Chromium (Hugo, 29/12/2026) : copier case par case, trier, chercher, corriger un nom,
choisir un relais, ranger des commandes sans écrire aux clients. Clients inventés."""

from datetime import datetime, timedelta, timezone

from mongomock_motor import AsyncMongoMockClient
import pytest
import pytest_asyncio

from conftest import TELEPHONE
import mot_de_passe
from pychess_global_app_state_utils import get_app_state
from server import make_app

MOT = "mot-de-passe-de-test"
CLIENTS = [
    ("cs_test_00000001", "Le Goff Yann", "14000", "Caen", {}),
    ("cs_test_00000002", "Thomas Bernard", "29200", "Brest", {}),
    ("cs_test_00000003", "Julie Dupont", "69003", "Lyon", {"relais": {"id": "4720R", "nom": "Tabac"}}),
    ("cs_test_00000004", "Sacha Fictif", "", "", {"mode_livraison": "retrait"}),
]


@pytest_asyncio.fixture
async def commandes(aiohttp_server, chromium, monkeypatch, request):
    """La page des commandes, connecté, avec 4 commandes ; la dernière est la plus récente."""
    monkeypatch.setenv("COMMANDES_IDENTIFIANT", "essai")
    monkeypatch.setenv("COMMANDES_MOT_DE_PASSE", mot_de_passe.empreinte(MOT, n=2**10))
    monkeypatch.delenv("CHRONOPOST_COMPTE", raising=False)
    app = make_app(db_client=AsyncMongoMockClient(), simple_cookie_storage=True)
    serveur = await aiohttp_server(app)
    debut = datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)
    for k, (i, nom, cp, ville, plus) in enumerate(CLIENTS):
        await get_app_state(app).db.commande.insert_one(
            {
                "_id": i,
                "cree": debut + timedelta(hours=k),
                "statut": "payee",
                "nom": nom,
                "email": "client%d@example.org" % k,
                "telephone": "+3361234567%d" % k,
                "panier": [{"cle": "jeu", "n": 1}],
                "total": 2872,
                "adresse": {"line1": "%d rue des Lilas" % (k + 1), "postal_code": cp, "city": ville, "country": "FR"} if cp else None,
                **plus,
            }
        )
    site = "http://%s:%d" % (serveur.host, serveur.port)
    options = dict(chromium.appareils[TELEPHONE]) if getattr(request, "param", False) else {"viewport": {"width": 1280, "height": 800}}
    contexte = await chromium.new_context(**options)
    if not getattr(request, "param", False):
        await contexte.grant_permissions(["clipboard-read", "clipboard-write"], origin=site)
    page = await contexte.new_page()
    page.set_default_timeout(8000)
    page.erreurs = []
    page.on("pageerror", lambda e: page.erreurs.append(str(e)))
    page.on("dialog", lambda d: d.accept())
    await page.goto(site + "/precommande/commandes")
    await page.fill("[name=identifiant]", "essai")
    await page.fill("[name=mot_de_passe]", MOT)
    await page.click("main button[type=submit]")
    await page.wait_for_selector(".commandes table")
    page.db = get_app_state(app).db
    yield page
    assert page.erreurs == []


def ligne(client):
    return 'tr[data-client="%s"] ' % client


async def colonne(page, classe):
    return await page.eval_on_selector_all(
        "tbody tr:not([hidden]) td.%s" % classe, "l => l.map(c => (c.querySelector('.copie') || c).textContent.trim())"
    )


@pytest.mark.asyncio
async def test_copier_nom_prenom_adresse_cp_ville_a_la_suite(commandes):
    page = commandes
    presse = lambda: page.evaluate("navigator.clipboard.readText()")  # noqa: E731
    await page.click(ligne("Le Goff Yann") + ".nom .copie")
    vus = [await presse()]
    for _ in range(6):  # Entrée copie la case suivante, sans viser
        await page.wait_for_selector(ligne("Le Goff Yann") + ".suivante:focus")
        await page.keyboard.press("Enter")
        await page.wait_for_timeout(60)
        vus.append(await presse())
    assert vus == ["Le Goff", "Yann", "1 rue des Lilas", "14000", "Caen", "0612345670", "client0@example.org"]


@pytest.mark.asyncio
async def test_trier_chercher_filtrer(commandes):
    page = commandes
    assert await colonne(page, "ville") == ["", "Lyon", "Brest", "Caen"]  # la plus récente d'abord
    await page.click("th[data-cle=ville] button")
    assert await colonne(page, "ville") == ["Brest", "Caen", "Lyon", ""]
    await page.click("th[data-cle=ville] button")
    assert await colonne(page, "ville") == ["Lyon", "Caen", "Brest", ""]  # les cases vides restent à la fin
    await page.reload()  # le tri choisi est gardé
    assert await colonne(page, "ville") == ["Lyon", "Caen", "Brest", ""]
    await page.fill(".chercher", "goff")
    assert await colonne(page, "nom") == ["Le Goff"]
    await page.fill(".chercher", "")
    await page.click(".vues [data-vue=main_propre]")
    assert await colonne(page, "nom") == ["Fictif"]


@pytest.mark.asyncio
async def test_corriger_un_nom_et_choisir_un_relais(commandes):
    page = commandes
    client = ligne("Thomas Bernard")
    assert await page.inner_text(client + ".nom .copie") == "Bernard"
    async with page.expect_response("**/commandes/nom"):
        await page.click(client + ".echanger")
    await page.click(client + "button.relais")
    async with page.expect_response("**/commandes/relais"):
        await page.click(".liste-relais .proposition")
    await page.wait_for_selector(client + ".mode .copie")
    await page.reload()
    assert await page.inner_text(client + ".nom .copie") == "Thomas"
    assert await page.inner_text(client + ".mode .copie") == "ESSAI1"
    assert not await page.query_selector(ligne("Julie Dupont") + "button.relais")  # relais choisi par le client


@pytest.mark.asyncio
@pytest.mark.parametrize("commandes", [False, True], indirect=True, ids=["ordinateur", "telephone"])
async def test_ranger_sans_ecrire_aux_clients(commandes):
    page = commandes
    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    await page.check(ligne("Le Goff Yann") + "input")
    await page.check(ligne("Sacha Fictif") + "input")
    assert await page.inner_text(".combien") == "2 commandes cochées"
    await page.fill(".chercher", "sacha")  # une commande qu'on ne voit plus se décoche
    assert await page.inner_text(".combien") == "1 commande cochée"
    await page.select_option(".nouvelle [name=etape]", "faite")
    async with page.expect_navigation():
        await page.click(".nouvelle [type=submit]")
    assert (await page.db.commande.find_one({"_id": "cs_test_00000004"}))["etape"] == "faite"
    assert (await page.db.commande.find_one({"_id": "cs_test_00000001"})).get("etape") is None
    assert await page.db.courriel.count_documents({}) == 0

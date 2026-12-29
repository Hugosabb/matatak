"""Commandes de la précommande, pour Hugo : la liste, l'export CSV (expédition, remise en main propre) et les
nouvelles aux clients (fabrication, expédition avec numéro de suivi, remise en main propre, retard).

Accès (Hugo, 22/12/2026) : si le .env du serveur a COMMANDES_IDENTIFIANT et COMMANDES_MOT_DE_PASSE (empreinte faite
par outils/mot-de-passe-commandes.py, server/mot_de_passe.py), une page de connexion à part, sans lien avec les
comptes du site : connexion gardée 30 jours, 10 essais ratés en 15 min bloquent la connexion 15 min (pour tout le
serveur ; une connexion déjà ouverte n'est pas touchée), chaque connexion et chaque essai raté dans les journaux.
Sinon, comme avant : réservé aux comptes de la variable ADMINS, les autres reçoivent un 404.

    GET  /precommande/commandes          le tableau (triable, avec recherche et filtres : templates/page_commandes.html)
    GET  /precommande/commandes.csv      l'export (séparateur « ; », UTF-8 avec BOM : Excel l'ouvre tel quel)
    POST /precommande/commandes/nouvelle {ids: [...], etape, suivi?, texte?}  -> envoie un e-mail à chacune, ou la range
                                         sans écrire au client (SANS_COURRIEL)
    POST /precommande/commandes/nom      {id, prenom, nom}  -> la bonne séparation du nom (bouton ⇄), gardée en base
    POST /precommande/commandes/relais   {id, relais}  -> le relais choisi par nous quand le client n'en a pas choisi
    GET  /precommande/commandes/connexion, POST (identifiant, mot_de_passe), POST /precommande/commandes/deconnexion
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import hmac
import io
import json
import logging
import os
import re
import time
from collections import Counter
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import aiohttp_jinja2
import aiohttp_session
from aiohttp import web

import boutique
import courriels
import etiquettes
import mot_de_passe
import noms
import relais
from pychess_global_app_state_utils import get_app_state
from settings import ADMINS
from views import get_user_context


# un numéro de téléphone (« +33 6 12 34 56 78 ») commence par « + » sans être une formule
TELEPHONE = re.compile(r"^\+?[0-9 .()-]+$")


def cellule_csv(v: str) -> str:
    """Une cellule de l'export telle qu'Excel ne l'exécutera pas : un nom, une adresse ou un relais (tapés par le
    client) qui commence par =, +, -, @ ou une tabulation deviendrait une formule à l'ouverture du fichier
    (injection de formule). On la préfixe d'une apostrophe, qui force le texte."""
    if v and v[0] in "=+-@\t\r" and not TELEPHONE.match(v):
        return "'" + v
    return v


PARIS = ZoneInfo("Europe/Paris")
# étapes rangées sans écrire au client : Chronopost lui a déjà écrit, ou le jeu a été remis de la main à la main
SANS_COURRIEL = {
    "faite": "Déjà envoyée ou remise",
    "a_faire": "Remettre dans « à expédier »",
}
ETAPES_COURTES = {
    "fabrication": "En fabrication",
    "expediee": "Expédiée",
    "main_propre": "Rendez-vous donné",
    "retard": "Retard annoncé",
    "nouvelle": "Nouvelle envoyée",
    "faite": "Envoyée ou remise",
}
STATUTS = {
    "payee": "payée",
    "en_attente": "en attente",
    "echouee": "échouée",
    "remboursee": "remboursée",
}


def heure_de_paris(d):
    """La base rend l'heure en UTC (avec ou sans fuseau selon le client) : Hugo la lit à l'heure de Paris."""
    if not isinstance(d, datetime):
        return d
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(PARIS)


log = logging.getLogger(__name__)

DUREE_CONNEXION = 30 * 24 * 3600
ESSAIS_MAX = 10
FENETRE = 15 * 60
_echecs: list[float] = (
    []
)  # heures des essais ratés, pour tout le serveur (un en-tête d'adresse se falsifie)


def _reglages() -> tuple[str, str]:
    """(identifiant, empreinte du mot de passe) du .env ; empreinte vide : pas de page de connexion, ADMINS."""
    return (
        os.getenv("COMMANDES_IDENTIFIANT", "").strip(),
        os.getenv("COMMANDES_MOT_DE_PASSE", "").strip(),
    )


def _cle(gardee: str) -> str:
    """Gardée dans la session : changer le mot de passe déconnecte tous les appareils."""
    return hashlib.sha256(gardee.encode("utf-8")).hexdigest()[:16]


def _attente(maintenant: float) -> int:
    """Secondes avant de pouvoir réessayer (0 : la connexion n'est pas bloquée)."""
    _echecs[:] = [t for t in _echecs if maintenant - t < FENETRE]
    if len(_echecs) >= ESSAIS_MAX:
        return int(FENETRE - (maintenant - _echecs[0])) + 1
    return 0


def _adresse(request) -> str:
    """Pour les journaux seulement (posée par nginx, ou falsifiée : jamais une preuve)."""
    transmise = request.headers.get("X-Forwarded-For", "").split(",")[-1].strip()
    return request.headers.get("X-Real-IP") or transmise or request.remote or "?"


async def _connecte(request, gardee: str) -> bool:
    session = await aiohttp_session.get_session(request)
    acces = session.get("commandes")
    return (
        isinstance(acces, dict)
        and acces.get("cle") == _cle(gardee)
        and acces.get("fin", 0) > time.time()
    )


async def _admin(request):
    user, context = await get_user_context(request)
    _identifiant, gardee = _reglages()
    if gardee:
        if await _connecte(request, gardee):
            context["deconnexion_commandes"] = True
            return user, context
        if request.method == "GET":
            raise web.HTTPFound("/precommande/commandes/connexion")
        raise web.HTTPNotFound()
    if user.anon or user.username not in ADMINS:
        raise web.HTTPNotFound()
    return user, context


async def _page_connexion(request, erreur: str = "", identifiant: str = "", status: int = 200):
    _user, context = await get_user_context(request)
    context.update(
        {
            "view": "commandes-connexion",
            "view_css": "commandes.css",
            "title": "Commandes · MATATAK",
            "erreur": erreur,
            "identifiant": identifiant,
        }
    )
    # moteur de gabarits asynchrone (enable_async) : la version synchrone plante dans une requête
    return await aiohttp_jinja2.render_template_async(
        "page_commandes_connexion.html", request, context, status=status
    )


async def connexion(request):
    """GET : le formulaire (404 tant que le .env n'a pas de mot de passe) ; déjà connecté : la liste."""
    _identifiant, gardee = _reglages()
    if not gardee:
        raise web.HTTPNotFound()
    if await _connecte(request, gardee):
        raise web.HTTPFound("/precommande/commandes")
    return await _page_connexion(request)


async def connexion_envoi(request):
    identifiant, gardee = _reglages()
    if not gardee:
        raise web.HTTPNotFound()
    attente = _attente(time.time())
    if attente:
        log.warning("Commandes : connexion bloquée (%s), trop d'essais ratés", _adresse(request))
        minutes = -(-attente // 60)
        return await _page_connexion(
            request,
            "Trop d'essais ratés : réessayez dans %d minute%s."
            % (minutes, "s" if minutes > 1 else ""),
            status=429,
        )
    donnees = await request.post()
    saisi = str(donnees.get("identifiant", ""))[:100].strip()
    mot = str(donnees.get("mot_de_passe", ""))[:200]
    # le mot de passe est toujours vérifié (même durée, que l'identifiant soit bon ou non)
    mot_ok = await asyncio.get_running_loop().run_in_executor(
        None, mot_de_passe.verifier, mot, gardee
    )
    identifiant_ok = bool(identifiant) and hmac.compare_digest(
        saisi.encode("utf-8"), identifiant.encode("utf-8")
    )
    if not (mot_ok and identifiant_ok):
        _echecs.append(time.time())
        log.warning(
            "Commandes : essai de connexion raté (%s), %d en 15 min",
            _adresse(request),
            len(_echecs),
        )
        return await _page_connexion(
            request, "Identifiant ou mot de passe incorrect.", saisi, status=401
        )
    session = await aiohttp_session.get_session(request)
    session["commandes"] = {"cle": _cle(gardee), "fin": time.time() + DUREE_CONNEXION}
    log.info("Commandes : connexion réussie (%s)", _adresse(request))
    raise web.HTTPFound("/precommande/commandes")


async def deconnexion(request):
    session = await aiohttp_session.get_session(request)
    session.pop("commandes", None)
    raise web.HTTPFound("/precommande/commandes/connexion")


def _article(x: dict) -> str:
    """« 1 jeu », « 2 jeux », « 1 jeu + les 4 extensions », « 1 × Extension Été » : court, pour le tableau."""
    n = x.get("n", 1)
    nom_court = courriels.nom_article(x.get("cle", "")).replace("MATATAK, le jeu", "jeu", 1)
    if nom_court.startswith("jeu"):
        return "%d jeu%s%s" % (n, "x" if n > 1 else "", nom_court[3:])
    return "%d × %s" % (n, nom_court)


def _vue(c: dict) -> str:
    """Le filtre de la page où se range la commande."""
    if c.get("statut") != "payee" or c.get("test"):
        return "autres"
    if c.get("etape") in ("expediee", "faite"):
        return "faites"
    return "main_propre" if c.get("mode_livraison") == "retrait" else "expedier"


def _ligne(c: dict, prix: dict | None = None) -> dict:
    a = c.get("adresse") or {}
    choisi = c.get("relais") or {}
    # le client écrit son nom dans une seule case ; le formulaire du transporteur en a deux (Hugo, 23 et 29/12)
    separe = noms.separer(c.get("nom") or "", c.get("email") or "", c.get("nom_separe"))
    return {
        "id": c["_id"],
        "numero": str(c["_id"])[-8:].upper(),
        "vue": _vue(c),
        "cree": heure_de_paris(c.get("cree")),
        "nom": c.get("nom") or "",
        "prenom": separe["prenom"],
        "nom_famille": separe["nom"],
        "nom_sur": separe["sur"],
        "nom_choix": separe["choix"],
        "email": c.get("email") or "",
        "telephone": c.get("telephone") or "",
        "telephone_local": etiquettes.telephone_local(c.get("telephone")),
        "articles": " ; ".join(
            "%d × %s" % (x.get("n", 1), courriels.nom_article(x.get("cle", "")))
            for x in c.get("panier", [])
        ),
        "articles_courts": " + ".join(_article(x) for x in c.get("panier", [])),
        # express : la vague de l'heure de la commande dit le jour d'envoi (Hugo, 20/12 : mardi 22 ou mercredi 23)
        "mode": {
            "retrait": "Remise en main propre",
            "express": "EXPRESS (%s)"
            % (
                boutique.express_du_moment(
                    prix if prix is not None else boutique.lire_prix(), c.get("cree")
                ).get("etiquette")
                or "22/12"
            ),
        }.get(c.get("mode_livraison"), "Chronopost Relais"),
        # remise en main propre : la réponse à « Vous l'aimeriez avant Noël ? » (« Oui, si possible », « Pas pressé »)
        "avant_noel": boutique.AVANT_NOEL.get(c.get("avant_noel") or "", ""),
        # relais choisi dans le panier, sinon celui tapé chez Stripe (champ facultatif), sinon rien : le plus proche
        "relais": " ".join(x for x in (choisi.get("id"), choisi.get("nom")) if x)
        or ("Souhaité : " + c["relais_souhaite"] if c.get("relais_souhaite") else ""),
        "adresse": ", ".join(
            x
            for x in (
                a.get("line1"),
                a.get("line2"),
                a.get("postal_code"),
                a.get("city"),
                a.get("country"),
            )
            if x
        ),
        # les mêmes, champ par champ, à copier d'un clic dans le formulaire du transporteur (Hugo, 22/12)
        "lignes_adresse": etiquettes.lignes_adresse(a.get("line1"), a.get("line2")),
        "code_postal": a.get("postal_code") or "",
        "ville": a.get("city") or "",
        "pays": a.get("country") if a.get("country") not in (None, "FR") else "",
        "relais_souhaite": c.get("relais_souhaite") or "",
        "relais_id": choisi.get("id") or "",
        "relais_nom": choisi.get("nom") or "",
        "relais_par_nous": bool(c.get("relais_par_nous")),
        "total": boutique.euros_texte(c["total"]) if c.get("total") is not None else "",
        "total_tri": c.get("total") if c.get("total") is not None else "",
        "code": c.get("code") or "",
        "statut": c.get("statut") or "",
        "statut_texte": STATUTS.get(c.get("statut"), c.get("statut") or "")
        + (
            # remboursement partiel (frais de livraison…) : la commande reste à expédier, la somme rendue se voit
            " (remboursé : %s)" % boutique.euros_texte(c["rembourse"])
            if c.get("rembourse") and c.get("statut") != "remboursee"
            else ""
        ),
        "etape": c.get("etape") or "",
        "etape_texte": ETAPES_COURTES.get(c.get("etape"), c.get("etape") or ""),
        "etape_le": heure_de_paris(c.get("etape_le")),
        "suivi": c.get("suivi") or "",
        "lien_suivi": courriels.SUIVI_CHRONOPOST % c["suivi"] if c.get("suivi") else "",
        "test": bool(c.get("test")),
    }


async def _commandes(db) -> list[dict]:
    if db is None:
        return []
    prix = boutique.lire_prix()
    return [_ligne(c, prix) async for c in db.commande.find({}).sort("cree", -1)]


@aiohttp_jinja2.template("page_commandes.html")
async def liste(request):
    _user, context = await _admin(request)
    db = get_app_state(request.app).db
    commandes = await _commandes(db)
    attente = (
        await db.courriel.count_documents({"statut": {"$in": ["en_attente", "echec"]}})
        if db is not None
        else 0
    )
    context.update(
        {
            "view": "commandes",
            "view_css": "commandes.css",
            "title": "Commandes · MATATAK",
            "commandes": commandes,
            "nb_payees": sum(1 for c in commandes if c["statut"] == "payee"),
            "nb_vues": Counter(c["vue"] for c in commandes),
            "courriels_en_attente": attente,
            "smtp_pret": courriels.reglages() is not None,
            "etapes": courriels.ETAPES,
            "sans_courriel": SANS_COURRIEL,
            "relais_actif": relais.actif(),
            "etapes_avec_texte": list(courriels.ETAPES_AVEC_TEXTE),
        }
    )
    return context


async def export_csv(request):
    await _admin(request)
    commandes = await _commandes(get_app_state(request.app).db)
    colonnes = [
        ("numero", "Commande"),
        ("cree", "Date"),
        ("statut_texte", "Paiement"),
        ("etape", "Étape"),
        ("nom", "Nom"),
        ("email", "E-mail"),
        ("telephone", "Téléphone"),
        ("articles", "Articles"),
        ("mode", "Livraison"),
        ("avant_noel", "Avant Noël"),
        ("relais", "Point relais"),
        ("adresse", "Adresse"),
        ("total", "Total"),
        ("code", "Code"),
        ("suivi", "Suivi"),
        ("test", "Test"),
        # ajoutées à la fin (29/12/2026) : outils/fiche-expedition.py (dépôt privé) lit les colonnes par leur nom
        ("prenom", "Prénom"),
        ("nom_famille", "Nom de famille"),
        ("code_postal", "Code postal"),
        ("ville", "Ville"),
    ]
    sortie = io.StringIO()
    w = csv.writer(sortie, delimiter=";")
    w.writerow([titre for _cle, titre in colonnes])
    for c in commandes:
        ligne = []
        for cle, _titre in colonnes:
            v = c[cle]
            if isinstance(v, datetime):
                v = v.strftime("%d/%m/%Y %H:%M")
            elif isinstance(v, bool):
                v = "oui" if v else ""
            ligne.append(cellule_csv(str(v)))
        w.writerow(ligne)
    return web.Response(
        body=("﻿" + sortie.getvalue()).encode("utf-8"),
        content_type="text/csv",
        charset="utf-8",
        headers={"Content-Disposition": 'attachment; filename="commandes-matatak.csv"'},
    )


async def nouvelle(request):
    """Envoie la nouvelle d'une étape aux commandes choisies ; garde l'étape (et le suivi) sur chacune."""
    await _admin(request)
    try:
        corps = await request.json()
        ids = corps["ids"]
        etape = corps["etape"]
        suivi = (corps.get("suivi") or "").strip()
        texte = (corps.get("texte") or "").strip()
        if (
            not isinstance(ids, list)
            or not ids
            or not all(isinstance(i, str) for i in ids)
            or etape not in {**courriels.ETAPES, **SANS_COURRIEL}
            or (etape == "expediee" and (len(ids) != 1 or not suivi))
            or (etape in courriels.ETAPES_AVEC_TEXTE and not texte)
            or len(suivi) > 40
            or len(texte) > 2000
        ):
            raise ValueError
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return web.json_response({"erreur": "Demande invalide."}, status=400)
    db = get_app_state(request.app).db
    prix = boutique.lire_prix()
    resultats = {}
    for i in ids:
        c = await db.commande.find_one({"_id": i, "statut": "payee"})
        if c and etape in SANS_COURRIEL:
            maj = {
                "etape": "" if etape == "a_faire" else etape,
                "etape_le": datetime.now(timezone.utc),
            }
            await db.commande.update_one({"_id": i}, {"$set": maj})
            resultats[i] = "rangee"
            continue
        if not c or not c.get("email"):
            resultats[i] = "introuvable"
            continue
        msg = courriels.nouvelle(c, etape, prix, suivi=suivi, texte=texte)
        resultats[i] = await courriels.envoyer(db, msg, i, etape)
        maj = {"etape": etape, "etape_le": datetime.now(timezone.utc)}
        if suivi:
            maj["suivi"] = suivi
        await db.commande.update_one({"_id": i}, {"$set": maj})
    return web.json_response({"resultats": resultats})


async def nom(request):
    """Garde la séparation prénom / nom choisie sur la page (bouton ⇄) ; seulement une de celles que nous proposons."""
    await _admin(request)
    try:
        corps = await request.json()
        i, choix = corps["id"], [corps["prenom"], corps["nom"]]
        if not isinstance(i, str) or not all(isinstance(x, str) for x in choix):
            raise ValueError
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return web.json_response({"erreur": "Demande invalide."}, status=400)
    db = get_app_state(request.app).db
    c = await db.commande.find_one({"_id": i})
    if not c or choix not in noms.separer(c.get("nom") or "", c.get("email") or "")["choix"]:
        return web.json_response({"erreur": "Commande ou nom introuvable."}, status=404)
    await db.commande.update_one({"_id": i}, {"$set": {"nom_separe": choix}})
    return web.json_response({"prenom": choix[0], "nom": choix[1]})


async def choisir_relais(request):
    """Garde le relais choisi sur la page, pour une commande en relais dont le client n'a pas choisi le sien. Un relais
    choisi par nous se change ; celui du client, jamais."""
    await _admin(request)
    try:
        corps = await request.json()
        i, choisi = corps["id"], relais.relais_valide(corps["relais"])
        if not isinstance(i, str) or not choisi:
            raise ValueError
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return web.json_response({"erreur": "Demande invalide."}, status=400)
    maj = await get_app_state(request.app).db.commande.update_one(
        {
            "_id": i,
            "mode_livraison": {"$nin": ["retrait", "express"]},
            "$or": [{"relais.id": None}, {"relais_par_nous": True}],
        },
        {"$set": {"relais": choisi, "relais_par_nous": True}},
    )
    if not maj.matched_count:
        return web.json_response({"erreur": "Commande introuvable."}, status=404)
    return web.json_response({"relais": choisi})

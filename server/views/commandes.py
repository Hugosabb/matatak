"""Commandes de la précommande, pour Hugo : la liste, l'export CSV (expédition, remise en main propre) et les
nouvelles aux clients (fabrication, expédition avec numéro de suivi, remise en main propre, retard). Réservé aux comptes de la
variable ADMINS ; les autres reçoivent un 404, comme si la page n'existait pas.

    GET  /precommande/commandes          la liste
    GET  /precommande/commandes.csv      l'export (séparateur « ; », UTF-8 avec BOM : Excel l'ouvre tel quel)
    POST /precommande/commandes/nouvelle {ids: [...], etape, suivi?, texte?}  -> envoie un e-mail à chacune
"""

from __future__ import annotations

import csv
import io
import json
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import aiohttp_jinja2
from aiohttp import web

import boutique
import courriels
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


async def _admin(request):
    user, context = await get_user_context(request)
    if user.anon or user.username not in ADMINS:
        raise web.HTTPNotFound()
    return user, context


def _ligne(c: dict, prix: dict | None = None) -> dict:
    a = c.get("adresse") or {}
    relais = c.get("relais") or {}
    return {
        "id": c["_id"],
        "numero": str(c["_id"])[-8:].upper(),
        "cree": heure_de_paris(c.get("cree")),
        "nom": c.get("nom") or "",
        "email": c.get("email") or "",
        "telephone": c.get("telephone") or "",
        "articles": " ; ".join(
            "%d × %s" % (x.get("n", 1), courriels.nom_article(x.get("cle", "")))
            for x in c.get("panier", [])
        ),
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
        "relais": " ".join(x for x in (relais.get("id"), relais.get("nom")) if x)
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
        "total": boutique.euros_texte(c["total"]) if c.get("total") is not None else "",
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
        "suivi": c.get("suivi") or "",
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
            "courriels_en_attente": attente,
            "smtp_pret": courriels.reglages() is not None,
            "etapes": courriels.ETAPES,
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
            or etape not in courriels.ETAPES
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

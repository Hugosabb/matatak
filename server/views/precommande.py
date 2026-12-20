import json
import re
from pathlib import Path

import aiohttp_jinja2
from aiohttp import web
from markupsafe import Markup

import boutique
import relais
from lang import LOCALE

SAISONS = tuple(boutique.SAISONS.items())

# Biome de chaque extension (skill matatak) ; sa règle n'est pas sur cette page, seulement ce qu'est un Biome (Hugo, 20/11)
BIOMES = {"printemps": "Forêt", "ete": "Acide", "automne": "Tunnel", "hiver": "Glace"}
COLLECTION = Path(__file__).resolve().parents[2] / "static" / "data" / "collection.json"


def _extensions():
    """Les 4 extensions : nom, Personnages (Collection, « boite: extension ») et Biome."""
    try:
        persos = json.loads(COLLECTION.read_text(encoding="utf-8"))["personnages"]
    except (OSError, ValueError, KeyError):
        persos = []
    ordre_echecs = {"dame": 0, "tour": 1, "fou": 2, "cavalier": 3}

    def cartes(cle):
        """Les cartes qui sortent du sachet, avec leurs deux faces (sombre devant, claire au dos ; le Biome a pour
        dos les feuilles de la boîte) : le nouveau Champion, le nouveau Pion, les 3 des échecs, puis le Biome.
        """
        siens = [p for p in persos if p.get("boite") == "extension" and p.get("saison") == cle]

        # ordre (Hugo, 20/11) : le nouveau Champion, le nouveau Pion, les Personnages des échecs, puis le Biome
        def rang(p):
            if p.get("echecs") in ordre_echecs:
                return (2, ordre_echecs[p["echecs"]])
            return (0 if p.get("rang") == "champion" else 1, 0)

        siens.sort(key=lambda p: (rang(p), p["nom"]))
        col = "/static/images/background/collection/"
        pre = "/static/images/background/precommande/"
        # 720 px sur les écrans fins (comme l'Aventure) : une carte qui bouge est dessinée une fois, autant qu'elle soit nette
        faces = [
            {
                "avant": col + "sombre/" + p["image"],
                "avant2x": col + "sombre-720/" + p["image"],
                "dos": col + "clair/" + p["image"],
                "dos2x": col + "clair-720/" + p["image"],
            }
            for p in siens
        ]
        biome = pre + "biome-%s.webp" % cle
        dos = pre + "biome-dos.webp"
        return faces + [{"avant": biome, "avant2x": biome, "dos": dos, "dos2x": dos}]

    return [
        {
            "cle": cle,
            "nom": nom,
            "cartes": cartes(cle),
            "personnages": sorted(
                p["nom"] for p in persos if p.get("boite") == "extension" and p.get("saison") == cle
            ),
            "biome": BIOMES[cle],
        }
        for cle, nom in SAISONS
    ]


def euros(montant):
    """25 -> « 25 € », 8.9 -> « 8,90 € » (espace insécable)."""
    if abs(montant - round(montant)) < 0.005:
        return "%d €" % round(montant)
    return ("%.2f €" % montant).replace(".", ",")


def prix_pour_la_page(prix: dict) -> str:
    """Ce que le script du panier lit (precommande.js, precommande-simple.js) : les prix et la livraison, rien d'autre.

    precommande.json contient aussi des notes internes (santé d'une fournisseuse, dates non confirmées) et les codes
    promo (ceux de la newsletter, donnés contre l'e-mail, et ceux des créateurs) : ils n'ont pas à être dans la page.
    """
    liv = prix.get("livraison") or {}
    express = boutique.express_ouvert(prix)
    offre = boutique.express_offerte(prix) if express else None
    return json.dumps(
        {
            "jeu": prix.get("jeu"),
            "packs": prix.get("packs"),
            "extension": prix.get("extension"),
            "extensions_dispo": prix.get("extensions_dispo", True),
            "livraison": {"prix": liv.get("prix"), "offerte_des": liv.get("offerte_des")},
            # express pour Noël (Hugo, 16/12) : toujours payant, absent après sa date limite
            # 20/12 : offert dès `offerte_des_jeux` jeux pendant l'offre courte (le serveur refait le calcul)
            "express": (
                {"prix": express["prix"], "offerte_des_jeux": int(offre["jeux"]) if offre else 0}
                if express
                else None
            ),
        }
    )


def phrase_contact_noel(prix: dict) -> Markup:
    """« Un cadeau pour Noël ? Écrivez-nous à … ou sur Instagram … » avec des liens ; vide sans moyen de contact."""
    morceaux = []
    for moyen, valeur in boutique.contact_noel(prix):
        if moyen == "courriel":
            morceaux.append(Markup('à <a href="mailto:{0}">{0}</a>').format(valeur))
        elif moyen == "instagram":
            morceaux.append(
                Markup(
                    'sur Instagram <a href="https://www.instagram.com/{0}/" target="_blank" '
                    'rel="noopener">@{0}</a>'
                ).format(valeur)
            )
        else:
            lien = "sms:" + re.sub(r"[^0-9+]", "", valeur)
            morceaux.append(Markup('par SMS au <a href="{0}">{1}</a>').format(lien, valeur))
    if not morceaux:
        return Markup("")
    liste = morceaux[-1]
    if len(morceaux) > 1:
        liste = Markup(", ").join(morceaux[:-1]) + Markup(" ou ") + liste
    return Markup("Un cadeau pour Noël&nbsp;? Écrivez-nous ") + liste + Markup(".")


def _contact(prix: dict) -> dict:
    """Où nous écrire pour un cadeau de Noël (rien s'il n'y a aucun moyen) et carte du sapin à imprimer (pas de
    lien si vide)."""
    return {
        "contact_noel": phrase_contact_noel(prix),
        "carte_sapin": prix.get("carte_sapin") or "",
    }


def _prix():
    # Prix et conditions : fichier privé (dépôt site-prive, copié par outils/assets-depuis-jeu.sh), pas dans ce dépôt
    try:
        return boutique.lire_prix()
    except (OSError, ValueError):
        raise web.HTTPNotFound()


@aiohttp_jinja2.template("page_precommande.html")
async def precommande(request):
    """Page de précommande du jeu de société ; le paiement passe par Stripe Checkout (server/boutique.py)."""
    prix = _prix()
    ext = prix["extension"]
    jeu = prix["jeu"]
    packs = prix["packs"]
    # packs à prix réduit ; les extensions à l'unité n'ont pas de remise (choix d'Hugo, 20/11)
    offres = {
        "jeu": {"prix": euros(jeu)},
        "deux": {
            "prix": euros(packs["jeu_deux"]),
            "eco": euros(jeu + 2 * ext - packs["jeu_deux"]),
        },
        "quatre": {
            "prix": euros(packs["jeu_quatre"]),
            "eco": euros(jeu + 4 * ext - packs["jeu_quatre"]),
        },
    }
    return {
        "lang": LOCALE.get(),
        "title": "Commander MATATAK",
        "prix": prix,
        "prix_json": prix_pour_la_page(prix),
        "offres": offres,
        "saisons": SAISONS,
        "extensions": _extensions(),
        "euros": euros,
        "paiement_ouvert": bool(boutique.cle_stripe()),
        "ext_dispo": boutique.extensions_dispo(prix),
        "relais_actif": relais.actif(),
        "express": boutique.express_ouvert(prix),
        "express_offerte": boutique.express_offerte(prix),
        "offre": boutique.offre_newsletter(prix),
        "consentement": boutique.CONSENTEMENT,
        "consentement_prevenir": boutique.CONSENTEMENT_PREVENIR,
        "annule": "annule" in request.query,
        **_contact(prix),
    }


@aiohttp_jinja2.template("page_precommande_simple.html")
async def simple(request):
    """ESSAI (Hugo, 24/11) : page de précommande la plus simple possible, une offre et un bouton. Non indexée."""
    prix = _prix()
    return {
        "lang": LOCALE.get(),
        "title": "Commander MATATAK",
        "prix": prix,
        "prix_json": prix_pour_la_page(prix),
        "euros": euros,
        "relais_actif": relais.actif(),
        **_contact(prix),
    }


@aiohttp_jinja2.template("page_precommande_merci.html")
async def merci(request):
    """Retour de Stripe après le paiement. La commande est enregistrée par le webhook, parfois quelques
    secondes après : sans elle, on remercie quand même (Stripe n'envoie ici qu'après un paiement accepté).
    """
    prix = _prix()
    commande = await boutique.commande(request, request.query.get("session_id", ""))
    lignes = []
    if commande:
        noms = {"jeu": "MATATAK, le jeu", "quatre": "Le jeu + les 4 extensions"}
        for ligne in commande.get("panier", []):
            cle = ligne["cle"]
            if cle.startswith("deux:"):
                a, b = cle[5:].split(",")
                nom = "Le jeu + 2 extensions (%s, %s)" % (boutique.SAISONS[a], boutique.SAISONS[b])
            elif cle.startswith("ext:"):
                nom = "Extension " + boutique.SAISONS[cle[4:]]
            else:
                nom = noms[cle]
            lignes.append({"nom": nom, "n": ligne["n"]})
    return {
        "lang": LOCALE.get(),
        "title": "Merci ! · MATATAK",
        "prix": prix,
        "commande": commande,
        # express : la phrase de la vague de la commande (Hugo, 20/12 : livrée le 23 ou le 24)
        "express_commande": (
            boutique.express_du_moment(prix, commande.get("cree"))
            if commande and commande.get("mode_livraison") == "express"
            else None
        ),
        "lignes": lignes,
        "euros": euros,
        **_contact(prix),
    }

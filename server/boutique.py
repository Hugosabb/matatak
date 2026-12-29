"""Précommande du jeu de société : paiement par Stripe Checkout, commandes enregistrées par webhook.

    POST /precommande/paiement   {"panier": [{"cle": "quatre", "n": 1}, ...]}  ->  {"url": <page Stripe>}
    POST /precommande/webhook    appelé par Stripe (signé) ; enregistre la commande dans la collection `commande`

Le panier vient du navigateur : on n'en garde que les clés connues et des quantités raisonnables, et les
montants viennent de Stripe (prix trouvés par lookup_key), comparés au fichier privé des prix affichés sur
la page (static/data/precommande.json) : si les deux diffèrent, on refuse plutôt que de faire payer un autre
prix que celui affiché.

Clés : variables d'environnement STRIPE_SECRET_KEY et STRIPE_WEBHOOK_SECRET, jamais dans le dépôt. Sans
elles, la page s'affiche mais « Passer au paiement » répond que le paiement n'est pas encore ouvert.
Pas de bibliothèque Stripe : deux appels HTTP (aiohttp) et une signature HMAC suffisent.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import time
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import aiohttp
from aiohttp import web

import courriels
import relais as relais_chronopost
from pychess_global_app_state_utils import get_app_state
from settings import PROD, URI

log = logging.getLogger(__name__)

API = "https://api.stripe.com/v1"
# images déjà en ligne en prod (le serveur de test n'est pas joignable par Stripe, qui les télécharge)
# icône carrée (l'étoile et les yeux) : le logo large chevauchait la flèche de retour sur téléphone (Hugo, 20/11)
ICONE = "https://matatak.org/static/favicon/android-icon-512x512.png"
BOITE = "https://matatak.org/static/images/background/precommande/boite.jpg"  # JPG : Stripe ignore le WebP du site
# « express » (Hugo, 16/12) : Chronopost express pour Noël, payant, proposé jusqu'à `express.fin` (precommande.json)
MODES_LIVRAISON = ("relais", "retrait", "express")
# Sans recherche des relais (pas de compte Chronopost) : Stripe demande l'adresse et un champ facultatif pour le
# relais souhaité ; sinon nous expédions au relais le plus proche de l'adresse (CGV, art. 8). 50 caractères au plus.
LIBELLE_RELAIS_SOUHAITE = "Point relais Chronopost souhaité (facultatif)"
# Pion Magique (16/12) : des clients confondent les réseaux ; un point Mondial Relay ou Relais Colis ne reçoit pas
# de colis Chronopost (réseau Pickup) : le message le dit, sinon nous prenons le relais Chronopost le plus proche
MESSAGE_ADRESSE_RELAIS = (
    "Nous expédions votre jeu au point relais Chronopost le plus proche de cette adresse. "
    "Vous en préférez un autre (près de votre travail, par exemple) ? Indiquez-le plus bas : un point relais "
    "Chronopost (réseau Pickup) uniquement, pas Mondial Relay ni Relais Colis. Sinon, nous prenons le plus proche."
)
# Remise en main propre à Caen (mode interne « retrait ») : le client dit s'il l'aimerait avant Noël, sans promesse et
# sans que cela l'empêche de commander (Hugo, 14/12) ; liste déroulante de Stripe, réponse gardée dans `avant_noel`
LIBELLE_AVANT_NOEL = "Vous l'aimeriez avant Noël ?"
AVANT_NOEL = {"oui": "Oui, si possible", "non": "Pas pressé"}


def temps_de_noel(quand: datetime | None = None) -> bool:
    """Du 15 novembre au 24 décembre, heure de Paris. Le reste de l'année, rien ne parle de Noël (question au
    paiement, contact pour un cadeau, carte du sapin) ; tout revient seul à la saison suivante (29/12/2026).
    """
    jour = (quand or datetime.now(timezone.utc)).astimezone(ZoneInfo("Europe/Paris"))
    return (11, 15) <= (jour.month, jour.day) <= (12, 24)


def carte_sapin(prix: dict) -> str:
    """La carte à imprimer si le jeu est un cadeau (`carte_sapin` de precommande.json), "" hors du temps de Noël."""
    return (prix.get("carte_sapin") or "") if temps_de_noel() else ""


def phrase_retrait(prix: dict) -> str:
    """Quand et comment a lieu la remise en main propre (`retrait.phrase` de precommande.json), sinon la date."""
    retrait = prix.get("retrait") or {}
    if retrait.get("phrase"):
        return retrait["phrase"].strip()
    quand = (prix.get("dates") or {}).get("retrait") or ""
    return ("Remise prévue %s." % quand) if quand else ""


def numero_sms(prix: dict) -> str:
    """Le numéro pour les SMS (`contact.sms` de precommande.json, tel qu'il s'affiche), "" s'il n'y en a pas."""
    return str((prix.get("contact") or {}).get("sms") or "").strip()


def contact_noel(prix: dict) -> list:
    """Où nous écrire pour un cadeau de Noël (`contact` de precommande.json) : [(moyen, valeur)], dans l'ordre
    e-mail (`courriel`), Instagram (`instagram`, sans @) puis SMS (`sms`) ; un moyen vide n'est pas proposé.
    16/12/2026 (Hugo) : e-mail et Instagram, pour une réponse directe ; pas de SMS tant que la carte SIM manque.
    Rien hors du temps de Noël.
    """
    if not temps_de_noel():
        return []
    contact = prix.get("contact") or {}
    moyens = []
    for moyen in ("courriel", "instagram", "sms"):
        valeur = str(contact.get(moyen) or "").strip()
        if moyen == "instagram":
            valeur = valeur.lstrip("@")
        if valeur:
            moyens.append((moyen, valeur))
    return moyens


def express_ouvert(prix: dict, maintenant: datetime | None = None) -> dict | None:
    """La livraison express (`express` de precommande.json) si elle est encore proposée, sinon None.

    Hugo, 16/12 : Chronopost express pour Noël, expédiée le mardi 22 décembre ; plus proposée après `fin`
    (date et heure ISO avec fuseau), ni si `nom` ou `prix` manquent.
    """
    express = prix.get("express") or {}
    if not express.get("nom") or not express.get("prix"):
        return None
    try:
        fin = datetime.fromisoformat(str(express.get("fin") or ""))
    except ValueError:
        return None
    if fin.tzinfo is None:
        fin = fin.replace(tzinfo=ZoneInfo("Europe/Paris"))
    if (maintenant or datetime.now(timezone.utc)) >= fin:
        return None
    return express_du_moment(prix, maintenant)


def express_du_moment(prix: dict, quand: datetime | None = None) -> dict:
    """L'express tel qu'on l'annonce à `quand` (maintenant par défaut, ou l'heure d'une commande).

    Hugo, 20/12 : deux vagues (`express.vagues` de precommande.json) : commandes jusqu'au lundi 21 à 18 h expédiées
    le mardi 22 et livrées le 23, puis jusqu'au mardi 22 à 18 h expédiées le mercredi 23 et livrées le 24. La
    première vague dont la `fin` n'est pas passée complète le bloc `express` (`phrase`, `expedition`,
    `limite_texte`, `etiquette`) ; après la dernière, on garde la dernière (commande payée juste après la fin).
    La `fin` du bloc reste celle de l'express tout entier.
    """
    express = dict(prix.get("express") or {})
    vagues = express.pop("vagues", None) or []
    if not vagues:
        return express
    moment = quand or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)  # dates lues dans MongoDB : UTC sans fuseau
    choisie = vagues[-1]
    for vague in vagues:
        try:
            fin = datetime.fromisoformat(str(vague.get("fin") or ""))
        except ValueError:
            continue
        if fin.tzinfo is None:
            fin = fin.replace(tzinfo=ZoneInfo("Europe/Paris"))
        if moment < fin:
            choisie = vague
            break
    return {**express, **{k: v for k, v in choisie.items() if k != "fin"}}


def _instant(texte) -> datetime | None:
    """Date et heure ISO de precommande.json ; sans fuseau, heure de Paris ; None si illisible."""
    try:
        moment = datetime.fromisoformat(str(texte or ""))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=ZoneInfo("Europe/Paris"))


def express_offerte(prix: dict, maintenant: datetime | None = None) -> dict | None:
    """L'offre « express offert dès N jeux » (`express.offerte` de precommande.json) si elle court, sinon None.

    Hugo, 20/12 : offre courte, le lundi 21 décembre, « livraison offerte dès 2 jeux, même en express » (le point
    relais l'est déjà dès 49 €). Court de `debut` (facultatif) à `fin` exclue ; `jeux` = nombre de jeux du panier.
    """
    offre = (prix.get("express") or {}).get("offerte") or {}
    if not offre.get("jeux"):
        return None
    moment = maintenant or datetime.now(timezone.utc)
    debut, fin = _instant(offre.get("debut")), _instant(offre.get("fin"))
    if fin is None or moment >= fin or (offre.get("debut") and (debut is None or moment < debut)):
        return None
    return offre


def bandeau_promo(prix: dict | None = None, maintenant: datetime | None = None) -> dict | None:
    """Le bandeau des promotions du moment, en haut de la vitrine et du site de jeu, ou None.

    Hugo, 21/12/2026 : un bandeau à chaque promotion, pas trop gênant : une croix le ferme, et il ne revient
    qu'avec la promotion suivante (le navigateur garde l'`id` du dernier fermé, `templates/bandeau_promo.html`).
    `bandeau` de precommande.json : messages {id, texte, texte_court (téléphone, une ligne ; facultatif), lien
    (facultatif, /precommande par défaut), debut (facultatif), fin} ; le premier dont la période contient l'instant s'affiche (`fin` exclue). Rien tant que les
    commandes sont fermées.
    """
    if prix is None:
        try:
            prix = lire_prix()
        except (OSError, ValueError):
            return None
    if not prix.get("ouverte"):
        return None
    moment = maintenant or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    for message in prix.get("bandeau") or []:
        if not message.get("id") or not message.get("texte"):
            continue
        debut, fin = _instant(message.get("debut")), _instant(message.get("fin"))
        if message.get("debut") and (debut is None or moment < debut):
            continue
        if message.get("fin") and (fin is None or moment >= fin):
            continue
        return {
            "id": str(message["id"]),
            "texte": message["texte"],
            "texte_court": message.get("texte_court") or message["texte"],
            "lien": message.get("lien") or "/precommande",
        }
    return None


def nombre_de_jeux(panier) -> int:
    """Les jeux d'un panier [(clé, n)] : L'Essentiel et les packs (chacun contient un jeu), pas les extensions."""
    return sum(n for cle, n in panier if cle in ("jeu", "quatre") or cle.startswith("deux:"))


def date_prevue(prix: dict, mode: str, quand: datetime | None = None) -> str:
    """Quand le client aura son jeu, tel qu'on l'écrit après « expédition » ou « remise » (« le mardi 22 décembre »).

    Point relais : `dates.expedition` ; remise en main propre : `dates.retrait` (precommande.json, site-prive).
    Jamais « avant Noël » (Hugo, 14/12) ; 16/12 : boîtes à Caen le 21, tout part le mardi 22 décembre.
    Express : selon sa vague à `quand` (heure de la commande, maintenant par défaut ; Hugo, 20/12).
    """
    if mode == "express":
        return express_du_moment(prix, quand).get("expedition") or ""
    dates = prix.get("dates") or {}
    return dates.get("retrait" if mode == "retrait" else "expedition") or ""


# Moyens de paiement montrés : carte (avec Apple Pay et Google Pay) et Link ; PayPal s'il est activé dans le
# tableau de bord. Retirés (décision d'Hugo, 20/11) : les moyens étrangers (on ne livre qu'en France) et ceux
# qui coûtent bien plus cher sans servir à des paniers de quelques dizaines d’euros (Klarna 4,99 % + 0,40 €, Amazon Pay).
MOYENS_EXCLUS = ("amazon_pay", "bancontact", "eps", "klarna", "mb_way", "satispay")
FICHIER_PRIX = Path(__file__).resolve().parents[1] / "static" / "data" / "precommande.json"
SAISONS = {"printemps": "Printemps", "ete": "Été", "automne": "Automne", "hiver": "Hiver"}
ORDRE_SAISONS = tuple(SAISONS)
N_MAX = 20  # par ligne
LIGNES_MAX = 12  # jeu, quatre, 6 paires de Saisons, 4 extensions
TOLERANCE_WEBHOOK = 300  # secondes : au-delà, une signature est trop vieille (rejeu)
EVENEMENTS = (
    "checkout.session.completed",
    "checkout.session.async_payment_succeeded",
    "checkout.session.async_payment_failed",
)
# remboursement fait dans le tableau de bord Stripe : la commande passe « remboursée » (complet) ou garde la somme rendue,
# pour ne pas expédier un jeu déjà remboursé (le webhook de la prod doit aussi recevoir cet événement)
REMBOURSEMENT = "charge.refunded"


def cle_stripe() -> str:
    cle = os.getenv("STRIPE_SECRET_KEY", "")
    if not PROD and "_live_" in cle:
        # serveur de test : jamais de vrai paiement, même si une clé live traîne dans l'environnement
        return ""
    return cle


def secret_webhook() -> str:
    return os.getenv("STRIPE_WEBHOOK_SECRET", "")


def lire_prix() -> dict:
    return json.loads(FICHIER_PRIX.read_text(encoding="utf-8"))


def precommande_ouverte() -> bool:
    """Interrupteur unique de l'ouverture des précommandes : `"ouverte": true` dans precommande.json (site-prive).

    Il bascule ensemble : les boutons « Précommander » (vitrine, en-tête du site de jeu) vers /precommande au lieu
    d'Instagram, les liens CGV et mentions légales, l'indexation de /precommande et le sitemap, le bandeau « Mode
    test » de la page. Le paiement, lui, dépend en plus des clés Stripe. Fichier absent ou illisible : fermée.
    """
    try:
        return bool(lire_prix().get("ouverte"))
    except (OSError, ValueError):
        return False


def centimes(euros: float) -> int:
    return int(round(euros * 100))


# ---------- panier ----------


def lookup(cle: str) -> str:
    """Clé du panier -> lookup_key du prix Stripe."""
    if cle == "jeu":
        return "matatak_jeu"
    if cle == "quatre":
        return "matatak_jeu_quatre"
    if cle.startswith("deux:"):
        return "matatak_jeu_deux"
    return "matatak_ext_" + cle[4:]


def cle_valide(cle) -> bool:
    if not isinstance(cle, str):
        return False
    if cle in ("jeu", "quatre"):
        return True
    if cle.startswith("ext:"):
        return cle[4:] in SAISONS
    if cle.startswith("deux:"):
        paire = cle[5:].split(",")
        return (
            len(paire) == 2
            and all(s in SAISONS for s in paire)
            and ORDRE_SAISONS.index(paire[0]) < ORDRE_SAISONS.index(paire[1])
        )
    return False


def extensions_dispo(prix: dict) -> bool:
    """Les extensions sortent plus tard (Hugo, 24/11) : tant que c'est faux, seul le jeu se commande."""
    return bool(prix.get("extensions_dispo", True))


def vendable(prix: dict, cle: str) -> bool:
    return cle == "jeu" or extensions_dispo(prix)


def analyser_panier(lignes) -> list[tuple[str, int]]:
    """[(clé, quantité)] sans doublon, ou ValueError. La quantité est bornée (pas de commande de 10 000 jeux)."""
    if not isinstance(lignes, list) or not 0 < len(lignes) <= LIGNES_MAX:
        raise ValueError("panier")
    panier: dict[str, int] = {}
    for ligne in lignes:
        if not isinstance(ligne, dict):
            raise ValueError("ligne")
        cle, n = ligne.get("cle"), ligne.get("n")
        if (
            not cle_valide(cle)
            or not isinstance(n, int)
            or isinstance(n, bool)
            or not 0 < n <= N_MAX
        ):
            raise ValueError("ligne")
        panier[cle] = min(N_MAX, panier.get(cle, 0) + n)
    return list(panier.items())


def texte_panier(panier: list[tuple[str, int]]) -> str:
    """Panier en une ligne pour les métadonnées Stripe (500 caractères au plus) : « quatre*1;deux:ete,hiver*2 »."""
    return ";".join("%s*%d" % (cle, n) for cle, n in panier)


def lire_texte_panier(texte: str) -> list[dict]:
    lignes = []
    for morceau in (texte or "").split(";"):
        if "*" in morceau:
            cle, n = morceau.rsplit("*", 1)
            if cle_valide(cle) and n.isdigit():
                lignes.append({"cle": cle, "n": int(n)})
    return lignes


def nom_ligne(cle: str) -> str:
    if cle.startswith("deux:"):
        a, b = cle[5:].split(",")
        return "MATATAK, le jeu + 2 extensions (%s, %s)" % (SAISONS[a], SAISONS[b])
    return ""  # les autres gardent le nom du produit Stripe


def prix_affiche(prix: dict, cle: str) -> int:
    """Prix unitaire affiché sur la page, en centimes."""
    if cle == "jeu":
        return centimes(prix["jeu"])
    if cle == "quatre":
        return centimes(prix["packs"]["jeu_quatre"])
    if cle.startswith("deux:"):
        return centimes(prix["packs"]["jeu_deux"])
    return centimes(prix["extension"])


# ---------- Stripe ----------


def aplatir(valeur, prefixe: str = "") -> list[tuple[str, str]]:
    """{"a": {"b": [1, 2]}} -> [("a[b][0]", "1"), ("a[b][1]", "2")] : le format des formulaires de l'API Stripe."""
    if isinstance(valeur, dict):
        paires = []
        for k, v in valeur.items():
            paires += aplatir(v, "%s[%s]" % (prefixe, k) if prefixe else k)
        return paires
    if isinstance(valeur, (list, tuple)):
        paires = []
        for i, v in enumerate(valeur):
            paires += aplatir(v, "%s[%d]" % (prefixe, i))
        return paires
    if isinstance(valeur, bool):
        return [(prefixe, "true" if valeur else "false")]
    return [(prefixe, str(valeur))]


async def stripe(methode: str, chemin: str, params=None) -> dict:
    """Un appel à l'API Stripe ; lève RuntimeError avec le message de Stripe en cas d'erreur."""
    entetes = {"Authorization": "Bearer " + cle_stripe()}
    donnees = aplatir(params or {})
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
        if methode == "GET":
            requete = session.get(API + chemin, params=donnees, headers=entetes)
        else:
            requete = session.post(API + chemin, data=donnees, headers=entetes)
        async with requete as rep:
            corps = await rep.json(content_type=None)
            if rep.status >= 400:
                raise RuntimeError(corps.get("error", {}).get("message", "erreur %d" % rep.status))
            return corps


async def prix_stripe(lookup_keys: list[str]) -> dict[str, dict]:
    """lookup_key -> prix Stripe actif."""
    rep = await stripe(
        "GET", "/prices", {"lookup_keys": sorted(set(lookup_keys)), "active": True, "limit": 20}
    )
    return {p["lookup_key"]: p for p in rep.get("data", [])}


def adresse_retour(request: web.Request) -> str:
    """Où Stripe renvoie le client : le site en prod ; en test, l'adresse tapée (téléphone sur le Wi-Fi)."""
    if PROD:
        return URI.rstrip("/")
    return str(request.url.origin())


async def creer_session(
    request: web.Request,
    panier: list[tuple[str, int]],
    mode: str = "relais",
    code: str = "",
    relais: dict | None = None,
) -> dict:
    prix = lire_prix()
    remise = remise_code(prix, code)
    remise_totale = 0
    stripe_prix = await prix_stripe([lookup(cle) for cle, _ in panier])
    lignes, articles = [], 0
    for cle, n in panier:
        p = stripe_prix.get(lookup(cle))
        attendu = prix_affiche(prix, cle)
        if p is None or p.get("unit_amount") != attendu or p.get("currency") != "eur":
            # la page afficherait un autre prix que celui payé : on n'ouvre pas le paiement
            log.error("Précommande : prix Stripe %s absent ou différent de la page", lookup(cle))
            raise RuntimeError("prix")
        articles += attendu * n
        if cle.startswith("deux:"):
            # le nom porte les 2 Saisons choisies (le client les voit sur la page de paiement)
            lignes.append(
                {
                    "quantity": n,
                    "price_data": {
                        "currency": "eur",
                        "unit_amount": attendu,
                        "tax_behavior": "inclusive",
                        "product_data": {
                            "name": nom_ligne(cle),
                            "images": [BOITE],
                            "metadata": {"matatak": cle},
                        },
                    },
                }
            )
        elif cle == "jeu" and remise:
            # code de l'offre (Hugo, 20/11) : une remise sur chaque Essentiel (le jeu seul) ; la ligne le dit
            remise_totale += remise * n
            lignes.append(
                {
                    "quantity": n,
                    "price_data": {
                        "currency": "eur",
                        "unit_amount": attendu - remise,
                        "tax_behavior": "inclusive",
                        "product_data": {
                            "name": "L'Essentiel : MATATAK, le jeu",
                            "description": "Code %s appliqué : %s économisés par jeu."
                            % (code.strip().upper(), euros_texte(remise)),
                            "images": [BOITE],
                            "metadata": {"matatak": "jeu", "code": code.strip().upper()},
                        },
                    },
                }
            )
        else:
            lignes.append({"quantity": n, "price": p["id"]})

    liv = prix["livraison"]
    retrait = prix.get("retrait") or {}
    if mode == "retrait":
        # remise en main propre à Caen, gratuite : pas d'adresse de livraison à demander
        nom = "%s · gratuit" % retrait.get("nom", "Remise en main propre")
        montant, etiquette = 0, "retrait"
    elif mode == "express":
        # payante même au-dessus du seuil de la livraison offerte (Hugo, 16/12), sauf pendant l'offre « offerte
        # dès 2 jeux » (Hugo, 20/12 : le lundi 21 décembre)
        express = prix.get("express") or {}
        nom = express.get("nom") or "Chronopost express"
        offre = express_offerte(prix)
        if offre and nombre_de_jeux(panier) >= int(offre["jeux"]):
            nom, montant = nom + " : offerte", 0
        else:
            montant = centimes(express["prix"])
        etiquette = "express"
    else:
        offerte = articles >= centimes(liv["offerte_des"])
        nom = liv["mode"] + (" : offerte" if offerte else "")
        montant = 0 if offerte else centimes(liv["prix"])
        etiquette = "offerte" if offerte else "payante"
    livraison = {
        "shipping_rate_data": {
            "type": "fixed_amount",
            "display_name": nom,
            "fixed_amount": {"amount": montant, "currency": "eur"},
            "tax_behavior": "inclusive",
            "metadata": {"matatak": etiquette},
        }
    }
    retour = adresse_retour(request)
    texte = texte_panier(panier)
    params = {
        "mode": "payment",
        "locale": "fr",
        "line_items": lignes,
        "shipping_options": [livraison],
        # Chronopost prévient le client par SMS ; pour la remise en main propre, nous pouvons l'appeler
        "phone_number_collection": {"enabled": True},
        "excluded_payment_method_types": list(MOYENS_EXCLUS),
        # pas de champ « code promotionnel » chez Stripe (11/12) : tous les codes (newsletter, créateurs) sont dans
        # precommande.json et se tapent dans le panier ; un NOEL… tapé chez Stripe y serait refusé
        # page de paiement aux couleurs du site (le logo doit être en ligne : Stripe le télécharge)
        "branding_settings": {
            "display_name": "MATATAK",
            "background_color": "#12100e",
            "button_color": "#eac45a",
            "font_family": "nunito",
            "border_style": "rounded",
            "icon": {"type": "url", "url": ICONE},
        },
        "success_url": retour + "/precommande/merci?session_id={CHECKOUT_SESSION_ID}",
        "cancel_url": retour + "/precommande?annule=1#panier",
        # « cgv » : la case des CGV a été cochée dans le panier (le serveur refuse le paiement sinon)
        "metadata": {"panier": texte, "origine": "precommande", "livraison": mode, "cgv": "oui"},
        "payment_intent_data": {
            "description": "Commande MATATAK",
            "metadata": {"panier": texte},
        },
    }
    message = []
    if mode == "retrait":
        # nom du client pour la remise (sans adresse de livraison, Stripe ne le demanderait pas)
        params["name_collection"] = {"individual": {"enabled": True}}
        # « Vous l'aimeriez avant Noël ? » : une réponse obligatoire, « Pas pressé » ne coûte qu'un clic ; valeurs
        # alphanumériques (limite de Stripe), libellés montrés au client
        if temps_de_noel():
            params["custom_fields"] = [
                {
                    "key": "noel",
                    "label": {"type": "custom", "custom": LIBELLE_AVANT_NOEL},
                    "type": "dropdown",
                    "optional": False,
                    "dropdown": {
                        "options": [{"label": t, "value": v} for v, t in AVANT_NOEL.items()]
                    },
                }
            ]
    elif relais:
        # point relais choisi sur notre page (Hugo, 24/11) : Stripe ne demande que le nom, pas d'adresse
        params["name_collection"] = {"individual": {"enabled": True}}
        params["metadata"]["relais"] = json.dumps(
            relais, ensure_ascii=False, separators=(",", ":")
        )[:500]
        message.append(
            "Livraison au point relais Chronopost %s, %s, %s %s."
            % (relais["nom"], relais["adresse"], relais["code_postal"], relais["ville"])
        )
    else:
        # pas de recherche des relais (pas de compte Chronopost) : Stripe demande l'adresse, nous expédions au
        # relais le plus proche, ou à celui que le client indique (CGV, art. 8)
        params["shipping_address_collection"] = {"allowed_countries": ["FR"]}
        params["custom_fields"] = [
            {
                "key": "relais",
                "label": {"type": "custom", "custom": LIBELLE_RELAIS_SOUHAITE},
                "type": "text",
                "optional": True,
                "text": {"maximum_length": 200},
            }
        ]
        # Stripe ne sait pas refuser la Corse (pays FR) : la zone est dite au-dessus de l'adresse (Hugo, 16/12)
        zone = ("Livraison en %s. " % liv["zone"]) if liv.get("zone") else ""
        params["custom_text"] = {"shipping_address": {"message": zone + MESSAGE_ADRESSE_RELAIS}}
    if remise_totale:
        code = code.strip().upper()
        params["metadata"].update({"code": code, "remise": str(remise_totale)})
        params["payment_intent_data"]["description"] = "Commande MATATAK, code %s (−%s)" % (
            code,
            euros_texte(remise_totale),
        )
        params["payment_intent_data"]["metadata"]["code"] = code
        message.append(
            "Code promo %s appliqué sur L'Essentiel : %s économisés."
            % (code, euros_texte(remise_totale))
        )
    quand = date_prevue(prix, mode)
    if mode == "retrait":
        # « Commande : remise en main propre à Caen. Dès le lundi 21 décembre au soir : nous vous écrivons… »
        nom_remise = retrait.get("nom") or "Remise en main propre"
        message.append(
            (
                "Commande : %s. %s"
                % (nom_remise[:1].lower() + nom_remise[1:], phrase_retrait(prix))
            ).strip()
        )
    elif mode == "express":
        message.append(
            (
                "Commande : livraison express. %s" % (express_du_moment(prix).get("phrase") or "")
            ).strip()
        )
    elif (prix.get("livraison") or {}).get("phrase"):
        # « Commande : point relais. Expédié le mardi 22 décembre, livré en 2 à 4 jours ouvrés. »
        message.append("Commande : point relais. %s" % prix["livraison"]["phrase"])
    elif quand:
        message.append("Commande : expédition %s. Vous recevrez un e-mail à chaque étape." % quand)
    if message:
        params.setdefault("custom_text", {})["submit"] = {"message": " ".join(message)}
    return await stripe("POST", "/checkout/sessions", params)


# ---------- offre de lancement contre l'inscription à la newsletter ----------

# un e-mail plausible, sans plus : on ne vérifie pas l'adresse (choix d'Hugo, 20/11 : le code est le même pour tous)
EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s]{2,24}$")
CONSENTEMENT = (
    "En recevant votre code, vous vous abonnez à la newsletter de MATATAK : les nouvelles du jeu, "
    "désinscription en un clic. Vous avez 15 ans ou plus, ou l'accord d'un parent."
)
# « Prévenez-moi » des extensions (24/11) : pas de code ; la phrase gardée est celle qui était affichée
CONSENTEMENT_PREVENIR = (
    "En laissant votre e-mail, vous vous abonnez à la newsletter de MATATAK : les nouvelles du jeu, "
    "désinscription en un clic. Vous avez 15 ans ou plus, ou l'accord d'un parent."
)


def euros_texte(montant: int) -> str:
    """400 -> « 4 € », 890 -> « 8,90 € » (montant en centimes)."""
    if montant % 100 == 0:
        return "%d €" % (montant // 100)
    return ("%.2f €" % (montant / 100)).replace(".", ",")


def jour_paris() -> date:
    return datetime.now(ZoneInfo("Europe/Paris")).date()


def _date(texte) -> date | None:
    try:
        return date.fromisoformat(texte)
    except (TypeError, ValueError):
        return None


def offre_newsletter(prix: dict, jour: date | None = None) -> dict | None:
    """Le palier en cours de l'offre de la newsletter, ou None quand elle est finie.

    `newsletter.paliers` : liste {code, remise, fin, fin_texte}, dans l'ordre ; le palier en cours est le premier
    dont la date de fin (incluse, heure de Paris) n'est pas passée. Dégressif seulement : un palier suivant ne
    rend jamais plus que le précédent (sinon la fin annoncée serait fausse : L121-4 du code de la consommation).
    Ancien format accepté : un seul palier écrit directement dans `newsletter`.
    """
    offre = prix.get("newsletter") or {}
    paliers = offre.get("paliers") or ([offre] if offre.get("code") else [])
    jour = jour or jour_paris()
    for palier in paliers:
        fin = _date(palier.get("fin"))
        if palier.get("code") and fin and jour <= fin:
            return {**palier, "pourcent": pourcent_remise(prix, palier.get("remise"))}
    return None


def pourcent_remise(prix: dict, remise) -> int:
    """La remise d'un code en pourcentage du jeu seul, arrondie vers le bas (jamais plus que la remise réelle).

    Hugo, 21/12/2026 : « −10 % » parle plus que « −3 € » ; 3 € sur 29 € = 10,3 % → 10. Le panier et Stripe gardent
    le montant exact en euros.
    """
    try:
        return int(float(remise or 0) * 100 // float(prix["jeu"]))
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return 0


def remise_code(prix: dict, code: str, jour: date | None = None) -> int:
    """Remise par jeu seul (en centimes) si le code est valable aujourd'hui, sinon 0.

    Codes valables : celui du palier en cours de la newsletter, et les codes de `codes` (créateurs de contenu,
    partenaires : {code, remise, debut, fin, qui}) entre leur début et leur fin. Le code est vérifié ici, jamais
    par la page : le navigateur n'envoie que le texte tapé.
    """
    if not isinstance(code, str) or not code.strip():
        return 0
    code = code.strip().upper()
    jour = jour or jour_paris()
    valables = []
    offre = offre_newsletter(prix, jour)
    if offre:
        valables.append(offre)
    for c in prix.get("codes") or []:
        debut, fin = _date(c.get("debut")) or date.min, _date(c.get("fin"))
        if c.get("code") and fin and debut <= jour <= fin:
            valables.append(c)
    for c in valables:
        if code == c["code"].upper():
            return min(centimes(c.get("remise", 0)), centimes(prix["jeu"]))
    return 0


# ---------- routes ----------


async def paiement(request: web.Request) -> web.Response:
    """Crée la session Checkout du panier envoyé par la page et renvoie l'adresse de la page Stripe."""
    if not cle_stripe():
        return web.json_response({"erreur": "Le paiement n'est pas encore ouvert."}, status=503)
    try:
        corps = await request.json()
        panier = analyser_panier(corps.get("panier") if isinstance(corps, dict) else None)
        mode = corps.get("livraison", "relais")
        if mode not in MODES_LIVRAISON:
            raise ValueError("livraison")
        code = corps.get("code") or ""
        if not isinstance(code, str) or len(code) > 40:
            raise ValueError("code")
        relais = relais_chronopost.relais_valide(corps.get("relais"))
    except (ValueError, json.JSONDecodeError):
        return web.json_response({"erreur": "Panier invalide."}, status=400)
    if corps.get("cgv") is not True:
        # case « J'accepte les CGV » du panier, obligatoire avant le paiement (CGV, art. 2 et 6)
        return web.json_response(
            {
                "erreur": "Cochez la case pour accepter les conditions générales de vente.",
                "cgv_manquantes": True,
            },
            status=400,
        )
    if mode in ("relais", "express") and relais_chronopost.actif() and relais is None:
        return web.json_response(
            {"erreur": "Choisissez votre point relais.", "relais_manquant": True}, status=400
        )
    if mode not in ("relais", "express"):
        relais = None
    prix = lire_prix()
    if mode == "express" and not express_ouvert(prix):
        # date limite passée (ou express retiré de precommande.json) : la page ne la propose plus
        return web.json_response(
            {
                "erreur": "La livraison express n'est plus proposée : choisissez une autre livraison.",
                "express_ferme": True,
            },
            status=400,
        )
    if mode == "retrait" and not (prix.get("retrait") or {}).get("nom"):
        # remise en main propre retirée de precommande.json : la page ne la propose plus, et une requête faite à
        # la main ne doit pas obtenir une livraison gratuite
        return web.json_response(
            {"erreur": "La remise en main propre n'est pas proposée."}, status=400
        )
    if not all(vendable(prix, cle) for cle, _n in panier):
        return web.json_response(
            {
                "erreur": "Les extensions sortent %s : seul le jeu se commande pour l'instant."
                % prix.get("extensions_sortie", "plus tard"),
                "pas_dispo": True,
            },
            status=400,
        )
    if code and not remise_code(prix, code):
        # code tapé dans le panier mais plus valable (fin de l'offre entre-temps) : la page le retire
        return web.json_response(
            {
                "erreur": "Le code %s n'est plus valable." % code.strip().upper(),
                "code_refuse": True,
            },
            status=400,
        )
    try:
        session = await creer_session(request, panier, mode, code, relais)
    except (RuntimeError, aiohttp.ClientError, TimeoutError) as e:
        log.error("Précommande : session Stripe refusée (%s)", e)
        return web.json_response(
            {
                "erreur": "Le paiement est indisponible pour le moment. Réessayez dans quelques minutes."
            },
            status=502,
        )
    return web.json_response({"url": session["url"]})


def signature_valide(
    corps: bytes, entete: str, secret: str, maintenant: float | None = None
) -> bool:
    """Vérifie l'en-tête Stripe-Signature (t=<horodatage>,v1=<HMAC-SHA256 de « t.corps »>)."""
    if not secret or not entete:
        return False
    morceaux = [m.split("=", 1) for m in entete.split(",") if "=" in m]
    horodatages = [v for k, v in morceaux if k == "t"]
    signatures = [v for k, v in morceaux if k == "v1"]
    if len(horodatages) != 1 or not horodatages[0].isdigit() or not signatures:
        return False
    t = int(horodatages[0])
    if abs((maintenant if maintenant is not None else time.time()) - t) > TOLERANCE_WEBHOOK:
        return False
    attendu = hmac.new(secret.encode(), b"%d." % t + corps, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(attendu, s) for s in signatures)


def _relais_session(s: dict) -> dict | None:
    try:
        return json.loads((s.get("metadata") or {}).get("relais") or "null")
    except ValueError:
        return None


def _champ(s: dict, cle: str) -> str:
    """La réponse du client à un champ personnalisé de Stripe (texte ou liste déroulante), sinon ""."""
    for champ in s.get("custom_fields") or []:
        if isinstance(champ, dict) and champ.get("key") == cle:
            reponse = champ.get("text") or champ.get("dropdown") or {}
            return str(reponse.get("value") or "").strip()
    return ""


def _relais_souhaite(s: dict) -> str:
    """Le relais que le client a tapé chez Stripe (champ facultatif, quand la recherche des relais est éteinte)."""
    return _champ(s, "relais")


def _avant_noel(s: dict) -> str:
    """Remise en main propre : « oui » (le client l'aimerait avant Noël) ou « non » (pas pressé) ; "" sinon."""
    reponse = _champ(s, "noel")
    return reponse if reponse in AVANT_NOEL else ""


def commande_depuis_session(s: dict) -> dict:
    """Ce qu'on garde d'une session Checkout payée (voir docs/RGPD.md : données nécessaires à la livraison)."""
    client = s.get("customer_details") or {}
    # API récentes : collected_information.shipping_details ; anciennes : shipping_details
    livraison = (
        (s.get("collected_information") or {}).get("shipping_details")
        or s.get("shipping_details")
        or {}
    )
    cout = s.get("shipping_cost") or {}
    remises = (s.get("total_details") or {}).get("amount_discount", 0)
    return {
        "panier": lire_texte_panier((s.get("metadata") or {}).get("panier", "")),
        "mode_livraison": (s.get("metadata") or {}).get("livraison", "relais"),
        "total": s.get("amount_total"),
        "articles": s.get("amount_subtotal"),
        "livraison": cout.get("amount_total", 0),
        "remise": remises or int((s.get("metadata") or {}).get("remise") or 0),
        "code": (s.get("metadata") or {}).get("code"),
        "relais": _relais_session(s),
        "relais_souhaite": _relais_souhaite(s),
        "avant_noel": _avant_noel(s),
        "cgv": (s.get("metadata") or {}).get("cgv") == "oui",
        "devise": s.get("currency"),
        "paiement": s.get("payment_status"),
        "payment_intent": s.get("payment_intent"),
        "email": client.get("email"),
        "telephone": client.get("phone"),
        "nom": livraison.get("name") or client.get("individual_name") or client.get("name"),
        "adresse": livraison.get("address") or client.get("address"),
        "test": not s.get("livemode", False),
    }


async def webhook(request: web.Request) -> web.Response:
    """Stripe nous dit qu'une session est payée (ou qu'un paiement différé a abouti ou échoué)."""
    corps = await request.read()
    if not signature_valide(corps, request.headers.get("Stripe-Signature", ""), secret_webhook()):
        return web.Response(status=400, text="signature")
    try:
        evenement = json.loads(corps)
    except ValueError:
        return web.Response(status=400, text="json")
    genre = evenement.get("type")
    session = (evenement.get("data") or {}).get("object") or {}
    if genre == REMBOURSEMENT:
        return await remboursement(request, evenement)
    if genre not in EVENEMENTS or session.get("object") != "checkout.session":
        return web.Response(text="ignoré")
    if (session.get("metadata") or {}).get("origine") != "precommande":
        return web.Response(text="ignoré")

    commande = commande_depuis_session(session)
    statut = {
        "checkout.session.completed": "payee" if commande["paiement"] == "paid" else "en_attente",
        "checkout.session.async_payment_succeeded": "payee",
        "checkout.session.async_payment_failed": "echouee",
    }[genre]
    maintenant = datetime.now(timezone.utc)
    db = get_app_state(request.app).db
    if db is None:
        log.error("Précommande : pas de base, commande %s non enregistrée", session.get("id"))
        return web.Response(status=503, text="base")
    # Stripe ne garantit pas l'ordre des événements : un ancien « en attente » arrivé après « payée » ne fait pas
    # redescendre une commande payée (elle disparaîtrait de l'export et des nouvelles d'étape)
    existante = await db.commande.find_one({"_id": session["id"]}, {"statut": 1})
    if existante and existante.get("statut") == "remboursee":
        # Stripe rejoue « payée » après le remboursement : la commande reste remboursée, sans e-mail
        statut = "remboursee"
    elif existante and existante.get("statut") == "payee" and statut != "payee":
        statut = "payee"
        commande["paiement"] = "paid"
    # même session reçue deux fois (Stripe réessaie) : on met à jour, sans doublon
    await db.commande.update_one(
        {"_id": session["id"]},
        {
            "$set": {**commande, "statut": statut, "maj": maintenant},
            "$setOnInsert": {"cree": maintenant, "expedition": None},
            "$push": {"evenements": {"id": evenement.get("id"), "type": genre, "le": maintenant}},
        },
        upsert=True,
    )
    log.info("Précommande %s : %s", session["id"], statut)
    if statut == "payee":
        # e-mail de confirmation avec les CGV, une seule fois (Stripe rappelle parfois le webhook)
        try:
            await courriels.confirmer(db, session["id"], lire_prix())
        except (
            Exception
        ):  # un e-mail raté ne doit pas faire refuser le webhook (Stripe réessaierait)
            log.exception("Précommande %s : confirmation non envoyée", session["id"])
    return web.Response(text="ok")


async def remboursement(request: web.Request, evenement: dict) -> web.Response:
    """Un paiement de précommande remboursé depuis le tableau de bord Stripe, en tout ou en partie.

    La commande est retrouvée par son paiement (`payment_intent`). Remboursement complet : statut « remboursee » (elle
    sort de l'expédition et des nouvelles d'étape) ; partiel (les frais de livraison, par exemple) : elle reste payée,
    avec la somme rendue (`rembourse`, en centimes, cumulée par Stripe)."""
    charge = (evenement.get("data") or {}).get("object") or {}
    intention = charge.get("payment_intent")
    if charge.get("object") != "charge" or not isinstance(intention, str) or not intention:
        return web.Response(text="ignoré")
    db = get_app_state(request.app).db
    if db is None:
        log.error("Précommande : pas de base, remboursement de %s non enregistré", intention)
        return web.Response(status=503, text="base")
    existante = await db.commande.find_one({"payment_intent": intention}, {"_id": 1})
    if not existante:
        return web.Response(text="ignoré")  # paiement qui n'est pas une précommande
    maintenant = datetime.now(timezone.utc)
    maj = {"rembourse": int(charge.get("amount_refunded") or 0), "maj": maintenant}
    if charge.get("refunded") is True:
        maj["statut"] = "remboursee"
    await db.commande.update_one(
        {"_id": existante["_id"]},
        {
            "$set": maj,
            "$push": {
                "evenements": {"id": evenement.get("id"), "type": REMBOURSEMENT, "le": maintenant}
            },
        },
    )
    log.info("Précommande %s : remboursée de %s centimes", existante["_id"], maj["rembourse"])
    return web.Response(text="ok")


async def commande(request, session_id: str) -> dict | None:
    """La commande enregistrée pour cette session (page de remerciement), ou None si le webhook n'est pas encore passé."""
    db = get_app_state(request.app).db
    if db is None or not isinstance(session_id, str) or not session_id.startswith("cs_"):
        return None
    return await db.commande.find_one({"_id": session_id})


async def newsletter(request: web.Request) -> web.Response:
    """Inscription à la newsletter depuis la page de précommande ; renvoie le code de l'offre de lancement.

    L'adresse n'est pas vérifiée (le code est le même pour tous). On garde la preuve du consentement :
    la date et la phrase affichée. Un champ caché (« site ») attrape les robots.
    """
    try:
        corps = await request.json()
        email = (corps.get("email") or "").strip().lower() if isinstance(corps, dict) else ""
        robot = isinstance(corps, dict) and bool(corps.get("site"))
        # « Prévenez-moi » des offres avec extensions (Hugo, 24/11) : l'abonné veut savoir quand elles sortent
        interet = corps.get("interet") if isinstance(corps, dict) else None
    except (ValueError, json.JSONDecodeError, AttributeError):
        return web.json_response({"erreur": "Adresse invalide."}, status=400)
    if not isinstance(email, str) or len(email) > 254 or not EMAIL.match(email):
        return web.json_response(
            {"erreur": "Cette adresse e-mail ne semble pas valide."}, status=400
        )
    try:
        offre = offre_newsletter(lire_prix())
    except (OSError, ValueError):
        offre = None
    if not robot:
        db = get_app_state(request.app).db
        if db is None:
            return web.json_response({"erreur": "Inscription indisponible."}, status=503)
        maintenant = datetime.now(timezone.utc)
        await db.newsletter.update_one(
            {"_id": email},
            {
                "$setOnInsert": {"inscrit_le": maintenant, "source": "precommande"},
                "$set": {
                    "consentement": (
                        CONSENTEMENT_PREVENIR if interet == "extensions" else CONSENTEMENT
                    ),
                    "consenti_le": maintenant,
                    "desinscrit": False,
                },
                **({"$addToSet": {"interets": "extensions"}} if interet == "extensions" else {}),
            },
            upsert=True,
        )
    if not offre:
        return web.json_response({"ok": True})
    return web.json_response(
        {"code": offre["code"], "remise": offre.get("remise", 0), "fin": offre.get("fin_texte", "")}
    )


async def verifier_code(request: web.Request) -> web.Response:
    """Le code tapé dans le panier : la remise par jeu seul s'il est valable, sinon un message."""
    try:
        corps = await request.json()
        code = corps.get("code") if isinstance(corps, dict) else ""
    except (ValueError, json.JSONDecodeError):
        code = ""
    if not isinstance(code, str) or not code.strip() or len(code) > 40:
        return web.json_response({"erreur": "Tapez votre code."}, status=400)
    try:
        prix = lire_prix()
    except (OSError, ValueError):
        return web.json_response({"erreur": "Codes indisponibles."}, status=503)
    remise = remise_code(prix, code)
    if not remise:
        return web.json_response(
            {
                "erreur": "Ce code n'existe pas ici. Un autre code promo se tape sur la page de paiement."
            },
            status=404,
        )
    return web.json_response({"code": code.strip().upper(), "remise": remise / 100})

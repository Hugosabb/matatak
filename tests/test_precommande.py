# -*- coding: utf-8 -*-
"""Précommande avec Stripe Checkout (server/boutique.py, 20/11/2026) : panier contrôlé par le serveur, prix
de Stripe comparés à ceux de la page, livraison offerte dès un seuil, webhook signé, commande enregistrée une fois.
Stripe est simulé : aucun appel réseau, aucune vraie clé."""
from email import message_from_bytes, policy
import hashlib
import hmac
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

from aiohttp.test_utils import AioHTTPTestCase
from mongomock_motor import AsyncMongoMockClient

import boutique
import relais
import courriels
from views import commandes
from pychess_global_app_state_utils import get_app_state
from server import make_app

PHRASE_REMISE = (
    "Début janvier, peut-être avant Noël : nous vous écrivons dans les prochains jours pour convenir "
    "d'un lieu et d'un moment."
)
PRIX = {
    "jeu": 20.0,
    "packs": {"jeu_deux": 30.0, "jeu_quatre": 40.0},
    "extension": 7.5,
    "livraison": {"prix": 4.5, "offerte_des": 40.0, "mode": "Chronopost Relais", "zone": "France"},
    "retrait": {
        "nom": "Remise en main propre à Caen",
        "ville": "Caen",
        "phrase": PHRASE_REMISE,
    },
    "contact": {"sms": ""},
    "carte_sapin": "/static/data/MATATAK-carte-sapin.pdf",
    "dates": {
        "fabrication": "en décembre",
        "expedition": "début janvier 2027",
        "retrait": "début janvier 2027",
        "au_plus_tard": "31 janvier 2027",
        "cadeau": "",
    },
    "newsletter": {
        "paliers": [
            {"code": "ESSAI4", "remise": 4.0, "fin": "2999-12-25", "fin_texte": "25 décembre"}
        ]
    },
    "codes": [
        {"code": "CREA4", "remise": 4.0, "debut": "2000-01-01", "fin": "2999-12-31", "qui": "essai"}
    ],
    "ouverte": False,
}
SECRET = "whsec_essai"
MONTANTS = {
    "matatak_jeu": 2000,
    "matatak_jeu_deux": 3000,
    "matatak_jeu_quatre": 4000,
    **{"matatak_ext_" + s: 750 for s in boutique.SAISONS},
}


def faux_stripe(montants=MONTANTS, appels=None):
    async def stripe(methode, chemin, params=None):
        if appels is not None:
            appels.append((methode, chemin, params))
        if chemin == "/prices":
            return {
                "data": [
                    {
                        "id": "price_" + k,
                        "lookup_key": k,
                        "unit_amount": montants[k],
                        "currency": "eur",
                    }
                    for k in params["lookup_keys"]
                    if k in montants
                ]
            }
        if chemin == "/checkout/sessions":
            return {"id": "cs_test_1", "url": "https://checkout.stripe.com/c/pay/cs_test_1"}
        raise AssertionError(chemin)

    return stripe


def signer(corps: bytes, t=None, secret=SECRET):
    t = int(time.time()) if t is None else t
    sig = hmac.new(secret.encode(), b"%d." % t + corps, hashlib.sha256).hexdigest()
    return "t=%d,v1=%s" % (t, sig)


def session_payee(**autres):
    s = {
        "id": "cs_test_1",
        "object": "checkout.session",
        "livemode": False,
        "payment_status": "paid",
        "amount_total": 4750,
        "amount_subtotal": 4750,
        "currency": "eur",
        "payment_intent": "pi_1",
        "metadata": {"panier": "quatre*1;ext:hiver*1", "origine": "precommande"},
        "customer_details": {"email": "client@example.org", "phone": "+33600000000", "name": "A B"},
        "collected_information": {
            "shipping_details": {
                "name": "A B",
                "address": {
                    "line1": "1 rue",
                    "postal_code": "14000",
                    "city": "Caen",
                    "country": "FR",
                },
            }
        },
        "shipping_cost": {"amount_total": 0},
        "total_details": {"amount_discount": 0},
    }
    s.update(autres)
    return s


class PanierTestCase(unittest.TestCase):
    def test_panier_valide(self):
        self.assertEqual(
            boutique.analyser_panier(
                [
                    {"cle": "quatre", "n": 1},
                    {"cle": "deux:ete,hiver", "n": 2},
                    {"cle": "quatre", "n": 1},
                ]
            ),
            [("quatre", 2), ("deux:ete,hiver", 2)],
        )

    def test_panier_refuse(self):
        for lignes in (
            [],
            None,
            [{"cle": "inconnu", "n": 1}],
            [{"cle": "deux:ete,ete", "n": 1}],
            [{"cle": "deux:hiver,ete", "n": 1}],  # toujours dans l'ordre des Saisons
            [{"cle": "ext:lune", "n": 1}],
            [{"cle": "jeu", "n": 0}],
            [{"cle": "jeu", "n": True}],
            [{"cle": "jeu", "n": 21}],
            [{"cle": "jeu", "n": "2"}],
            [{"cle": "jeu", "n": 1}] * 13,
        ):
            with self.assertRaises(ValueError, msg=lignes):
                boutique.analyser_panier(lignes)

    def test_texte_du_panier_aller_retour(self):
        panier = [("quatre", 1), ("deux:printemps,ete", 2), ("ext:hiver", 3)]
        texte = boutique.texte_panier(panier)
        self.assertEqual(boutique.lire_texte_panier(texte), [{"cle": c, "n": n} for c, n in panier])

    def test_aplatir(self):
        self.assertEqual(
            boutique.aplatir({"a": [{"b": 1}], "c": True, "d": {"e": "x"}}),
            [("a[0][b]", "1"), ("c", "true"), ("d[e]", "x")],
        )

    def test_signature(self):
        corps = b'{"id": "evt"}'
        self.assertTrue(boutique.signature_valide(corps, signer(corps), SECRET))
        self.assertFalse(boutique.signature_valide(corps, signer(corps, secret="autre"), SECRET))
        self.assertFalse(boutique.signature_valide(corps + b" ", signer(corps), SECRET))
        self.assertFalse(
            boutique.signature_valide(corps, signer(corps, t=int(time.time()) - 600), SECRET)
        )
        self.assertFalse(boutique.signature_valide(corps, "", SECRET))
        self.assertFalse(boutique.signature_valide(corps, signer(corps), ""))


EXPRESS = {
    "nom": "Chronopost express",
    "prix": 7.9,
    "expedition": "le mardi 22 décembre",
    "fin": "2099-12-21T12:00:00+01:00",
    "fin_texte": "lundi 21 décembre à midi",
    "phrase": "Expédié le mardi 22 décembre, livré en 24 h en point relais.",
}
PRIX_EXPRESS = {**PRIX, "express": EXPRESS}
PRIX_EXPRESS_FINI = {**PRIX, "express": {**EXPRESS, "fin": "2020-12-21T12:00:00+01:00"}}
VAGUES = [
    {
        "fin": "2026-12-21T18:00:00+01:00",
        "limite_texte": "lundi 21 décembre à 18 h",
        "expedition": "le mardi 22 décembre",
        "phrase": "Expédié le mardi 22 décembre, livré le mercredi 23 en point relais.",
        "etiquette": "envoi mar. 22/12",
    },
    {
        "fin": "2026-12-22T18:00:00+01:00",
        "limite_texte": "mardi 22 décembre à 18 h",
        "expedition": "le mercredi 23 décembre",
        "phrase": "Expédié le mercredi 23 décembre, livré le jeudi 24 en point relais.",
        "etiquette": "envoi mer. 23/12",
    },
]
PRIX_EXPRESS_VAGUES = {
    **PRIX,
    "express": {
        **EXPRESS,
        "fin": "2026-12-22T18:00:00+01:00",
        "fin_texte": "mardi 22 décembre à 18 h",
        "vagues": VAGUES,
    },
}


class TempsDeNoelTestCase(unittest.TestCase):
    def test_du_15_novembre_au_24_decembre_heure_de_paris(self):
        """Hors de ces dates, rien ne parle de Noël ; l'année suivante, tout revient seul."""
        from datetime import datetime

        for quand, attendu in (
            ("2026-11-14T23:59:00+01:00", False),
            ("2026-11-15T00:00:00+01:00", True),
            ("2026-12-24T23:30:00+01:00", True),
            ("2026-12-24T23:30:00+00:00", False),  # déjà le 25 à Paris
            ("2026-12-29T05:00:00+01:00", False),
            ("2027-06-01T12:00:00+02:00", False),
            ("2027-12-01T12:00:00+01:00", True),
        ):
            self.assertEqual(boutique.temps_de_noel(datetime.fromisoformat(quand)), attendu, quand)


class BandeauPromoTestCase(unittest.TestCase):
    """Bandeau des promotions (Hugo, 21/12/2026) : le message du moment, rien si les commandes sont fermées."""

    BANDEAU = [
        {"id": "a", "fin": "2026-12-21T18:00:00+01:00", "texte": "Express offert"},
        {
            "id": "b",
            "debut": "2026-12-21T18:00:00",
            "fin": "2026-12-22T18:00:00",
            "texte": "Encore à temps",
        },
        {"id": "", "texte": "sans id : ignoré"},
        {"id": "c", "texte": "Pour toujours", "lien": "/precommande/simple"},
    ]

    def test_message_selon_l_heure(self):
        from datetime import datetime, timezone

        prix = {"ouverte": True, "bandeau": self.BANDEAU}
        lundi_midi = datetime(2026, 12, 21, 11, 0, tzinfo=timezone.utc)
        lundi_18h = datetime(2026, 12, 21, 17, 0, tzinfo=timezone.utc)
        mercredi = datetime(2026, 12, 23, 9, 0)  # sans fuseau : UTC, comme les dates de MongoDB
        self.assertEqual(boutique.bandeau_promo(prix, lundi_midi)["id"], "a")
        self.assertEqual(boutique.bandeau_promo(prix, lundi_midi)["lien"], "/precommande")
        self.assertEqual(boutique.bandeau_promo(prix, lundi_18h)["id"], "b")
        promo = boutique.bandeau_promo(prix, mercredi)
        self.assertEqual((promo["id"], promo["lien"]), ("c", "/precommande/simple"))

    def test_remise_en_pourcentage(self):
        # Hugo, 21/12 : « −10 % » plutôt que « −3 € », arrondi vers le bas (jamais plus que la vraie remise)
        prix = {"jeu": 29.0}
        self.assertEqual(boutique.pourcent_remise(prix, 3.0), 10)
        self.assertEqual(boutique.pourcent_remise(prix, 2.0), 6)
        self.assertEqual(boutique.pourcent_remise(prix, 4.0), 13)
        self.assertEqual(boutique.pourcent_remise({}, 3.0), 0)
        palier = {"code": "NOEL3", "remise": 3.0, "fin": "2099-12-27"}
        offre = boutique.offre_newsletter({"jeu": 29.0, "newsletter": {"paliers": [palier]}})
        self.assertEqual((offre["code"], offre["pourcent"]), ("NOEL3", 10))

    def test_rien_si_ferme_ou_vide(self):
        self.assertIsNone(boutique.bandeau_promo({"ouverte": False, "bandeau": self.BANDEAU}))
        self.assertIsNone(boutique.bandeau_promo({"ouverte": True}))
        self.assertIsNone(boutique.bandeau_promo({"ouverte": True, "bandeau": []}))


class ExpressTestCase(AioHTTPTestCase):
    """Livraison express pour Noël (Hugo, 16/12) : 7,90 €, toujours payante, jusqu'à `express.fin`."""

    async def get_application(self):
        return make_app(db_client=AsyncMongoMockClient(), simple_cookie_storage=True)

    def setUp(self):
        super().setUp()
        sans_relais = mock.patch.object(relais, "actif", lambda: False)
        sans_relais.start()
        self.addCleanup(sans_relais.stop)

    async def payer(self, prix, lignes, appels):
        with (
            mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk_test_essai"}),
            mock.patch.object(boutique, "lire_prix", lambda: prix),
            mock.patch.object(boutique, "stripe", faux_stripe(appels=appels)),
        ):
            return await self.client.post(
                "/precommande/paiement",
                json={"panier": lignes, "livraison": "express", "cgv": True},
            )

    def test_ouvert_jusqu_a_la_fin(self):
        from datetime import datetime, timezone

        prix = {**PRIX, "express": {**EXPRESS, "fin": "2026-12-21T12:00:00+01:00"}}
        avant = datetime(2026, 12, 21, 10, 59, tzinfo=timezone.utc)
        apres = datetime(2026, 12, 21, 11, 0, tzinfo=timezone.utc)  # midi à Paris
        self.assertTrue(boutique.express_ouvert(prix, avant))
        self.assertIsNone(boutique.express_ouvert(prix, apres))
        self.assertIsNone(boutique.express_ouvert(PRIX))
        self.assertIsNone(boutique.express_ouvert({**PRIX, "express": {**EXPRESS, "nom": ""}}))
        self.assertIsNone(boutique.express_ouvert({**PRIX, "express": {**EXPRESS, "fin": "x"}}))

    async def test_express_payant_meme_au_dessus_du_seuil(self):
        appels = []
        rep = await self.payer(PRIX_EXPRESS, [{"cle": "quatre", "n": 1}], appels)
        self.assertEqual(rep.status, 200)
        params = appels[-1][2]
        livraison = params["shipping_options"][0]["shipping_rate_data"]
        self.assertEqual(livraison["fixed_amount"], {"amount": 790, "currency": "eur"})
        self.assertEqual(livraison["display_name"], "Chronopost express")
        self.assertEqual(params["metadata"]["livraison"], "express")
        # même parcours que le point relais : adresse et relais souhaité chez Stripe
        self.assertEqual(params["shipping_address_collection"], {"allowed_countries": ["FR"]})
        self.assertIn(
            "Commande : livraison express. Expédié le mardi 22 décembre",
            params["custom_text"]["submit"]["message"],
        )

    async def test_express_offert_des_deux_jeux(self):
        """20/12 (Hugo) : le lundi 21, l'express est offert dès 2 jeux ; à 1 jeu ou après l'offre, il est payant."""
        offre = {"jeux": 2, "fin": "2099-12-22T00:00:00+01:00", "texte": "Offerte dès 2 jeux."}
        prix = {**PRIX, "express": {**EXPRESS, "offerte": offre}}
        finie = {
            **PRIX,
            "express": {**EXPRESS, "offerte": {**offre, "fin": "2020-12-22T00:00:00+01:00"}},
        }
        for prix_, lignes, montant in (
            (prix, [{"cle": "jeu", "n": 2}], 0),
            (prix, [{"cle": "jeu", "n": 1}, {"cle": "quatre", "n": 1}], 0),
            (prix, [{"cle": "jeu", "n": 1}], 790),
            (finie, [{"cle": "jeu", "n": 2}], 790),
        ):
            appels = []
            rep = await self.payer(prix_, lignes, appels)
            self.assertEqual(rep.status, 200)
            livraison = appels[-1][2]["shipping_options"][0]["shipping_rate_data"]
            self.assertEqual(livraison["fixed_amount"]["amount"], montant, lignes)
            self.assertEqual(livraison["display_name"].endswith(" : offerte"), montant == 0)
        with mock.patch.object(boutique, "lire_prix", lambda: prix):
            page = await (await self.client.get("/precommande")).text()
        self.assertIn('"offerte_des_jeux": 2', page)
        self.assertIn('<b class="offerte-express">Offerte dès 2 jeux.</b>', page)
        with mock.patch.object(boutique, "lire_prix", lambda: finie):
            page = await (await self.client.get("/precommande")).text()
        self.assertIn('"offerte_des_jeux": 0', page)
        self.assertNotIn("offerte-express", page)

    def test_offre_express_debut_et_nombre_de_jeux(self):
        from datetime import datetime, timezone

        offre = {
            "jeux": 2,
            "debut": "2026-12-21T00:00:00+01:00",
            "fin": "2026-12-22T00:00:00+01:00",
        }
        prix = {**PRIX, "express": {**EXPRESS, "offerte": offre}}
        dimanche = datetime(2026, 12, 20, 22, 59, tzinfo=timezone.utc)
        lundi = datetime(2026, 12, 20, 23, 0, tzinfo=timezone.utc)  # minuit à Paris
        lundi_soir = datetime(2026, 12, 21, 22, 59, tzinfo=timezone.utc)
        mardi = datetime(2026, 12, 21, 23, 0, tzinfo=timezone.utc)
        self.assertIsNone(boutique.express_offerte(prix, dimanche))
        self.assertTrue(boutique.express_offerte(prix, lundi))
        self.assertTrue(boutique.express_offerte(prix, lundi_soir))
        self.assertIsNone(boutique.express_offerte(prix, mardi))
        self.assertIsNone(boutique.express_offerte(PRIX_EXPRESS, lundi))
        self.assertEqual(
            boutique.nombre_de_jeux([("jeu", 1), ("deux:ete,hiver", 1), ("ext:ete", 3)]), 2
        )

    async def test_express_refuse_apres_la_date_limite(self):
        appels = []
        rep = await self.payer(PRIX_EXPRESS_FINI, [{"cle": "jeu", "n": 1}], appels)
        self.assertEqual(rep.status, 400)
        self.assertTrue((await rep.json())["express_ferme"])
        self.assertEqual(appels, [])
        rep = await self.payer(PRIX, [{"cle": "jeu", "n": 1}], appels)
        self.assertEqual(rep.status, 400)

    async def test_page_avec_et_sans_express(self):
        with mock.patch.object(boutique, "lire_prix", lambda: PRIX_EXPRESS):
            page = await (await self.client.get("/precommande")).text()
        self.assertIn('value="express"', page)
        self.assertIn("Commandez avant le lundi 21 décembre à midi.", page)
        self.assertIn('"express": {"prix": 7.9, "offerte_des_jeux": 0}', page)
        with mock.patch.object(boutique, "lire_prix", lambda: PRIX_EXPRESS_FINI):
            page = await (await self.client.get("/precommande")).text()
        self.assertNotIn('value="express"', page)
        self.assertIn('"express": null', page)

    async def test_page_selon_la_vague(self):
        from datetime import datetime, timezone

        vrai = boutique.express_ouvert
        for maintenant, texte in (
            (datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc), VAGUES[0]),
            (datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc), VAGUES[1]),
        ):
            with (
                mock.patch.object(boutique, "lire_prix", lambda: PRIX_EXPRESS_VAGUES),
                mock.patch.object(
                    boutique, "express_ouvert", lambda prix, m=None, t=maintenant: vrai(prix, t)
                ),
            ):
                page = await (await self.client.get("/precommande")).text()
            self.assertIn(
                "%s Commandez avant le %s." % (texte["phrase"], texte["limite_texte"]), page
            )
            self.assertIn("jusqu'au mardi 22 décembre à 18 h.", page)  # FAQ : fin de tout l'express

    async def test_delai_du_point_relais_annonce(self):
        """16/12 (Hugo) : tout part le mardi 22 décembre ; le délai du relais est dit au paiement et par e-mail."""
        phrase = "Expédié le mardi 22 décembre, livré en 2 à 4 jours ouvrés."
        prix = {**PRIX_EXPRESS, "livraison": {**PRIX["livraison"], "phrase": phrase}}
        appels = []
        with (
            mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk_test_essai"}),
            mock.patch.object(boutique, "lire_prix", lambda: prix),
            mock.patch.object(boutique, "stripe", faux_stripe(appels=appels)),
        ):
            await self.client.post(
                "/precommande/paiement", json={"panier": [{"cle": "jeu", "n": 1}], "cgv": True}
            )
            page = await (await self.client.get("/precommande")).text()
        self.assertEqual(
            appels[-1][2]["custom_text"]["submit"]["message"], "Commande : point relais. " + phrase
        )
        self.assertIn("<small>" + phrase + "</small>", page)
        commande = boutique.commande_depuis_session(session_payee())
        commande["_id"] = "cs_test_abcdefgh"
        texte = courriels.confirmation(commande, prix).get_body(preferencelist=("plain",))
        self.assertIn(phrase + " Nous vous écrivons quand le colis part", texte.get_content())

    def test_confirmation_express(self):
        session = session_payee(
            metadata={"panier": "jeu*1", "origine": "precommande", "livraison": "express"}
        )
        commande = boutique.commande_depuis_session(session)
        commande["_id"] = "cs_test_abcdefgh"
        texte = courriels.confirmation(commande, PRIX_EXPRESS).get_body(preferencelist=("plain",))
        texte = texte.get_content()
        self.assertIn("Livraison express. Expédié le mardi 22 décembre", texte)
        self.assertNotIn("début janvier", texte)
        self.assertEqual(commandes._ligne(commande, PRIX_EXPRESS)["mode"], "EXPRESS (22/12)")

    def test_deux_vagues(self):
        """20/12 (Hugo) : jusqu'au lundi 21 à 18 h, envoi le 22 (livré le 23) ; jusqu'au mardi 22 à 18 h, envoi le 23."""
        from datetime import datetime, timezone

        prix = PRIX_EXPRESS_VAGUES
        lundi_17h59 = datetime(2026, 12, 21, 16, 59, tzinfo=timezone.utc)
        lundi_18h = datetime(2026, 12, 21, 17, 0, tzinfo=timezone.utc)
        mardi_18h = datetime(2026, 12, 22, 17, 0, tzinfo=timezone.utc)
        premiere = boutique.express_ouvert(prix, lundi_17h59)
        self.assertEqual(premiere["phrase"], VAGUES[0]["phrase"])
        self.assertEqual(premiere["limite_texte"], "lundi 21 décembre à 18 h")
        self.assertEqual(
            premiere["fin"], "2026-12-22T18:00:00+01:00"
        )  # la fin de tout l'express reste
        self.assertNotIn("vagues", premiere)
        seconde = boutique.express_ouvert(prix, lundi_18h)
        self.assertEqual(seconde["phrase"], VAGUES[1]["phrase"])
        self.assertEqual(
            boutique.date_prevue(prix, "express", lundi_18h), "le mercredi 23 décembre"
        )
        self.assertEqual(boutique.date_prevue(prix, "express", lundi_17h59), "le mardi 22 décembre")
        self.assertIsNone(boutique.express_ouvert(prix, mardi_18h))
        # une commande payée juste après la fin garde la dernière vague ; date de MongoDB sans fuseau = UTC
        self.assertEqual(boutique.express_du_moment(prix, mardi_18h)["phrase"], VAGUES[1]["phrase"])
        self.assertEqual(
            boutique.express_du_moment(prix, datetime(2026, 12, 21, 16, 59))["phrase"],
            VAGUES[0]["phrase"],
        )
        # sans vagues : le bloc tel quel
        self.assertEqual(boutique.express_du_moment(PRIX_EXPRESS), EXPRESS)

    def test_confirmation_et_commandes_selon_la_vague(self):
        from datetime import datetime

        session = session_payee(
            metadata={"panier": "jeu*1", "origine": "precommande", "livraison": "express"}
        )
        commande = boutique.commande_depuis_session(session)
        commande["_id"] = "cs_test_abcdefgh"
        for cree, phrase, etiquette in (
            (datetime(2026, 12, 21, 10, 0), VAGUES[0]["phrase"], "EXPRESS (envoi mar. 22/12)"),
            (datetime(2026, 12, 22, 9, 0), VAGUES[1]["phrase"], "EXPRESS (envoi mer. 23/12)"),
        ):
            commande["cree"] = cree
            texte = courriels.confirmation(commande, PRIX_EXPRESS_VAGUES)
            texte = texte.get_body(preferencelist=("plain",)).get_content()
            self.assertIn("Livraison express. " + phrase, texte)
            self.assertEqual(commandes._ligne(commande, PRIX_EXPRESS_VAGUES)["mode"], etiquette)


class PrecommandeTestCase(AioHTTPTestCase):
    async def get_application(self):
        return make_app(db_client=AsyncMongoMockClient(), simple_cookie_storage=True)

    def setUp(self):
        super().setUp()
        self.prix = mock.patch.object(boutique, "lire_prix", lambda: PRIX)
        self.prix.start()
        self.addCleanup(self.prix.stop)
        # choix du relais : testé à part (RelaisChoisiTestCase) ; ici, l'ancien chemin (adresse chez Stripe)
        sans_relais = mock.patch.object(relais, "actif", lambda: False)
        sans_relais.start()
        self.addCleanup(sans_relais.stop)

    def cles(self, secrete="sk_test_essai", webhook=SECRET):
        return mock.patch.dict(
            os.environ, {"STRIPE_SECRET_KEY": secrete, "STRIPE_WEBHOOK_SECRET": webhook}
        )

    async def payer(self, lignes):
        return await self.client.post("/precommande/paiement", json={"panier": lignes, "cgv": True})

    async def test_page(self):
        rep = await self.client.get("/precommande")
        self.assertEqual(rep.status, 200)
        texte = await rep.text()
        self.assertIn("20 €", texte)
        self.assertNotIn("Prix de lancement", texte)
        self.assertIn('class="accepter-cgv"', texte)  # case des CGV avant le paiement
        # de la moins chère à la plus chère (choix d'Hugo, 20/11)
        self.assertLess(texte.index('data-offre="jeu"'), texte.index('data-offre="deux"'))
        self.assertLess(texte.index('data-offre="deux"'), texte.index('data-offre="quatre"'))

    async def test_sans_cle_le_paiement_est_ferme(self):
        with mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": ""}):
            rep = await self.payer([{"cle": "jeu", "n": 1}])
        self.assertEqual(rep.status, 503)

    async def test_panier_invalide(self):
        with self.cles(), mock.patch.object(boutique, "stripe", faux_stripe()):
            rep = await self.payer([{"cle": "jeu", "n": 500}])
        self.assertEqual(rep.status, 400)

    async def test_session_avec_livraison_payante(self):
        appels = []
        with self.cles(), mock.patch.object(boutique, "stripe", faux_stripe(appels=appels)):
            rep = await self.payer([{"cle": "jeu", "n": 1}, {"cle": "deux:ete,hiver", "n": 1}])
        self.assertEqual(rep.status, 200)
        self.assertEqual((await rep.json())["url"], "https://checkout.stripe.com/c/pay/cs_test_1")
        params = appels[-1][2]
        self.assertEqual(params["mode"], "payment")
        self.assertNotIn("allow_promotion_codes", params)  # les codes se tapent dans le panier
        self.assertEqual(params["shipping_address_collection"], {"allowed_countries": ["FR"]})
        # seulement un relais Chronopost (Pion Magique, 16/12) ; Stripe limite le message à 1 200 caractères
        message = params["custom_text"]["shipping_address"]["message"]
        self.assertIn("Chronopost (réseau Pickup) uniquement, pas Mondial Relay", message)
        self.assertTrue(message.startswith("Livraison en France. Nous expédions"))  # zone de PRIX
        self.assertLessEqual(len(message), 1200)
        self.assertEqual(params["line_items"][0], {"quantity": 1, "price": "price_matatak_jeu"})
        deux = params["line_items"][1]["price_data"]
        self.assertEqual(deux["unit_amount"], 3000)
        self.assertIn("Été, Hiver", deux["product_data"]["name"])
        # sous le seuil : livraison payante
        appels.clear()
        with self.cles(), mock.patch.object(boutique, "stripe", faux_stripe(appels=appels)):
            await self.payer([{"cle": "jeu", "n": 1}])
        livraison = appels[-1][2]["shipping_options"][0]["shipping_rate_data"]
        self.assertEqual(livraison["fixed_amount"], {"amount": 450, "currency": "eur"})
        self.assertEqual(
            appels[-1][2]["metadata"],
            {"panier": "jeu*1", "origine": "precommande", "livraison": "relais", "cgv": "oui"},
        )
        # plus de « livraison avant Noël » : jeux prêts le 18/12 (Hugo, 30/11)
        self.assertIn(
            "Commande : expédition début janvier 2027.",
            appels[-1][2]["custom_text"]["submit"]["message"],
        )

    async def test_livraison_offerte_des_le_seuil(self):
        appels = []
        with self.cles(), mock.patch.object(boutique, "stripe", faux_stripe(appels=appels)):
            await self.payer([{"cle": "quatre", "n": 1}])
        livraison = appels[-1][2]["shipping_options"][0]["shipping_rate_data"]
        self.assertEqual(livraison["fixed_amount"]["amount"], 0)

    async def test_prix_stripe_different_de_la_page(self):
        autres = {**MONTANTS, "matatak_jeu": 1990}
        with self.cles(), mock.patch.object(boutique, "stripe", faux_stripe(autres)):
            rep = await self.payer([{"cle": "jeu", "n": 1}])
        self.assertEqual(rep.status, 502)

    async def envoyer(self, evenement, signature=None):
        corps = json.dumps(evenement).encode()
        return await self.client.post(
            "/precommande/webhook",
            data=corps,
            headers={
                "Stripe-Signature": signature or signer(corps),
                "Content-Type": "application/json",
            },
        )

    async def test_webhook_enregistre_la_commande_une_fois(self):
        evenement = {
            "id": "evt_1",
            "type": "checkout.session.completed",
            "data": {"object": session_payee()},
        }
        with self.cles():
            self.assertEqual((await self.envoyer(evenement)).status, 200)
            self.assertEqual((await self.envoyer(evenement)).status, 200)  # Stripe réessaie
        db = get_app_state(self.app).db
        self.assertEqual(await db.commande.count_documents({}), 1)
        c = await db.commande.find_one({"_id": "cs_test_1"})
        self.assertEqual(c["statut"], "payee")
        self.assertEqual(c["email"], "client@example.org")
        self.assertEqual(c["adresse"]["city"], "Caen")
        self.assertEqual(c["panier"], [{"cle": "quatre", "n": 1}, {"cle": "ext:hiver", "n": 1}])
        self.assertEqual(c["total"], 4750)
        self.assertTrue(c["test"])

        with self.cles():
            rep = await self.client.get("/precommande/merci?session_id=cs_test_1")
        texte = await rep.text()
        self.assertIn("client@example.org", texte)
        self.assertIn("Le jeu + les 4 extensions", texte)
        self.assertIn("47,50", texte)

    async def test_webhook_refuse_une_fausse_signature(self):
        evenement = {
            "id": "evt_1",
            "type": "checkout.session.completed",
            "data": {"object": session_payee()},
        }
        with self.cles():
            rep = await self.envoyer(evenement, signature="t=1,v1=00")
        self.assertEqual(rep.status, 400)
        self.assertEqual(await get_app_state(self.app).db.commande.count_documents({}), 0)

    async def test_webhook_ignore_les_autres_paiements(self):
        autre = session_payee(metadata={"origine": "ailleurs"})
        with self.cles():
            rep = await self.envoyer(
                {"id": "evt_2", "type": "checkout.session.completed", "data": {"object": autre}}
            )
        self.assertEqual(rep.status, 200)
        self.assertEqual(await get_app_state(self.app).db.commande.count_documents({}), 0)

    async def test_paiement_differe_en_attente_puis_paye(self):
        attente = session_payee(payment_status="unpaid")
        with self.cles():
            await self.envoyer(
                {"id": "e1", "type": "checkout.session.completed", "data": {"object": attente}}
            )
            db = get_app_state(self.app).db
            self.assertEqual((await db.commande.find_one({}))["statut"], "en_attente")
            await self.envoyer(
                {
                    "id": "e2",
                    "type": "checkout.session.async_payment_succeeded",
                    "data": {"object": session_payee()},
                }
            )
        c = await db.commande.find_one({})
        self.assertEqual(c["statut"], "payee")
        self.assertEqual(len(c["evenements"]), 2)

    async def test_une_commande_payee_ne_redescend_pas(self):
        """Stripe ne garantit pas l'ordre : « payée » puis un vieux « en attente » laisse la commande payée."""
        with self.cles():
            await self.envoyer(
                {
                    "id": "e2",
                    "type": "checkout.session.async_payment_succeeded",
                    "data": {"object": session_payee()},
                }
            )
            await self.envoyer(
                {
                    "id": "e1",
                    "type": "checkout.session.completed",
                    "data": {"object": session_payee(payment_status="unpaid")},
                }
            )
        c = await get_app_state(self.app).db.commande.find_one({})
        self.assertEqual((c["statut"], c["paiement"]), ("payee", "paid"))
        self.assertEqual(len(c["evenements"]), 2)

    def rembourse(self, montant, complet, intention="pi_1", id_="evt_r1"):
        charge = {
            "id": "ch_1",
            "object": "charge",
            "payment_intent": intention,
            "amount": 4750,
            "amount_refunded": montant,
            "refunded": complet,
        }
        return {"id": id_, "type": "charge.refunded", "data": {"object": charge}}

    async def test_remboursement_complet_meme_si_stripe_rejoue_le_paiement(self):
        """Remboursée dans Stripe : la commande sort de l'expédition, et un « payée » rejoué après ne la remet pas."""
        payee = {
            "id": "evt_1",
            "type": "checkout.session.completed",
            "data": {"object": session_payee()},
        }
        with self.cles():
            await self.envoyer(payee)
            self.assertEqual((await self.envoyer(self.rembourse(4750, True))).status, 200)
            await self.envoyer(payee)
        c = await get_app_state(self.app).db.commande.find_one({"_id": "cs_test_1"})
        self.assertEqual((c["statut"], c["rembourse"]), ("remboursee", 4750))
        self.assertEqual(len(c["evenements"]), 3)
        self.assertEqual(commandes._ligne(c)["statut_texte"], "remboursée")

    async def test_remboursement_partiel_la_commande_reste_a_expedier(self):
        payee = {
            "id": "evt_1",
            "type": "checkout.session.completed",
            "data": {"object": session_payee()},
        }
        with self.cles():
            await self.envoyer(payee)
            await self.envoyer(self.rembourse(372, False))
        c = await get_app_state(self.app).db.commande.find_one({"_id": "cs_test_1"})
        self.assertEqual(c["statut"], "payee")
        self.assertEqual(commandes._ligne(c)["statut_texte"], "payée (remboursé : 3,72 €)")

    async def test_remboursement_d_un_autre_paiement_ignore(self):
        payee = {
            "id": "evt_1",
            "type": "checkout.session.completed",
            "data": {"object": session_payee()},
        }
        with self.cles():
            await self.envoyer(payee)
            rep = await self.envoyer(self.rembourse(1000, True, intention="pi_ailleurs"))
            faux = await self.envoyer(self.rembourse(4750, True), signature="t=1,v1=00")
        self.assertEqual((rep.status, faux.status), (200, 400))
        c = await get_app_state(self.app).db.commande.find_one({"_id": "cs_test_1"})
        self.assertEqual(c["statut"], "payee")
        self.assertNotIn("rembourse", c)

    async def test_remise_en_main_propre_gratuite_sans_adresse(self):
        """Remise en main propre à Caen (Hugo, 14/12), à la place du retrait au Pion Magique (mode « retrait »)."""
        appels = []
        with self.cles(), mock.patch.object(boutique, "stripe", faux_stripe(appels=appels)):
            rep = await self.client.post(
                "/precommande/paiement",
                json={"panier": [{"cle": "jeu", "n": 1}], "livraison": "retrait", "cgv": True},
            )
        self.assertEqual(rep.status, 200)
        params = appels[-1][2]
        livraison = params["shipping_options"][0]["shipping_rate_data"]
        self.assertEqual(livraison["fixed_amount"]["amount"], 0)  # même sous le seuil
        self.assertEqual(livraison["display_name"], "Remise en main propre à Caen · gratuit")
        self.assertNotIn("shipping_address_collection", params)
        self.assertEqual(params["metadata"]["livraison"], "retrait")
        self.assertTrue(params["name_collection"]["individual"]["enabled"])
        message = params["custom_text"]["submit"]["message"]
        self.assertEqual(message, "Commande : remise en main propre à Caen. " + PHRASE_REMISE)
        self.assertNotIn("Pion Magique", json.dumps(params, ensure_ascii=False))

    @mock.patch.object(boutique, "temps_de_noel", lambda quand=None: True)
    async def test_question_avant_noel_pour_la_remise_en_main_propre_seulement(self):
        """Liste déroulante de Stripe « Vous l'aimeriez avant Noël ? » : remise en main propre seulement."""
        appels = []
        with self.cles(), mock.patch.object(boutique, "stripe", faux_stripe(appels=appels)):
            await self.client.post(
                "/precommande/paiement",
                json={"panier": [{"cle": "jeu", "n": 1}], "livraison": "retrait", "cgv": True},
            )
            remise = appels[-1][2]
            await self.payer([{"cle": "jeu", "n": 1}])  # point relais
            relais_ = appels[-1][2]
        (champ,) = remise["custom_fields"]
        self.assertEqual(
            (champ["key"], champ["type"], champ["optional"]), ("noel", "dropdown", False)
        )
        self.assertEqual(champ["label"]["custom"], "Vous l'aimeriez avant Noël ?")
        self.assertEqual(
            champ["dropdown"]["options"],
            [
                {"label": "Oui, si possible", "value": "oui"},
                {"label": "Pas pressé", "value": "non"},
            ],
        )
        # limites de Stripe : 3 champs au plus, clé et valeurs alphanumériques
        self.assertTrue(champ["key"].isalnum())
        self.assertTrue(all(o["value"].isalnum() for o in champ["dropdown"]["options"]))
        self.assertEqual([c["key"] for c in relais_["custom_fields"]], ["relais"])
        # aplati pour l'API de Stripe
        self.assertIn(
            ("custom_fields[0][dropdown][options][1][label]", "Pas pressé"),
            boutique.aplatir({"custom_fields": remise["custom_fields"]}),
        )

    async def test_reponse_avant_noel_gardee_et_visible_par_hugo(self):
        """La réponse du client arrive par le webhook ; elle se voit dans /precommande/commandes et l'export CSV."""
        session = session_payee(
            metadata={"panier": "jeu*1", "origine": "precommande", "livraison": "retrait"},
            collected_information=None,
            customer_details={"email": "c@example.org", "individual_name": "C D", "phone": None},
            custom_fields=[
                {
                    "key": "noel",
                    "type": "dropdown",
                    "dropdown": {"value": "oui", "options": []},
                    "text": None,
                }
            ],
        )
        evenement = {
            "id": "evt_1",
            "type": "checkout.session.completed",
            "data": {"object": session},
        }

        async def admin(_request):
            return None, {}

        with self.cles(), mock.patch.object(commandes, "_admin", admin):
            self.assertEqual((await self.envoyer(evenement)).status, 200)
            csv = await (await self.client.get("/precommande/commandes.csv")).text()
        c = await get_app_state(self.app).db.commande.find_one({"_id": "cs_test_1"})
        self.assertEqual((c["mode_livraison"], c["avant_noel"]), ("retrait", "oui"))
        ligne = commandes._ligne(c)
        self.assertEqual(
            (ligne["mode"], ligne["avant_noel"]), ("Remise en main propre", "Oui, si possible")
        )
        entete, donnees = csv.splitlines()[:2]
        self.assertIn(";Livraison;Avant Noël;", entete)
        self.assertIn(";Remise en main propre;Oui, si possible;", donnees)
        # « Pas pressé », réponse inconnue, point relais
        for champs, attendu in (
            ([{"key": "noel", "dropdown": {"value": "non"}}], "non"),
            ([{"key": "noel", "dropdown": {"value": "demain"}}], ""),
            ([{"key": "relais", "text": {"value": "Tabac"}}], ""),
            (None, ""),
        ):
            self.assertEqual(
                boutique.commande_depuis_session(session_payee(custom_fields=champs))["avant_noel"],
                attendu,
            )
        self.assertEqual(
            commandes._ligne({"_id": "x", "avant_noel": "non"})["avant_noel"], "Pas pressé"
        )
        # page des commandes (ouverte ici à un invité) : la réponse sous le mode de livraison
        with mock.patch.object(commandes, "_admin", commandes.get_user_context):
            page = await (await self.client.get("/precommande/commandes")).text()
        self.assertIn("Avant Noël&nbsp;? Oui, si possible", page)
        self.assertIn('<option value="main_propre">', page)

    async def test_adresse_copiable_champ_par_champ(self):
        """Hugo, 22/12/2026 : l'adresse se copie d'un toucher, champ par champ (formulaire du transporteur)."""
        await get_app_state(self.app).db.commande.insert_one(
            {
                "_id": "cs_test_9",
                "statut": "payee",
                "nom": "A B",
                "email": "a@example.org",
                "telephone": "+33600000000",
                "panier": [{"cle": "jeu", "n": 1}],
                "adresse": {
                    "line1": "1 rue des Lilas",
                    "line2": "Bât. B",
                    "postal_code": "14000",
                    "city": "Caen",
                    "country": "FR",
                },
                "relais": {"id": "4720R", "nom": "Tabac <Gare>"},
            }
        )
        ligne = commandes._ligne(await get_app_state(self.app).db.commande.find_one({}))
        self.assertEqual(ligne["lignes_adresse"], ["1 rue des Lilas", "Bât. B"])
        self.assertEqual(
            (ligne["code_postal"], ligne["ville"], ligne["pays"]), ("14000", "Caen", "")
        )
        self.assertEqual(ligne["adresse"], "1 rue des Lilas, Bât. B, 14000, Caen, FR")  # export CSV
        with mock.patch.object(commandes, "_admin", commandes.get_user_context):
            page = await (await self.client.get("/precommande/commandes")).text()
        # nom et prénom séparés, téléphone comme dans le formulaire (Hugo, 29/12)
        for champ in ("A", "B", "0600000000", "4720R", "Tabac &lt;Gare&gt;", "14000", "Caen"):
            self.assertIn('class="copie" title="Copier">%s</button>' % champ, page)
        self.assertIn('data-copie="A B\n1 rue des Lilas\nBât. B\n14000 Caen">Tout</button>', page)
        # hors de France, le pays aussi
        autre = {"_id": "x", "adresse": {"city": "Liège", "country": "BE"}}
        ligne = commandes._ligne(autre)
        self.assertEqual((ligne["ville"], ligne["pays"]), ("Liège", "BE"))

    async def test_pas_de_retrait_si_la_boutique_est_retiree(self):
        """Sans « retrait » dans precommande.json, ni choix sur la page ni livraison gratuite par le serveur."""
        sans = {k: v for k, v in PRIX.items() if k != "retrait"}
        appels = []
        with (
            self.cles(),
            mock.patch.object(boutique, "lire_prix", lambda: sans),
            mock.patch.object(boutique, "stripe", faux_stripe(appels=appels)),
        ):
            rep = await self.client.post(
                "/precommande/paiement",
                json={"panier": [{"cle": "jeu", "n": 1}], "livraison": "retrait", "cgv": True},
            )
            page = await (await self.client.get("/precommande")).text()
        self.assertEqual(rep.status, 400)
        self.assertEqual(appels, [])
        self.assertNotIn('value="retrait"', page)
        self.assertNotIn("main propre", page)

    async def test_mode_de_livraison_inconnu(self):
        with self.cles(), mock.patch.object(boutique, "stripe", faux_stripe()):
            rep = await self.client.post(
                "/precommande/paiement",
                json={"panier": [{"cle": "jeu", "n": 1}], "livraison": "drone", "cgv": True},
            )
        self.assertEqual(rep.status, 400)

    async def test_moyens_de_paiement_inutiles_retires(self):
        appels = []
        with self.cles(), mock.patch.object(boutique, "stripe", faux_stripe(appels=appels)):
            await self.payer([{"cle": "jeu", "n": 1}])
        exclus = appels[-1][2]["excluded_payment_method_types"]
        for moyen in ("klarna", "amazon_pay", "bancontact", "mb_way", "eps", "satispay"):
            self.assertIn(moyen, exclus)
        self.assertNotIn("card", exclus)

    async def test_cgv_obligatoires(self):
        """Case « J'accepte les CGV » du panier (CGV, art. 2 et 6) : sans elle, pas de page de paiement."""
        appels = []
        with self.cles(), mock.patch.object(boutique, "stripe", faux_stripe(appels=appels)):
            for corps in (
                {"panier": [{"cle": "jeu", "n": 1}]},
                {"panier": [{"cle": "jeu", "n": 1}], "cgv": False},
                {"panier": [{"cle": "jeu", "n": 1}], "cgv": "oui"},  # seul le vrai booléen compte
            ):
                rep = await self.client.post("/precommande/paiement", json=corps)
                self.assertEqual(rep.status, 400)
                self.assertTrue((await rep.json())["cgv_manquantes"])
        self.assertEqual(appels, [])  # Stripe n'a pas été appelé

    @mock.patch.object(boutique, "temps_de_noel", lambda quand=None: False)
    async def test_sans_recherche_des_relais_le_client_peut_indiquer_son_relais(self):
        """Pas de compte Chronopost : Stripe demande l'adresse, et un champ facultatif pour le relais souhaité."""
        appels = []
        with self.cles(), mock.patch.object(boutique, "stripe", faux_stripe(appels=appels)):
            await self.payer([{"cle": "jeu", "n": 1}])
        params = appels[-1][2]
        self.assertEqual(params["shipping_address_collection"], {"allowed_countries": ["FR"]})
        (champ,) = params["custom_fields"]
        self.assertEqual((champ["key"], champ["type"], champ["optional"]), ("relais", "text", True))
        self.assertLessEqual(len(champ["label"]["custom"]), 50)  # limite de Stripe
        self.assertIn("le plus proche", params["custom_text"]["shipping_address"]["message"])
        self.assertIn("Commande : expédition", params["custom_text"]["submit"]["message"])
        # remise en main propre : ni adresse, ni champ de relais, ni question sur Noël le reste de l'année
        with self.cles(), mock.patch.object(boutique, "stripe", faux_stripe(appels=appels)):
            await self.client.post(
                "/precommande/paiement",
                json={"panier": [{"cle": "jeu", "n": 1}], "livraison": "retrait", "cgv": True},
            )
        self.assertNotIn("custom_fields", appels[-1][2])
        self.assertNotIn("shipping_address", appels[-1][2].get("custom_text", {}))

    def test_relais_souhaite_et_cgv_gardes_dans_la_commande(self):
        s = session_payee(
            metadata={"panier": "jeu*1", "origine": "precommande", "cgv": "oui"},
            custom_fields=[
                {"key": "relais", "type": "text", "text": {"value": " Tabac de la Gare, Bayeux "}}
            ],
        )
        c = boutique.commande_depuis_session(s)
        self.assertEqual(c["relais_souhaite"], "Tabac de la Gare, Bayeux")
        self.assertTrue(c["cgv"])
        sans = boutique.commande_depuis_session(session_payee())
        self.assertEqual(sans["relais_souhaite"], "")
        self.assertFalse(sans["cgv"])
        # page des commandes : le relais souhaité, à côté de l'adresse
        c["_id"] = "cs_test_1"
        self.assertEqual(commandes._ligne(c)["relais"], "Souhaité : Tabac de la Gare, Bayeux")
        # e-mail de confirmation : le relais demandé, ou le plus proche de l'adresse
        texte = courriels._livraison(c, PRIX)
        self.assertIn("au relais que vous avez demandé : Tabac de la Gare, Bayeux", texte)
        self.assertIn(
            "au relais le plus proche de votre adresse (1 rue, 14000 Caen)",
            courriels._livraison(sans, PRIX),
        )


class OffreLancementTestCase(AioHTTPTestCase):
    """Offre de lancement (Hugo, 20/11) : 4 € sur le jeu seul contre l'inscription à la newsletter."""

    async def get_application(self):
        return make_app(db_client=AsyncMongoMockClient(), simple_cookie_storage=True)

    def setUp(self):
        super().setUp()
        self.prix = mock.patch.object(boutique, "lire_prix", lambda: PRIX)
        self.prix.start()
        self.addCleanup(self.prix.stop)
        # choix du relais : testé à part (RelaisChoisiTestCase) ; ici, l'ancien chemin (adresse chez Stripe)
        sans_relais = mock.patch.object(relais, "actif", lambda: False)
        sans_relais.start()
        self.addCleanup(sans_relais.stop)

    def test_offre_terminee_apres_sa_date(self):
        from datetime import date

        prix = {"newsletter": {"code": "ESSAI4", "fin": "2026-12-25"}}
        self.assertIsNotNone(boutique.offre_newsletter(prix, date(2026, 12, 25)))
        self.assertIsNone(boutique.offre_newsletter(prix, date(2026, 12, 26)))
        self.assertIsNone(boutique.offre_newsletter({}, date(2026, 12, 1)))

    async def test_inscription_donne_le_code_et_garde_le_consentement(self):
        rep = await self.client.post("/precommande/newsletter", json={"email": " Hugo@Exemple.fr "})
        self.assertEqual(rep.status, 200)
        self.assertEqual((await rep.json())["code"], "ESSAI4")
        # deux fois la même adresse : une seule inscription
        await self.client.post("/precommande/newsletter", json={"email": "hugo@exemple.fr"})
        db = get_app_state(self.app).db
        self.assertEqual(await db.newsletter.count_documents({}), 1)
        inscrit = await db.newsletter.find_one({"_id": "hugo@exemple.fr"})
        self.assertIn("15 ans", inscrit["consentement"])
        self.assertFalse(inscrit["desinscrit"])

    async def test_adresse_invalide_ou_robot(self):
        for email in ("", "pas-une-adresse", "a@b", "x" * 300 + "@exemple.fr"):
            rep = await self.client.post("/precommande/newsletter", json={"email": email})
            self.assertEqual(rep.status, 400, email)
        # champ caché rempli : réponse normale, rien d'enregistré
        rep = await self.client.post(
            "/precommande/newsletter", json={"email": "robot@exemple.fr", "site": "http://spam"}
        )
        self.assertEqual(rep.status, 200)
        self.assertEqual(await get_app_state(self.app).db.newsletter.count_documents({}), 0)

    async def test_code_tape_dans_le_panier(self):
        rep = await self.client.post("/precommande/code", json={"code": " essai4 "})
        self.assertEqual(rep.status, 200)
        self.assertEqual(await rep.json(), {"code": "ESSAI4", "remise": 4.0})
        rep = await self.client.post("/precommande/code", json={"code": "AUTRE"})
        self.assertEqual(rep.status, 404)
        rep = await self.client.post("/precommande/code", json={"code": ""})
        self.assertEqual(rep.status, 400)

    async def test_code_4_euros_sur_chaque_jeu(self):
        appels = []
        cles = mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk_test_essai"})
        with cles, mock.patch.object(boutique, "stripe", faux_stripe(appels=appels)):
            rep = await self.client.post(
                "/precommande/paiement",
                json={
                    "panier": [{"cle": "jeu", "n": 3}, {"cle": "quatre", "n": 1}],
                    "cgv": True,
                    "code": "essai4",
                },
            )
        self.assertEqual(rep.status, 200)
        params = appels[-1][2]
        jeu = params["line_items"][0]
        # 20 € - 4 € = 16 € pour chacun des 3 jeux, même produit Stripe ; le pack garde son prix
        self.assertEqual(jeu["quantity"], 3)
        self.assertEqual(jeu["price_data"]["unit_amount"], 1600)
        self.assertIn(
            "Code ESSAI4 appliqué : 4 € économisés par jeu",
            jeu["price_data"]["product_data"]["description"],
        )
        self.assertEqual(
            params["payment_intent_data"]["description"], "Commande MATATAK, code ESSAI4 (−12 €)"
        )
        self.assertEqual(params["branding_settings"]["icon"]["type"], "url")
        self.assertEqual(
            params["line_items"][1], {"quantity": 1, "price": "price_matatak_jeu_quatre"}
        )
        self.assertNotIn("allow_promotion_codes", params)
        self.assertEqual(params["metadata"]["code"], "ESSAI4")
        self.assertEqual(params["metadata"]["remise"], "1200")
        self.assertIn(
            "Code promo ESSAI4 appliqué sur L'Essentiel : 12 € économisés.",
            params["custom_text"]["submit"]["message"],
        )

    async def test_code_refuse_au_paiement(self):
        appels = []
        cles = mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk_test_essai"})
        with cles, mock.patch.object(boutique, "stripe", faux_stripe(appels=appels)):
            rep = await self.client.post(
                "/precommande/paiement",
                json={"panier": [{"cle": "jeu", "n": 1}], "code": "FAUX", "cgv": True},
            )
        self.assertEqual(rep.status, 400)
        self.assertTrue((await rep.json())["code_refuse"])
        self.assertEqual(appels, [])

    async def test_sans_code_pas_de_champ_code_chez_stripe(self):
        appels = []
        cles = mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk_test_essai"})
        with cles, mock.patch.object(boutique, "stripe", faux_stripe(appels=appels)):
            await self.client.post(
                "/precommande/paiement", json={"panier": [{"cle": "jeu", "n": 1}], "cgv": True}
            )
        params = appels[-1][2]
        self.assertNotIn("allow_promotion_codes", params)
        self.assertEqual(params["line_items"][0], {"quantity": 1, "price": "price_matatak_jeu"})


class CodesTestCase(unittest.TestCase):
    """Paliers dégressifs de la newsletter et codes de créateurs (Hugo, 20/11)."""

    PRIX = {
        "jeu": 20.0,
        "newsletter": {
            "paliers": [
                {"code": "ESSAI4", "remise": 4, "fin": "2026-12-06"},
                {"code": "ESSAI2", "remise": 2, "fin": "2026-12-15"},
            ]
        },
        "codes": [{"code": "CREA4", "remise": 4, "debut": "2026-12-01", "fin": "2026-12-10"}],
    }

    def test_paliers(self):
        from datetime import date

        self.assertEqual(boutique.offre_newsletter(self.PRIX, date(2026, 12, 6))["code"], "ESSAI4")
        self.assertEqual(boutique.offre_newsletter(self.PRIX, date(2026, 12, 7))["code"], "ESSAI2")
        self.assertIsNone(boutique.offre_newsletter(self.PRIX, date(2026, 12, 16)))
        # un code de palier fini ne marche plus
        self.assertEqual(boutique.remise_code(self.PRIX, "essai4", date(2026, 12, 6)), 400)
        self.assertEqual(boutique.remise_code(self.PRIX, "ESSAI4", date(2026, 12, 7)), 0)
        self.assertEqual(boutique.remise_code(self.PRIX, "ESSAI2", date(2026, 12, 7)), 200)

    def test_code_de_createur_entre_ses_dates(self):
        from datetime import date

        self.assertEqual(boutique.remise_code(self.PRIX, "CREA4", date(2026, 11, 30)), 0)
        self.assertEqual(boutique.remise_code(self.PRIX, " crea4 ", date(2026, 12, 1)), 400)
        self.assertEqual(boutique.remise_code(self.PRIX, "CREA4", date(2026, 12, 10)), 400)
        self.assertEqual(boutique.remise_code(self.PRIX, "CREA4", date(2026, 12, 11)), 0)
        self.assertEqual(boutique.remise_code(self.PRIX, "", date(2026, 12, 5)), 0)

    def test_ancien_format_accepte(self):
        from datetime import date

        prix = {"jeu": 20.0, "newsletter": {"code": "ESSAI4", "remise": 4, "fin": "2026-12-15"}}
        self.assertEqual(boutique.remise_code(prix, "ESSAI4", date(2026, 12, 15)), 400)


class ExtensionsPlusTardTestCase(AioHTTPTestCase):
    """Hugo, 24/11 : les extensions sortent plus tard. Les offres avec extensions restent affichées avec leur prix,
    « Bientôt disponible » et « Prévenez-moi » ; seul le jeu se commande, le serveur refuse le reste.
    """

    PRIX = {**PRIX, "extensions_dispo": False, "extensions_sortie": "début 2027"}

    async def get_application(self):
        return make_app(db_client=AsyncMongoMockClient(), simple_cookie_storage=True)

    def setUp(self):
        super().setUp()
        self.prix = mock.patch.object(boutique, "lire_prix", lambda: self.PRIX)
        self.prix.start()
        self.addCleanup(self.prix.stop)
        # choix du relais : testé à part (RelaisChoisiTestCase) ; ici, l'ancien chemin (adresse chez Stripe)
        sans_relais = mock.patch.object(relais, "actif", lambda: False)
        sans_relais.start()
        self.addCleanup(sans_relais.stop)

    async def test_page_offres_visibles_mais_pas_en_vente(self):
        texte = await (await self.client.get("/precommande")).text()
        self.assertIn("Bientôt disponible · début 2027", texte)
        self.assertIn("40 €", texte)  # le prix du pack reste affiché
        self.assertEqual(texte.count("mt-btn-large ajouter"), 1)  # seulement le jeu
        self.assertEqual(texte.count("mt-btn-large prevenir"), 2)
        self.assertNotIn('data-cle="ext:', texte)  # pas de compteur sur les extensions à l'unité

    async def test_seul_le_jeu_se_commande(self):
        appels = []
        cles = mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk_test_essai"})
        with cles, mock.patch.object(boutique, "stripe", faux_stripe(appels=appels)):
            for lignes in (
                [{"cle": "quatre", "n": 1}],
                [{"cle": "jeu", "n": 1}, {"cle": "ext:ete", "n": 1}],
            ):
                rep = await self.client.post(
                    "/precommande/paiement", json={"panier": lignes, "cgv": True}
                )
                self.assertEqual(rep.status, 400, lignes)
                self.assertTrue((await rep.json())["pas_dispo"])
            self.assertEqual(appels, [])  # rien demandé à Stripe
            rep = await self.client.post(
                "/precommande/paiement", json={"panier": [{"cle": "jeu", "n": 2}], "cgv": True}
            )
        self.assertEqual(rep.status, 200)

    async def test_prevenez_moi_garde_l_interet(self):
        rep = await self.client.post(
            "/precommande/newsletter", json={"email": "a@exemple.fr", "interet": "extensions"}
        )
        self.assertEqual(rep.status, 200)
        inscrit = await get_app_state(self.app).db.newsletter.find_one({"_id": "a@exemple.fr"})
        self.assertEqual(inscrit["interets"], ["extensions"])
        self.assertIn(
            "En laissant votre e-mail", inscrit["consentement"]
        )  # la phrase affichée, pas celle du code


class RelaisChoisiTestCase(AioHTTPTestCase):
    """Hugo, 24/11 : le client choisit son point relais sur notre page, avant Stripe."""

    RELAIS = {
        "id": "1234A",
        "nom": "PRES",
        "adresse": "1 rue A",
        "code_postal": "14000",
        "ville": "CAEN",
    }

    async def get_application(self):
        return make_app(db_client=AsyncMongoMockClient(), simple_cookie_storage=True)

    def setUp(self):
        super().setUp()
        self.prix = mock.patch.object(boutique, "lire_prix", lambda: PRIX)
        self.prix.start()
        self.addCleanup(self.prix.stop)

    async def test_relais_obligatoire_puis_transmis(self):
        appels = []
        cles = mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk_test_essai"})
        with cles, mock.patch.object(boutique, "stripe", faux_stripe(appels=appels)):
            rep = await self.client.post(
                "/precommande/paiement", json={"panier": [{"cle": "jeu", "n": 1}], "cgv": True}
            )
            self.assertEqual(rep.status, 400)
            self.assertTrue((await rep.json())["relais_manquant"])
            rep = await self.client.post(
                "/precommande/paiement",
                json={"panier": [{"cle": "jeu", "n": 1}], "relais": self.RELAIS, "cgv": True},
            )
        self.assertEqual(rep.status, 200)
        params = appels[-1][2]
        self.assertNotIn("shipping_address_collection", params)  # plus d'adresse chez Stripe
        self.assertEqual(json.loads(params["metadata"]["relais"]), self.RELAIS)
        self.assertIn("point relais Chronopost PRES", params["custom_text"]["submit"]["message"])
        session = {"metadata": {"relais": params["metadata"]["relais"]}}
        self.assertEqual(boutique.commande_depuis_session(session)["relais"], self.RELAIS)

    async def test_recherche_faux_relais_hors_prod(self):
        with mock.patch.dict(os.environ, {"CHRONOPOST_COMPTE": ""}):
            rep = await self.client.get("/precommande/relais?cp=14000&ville=Caen")
            self.assertEqual(rep.status, 200)
            d = await rep.json()
            self.assertTrue(d["exemple"])
            self.assertEqual(len(d["relais"]), 5)
            rep = await self.client.get("/precommande/relais?cp=abc")
            self.assertEqual(rep.status, 400)


class CourrielsTestCase(AioHTTPTestCase):
    """E-mails aux clients (Hugo, 24/11) : confirmation avec les CGV une seule fois par commande, nouvelles à
    chaque étape ; sans SMTP réglé, rien ne part, tout est gardé « en_attente »."""

    async def get_application(self):
        return make_app(db_client=AsyncMongoMockClient(), simple_cookie_storage=True)

    def setUp(self):
        super().setUp()
        for p in (
            mock.patch.object(boutique, "lire_prix", lambda: PRIX),
            mock.patch.dict(
                os.environ,
                {"SMTP_HOTE": "", "STRIPE_WEBHOOK_SECRET": SECRET, "COURRIEL_ALERTE": ""},
            ),
        ):
            p.start()
            self.addCleanup(p.stop)

    async def webhook(self):
        corps = json.dumps(
            {
                "id": "evt_1",
                "type": "checkout.session.completed",
                "data": {"object": session_payee()},
            }
        ).encode()
        return await self.client.post(
            "/precommande/webhook", data=corps, headers={"Stripe-Signature": signer(corps)}
        )

    async def test_confirmation_une_seule_fois_gardee_sans_smtp(self):
        self.assertEqual((await self.webhook()).status, 200)
        self.assertEqual((await self.webhook()).status, 200)  # Stripe réessaie
        db = get_app_state(self.app).db
        self.assertEqual(await db.courriel.count_documents({}), 1)
        mail = await db.courriel.find_one({})
        self.assertEqual(
            (mail["genre"], mail["statut"], mail["a"]),
            ("confirmation", "en_attente", "client@example.org"),
        )
        self.assertIsNotNone(mail["brut"])  # gardé tel quel pour partir plus tard

    async def test_alerte_a_chaque_commande(self):
        """Hugo, 26/12/2026 : prévenu à chaque commande payée, une seule fois, même si Stripe réessaie."""
        with mock.patch.dict(os.environ, {"COURRIEL_ALERTE": "hugo@example.org"}):
            await self.webhook()
            await self.webhook()
        db = get_app_state(self.app).db
        self.assertEqual(await db.courriel.count_documents({"genre": "confirmation"}), 1)
        self.assertEqual(await db.courriel.count_documents({"genre": "alerte"}), 1)
        mail = await db.courriel.find_one({"genre": "alerte"})
        self.assertEqual(mail["a"], "hugo@example.org")
        self.assertEqual(mail["sujet"], "[TEST] Nouvelle commande : A B, 47,50 €")
        texte = message_from_bytes(mail["brut"], policy=policy.default)
        texte = texte.get_body(preferencelist=("plain",)).get_content()
        self.assertIn("1 × MATATAK, le jeu + les 4 extensions", texte)
        self.assertIn("Point relais (Caen).", texte)
        self.assertIn("/precommande/commandes", texte)
        # le détail du client reste sur la page des commandes
        for prive in ("client@example.org", "+33600000000", "1 rue"):
            self.assertNotIn(prive, texte)

    async def test_alerte_meme_si_la_confirmation_echoue(self):
        with (
            mock.patch.dict(os.environ, {"COURRIEL_ALERTE": "hugo@example.org"}),
            mock.patch.object(courriels, "confirmation", side_effect=ValueError),
        ):
            self.assertEqual((await self.webhook()).status, 200)
        db = get_app_state(self.app).db
        self.assertEqual(await db.courriel.count_documents({"genre": "alerte"}), 1)

    async def test_envoi_quand_le_smtp_est_regle(self):
        envoyes = []
        reglages = {
            "hote": "smtp",
            "port": 465,
            "utilisateur": "u",
            "mot_de_passe": "p",
            "de": "MATATAK <c@m.org>",
        }
        with (
            mock.patch.object(courriels, "reglages", lambda: reglages),
            mock.patch.object(courriels, "_envoyer_smtp", lambda msg, r: envoyes.append(msg)),
        ):
            await self.webhook()
        self.assertEqual(len(envoyes), 1)
        msg = envoyes[0]
        self.assertEqual(msg["Subject"], "Votre commande MATATAK est confirmée")
        texte = msg.get_body(preferencelist=("plain",)).get_content()
        self.assertIn("1 × MATATAK, le jeu + les 4 extensions", texte)
        self.assertIn("Total payé : 47,50 €", texte)
        self.assertIn("14 jours", texte)
        self.assertIn("Expédition prévue : début janvier 2027.", texte)
        self.assertNotIn("Noël", texte)  # point relais : pas de phrase sur Noël
        self.assertNotIn("SMS", texte)

    def test_confirmation_avec_les_cgv(self):
        with tempfile.NamedTemporaryFile("w", suffix=".html", delete=False) as f:
            f.write("<h1>CGV</h1>")
        self.addCleanup(os.unlink, f.name)
        commande = boutique.commande_depuis_session(session_payee())
        commande["_id"] = "cs_test_abcdefgh"
        with mock.patch.object(courriels, "FICHIER_CGV", Path(f.name)):
            msg = courriels.confirmation(commande, PRIX)
        pj = [p.get_filename() for p in msg.iter_attachments()]
        self.assertEqual(pj, ["MATATAK-conditions-generales-de-vente.html"])
        self.assertIn("ABCDEFGH", msg.get_body(preferencelist=("plain",)).get_content())

    async def test_pages_des_commandes_reservees(self):
        for url in ("/precommande/commandes", "/precommande/commandes.csv"):
            self.assertEqual((await self.client.get(url)).status, 404, url)
        rep = await self.client.post(
            "/precommande/commandes/nouvelle", json={"ids": ["x"], "etape": "fabrication"}
        )
        self.assertEqual(rep.status, 404)

    async def test_nouvelle_expediee_avec_suivi(self):
        await self.webhook()

        async def admin(_request):
            return None, {}

        with mock.patch.object(commandes, "_admin", admin):
            rep = await self.client.post(
                "/precommande/commandes/nouvelle", json={"ids": ["cs_test_1"], "etape": "expediee"}
            )
            self.assertEqual(rep.status, 400)  # il faut le numéro de suivi
            rep = await self.client.post(
                "/precommande/commandes/nouvelle",
                json={"ids": ["cs_test_1"], "etape": "expediee", "suivi": "XY123456789FR"},
            )
            self.assertEqual(await rep.json(), {"resultats": {"cs_test_1": "en_attente"}})
            csv = await (await self.client.get("/precommande/commandes.csv")).text()
        db = get_app_state(self.app).db
        c = await db.commande.find_one({"_id": "cs_test_1"})
        self.assertEqual((c["etape"], c["suivi"]), ("expediee", "XY123456789FR"))
        mail = await db.courriel.find_one({"genre": "expediee"})
        self.assertIn("XY123456789FR", mail["brut"].decode("utf-8", "replace"))
        self.assertIn("Commande;Date;Paiement", csv)
        self.assertIn("XY123456789FR", csv)

    def test_export_csv_sans_formule(self):
        """Injection de formule : un nom tapé « =HYPERLINK(...) » ne doit pas devenir une formule dans Excel."""
        self.assertEqual(
            commandes.cellule_csv('=HYPERLINK("http://x")'), '\'=HYPERLINK("http://x")'
        )
        for v in ("+cmd|' /C calc'!A0", "-2+3", "@SUM(A1)", "\tx"):
            self.assertTrue(commandes.cellule_csv(v).startswith("'"), v)
        for v in ("+33 6 12 34 56 78", "Hugo", "14 rue de Caen", "29 €", ""):
            self.assertEqual(commandes.cellule_csv(v), v)

    def test_commandes_a_l_heure_de_paris_et_statut_en_francais(self):
        from datetime import datetime, timezone

        ligne = commandes._ligne(
            {"_id": "cs_test_1", "cree": datetime(2026, 11, 30, 23, 53), "statut": "payee"}
        )
        self.assertEqual(ligne["cree"].strftime("%d/%m %H:%M"), "01/12 00:53")
        self.assertEqual(ligne["statut_texte"], "payée")
        avec_fuseau = datetime(2026, 7, 1, 10, 0, tzinfo=timezone.utc)
        self.assertEqual(commandes.heure_de_paris(avec_fuseau).hour, 12)  # heure d'été


class PagesLegalesTestCase(AioHTTPTestCase):
    """/cgv et /mentions-legales : texte du dépôt privé ; bandeau « Brouillon » tant qu'il reste à compléter."""

    async def get_application(self):
        return make_app(db_client=AsyncMongoMockClient(), simple_cookie_storage=True)

    async def test_pages_legales(self):
        from views import cgv

        with tempfile.TemporaryDirectory() as d:
            Path(d, "cgv.html").write_text(
                '<h1>CGV</h1><mark class="a-completer">[À COMPLÉTER]</mark>'
            )
            Path(d, "mentions-legales.html").write_text("<h1>Mentions</h1>")
            with mock.patch.object(cgv, "DONNEES", Path(d)):
                rep = await self.client.get("/cgv")
                self.assertEqual(rep.status, 200)
                self.assertIn("Brouillon", await rep.text())
                rep = await self.client.get("/mentions-legales")
                self.assertEqual(rep.status, 200)
                self.assertNotIn("Brouillon", await rep.text())
            with mock.patch.object(cgv, "DONNEES", Path(d, "absent")):
                self.assertEqual((await self.client.get("/cgv")).status, 404)


class PageSimpleTestCase(AioHTTPTestCase):
    """ESSAI (Hugo, 24/11) : /precommande/simple, une offre et un bouton, non indexée."""

    async def get_application(self):
        return make_app(db_client=AsyncMongoMockClient(), simple_cookie_storage=True)

    def setUp(self):
        super().setUp()
        p = mock.patch.object(boutique, "lire_prix", lambda: PRIX)
        p.start()
        self.addCleanup(p.stop)

    async def test_page_simple(self):
        rep = await self.client.get("/precommande/simple")
        self.assertEqual(rep.status, 200)
        texte = await rep.text()
        self.assertIn("noindex", texte)
        self.assertEqual(texte.count("ps-commander"), 1)  # un seul bouton d'action
        self.assertIn("20 €", texte)


class OuvertureTestCase(AioHTTPTestCase):
    """Interrupteur unique de l'ouverture (Hugo, 30/11) : `"ouverte"` dans precommande.json bascule boutons,
    liens CGV et mentions légales, indexation de /precommande et sitemap."""

    async def get_application(self):
        return make_app(db_client=AsyncMongoMockClient(), simple_cookie_storage=True)

    def ouvrir(self, ouverte):
        p = mock.patch.object(boutique, "lire_prix", lambda: dict(PRIX, ouverte=ouverte))
        p.start()
        self.addCleanup(p.stop)

    async def test_fermee(self):
        self.ouvrir(False)
        vitrine = await (await self.client.get("/")).text()
        self.assertIn(
            'href="https://www.instagram.com/_matatak/" rel="noopener" target="_blank"', vitrine
        )
        self.assertNotIn('href="/precommande"', vitrine)
        self.assertNotIn('href="/cgv"', vitrine)
        self.assertNotIn("/precommande", await (await self.client.get("/sitemap.xml")).text())
        page = await (await self.client.get("/precommande")).text()
        self.assertIn('content="noindex"', page)
        self.assertIn("Mode test", page)

    async def test_ouverte(self):
        self.ouvrir(True)
        vitrine = await (await self.client.get("/")).text()
        self.assertIn('href="/precommande">Commander', vitrine)
        self.assertNotIn('target="_blank">Commander', vitrine)  # Instagram reste en pied de page
        self.assertIn('href="/cgv"', vitrine)
        self.assertIn('href="/mentions-legales"', vitrine)
        plan = await (await self.client.get("/sitemap.xml")).text()
        for page in ("/precommande<", "/cgv<", "/mentions-legales<"):
            self.assertIn(page, plan)
        page = await (await self.client.get("/precommande")).text()
        self.assertNotIn('content="noindex"', page)
        self.assertNotIn("Mode test", page)


@mock.patch.object(boutique, "temps_de_noel", lambda quand=None: True)
class RemiseEnMainPropreTestCase(AioHTTPTestCase):
    """Nuit du 15/12/2026 (Hugo, 14/12) : remise en main propre à Caen à la place du retrait au Pion Magique, SMS
    « Un cadeau pour Noël ? » (rien tant que le numéro est vide), carte à imprimer sous le sapin pour tous, et
    aucune page qui promette le jeu avant Noël ni ne cite le 18 décembre."""

    async def get_application(self):
        return make_app(db_client=AsyncMongoMockClient(), simple_cookie_storage=True)

    def reglages(self, **autres):
        p = mock.patch.object(boutique, "lire_prix", lambda: dict(PRIX, **autres))
        p.start()
        self.addCleanup(p.stop)

    def commande(self, mode="retrait"):
        c = boutique.commande_depuis_session(
            session_payee(metadata={"panier": "jeu*1", "origine": "precommande", "livraison": mode})
        )
        c["_id"] = "cs_test_abcdefgh"
        return c

    @staticmethod
    def corps(msg):
        texte = msg.get_body(preferencelist=("plain",)).get_content()
        html = msg.get_body(preferencelist=("html",)).get_content()
        return texte, html

    def test_e_mail_de_la_remise_en_main_propre(self):
        prix = dict(PRIX, contact={"courriel": "contact@matatak.org", "instagram": "@_matatak"})
        texte, html = self.corps(courriels.confirmation(self.commande(), prix))
        self.assertIn("Remise en main propre à Caen, gratuite.", texte)
        self.assertIn(PHRASE_REMISE, texte)
        self.assertIn(
            "Un cadeau pour Noël ? Répondez à cet e-mail ou écrivez-nous sur Instagram (@_matatak).",
            texte,
        )
        self.assertNotIn(
            "SMS", texte
        )  # pas de SMS sans numéro (16/12 : carte SIM pas encore reçue)
        for absent in ("Pion Magique", "boutique", "rue de Bras", "Retrait"):
            self.assertNotIn(absent, texte)
        # sans moyen de contact : pas de phrase sur Noël
        texte, _html = self.corps(courriels.confirmation(self.commande(), PRIX))
        self.assertNotIn("Un cadeau pour Noël", texte)
        # avec un numéro, le SMS s'ajoute
        avec_sms = dict(PRIX, contact={"courriel": "contact@matatak.org", "sms": "07 12 34 56 78"})
        texte, _html = self.corps(courriels.confirmation(self.commande(), avec_sms))
        self.assertIn(
            "Un cadeau pour Noël ? Répondez à cet e-mail ou envoyez-nous un SMS au 07 12 34 56 78.",
            texte,
        )
        # point relais : jamais la phrase sur Noël
        texte, _html = self.corps(courriels.confirmation(self.commande("relais"), prix))
        self.assertNotIn("Un cadeau pour Noël", texte)

    def test_carte_du_sapin_dans_l_e_mail_pour_tous(self):
        for mode in ("relais", "retrait"):
            with mock.patch.object(courriels, "URI", "https://matatak.org"):
                texte, html = self.corps(courriels.confirmation(self.commande(mode), PRIX))
            adresse = "https://matatak.org/static/data/MATATAK-carte-sapin.pdf"
            self.assertIn("Imprimez la carte à glisser sous le sapin : " + adresse, texte)
            self.assertIn(
                '<a href="%s">Imprimez la carte à glisser sous le sapin</a>' % adresse, html
            )
        texte, html = self.corps(
            courriels.confirmation(self.commande(), dict(PRIX, carte_sapin=""))
        )
        self.assertNotIn("sapin", texte + html)

    def test_etape_main_propre_avec_le_lieu_et_le_moment(self):
        self.assertNotIn("boutique", courriels.ETAPES)
        msg = courriels.nouvelle(
            self.commande(),
            "main_propre",
            PRIX,
            texte="Rendez-vous samedi, de 14 h à 17 h, à la gare.",
        )
        texte, _html = self.corps(msg)
        self.assertEqual(msg["Subject"], "Remise en main propre de votre MATATAK")
        self.assertIn("Rendez-vous samedi, de 14 h à 17 h, à la gare. Présentez-vous", texte)
        self.assertIn("ABCDEFGH", texte)

    async def test_etape_main_propre_refusee_sans_message(self):
        async def admin(_request):
            return None, {}

        with mock.patch.object(commandes, "_admin", admin):
            for corps in (
                {"ids": ["cs_test_1"], "etape": "main_propre"},
                {"ids": ["cs_test_1"], "etape": "main_propre", "texte": "  "},
                {"ids": ["cs_test_1"], "etape": "boutique"},  # ancienne étape du Pion Magique
            ):
                rep = await self.client.post("/precommande/commandes/nouvelle", json=corps)
                self.assertEqual(rep.status, 400, corps)

    async def test_page_de_precommande(self):
        self.reglages()
        page = await (await self.client.get("/precommande")).text()
        self.assertIn("<b>Remise en main propre à Caen</b>", page)
        self.assertIn("<small>Début janvier, peut-être avant Noël", page)
        self.assertIn('data-retrait="Remise en main propre à Caen"', page)
        self.assertIn("ou remise en main propre à Caen", page)
        self.assertIn("Les jeux sortent de fabrication en décembre.", page)
        for absent in ("Pion Magique", "logo-boutique", "rue de Bras", "Retrait", "SMS"):
            self.assertNotIn(absent, page)

    async def test_faq_changer_d_avis_comme_les_cgv(self):
        """16/12/2026 (Hugo) : la FAQ suit l'article 9 des CGV (prévenir sous 14 jours, renvoyer sous 14 jours,
        frais de retour à la charge du client, remboursement livraison comprise)."""
        self.reglages()
        page = await (await self.client.get("/precommande")).text()
        debut = page.index("Puis-je changer d'avis")
        reponse = page[debut : page.index("</details>", debut)]
        for attendu in (
            "jusqu'à 14 jours après la réception, prévenez-nous",
            "dans les 14 jours",
            "frais de retour à votre charge",
            "livraison comprise",
            '<a href="/cgv">',
        ):
            self.assertIn(attendu, reponse)

    async def test_contact_pour_noel_par_e_mail_et_instagram(self):
        """16/12/2026 (Hugo) : e-mail et Instagram, réponse directe ; le SMS seulement avec un numéro."""
        self.reglages(contact={"courriel": "contact@matatak.org", "instagram": "@_matatak"})
        page = await (await self.client.get("/precommande")).text()
        phrase = (
            'Un cadeau pour Noël&nbsp;? Écrivez-nous à <a href="mailto:contact@matatak.org">'
            'contact@matatak.org</a> ou sur Instagram <a href="https://www.instagram.com/_matatak/" '
            'target="_blank" rel="noopener">@_matatak</a>.'
        )
        self.assertEqual(
            page.count(phrase), 2, page
        )  # sous la remise en main propre et dans la FAQ
        self.assertNotIn("sms:", page)
        self.reglages(
            contact={
                "courriel": "contact@matatak.org",
                "instagram": "_matatak",
                "sms": "07 12 34 56 78",
            }
        )
        page = await (await self.client.get("/precommande")).text()
        self.assertIn(
            '@_matatak</a> ou par SMS au <a href="sms:0712345678">07 12 34 56 78</a>.', page
        )
        self.assertIn(", sur Instagram", page)

    async def test_page_merci(self):
        self.reglages(contact={"courriel": "contact@matatak.org", "instagram": "@_matatak"})
        db = get_app_state(self.app).db
        await db.commande.insert_one({**self.commande(), "_id": "cs_test_r", "statut": "payee"})
        await db.commande.insert_one(
            {**self.commande("relais"), "_id": "cs_test_p", "statut": "payee"}
        )
        remise = await (await self.client.get("/precommande/merci?session_id=cs_test_r")).text()
        relais_ = await (await self.client.get("/precommande/merci?session_id=cs_test_p")).text()
        carte = (
            '<a href="/static/data/MATATAK-carte-sapin.pdf" target="_blank" rel="noopener">'
            "Imprimez la carte à glisser sous le sapin</a>"
        )
        self.assertIn(
            "<b>Remise en main propre à Caen</b>, gratuite. " + PHRASE_REMISE.replace("'", "&#39;"),
            remise,
        )
        self.assertIn('href="mailto:contact@matatak.org"', remise)
        self.assertIn('href="https://www.instagram.com/_matatak/"', remise)
        self.assertIn(carte, remise)
        self.assertIn("Expédition début janvier 2027 en point relais", relais_)
        self.assertNotIn("Un cadeau pour Noël", relais_)
        self.assertIn(carte, relais_)  # la carte pour tous les acheteurs

    async def test_pas_de_carte_sans_lien(self):
        self.reglages(carte_sapin="")
        await get_app_state(self.app).db.commande.insert_one(
            {**self.commande(), "_id": "cs_test_r", "statut": "payee"}
        )
        page = await (await self.client.get("/precommande/merci?session_id=cs_test_r")).text()
        self.assertNotIn("sapin", page)

    async def test_aucune_promesse_avant_noel_ni_18_decembre(self):
        """Les jeux ne sont pas sûrs d'arriver avant Noël (Hugo, 14/12) : envoi annoncé début janvier."""
        # le vrai fichier des prix (dépôt privé), s'il a été copié dans static/data ; sinon celui des tests
        vrai = boutique.FICHIER_PRIX
        prix = json.loads(vrai.read_text(encoding="utf-8")) if vrai.exists() else PRIX
        self.reglages(**prix)
        await get_app_state(self.app).db.commande.insert_one(
            {**self.commande(), "_id": "cs_test_r", "statut": "payee"}
        )
        pages = [
            await (await self.client.get(url)).text()
            for url in (
                "/precommande",
                "/precommande/simple",
                "/precommande/merci?session_id=cs_test_r",
            )
        ]
        courriel = "\n".join(self.corps(courriels.confirmation(self.commande(), prix)))
        for texte in pages + [courriel]:
            for interdit in (
                "18 décembre",
                "18/12",
                "le décembre",
                "livraison avant Noël",
                "livré avant Noël",
                "pour Noël garanti",
                "Pion Magique",
            ):
                self.assertNotIn(interdit, texte)
            # « avant Noël » seulement dans « peut-être avant Noël » et la question du SMS
            reste = texte.replace("peut-être avant Noël", "").replace("Un cadeau pour Noël", "")
            self.assertNotIn("avant Noël", reste)

    async def test_plus_un_mot_de_noel_le_reste_de_l_annee(self):
        """29/12/2026 : la page de commande demandait encore « Un cadeau pour Noël ? » quatre jours après."""
        prix = dict(
            PRIX,
            contact={"courriel": "contact@matatak.org", "instagram": "_matatak"},
            retrait=dict(PRIX["retrait"], phrase="Nous vous écrivons pour convenir d'un lieu."),
        )
        self.reglages(**prix)
        await get_app_state(self.app).db.commande.insert_one(
            {**self.commande(), "_id": "cs_test_r", "statut": "payee"}
        )
        with mock.patch.object(boutique, "temps_de_noel", lambda quand=None: False):
            for url in ("/precommande", "/precommande/merci?session_id=cs_test_r"):
                page = await (await self.client.get(url)).text()
                self.assertIn("Nous vous écrivons pour convenir d", page)
                self.assertNotIn("Noël&nbsp;?", page)
                self.assertNotIn("sapin", page)
            courriel = "\n".join(self.corps(courriels.confirmation(self.commande(), prix)))
        self.assertNotIn("Noël", courriel)
        self.assertNotIn("sapin", courriel)

    async def test_ni_notes_internes_ni_codes_dans_la_page(self):
        """Le script du panier ne reçoit que les prix : ni les notes de precommande.json, ni les codes promo."""
        self.reglages(_note="Karolina en arrêt, 18/12 non confirmé")
        for url in ("/precommande", "/precommande/simple"):
            page = await (await self.client.get(url)).text()
            balise = '<script id="pc-prix" type="application/json">'
            debut = page.index(balise) + len(balise)
            donnees = json.loads(page[debut : page.index("</script>", debut)])
            self.assertEqual(
                sorted(donnees),
                ["express", "extension", "extensions_dispo", "jeu", "livraison", "packs"],
                url,
            )
            if donnees["express"] is not None:  # express : son prix seulement
                self.assertEqual(sorted(donnees["express"]), ["prix"])
            self.assertEqual(donnees["livraison"], {"prix": 4.5, "offerte_des": 40.0})
            for secret in ("Karolina", "ESSAI4", "CREA4", "_note"):
                self.assertNotIn(secret, page, url)

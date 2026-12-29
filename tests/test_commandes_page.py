# -*- coding: utf-8 -*-
"""Page des commandes en tableau (Hugo, 29/12/2026) : nom et prénom séparés, adresse aux dimensions du formulaire
Chronopost, filtres, commandes rangées sans écrire au client, relais choisi par nous. Tous les clients sont inventés.
"""
from datetime import datetime, timezone
import unittest
from unittest import mock

from aiohttp.test_utils import AioHTTPTestCase
from mongomock_motor import AsyncMongoMockClient

import etiquettes
import noms
from pychess_global_app_state_utils import get_app_state
from server import make_app
from views import commandes

RELAIS = {
    "id": "4720R",
    "nom": "Tabac de la Gare",
    "adresse": "1 rue A",
    "code_postal": "14000",
    "ville": "Caen",
}


def deux(nom_complet, email=""):
    s = noms.separer(nom_complet, email)
    return s["prenom"], s["nom"]


class NomsTestCase(unittest.TestCase):
    def test_les_deux_ordres(self):
        for tape in ("Julie Dupont", "Dupont Julie", "DUPONT Julie", "Julie DUPONT", "Dupont, Julie"):
            self.assertEqual([x.capitalize() for x in deux(tape)], ["Julie", "Dupont"], tape)

    def test_noms_et_prenoms_en_plusieurs_mots(self):
        for tape, attendu in (
            ("Le Goff Yann", ("Yann", "Le Goff")),
            ("Marie Claire de la Fontaine", ("Marie Claire", "de la Fontaine")),
            ("Anne-Sophie D'Essai", ("Anne-Sophie", "D'Essai")),
            ("Jean Pierre Factice", ("Jean Pierre", "Factice")),
            ("Mohamed Ben Ali", ("Mohamed", "Ben Ali")),
            ("Julie et Thomas Dupont", ("Julie et Thomas", "Dupont")),
            ("Mme Julie Dupont", ("Julie", "Dupont")),
        ):
            self.assertEqual(deux(tape), attendu)

    def test_deux_prenoms_a_verifier_sauf_si_l_adresse_mail_tranche(self):
        s = noms.separer("Thomas Bernard")
        self.assertEqual((s["prenom"], s["nom"], s["sur"]), ("Thomas", "Bernard", False))
        self.assertEqual(s["choix"][:2], [["Thomas", "Bernard"], ["Bernard", "Thomas"]])
        s = noms.separer("Bernard Thomas", "tbernard@example.org")
        self.assertEqual((s["prenom"], s["nom"], s["sur"]), ("Thomas", "Bernard", True))

    def test_un_seul_mot_ou_rien(self):
        self.assertEqual(deux("Zoé"), ("", "Zoé"))
        self.assertEqual(deux(""), ("", ""))
        self.assertFalse(noms.separer("Zoé")["sur"])

    def test_le_choix_garde_l_emporte(self):
        s = noms.separer("Thomas Bernard", choix=["Bernard", "Thomas"])
        self.assertEqual((s["prenom"], s["nom"], s["sur"]), ("Bernard", "Thomas", True))
        # le client a changé de nom depuis : le vieux choix ne compte plus
        s = noms.separer("Julie Dupont", choix=["Bernard", "Thomas"])
        self.assertEqual((s["prenom"], s["nom"]), ("Julie", "Dupont"))


class EtiquettesTestCase(unittest.TestCase):
    def test_adresse_longue_coupee_entre_deux_mots(self):
        """Chronopost coupe chaque ligne à 38 caractères : rien ne doit disparaître au collage."""
        rue = "118 boulevard du Maréchal Exemple-de-Longue-Rue"
        lignes = etiquettes.lignes_adresse(rue, "Résidence des Trois Fontaines, appartement 27")
        self.assertTrue(all(len(x) <= 38 for x in lignes), lignes)
        self.assertEqual(" ".join(lignes[:2]), rue)
        self.assertEqual(
            etiquettes.lignes_adresse(" 1  rue des Lilas ", None), ["1 rue des Lilas"]
        )
        self.assertEqual(etiquettes.lignes_adresse(None, ""), [])

    def test_telephone_comme_dans_le_formulaire(self):
        for tape in ("+33612345678", "+33 6 12 34 56 78", "0033612345678", "+33 (0)6 12 34 56 78"):
            self.assertEqual(etiquettes.telephone_local(tape), "0612345678", tape)
        self.assertEqual(etiquettes.telephone_local("06 12 34 56 78"), "0612345678")
        self.assertEqual(etiquettes.telephone_local("+32 470 12 34 56"), "+32470123456")
        self.assertEqual(etiquettes.telephone_local(None), "")


class LignesTestCase(unittest.TestCase):
    def test_filtre_de_chaque_commande(self):
        for c, vue in (
            ({"statut": "payee"}, "expedier"),
            ({"statut": "payee", "mode_livraison": "express"}, "expedier"),
            ({"statut": "payee", "etape": "fabrication"}, "expedier"),
            ({"statut": "payee", "etape": "expediee"}, "faites"),
            ({"statut": "payee", "etape": "faite"}, "faites"),
            ({"statut": "payee", "mode_livraison": "retrait"}, "main_propre"),
            ({"statut": "payee", "mode_livraison": "retrait", "etape": "faite"}, "faites"),
            ({"statut": "payee", "test": True}, "autres"),
            ({"statut": "remboursee"}, "autres"),
            ({"statut": "en_attente"}, "autres"),
        ):
            self.assertEqual(commandes._vue(c), vue, c)

    def test_articles_courts(self):
        for panier, texte in (
            ([{"cle": "jeu", "n": 1}], "1 jeu"),
            ([{"cle": "jeu", "n": 2}], "2 jeux"),
            ([{"cle": "quatre", "n": 1}], "1 jeu + les 4 extensions"),
            ([{"cle": "jeu", "n": 1}, {"cle": "ext:ete", "n": 1}], "1 jeu + 1 × Extension Été"),
        ):
            ligne = commandes._ligne({"_id": "x", "panier": panier})
            self.assertEqual(ligne["articles_courts"], texte)


class PageTestCase(AioHTTPTestCase):
    async def get_application(self):
        return make_app(db_client=AsyncMongoMockClient(), simple_cookie_storage=True)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        acces = mock.patch.object(commandes, "_admin", commandes.get_user_context)
        acces.start()
        self.addCleanup(acces.stop)
        self.db = get_app_state(self.app).db.commande
        for i, nom, plus in (
            ("cs_test_a", "Thomas Bernard", {}),
            ("cs_test_b", "Julie Dupont", {"relais": RELAIS}),
            ("cs_test_c", "Sacha Fictif", {"mode_livraison": "retrait", "adresse": None}),
        ):
            await self.db.insert_one(
                {
                    "_id": i,
                    "cree": datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc),
                    "statut": "payee",
                    "nom": nom,
                    "email": "contact@example.org",
                    "telephone": "+33612345678",
                    "panier": [{"cle": "jeu", "n": 1}],
                    "adresse": {
                        "line1": "1 rue des Lilas",
                        "postal_code": "14000",
                        "city": "Caen",
                        "country": "FR",
                    },
                    **plus,
                }
            )

    async def poster(self, quoi, corps):
        return await self.client.post("/precommande/commandes/" + quoi, json=corps)

    async def test_separation_du_nom_gardee(self):
        rep = await self.poster("nom", {"id": "cs_test_a", "prenom": "Bernard", "nom": "Thomas"})
        self.assertEqual(rep.status, 200)
        c = await self.db.find_one({"_id": "cs_test_a"})
        self.assertEqual(c["nom_separe"], ["Bernard", "Thomas"])
        self.assertEqual(c["nom"], "Thomas Bernard")  # ce que le client a écrit ne change jamais
        self.assertEqual(commandes._ligne(c)["nom_famille"], "Thomas")
        # seulement une coupure de son nom, jamais un autre nom ; et une demande mal formée est refusée
        for corps, statut in (
            ({"id": "cs_test_a", "prenom": "Autre", "nom": "Personne"}, 404),
            ({"id": "inconnue", "prenom": "Bernard", "nom": "Thomas"}, 404),
            ({"id": {"$ne": 1}, "prenom": "Bernard", "nom": "Thomas"}, 400),
            ({"id": "cs_test_a"}, 400),
        ):
            self.assertEqual((await self.poster("nom", corps)).status, statut, corps)

    async def test_ranger_sans_ecrire_au_client(self):
        rep = await self.poster("nouvelle", {"ids": ["cs_test_a", "cs_test_c"], "etape": "faite"})
        resultats = (await rep.json())["resultats"]
        self.assertEqual(resultats, {"cs_test_a": "rangee", "cs_test_c": "rangee"})
        self.assertEqual(
            await get_app_state(self.app).db.courriel.count_documents({}), 0
        )  # aucun e-mail
        c = await self.db.find_one({"_id": "cs_test_a"})
        self.assertEqual(commandes._vue(c), "faites")
        await self.poster("nouvelle", {"ids": ["cs_test_a"], "etape": "a_faire"})
        c = await self.db.find_one({"_id": "cs_test_a"})
        self.assertEqual((commandes._vue(c), c["etape"]), ("expedier", ""))

    async def test_relais_choisi_par_nous(self):
        rep = await self.poster("relais", {"id": "cs_test_a", "relais": RELAIS})
        self.assertEqual(rep.status, 200)
        c = await self.db.find_one({"_id": "cs_test_a"})
        self.assertEqual((c["relais"], c["relais_par_nous"]), (RELAIS, True))
        # on peut changer d'avis
        autre = {**RELAIS, "id": "1234A", "nom": "Librairie"}
        self.assertEqual(
            (await self.poster("relais", {"id": "cs_test_a", "relais": autre})).status, 200
        )
        # mais jamais changer le relais choisi par le client, ni en donner un à une remise en main propre
        for i in ("cs_test_b", "cs_test_c", "inconnue"):
            self.assertEqual(
                (await self.poster("relais", {"id": i, "relais": autre})).status, 404, i
            )
        self.assertEqual((await self.db.find_one({"_id": "cs_test_b"}))["relais"], RELAIS)
        faux = {**RELAIS, "id": "<script>"}
        self.assertEqual(
            (await self.poster("relais", {"id": "cs_test_a", "relais": faux})).status, 400
        )

    async def test_page_et_export(self):
        page = await (await self.client.get("/precommande/commandes")).text()
        self.assertIn('data-vue="expedier" aria-pressed="false">À expédier <b>2</b>', page)
        self.assertIn('data-vue="main_propre" aria-pressed="false">En main propre <b>1</b>', page)
        for x in ("Thomas", "Bernard", "Julie", "Dupont", "1 rue des Lilas", "0612345678", "4720R"):
            self.assertIn('class="copie" title="Copier">%s</button>' % x, page)
        self.assertIn("⇄ ?", page)  # « Thomas Bernard » : à vérifier
        csv = await (await self.client.get("/precommande/commandes.csv")).text()
        entete = csv.splitlines()[0]
        self.assertTrue(entete.endswith(";Prénom;Nom de famille;Code postal;Ville"), entete)
        self.assertIn(";Julie;Dupont;14000;Caen", csv)


class SansAccesTestCase(AioHTTPTestCase):
    async def get_application(self):
        return make_app(db_client=AsyncMongoMockClient(), simple_cookie_storage=True)

    async def test_reserve_a_hugo(self):
        for quoi, corps in (
            ("nom", {"id": "x", "prenom": "A", "nom": "B"}),
            ("relais", {"id": "x", "relais": RELAIS}),
            ("nouvelle", {"ids": ["x"], "etape": "faite"}),
        ):
            rep = await self.client.post("/precommande/commandes/" + quoi, json=corps)
            self.assertEqual(rep.status, 404, quoi)

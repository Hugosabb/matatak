"""Choix du point relais Chronopost avant le paiement (Hugo, 24/11) : lecture de la réponse du service, faux
relais sans compte, champs du relais choisi vérifiés."""

import os
import pathlib
import re
import unittest
from unittest import mock

import aiohttp

import relais

REPONSE = """<?xml version="1.0"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"><soap:Body>
<ns1:recherchePointChronopostInterResponse xmlns:ns1="http://cxf.rechercheBt.soap.chronopost.fr/"><return>
<errorCode>0</errorCode>
<listePointRelais><identifiant>8455R</identifiant><nom>LOIN</nom><adresse1>2 rue B</adresse1>
  <codePostal>14000</codePostal><localite>CAEN</localite><distanceEnMetre>900</distanceEnMetre></listePointRelais>
<listePointRelais><identifiant>1234A</identifiant><nom>PRES</nom><adresse1>1 rue A</adresse1><adresse2>Bat 2</adresse2>
  <codePostal>14000</codePostal><localite>CAEN</localite><distanceEnMetre>120</distanceEnMetre>
  <listeHoraireOuverture><jour>1</jour><horairesAsString>09:00-12:00 14:00-19:00</horairesAsString></listeHoraireOuverture>
</listePointRelais>
</return></ns1:recherchePointChronopostInterResponse></soap:Body></soap:Envelope>"""


class RelaisTest(unittest.TestCase):
    def test_reponse_triee_par_distance(self):
        r = relais.lire_reponse(REPONSE)
        self.assertEqual([x["id"] for x in r], ["1234A", "8455R"])
        self.assertEqual(r[0]["adresse"], "1 rue A Bat 2")
        self.assertEqual(r[0]["horaires"], [["lundi", "09:00-12:00 14:00-19:00"]])

    def test_sans_compte(self):
        with mock.patch.dict(os.environ, {"CHRONOPOST_COMPTE": "", "CHRONOPOST_MOT_DE_PASSE": ""}):
            self.assertIsNone(relais.identifiants())
            with mock.patch.object(relais, "PROD", True):
                self.assertFalse(relais.actif())
            with mock.patch.object(relais, "PROD", False):
                self.assertTrue(relais.actif())
        self.assertEqual(len(relais.faux_relais("14000", "Caen")), 5)

    def test_relais_choisi_verifie(self):
        bon = {
            "id": "1234A",
            "nom": "PRES",
            "adresse": "1 rue A",
            "code_postal": "14000",
            "ville": "CAEN",
        }
        self.assertEqual(relais.relais_valide(bon), bon)
        for mauvais in (
            None,
            {},
            {**bon, "id": "x" * 20},
            {**bon, "code_postal": "1400"},
            {**bon, "nom": "n" * 200},
        ):
            self.assertIsNone(relais.relais_valide(mauvais), mauvais)


REFUS = """<?xml version="1.0"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"><soap:Body>
<ns1:recherchePointChronopostInterResponse xmlns:ns1="http://cxf.rechercheBt.soap.chronopost.fr/"><return>
<errorCode>1500</errorCode><errorMessage>invalid account or password</errorMessage>
</return></ns1:recherchePointChronopostInterResponse></soap:Body></soap:Envelope>"""


class FausseSession:
    """À la place d'aiohttp.ClientSession : garde la question posée à Chronopost et rend la réponse donnée."""

    questions: list = []
    status, corps = 200, REPONSE

    def __init__(self, **_options):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_erreur):
        return False

    def get(self, adresse, params):
        self.questions.append((adresse, params))
        return self

    async def text(self):
        return self.corps


class AppelTest(unittest.IsolatedAsyncioTestCase):
    """L'appel à Chronopost, vérifié avec le vrai service et son compte d'essai public le 29/12/2026."""

    def setUp(self):
        FausseSession.questions = []
        for p in (
            mock.patch.object(aiohttp, "ClientSession", FausseSession),
            mock.patch.dict(
                os.environ,
                {
                    "CHRONOPOST_COMPTE": "00000000",
                    "CHRONOPOST_MOT_DE_PASSE": "essai",
                    "CHRONOPOST_PRODUIT": "",
                },
            ),
        ):
            p.start()
            self.addCleanup(p.stop)

    async def test_question_posee(self):
        r = await relais.chercher("14000", "Caen", "1 rue A")
        self.assertEqual(r[0]["id"], "1234A")
        params = FausseSession.questions[0][1]
        self.assertEqual((params["address"], params["productCode"]), ("1 rue A", "86"))

    async def test_sans_adresse_le_champ_n_est_pas_envoye(self):
        """Vide, il fait répondre « erreur 500 » à Chronopost ; absent, le service cherche autour de la ville."""
        await relais.chercher("14000", "Caen")
        self.assertNotIn("address", FausseSession.questions[0][1])

    async def test_code_du_produit_reglable(self):
        with mock.patch.dict(os.environ, {"CHRONOPOST_PRODUIT": "5X"}):
            await relais.chercher("14000", "Caen")
        self.assertEqual(FausseSession.questions[0][1]["productCode"], "5X")

    async def test_mot_de_passe_refuse(self):
        """Avant, un mauvais mot de passe donnait « aucun relais près de chez vous » sans rien dire."""
        with mock.patch.object(FausseSession, "corps", REFUS):
            with self.assertRaisesRegex(RuntimeError, "invalid account or password .code 1500."):
                await relais.chercher("14000", "Caen")


class ReglagesDuServeurTestCase(unittest.TestCase):
    def test_docker_transmet_tous_nos_reglages(self):
        """Un réglage du .env absent de docker-compose.yaml n'arrive jamais au site, sans rien dire (CHRONOPOST_PRODUIT, 29/12/2026)."""
        racine = pathlib.Path(__file__).resolve().parents[1]
        lus = set()
        for f in (racine / "server").rglob("*.py"):
            lus |= set(
                re.findall(
                    r"environ(?:\.get\(|\[)\s*\"((?:CHRONOPOST|COMMANDES|COURRIEL|SMTP|STRIPE)_[A-Z_]+)\"",
                    f.read_text(encoding="utf-8"),
                )
            )
        self.assertIn("CHRONOPOST_PRODUIT", lus)
        transmis = set(
            re.findall(r"^\s+- ([A-Z_]+)$", (racine / "docker-compose.yaml").read_text(), re.M)
        )
        self.assertEqual(lus - transmis, set())

# -*- coding: utf-8 -*-
"""Page de connexion des commandes (Hugo, 22/12/2026) : identifiant et mot de passe du .env du serveur, au lieu du
pseudo dans ADMINS. Empreinte scrypt, connexion de 30 jours, blocage après 10 essais ratés, script du serveur.
"""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from aiohttp.test_utils import AioHTTPTestCase
from mongomock_motor import AsyncMongoMockClient

import mot_de_passe
from views import commandes
from server import make_app

RACINE = Path(__file__).resolve().parent.parent
MOT = "un-mot-de-passe-assez-long"
# empreinte légère pour des tests rapides (le vrai script garde les réglages par défaut)
GARDEE = mot_de_passe.empreinte(MOT, n=2**10)
REGLAGES = {"COMMANDES_IDENTIFIANT": "hugo", "COMMANDES_MOT_DE_PASSE": GARDEE}


class EmpreinteTestCase(unittest.TestCase):
    def test_bon_et_mauvais_mot_de_passe(self):
        gardee = mot_de_passe.empreinte(MOT)
        self.assertTrue(gardee.startswith("scrypt:32768:8:1:"))
        self.assertNotIn(MOT, gardee)
        self.assertNotIn("$", gardee)  # Docker Compose lirait « $ » comme une variable du .env
        self.assertTrue(mot_de_passe.verifier(MOT, gardee))
        self.assertFalse(mot_de_passe.verifier(MOT + "x", gardee))
        # un sel neuf à chaque fois : deux empreintes du même mot de passe diffèrent
        self.assertNotEqual(gardee, mot_de_passe.empreinte(MOT))

    def test_empreinte_mal_formee(self):
        for gardee in (
            "",
            "abc",
            "scrypt:1:2:3",
            "md5:1024:8:1:00:00",
            GARDEE.replace("scrypt:1024", "scrypt:x"),
        ):
            self.assertFalse(mot_de_passe.verifier(MOT, gardee), gardee)
        # coût démesuré (empreinte recopiée de travers) : refusée sans calcul
        self.assertFalse(
            mot_de_passe.verifier(MOT, GARDEE.replace("scrypt:1024", "scrypt:%d" % 2**20))
        )


class ConnexionTestCase(AioHTTPTestCase):
    async def get_application(self):
        return make_app(db_client=AsyncMongoMockClient(), simple_cookie_storage=True)

    def setUp(self):
        super().setUp()
        commandes._echecs.clear()
        self.addCleanup(commandes._echecs.clear)

    async def connecter(self, identifiant="hugo", mot=MOT):
        return await self.client.post(
            "/precommande/commandes/connexion",
            data={"identifiant": identifiant, "mot_de_passe": mot},
            allow_redirects=False,
        )

    async def test_sans_mot_de_passe_dans_le_env_comme_avant(self):
        """Tant que le .env n'a pas de mot de passe : pas de page de connexion, réservé aux ADMINS (404)."""
        with mock.patch.dict(os.environ, {"COMMANDES_MOT_DE_PASSE": ""}):
            for url in ("/precommande/commandes", "/precommande/commandes/connexion"):
                self.assertEqual(
                    (await self.client.get(url, allow_redirects=False)).status, 404, url
                )
            self.assertEqual((await self.connecter()).status, 404)

    async def test_connexion_puis_liste_export_et_deconnexion(self):
        with mock.patch.dict(os.environ, REGLAGES):
            for url in ("/precommande/commandes", "/precommande/commandes.csv"):
                rep = await self.client.get(url, allow_redirects=False)
                self.assertEqual(rep.status, 302, url)
                self.assertEqual(rep.headers["Location"], "/precommande/commandes/connexion")
            rep = await self.client.post(
                "/precommande/commandes/nouvelle", json={"ids": ["x"], "etape": "fabrication"}
            )
            self.assertEqual(rep.status, 404)
            page = await (await self.client.get("/precommande/commandes/connexion")).text()
            self.assertIn('autocomplete="current-password"', page)

            with self.assertLogs("views.commandes", "INFO") as journal:
                rep = await self.connecter()
            self.assertEqual(rep.status, 302)
            self.assertEqual(rep.headers["Location"], "/precommande/commandes")
            self.assertIn("connexion réussie", journal.output[0])
            self.assertNotIn(MOT, "".join(journal.output))

            page = await self.client.get("/precommande/commandes")
            self.assertEqual(page.status, 200)
            self.assertIn("Se déconnecter", await page.text())
            self.assertEqual((await self.client.get("/precommande/commandes.csv")).status, 200)
            # déjà connecté : la page de connexion renvoie à la liste
            rep = await self.client.get("/precommande/commandes/connexion", allow_redirects=False)
            self.assertEqual(rep.headers["Location"], "/precommande/commandes")

            rep = await self.client.post(
                "/precommande/commandes/deconnexion", allow_redirects=False
            )
            self.assertEqual(rep.headers["Location"], "/precommande/commandes/connexion")
            rep = await self.client.get("/precommande/commandes", allow_redirects=False)
            self.assertEqual(rep.status, 302)

    async def test_un_compte_admins_ne_suffit_plus(self):
        """Avec un mot de passe dans le .env, le pseudo dans ADMINS n'ouvre plus la page."""
        with mock.patch.dict(os.environ, REGLAGES), mock.patch.object(commandes, "ADMINS", ["*"]):
            rep = await self.client.get("/precommande/commandes", allow_redirects=False)
        self.assertEqual(rep.status, 302)

    async def test_mauvais_identifiant_ou_mot_de_passe(self):
        with mock.patch.dict(os.environ, REGLAGES):
            for identifiant, mot in (("hugo", MOT + "x"), ("Hugo", MOT), ("", MOT), ("hugo", "")):
                with self.assertLogs("views.commandes", "WARNING") as journal:
                    rep = await self.connecter(identifiant, mot)
                self.assertEqual(rep.status, 401, identifiant)
                self.assertIn("Identifiant ou mot de passe incorrect", await rep.text())
                self.assertIn("essai de connexion raté", journal.output[0])
            rep = await self.client.get("/precommande/commandes", allow_redirects=False)
            self.assertEqual(rep.status, 302)

    async def test_blocage_apres_dix_essais_rates(self):
        with mock.patch.dict(os.environ, REGLAGES):
            for _ in range(commandes.ESSAIS_MAX):
                self.assertEqual((await self.connecter(mot="faux")).status, 401)
            # même le bon mot de passe est refusé pendant le blocage
            rep = await self.connecter()
            self.assertEqual(rep.status, 429)
            self.assertIn("réessayez dans 15 minutes", await rep.text())
            # 15 minutes plus tard : de nouveau possible
            plus_tard = time.time() + commandes.FENETRE + 1
            with mock.patch.object(commandes.time, "time", lambda: plus_tard):
                self.assertEqual((await self.connecter()).status, 302)

    async def test_connexion_de_30_jours_et_changement_de_mot_de_passe(self):
        with mock.patch.dict(os.environ, REGLAGES):
            await self.connecter()
            dans_29_jours = time.time() + 29 * 24 * 3600
            with mock.patch.object(commandes.time, "time", lambda: dans_29_jours):
                self.assertEqual((await self.client.get("/precommande/commandes")).status, 200)
            dans_31_jours = time.time() + 31 * 24 * 3600
            with mock.patch.object(commandes.time, "time", lambda: dans_31_jours):
                rep = await self.client.get("/precommande/commandes", allow_redirects=False)
                self.assertEqual(rep.status, 302)
        # nouveau mot de passe dans le .env : les appareils déjà connectés doivent se reconnecter
        autre = dict(
            REGLAGES,
            COMMANDES_MOT_DE_PASSE=mot_de_passe.empreinte("un-autre-mot-de-passe", n=2**10),
        )
        with mock.patch.dict(os.environ, autre):
            rep = await self.client.get("/precommande/commandes", allow_redirects=False)
            self.assertEqual(rep.status, 302)


class ScriptTestCase(unittest.TestCase):
    """outils/mot-de-passe-commandes.py : remplace les lignes COMMANDES_* du .env sans toucher aux autres."""

    def lancer(self, env_texte, saisie, droits=0o600):
        with tempfile.TemporaryDirectory() as dossier:
            env = Path(dossier) / ".env"
            env.write_text(env_texte, encoding="utf-8")
            env.chmod(droits)
            code = (
                "import getpass, runpy, sys\n"
                "reponses = iter(sys.argv[2:])\n"
                "getpass.getpass = lambda question='': next(reponses)\n"
                "sys.argv = [sys.argv[1], %r]\n"
                "runpy.run_path(sys.argv[0], run_name='__main__')\n" % str(env)
            )
            identifiant, *mots = saisie
            rep = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    code,
                    str(RACINE / "outils/mot-de-passe-commandes.py"),
                    *mots,
                ],
                input=identifiant + "\n",
                capture_output=True,
                text=True,
            )
            return rep, env.read_text(encoding="utf-8"), env.stat().st_mode & 0o777

    def test_ecrit_l_empreinte_et_garde_le_reste(self):
        avant = "STRIPE_SECRET_KEY=sk_x\nCOMMANDES_IDENTIFIANT=ancien\nCOMMANDES_MOT_DE_PASSE=scrypt:vieux\nADMINS=Hugo"
        rep, apres, droits = self.lancer(avant, ["hugo", MOT, MOT])
        self.assertEqual(rep.returncode, 0, rep.stderr)
        self.assertEqual(rep.stdout, "")
        lignes = apres.splitlines()
        self.assertEqual(lignes[:2], ["STRIPE_SECRET_KEY=sk_x", "ADMINS=Hugo"])
        self.assertEqual(lignes[2], "COMMANDES_IDENTIFIANT=hugo")
        gardee = lignes[3].split("=", 1)[1]
        self.assertTrue(mot_de_passe.verifier(MOT, gardee))
        self.assertNotIn(MOT, apres)
        self.assertEqual(len(lignes), 4)
        self.assertEqual(droits, 0o600)

    def test_refus_sans_rien_changer(self):
        avant = "STRIPE_SECRET_KEY=sk_x\n"
        for saisie in (["hugo", "court", "court"], ["hugo", MOT, MOT + "x"], ["h u", MOT, MOT]):
            rep, apres, _droits = self.lancer(avant, saisie)
            self.assertEqual(rep.returncode, 1, saisie)
            self.assertEqual(apres, avant, saisie)


if __name__ == "__main__":
    unittest.main()

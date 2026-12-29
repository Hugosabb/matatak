"""Séparer le prénom et le nom d'un client (page des commandes : le formulaire du transporteur a deux cases).

Le client écrit son nom dans une seule case, dans l'ordre qu'il veut (« Julie Dupont », « Dupont Julie », « DUPONT Julie »).
Toutes les coupures possibles sont notées, de la plus probable à la moins probable, avec :
- la fréquence de chaque mot comme prénom et comme nom de famille en France (prenoms.json, fait par outils/prenoms-insee.py) ;
- les mots tout en majuscules (le nom), les particules (« de la », « Le »), l'adresse e-mail (« jdupont@ »).
C'est une supposition : la page la montre, un bouton ⇄ passe à la coupure suivante et le choix est gardé.
"""

from __future__ import annotations

import json
import re
import unicodedata
from functools import lru_cache
from pathlib import Path

CIVILITES = {"m", "mr", "mme", "mlle", "monsieur", "madame", "mademoiselle", "dr"}
PARTICULES = set(
    "de du des d da do dos di del della la le les l van von der den el al ben bel st saint ste".split()
)
LIAISONS = {"et", "&", "ou", "+"}
INCONNU = -3.5  # un mot absent de la liste des prénoms est presque toujours un nom de famille
PRENOM_DABORD = 0.4  # à égalité, « prénom nom » est l'ordre le plus courant
SUR = 1.0  # dix fois plus probable que la coupure suivante : sinon, la page dit « à vérifier »


def norme(texte: str) -> str:
    """Minuscules sans accents : « Éloïse » → « eloise »."""
    sans = unicodedata.normalize("NFD", texte.lower().replace("’", "'"))
    sans = "".join(c for c in sans if unicodedata.category(c) != "Mn")
    return sans.replace("œ", "oe").replace("æ", "ae").strip(" .,;")


@lru_cache(maxsize=1)
def _prenoms() -> dict[str, float]:
    donnees = json.loads((Path(__file__).parent / "prenoms.json").read_text(encoding="utf-8"))
    return {p: int(v) / 10 for v, liste in donnees.items() for p in liste.split()}


def _mot(mot: str) -> float:
    """Positif : plutôt un prénom ; négatif : plutôt un nom de famille."""
    n = norme(mot)
    if n in LIAISONS:
        return 0.0
    if n in PARTICULES or n.startswith(("d'", "l'", "o'", "mc", "mac")) and n not in _prenoms():
        return -5.0
    if len(n) == 1:
        return 2.0  # une initiale : « J. Dupont »
    if n in _prenoms():
        return _prenoms()[n]
    morceaux = [x for x in re.split(r"[-']", n) if x]
    if len(morceaux) > 1:
        return sum(_prenoms().get(x, INCONNU) for x in morceaux) / len(morceaux)
    return INCONNU


def _courriel(prenom: list[str], nom: list[str], local: str) -> float:
    """Ce que dit l'adresse e-mail : « julie.dupont », « jdupont », « dupont.j », « juliedupont »."""
    p, n = "".join(map(norme, prenom)), "".join(map(norme, nom))
    p, n = re.sub(r"[^a-z]", "", p), re.sub(r"[^a-z]", "", n)
    if len(p) < 2 or len(n) < 2:
        return 0.0
    if local in (p[0] + n, n + p[0]):
        return 2.0
    if local in (p + n[0], p):
        return 1.0
    return 0.3 if local.startswith(p) else 0.0


def coupures(nom_complet: str, email: str = "") -> list[tuple[float, str, str]]:
    """Toutes les façons de lire ce nom : [(note, prénom, nom), …], la plus probable d'abord."""
    texte = " ".join((nom_complet or "").replace("\u00a0", " ").split())
    if "," in texte:  # « Dupont, Julie »
        nom, prenom = (x.strip() for x in texte.split(",", 1))
        if nom and prenom:
            return [(9.0, prenom, nom), (0.0, nom, prenom)]
    mots = texte.split()
    while len(mots) > 1 and norme(mots[0]) in CIVILITES:
        mots = mots[1:]
    if len(mots) < 2:
        return [(0.0, "", " ".join(mots))]
    local = re.sub(r"[^a-z]", "", norme((email or "").split("@")[0]))
    # tout en majuscules, quand le reste ne l'est pas : le nom de famille
    crie = [len(re.sub(r"[^\w]", "", m)) > 1 and m == m.upper() and m != m.lower() for m in mots]
    if all(crie):
        crie = [False] * len(mots)
    notes = [_mot(m) - (4.0 if c else 0.0) for m, c in zip(mots, crie)]
    vues: dict[tuple[str, str], float] = {}
    for k in range(1, len(mots)):
        for prenom_dabord in (True, False):
            i = range(k) if prenom_dabord else range(k, len(mots))
            j = [x for x in range(len(mots)) if x not in i]
            prenom, nom = [mots[x] for x in i], [mots[x] for x in j]
            note = sum(notes[x] for x in i) - sum(notes[x] for x in j)
            note += PRENOM_DABORD if prenom_dabord else 0.0
            # « Le » de « Le Goff » ne va pas sans « Goff », « et » ne finit rien
            if norme(nom[-1]) in PARTICULES or norme(prenom[-1]) in PARTICULES:
                note -= 12.0
            if {norme(x) for x in (prenom[0], prenom[-1], nom[0], nom[-1])} & LIAISONS:
                note -= 12.0
            note += _courriel(prenom, nom, local)
            cle = (" ".join(prenom), " ".join(nom))
            vues[cle] = max(note, vues.get(cle, -99.0))
    return sorted(((n, p, f) for (p, f), n in vues.items()), key=lambda x: -x[0])


def separer(nom_complet: str, email: str = "", choix=None) -> dict:
    """{"prenom", "nom", "sur", "choix": [[prénom, nom], …]}. choix gardé en base par le bouton ⇄ : il l'emporte s'il va
    encore avec le nom du client."""
    trouvees = coupures(nom_complet, email)
    possibles = [[p, n] for _note, p, n in trouvees]
    if choix and list(choix) in possibles:
        i = possibles.index(list(choix))
        possibles = possibles[i:] + possibles[:i]
        sur = True
    else:
        sur = len(trouvees) > 1 and trouvees[0][0] - trouvees[1][0] >= SUR
    return {"prenom": possibles[0][0], "nom": possibles[0][1], "sur": sur, "choix": possibles}

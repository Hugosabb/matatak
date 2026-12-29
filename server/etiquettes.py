"""Ce que le transporteur accepte dans les cases d'une étiquette (page des commandes).

Chronopost coupe une ligne d'adresse à 38 caractères (guides d'import de chronopost.fr) : une rue trop longue est
donc coupée ici entre deux mots, et la fin passe dans la case suivante, au lieu de disparaître au collage.
"""

from __future__ import annotations

import re
import textwrap

LARGEUR = 38


def lignes_adresse(rue: str | None, complement: str | None, largeur: int = LARGEUR) -> list[str]:
    """La rue puis le complément, en lignes de 38 caractères au plus, coupées entre deux mots."""
    lignes = []
    for texte in (rue, complement):
        texte = " ".join((texte or "").split())
        lignes += textwrap.wrap(texte, largeur, break_on_hyphens=False) if texte else []
    return lignes


def telephone_local(numero: str | None) -> str:
    """« +33 6 12 34 56 78 » → « 0612345678 », comme le demande le formulaire ; un numéro étranger reste entier."""
    chiffres = re.sub(r"[^\d+]", "", numero or "")
    trouve = re.match(r"^(?:\+|00)33(?:0)?(\d{9})$", chiffres)
    return "0" + trouve.group(1) if trouve else chiffres

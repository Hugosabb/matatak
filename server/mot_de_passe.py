"""Empreinte d'un mot de passe (scrypt, bibliothèque standard), pour la page des commandes (22/12/2026).

Le mot de passe n'est gardé nulle part : le .env du serveur garde seulement son empreinte, dans ce format, sans
« $ » (Docker Compose le lirait comme une variable) :

    scrypt:<n>:<r>:<p>:<sel en hexadécimal>:<empreinte en hexadécimal>

Créée par `outils/mot-de-passe-commandes.py` (sur le serveur), vérifiée par `views/commandes.py`. Ce module ne
dépend de rien d'autre que de Python : le script le charge hors du serveur.
"""

from __future__ import annotations

import hashlib
import hmac
import os

# scrypt : ≈ 50 ms et 32 Mo par essai, ce qui rend inutile de deviner le mot de passe à partir de l'empreinte
N, R, P = 2**15, 8, 1
MEMOIRE = 128 * 1024 * 1024
LONGUEUR_MINIMALE = 12


def _scrypt(mot: str, sel: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(mot.encode("utf-8"), salt=sel, n=n, r=r, p=p, maxmem=MEMOIRE, dklen=32)


def empreinte(mot: str, sel: bytes | None = None, n: int = N, r: int = R, p: int = P) -> str:
    """L'empreinte à écrire dans le .env (un sel neuf à chaque fois)."""
    sel = os.urandom(16) if sel is None else sel
    return "scrypt:%d:%d:%d:%s:%s" % (n, r, p, sel.hex(), _scrypt(mot, sel, n, r, p).hex())


def verifier(mot: str, gardee: str) -> bool:
    """Vrai si `mot` donne l'empreinte `gardee` ; faux pour une empreinte mal formée."""
    try:
        nom, n, r, p, sel, attendue = gardee.strip().split(":")
        n, r, p = int(n), int(r), int(p)
        # bornes : une empreinte mal recopiée ne doit pas faire calculer scrypt sans fin
        if nom != "scrypt" or not (2**10 <= n <= 2**16 and 1 <= r <= 16 and 1 <= p <= 4):
            return False
        obtenue = _scrypt(mot, bytes.fromhex(sel), n, r, p)
        return hmac.compare_digest(obtenue, bytes.fromhex(attendue))
    except (ValueError, TypeError):
        return False

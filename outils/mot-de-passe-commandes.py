#!/usr/bin/env python3
"""Choisir (ou changer) l'identifiant et le mot de passe de la page des commandes, sur le serveur (22/12/2026).

    python3 outils/mot-de-passe-commandes.py .env

Demande l'identifiant, puis le mot de passe deux fois (il ne s'affiche pas pendant la frappe), et écrit dans le
fichier donné (le .env du serveur) les lignes COMMANDES_IDENTIFIANT et COMMANDES_MOT_DE_PASSE. Cette dernière garde
seulement l'empreinte du mot de passe (server/mot_de_passe.py), jamais le mot de passe. Les autres lignes du fichier
ne changent pas ; d'anciennes lignes COMMANDES_* sont remplacées. Ensuite : sudo docker compose up -d. Changer le mot
de passe déconnecte tous les appareils.
"""

import getpass
import os
import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "server"))
import mot_de_passe  # noqa: E402

CLES = ("COMMANDES_IDENTIFIANT=", "COMMANDES_MOT_DE_PASSE=")
IDENTIFIANT = re.compile(r"^[A-Za-z0-9._@-]{3,64}$")


def demander(question: str) -> str:
    """Comme input(), mais la question part sur la sortie d'erreur (la sortie normale peut être redirigée)."""
    sys.stderr.write(question)
    sys.stderr.flush()
    return sys.stdin.readline().strip()


def ecrire(fichier: Path, identifiant: str, gardee: str) -> None:
    """Remplace les lignes COMMANDES_* du fichier, sans toucher aux autres (fichier temporaire puis échange)."""
    lignes = [x for x in fichier.read_text(encoding="utf-8").splitlines() if not x.startswith(CLES)]
    lignes += ["COMMANDES_IDENTIFIANT=" + identifiant, "COMMANDES_MOT_DE_PASSE=" + gardee]
    droits = fichier.stat().st_mode & 0o777
    fd, temporaire = tempfile.mkstemp(dir=fichier.parent, prefix=".env-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(lignes) + "\n")
        os.chmod(temporaire, droits)
        os.replace(temporaire, fichier)
    except BaseException:
        os.unlink(temporaire)
        raise


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    fichier = Path(sys.argv[1])
    if not fichier.is_file():
        print("Fichier introuvable : %s" % fichier, file=sys.stderr)
        return 1
    identifiant = demander("Identifiant (lettres, chiffres, . _ @ -) : ")
    if not IDENTIFIANT.match(identifiant):
        print("Identifiant refusé : 3 à 64 lettres, chiffres ou . _ @ -", file=sys.stderr)
        return 1
    mot = getpass.getpass("Mot de passe (il ne s'affiche pas) : ")
    if len(mot) < mot_de_passe.LONGUEUR_MINIMALE:
        print(
            "Trop court : au moins %d caractères." % mot_de_passe.LONGUEUR_MINIMALE, file=sys.stderr
        )
        return 1
    if getpass.getpass("Le même, une deuxième fois : ") != mot:
        print("Les deux ne sont pas pareils : rien n'a changé.", file=sys.stderr)
        return 1
    ecrire(fichier, identifiant, mot_de_passe.empreinte(mot))
    print(
        "C'est enregistré dans %s. Pour l'appliquer : sudo docker compose up -d" % fichier,
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

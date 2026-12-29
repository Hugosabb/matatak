"""Fabrique server/prenoms.json : pour chaque prénom courant, est-ce plutôt un prénom ou plutôt un nom de famille ?

Sert à séparer « Dupont Julie » et « Julie Dupont » sur la page des commandes (server/noms.py). À relancer seulement
pour changer d'année : python3 outils/prenoms-insee.py <nat2022_csv.zip> <noms2008nat_txt.zip>

Sources (Insee, licence ouverte) : fichier des prénoms, https://www.insee.fr/fr/statistiques/7633685, et fichier des noms
de famille, https://www.insee.fr/fr/statistiques/3536630. Aucune donnée sur une personne : des comptes de naissances.
"""

import collections
import csv
import io
import json
import math
import sys
import zipfile
from pathlib import Path

RACINE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RACINE / "server"))
from noms import norme  # noqa: E402


def main(zip_prenoms: str, zip_noms: str) -> None:
    prenoms, noms = collections.Counter(), collections.Counter()
    with zipfile.ZipFile(zip_prenoms) as z:
        lignes = csv.reader(io.TextIOWrapper(z.open(z.namelist()[0]), "utf-8"), delimiter=";")
        next(lignes)
        for _sexe, prenom, annee, nombre in lignes:
            if annee != "XXXX" and int(annee) >= 1940 and not prenom.startswith("_"):
                prenoms[norme(prenom)] += int(nombre)
    with zipfile.ZipFile(zip_noms) as z:
        for ligne in z.read(z.namelist()[0]).decode("latin-1").splitlines()[1:]:
            c = ligne.split("\t")
            if len(c) >= 12 and not c[0].startswith("AUTRES"):
                noms[norme(c[0])] += sum(int(x or 0) for x in c[6:12])  # nés de 1941 à 2000
    tous_p, tous_n = sum(prenoms.values()), sum(noms.values())
    # 10 × log10(part des prénoms / part des noms) : +20 = cent fois plus souvent un prénom, −20 = l'inverse
    par_valeur = collections.defaultdict(list)
    for p, n in prenoms.items():
        if n < 300 or len(p) < 2:
            continue
        v = round(10 * math.log10((n / tous_p) / ((noms[p] + 3) / tous_n)))
        if v > -30:  # en dessous : un nom de famille, comme tout mot inconnu
            par_valeur[min(v, 45)].append(p)
    sortie = {str(v): " ".join(sorted(par_valeur[v])) for v in sorted(par_valeur, reverse=True)}
    fichier = RACINE / "server/prenoms.json"
    fichier.write_text(json.dumps(sortie, ensure_ascii=False, indent=0) + "\n", encoding="utf-8")
    print(sum(map(len, par_valeur.values())), "prénoms,", fichier.stat().st_size // 1000, "ko")


if __name__ == "__main__":
    main(*sys.argv[1:3])

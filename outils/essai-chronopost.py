#!/usr/bin/env python3
"""Essayer un numéro de contrat et un mot de passe Chronopost, avant de les mettre sur le serveur (29/12/2026).

    python3 outils/essai-chronopost.py

Demande le numéro de contrat (8 chiffres), puis le mot de passe « Chronotrace » (6 chiffres ; il ne s'affiche pas
pendant la frappe), et pose une question sans conséquence : les points relais autour de Caen. Dit en clair si l'accès
marche, si le mot de passe est faux ou si l'accès n'est pas ouvert. Rien n'est enregistré, aucun colis n'est créé.
Aucune installation : Python seul suffit.
"""

import getpass
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta

ADRESSE = (
    "https://ws.chronopost.fr/recherchebt-ws-cxf/PointRelaisServiceWS/recherchePointChronopostInter"
)


def essayer(contrat: str, mot_de_passe: str) -> tuple[bool, str]:
    question = {
        "accountNumber": contrat,
        "password": mot_de_passe,
        "zipCode": "14000",
        "city": "Caen",
        "countryCode": "FR",
        "type": "P",
        "productCode": "86",
        "service": "T",
        "weight": "1000",
        "shippingDate": (date.today() + timedelta(days=1)).strftime("%d/%m/%Y"),
        "maxPointChronopost": "5",
        "maxDistanceSearch": "15",
        "holidayTolerant": "1",
        "language": "FR",
        "version": "2.0",
    }
    try:
        with urllib.request.urlopen(
            ADRESSE + "?" + urllib.parse.urlencode(question), timeout=20
        ) as r:
            xml = r.read().decode("utf-8", "replace")
    except (urllib.error.URLError, TimeoutError) as e:
        return False, "Chronopost ne répond pas (%s). Réessayez plus tard." % e
    code = re.search(r"<errorCode>(.*?)</errorCode>", xml)
    message = re.search(r"<errorMessage>(.*?)</errorMessage>", xml)
    code, message = code.group(1) if code else "?", message.group(1) if message else ""
    if code == "0":
        noms = re.findall(r"<nom>(.*?)</nom>", xml)
        return True, "Ça marche. Relais trouvés autour de Caen : %s." % ", ".join(noms[:3])
    if "password" in message or "account" in message:
        return False, (
            "Mot de passe ou numéro de contrat refusé (« %s »).\nIl faut le mot de passe « Chronotrace » de ce contrat "
            "(6 chiffres), pas celui du compte chronopost.fr." % message
        )
    return False, (
        "Le compte est reconnu, mais Chronopost refuse (« %s », code %s).\nLeur demander d'ouvrir l'accès aux "
        "« web services » pour ce contrat : recherche de points relais et étiquettes."
        % (message, code)
    )


if __name__ == "__main__":
    contrat = re.sub(r"\D", "", input("Numéro de contrat (8 chiffres) : "))
    bon, texte = essayer(
        contrat, getpass.getpass("Mot de passe Chronotrace (6 chiffres) : ").strip()
    )
    print("\n" + texte)
    sys.exit(0 if bon else 1)

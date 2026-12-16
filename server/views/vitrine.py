import aiohttp_jinja2
from aiohttp import web

from lang import LOCALE


# Paramètres des anciens liens du salon de pychess (/?ai, /?auto_ai=…, /?fen=…) et des liens vers /jouer :
# eux seuls renvoient vers /jouer. Les autres (utm_source d'Instagram, fbclid de Facebook…) restent sur la
# vitrine : le 16/12/2026, le sticker Lien d'Instagram (?utm_source=ig…) menait à /jouer et à l'intro.
PARAMETRES_DU_SALON = frozenset(
    (
        "ai",
        "friend",
        "any",
        "auto_ai",
        "fen",
        "variant",
        "mode",
        "position",
        "classee",
        "defier",
        "aventure",
    )
)


@aiohttp_jinja2.template("vitrine.html")
async def vitrine(request):
    """Page d'accueil publique (le jeu de société).

    Page statique : pas de session ni d'utilisateur invité, donc pas d'attente à la première visite.
    Les anciens liens du salon (/?ai, /?auto_ai=…, /?fen=…) sont renvoyés vers /jouer.
    """
    if PARAMETRES_DU_SALON.intersection(request.query.keys()):
        raise web.HTTPFound("/jouer?" + request.query_string)
    return {"lang": LOCALE.get(), "title": "MATATAK · Le plaisir des échecs, enfin accessible"}

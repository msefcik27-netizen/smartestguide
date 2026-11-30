"""Místa v okolí a skryté tipy s volitelným odkazem na přesný bod v mapě.

Hotel může za název napsat svislou čáru a odkaz: „Karlův most (20 min) | https://maps.app.goo.gl/…".
Alex i host vidí jen název; odkaz jde hostovi zvlášť a otevře se místo hledání podle názvu.

Čisté funkce (bez FastAPI a bez databáze), testy v test_places.py.
"""
import re

_LINK_RE = re.compile(r"""^(.*?)\s*\|\s*(https://[^\s"'<>|]+)\s*$""")


def split(item) -> tuple:
    """Vrátí (název, odkaz). Odkaz jen https bez mezer a uvozovek, jinak prázdný a text zůstane celý v názvu."""
    text = str(item or "").strip()
    m = _LINK_RE.match(text)
    if m and m.group(1).strip():
        return m.group(1).strip(), m.group(2)
    return text, ""


def names(items) -> list:
    return [n for n in (split(i)[0] for i in (items or [])) if n]


def links(*lists) -> dict:
    """{název: odkaz} ze všech seznamů; místa bez odkazu vynechá."""
    out = {}
    for items in lists:
        for i in (items or []):
            name, url = split(i)
            if name and url:
                out[name] = url
    return out

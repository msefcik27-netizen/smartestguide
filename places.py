"""Místa v okolí a skryté tipy s volitelným odkazem na přesný bod v mapě.

Hotel může za název napsat svislou čáru a odkaz: „Karlův most (20 min) | https://maps.app.goo.gl/…".
Alex i host vidí jen název; odkaz jde hostovi zvlášť a otevře se místo hledání podle názvu.

Od 0.5.52 může hotel místo odkazu vyznačit bod přímo na mapě v portálu. Ten se uloží jako
„Karlův most (20 min) | 50.086500,14.411400" (šířka, délka) a host dostane volbu mapy s navigací na bod.

Čisté funkce (bez FastAPI a bez databáze), testy v test_places.py.
"""
import re

_LINK_RE = re.compile(r"""^(.*?)\s*\|\s*(https://[^\s"'<>|]+)\s*$""")
_POINT_RE = re.compile(r"^(.*?)\s*\|\s*(-?\d{1,2}(?:\.\d{1,8})?)\s*,\s*(-?\d{1,3}(?:\.\d{1,8})?)\s*$")


def coord(lat, lng):
    """Souřadnice bodu → (šířka, délka) na 6 desetinných míst, nebo None, když nedávají smysl."""
    try:
        if isinstance(lat, bool) or isinstance(lng, bool) or lat in (None, "") or lng in (None, ""):
            return None
        la, lo = float(str(lat).replace(",", ".")), float(str(lng).replace(",", "."))
    except (TypeError, ValueError):
        return None
    if la != la or lo != lo or not (-90 <= la <= 90 and -180 <= lo <= 180) or (la == 0 and lo == 0):
        return None
    return round(la, 6), round(lo, 6)


def parse(item) -> tuple:
    """Vrátí (název, odkaz, bod). Bod je (šířka, délka) nebo None; odkaz a bod se vylučují."""
    text = str(item or "").strip()
    m = _POINT_RE.match(text)
    if m and m.group(1).strip():
        pt = coord(m.group(2), m.group(3))
        if pt:
            return m.group(1).strip(), "", pt
    m = _LINK_RE.match(text)
    if m and m.group(1).strip():
        return m.group(1).strip(), m.group(2), None
    return text, "", None


def split(item) -> tuple:
    """Vrátí (název, odkaz). Odkaz jen https bez mezer a uvozovek, jinak prázdný a text zůstane celý v názvu.
    Bod vyznačený na mapě se z názvu také oddělí (odkaz je pak prázdný) – viz parse()."""
    return parse(item)[:2]


def points(*lists) -> dict:
    """{název: [šířka, délka]} ze všech seznamů; místa bez bodu vynechá."""
    out = {}
    for items in lists:
        for i in (items or []):
            name, _url, pt = parse(i)
            if name and pt:
                out[name] = [pt[0], pt[1]]
    return out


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

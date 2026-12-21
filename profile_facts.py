"""Fakta z profilu hotelu, která hotel vyplní v portálu a Alex je musí znát.

Proč modul vznikl (21. 12. 2026): hotel měl v portálu vyplněný „Počet pokojů", ale pole se nikdy
nedostalo do podkladů Alex. Na otázku „Kolik pokojů má tento hotel?" proto neuměla odpovědět a
otázka skončila v „Alex se učí" jako nezodpovězená. Audit našel stejnou díru u dalších deseti polí
(lobby bar, spa, room service, prádelna, půjčovna kol, transfer, kongresový sál, bezbariérový
přístup, telefon 2, mazlíčci z hlavního formuláře).

Pravidlo: KAŽDÉ pole formuláře portálu musí být buď v podkladech Alex, nebo výslovně v NOT_FOR_ALEX
s důvodem. Hlídá to test_profile_facts.py — nové pole v portálu bez zařazení test shodí.

Čisté funkce nad slovníky (bez FastAPI a bez databáze).
"""
import re

LIMIT = 600

# (popisek v promptu, klíče v profilu hotelu — víc klíčů = stejný údaj uložený pod různými názvy)
FACTS = [
    ("Počet pokojů (rooms — NOT beds)", ("room_count",)),
    ("Telefon 2 (záložní číslo recepce)", ("phone2",)),
    ("Lobby / hotelový bar", ("bar_info", "bar")),
    ("Spa / masáže", ("spa_info",)),
    ("Room service", ("room_service_hours",)),
    ("Prádelna / čistírna", ("laundry_info",)),
    ("Půjčovna kol", ("bike_rental",)),
    ("Transfer / shuttle", ("transfer_info",)),
    ("Kongresový sál", ("congress_info",)),
    ("Domácí mazlíčci (pet policy)", ("pets_policy", "pet_policy")),
    ("Bezbariérový přístup", ("accessibility",)),
]

# Pole formuláře, která do podkladů Alex záměrně NEPATŘÍ — vždy s důvodem.
NOT_FOR_ALEX = {
    "country": "kód země slouží jen pro jazyk tiskovin, časové pásmo a DPH; adresu hosta řeší pole Adresa",
}

KEYS = tuple(k for _, keys in FACTS for k in keys)


def _clean(v) -> str:
    """Jeden řádek bez řídicích znaků — text jde do promptu, nesmí v něm tvořit vlastní odstavce."""
    if v is None or isinstance(v, bool):
        return ""
    s = re.sub(r"[\x00-\x1f\x7f]+", " ", str(v))
    s = re.sub(r"\s+", " ", s).strip()[:LIMIT]
    return "" if s in ("0", "None", "null") else s


def value(hotel: dict, keys) -> str:
    """Hodnota údaje. Je-li uložený pod víc názvy, platí první vyplněný — pořadí klíčů ve FACTS je
    pořadí přednosti (napřed to, co hotel vidí a spravuje v portálu). Dvě znění vedle sebe by si
    mohla odporovat."""
    for k in keys:
        s = _clean((hotel or {}).get(k))
        if s:
            return s
    return ""


def prompt_block(hotel: dict) -> str:
    """Řádky do „Hotel information" v promptu Alex. Nevyplněné údaje dostanou „N/A", aby Alex
    věděla, že je hotel neuvedl, a nic si nedomýšlela."""
    return "\n".join(f"- {label}: {value(hotel, keys) or 'N/A'}" for label, keys in FACTS)

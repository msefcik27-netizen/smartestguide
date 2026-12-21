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


# Dotazy, které skončily v „Alex se učí" jen proto, že Alex pole z profilu dřív nedostávala.
# Do nasazení opravy (0.5.59, 21. 12. 2026 14:42 UTC) se zapsaly a po opravě v seznamu dál visely,
# i když odpověď v profilu je (Martin 21. 12.). Takové dotazy se v seznamu nezobrazují.
# Novější dotazy zůstávají vždy: ty jsou skutečná mezera, Alex už pole znala.
STALE_BEFORE = "2026-12-21T15:00:00"

_HINTS = {
    "room_count": r"(kolik|po[čc]et|ko[ľl]ko|how many|number of|wie viele|anzahl).{0,25}(pokoj|izb|rooms?\b|zimmer)",
    "bar_info": r"\bbar\b|\bbaru\b|\bbarem\b|lobby",
    "spa_info": r"\bspa\b|mas[áa][žz]|massag",
    "room_service_hours": r"room ?service|zimmerservice|roomservice",
    "laundry_info": r"pr[áa]deln|[čc]ist[íi]rn|vyprat|pran[íi]e|laundry|dry.?clean|w[äa]scher|reinigung",
    "bike_rental": r"\bkol[oaeu]\b|kolech|bicyk|\bbikes?\b|fahrr[äa]d",
    "transfer_info": r"transfer|shuttle|leti[šs]t|letisk|airport|flughafen",
    "congress_info": r"kongres|konferen|conference|meeting.?room|tagung",
    "pets_policy": r"\bps[aeiy]?\b|\bpes\b|psem|pejs|mazl[íi]|zv[íi][řr]|ko[čc]k|\bdogs?\b|\bpets?\b|\bcats?\b|\bhund|haustier",
    "accessibility": r"bezbari[ée]r|voz[íi][čc]|invalid|wheel.?chair|accessib|barrierefrei|rollstuhl",
}


def answered_by_profile(hotel: dict, question: str) -> bool:
    """True, když se dotaz týká údaje, který má hotel v profilu vyplněný."""
    q = str(question or "").lower()
    for _, keys in FACTS:
        pat = _HINTS.get(keys[0])
        if pat and re.search(pat, q) and value(hotel, keys):
            return True
    return False


def stale_unanswered(hotel: dict, row: dict) -> bool:
    """Dotaz z doby před opravou, na který teď odpovídá vyplněný profil."""
    return str(row.get("at", "")) < STALE_BEFORE and answered_by_profile(hotel, row.get("q", ""))


def prompt_block(hotel: dict) -> str:
    """Řádky do „Hotel information" v promptu Alex. Nevyplněné údaje dostanou „N/A", aby Alex
    věděla, že je hotel neuvedl, a nic si nedomýšlela."""
    return "\n".join(f"- {label}: {value(hotel, keys) or 'N/A'}" for label, keys in FACTS)

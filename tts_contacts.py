# -*- coding: utf-8 -*-
"""Telefonní čísla, e-maily a webové adresy pro HLAS.

Nález z 26.–27. 11. 2026: „Alex čte stále špatně telefonní čísla a e-maily.“
  * Telefon se četl dobře jen tehdy, když ho hotel zapsal po trojicích s mezerami
    („224 811 234“). Zápis bez mezer („224811234“, „+420224811234“) šel do hlasu
    jako jedno devítimístné číslo.
  * E-mail neměl žádnou úpravu — hlas dostal „recepce@hotel.cz“ a zavináč i tečku
    si domýšlel.

Tady se obojí přepíše do podoby, jak to člověk diktuje:
  „224811234“            → „dvěstě dvacet čtyři, osmset jedenáct, dvěstě třicet čtyři“
    (stovky schválně DOHROMADY: u „dvě stě“ dělal hlas mezi slovy slyšitelnou mezeru;
     ověřeno poslechem 29. 11. 2026. Je to zápis jen pro hlas, ne pravopis.)
  „na recepce@hotel.cz“  → „na, recepce zavináč hotel tečka cé zet“
    (pauza je PŘED adresou, uvnitř adresy žádná — připomínka z 29. 11. 2026)
Hotel tedy NEMUSÍ číslo zapisovat s mezerami — na zápisu nezáleží.

Mění se jen text posílaný do hlasu. V chatu zůstává adresa i číslo tak, jak je.
Volá se jako PRVNÍ krok úpravy textu pro hlas (před čísly a jednotkami), dokud jsou
v textu ještě číslice.
"""
import re

import tts_units

_SEP = "  \\-"          # mezera, pevná mezera, pomlčka — oddělovače uvnitř čísla

# ── TELEFONY ─────────────────────────────────────────────────────────────────

# Mezinárodní tvar: „+420 224 811 234“, „+420224811234“, „00420 224 811 234“, „+49 30 1234567“.
_TEL_MEZ_RE = re.compile(
    r"(?<![\w+])(\+|00(?=[1-9]))(\d(?:[" + _SEP + r"]?\d){7,14})(?![" + _SEP + r"]?\d)")

# Národní tvar, devět číslic: 3-3-3 (oddělovače nepovinné) nebo 3-2-2-2 (oddělovače nutné).
# Pojistky: ne uvnitř delšího čísla („1 234 567 890“), ne číslo účtu („123456789/0100“),
# ne částka („150 000 000 Kč“).
_TEL_NAR_RE = re.compile(
    r"(?<![\w+])(?<!\d[" + _SEP + r"])"
    r"(\d{3}[" + _SEP + r"]?\d{3}[" + _SEP + r"]?\d{3}|\d{3}[" + _SEP + r"]\d{2}[" + _SEP + r"]\d{2}[" + _SEP + r"]\d{2})"
    r"(?![" + _SEP + r"]?\d)(?!/\d)(?![  ]?(?:Kč|CZK|korun|EUR|€|Ft|zł))")

# Slovenský národní tvar s nulou: „0903 123 456“.
_TEL_SK_RE = re.compile(
    r"(?<![\w+])(?<!\d[" + _SEP + r"])(0\d{3})[" + _SEP + r"]?(\d{3})[" + _SEP + r"]?(\d{3})"
    r"(?![" + _SEP + r"]?\d)(?!/\d)")

# Předvolby zemí s jednou a dvěma číslicemi (ostatní mají tři) — pro číslo psané bez mezer.
_CC1 = {"1", "7"}
_CC2 = {"20", "27", "30", "31", "32", "33", "34", "36", "39", "40", "41", "43", "44", "45",
        "46", "47", "48", "49", "51", "52", "53", "54", "55", "56", "57", "58", "60", "61",
        "62", "63", "64", "65", "66", "81", "82", "84", "86", "90", "91", "92", "93", "94",
        "95", "98"}

_PLUS = {"es": "más", "it": "più", "pt": "mais", "ru": "плюс", "uk": "плюс"}


def _trojice(d: str) -> list:
    """Rozdělí číslice na skupiny po třech; zbytek 4 → 2+2, zbytek 1 se přidá k poslední."""
    out = []
    while len(d) > 4:
        out.append(d[:3])
        d = d[3:]
    if len(d) == 4:
        out += [d[:2], d[2:]]
    elif d:
        out.append(d)
    return out


def _skupiny_mez(cislice_s_oddelovaci: str) -> tuple:
    """(předvolba, [skupiny]) pro mezinárodní číslo."""
    kusy = [k for k in re.split("[" + _SEP + "]+", cislice_s_oddelovaci) if k]
    vse = "".join(kusy)
    # Předvolbu bereme z tabulky, ne z mezer: „+420224…“ i „+420 224…“ dopadnou stejně.
    if vse[:1] in _CC1:
        cc = vse[:1]
    elif vse[:2] in _CC2:
        cc = vse[:2]
    else:
        cc = vse[:3]
    zbytek = vse[len(cc):]
    if len(kusy) > 1 and kusy[0] == cc:
        # Pisatel číslo sám rozdělil — jeho skupiny necháme, jen ty dlouhé rozsekáme.
        sk = []
        for k in kusy[1:]:
            sk += _trojice(k) if len(k) > 4 else [k]
        # Česká a slovenská čísla sjednotíme na trojice („+420 224 81 12 34“).
        if len(zbytek) == 9 and cc in ("420", "421"):
            sk = _trojice(zbytek)
        return cc, sk
    return cc, _trojice(zbytek)


_CS_STOVKY = {"dvě stě": "dvěstě", "tři sta": "třista", "čtyři sta": "čtyřista",
              "pět set": "pětset", "šest set": "šestset", "sedm set": "sedmset",
              "osm set": "osmset", "devět set": "devětset"}
_CS_STOVKY_RE = re.compile("|".join(_CS_STOVKY))


def _spoj_stovky(s: str) -> str:
    """„dvě stě dvacet“ → „dvěstě dvacet“. Jen v telefonních číslech."""
    return _CS_STOVKY_RE.sub(lambda m: _CS_STOVKY[m.group(0)], s)


def _cs_skupina(sk: str) -> str:
    """Skupina číslic česky: „224“ → „dvěstě dvacet čtyři“, „012“ → „nula dvanáct“."""
    bez = sk.lstrip("0")
    nuly = ["nula"] * (len(sk) - len(bez))
    if bez:
        nuly.append(tts_units.cislo_slovy(int(bez), "f"))
    return " ".join(nuly)


def _rekni(cc: str, skupiny: list, lang: str) -> str:
    if lang == "cs":
        casti = [_cs_skupina(s) for s in skupiny]
        if cc:
            casti.insert(0, "plus " + tts_units.cislo_slovy(int(cc), "f"))
        return _spoj_stovky(", ".join(casti))
    # Ostatní jazyky: číslice jednotlivě (hlas je přečte ve svém jazyce), čárky dělají pauzy.
    casti = [" ".join(s) for s in skupiny]
    if cc:
        casti.insert(0, _PLUS.get(lang, "plus") + " " + " ".join(cc))
    return ", ".join(casti)


def phones_for_speech(text: str, lang: str) -> str:
    def _mez(m):
        cc, sk = _skupiny_mez(m.group(2))
        if not sk:
            return m.group(0)
        return _rekni(cc, sk, lang)

    def _nar(m):
        d = re.sub(r"\D", "", m.group(1))
        return _rekni("", _trojice(d), lang)

    def _sk(m):
        return _rekni("", [m.group(1), m.group(2), m.group(3)], lang)

    text = _TEL_MEZ_RE.sub(_mez, text)
    text = _TEL_SK_RE.sub(_sk, text)
    return _TEL_NAR_RE.sub(_nar, text)


# ── E-MAILY A WEBY ───────────────────────────────────────────────────────────

# zavináč, tečka, pomlčka, podtržítko
_ZNAKY = {
    "cs": ("zavináč", "tečka", "pomlčka", "podtržítko"),
    "sk": ("zavináč", "bodka", "pomlčka", "podčiarkovník"),
    "en": ("at", "dot", "dash", "underscore"),
    "de": ("at", "Punkt", "Bindestrich", "Unterstrich"),
    "pl": ("małpa", "kropka", "myślnik", "podkreślnik"),
    "fr": ("arobase", "point", "tiret", "tiret bas"),
    "es": ("arroba", "punto", "guion", "guion bajo"),
    "it": ("chiocciola", "punto", "trattino", "trattino basso"),
}

# Koncovky, které se česky čtou jako slovo nebo ustáleně po písmenech.
_CS_TLD = {"cz": "cé zet", "sk": "es ká", "com": "kom", "eu": "é ú", "de": "dé é",
           "at": "á té", "pl": "pé el", "hu": "há ú", "uk": "ú ká", "it": "í té",
           "fr": "ef er", "es": "é es", "ch": "cé há"}
_CS_PISMENA = {"a": "á", "b": "bé", "c": "cé", "d": "dé", "e": "é", "f": "ef", "g": "gé",
               "h": "há", "i": "í", "j": "jé", "k": "ká", "l": "el", "m": "em", "n": "en",
               "o": "ó", "p": "pé", "q": "kvé", "r": "er", "s": "es", "t": "té", "u": "ú",
               "v": "vé", "w": "dvojité vé", "x": "iks", "y": "ypsilon", "z": "zet"}

_EMAIL_RE = re.compile(
    r"(?:(?<=\w)( ))?(?<![\w.+\-])([A-Za-z0-9][\w.+\-]*)@([A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+)")
_WEB_TLD = "cz|com|sk|eu|net|org|info|de|at|pl|hu|it|fr|es|uk|ch"
_WEB_RE = re.compile(
    r"(?<![\w@.\-/])(www\.)?((?:[A-Za-z0-9\-]+\.)+)(" + _WEB_TLD + r")\b(?![\w@\-])",
    re.IGNORECASE)


def _tld(tld: str, lang: str) -> str:
    t = tld.lower()
    if lang == "cs":
        if t in _CS_TLD:
            return _CS_TLD[t]
        if len(t) == 2 and all(c in _CS_PISMENA for c in t):
            return " ".join(_CS_PISMENA[c] for c in t)
        return t
    # jinde: dvoupísmenná koncovka po písmenech, delší (com, net, org) jako slovo
    return " ".join(t.upper()) if len(t) == 2 else t


def _cast(s: str, lang: str) -> str:
    """Část adresy mezi zavináčem a koncovkou: tečky, pomlčky a podtržítka slovy."""
    _, tecka, pomlcka, podtr = _ZNAKY[lang]
    s = s.replace(".", f" {tecka} ").replace("-", f" {pomlcka} ").replace("_", f" {podtr} ")
    s = s.replace("+", " plus ")
    return re.sub(r"\s{2,}", " ", s).strip()


def _domena(dom: str, lang: str) -> str:
    tecka = _ZNAKY[lang][1]
    telo, _, tld = dom.rpartition(".")
    return f"{_cast(telo, lang)} {tecka} {_tld(tld, lang)}"


def emails_for_speech(text: str, lang: str) -> str:
    if lang not in _ZNAKY:
        return text
    zav = _ZNAKY[lang][0]

    def _rep(m):
        # Čárka (pauza) patří před adresu, ne před zavináč: „napište na, recepce zavináč…“
        pred = ", " if m.group(1) else ""
        return f"{pred}{_cast(m.group(2), lang)} {zav} {_domena(m.group(3), lang)}"
    return _EMAIL_RE.sub(_rep, text)


def web_for_speech(text: str, lang: str) -> str:
    if lang not in _ZNAKY:
        return text
    tecka = _ZNAKY[lang][1]

    def _rep(m):
        www = ""
        if m.group(1):
            www = ("vé vé vé" if lang == "cs" else "www") + f" {tecka} "
        return www + _domena(m.group(2) + m.group(3), lang)
    return _WEB_RE.sub(_rep, text)


def for_speech(text: str, lang: str) -> str:
    """Celý převod. `lang` je dvoupísmenný kód jazyka odpovědi (cs, en, de, …)."""
    lang = (lang or "").strip().lower()[:2] or "en"
    text = emails_for_speech(text, lang)     # e-mail první: obsahuje doménu i číslice
    text = web_for_speech(text, lang)
    return phones_for_speech(text, lang)


# ── LADĚNÍ HLASU NA ZKUŠEBNÍ VERZI ───────────────────────────────────────────
TEST_MODELS = ("eleven_multilingual_v2", "eleven_v3", "eleven_turbo_v2_5", "eleven_flash_v2_5")
TEST_OPENAI_VOICES = ("coral", "nova", "shimmer", "sage", "alloy", "marin", "ballad")


def test_params(raw, staging: bool) -> dict:
    """Očistí pokusné nastavení hlasu. Neznámé nebo nesmyslné hodnoty zahodí."""
    if not (staging and isinstance(raw, dict)):
        return {}
    out = {}
    if raw.get("engine") in ("elevenlabs", "openai"):
        out["engine"] = raw["engine"]
    v = str(raw.get("voice") or "")
    if re.fullmatch(r"[A-Za-z0-9]{20}", v) or v in TEST_OPENAI_VOICES:
        out["voice"] = v
    if raw.get("model") in TEST_MODELS:
        out["model"] = raw["model"]
    vs = {}
    for k, lo, hi in (("stability", 0.0, 1.0), ("similarity_boost", 0.0, 1.0), ("style", 0.0, 1.0), ("speed", 0.7, 1.2)):
        try:
            if raw.get(k) is not None:
                vs[k] = min(hi, max(lo, float(raw[k])))
        except (TypeError, ValueError):
            pass
    if isinstance(raw.get("use_speaker_boost"), bool):
        vs["use_speaker_boost"] = raw["use_speaker_boost"]
    if vs:
        out["voice_settings"] = vs
    if isinstance(raw.get("instructions"), str) and raw["instructions"].strip():
        out["instructions"] = raw["instructions"].strip()[:1500]
    return out

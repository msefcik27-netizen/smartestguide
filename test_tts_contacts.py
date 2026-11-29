# -*- coding: utf-8 -*-
"""Testy čtení telefonů, e-mailů a webů nahlas (nález z 26.–27. 11. 2026)."""
import pytest

import tts_contacts as tc

TEL = "dvěstě dvacet čtyři, osmset jedenáct, dvěstě třicet čtyři"


@pytest.mark.parametrize("vstup", [
    "224 811 234", "224811234", "224-811-234", "224 81 12 34", "224811 234",
    "224 811 234",
])
def test_cesky_telefon_na_zapisu_nezalezi(vstup):
    assert tc.for_speech(f"Volejte recepci na {vstup}.", "cs") == f"Volejte recepci na {TEL}."


@pytest.mark.parametrize("vstup", [
    "+420 224 811 234", "+420224811234", "+420 224811234", "00420 224 811 234",
    "00420224811234", "+420-224-811-234",
])
def test_cesky_telefon_s_predvolbou(vstup):
    assert tc.for_speech(f"Číslo je {vstup}.", "cs") == f"Číslo je plus čtyřista dvacet, {TEL}."


@pytest.mark.parametrize("vstup, cekam", [
    ("605 012 007", "šestset pět, nula dvanáct, nula nula sedm"),
    ("+421 903 123 456", "plus čtyřista dvacet jedna, devětset tři, sto dvacet tři, čtyřista padesát šest"),
    ("0903 123 456", "nula devětset tři, sto dvacet tři, čtyřista padesát šest"),
    ("+49 30 1234567", "plus čtyřicet devět, třicet, sto dvacet tři, čtyřicet pět, šedesát sedm"),
    ("+4930123456", "plus čtyřicet devět, třista jedna, dvěstě třicet čtyři, padesát šest"),
])
def test_cesky_dalsi_tvary(vstup, cekam):
    assert tc.for_speech(vstup, "cs") == cekam


@pytest.mark.parametrize("text", [
    "Kód je 1 234 567 890 celkem.",          # delší číslo
    "Účet 123456789/0100.",                  # číslo účtu
    "Cena 150 000 000 Kč.",                  # částka
    "Přišlo 1 250 lidí v roce 2026.",
    "Pokoj 305 je ve 2. patře, snídaně 7:00–10:30.",
    "Rezervace č. 1234567890.",              # deset číslic
    "Sleva 20 % do 31. 12. 2026.",
])
def test_co_telefon_neni_zustava(text):
    assert tc.for_speech(text, "cs") == text


@pytest.mark.parametrize("lang, vstup, cekam", [
    ("en", "Call +420 224 811 234.", "Call plus 4 2 0, 2 2 4, 8 1 1, 2 3 4."),
    ("en", "Call 224811234.", "Call 2 2 4, 8 1 1, 2 3 4."),
    ("de", "Telefon +49 30 1234567.", "Telefon plus 4 9, 3 0, 1 2 3, 4 5, 6 7."),
    ("es", "Llame al +420224811234.", "Llame al más 4 2 0, 2 2 4, 8 1 1, 2 3 4."),
])
def test_jine_jazyky_cislice_jednotlive(lang, vstup, cekam):
    assert tc.for_speech(vstup, lang) == cekam


@pytest.mark.parametrize("lang, vstup, cekam", [
    ("cs", "Napište na recepce@hotel.cz.", "Napište na, recepce zavináč hotel tečka cé zet."),
    ("cs", "info@hotel-grandium.com", "info zavináč hotel pomlčka grandium tečka kom"),
    ("cs", "jan.novak@pension.eu", "jan tečka novak zavináč pension tečka é ú"),
    ("cs", "front_desk@mail.hotel.sk", "front podtržítko desk zavináč mail tečka hotel tečka es ká"),
    ("cs", "a@b.se", "a zavináč b tečka es é"),
    ("en", "Write to reception@hotel.cz.", "Write to, reception at hotel dot C Z."),
    ("en", "info@hotel.com", "info at hotel dot com"),
    ("de", "info@hotel.de", "info at hotel Punkt D E"),
    ("sk", "recepcia@hotel.sk", "recepcia zavináč hotel bodka S K"),
    ("ja", "info@hotel.jp", "info@hotel.jp"),            # jazyk bez tabulky → beze změny
])
def test_email(lang, vstup, cekam):
    assert tc.for_speech(vstup, lang) == cekam


@pytest.mark.parametrize("lang, vstup, cekam", [
    ("cs", "Více na www.hotel.cz.", "Více na vé vé vé tečka hotel tečka cé zet."),
    ("cs", "Web hotel-grandium.cz je nový.", "Web hotel pomlčka grandium tečka cé zet je nový."),
    ("en", "See www.hotel.com today.", "See www dot hotel dot com today."),
    ("cs", "Snídaně stojí 250 Kč. Oběd ne.", "Snídaně stojí 250 Kč. Oběd ne."),
    ("cs", "Tel. 224811234, e-mail recepce@hotel.cz.",
     f"Tel. {TEL}, e-mail, recepce zavináč hotel tečka cé zet."),
    ("cs", "E-mail: recepce@hotel.cz", "E-mail: recepce zavináč hotel tečka cé zet"),
])
def test_web_a_dohromady(lang, vstup, cekam):
    assert tc.for_speech(vstup, lang) == cekam


def test_ladeni_hlasu_jen_na_zkusebni_verzi():
    raw = {"engine": "elevenlabs", "voice": "A" * 20, "model": "eleven_v3", "stability": 5, "speed": "0.9",
           "style": "x", "use_speaker_boost": True, "neco": 1}
    assert tc.test_params(raw, False) == {}
    assert tc.test_params(raw, True) == {
        "engine": "elevenlabs", "voice": "A" * 20, "model": "eleven_v3",
        "voice_settings": {"stability": 1.0, "speed": 0.9, "use_speaker_boost": True}}
    assert tc.test_params({"voice": "../x", "model": "cokoli", "engine": "jiny"}, True) == {}
    assert tc.test_params("text", True) == {}


def test_stovky_dohromady_jen_v_telefonu():
    # V telefonním čísle dohromady (hlas jinak dělal mezeru „dvě… stě“), jinde beze změny.
    assert tc.for_speech("Volejte 324 567 908.", "cs") == "Volejte třista dvacet čtyři, pětset šedesát sedm, devětset osm."
    assert tc.for_speech("Pokoj stojí 200 Kč.", "cs") == "Pokoj stojí 200 Kč."

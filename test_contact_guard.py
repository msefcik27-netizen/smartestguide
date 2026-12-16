"""Testy ochrany kontaktního formuláře. Spuštění: python test_contact_guard.py"""
from contact_guard import client_ip_from_headers, looks_like_bot, MIN_FILL_MS


def test_ip_real_ip_ma_prednost():
    assert client_ip_from_headers("203.0.113.7", "1.1.1.1, 2.2.2.2") == "203.0.113.7"


def test_ip_podvrzene_xff_nema_vliv():
    a = client_ip_from_headers("203.0.113.7", "10.0.0.1")
    b = client_ip_from_headers("203.0.113.7", "10.0.0.2, 10.0.0.3")
    assert a == b == "203.0.113.7"


def test_ip_bez_real_ip_prvni_polozka_xff():
    assert client_ip_from_headers("", " 198.51.100.4 , 100.64.0.2") == "198.51.100.4"


def test_ip_prazdne_hlavicky():
    assert client_ip_from_headers("", "", "127.0.0.1") == "127.0.0.1"
    assert client_ip_from_headers(" ", " , ", "127.0.0.1") == "127.0.0.1"
    assert client_ip_from_headers(None, None, "") == "unknown"


def test_ip_orez_delky():
    assert len(client_ip_from_headers("x" * 500, "")) == 64
    assert len(client_ip_from_headers("", "y" * 500)) == 64


def test_bot_vyplnena_past():
    assert looks_like_bot("http://spam.example", 60000)


def test_bot_moc_rychle():
    assert looks_like_bot("", 0)
    assert looks_like_bot("", MIN_FILL_MS - 1)


def test_bot_chybi_cas():
    assert looks_like_bot("", None)
    assert looks_like_bot("", "5000")
    assert looks_like_bot("", True)


def test_clovek():
    assert not looks_like_bot("", MIN_FILL_MS)
    assert not looks_like_bot("   ", 45000)
    assert not looks_like_bot(None, 12345.6)


if __name__ == "__main__":
    n = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            n += 1
    print(f"OK – {n} testů")

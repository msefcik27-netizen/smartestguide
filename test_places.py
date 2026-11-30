"""Testy odkazů u míst v okolí. Spuštění: python -m pytest test_places.py"""
import places

L = ["Karlův most (20 min) | https://maps.app.goo.gl/abc", "Petřín", None, "",
     "  Vyšehrad|https://mapy.cz/s/xy  ", "Zlá | javascript:alert(1)", 'X | https://a.b/"onmouseover=1',
     " | https://bez-nazvu.cz", "Http | http://nezabezpecene.cz"]


def test_split():
    assert places.split("Karlův most (20 min) | https://maps.app.goo.gl/abc") == ("Karlův most (20 min)", "https://maps.app.goo.gl/abc")
    assert places.split("Petřín") == ("Petřín", "")
    assert places.split(None) == ("", "")


def test_names_hide_links():
    n = places.names(L)
    assert n[:3] == ["Karlův most (20 min)", "Petřín", "Vyšehrad"]
    assert "https://maps" not in " ".join(n[:3])


def test_links_only_safe_https():
    d = places.links(L, ["Tip | https://t.cz/1"])
    assert d == {"Karlův most (20 min)": "https://maps.app.goo.gl/abc", "Vyšehrad": "https://mapy.cz/s/xy", "Tip": "https://t.cz/1"}
    assert places.links(None, []) == {}

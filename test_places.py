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


def test_point_from_map():
    """Bod vyznačený v portálu na mapě: „Název | šířka,délka"."""
    assert places.parse("Garáž Mercur | 48.974500,14.474300") == ("Garáž Mercur", "", (48.9745, 14.4743))
    assert places.split("Garáž Mercur | 48.974500,14.474300") == ("Garáž Mercur", "")
    assert places.names(["Petřín | 50.0833,14.3950", "Vyšehrad"]) == ["Petřín", "Vyšehrad"]
    assert places.points(["Petřín | 50.0833,14.3950", "Most | https://a.cz/x"], ["Tip | -33.86, 151.21"]) == {
        "Petřín": [50.0833, 14.395], "Tip": [-33.86, 151.21]}
    assert places.links(["Petřín | 50.0833,14.3950"]) == {}


def test_point_rejects_nonsense():
    for bad in ("X | 95.0,14.0", "X | 50.0,190.0", "X | 0,0", " | 50.0,14.0", "X | 50.0", "X | abc,def"):
        assert places.parse(bad)[2] is None, bad
    assert places.coord("50,0875", "14.4213") == (50.0875, 14.4213)
    assert places.coord(None, 14) is None and places.coord("", "") is None and places.coord(True, 1) is None
    assert places.coord(float("nan"), 14) is None and places.coord("x", 14) is None

"""Rozpoznání „dnes" ve zprávě hosta (den na kartě objednávky). Spuštění: python -m pytest test_den_objednavky.py
Hlavní modul se kvůli závislostem neimportuje; výraz se čte ze zdrojáku."""
import ast
import pathlib
import re

SRC = pathlib.Path(__file__).with_name("app.py").read_text(encoding="utf-8")


def _regex(name):
    m = re.search(r"^" + name + r" = re\.compile\((.*?), re\.I\)$", SRC, re.M | re.S)
    assert m, name
    return re.compile(ast.literal_eval("(" + m.group(1) + ")"), re.I)


def test_dnes_ve_vsech_tvarech():
    today = _regex("_DAY_TODAY_RE")
    for msg in ["Chci objednat parkování na dnešní noc.", "parkování na dnes", "Dneska večer prosím", "DNEŠNÍ noc",
                "Parking for tonight please", "today", "heute Abend", "ce soir", "esta noche", "stasera", "dziś"]:
        assert today.search(msg), msg


def test_zitra_a_neutralni_veta_nejsou_dnes():
    today = _regex("_DAY_TODAY_RE")
    for msg in ["Chci parkování na zítra", "Máte garáž?", "tomorrow night", "Kolik stojí parkování za jeden den?"]:
        assert not today.search(msg), msg

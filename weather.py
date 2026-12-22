"""Počasí u hotelu pro Alex.

Proč modul vznikl (21. 12. 2026): ikona počasí v aplikaci hosta si data stahuje v prohlížeči, Alex
je nikdy nedostala. Na otázku „Jaká je venku teplota?" proto odkázala hosta na jinou aplikaci.

Server si počasí stáhne sám (Open-Meteo, bez klíče) a přidá ho do podkladů Alex jako samostatný
blok za kešovaným profilem hotelu. Poskytovateli jde jen poloha hotelu, nikdy nic o hostovi.

- Poloha: bod parkování vyznačený v portálu, jinak adresa hotelu přes OpenStreetMap (jednou, pak
  z paměti procesu).
- Počasí se drží v paměti 15 minut na hotel, takže první dotaz po pauze čeká nejvýš pár sekund
  a ostatní nic.
- Jakákoli chyba => krátká poznámka, že počasí teď není k dispozici. Chat kvůli počasí nespadne.

describe() a place_queries() jsou čisté funkce, testy v test_weather.py.
"""
import os
import time

import httpx

import places as _places

TTL = 15 * 60          # jak dlouho platí stažené počasí
GEO_FAIL_TTL = 60 * 60  # jak dlouho se nezkouší znovu adresa, kterou se nepodařilo najít
TIMEOUT = 3.0
UA = {"User-Agent": "SmartestGuide/1.0 support@smartestguide.com"}

UNAVAILABLE = ("LIVE WEATHER: not available right now. If the guest asks about the weather, say honestly "
               "that you cannot load it at the moment. Do not guess and do not invent a forecast.")

WMO = {
    0: "clear sky", 1: "mostly clear", 2: "partly cloudy", 3: "overcast",
    45: "fog", 48: "freezing fog",
    51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 56: "light freezing drizzle", 57: "freezing drizzle",
    61: "light rain", 63: "rain", 65: "heavy rain", 66: "light freezing rain", 67: "freezing rain",
    71: "light snow", 73: "snow", 75: "heavy snow", 77: "snow grains",
    80: "light showers", 81: "showers", 82: "heavy showers", 85: "light snow showers", 86: "snow showers",
    95: "thunderstorm", 96: "thunderstorm with hail", 99: "severe thunderstorm with hail",
}

_geo_cache: dict = {}      # dotaz → (čas, (lat, lon) nebo None)
_weather_cache: dict = {}  # (lat, lon) → (čas, data)


def enabled() -> bool:
    return os.environ.get("ALEX_WEATHER", "1") != "0"


def _num(v):
    """Číslo z odpovědi poskytovatele, nebo None (bool, text, NaN a nesmysly se zahodí)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or abs(v) > 1000:
        return None
    return v


def _sky(code) -> str:
    c = _num(code)
    return WMO.get(int(c), "") if c is not None else ""


def known_point(hotel: dict):
    """Bod, který hotel sám vyznačil na mapě (parkování). Je u hotelu, na počasí stačí."""
    for p in ((hotel or {}).get("parking_places") or []):
        if isinstance(p, dict):
            pt = _places.coord(p.get("lat"), p.get("lng"))
            if pt:
                return pt
    return None


def place_queries(hotel: dict) -> list:
    """Dotazy pro hledání polohy, od nejpřesnějšího. Bez země: počasí „někde v Česku" je horší než žádné."""
    h = hotel or {}
    name = " ".join(str(h.get("name") or "").split())[:120]
    addr = " ".join(str(h.get("address") or "").split())[:200]
    out = [addr, (name + " " + addr).strip() if name and addr else "", name]
    seen, res = set(), []
    for q in out:
        if len(q) >= 3 and q.lower() not in seen:
            seen.add(q.lower())
            res.append(q)
    return res


def describe(data: dict) -> str:
    """Odpověď Open-Meteo → blok do podkladů Alex. Prázdný text, když v datech není aspoň teplota."""
    cur = (data or {}).get("current") or {}
    temp = _num(cur.get("temperature_2m"))
    if temp is None:
        return ""
    parts = [f"{round(temp)} °C"]
    feels = _num(cur.get("apparent_temperature"))
    if feels is not None and round(feels) != round(temp):
        parts.append(f"feels like {round(feels)} °C")
    if _sky(cur.get("weather_code")):
        parts.append(_sky(cur.get("weather_code")))
    wind = _num(cur.get("wind_speed_10m"))
    if wind is not None:
        parts.append(f"wind {round(wind)} km/h")
    hum = _num(cur.get("relative_humidity_2m"))
    if hum is not None:
        parts.append(f"humidity {round(hum)} %")
    lines = ["LIVE WEATHER AT THE HOTEL (outdoors, measured within the last 15 minutes):",
             "- Now: " + ", ".join(parts)]

    daily = (data or {}).get("daily") or {}
    days = daily.get("time") or []
    def _at(key, i):
        arr = daily.get(key) or []
        return arr[i] if i < len(arr) else None
    for i, day in enumerate(days[:3]):
        if not isinstance(day, str) or len(day) != 10:
            continue
        lo, hi = _num(_at("temperature_2m_min", i)), _num(_at("temperature_2m_max", i))
        if lo is None or hi is None:
            continue
        bits = [f"{round(lo)} to {round(hi)} °C"]
        if _sky(_at("weather_code", i)):
            bits.append(_sky(_at("weather_code", i)))
        rain = _num(_at("precipitation_probability_max", i))
        if rain is not None:
            bits.append(f"chance of rain or snow {round(rain)} %")
        lines.append(f"- {day}: " + ", ".join(bits))

    lines.append(
        "This is background knowledge — do NOT mention the weather unless the guest asks about it or it clearly "
        "matters for the answer (what to wear, umbrella, outdoor plans). When the guest asks, answer directly "
        "from these figures in the guest's language; NEVER send the guest to another app or website for the weather. "
        "The dates are hotel-local days: work out \"today\" and \"tomorrow\" from the current date. "
        "You have no forecast beyond the days listed — say so if asked.")
    return "\n".join(lines)


async def _locate(client, hotel: dict, now: float):
    pt = known_point(hotel)
    if pt:
        return pt
    for q in place_queries(hotel):
        hit = _geo_cache.get(q)
        if hit and (hit[1] or now - hit[0] < GEO_FAIL_TTL):
            if hit[1]:
                return hit[1]
            continue
        found = None
        r = await client.get("https://nominatim.openstreetmap.org/search",
                             params={"q": q, "format": "json", "limit": 1}, headers=UA)
        if r.status_code == 200:
            rows = r.json()
            if isinstance(rows, list) and rows and isinstance(rows[0], dict):
                found = _places.coord(rows[0].get("lat"), rows[0].get("lon"))
        _geo_cache[q] = (now, found)
        if len(_geo_cache) > 2000:
            _geo_cache.clear()
        if found:
            return found
    return None


async def block(hotel: dict) -> str:
    """Blok o počasí do systémového promptu. Nikdy nevyhodí výjimku."""
    if not enabled():
        return ""
    try:
        now = time.time()
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            pt = await _locate(client, hotel, now)
            if not pt:
                return UNAVAILABLE
            hit = _weather_cache.get(pt)
            if hit and now - hit[0] < TTL:
                return describe(hit[1]) or UNAVAILABLE
            r = await client.get("https://api.open-meteo.com/v1/forecast", params={
                "latitude": pt[0], "longitude": pt[1],
                "current": "temperature_2m,apparent_temperature,weather_code,wind_speed_10m,relative_humidity_2m",
                "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
                "forecast_days": 3, "timezone": "auto",
            })
            if r.status_code != 200:
                return UNAVAILABLE
            data = r.json()
            text = describe(data)
            if text:
                _weather_cache[pt] = (now, data)
                if len(_weather_cache) > 2000:
                    _weather_cache.clear()
            return text or UNAVAILABLE
    except Exception:
        return UNAVAILABLE

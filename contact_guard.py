"""Ochrana veřejných formulářů proti robotům a obcházení limitů.

Čisté funkce bez závislostí, aby šly testovat samostatně.
"""

# Kratší doba mezi načtením stránky a odesláním formuláře = robot.
MIN_FILL_MS = 3000


def client_ip_from_headers(real_ip: str, xff: str, fallback: str = "unknown") -> str:
    """Vrátí adresu klienta z hlaviček, které posílá proxy (Railway).

    1. X-Real-IP – nastavuje ji Railway a klient ji nepodvrhne (ověřeno na stagingu).
    2. První položka X-Forwarded-For – jen když X-Real-IP chybí. Tu si klient
       může poslat sám, proto je až druhá. Poslední položka nejde použít,
       je v ní některý z proxy serverů Railway, ne klient.
    3. Adresa spojení (místní běh bez proxy).
    """
    real_ip = (real_ip or "").strip()
    if real_ip:
        return real_ip[:64]
    parts = [p.strip() for p in (xff or "").split(",") if p.strip()]
    if parts:
        return parts[0][:64]
    return fallback or "unknown"


def looks_like_bot(honeypot, elapsed_ms) -> bool:
    """True, když odeslání formuláře vypadá na robota.

    honeypot   – skryté pole, které člověk nevidí a nevyplní
    elapsed_ms – kolik ms uběhlo od načtení stránky do odeslání (měří prohlížeč)
    """
    if (honeypot or "").strip():
        return True
    if isinstance(elapsed_ms, bool) or not isinstance(elapsed_ms, (int, float)):
        return True          # chybí = formulář neodeslala naše stránka
    return elapsed_ms < MIN_FILL_MS

"""Ochrana veřejných formulářů proti robotům a obcházení limitů.

Čisté funkce bez závislostí, aby šly testovat samostatně.
"""

# Kratší doba mezi načtením stránky a odesláním formuláře = robot.
MIN_FILL_MS = 3000


def client_ip_from_headers(xff: str, fallback: str = "unknown") -> str:
    """Vrátí adresu klienta z hlavičky X-Forwarded-For.

    Bere POSLEDNÍ položku. Tu připisuje náš proxy (Railway) a klient ji
    nepodvrhne. První položky si může klient poslat sám, takže podle nich
    by šel obejít každý limit na adresu.
    """
    parts = [p.strip() for p in (xff or "").split(",") if p.strip()]
    if parts:
        return parts[-1][:64]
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

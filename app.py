# SmartestGuide v0.4.4
"""
SmartestGuide – vše v jednom souboru
Spusť: python -m uvicorn app:app --reload
Nebo použij SPUSTIT.bat
"""

from fastapi import FastAPI, HTTPException, Request, Body
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from typing import Optional, List
import os, json, uuid, httpx, asyncio, re, base64, hmac, hashlib, logging, threading
from datetime import datetime, timedelta
import html
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse
from dotenv import load_dotenv
import pms as pms_layer  # PMS napojení (Apaleo…) — viz pms.py, PLAN_PMS_NAPOJENI.md
import analytics_view  # výpočty pro stránku Přehled (/prehled) — čisté funkce, testy v test_analytics_view.py
import alex_learn      # „Alex se učí": odpovědi recepce na dotazy bez odpovědi — testy v test_alex_learn.py
import print_i18n     # texty tiskovin v jazycích hostů
import kb_routes       # znalostní báze hotelu (dokumenty, cloudové disky, asistent pro personál) — testy v test_kb.py
import sg_api          # veřejné API /api/v1 a onboarding vývojářů — testy v test_sg_api.py
import sg_mcp          # napojení pro AI asistenty (MCP, adresa /mcp) — testy v test_sg_mcp.py
import contacts        # další kontakty hotelu (telefon / e-mail / WhatsApp s názvem a poznámkou) — testy v test_contacts.py
import profile_facts   # pole profilu z portálu, která Alex musí znát (počet pokojů, bar, spa…) — testy v test_profile_facts.py
import places          # místa v okolí s volitelným odkazem na mapu („Název | https://…") — testy v test_places.py
import weather         # počasí u hotelu pro Alex (Open-Meteo, 15 min v paměti) — testy v test_weather.py
import parking         # místa k parkování a max. rozměry vozu („vejde se moje auto?") — testy v test_parking.py
import partners        # doporučené (spřátelené) firmy: ručně, z webu nebo z vyfoceného letáku — testy v test_partners.py
import ratings         # hodnocení odpovědí palcem (host v chatu, hotel v portálu) — testy v test_ratings.py
import helpdesk        # helpdesk hotelu: závada / úklid / přání se stavem, řešitelem a historií — testy v test_helpdesk.py
import lang_detect     # rozpoznání jazyka zprávy hosta — testy v test_lang_detect.py
import reply_guard     # pojistky nad odpovědí Alex: ženský rod, cizí písmo — testy v test_reply_guard.py
import tts_units       # měrné jednotky a desetinná čísla pro hlas — testy v test_tts_units.py
import tts_contacts    # telefony, e-maily a weby pro hlas — testy v test_tts_contacts.py

load_dotenv()

# ─────────────────────────────────────────────
# Admin notifikace — jedna spolehlivá schránka pro interní kopie hotelových e-mailů.
# Soukromé osobní adresy (seznam/gmail) se používají VÝHRADNĚ pro zálohy a NIKDY
# nesmí vystupovat směrem k hotelu ani hostům.
# ─────────────────────────────────────────────
ADMIN_NOTIFY_EMAIL = os.getenv("ADMIN_NOTIFY_EMAIL", "admin@smartestguide.com").strip()

def _admin_notify_bcc(exclude: str = "") -> list:
    """BCC seznam pro interní admin kopie (neviditelné hotelu/hostům). Bez soukromých adres."""
    ex = (exclude or "").strip().lower()
    out, seen = [], set()
    for e in (ADMIN_NOTIFY_EMAIL, os.getenv("ADMIN_CC_EMAIL", "").strip()):
        e = (e or "").strip().lower()
        if e and e != ex and e not in seen:
            seen.add(e)
            out.append({"email": e})
    return out

# Reference na běžící background tasky — brání předčasnému GC. Bez toho se fire-and-forget
# task (create_task bez uložené reference) může „ztratit" dřív, než doběhne → e-mail se tiše neodešle.
_bg_tasks = set()
def _spawn(coro):
    t = asyncio.create_task(coro)
    _bg_tasks.add(t)
    def _done(task):
        _bg_tasks.discard(task)
        try:
            exc = task.exception()
        except Exception:
            exc = None
        if exc:
            logging.error("Background task SELHAL: %r", exc, exc_info=exc)
    t.add_done_callback(_done)
    return t

# ─────────────────────────────────────────────
# Auto-načtení konfigurace z environment variables
# ─────────────────────────────────────────────
def init_settings_from_env():
    """Při startu načte klíče z env proměnných do DB pokud tam ještě nejsou."""
    updates = {}
    if os.getenv("ANTHROPIC_API_KEY") and os.getenv("ANTHROPIC_API_KEY").startswith("sk-ant-"):
        updates["anthropic_api_key"] = os.getenv("ANTHROPIC_API_KEY")
    if os.getenv("STRIPE_SECRET_KEY"):
        updates["stripe_secret_key"] = os.getenv("STRIPE_SECRET_KEY")
    if os.getenv("STRIPE_PAYMENT_LINK"):
        updates["stripe_payment_link"] = os.getenv("STRIPE_PAYMENT_LINK")
    if os.getenv("STRIPE_WEBHOOK_SECRET"):
        updates["stripe_webhook_secret"] = os.getenv("STRIPE_WEBHOOK_SECRET")
    # Apaleo Connect app (OAuth) — jedny credentials pro celý SmartestGuide (ne per hotel)
    if os.getenv("APALEO_CLIENT_ID"):
        updates["apaleo_client_id"] = os.getenv("APALEO_CLIENT_ID")
    if os.getenv("APALEO_CLIENT_SECRET"):
        updates["apaleo_client_secret"] = os.getenv("APALEO_CLIENT_SECRET")
    if updates:
        db_save_settings(updates)

# ─────────────────────────────────────────────
# Aplikace
# ─────────────────────────────────────────────
async def _reminder_background_loop():
    """Každých 6 h: reminder e-maily, deaktivace expirací, záloha dat a PMS health check."""
    await asyncio.sleep(60)
    while True:
        try:
            await _check_abandoned_registrations()
            await _check_and_send_reminders()
            await _deactivate_expired_subscriptions()
            await _backup_data()
            await _send_monthly_reports_if_due()
            await _send_unanswered_digests()
            await _apaleo_daily_health_check()
            _cleanup_pending_apaleo_regs()
            _cleanup_abandoned_landing_regs()
        except Exception as e:
            logging.error("Background loop error: %s", e)
        await asyncio.sleep(6 * 60 * 60)

def _cleanup_pending_apaleo_regs():
    """Smaže pending registrace přes Apaleo starší 24 h — VČETNĚ refresh tokenu
    (bezpečnost: token nedokončené registrace nesmí ležet v DB donekonečna)."""
    try:
        db = db_load()
        regs = db.get("pending_apaleo_regs") or {}
        if not regs:
            return
        now = datetime.utcnow()
        stale = []
        for rid, r in regs.items():
            try:
                if (now - datetime.fromisoformat(r.get("created_at", "2000-01-01"))).total_seconds() > 24 * 3600:
                    stale.append(rid)
            except Exception:
                stale.append(rid)
        for rid in stale:
            regs.pop(rid, None)
        if stale:
            db_save(db)
            logging.info("Uklizeno %d starých pending Apaleo registrací", len(stale))
    except Exception as e:
        logging.warning("Úklid pending Apaleo registrací selhal: %s", e)

def _cleanup_abandoned_landing_regs():
    """Auto-archivace opuštěných registrací z landing page starších 48 h.
    Hoteliér vyplnil formulář, ale u Stripe checkoutu odpadl → neaktivní „duch"
    záznam leží v DB donekonečna (ukazuje se i ve skupině hotelů a chodí mu
    připomínka). Po 48 h ho archivujeme (NE mažeme — mazání jen s výslovným
    souhlasem). Chrání se Apaleo i DEMO hotely a cokoliv, co kdy platilo."""
    try:
        db = db_load()
        now = datetime.utcnow()
        changed = False
        for hid, h in db.get("hotels", {}).items():
            try:
                # už aktivní / archivovaný / free → nechat být
                if h.get("subscription_active") or h.get("archived") or h.get("is_free"):
                    continue
                # jen registrace z landing page
                if not (h.get("origin_source") == "landing_page" or h.get("origin") == "automatic"):
                    continue
                # NIKDY nearchivovat Apaleo původ (origin_source "apaleo*" nebo kanál apaleo_store)
                if str(h.get("origin_source") or "").lower().startswith("apaleo") \
                        or (h.get("acquisition_channel") or "") == "apaleo_store":
                    continue
                # NIKDY nearchivovat DEMO hotel
                if h.get("is_demo") or (h.get("name") or "").strip().upper().startswith("DEMO"):
                    continue
                # cokoliv co kdy platilo nebo mělo trial → není to duch
                if h.get("stripe_subscription_id") or h.get("trial_used"):
                    continue
                # defenzivní parsování created_at — při selhání záznam NEARCHIVOVAT
                created_str = h.get("created_at") or ""
                try:
                    created = datetime.fromisoformat(str(created_str).replace("Z", ""))
                except Exception:
                    continue
                if (now - created).total_seconds() <= 48 * 3600:
                    continue
                h["archived"] = True
                h["archived_reason"] = "abandoned_registration_auto"
                h["archived_at"] = now.isoformat()
                changed = True
                logging.info("Auto-archivován opuštěný landing záznam %s (%s)", hid, h.get("name", ""))
            except Exception:
                continue
        if changed:
            db_save(db)
    except Exception as e:
        logging.warning("Úklid opuštěných landing registrací selhal: %s", e)

async def _apaleo_daily_health_check():
    """Denní proaktivní kontrola PMS spojení (1. 8. 2026, na Martinovo přání).
    Bez ní se problém (hotel odpojil aplikaci v Apaleu, prodaná property, mrtvý
    refresh token) zjistí až od prvního dotazu hosta. Tady se 1× denně per hotel:
    (a) ověří, že refresh token žije a jde získat access token,
    (b) zkontroluje, že uložená property pořád existuje v účtu.
    Výsledek jde do STEJNÉHO monitoringu jako běžná čtení (_pms_health_note →
    po 3 selháních e-mail hotelu + červené varování v portálu)."""
    try:
        db = db_load()
        s = db.get("settings", {})
        now = datetime.utcnow()
        for hid, h in list(db.get("hotels", {}).items()):
            if (h.get("pms_type") or "").lower() != "apaleo":
                continue
            if not (h.get("pms_refresh_token") or h.get("pms_client_id") or h.get("pms_token_ref")):
                continue
            # 1× za ~22 h (smyčka běží po 6 h) — neplýtvat voláními
            last = h.get("pms_health_checked_at") or ""
            try:
                if last and (now - datetime.fromisoformat(last)).total_seconds() < 22 * 3600:
                    continue
            except Exception:
                pass
            _ph = _pms_hotel_ctx(h, s, db)
            fail = None
            try:
                props = await pms_layer.apaleo_list_properties(_ph)
                if props is None:
                    fail = "health: token/API nedostupné"
                else:
                    _cur = (h.get("pms_property_id") or "").strip()
                    if _cur and props and _cur not in [p["code"] for p in props]:
                        fail = f"health: property {_cur} už v účtu neexistuje"
                    else:
                        fail = ""   # spojení OK
            except Exception as e:
                fail = ("health: " + str(e))[:120]
            _pms_health_note(hid, fail)
            _persist_rotated_refresh_token(hid, _ph)
            try:
                db2 = db_load()
                if hid in db2["hotels"]:
                    db2["hotels"][hid]["pms_health_checked_at"] = now.isoformat()
                    db_save(db2)
            except Exception:
                pass
            if fail:
                logging.warning("Apaleo health check %s: %s", hid, fail)
    except Exception as e:
        logging.error("Apaleo health check selhal: %s", e)

async def _deactivate_expired_subscriptions():
    """Deaktivuje hotely jejichž subscription_period_end uplynul."""
    db = db_load()
    now = datetime.utcnow()
    changed = False
    for hotel_id, h in db["hotels"].items():
        if not h.get("subscription_active"):
            continue
        period_end_str = h.get("subscription_period_end", "")
        if not period_end_str:
            continue
        try:
            period_end = datetime.fromisoformat(period_end_str)
        except Exception:
            continue
        if now > period_end:
            db["hotels"][hotel_id]["subscription_active"] = False
            db["hotels"][hotel_id]["subscription_deactivated_at"] = now.isoformat()
            changed = True
            logging.info("Auto-deactivated hotel %s (period ended %s)", hotel_id, period_end_str)
    if changed:
        db_save(db)

async def _backup_data():
    """Denní rotovaná záloha data.json (na volume) + týdenní off-site kopie e-mailem (kód + DB)."""
    import shutil, glob
    try:
        src = DB_PATH
        if _PG_ENABLED:
            # V Postgres režimu napiš čerstvý snímek z DB, ať je co zálohovat/poslat e-mailem
            try:
                os.makedirs(os.path.dirname(os.path.abspath(src)) or ".", exist_ok=True)
                with open(src, "w", encoding="utf-8") as f:
                    json.dump(db_load(), f, ensure_ascii=False, indent=2)
            except Exception:
                src = "/tmp/sg-db-snapshot.json"
                with open(src, "w", encoding="utf-8") as f:
                    json.dump(db_load(), f, ensure_ascii=False, indent=2)
        if not os.path.exists(src):
            return
        bdir = os.path.join(os.path.dirname(os.path.abspath(src)), "backups")
        os.makedirs(bdir, exist_ok=True)
        # Denní kopie (jedna za den)
        today = datetime.utcnow().strftime("%Y%m%d")
        daily = os.path.join(bdir, f"data-{today}.json")
        if not os.path.exists(daily):
            shutil.copy2(src, daily)
            logging.info("Denní záloha vytvořena: %s", daily)
        # Rotace — nech posledních 30 dní
        for old in sorted(glob.glob(os.path.join(bdir, "data-*.json")))[:-30]:
            try:
                os.remove(old)
            except Exception:
                pass
        # Týdenní off-site záloha e-mailem (přežije i ztrátu volume).
        # Timestamp poslední zálohy držíme v DB (Postgres) — soubor-marker by se
        # ztratil při každém redeployi (nový kontejner) a záloha by chodila při
        # každém startu. DB stav redeploy přežije, takže interval 7 dní platí reálně.
        now = datetime.utcnow()
        last = (db_get_settings().get("last_offsite_backup") or "").strip()
        try:
            last_dt = datetime.fromisoformat(last) if last else None
        except Exception:
            last_dt = None
        if last_dt is None or (now - last_dt).days >= 7:
            if await _email_backup(src):
                try:
                    db_save_settings({"last_offsite_backup": now.isoformat()})
                except Exception as e:
                    logging.warning("Nepodařilo se uložit last_offsite_backup: %s", e)
    except Exception as e:
        logging.warning("Záloha selhala: %s", e)

def _redact_secrets(db: dict) -> dict:
    """Vrátí kopii DB bez citlivých klíčů — ať neputují e-mailem. Klíče se stejně
    obnovují z Railway env při startu aplikace, takže záloha zůstává plně použitelná."""
    import copy
    d = copy.deepcopy(db) if isinstance(db, dict) else {}
    s = d.get("settings")
    if isinstance(s, dict):
        for k in ("anthropic_api_key", "stripe_secret_key", "stripe_webhook_secret"):
            if s.get(k):
                s[k] = "<REDACTED — uloženo v Railway env>"
    return d

async def _email_backup(src) -> bool:
    """Pošle KOMPLETNÍ zálohu (kód + databáze) jako .zip na zálohovací e-maily (off-site)."""
    brevo_key = os.getenv("BREVO_API_KEY", "")
    # Zálohy chodí na obě adresy natvrdo (+ volitelně další přes BACKUP_EMAIL)
    recips = ["martin.1303@seznam.cz", "msefcik27@gmail.com"]
    extra = os.getenv("BACKUP_EMAIL", "").strip()
    if extra and extra not in recips:
        recips.append(extra)
    if not brevo_key:
        return False
    try:
        import io, zipfile
        stamp = datetime.utcnow().strftime("%Y-%m-%d")
        appdir = os.path.dirname(os.path.abspath(__file__))
        code_files = ["app.py", "index.html", "hotel.html", "guest.html", "landing.html", "logo.png"]
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            # Databáze — živý snímek, bez citlivých klíčů
            z.writestr("database.json", json.dumps(_redact_secrets(db_load()), ensure_ascii=False, indent=2))
            # Kód aplikace (admin, portál, guest, landing, backend)
            for fn in code_files:
                p = os.path.join(appdir, fn)
                if os.path.exists(p):
                    z.write(p, arcname=f"code/{fn}")
        content_b64 = base64.b64encode(buf.getvalue()).decode()
        payload = {
            "sender": {"name": "SMARTEST GUIDE", "email": "admin@smartestguide.com"},
            "to": [{"email": e} for e in recips],
            "subject": f"SMARTEST GUIDE — týdenní záloha {stamp}",
            "htmlContent": (f"<p>Týdenní off-site záloha k {stamp}. V příloze .zip:</p>"
                            f"<ul><li><strong>database.json</strong> — živá data (hotely, faktury, provize, nastavení)</li>"
                            f"<li><strong>code/</strong> — app.py, index.html (admin), hotel.html (portál), guest.html, landing.html</li></ul>"
                            f"<p>Rozbal a ulož mimo Railway.</p>"
                            f"<p style='color:#888;font-size:12px'>Pozn.: citlivé klíče (Anthropic/Stripe) v záloze nejsou — jsou v Railway env a obnoví se automaticky při startu.</p>"),
            "textContent": f"Tydenni zaloha {stamp}: kod + databaze v .zip. Citlive klice nejsou (jsou v Railway env).",
            "attachment": [{"name": f"smartestguide-backup-{stamp}.zip", "content": content_b64}],
        }
        import httpx
        async with httpx.AsyncClient() as client:
            r = await client.post("https://api.brevo.com/v3/smtp/email", json=payload,
                headers={"api-key": brevo_key, "Content-Type": "application/json"}, timeout=60)
            if r.status_code in (200, 201):
                logging.info("Off-site záloha (kód+DB) odeslána -> %s", ", ".join(recips))
                return True
            logging.error("Brevo záloha CHYBA %s: %s", r.status_code, r.text[:200])
            return False
    except Exception as e:
        logging.warning("E-mail zálohy selhal: %s", e)
        return False

# Jazyk připomínky nedokončené registrace podle země hotelu (h["country"]).
# Neznámá / nevyplněná země → en (fallback).
_REG_MAIL_LANG = {
    "CZ": "cs",
    "SK": "sk",
    "DE": "de", "AT": "de", "CH": "de",
    "PL": "pl",
}
# Překlady. HTML struktura i styl tlačítka zůstávají stejné, mění se jen lidské
# texty. {name} se dosazuje; za greeting se volitelně přidá jméno kontaktu.
_REG_MAIL_TXT = {
    "en": {
        "subject": "Your SMARTEST GUIDE registration for {name} is one click away",
        "greeting": "Hello",
        "line1": "you started setting up the AI concierge for <b>{name}</b> — the only step left is "
                 "activating your <b>14-day free trial</b> (no charge today).",
        "button": "Finish registration →",
        "line2": "Your details are saved — this takes under a minute. Alex will start answering "
                 "your guests' questions in 100+ languages the same day.",
        "disclaimer": "The link is valid for 24 hours from your registration. If it has expired, just "
                      "register again at smartestguide.com — it only takes a moment. Didn't request this? "
                      "Simply ignore this e-mail and nothing will be created or charged.",
        "signoff": "Questions? Just reply.<br>— SMARTEST GUIDE · support@smartestguide.com",
        "text": "Finish your SMARTEST GUIDE registration for {name}: {url} "
                "(link valid 24h; no charge today - 14-day free trial)",
    },
    "cs": {
        "subject": "Vaše registrace SMARTEST GUIDE pro {name} je na jedno kliknutí",
        "greeting": "Dobrý den",
        "line1": "začali jste nastavovat AI concierge pro <b>{name}</b> — zbývá už jen aktivovat vaši "
                 "<b>14denní zkušební verzi zdarma</b> (dnes bez poplatku).",
        "button": "Dokončit registraci →",
        "line2": "Vaše údaje jsou uložené — zabere to necelou minutu. Alex začne odpovídat na dotazy "
                 "vašich hostů ve více než 100 jazycích ještě tentýž den.",
        "disclaimer": "Odkaz je platný 24 hodin od vaší registrace. Pokud vypršel, stačí se znovu "
                      "zaregistrovat na smartestguide.com — je to otázka chvilky. Neregistrovali jste se? "
                      "Tento e-mail klidně ignorujte, nic se nevytvoří ani nebude účtováno.",
        "signoff": "Máte dotaz? Stačí odpovědět.<br>— SMARTEST GUIDE · support@smartestguide.com",
        "text": "Dokončete svou registraci SMARTEST GUIDE pro {name}: {url} "
                "(odkaz platí 24 h; dnes bez poplatku – 14denní zkušební verze zdarma)",
    },
    "sk": {
        "subject": "Vaša registrácia SMARTEST GUIDE pre {name} je na jedno kliknutie",
        "greeting": "Dobrý deň",
        "line1": "začali ste nastavovať AI concierge pre <b>{name}</b> — zostáva už len aktivovať vašu "
                 "<b>14-dňovú skúšobnú verziu zadarmo</b> (dnes bez poplatku).",
        "button": "Dokončiť registráciu →",
        "line2": "Vaše údaje sú uložené — zaberie to necelú minútu. Alex začne odpovedať na otázky "
                 "vašich hostí vo viac než 100 jazykoch ešte v ten istý deň.",
        "disclaimer": "Odkaz je platný 24 hodín od vašej registrácie. Ak vypršal, stačí sa znova "
                      "zaregistrovať na smartestguide.com — je to otázka chvíľky. Neregistrovali ste sa? "
                      "Tento e-mail pokojne ignorujte, nič sa nevytvorí ani nebude účtované.",
        "signoff": "Máte otázku? Stačí odpovedať.<br>— SMARTEST GUIDE · support@smartestguide.com",
        "text": "Dokončite svoju registráciu SMARTEST GUIDE pre {name}: {url} "
                "(odkaz platí 24 h; dnes bez poplatku – 14-dňová skúšobná verzia zadarmo)",
    },
    "de": {
        "subject": "Ihre SMARTEST GUIDE-Registrierung für {name} ist nur einen Klick entfernt",
        "greeting": "Hallo",
        "line1": "Sie haben begonnen, den KI-Concierge für <b>{name}</b> einzurichten — es fehlt nur noch "
                 "die Aktivierung Ihrer <b>14-tägigen kostenlosen Testphase</b> (heute keine Kosten).",
        "button": "Registrierung abschließen →",
        "line2": "Ihre Daten sind gespeichert — das dauert weniger als eine Minute. Alex beantwortet die "
                 "Fragen Ihrer Gäste noch am selben Tag in über 100 Sprachen.",
        "disclaimer": "Der Link ist 24 Stunden ab Ihrer Registrierung gültig. Falls er abgelaufen ist, "
                      "registrieren Sie sich einfach erneut auf smartestguide.com — das geht im Handumdrehen. "
                      "Sie haben das nicht angefordert? Ignorieren Sie diese E-Mail einfach, es wird nichts "
                      "angelegt oder berechnet.",
        "signoff": "Fragen? Antworten Sie einfach.<br>— SMARTEST GUIDE · support@smartestguide.com",
        "text": "Schließen Sie Ihre SMARTEST GUIDE-Registrierung für {name} ab: {url} "
                "(Link 24 Std. gültig; heute keine Kosten – 14 Tage kostenlos testen)",
    },
    "pl": {
        "subject": "Twoja rejestracja SMARTEST GUIDE dla {name} jest o jedno kliknięcie",
        "greeting": "Dzień dobry",
        "line1": "zacząłeś konfigurować concierge AI dla <b>{name}</b> — pozostało już tylko aktywowanie "
                 "<b>14-dniowego bezpłatnego okresu próbnego</b> (dziś bez opłat).",
        "button": "Dokończ rejestrację →",
        "line2": "Twoje dane są zapisane — zajmie to mniej niż minutę. Alex zacznie odpowiadać na pytania "
                 "Twoich gości w ponad 100 językach jeszcze tego samego dnia.",
        "disclaimer": "Link jest ważny 24 godziny od rejestracji. Jeśli wygasł, po prostu zarejestruj się "
                      "ponownie na smartestguide.com — to chwila. Nie rejestrowałeś się? Zignoruj tę "
                      "wiadomość, nic nie zostanie utworzone ani naliczone.",
        "signoff": "Masz pytania? Wystarczy odpowiedzieć.<br>— SMARTEST GUIDE · support@smartestguide.com",
        "text": "Dokończ rejestrację SMARTEST GUIDE dla {name}: {url} "
                "(link ważny 24 h; dziś bez opłat – 14 dni za darmo)",
    },
}

async def _check_abandoned_registrations():
    """Nedokončená registrace: hoteliér vyplnil formulář, ale u Stripe checkoutu odpadl.
    Pošle JEDNOU e-mail s původním checkout odkazem (Stripe session platí 24 h).
    Okno 3-20 h od registrace: dost pozdě, aby nerušil běžící platbu; dost brzy, aby odkaz platil.
    Kill-switch: settings.abandoned_reg_emails_enabled=False vypne (default zapnuto).
    BEZPEČNOST: nikdy neposílá aktivním hotelům, jen 1× per hotel (flag), přeskakuje E2E testy."""
    brevo_key = os.getenv("BREVO_API_KEY", "")
    if not brevo_key:
        return
    if db_get_settings().get("abandoned_reg_emails_enabled", True) is False:
        return
    db = db_load()
    now = datetime.utcnow()
    for hid, h in db["hotels"].items():
        try:
            if h.get("subscription_active") or h.get("archived") or h.get("is_free"):
                continue
            if h.get("abandoned_reg_email_sent"):
                continue
            if not h.get("checkout_url"):
                continue
            if (h.get("name") or "").strip().upper().startswith("E2E"):
                continue
            created_str = h.get("checkout_created_at") or h.get("created_at") or ""
            try:
                created = datetime.fromisoformat(str(created_str).replace("Z", ""))
            except Exception:
                continue
            age_h = (now - created).total_seconds() / 3600.0
            if not (3 <= age_h <= 20):
                # po 20 h checkout odkaz brzy expiruje — neposílat mrtvý odkaz
                if age_h > 20 and not h.get("abandoned_reg_email_sent"):
                    h["abandoned_reg_email_sent"] = "expired-window"
                    db_save(db)
                continue
            email = (h.get("registration_email") or h.get("email") or "").strip()
            if not email:
                continue
            name = h.get("name", "your hotel")
            # Lokalizace podle země hotelu; neznámá země → en (fallback).
            _lang = _REG_MAIL_LANG.get((h.get("country") or "").upper().strip(), "en")
            t = _REG_MAIL_TXT.get(_lang, _REG_MAIL_TXT["en"])
            _greet = f"{t['greeting']}{(' ' + h.get('contact_name')) if h.get('contact_name') else ''}"
            payload = {
                "sender": {"name": "SMARTEST GUIDE", "email": "admin@smartestguide.com"},
                "to": [{"email": email}],
                "bcc": _admin_notify_bcc(exclude=email) or None,
                "subject": t["subject"].format(name=name),
                "htmlContent": (
                    f"<p>{_greet},</p>"
                    f"<p>{t['line1'].format(name=name)}</p>"
                    f"<p style='margin:22px 0'><a href='{h['checkout_url']}' "
                    f"style='background:#2c5fae;color:#ffffff;text-decoration:none;padding:12px 26px;"
                    f"border-radius:10px;font-weight:700'>{t['button']}</a></p>"
                    f"<p>{t['line2']}</p>"
                    f"<p style='color:#888;font-size:12px'>{t['disclaimer']}</p>"
                    f"<p>{t['signoff']}</p>"),
                "textContent": t["text"].format(name=name, url=h['checkout_url']),
            }
            if not payload["bcc"]:
                payload.pop("bcc")
            import httpx as _hx
            async with _hx.AsyncClient() as client:
                r = await client.post("https://api.brevo.com/v3/smtp/email", json=payload,
                    headers={"api-key": brevo_key, "Content-Type": "application/json"}, timeout=30)
            if r.status_code in (200, 201):
                h["abandoned_reg_email_sent"] = now.isoformat()
                db_save(db)
                logging.info("Abandoned-registration e-mail odeslán: %s (%s)", hid, email)
            else:
                logging.warning("Abandoned-registration e-mail selhal %s: %s %s", hid, r.status_code, r.text[:120])
        except Exception as e:
            logging.warning("Abandoned-registration check selhal (%s): %s", hid, e)

async def _check_and_send_reminders():
    """Zkontroluje všechny hotely a pošle reminder pokud splňují podmínky."""
    import httpx as _httpx
    brevo_key = os.getenv("BREVO_API_KEY", "")
    base_url = os.getenv("BASE_URL", "https://smartestguide-production.up.railway.app")
    if not brevo_key:
        return

    # POJISTKA: hromadné AUTOMATICKÉ rozesílání připomínek je VYPNUTÉ, dokud ho admin
    # výslovně nezapne (Nastavení → auto_reminders_enabled=true). Bez toho jdou
    # připomínky jen ručně z administrace = pod kontrolou / se souhlasem admina.
    if not db_get_settings().get("auto_reminders_enabled", False):
        logging.info("Auto-reminders vypnuté (auto_reminders_enabled=false) — přeskočeno.")
        return

    db = db_load()
    now = datetime.utcnow()
    sent_count = 0

    for hotel_id, h in db["hotels"].items():
        try:
            # Pouze aktivní hotely
            if not h.get("subscription_active"):
                continue

            # Přeskoč testovací (E2E) hotely — ať CI/testy nespamují reminder e-maily
            if (h.get("name") or "").strip().upper().startswith("E2E"):
                continue

            # ── TRIAL-ENDING: 3 dny před koncem triálu, jednou per hotel ──
            # (transakční e-mail existujícímu zákazníkovi — nejvyšší návratnost dle plánu nurture)
            try:
                if h.get("trial_start") and not h.get("trial_ending_sent") and not h.get("is_free"):
                    _ts = datetime.fromisoformat(str(h["trial_start"]).replace("Z", ""))
                    _days_in = (now - _ts).days
                    if 11 <= _days_in <= 13:
                        _comp = hotel_profile_completeness(h)
                        _score = _comp.get("score", 0)
                        _qtotal = (db.get("analytics", {}).get(hotel_id, {}) or {}).get("total", 0)
                        _hname = h.get("name", "Hotel")
                        _hmail = h.get("registration_email") or h.get("email", "")
                        _tok = h.get("hotel_token", "")
                        _portal = f"{base_url}/portal?token={_tok}" if _tok else f"{base_url}/portal"
                        _left = max(14 - _days_in, 1)
                        if _hmail:
                            _payload = {
                                "sender": {"name": "SMARTEST GUIDE", "email": "admin@smartestguide.com"},
                                "to": [{"email": _hmail}],
                                "bcc": _admin_notify_bcc(exclude=_hmail) or None,
                                "subject": f"⏳ {_hname}: your free trial ends in {_left} day" + ("s" if _left > 1 else ""),
                                "htmlContent": (
                                    f"<p>Hello,</p>"
                                    f"<p>your 14-day SMARTEST GUIDE trial for <b>{_hname}</b> ends in <b>{_left} day" + ("s" if _left > 1 else "") + "</b>.</p>"
                                    f"<p>So far: your hotel profile is <b>{_score}&#37; complete</b>"
                                    + (f" and Alex has already answered <b>{_qtotal}</b> guest questions" if _qtotal else "")
                                    + ".</p>"
                                    f"<p><b>What happens next:</b> after the trial your subscription starts automatically "
                                    f"and Alex keeps working for your guests without interruption — no action needed. "
                                    f"If you don't wish to continue, cancel anytime in your "
                                    f"<a href='{_portal}'>hotel portal</a> before the trial ends and nothing will be charged.</p>"
                                    + (f"<p>Tip: profiles above 80&#37; completeness give guests noticeably better answers — "
                                       f"finishing yours takes a few minutes in the <a href='{_portal}'>portal</a>.</p>" if _score < 80 else "")
                                    + "<p>Questions? Just reply to this e-mail.<br>— SMARTEST GUIDE · support@smartestguide.com</p>"),
                                "textContent": f"Your SMARTEST GUIDE trial for {_hname} ends in {_left} days. Profile {_score} percent complete. Manage: {_portal}",
                            }
                            if not _payload["bcc"]:
                                _payload.pop("bcc")
                            async with _httpx.AsyncClient() as _client:
                                _r = await _client.post("https://api.brevo.com/v3/smtp/email", json=_payload,
                                    headers={"api-key": brevo_key, "Content-Type": "application/json"}, timeout=30)
                            if _r.status_code in (200, 201):
                                h["trial_ending_sent"] = now.isoformat()
                                db_save(db)
                                logging.info("Trial-ending e-mail odeslán: %s", hotel_id)
            except Exception as _e:
                logging.warning("Trial-ending e-mail selhal (%s): %s", hotel_id, _e)

            # Completeness skóre
            completeness = hotel_profile_completeness(h)
            score = completeness.get("score", 100)
            if score >= 80:
                continue  # Profil je kompletní, neposílej

            # Datum registrace / subscription_start
            reg_str = h.get("subscription_start") or h.get("created_at", "")
            if not reg_str:
                continue
            try:
                reg_date = datetime.fromisoformat(reg_str.replace("Z", ""))
            except Exception:
                continue

            days_since = (now - reg_date).days
            last_reminder_str = h.get("last_reminder_sent", "")
            last_reminder = datetime.fromisoformat(last_reminder_str.replace("Z", "")) if last_reminder_str else None
            reminder_count = h.get("reminder_count", 0)

            # Pravidla:
            # 1. Po 14 dnech — první reminder (pokud ještě nebyl poslán)
            # 2. Po 30 dnech — opakuj každých 30 dní dokud score < 80%
            should_send = False
            if days_since >= 14 and reminder_count == 0:
                should_send = True
            elif days_since >= 30:
                if last_reminder is None:
                    should_send = True
                elif (now - last_reminder).days >= 30:
                    should_send = True

            if not should_send:
                continue

            # Pošli reminder
            hotel_name = h.get("name", "Hotel")
            hotel_email = h.get("registration_email") or h.get("email", "")
            if not hotel_email:
                continue

            portal_url = f"{base_url}/portal?token={h.get('hotel_token','')}"
            missing_labels = {
                "address": "Adresa hotelu", "phone": "Telefon recepce",
                "email": "Email", "checkin_time": "Check-in čas",
                "checkout_time": "Check-out čas", "breakfast_hours": "Hodiny snídaně",
                "bed_count": "Počet lůžek", "star_rating": "Hvězdičky",
                "description": "Popis hotelu", "wifi_name": "WiFi síť",
                "wifi_password": "WiFi heslo", "pet_policy": "Pravidla pro mazlíčky",
            }
            missing_list = [missing_labels.get(f, f) for f in completeness.get("missing", [])]
            missing_html = "".join(f"<li>{m}</li>" for m in missing_list) if missing_list else ""

            subject = f"Připomínka: doplňte profil hotelu {hotel_name} ({score}%)"
            html_body = f"""
            <div style="font-family:Inter,sans-serif;max-width:600px;margin:0 auto;background:#1a1a1a;color:#ffffff;padding:32px;border-radius:12px">
              <div style="font-weight:800;font-size:24px;color:#ffffff;margin-bottom:4px">SMARTEST GUIDE<span style="width:7px;height:7px;border-radius:50%;background:#f08a2c;display:inline-block;margin-left:3px"></span></div>
              <div style="font-size:12px;color:#2fd0d8;letter-spacing:.15em;text-transform:uppercase;margin-bottom:24px">AI Concierge for Hotels</div>
              <h2 style="color:#2fd0d8;font-size:20px;margin-bottom:12px">Profil hotelu {hotel_name} je vyplněn z {score}%</h2>
              <p style="color:#9ba0c0;line-height:1.7">Dobrý den,<br><br>váš hotel <strong style="color:#ffffff">{hotel_name}</strong> má aktivní předplatné SmartestGuide, ale profil není kompletní. Čím více informací Alex zná, tím lépe pomáhá hostům.</p>
              {"<p style='color:#9ba0c0'>Chybějící informace:</p><ul style='color:#ffffff;line-height:2'>" + missing_html + "</ul>" if missing_list else ""}
              <a href="{portal_url}" style="display:inline-block;margin-top:20px;background:#2c5fae;color:#fff;text-decoration:none;padding:12px 28px;border-radius:8px;font-weight:700;font-size:15px">Přejít do portálu →</a>
              <p style="margin-top:32px;font-size:12px;color:#6b6f8e">SMARTEST GUIDE · support@smartestguide.com</p>
            </div>"""

            bcc_list = _admin_notify_bcc()

            payload = {
                "sender": {"name": "SMARTEST GUIDE", "email": "admin@smartestguide.com"},
                "to": [{"email": hotel_email, "name": hotel_name}],
                "bcc": bcc_list,
                "subject": subject,
                "htmlContent": html_body,
            }

            resp = _httpx.post(
                "https://api.brevo.com/v3/smtp/email",
                headers={"api-key": brevo_key, "Content-Type": "application/json"},
                json=payload, timeout=15
            )
            if resp.status_code in (200, 201):
                db["hotels"][hotel_id]["last_reminder_sent"] = now.isoformat()
                db["hotels"][hotel_id]["reminder_count"] = reminder_count + 1
                db_save(db)
                sent_count += 1
                logging.info("Auto-reminder sent to %s (%s%%, day %s)", hotel_email, score, days_since)
            else:
                logging.warning("Auto-reminder Brevo error: %s %s", resp.status_code, resp.text[:200])

        except Exception as e:
            logging.error("Auto-reminder error for hotel %s: %s", hotel_id, e)

    if sent_count:
        logging.info("Auto-reminder loop: sent %s reminders", sent_count)

from contextlib import asynccontextmanager

@asynccontextmanager
async def lifespan(app):
    # Firemní údaje dodavatele jsou na tvrdo v db_get_settings (přebijí data.json).
    task = asyncio.create_task(_reminder_background_loop())
    # Znalostní báze: pravidelné načítání změn z připojených cloudových disků.
    kb_task = asyncio.create_task(kb_routes.cloud.background_loop(kb_routes.KB, kb_routes.STORE, kb_routes._secret))
    yield
    for t in (task, kb_task):
        t.cancel()
        try:
            await t
        except (asyncio.CancelledError, Exception):
            pass

# Vestavěná dokumentace (/docs, /redoc, /openapi.json) je vypnutá — vypisovala i vnitřní
# adresy správy. Veřejné API má vlastní popis na /api/v1/openapi.json (sg_api.py).
app = FastAPI(title="SmartestGuide", version="0.2.0", lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=os.path.join(os.path.dirname(os.path.abspath(__file__)), "static"), check_dir=False), name="static")  # self-host fotek, fontů a log (GDPR — nic z Google/Pexels CDN)

# Verze aplikace — zvyš při každém deployi
APP_VERSION = "0.5.62"
import time as _time
APP_START_TIME = _time.strftime("%Y-%m-%d %H:%M UTC", _time.gmtime())

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Cache-busting: HTML stránky (landing, admin, portál, guest) se nesmí kešovat,
# jinak prohlížeč po deployi servíruje starý JS (nutil by k Ctrl+Shift+R).
# JS bug z 0.5.4 se kvůli cache jevil „nasazený, ale pořád rozbitý".
@app.middleware("http")
async def _no_cache_html(request, call_next):
    response = await call_next(request)
    ctype = response.headers.get("content-type", "")
    if ctype.startswith("text/html"):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    # Bezpečnostní hlavičky (25. 11. 2026). Bez X-Frame-Options a CSP — průvodce si hotely
    # vkládají do vlastních stránek a přísná pravidla by to rozbila.
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response

# ── Zabezpečení administrace ─────────────────────────────────
# Admin UI (shell) je veřejný, ale admin DATA/API jsou za heslem (cookie).
# Veřejné zůstává: guest, portál (token), registrace, webhook, QR/letáky, faktura PDF (token).
_ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "").strip()
_ADMIN_SALT = "sg-admin-v1"
_ADMIN_TOKEN = hashlib.sha256((_ADMIN_PASSWORD + _ADMIN_SALT).encode()).hexdigest() if _ADMIN_PASSWORD else ""
if not _ADMIN_PASSWORD:
    logging.warning("⚠️  ADMIN_PASSWORD není nastaveno — ADMINISTRACE NENÍ ZABEZPEČENA! Nastav env ADMIN_PASSWORD.")

# ── Rate limiting (in-memory) proti abuse a nákladům na Anthropic API ──
_RL_WINDOW = 60          # okno v sekundách
_RL_MAX_PER_MIN = 15     # max zpráv/min na IP (host)
_RL_CHAT_IP_PER_MIN = 60 # strop chatu na jednu IP adresu (hotelová WiFi = víc hostů na jedné adrese)
_CHAT_MAX_MSG = 2000     # nejdelší zpráva hosta (znaky)
_CHAT_MAX_HIST = 2000    # nejdelší jedna zpráva v historii (znaky)
_rl_hits = {}

def _client_ip(request) -> str:
    # X-Real-IP nastavuje Railway; první položku X-Forwarded-For si může poslat klient sám.
    import contact_guard
    return contact_guard.client_ip_from_headers(
        request.headers.get("x-real-ip", ""),
        request.headers.get("x-forwarded-for", ""),
        request.client.host if request.client else "unknown")

def _rate_limit_ok(key: str, max_hits: int = _RL_MAX_PER_MIN, window: int = _RL_WINDOW) -> bool:
    now = _time.time()
    lst = _rl_hits.get(key)
    if lst is None:
        if len(_rl_hits) > 20000:   # hrubá pojistka proti růstu paměti
            _rl_hits.clear()
        lst = []
        _rl_hits[key] = lst
    cutoff = now - window
    while lst and lst[0] < cutoff:
        lst.pop(0)
    if len(lst) >= max_hits:
        return False
    lst.append(now)
    return True

def _is_public_api(path: str) -> bool:
    if path in ("/api/version", "/api/pricing", "/api/pricing-config", "/api/contact"):
        return True
    for p in ("/api/guest/", "/api/hotel-portal/", "/api/app-icon/", "/api/docs/",
              "/api/ares/", "/api/stripe/", "/api/register", "/api/admin/",
              "/api/pms/apaleo/",   # OAuth connect/callback — hlídá se hotel tokenem + state
              "/api/orders/",       # odkaz z e-mailu recepci (Potvrdit / Nelze vyřídit) — hlídá HMAC podpis
              "/api/kb/",           # návrat z přihlášení ke cloudovému disku — hlídá jednorázový state
              "/api/staff/",        # asistent pro personál — hlídá klíč pro personál
              "/api/v1/",           # veřejné API — hlídá API klíč (Bearer)
              "/api/developers/"):  # registrace vývojáře (sandbox klíč) — hlídá limit a ověření e-mailu
        if path.startswith(p):
            return True
    if path.startswith("/api/hotels/"):
        for s in ("/qr", "/qr-poster", "/qr-poster-print", "/manifest.webmanifest", "/room-cards",
                  "/rollup", "/flyer", "/flyer-en", "/flyer-cz", "/flyer-local",
                  "/flyer-a5-en", "/flyer-a5-cz", "/flyer-a5-local"):
            if path.endswith(s):
                return True
    if path.startswith("/api/invoices/") and path.endswith("/pdf"):
        return True  # faktura PDF si hlídá token/admin sama v endpointu
    return False

@app.middleware("http")
async def _admin_gate(request, call_next):
    if _ADMIN_TOKEN and request.method != "OPTIONS":
        p = request.url.path
        if p.startswith("/api/") and not _is_public_api(p):
            if request.cookies.get("sg_admin", "") != _ADMIN_TOKEN:
                from fastapi.responses import JSONResponse
                return JSONResponse({"detail": "Neautorizováno — přihlaste se do administrace."}, status_code=401)
    return await call_next(request)

@app.post("/api/admin/login")
async def admin_login(request: Request):
    from fastapi.responses import JSONResponse
    try:
        body = await request.json()
    except Exception:
        body = {}
    pw = (body.get("password") or "").strip()
    if not _ADMIN_PASSWORD:
        return JSONResponse({"ok": True, "unprotected": True})
    # Ochrana proti hádání hesla (25. 11. 2026): nejvýš 8 pokusů za 15 minut z jedné adresy.
    if not _rate_limit_ok("admin-login:" + _client_ip(request), max_hits=8, window=900):
        return JSONResponse({"detail": "Příliš mnoho pokusů. Zkuste to za 15 minut."}, status_code=429)
    if pw and hashlib.sha256((pw + _ADMIN_SALT).encode()).hexdigest() == _ADMIN_TOKEN:
        resp = JSONResponse({"ok": True})
        resp.set_cookie("sg_admin", _ADMIN_TOKEN, httponly=True, secure=True,
                        samesite="lax", max_age=60 * 60 * 24 * 30)
        return resp
    return JSONResponse({"detail": "Špatné heslo"}, status_code=401)

@app.post("/api/admin/logout")
async def admin_logout():
    from fastapi.responses import JSONResponse
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("sg_admin")
    return resp

@app.get("/api/admin/status")
async def admin_status(request: Request):
    return {"protected": bool(_ADMIN_TOKEN),
            "authed": (not _ADMIN_TOKEN) or request.cookies.get("sg_admin", "") == _ADMIN_TOKEN}

# ── Ochrana nebezpečných akcí (export/import DB, tvrdé mazání hotelů) ──
# Vyžaduje DRUHÉ heslo DANGER_PASSWORD navíc k admin přihlášení. Posílá se v hlavičce X-Danger-Key.
# Nastav ho v Railway u staging i produkce. Když není nastaveno, akce zůstává jen za admin loginem.
DANGER_PASSWORD = os.getenv("DANGER_PASSWORD", "").strip()

def _check_danger(request: Request):
    """Ověří druhé heslo pro destruktivní akce. Bez správného hesla vyhodí 403."""
    if not DANGER_PASSWORD:
        return  # nenakonfigurováno → spoléháme jen na admin gate
    key = request.headers.get("x-danger-key", "")
    if not (key and hmac.compare_digest(key, DANGER_PASSWORD)):
        raise HTTPException(403, "Neplatné heslo pro nebezpečnou akci.")

@app.get("/api/danger/status")
def danger_status():
    """Zjistí, jestli je vůbec nastavené heslo pro citlivé sekce (bez prozrazení hesla)."""
    return {"enabled": bool(DANGER_PASSWORD)}

@app.post("/api/danger/verify")
def danger_verify(request: Request):
    """Ověří heslo pro odemčení citlivých sekcí (Nastavení/Provize). Vrací 403 při chybě."""
    _check_danger(request)
    return {"ok": True}

# ── Registr klíčů a přístupů (3. 8. 2026) ──────────────────────────────
# Martin měl klíče roztroušené v poznámkách. Tady je EVIDENCE, ne trezor:
# ukazujeme jen JESTLI je klíč nastavený a poslední 4 znaky pro ověření shody.
# Tajné hodnoty se do DB ani do odpovědi API NIKDY nedostanou — patří do
# správce hesel (hodnota) a do Railway Variables (běhové prostředí).
_KEYS_REGISTRY = [
    # (env proměnná, k čemu, důležitost, kde obnovit, poznámka, co platí když není nastavená)
    ("ANTHROPIC_API_KEY", "Mozek Alexe — veškerý chat s hosty", "kriticke",
     "https://console.anthropic.com/settings/keys",
     "Auto-reload kreditu zapnutý. Při nule Alex přestane odpovídat.", ""),
    ("DATABASE_URL", "Připojení k Postgres (hotely, rezervace, faktury)", "kriticke",
     "https://railway.app",
     "Nastavuje Railway sám při propojení databáze. Neměnit ručně.",
     "Bez něj jede souborová databáze — na produkci NEPŘÍPUSTNÉ."),
    ("ADMIN_PASSWORD", "Přihlášení do administrace", "kriticke",
     "Railway → Variables", "Změna = odhlášení všech relací.", ""),
    ("DANGER_PASSWORD", "Druhé heslo pro citlivé sekce a mazání", "kriticke",
     "Railway → Variables",
     "Chrání Nastavení, Provize, tvrdé mazání a tuto stránku.",
     "Bez něj tyto sekce chrání jen běžné přihlášení do administrace."),
    ("STRIPE_SECRET_KEY", "Platby a předplatné hotelů", "kriticke",
     "https://dashboard.stripe.com/apikeys",
     "POZOR na režim: sk_live_ na produkci, sk_test_ na stagingu.", ""),
    ("STRIPE_WEBHOOK_SECRET", "Ověření Stripe webhooků (aktivace po platbě)", "kriticke",
     "https://dashboard.stripe.com/webhooks",
     "Bez něj platba proběhne, ale hotel se neaktivuje a nevystaví se faktura.", ""),
    ("BREVO_API_KEY", "Odesílání e-mailů (onboarding, faktury, zálohy)", "dulezite",
     "https://app.brevo.com/settings/keys/api",
     "Hlídej i limit e-mailů v tarifu a DKIM záznamy na Forpsi.", ""),
    ("APALEO_CLIENT_ID", "Apaleo Connect — ID aplikace", "dulezite",
     "https://console.apaleo.com",
     "Páruje se s APALEO_CLIENT_SECRET. Bez obou nejde připojit hotel.", ""),
    ("APALEO_CLIENT_SECRET", "Apaleo Connect — tajemství aplikace", "dulezite",
     "https://console.apaleo.com",
     "Zobrazí se jen jednou při vytvoření. Rotace: nový secret → přepsat v Railway → smazat starý.", ""),
    ("OPENAI_API_KEY", "Přepis mikrofonu (Whisper) + ZÁLOŽNÍ hlas Alexe", "dulezite",
     "https://platform.openai.com/api-keys",
     "SAMOSTATNÝ účet, neplést s Anthropicem. Hlavní hlas jede přes ElevenLabs, tenhle klíč "
     "drží přepis řeči a zaskakuje, když ElevenLabs vypadne nebo dojdou kredity.",
     "Bez klíče nefunguje mikrofon a při výpadku ElevenLabs Alex oněmí (psaní jede dál)."),
    ("BASE_URL", "Veřejná adresa služby v odkazech a e-mailech", "dulezite",
     "Railway → Variables", "Produkce: https://www.smartestguide.com",
     "Nenastaveno → odkazy míří na railway.app adresu. Na produkci nastavit!"),
    ("GOOGLE_PLACES_API_KEY", "NEPOUŽÍVÁ SE — obohacení profilu z Google je vypnuté", "volitelne",
     "https://console.cloud.google.com/apis/credentials",
     "⛔ Od 26. 9. 2026 se Places nevolá (porušovalo zákaz cachování v Maps ToS, "
     "viz komentář u _PLACES_ENRICHMENT_ENABLED). Klíč můžeš v Railway smazat "
     "a v Google Cloud zrušit — nic na něm nestojí.",
     "Nenastaveno = v pořádku, stejně se nepoužívá."),
    ("BACKUP_EMAIL", "DALŠÍ příjemce záloh databáze (nad rámec dvou pevných)", "volitelne",
     "Railway → Variables",
     "Zálohy chodí vždy na martin.1303@seznam.cz a msefcik27@gmail.com.",
     "Nenastaveno = v pořádku, zálohy chodí na obě pevné adresy."),
    ("ADMIN_NOTIFY_EMAIL", "Kam chodí provozní upozornění", "volitelne",
     "Railway → Variables", "", "Výchozí: admin@smartestguide.com"),
    ("ADMIN_CC_EMAIL", "Kopie provozních e-mailů", "volitelne",
     "Railway → Variables", "", "Nenastaveno = kopie se neposílá."),
    ("CONTACT_FROM_EMAIL", "Odesílatel kontaktního formuláře", "volitelne",
     "Railway → Variables", "", "Výchozí: noreply@smartestguide.com"),
    ("CONTACT_TO_EMAIL", "Příjemce kontaktního formuláře", "volitelne",
     "Railway → Variables", "", "Výchozí: support@smartestguide.com"),
    ("STRIPE_PAYMENT_LINK", "Záložní platební odkaz", "volitelne",
     "https://dashboard.stripe.com/payment-links", "",
     "Nepovinné, platby jdou přes checkout."),
    ("TTS_VOICE", "Hlas ZÁLOŽNÍHO OpenAI hlasu (běžně se nepoužívá)", "volitelne",
     "Railway → Variables",
     "Uplatní se jen když ElevenLabs nefunguje. Ženské varianty: coral, nova, shimmer, sage.",
     "Výchozí: coral"),
    ("ELEVENLABS_VOICE", "ID hlasu Alexe u ElevenLabs", "volitelne", "Railway → Variables",
     "Neměnit bez důvodu — hlas Sarah vybral tester 7. 8. 2026.",
     "Výchozí: EXAVITQu4vr4xnSDxMaL (Sarah)"),
    ("ELEVENLABS_MODEL", "Model hlasu ElevenLabs", "volitelne", "Railway → Variables",
     "Multilingual v2 umí češtinu i 28 dalších jazyků.",
     "Výchozí: eleven_multilingual_v2"),
    ("TTS_PROVIDER", "Kdo mluví — elevenlabs / openai", "volitelne", "Railway → Variables",
     "Nastavuj jen při potížích s ElevenLabs; jinak nech nenastavené.",
     "Výchozí: elevenlabs (hlas Sarah)"),
    ("ELEVENLABS_API_KEY", "HLAVNÍ hlas Alex (ElevenLabs, hlas Sarah — vybráno 7. 8. 2026)", "dulezite",
     "https://elevenlabs.io/app/settings/api-keys",
     "Hlídej kredity/tarif — free tarif vyžaduje atribuci, na produkci placený.",
     "Bez klíče automaticky mluví záložní OpenAI hlas."),
    ("TTS_MODEL", "Model pro hlas", "volitelne", "Railway → Variables", "",
     "Výchozí: gpt-4o-mini-tts"),
    ("STT_MODEL", "Model pro přepis mluvené řeči", "volitelne", "Railway → Variables",
     "Nastavuj jen při potížích. Při chybě modelu se automaticky použije whisper-1.",
     "Výchozí: gpt-4o-transcribe (přesnější na krátké české dotazy)"),
    ("SG_ENV", "Označení prostředí (staging zobrazí modrý pruh)", "volitelne",
     "Railway → Variables", "",
     "Prázdné = produkce. Na stagingu nastav na 'staging'."),
    ("DATA_PATH", "Cesta k souborové databázi (jen bez Postgresu)", "volitelne",
     "Railway → Variables", "", "Nepoužívá se, když běží Postgres."),
    ("KB_SECRET", "Znalostní báze — klíč, kterým se šifrují přístupy k diskům hotelů", "dulezite",
     "Railway → Variables",
     "Dlouhý náhodný řetězec. NEMĚNIT: po změně se všechny připojené disky odpojí a hotely je musí připojit znovu.",
     "Nenastaveno → šifruje se klíčem odvozeným z ADMIN_PASSWORD (změna hesla = odpojení disků)."),
    ("KB_GOOGLE_CLIENT_ID", "Znalostní báze — Google Drive, ID aplikace", "volitelne",
     "https://console.cloud.google.com/apis/credentials",
     "Páruje se s KB_GOOGLE_CLIENT_SECRET. Redirect URI: <BASE_URL>/api/kb/oauth/callback",
     "Nenastaveno = tlačítko Google Drive je v portálu neaktivní."),
    ("KB_GOOGLE_CLIENT_SECRET", "Znalostní báze — Google Drive, tajemství aplikace", "volitelne",
     "https://console.cloud.google.com/apis/credentials", "", ""),
    ("KB_MS_CLIENT_ID", "Znalostní báze — OneDrive a SharePoint, ID aplikace", "volitelne",
     "https://entra.microsoft.com",
     "Páruje se s KB_MS_CLIENT_SECRET. Redirect URI: <BASE_URL>/api/kb/oauth/callback",
     "Nenastaveno = tlačítko OneDrive / SharePoint je neaktivní."),
    ("KB_MS_CLIENT_SECRET", "Znalostní báze — OneDrive a SharePoint, tajemství aplikace", "volitelne",
     "https://entra.microsoft.com", "Tajemství má platnost nejvýš 24 měsíců — hlídat datum obnovy.", ""),
    ("KB_DROPBOX_CLIENT_ID", "Znalostní báze — Dropbox, App key", "volitelne",
     "https://www.dropbox.com/developers/apps",
     "Páruje se s KB_DROPBOX_CLIENT_SECRET. Redirect URI: <BASE_URL>/api/kb/oauth/callback",
     "Nenastaveno = tlačítko Dropbox je neaktivní."),
    ("KB_DROPBOX_CLIENT_SECRET", "Znalostní báze — Dropbox, App secret", "volitelne",
     "https://www.dropbox.com/developers/apps", "", ""),
    ("KB_BOX_CLIENT_ID", "Znalostní báze — Box, Client ID", "volitelne",
     "https://app.box.com/developers/console",
     "Páruje se s KB_BOX_CLIENT_SECRET. Redirect URI: <BASE_URL>/api/kb/oauth/callback",
     "Nenastaveno = tlačítko Box je neaktivní."),
    ("KB_BOX_CLIENT_SECRET", "Znalostní báze — Box, Client secret", "volitelne",
     "https://app.box.com/developers/console", "", ""),
]

@app.get("/api/keys-registry")
def keys_registry(request: Request):
    """Evidence klíčů: co k čemu je, jestli je nastavené a kde se obnovuje.
    Tajné hodnoty se NEVRACÍ — jen poslední 4 znaky pro ověření, že jde o tentýž klíč."""
    _check_danger(request)
    s = db_get_settings()
    # Některé klíče si hotel může uložit i do Nastavení v adminu (DB), ne jen do env
    _from_db = {"ANTHROPIC_API_KEY": s.get("anthropic_api_key", ""),
                "STRIPE_SECRET_KEY": s.get("stripe_secret_key", ""),
                "STRIPE_WEBHOOK_SECRET": s.get("stripe_webhook_secret", ""),
                "ELEVENLABS_API_KEY": s.get("elevenlabs_api_key", "")}
    out = []
    for var, purpose, level, url, note, fallback in _KEYS_REGISTRY:
        raw = (os.getenv(var) or "").strip()
        src = "env"
        if not raw and _from_db.get(var):
            raw = str(_from_db[var]).strip()
            src = "db"
        out.append({
            "var": var, "purpose": purpose, "level": level,
            "renew_url": url, "note": note, "fallback": fallback,
            "is_set": bool(raw),
            "source": src if raw else "",
            "tail": ("…" + raw[-4:]) if len(raw) >= 8 else ("nastaveno" if raw else ""),
            "length": len(raw),
        })
    return {"status": "ok", "keys": out,
            "env": ("staging" if os.getenv("SG_ENV", "").lower() == "staging" else "produkce")}

# ── Migrace DB: export/import (chráněno admin_gate + DANGER_PASSWORD) ──
# Používá se při přesunu do jiného regionu (US → EU): export ze staré DB, import do nové.
@app.get("/api/db-export")
def admin_db_export(request: Request):
    _check_danger(request)
    from fastapi.responses import JSONResponse
    return JSONResponse(
        db_load(),
        headers={"Content-Disposition": 'attachment; filename="smartestguide-db-export.json"'},
    )

@app.post("/api/db-import")
async def admin_db_import(request: Request):
    """POZOR: nahradí CELOU databázi nahraným JSONem. Jen pro migraci."""
    _check_danger(request)
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(400, "Neplatny JSON")
    if not isinstance(data, dict) or "hotels" not in data:
        raise HTTPException(400, "JSON musi obsahovat klic 'hotels' (kompletni export DB).")
    db_save(data)
    return {"status": "ok", "hotels": len(data.get("hotels", {})), "note": "DB nahrazena importem"}

# ─────────────────────────────────────────────
# Lokální JSON databáze
# ─────────────────────────────────────────────
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.getenv("DATA_PATH", os.path.join(os.path.dirname(__file__), "data.json"))

# ── Databáze ──────────────────────────────────
# Pokud je nastaven DATABASE_URL (Railway/Supabase/Neon Postgres), používáme Postgres:
#   celá DB je uložená jako jeden JSONB řádek (kv_store id=1). Zápisy jsou atomické
#   v transakci → žádná korupce při souběhu (na rozdíl od jednosouborového JSON).
#   Data se při prvním startu jednorázově zmigrují z data.json.
# Bez DATABASE_URL běží fallback na soubor (dev / než se Postgres nasadí).
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
_PG_ENABLED = False
_pg_write_lock = threading.Lock()

def _pg_connect():
    import psycopg2
    return psycopg2.connect(DATABASE_URL, connect_timeout=10)

def _pg_init_once():
    """Jeden pokus: připojení, tabulka, jednorázová migrace z data.json. Vyhodí výjimku při chybě."""
    global _PG_ENABLED
    conn = _pg_connect()
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("CREATE TABLE IF NOT EXISTS kv_store ("
                    "id INT PRIMARY KEY, data JSONB NOT NULL, updated_at TIMESTAMPTZ DEFAULT now())")
        cur.execute("SELECT 1 FROM kv_store WHERE id=1")
        if cur.fetchone() is None:
            seed = {"hotels": {}, "settings": {}}
            try:
                if os.path.exists(DB_PATH):
                    with open(DB_PATH, "r", encoding="utf-8") as f:
                        seed = json.load(f)
                    logging.warning("Migrace: nacteno z data.json (hotels=%d)", len(seed.get("hotels", {})))
            except Exception as e:
                logging.warning("Migrace: cteni data.json selhalo: %s", e)
            from psycopg2.extras import Json
            cur.execute("INSERT INTO kv_store (id, data) VALUES (1, %s) ON CONFLICT (id) DO NOTHING",
                        (Json(seed),))
            logging.warning("Postgres kv_store inicializovan (seed hotels=%d)", len(seed.get("hotels", {})))
    conn.close()
    _PG_ENABLED = True

def _pg_init():
    """Inicializuje Postgres s několika pokusy — privátní síť Railway může při startu chvíli chybět."""
    global _PG_ENABLED
    if not DATABASE_URL:
        logging.warning("Databaze: SOUBOROVY REZIM (DATABASE_URL nenastaven)")
        return
    import time as _t
    attempts = 8
    for i in range(1, attempts + 1):
        try:
            _pg_init_once()
            logging.warning("Databaze: POSTGRES AKTIVNI (pokus %d)", i)
            return
        except Exception as e:
            logging.warning("Postgres pripojeni pokus %d/%d selhalo: %s", i, attempts, e)
            if i < attempts:
                _t.sleep(3)
    _PG_ENABLED = False
    logging.error("Postgres init SELHAL po %d pokusech -> fallback na soubor", attempts)

def db_load() -> dict:
    if _PG_ENABLED:
        try:
            conn = _pg_connect()
            with conn.cursor() as cur:
                cur.execute("SELECT data FROM kv_store WHERE id=1")
                row = cur.fetchone()
            conn.close()
            if row and row[0] is not None:
                return row[0]  # psycopg2 vraci JSONB primo jako dict
            return {"hotels": {}, "settings": {}}
        except Exception as e:
            logging.error("db_load Postgres chyba -> fallback soubor: %s", e)
    if os.path.exists(DB_PATH):
        with open(DB_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"hotels": {}, "settings": {}}

def db_save(data: dict):
    if _PG_ENABLED:
        try:
            from psycopg2.extras import Json
            with _pg_write_lock:
                conn = _pg_connect()
                conn.autocommit = False
                with conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO kv_store (id, data, updated_at) VALUES (1, %s, now()) "
                        "ON CONFLICT (id) DO UPDATE SET data=EXCLUDED.data, updated_at=now()",
                        (Json(data),))
                conn.commit()
                conn.close()
            return
        except Exception as e:
            logging.error("db_save Postgres chyba -> fallback soubor: %s", e)
    with open(DB_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

# Firemní údaje dodavatele NA TVRDO — přebijí cokoli v data.json (reset při deployi
# na Railway). Bez diakritiky (faktura běží na Helvetice). Bank/IBAN se doplní později.
_COMPANY_HARDCODED = {
    "company_name": "Native Hotel Guide s.r.o.",   # registrovaný název dle ARES (IČO 23112905)
    "company_address": "Korunni 2569/108",
    "company_city": "101 00 Praha 10",
    "company_ico": "23112905",
    "company_dic": "",                              # neni platce DPH (potvrzeno v ARES)
    "company_email": "admin@smartestguide.com",
    "company_vat_payer": False,
    "company_bank": "1947110004/5500",             # Raiffeisenbank
    "company_iban": "CZ9855000000001947110004",
}

def db_get_settings() -> dict:
    # Firemní údaje se vždy vynutí na tvrdo přes to, co je uložené.
    return {**db_load().get("settings", {}), **_COMPANY_HARDCODED}

def db_save_settings(s: dict):
    data = db_load()
    data["settings"] = {**data.get("settings", {}), **s}
    db_save(data)

# ─────────────────────────────────────────────
# Slug hotelu — čitelná guest URL (/h/{slug}) místo UUID.
# Guest běží pod prefixem /h/, takže slug NIKDY nekoliduje s /admin, /portal apod.
# ─────────────────────────────────────────────
import unicodedata as _unicodedata

def _slugify(name: str) -> str:
    """Název hotelu -> URL-safe slug (bez diakritiky, malá písmena)."""
    s = _unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode("ascii")
    s = re.sub(r"[^a-zA-Z0-9]+", "-", s).strip("-").lower()
    return s or "hotel"

def _unique_slug(db: dict, base: str, exclude_id: str = "") -> str:
    """Zajistí unikátnost slugu napříč hotely (kolize -> -2, -3…)."""
    taken = {h.get("slug") for hid, h in db.get("hotels", {}).items()
             if hid != exclude_id and h.get("slug")}
    if base not in taken:
        return base
    i = 2
    while f"{base}-{i}" in taken:
        i += 1
    return f"{base}-{i}"

def _ensure_slug(db: dict, hotel_id: str, hotel: dict) -> str:
    """Doplní slug hotelu pokud chybí. Vrací slug. NEUKLÁDÁ (uloží volající)."""
    if hotel.get("slug"):
        return hotel["slug"]
    slug = _unique_slug(db, _slugify(hotel.get("name", "")), exclude_id=hotel_id)
    hotel["slug"] = slug
    return slug

def _resolve_hotel(db: dict, ident: str):
    """Najde (hotel_id, hotel) podle ID nebo slugu. Vrací (None, None) když nenalezen."""
    if not ident:
        return None, None
    h = db.get("hotels", {}).get(ident)
    if h:
        return ident, h
    for hid, hh in db.get("hotels", {}).items():
        if hh.get("slug") == ident:
            return hid, hh
    return None, None

def _guest_url(base: str, hotel_id: str, hotel: dict = None) -> str:
    """Veřejná guest URL — slug když existuje, jinak UUID fallback."""
    ident = (hotel or {}).get("slug") or hotel_id
    return f"{base.rstrip('/')}/h/{ident}"

def _backfill_slugs():
    """Doplní slug všem hotelům, kteří ho ještě nemají (jednorázově při startu)."""
    try:
        db = db_load()
        changed = False
        for hid, h in db.get("hotels", {}).items():
            if not h.get("slug"):
                _ensure_slug(db, hid, h)
                changed = True
        if changed:
            db_save(db)
            logging.warning("Slug backfill: doplněny slugy hotelů")
    except Exception as e:
        logging.error("Slug backfill selhal: %r", e)

# Inicializuj databázi (Postgres pokud DATABASE_URL, jinak soubor) — MUSÍ být před db_load()
_pg_init()

# Načti nastavení z env proměnných při startu
init_settings_from_env()

# Doplň slugy existujícím hotelům (čitelné guest URL)
_backfill_slugs()

# ─────────────────────────────────────────────
# Pydantic modely
# ─────────────────────────────────────────────
class ApiKeyRequest(BaseModel):
    api_key: str

class ScrapeRequest(BaseModel):
    url: str
    hotel_name: Optional[str] = None

class HotelData(BaseModel):
    name: Optional[str] = None
    url: Optional[str] = None
    source_url: Optional[str] = None
    description: Optional[str] = None
    address: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    bed_count: Optional[int] = None
    room_count: Optional[int] = None
    checkin_time: Optional[str] = None
    checkout_time: Optional[str] = None
    breakfast_hours: Optional[str] = None
    lunch_hours: Optional[str] = None
    dinner_hours: Optional[str] = None
    amenities: Optional[List[str]] = None
    nearby_places: Optional[List[str]] = None
    languages: Optional[List[str]] = None
    restaurant_name: Optional[str] = None
    wellness_info: Optional[str] = None
    parking_info: Optional[str] = None
    wifi_name: Optional[str] = None
    wifi_password: Optional[str] = None
    phone2: Optional[str] = None
    nav_pool: Optional[str] = None
    nav_wellness: Optional[str] = None
    nav_fitness: Optional[str] = None
    nav_restaurant: Optional[str] = None
    nav_bar: Optional[str] = None
    nav_parking: Optional[str] = None
    nav_arrival: Optional[str] = None
    nav_elevator: Optional[str] = None
    nav_conference: Optional[str] = None
    nav_other: Optional[str] = None
    nav_custom: Optional[list] = None
    whatsapp_number: Optional[str] = None
    whatsapp_wellness: Optional[str] = None
    whatsapp_restaurant: Optional[str] = None
    whatsapp_sport: Optional[str] = None
    star_rating: Optional[int] = None
    country: Optional[str] = None
    continent: Optional[str] = None
    pet_policy: Optional[str] = None     # pravidla pro mazlíčky (časté dotazy hostů)
    pet_fee: Optional[str] = None        # poplatek za mazlíčka (často jen na portálech, ne na webu!)
    parking_fee: Optional[str] = None    # cena parkování
    tourist_tax: Optional[str] = None    # místní/turistický poplatek
    payment_methods: Optional[str] = None  # přijímané platby (karty, hotovost, měny)
    staff_languages: Optional[str] = None  # jazyky personálu/recepce
    # PMS napojení (per hotel) — nastavuje jen admin; credentials NIKDY ke guestům
    pms_type: Optional[str] = None          # 'apaleo' | '' (vypnuto)
    pms_client_id: Optional[str] = None
    pms_client_secret: Optional[str] = None
    pms_property_id: Optional[str] = None
    ico: Optional[str] = None            # fakturační IČO hotelu (odběratel)
    dic: Optional[str] = None            # DIČ / VAT ID hotelu
    billing_name: Optional[str] = None   # právní/fakturační název (fallback name)
    extra_info: Optional[str] = None
    active_offer: Optional[str] = None
    hidden_gems: Optional[List[str]] = None
    restaurants: Optional[List[dict]] = None   # opakovatelné restaurace s jídelníčky
    subscription_active: Optional[bool] = None
    stripe_customer_id: Optional[str] = None
    scraped_pages: Optional[List[str]] = None
    menu_urls: Optional[List[str]] = None
    custom_fields: Optional[List[dict]] = None

# ─────────────────────────────────────────────
# Nastavení API klíče
# ─────────────────────────────────────────────
@app.get("/api/version")
def get_version():
    import subprocess
    commit = os.getenv("RAILWAY_GIT_COMMIT_SHA", "")
    if not commit:
        try:
            commit = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], stderr=subprocess.DEVNULL).decode().strip()
        except Exception:
            commit = "unknown"
    return {"version": APP_VERSION, "commit": commit, "started": APP_START_TIME,
            "db": "postgres" if _PG_ENABLED else "file"}

@app.get("/api/settings")
def get_settings():
    s = db_get_settings()
    return {
        "has_api_key": bool(s.get("anthropic_api_key")),
        "api_key_preview": ("sk-ant-..." + s["anthropic_api_key"][-6:]) if s.get("anthropic_api_key") else None,
        "has_stripe_key": bool(s.get("stripe_secret_key")),
        "stripe_payment_link": s.get("stripe_payment_link", ""),
        "stripe_key_preview": ((s["stripe_secret_key"].split("_")[0] + "_" + s["stripe_secret_key"].split("_")[1] + "_..." + s["stripe_secret_key"][-6:]) if s.get("stripe_secret_key") and s["stripe_secret_key"].count("_") >= 2 else (s["stripe_secret_key"][:8] + "..." if s.get("stripe_secret_key") else None)),
        "stripe_mode": ("live" if s.get("stripe_secret_key","").startswith("sk_live_") else "test" if s.get("stripe_secret_key","").startswith("sk_test_") else None),
        "has_webhook_secret": bool(s.get("stripe_webhook_secret")),
        "has_brevo": bool(os.getenv("BREVO_API_KEY")),
        "has_elevenlabs": bool(_eleven_key()),
        "elevenlabs_source": ("env" if (os.getenv("ELEVENLABS_API_KEY") or "").strip() else ("db" if s.get("elevenlabs_api_key") else "")),
        "elevenlabs_preview": ("…" + _eleven_key()[-4:]) if len(_eleven_key()) >= 8 else None,
        "pricing_base": s.get("pricing_base", 199),
        "pricing_threshold": s.get("pricing_threshold", 100),
        "pricing_per_bed": s.get("pricing_per_bed", 2),
    }

class PricingSettingsRequest(BaseModel):
    pricing_base: int = 199
    pricing_threshold: int = 100
    pricing_per_bed: float = 2.0

@app.post("/api/settings/pricing")
def save_pricing_settings(req: PricingSettingsRequest):
    if req.pricing_base < 1:
        raise HTTPException(400, "Základní cena musí být kladná")
    if req.pricing_threshold < 1:
        raise HTTPException(400, "Limit lůžek musí být kladný")
    db_save_settings({
        "pricing_base": req.pricing_base,
        "pricing_threshold": req.pricing_threshold,
        "pricing_per_bed": req.pricing_per_bed,
    })
    return {"status": "ok"}

@app.post("/api/pricing/apply-to-new")
def apply_pricing_to_new_hotels():
    """Aplikuje aktuální ceník na hotely které ještě nezaplatily (nemají subscription_price).
    Hotely s aktivním předplatným a subscription_price zůstávají nedotčeny."""
    db = db_load()
    s = db_get_settings()
    base      = int(s.get("pricing_base", 199))
    threshold = int(s.get("pricing_threshold", 100))
    per_bed   = float(s.get("pricing_per_bed", 2))
    updated = []
    skipped = []
    for hotel_id, hotel in db["hotels"].items():
        # Přeskočit hotely, které už mají zaplacenou cenu NEBO jsou označené jako zdarma
        if (hotel.get("subscription_price") and hotel.get("subscription_active")) or hotel.get("is_free"):
            skipped.append(hotel.get("name", hotel_id))
            continue
        # Aplikovat novou cenu na ostatní
        beds = hotel.get("bed_count", 0) or 0
        price = base if beds <= threshold else base + (beds - threshold) * per_bed
        db["hotels"][hotel_id]["subscription_price"] = round(price, 2)
        updated.append({"name": hotel.get("name", hotel_id), "price": round(price, 2)})
    db_save(db)
    return {
        "status": "ok",
        "updated": len(updated),
        "skipped": len(skipped),
        "details": updated,
        "message": f"Aktualizováno {len(updated)} hotelů, přeskočeno {len(skipped)} platících hotelů"
    }

class StripeSettingsRequest(BaseModel):
    stripe_secret_key: str
    stripe_payment_link: Optional[str] = None   # už se nepoužívá (reaktivace jede dynamicky) — necháno kvůli kompatibilitě
    stripe_webhook_secret: Optional[str] = None

@app.post("/api/settings/stripe")
def save_stripe_settings(req: StripeSettingsRequest, request: Request):
    _check_danger(request)
    key = req.stripe_secret_key.strip()
    if not (key.startswith("sk_test_") or key.startswith("sk_live_")):
        raise HTTPException(400, "Neplatny Stripe klic")
    db_save_settings({
        "stripe_secret_key": key,
        "stripe_payment_link": (req.stripe_payment_link or "").strip(),
        "stripe_webhook_secret": req.stripe_webhook_secret or "",
    })
    return {"status": "ok"}

@app.post("/api/settings/api-key")
def save_api_key(req: ApiKeyRequest, request: Request):
    _check_danger(request)
    key = req.api_key.strip()
    if not key.startswith("sk-ant-"):
        raise HTTPException(400, "Neplatný API klíč – musí začínat 'sk-ant-'")
    db_save_settings({"anthropic_api_key": key})
    return {"status": "ok", "preview": "sk-ant-..." + key[-6:]}

@app.delete("/api/settings/api-key")
def delete_api_key(request: Request):
    _check_danger(request)
    db_save_settings({"anthropic_api_key": ""})
    return {"status": "ok"}

class ElevenKeyRequest(BaseModel):
    api_key: str = ""

@app.post("/api/settings/elevenlabs-key")
def save_elevenlabs_key(req: ElevenKeyRequest, request: Request):
    """Klíč hlasu lze uložit i sem; Railway proměnná ELEVENLABS_API_KEY má přednost."""
    _check_danger(request)
    key = (req.api_key or "").strip()
    if len(key) < 20 or " " in key:
        raise HTTPException(400, "Tohle nevypadá jako klíč ElevenLabs")
    db_save_settings({"elevenlabs_api_key": key})
    _AI_STATUS_CACHE["ts"] = 0      # ať se stav kreditů načte hned znovu
    return {"status": "ok", "tail": "…" + key[-4:]}

@app.delete("/api/settings/elevenlabs-key")
def delete_elevenlabs_key(request: Request):
    _check_danger(request)
    db_save_settings({"elevenlabs_api_key": ""})
    _AI_STATUS_CACHE["ts"] = 0
    return {"status": "ok"}

# ─────────────────────────────────────────────
# Platby & obnovy — checklist v Nastavení (viz EXPIRACE_HLIDAT.md)
# + živý stav AI kreditů (Anthropic = chat, OpenAI = hlas/TTS)
# ─────────────────────────────────────────────
def _seed_payment_tasks() -> list:
    """Výchozí seznam plateb/obnov — co, kdy a proč. Termíny dle EXPIRACE_HLIDAT.md."""
    today = datetime.now().date()
    in_days = lambda n: (today + timedelta(days=n)).isoformat()
    return [
        {"id": "elevenlabs", "title": "ElevenLabs — předplatné (HLAS Alexe, Sarah)", "why": "Hlavní hlas Alexe od 7. 8. 2026. FREE tarif na komerční provoz nestačí (povinná atribuce) a 10k kreditů dojde za pár dní — nutný placený tarif (Starter 6 $/měs = 30k kreditů). Při vyčerpání kreditů Alex tiše přepne na záložní hlas OpenAI.", "due": today.isoformat(), "period_months": 1, "url": "https://elevenlabs.io/app/subscription", "last_done": ""},
        {"id": "openai", "title": "OpenAI kredit — mikrofon (Whisper) + záložní hlas", "why": "Samostatný účet (org Travel) — NEPLÉST s Anthropicem! Drží přepis mluvené řeči a zaskakuje za ElevenLabs. Bez kreditu nefunguje mikrofon a při výpadku ElevenLabs Alex oněmí (psaní jede dál).", "due": today.isoformat(), "period_months": 1, "url": "https://platform.openai.com/settings/organization/billing/overview", "last_done": ""},
        {"id": "anthropic", "title": "Anthropic kredit — CHAT Alex (auto-reload)", "why": "Mozek Alexe. Auto-reload zapnutý, strhává se z karty sám (na výpisu ANTHROPIC ... SAN FRANCISCO) — kontrola = že platby prochází.", "due": in_days(30), "period_months": 1, "url": "https://console.anthropic.com", "last_done": ""},
        {"id": "railway", "title": "Railway — billing (app + Postgres-EU)", "why": "Neplacení = pozastavení aplikace i databáze → úplný výpadek všeho.", "due": in_days(30), "period_months": 1, "url": "https://railway.com", "last_done": ""},
        {"id": "brevo", "title": "Brevo — API klíč + limit e-mailů", "why": "Bez něj nechodí onboarding, faktury, zálohy ani upomínky.", "due": in_days(30), "period_months": 1, "url": "https://app.brevo.com", "last_done": ""},
        {"id": "stripe", "title": "Stripe — live účet v pořádku", "why": "Nejdou platby → noví hotelé nezaplatí, reaktivace selžou.", "due": in_days(30), "period_months": 1, "url": "https://dashboard.stripe.com", "last_done": ""},
        {"id": "domena", "title": "Doména smartestguide.com (Forpsi) — expirace 1. 3. 2027", "why": "Expirace = zhasne ÚPLNĚ VŠE: web, guest appka, portál, admin i e-maily.", "due": "2027-02-15", "period_months": 12, "url": "https://admin.forpsi.com", "last_done": ""},
        {"id": "redirect", "title": "Forpsi Redirect apex→www (~120 Kč/rok) — do 1. 3. 2027", "why": "smartestguide.com (bez www) by přestal přesměrovávat; www jede dál.", "due": "2027-02-15", "period_months": 12, "url": "https://admin.forpsi.com", "last_done": ""},
        {"id": "karta1", "title": "Karta #1 (msefcik27) — platnost 01/2029", "why": "Z ní jedou automatické obnovy (Forpsi, Railway, Anthropic, Brevo…) — expirace = selžou naráz. Po výměně aktualizovat u všech poskytovatelů.", "due": "2028-12-15", "period_months": 0, "url": "", "last_done": ""},
        {"id": "karta2", "title": "Karta #2 (martin.1303) — platnost 06/2030", "why": "Záložní/druhá karta — po výměně aktualizovat u poskytovatelů, kde je uložená.", "due": "2030-05-15", "period_months": 0, "url": "", "last_done": ""},
    ]

@app.get("/api/settings/payment-tasks")
def get_payment_tasks():
    s = db_get_settings()
    tasks = s.get("payment_tasks")
    if not tasks:
        tasks = _seed_payment_tasks()
        db_save_settings({"payment_tasks": tasks})
    elif not any((t or {}).get("id") == "elevenlabs" for t in tasks if isinstance(t, dict)):
        # Doplnění do už uloženého seznamu (7. 8. 2026 — nový poskytovatel hlasu).
        # Seed se pouští jen jednou, jinak by tenhle záznam na produkci nikdy nenaskočil.
        _new = [t for t in _seed_payment_tasks() if t.get("id") == "elevenlabs"]
        tasks = _new + list(tasks)
        db_save_settings({"payment_tasks": tasks})
    return {"tasks": tasks}

class PaymentTasksRequest(BaseModel):
    tasks: List[dict]

@app.post("/api/settings/payment-tasks")
def save_payment_tasks(req: PaymentTasksRequest):
    clean = []
    for t in (req.tasks or [])[:50]:
        if not isinstance(t, dict):
            continue
        try:
            period = int(t.get("period_months") or 0)
        except (TypeError, ValueError):
            period = 0
        clean.append({
            "id": str(t.get("id", ""))[:40] or uuid.uuid4().hex[:8],
            "title": str(t.get("title", ""))[:160],
            "why": str(t.get("why", ""))[:400],
            "due": str(t.get("due", ""))[:10],
            "period_months": max(0, min(period, 120)),
            "url": str(t.get("url", ""))[:300],
            "last_done": str(t.get("last_done", ""))[:10],
        })
    db_save_settings({"payment_tasks": clean})
    return {"status": "ok", "tasks": clean}

_AI_STATUS_CACHE = {"ts": 0.0, "data": None}

async def _check_anthropic_credit(key: str) -> dict:
    """Miniaturní dotaz (1 token) — ověří klíč i kredit. Zbývající zůstatek Anthropic přes API nevystavuje."""
    if not key:
        return {"state": "missing", "msg": "Klíč není nastaven → Alex (chat) neodpovídá"}
    try:
        async with httpx.AsyncClient() as client:
            r = await client.post(
                "https://api.anthropic.com/v1/messages",
                headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                json={"model": "claude-haiku-4-5-20251001", "max_tokens": 1,
                      "messages": [{"role": "user", "content": "ok"}]},
                timeout=15.0)
        if r.status_code == 200:
            return {"state": "ok", "msg": "Klíč funguje, kredit je (auto-reload zapnutý)"}
        if r.status_code == 401:
            return {"state": "bad", "msg": "Neplatný klíč"}
        detail = ""
        try:
            detail = r.json().get("error", {}).get("message", "")
        except Exception:
            detail = r.text[:120]
        if "credit balance" in detail.lower():
            return {"state": "empty", "msg": "KREDIT VYČERPÁN — chat Alex neodpovídá! Zkontrolovat auto-reload/kartu"}
        if r.status_code == 429:
            return {"state": "warn", "msg": "Rate limit — zkus kontrolu za chvíli"}
        return {"state": "warn", "msg": f"HTTP {r.status_code}: {detail[:80]}"}
    except Exception as e:
        return {"state": "warn", "msg": f"Kontrola selhala: {str(e)[:80]}"}

def _eleven_key() -> str:
    """Klíč ElevenLabs: nejdřív Railway proměnná, pak Nastavení v adminu (DB)."""
    k = (os.getenv("ELEVENLABS_API_KEY") or "").strip()
    if k:
        return k
    try:
        return str((db_get_settings() or {}).get("elevenlabs_api_key", "") or "").strip()
    except Exception:
        return ""


async def _check_elevenlabs_credit(key: str) -> dict:
    """ElevenLabs jako JEDINÝ z našich AI účtů vystavuje přesný zůstatek kreditů —
    čteme ho z /v1/user/subscription. Klíč na to potřebuje oprávnění „User"."""
    if not key:
        return {"state": "missing",
                "msg": "Klíč není nastaven → Alex mluví záložním hlasem OpenAI"}
    try:
        async with httpx.AsyncClient() as client:
            r = await client.get("https://api.elevenlabs.io/v1/user/subscription",
                                 headers={"xi-api-key": key}, timeout=15.0)
    except Exception as e:
        return {"state": "warn", "msg": f"Kontrola selhala: {str(e)[:80]}"}
    if r.status_code in (401, 403):
        low = (r.text or "").lower()
        if "permission" in low or "missing_permission" in low:
            return {"state": "warn",
                    "msg": "Klíč nemá oprávnění číst stav účtu — v ElevenLabs u klíče povol „User\". Hlas funguje dál."}
        return {"state": "bad", "msg": "Neplatný klíč — Alex mluví záložním hlasem OpenAI"}
    if r.status_code != 200:
        return {"state": "warn", "msg": f"HTTP {r.status_code}: {(r.text or '')[:80]}"}
    try:
        d = r.json()
    except Exception:
        return {"state": "warn", "msg": "Nečekaná odpověď účtu ElevenLabs"}
    used = int(d.get("character_count") or 0)
    limit = int(d.get("character_limit") or 0)
    tier = (str(d.get("tier") or "").strip() or "?")
    left = max(limit - used, 0)
    pct = int(round(used * 100.0 / limit)) if limit else 0
    reset = ""
    try:
        _ts = int(d.get("next_character_count_reset_unix") or 0)
        if _ts:
            reset = datetime.utcfromtimestamp(_ts).strftime("%d.%m.")
    except Exception:
        reset = ""
    def _g(n): return f"{n:,}".replace(",", " ")
    base = f"tarif {tier} · zbývá {_g(left)} z {_g(limit)} kreditů ({pct} % vyčerpáno)"
    if reset:
        base += f" · obnova {reset}"
    info = {"used": used, "limit": limit, "left": left, "pct": pct, "tier": tier, "reset": reset}
    if limit and used >= limit:
        return {"state": "empty",
                "msg": "KREDITY VYČERPÁNY — Alex mluví záložním hlasem OpenAI. " + base, **info}
    if tier.lower() == "free":
        return {"state": "warn",
                "msg": "FREE tarif — pro komerční provoz je nutný placený (jinak povinná atribuce). " + base,
                **info}
    if pct >= 80:
        return {"state": "warn", "msg": "Dochází kredity — " + base, **info}
    return {"state": "ok", "msg": "Hlas Sarah funguje — " + base, **info}


async def _check_openai_credit(key: str) -> dict:
    """Miniaturní dotaz (1 token) — ověří klíč i kredit. Zbývající zůstatek OpenAI přes API nevystavuje."""
    if not key:
        return {"state": "missing", "msg": "OPENAI_API_KEY není nastaven — nefunguje mikrofon (přepis řeči) ani záložní hlas"}
    try:
        async with httpx.AsyncClient() as client:
            r = await client.post(
                "https://api.openai.com/v1/chat/completions",
                headers={"Authorization": f"Bearer {key}", "content-type": "application/json"},
                json={"model": "gpt-4o-mini", "max_tokens": 1,
                      "messages": [{"role": "user", "content": "ok"}]},
                timeout=15.0)
        if r.status_code == 200:
            return {"state": "ok", "msg": "Klíč funguje, kredit je — mikrofon i záložní hlas připraveny"}
        if r.status_code == 401:
            return {"state": "bad", "msg": "Neplatný klíč"}
        detail = ""
        err_code = ""
        try:
            err = r.json().get("error", {})
            detail = err.get("message", "")
            err_code = str(err.get("code") or err.get("type") or "")
        except Exception:
            detail = r.text[:120]
        low = (detail + " " + err_code).lower()
        if "insufficient_quota" in low or "quota" in low or "billing" in low:
            return {"state": "empty", "msg": "KREDIT VYČERPÁN/NEDOBITO — nefunguje mikrofon ani záložní hlas. Dobít na platform.openai.com (org Travel)"}
        if r.status_code == 429:
            return {"state": "warn", "msg": "Rate limit — zkus kontrolu za chvíli"}
        return {"state": "warn", "msg": f"HTTP {r.status_code}: {detail[:80]}"}
    except Exception as e:
        return {"state": "warn", "msg": f"Kontrola selhala: {str(e)[:80]}"}

@app.get("/api/settings/ai-status")
async def ai_status(force: int = 0):
    """Živý stav obou AI účtů. Cache 10 min (každá kontrola stojí zlomek haléře — neplýtvat)."""
    now = _time.time()
    if not force and _AI_STATUS_CACHE["data"] and now - _AI_STATUS_CACHE["ts"] < 600:
        return _AI_STATUS_CACHE["data"]
    s = db_get_settings()
    anth, oai, el = await asyncio.gather(
        _check_anthropic_credit(s.get("anthropic_api_key", "")),
        _check_openai_credit(os.getenv("OPENAI_API_KEY", "")),
        _check_elevenlabs_credit(_eleven_key()))
    data = {"anthropic": anth, "openai": oai, "elevenlabs": el,
            "checked_at": datetime.now().strftime("%d.%m. %H:%M")}
    _AI_STATUS_CACHE["ts"] = now
    _AI_STATUS_CACHE["data"] = data
    return data

# ─────────────────────────────────────────────
# Scraping
# ─────────────────────────────────────────────
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "cs,en;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
}
SUBPAGE_HINTS = [
    "/contact", "/kontakt", "/about", "/o-nas",
    "/faq", "/informace", "/good-to-know", "/dobre-vedet",
    "/house-rules", "/domaci-rad", "/wifi",
    "/restaurant", "/restaurace", "/wellness", "/spa",
    "/services", "/sluzby", "/rooms", "/pokoje",
    "/facilities", "/events", "/gallery",
]

def extract_text(html: str, max_chars: int = 4000) -> str:
    """Extrahuje čistý text z HTML, agresivně ořezává nepotřebný obsah."""
    soup = BeautifulSoup(html, "html.parser")
    # Odstraň vše nepotřebné
    for tag in soup(["script", "style", "noscript", "header", "footer", "nav",
                     "meta", "link", "iframe", "img", "svg", "button", "form"]):
        tag.decompose()
    lines = [l.strip() for l in soup.get_text(separator="\n").splitlines() if l.strip()]
    # Odfiltruj příliš krátké řádky (menu položky, čísla stránek atd.)
    lines = [l for l in lines if len(l) > 3]
    # Odstraň duplicitní řádky
    seen = set()
    unique = []
    for l in lines:
        if l not in seen:
            seen.add(l)
            unique.append(l)
    return "\n".join(unique)[:max_chars]

async def fetch_page(client, url: str) -> Optional[str]:
    try:
        r = await client.get(url, timeout=20.0, follow_redirects=True)
        ct = r.headers.get("content-type", "").lower()
        head = (r.text or "")[:2000].lower()
        # Tolerantnější: přijmi i weby bez přesného text/html v content-type,
        # pokud tělo vypadá jako HTML dokument.
        if r.status_code == 200 and ("html" in ct or "<html" in head or "<!doctype html" in head):
            return r.text
    except Exception:
        pass
    return None

async def _google_places_block(client, main_html: str) -> Optional[str]:
    """#6 (2. 8. 2026): Google Places API (New) — legální doplňkový zdroj GBP dat.

    Aktivní jen s env GOOGLE_PLACES_API_KEY (bez klíče tiše přeskočí — vrací None).
    Volá se jednorázově při scrapingu hotelu (~0,4 Kč/dotaz). Vytahuje to, co na
    webu hotelu často NENÍ: telefon, hodnocení, otevíračky, parkování, platby, psi.
    """
    _key = (os.getenv("GOOGLE_PLACES_API_KEY") or "").strip()
    if not _key:
        return None
    # Název podniku z <title> hlavní stránky jako textový dotaz
    try:
        _t = BeautifulSoup(main_html, "html.parser").find("title")
        _query = (_t.get_text() if _t else "").strip()
    except Exception:
        _query = ""
    _query = re.sub(r"\s+", " ", _query)[:120]
    if len(_query) < 3:
        return None

    # 1) Text Search → place id
    _sr = await client.post(
        "https://places.googleapis.com/v1/places:searchText",
        json={"textQuery": _query, "maxResultCount": 1},
        headers={"X-Goog-Api-Key": _key,
                 "X-Goog-FieldMask": "places.id,places.displayName,places.formattedAddress"},
        timeout=15.0)
    if _sr.status_code != 200:
        logging.warning("Google Places searchText HTTP %s: %s", _sr.status_code, _sr.text[:200])
        return None
    _places = _sr.json().get("places") or []
    if not _places:
        return None
    _pid = _places[0].get("id")
    if not _pid:
        return None

    # 2) Place Details — checkInTime/checkOutTime jsou nová pole; při HTTP 400
    #    (nepodporovaná v dané verzi) zkus znovu bez nich.
    _base_fields = ("displayName,formattedAddress,internationalPhoneNumber,websiteUri,"
                    "rating,userRatingCount,regularOpeningHours.weekdayDescriptions,"
                    "parkingOptions,paymentOptions,allowsDogs")
    _d = None
    for _fields in (_base_fields + ",checkInTime,checkOutTime", _base_fields):
        _dr = await client.get(
            f"https://places.googleapis.com/v1/places/{_pid}",
            headers={"X-Goog-Api-Key": _key, "X-Goog-FieldMask": _fields},
            timeout=15.0)
        if _dr.status_code == 200:
            _d = _dr.json()
            break
        if _dr.status_code != 400:
            logging.warning("Google Places details HTTP %s: %s", _dr.status_code, _dr.text[:200])
            return None
    if not _d:
        return None

    def _fmt_time(_v):
        if isinstance(_v, dict):
            return f"{_v.get('hours', 0):02d}:{_v.get('minutes', 0):02d}"
        return str(_v)

    _out = []
    _dn = (_d.get("displayName") or {}).get("text")
    if _dn:
        _out.append(f"Nazev (Google): {_dn}")
    if _d.get("formattedAddress"):
        _out.append(f"Adresa: {_d['formattedAddress']}")
    if _d.get("internationalPhoneNumber"):
        _out.append(f"Telefon: {_d['internationalPhoneNumber']}")
    if _d.get("rating") is not None:
        _out.append(f"Hodnoceni Google: {_d['rating']}/5 ({_d.get('userRatingCount', 0)} recenzi)")
    if _d.get("checkInTime"):
        _out.append(f"Check-in: od {_fmt_time(_d['checkInTime'])}")
    if _d.get("checkOutTime"):
        _out.append(f"Check-out: do {_fmt_time(_d['checkOutTime'])}")
    _oh = (_d.get("regularOpeningHours") or {}).get("weekdayDescriptions") or []
    if _oh:
        _out.append("Oteviraci doba:\n" + "\n".join(_oh[:7]))
    _pk = _d.get("parkingOptions") or {}
    _pk_txt = [_lbl for _k, _lbl in (
        ("freeParkingLot", "vlastni parkoviste zdarma"),
        ("paidParkingLot", "vlastni parkoviste placene"),
        ("freeGarageParking", "garaz zdarma"),
        ("paidGarageParking", "garaz placena"),
        ("freeStreetParking", "parkovani na ulici zdarma"),
        ("paidStreetParking", "parkovani na ulici placene"),
        ("valetParking", "valet parking")) if _pk.get(_k)]
    if _pk_txt:
        _out.append("Parkovani: " + ", ".join(_pk_txt))
    _pay = _d.get("paymentOptions") or {}
    _pay_txt = [_lbl for _k, _lbl in (
        ("acceptsCreditCards", "platebni karty"),
        ("acceptsDebitCards", "debetni karty"),
        ("acceptsCashOnly", "POUZE hotovost"),
        ("acceptsNfc", "bezkontaktne/NFC")) if _pay.get(_k)]
    if _pay_txt:
        _out.append("Platby: " + ", ".join(_pay_txt))
    if _d.get("allowsDogs") is not None:
        _out.append("Psi povoleni: " + ("ano" if _d["allowsDogs"] else "ne"))

    if len(_out) < 2:
        return None
    return "=== GOOGLE BUSINESS PROFILE (Google Places API) ===\n" + "\n".join(_out)

async def scrape_hotel_data(url: str, api_key: str) -> dict:
    if not url.startswith("http"):
        url = "https://" + url

    async with httpx.AsyncClient(headers=HEADERS, timeout=20.0, follow_redirects=True) as client:
        # Zkus víc variant hlavní stránky — přehození www a http fallback (některé weby
        # jednu variantu blokují nebo přesměrovávají jinam).
        _p = urlparse(url)
        _alt = _p.netloc[4:] if _p.netloc.startswith("www.") else "www." + _p.netloc
        candidates = [url, f"{_p.scheme}://{_alt}{_p.path or ''}", f"http://{_p.netloc}{_p.path or ''}"]
        seen, main_html = set(), None
        for cu in candidates:
            if cu in seen:
                continue
            seen.add(cu)
            main_html = await fetch_page(client, cu)
            if main_html:
                url = cu
                break
        if not main_html:
            raise ValueError(f"Nepodařilo se stáhnout {url} – web možná blokuje boty, běží jen v JavaScriptu, nebo je nedostupný")

        parsed = urlparse(url)
        base = f"{parsed.scheme}://{parsed.netloc}"

        # Hlavní stránka – max 4000 znaků
        main_text = extract_text(main_html, 4000)
        pages_text = [f"=== HLAVNI STRANKA ===\n{main_text}"]

        # Podstránky – zkusíme jen 5, každá max 1500 znaků
        # Hotel může žít v podadresáři (řetězce: orea.cz/hotel-concertino) → hinty zkoušej
        # NEJDŘÍV vůči plné cestě, pak vůči kořeni domény. (Zjištěno 2. 8. 2026 na Concertinu:
        # /wellness mířilo na orea.cz/wellness místo orea.cz/hotel-concertino/wellness.)
        path_base = url if url.endswith("/") else url + "/"
        _KEY_HINTS = ("restaur", "wellness", "spa", "faq", "informace", "good-to-know", "dobre")
        async def try_sub(hint):
            # Klíčové stránky (restaurace/wellness/faq) mají vyšší limit — otevíračky bývají až na konci
            limit = 3000 if any(k in hint for k in _KEY_HINTS) else 1500
            for sub_url in (urljoin(path_base, hint.lstrip("/")), urljoin(base, hint)):
                html = await fetch_page(client, sub_url)
                if html:
                    t = extract_text(html, limit)
                    if len(t) > 100:  # ignoruj prázdné stránky
                        return f"=== {hint.upper()} ===\n{t}"
            return None

        results = await asyncio.gather(*[try_sub(h) for h in SUBPAGE_HINTS[:8]])
        pages_text += [r for r in results if r]

        # #3 (2. 8. 2026): crawl REÁLNÝCH odkazů z menu hlavní stránky — slepé hinty
        # nestačí (weby mají /restaurace, /dining, /gastronomie…). Same-site, stejný
        # prefix cesty (hotel v podadresáři řetězce), priorita dle klíčových slov, max 6.
        try:
            _KEYWORDS = ("restaur", "menu", "jidel", "gastro", "dining", "wellness", "spa", "saun",
                         "kontakt", "contact", "faq", "info", "pokoj", "room", "ubytov", "accommod",
                         "cenik", "price", "sluzb", "service", "snidan", "breakfast", "parkov", "parking")
            _soup_nav = BeautifulSoup(main_html, "html.parser")
            _hotel_prefix = parsed.path.rstrip("/")
            _seen_l, _cands = set(), []
            for _a in _soup_nav.find_all("a", href=True):
                _href = (_a["href"] or "").strip()
                if not _href or _href.startswith(("#", "mailto:", "tel:", "javascript:")):
                    continue
                _abs = urljoin(path_base, _href)
                _p2 = urlparse(_abs)
                if _p2.netloc != parsed.netloc:
                    continue
                if _hotel_prefix and not _p2.path.startswith(_hotel_prefix):
                    continue
                if _p2.path.rstrip("/") in ("", parsed.path.rstrip("/")):
                    continue
                if any(_p2.path.lower().endswith(_e) for _e in (".pdf", ".jpg", ".jpeg", ".png", ".webp", ".zip", ".doc", ".docx", ".xml")):
                    continue
                _clean = f"{_p2.scheme}://{_p2.netloc}{_p2.path}"
                if _clean in _seen_l:
                    continue
                _seen_l.add(_clean)
                _txt = (_a.get_text() or "").strip().lower()
                _score = sum(1 for _k in _KEYWORDS if _k in _p2.path.lower() or _k in _txt)
                _cands.append((_score, _clean))
            _cands.sort(key=lambda x: -x[0])
            _menu_urls = [u for _sc, u in _cands if _sc > 0][:6] or [u for _sc, u in _cands][:3]

            async def _try_link(u):
                html = await fetch_page(client, u)
                if html:
                    t = extract_text(html, 2500)
                    if len(t) > 100:
                        return f"=== {urlparse(u).path.upper() or u} ===\n{t}"
                return None
            if _menu_urls:
                _res2 = await asyncio.gather(*[_try_link(u) for u in _menu_urls])
                pages_text += [r for r in _res2 if r]
        except Exception as _e:
            logging.warning("Crawl odkazů z menu selhal: %s", _e)

        # #6 (2. 8. 2026): Google Places API (New) jako doplňkový zdroj GBP dat
        # (telefon, hodnocení, otevíračky, parkování, platby, psi).
        #
        # ⛔ VYPNUTO 26. 9. 2026 — porušovalo to podmínky Google Maps Platform.
        # Places API policies: „You must not pre-fetch, cache, or store Places API
        # content beyond the allowed exceptions" — a jediná výjimka je place ID
        # (to se držet smí neomezeně). My jsme si vytažená pole ukládali NATRVALO
        # do profilu hotelu a do promptu Alexe, a navíc bez povinné atribuce
        # „Google Maps", protože Alex je vysloví jako vlastní vědomost.
        # Riziko bylo smluvní (Google může zrušit přístup ke klíči), ne GDPR.
        # Vypnuto tady v kódu schválně, ne jen smazáním env proměnné — aby to
        # nezáviselo na tom, jestli `GOOGLE_PLACES_API_KEY` v Railway zůstane.
        #
        # Funkce `_google_places_block()` zůstává i s tímhle voláním pro případ,
        # že se obohacení předělá na model „návrh k potvrzení hoteliérem":
        # data se nabídnou v portálu, uloží se teprve to, co hoteliér potvrdí —
        # tím padá cachování i atribuce. Do té doby to nezapínat.
        _PLACES_ENRICHMENT_ENABLED = False
        if _PLACES_ENRICHMENT_ENABLED:
            try:
                _gp = await _google_places_block(client, main_html)
                if _gp:
                    pages_text.append(_gp)
            except Exception as _e:
                logging.warning("Google Places enrichment selhal: %s", _e)

        # FIX 2: strukturovaná data (JSON-LD, schema.org) — přesně to, co čte Google.
        # Hotelové weby v nich často mají check-in/out, telefon, adresu, otevíračky.
        try:
            _soup_ld = BeautifulSoup(main_html, "html.parser")
            _lds = []
            for _tag in _soup_ld.find_all("script", type="application/ld+json"):
                _raw = (_tag.string or "").strip()
                if _raw and len(_raw) > 20:
                    _lds.append(_raw[:2000])
            if _lds:
                pages_text.append("=== STRUKTUROVANA DATA WEBU (JSON-LD / schema.org) ===\n" + "\n".join(_lds[:3]))
        except Exception:
            pass

    # Celkový limit znaků – Haiku zvládne víc, lepší pokrytí praktických info (WiFi, FAQ, pravidla)
    combined = "\n\n".join(pages_text)[:16000]

    # Systémový prompt zvlášť, user message jen s textem
    system_prompt = """Jsi expert na extrakci dat z hotelových webů.
Vždy odpovídáš POUZE validním JSON objektem, bez jakéhokoliv textu před nebo za ním.
Pokud informaci nenajdeš, použij null. Nikdy nevymýšlej data."""

    user_prompt = f"""Extrahuj informace o hotelu z tohoto textu webu a vrať JSON:

{{
  "name": "název hotelu",
  "url": "{url}",
  "description": "popis 2-3 věty v češtině",
  "address": "adresa nebo null",
  "phone": "telefon nebo null",
  "email": "email nebo null",
  "bed_count": číslo_nebo_null,
  "room_count": číslo_nebo_null,
  "checkin_time": "14:00 nebo null",
  "checkout_time": "11:00 nebo null",
  "breakfast_hours": "hodiny nebo null",
  "lunch_hours": "hodiny nebo null",
  "dinner_hours": "hodiny nebo null",
  "amenities": ["seznam vybaveni"],
  "nearby_places": ["mista v okoli"],
  "languages": ["jazyky webu"],
  "restaurant_name": "nazev nebo null",
  "wellness_info": "info nebo null",
  "parking_info": "info nebo null",
  "parking_fee": "cena parkovani (napr. 200 Kc/noc) nebo null",
  "wifi_name": "nazev WiFi site / SSID pokud je uveden, jinak null",
  "wifi_password": "heslo WiFi pouze pokud je verejne uvedeno na webu, jinak null",
  "pet_policy": "pravidla pro mazlicky / domaci zvirata nebo null",
  "pet_fee": "poplatek za mazlicka (napr. 250 Kc/noc) nebo null",
  "tourist_tax": "mistni/turisticky poplatek (napr. 21 Kc/os/noc) nebo null",
  "payment_methods": "prijimane platby (karty, hotovost, meny) nebo null",
  "staff_languages": "jazyky personalu/recepce nebo null",
  "star_rating": číslo_nebo_null,
  "country": "ISO kod zeme napr CZ SK AT DE FR IT HR nebo null",
  "continent": "Europe/Asia/America/Africa/Oceania nebo null",
  "extra_info": "ostatni info nebo null"
}}

TEXT WEBU ({url}):
{combined}"""

    async with httpx.AsyncClient() as client:
        r = await client.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": "claude-haiku-4-5-20251001",
                "max_tokens": 1500,
                "system": system_prompt,
                "messages": [{"role": "user", "content": user_prompt}],
            },
            timeout=90.0,
        )

        # Detailní error handling
        if r.status_code == 401:
            raise ValueError("Neplatný API klíč – zkontroluj Nastavení")
        if r.status_code == 429:
            raise ValueError("Překročen limit API – počkej chvíli a zkus znovu")
        if r.status_code == 400:
            err_detail = ""
            try:
                err_detail = r.json().get("error", {}).get("message", "")
            except Exception:
                pass
            raise ValueError(f"Chyba požadavku na Claude API: {err_detail or r.text[:200]}")
        if r.status_code != 200:
            raise ValueError(f"Claude API vrátilo chybu {r.status_code}: {r.text[:200]}")

        data = r.json()

    raw = data["content"][0]["text"].strip()
    # Odstraň případné markdown backticky
    raw = re.sub(r"^```(?:json)?\s*", "", raw)
    raw = re.sub(r"\s*```$", "", raw)

    match = re.search(r"\{[\s\S]*\}", raw)
    if not match:
        raise ValueError(f"Claude nevrátil JSON. Odpověď: {raw[:200]}")

    result = json.loads(match.group())
    result["source_url"] = url
    result["scraped_pages"] = [url]
    return result

@app.post("/api/scrape")
async def scrape_endpoint(req: ScrapeRequest):
    settings = db_get_settings()
    api_key = settings.get("anthropic_api_key", "")
    if not api_key:
        raise HTTPException(400, "Anthropic API klíč není nastaven. Jdi do Nastavení.")
    try:
        result = await scrape_hotel_data(req.url, api_key)
        return {"status": "ok", "data": result}
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(500, str(e))

_RESCRAPE_PROTECTED = {
    "id", "created_at", "qr_code_id", "hotel_token", "registered_bed_count",
    "subscription_active", "subscription_start", "subscription_period_end",
    "stripe_customer_id", "stripe_subscription_id", "ico", "dic", "billing_name",
}

@app.post("/api/hotels/{hotel_id}/rescrape")
async def rescrape_hotel(hotel_id: str):
    """Znovu stáhne data z webu hotelu a doplní POUZE prázdná pole (nepřepisuje ruční úpravy)."""
    settings = db_get_settings()
    api_key = settings.get("anthropic_api_key", "")
    if not api_key:
        raise HTTPException(400, "Anthropic API klíč není nastaven.")
    db = db_load()
    hotel = db["hotels"].get(hotel_id)
    if not hotel:
        raise HTTPException(404, "Hotel nenalezen")
    url = hotel.get("url") or hotel.get("source_url")
    if not url:
        raise HTTPException(400, "Hotel nemá uvedený web (URL)")
    try:
        scraped = await scrape_hotel_data(url, api_key)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(500, str(e))
    filled = []
    for k, v in (scraped or {}).items():
        if k in _RESCRAPE_PROTECTED:
            continue
        if v in (None, "", [], {}):
            continue
        if not hotel.get(k):  # doplň jen prázdné — ruční data zůstávají
            hotel[k] = v
            filled.append(k)
    hotel["updated_at"] = datetime.utcnow().isoformat()
    hotel["last_rescrape_at"] = datetime.utcnow().isoformat()
    if not _scrape_result_is_empty(scraped):
        hotel["scraping_done"] = True
        for k in ("scraping_failed_at", "scraping_error", "scraping_fail_notified"):
            hotel.pop(k, None)
    db["hotels"][hotel_id] = hotel
    db_save(db)
    return {"status": "ok", "filled_fields": filled, "filled_count": len(filled)}

# ─────────────────────────────────────────────
# Hotely – CRUD
# ─────────────────────────────────────────────
@app.post("/api/hotels")
def create_hotel(data: HotelData):
    db = db_load()
    hid = str(uuid.uuid4())
    now = datetime.utcnow().isoformat()
    hotel_token = str(uuid.uuid4()).replace("-", "")
    hotel = {
        "id": hid,
        "created_at": now,
        "updated_at": now,
        "qr_code_id": str(uuid.uuid4()),
        "hotel_token": hotel_token,
        "subscription_active": False,
        **data.model_dump(exclude_none=True),
    }
    _ensure_slug(db, hid, hotel)  # čitelná guest URL /h/{slug}
    db["hotels"][hid] = hotel
    db_save(db)
    return {"status": "ok", "hotel": hotel}


# ─────────────────────────────────────────────
# Hotelový portál – token autentizace
# ─────────────────────────────────────────────
def find_hotel_by_token(token: str):
    db = db_load()
    for h in db["hotels"].values():
        if h.get("hotel_token") == token:
            return h
    return None

# JEDINÝ zdroj pravdy pro vyplněnost profilu (2. 8. 2026 — dřív existovaly DVĚ různé
# definice → portál ukazoval 96 % v banneru a 90 % v analytice. Sjednoceno na seznam
# z banneru, protože přesně tahle pole hotel v portálu vidí a vyplňuje.)
# Pozn.: nová pole (parking_fee, pet_fee, tourist_tax, payment_methods, staff_languages)
# záměrně NEJSOU ve skóre — nezměnit skóre stávajících hotelů (remindery).
_PROFILE_REQUIRED = [
    ("name", "Název hotelu"),
    ("address", "Adresa"),
    ("phone", "Telefon"),
    ("email", "E-mail"),
    ("bed_count", "Počet lůžek"),
    ("checkin_time", "Check-in čas"),
    ("checkout_time", "Check-out čas"),
    ("description", "Popis hotelu"),
    ("wifi_name", "WiFi síť"),
    ("wifi_password", "WiFi heslo"),
]
_PROFILE_BONUS = [
    ("breakfast_hours", "Hodiny snídaně"),
    ("dinner_hours", "Hodiny večeře"),
    ("restaurant_name", "Název restaurace"),
    ("parking_info", "Parkování"),
    ("wellness_info", "Wellness/Spa"),
    ("whatsapp_number", "WhatsApp"),
    ("nearby_places", "Místa v okolí"),
    ("amenities", "Vybavení"),
    ("pet_policy", "Pravidla pro mazlíčky"),
]

@app.get("/api/hotels/{hotel_id}/completeness")
def hotel_completeness(hotel_id: str):
    """Vrátí skóre vyplněnosti profilu hotelu."""
    db = db_load()
    h = db["hotels"].get(hotel_id)
    if not h:
        raise HTTPException(404, "Hotel nenalezen")

    filled_req = sum(1 for k, _ in _PROFILE_REQUIRED if h.get(k))
    filled_bon = sum(1 for k, _ in _PROFILE_BONUS if h.get(k))

    req_score = round((filled_req / len(_PROFILE_REQUIRED)) * 80)
    bon_score = round((filled_bon / len(_PROFILE_BONUS)) * 20)
    total = req_score + bon_score

    missing_req = [label for k, label in _PROFILE_REQUIRED if not h.get(k)]
    missing_bon = [label for k, label in _PROFILE_BONUS if not h.get(k)]

    return {
        "score": total,
        "required_score": req_score,
        "bonus_score": bon_score,
        "filled_required": filled_req,
        "total_required": len(_PROFILE_REQUIRED),
        "filled_bonus": filled_bon,
        "total_bonus": len(_PROFILE_BONUS),
        "missing": missing_req + missing_bon,
        "missing_required": missing_req,
        "missing_bonus": missing_bon,
    }

@app.get("/api/hotel-portal/group")
def hotel_portal_group(token: str):
    """Skupinový přehled pro vlastníka více hotelů (rozhodnutí Martina 1. 8. 2026).
    Skupina = hotely se STEJNÝM registračním e-mailem. Vrací seznam jen když jsou
    aspoň 2 (jinak prázdno — jednotlivé hotely sekci nevidí). Tokeny sourozenců smí
    vidět: držitel tokenu jednoho hotelu vlastníka = vlastník (stejný e-mail)."""
    h = find_hotel_by_token(token)
    if not h:
        raise HTTPException(403, "Neplatný přístupový token")
    email = (h.get("registration_email") or h.get("email") or "").lower().strip()
    # DEMO hotel do skupiny nepatří (uživatel 11. 10. 2026: „proč je demo pod skupinou hotelů Apaleo?") —
    # sdílí náš registrační e-mail s testovacími Apaleo hotely, ale je to ukázka, ne součást řetězce.
    _is_demo = lambda x: bool(x.get("is_demo")) or (x.get("name") or "").strip().upper().startswith("DEMO")
    if not email or _is_demo(h):
        return {"status": "ok", "hotels": []}
    db = db_load()
    out = []
    # „Duch" = nikdy neplacená opuštěná landing registrace (ještě před 48h auto-archivací).
    # Skrýt hned, ať vlastníkovi nekazí seznam. Stejná podmínka jako ve Fix 1, bez kontroly
    # stáří. Aktivní / kdy placené nebo s trialem zůstávají vidět.
    _is_ghost = lambda x: (not x.get("subscription_active")
                           and not x.get("stripe_subscription_id")
                           and not x.get("trial_used")
                           and x.get("origin_source") == "landing_page")
    for hid, hh in db["hotels"].items():
        he = (hh.get("registration_email") or hh.get("email") or "").lower().strip()
        if he != email or hh.get("archived") or _is_demo(hh) or _is_ghost(hh):
            continue
        a = (db.get("analytics", {}) or {}).get(hid, {}) or {}
        try:
            comp_score = hotel_profile_completeness(hh).get("score", 0)
        except Exception:
            comp_score = 0
        out.append({"id": hid, "name": hh.get("name", ""),
                    "property": hh.get("pms_property_id") or "",
                    "active": bool(hh.get("subscription_active")),
                    "beds": int(hh.get("bed_count") or 0),
                    "questions_total": int(a.get("total", 0)),
                    "completeness": comp_score,
                    "pms_fail": int(hh.get("pms_fail_count") or 0) >= 3,
                    "token": hh.get("hotel_token", ""),
                    "is_current": hid == h.get("id")})
    out.sort(key=lambda x: (not x["is_current"], x["name"].lower()))
    return {"status": "ok", "hotels": out if len(out) > 1 else []}

@app.get("/api/hotel-portal/completeness")
def portal_completeness(token: str):
    """Vrátí skóre vyplněnosti profilu pro hotel portál."""
    h = find_hotel_by_token(token)
    if not h:
        raise HTTPException(403, "Neplatny token")
    return hotel_completeness(h["id"])

@app.get("/api/hotel-portal/me")
def hotel_portal_me(token: str):
    h = find_hotel_by_token(token)
    if not h:
        raise HTTPException(403, "Neplatny pristupovy token")
    safe = {k: v for k, v in h.items() if k not in (
        "hotel_token", "pms_client_secret", "pms_refresh_token", "pms_oauth_state", "pms_oauth_state_at")}
    # Zápis do rezervace: hotel připojený starým souhlasem (bez reservations.manage) musí
    # souhlas udělit znovu — scope neplatí zpětně. Dokud je gate vypnutý, je to vždy False,
    # takže portál dnes nic nového neukazuje.
    safe["pms_needs_reconsent"] = bool(h.get("pms_type")) and _APALEO_REQUEST_WRITE_SCOPE and not _apaleo_has_write_scope(h)
    safe["pms_write_available"] = _APALEO_REQUEST_WRITE_SCOPE   # gate zápisu (staging) → portál ukáže sekci Objednávky
    return {"status": "ok", "hotel": safe}

@app.get("/api/hotel-portal/pms-services")
async def hotel_portal_pms_services(token: str):
    """Katalog služeb z Apalea pro allowlist v portálu + měna hotelu. Zdroj: celý katalog
    property přes nabídky (offers.read, cache 1 h) sjednocený se službami, které Alex
    viděl u propojených pobytů (pms_services_seen). Bez PMS prázdné."""
    h = find_hotel_by_token(token)
    if not h:
        raise HTTPException(403, "Neplatny pristupovy token")
    services, currency = {}, ""
    for k, v in (h.get("pms_services_seen") or {}).items():
        services[k] = {"id": k, **(v if isinstance(v, dict) else {"name": str(v)})}
        currency = currency or (v.get("currency") if isinstance(v, dict) else "") or ""
    if h.get("pms_type") and h.get("pms_property_id"):
        try:
            db = db_load()
            hid = next((k for k, v in db["hotels"].items() if v.get("hotel_token") == token), None)
            _ph = _pms_hotel_ctx(h, db_get_settings(), db)
            cat = await pms_layer.apaleo_service_catalogue(_ph) or {}
            for s in cat.get("services") or []:
                services[s["id"]] = {**services.get(s["id"], {}), **s}
            currency = cat.get("currency") or currency
            if hid:
                _persist_rotated_refresh_token(hid, _ph)
        except Exception as e:
            logging.warning("Katalog služeb z Apalea selhal: %s", e)
    return {"status": "ok", "currency": currency,
            "services": sorted(services.values(), key=lambda s: str(s.get("name") or s["id"]).lower())}

class HotelPortalUpdate(BaseModel):
    description: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    phone2: Optional[str] = None
    pms_property_id: Optional[str] = None   # kód property v PMS (hotel ho smí nastavit sám; credentials NE)
    nav_pool: Optional[str] = None
    nav_wellness: Optional[str] = None
    nav_fitness: Optional[str] = None
    nav_restaurant: Optional[str] = None
    nav_bar: Optional[str] = None
    nav_parking: Optional[str] = None
    nav_arrival: Optional[str] = None
    nav_elevator: Optional[str] = None
    nav_conference: Optional[str] = None
    nav_other: Optional[str] = None
    nav_custom: Optional[list] = None
    whatsapp_number: Optional[str] = None
    whatsapp_wellness: Optional[str] = None
    whatsapp_restaurant: Optional[str] = None
    whatsapp_sport: Optional[str] = None
    checkin_time: Optional[str] = None
    checkout_time: Optional[str] = None
    breakfast_hours: Optional[str] = None
    lunch_hours: Optional[str] = None
    dinner_hours: Optional[str] = None
    restaurant_name: Optional[str] = None
    wellness_info: Optional[str] = None
    wifi_name: Optional[str] = None
    wifi_password: Optional[str] = None
    parking_info: Optional[str] = None
    amenities: Optional[List[str]] = None
    nearby_places: Optional[List[str]] = None
    hidden_gems: Optional[List[str]] = None
    extra_info: Optional[str] = None
    active_offer: Optional[str] = None
    bed_count: Optional[int] = None
    room_count: Optional[int] = None
    star_rating: Optional[int] = None
    address: Optional[str] = None
    country: Optional[str] = None
    menu_urls: Optional[List[str]] = None
    custom_fields: Optional[List[dict]] = None

# ── Zápis do rezervace: nastavení per hotel (rozhodnutí 9. 10. 2026) ──────────────────
# Výchozí stav = VYPNUTO (pravidlo 1). Hoteliér zapíná v portálu; bez PMS má smysl jen
# režim "request" (objednávka jde na recepci, hotel ji zadá sám — rozhodnutí č. 5).
_WRITE_DEFAULTS = {
    "pms_write_services": False,     # smí Alex přidávat služby na účet pokoje
    "pms_write_extension": False,    # smí Alex prodlužovat pobyt
    "pms_write_mode": "auto",        # "auto" = zapsat do PMS po potvrzení hostem | "request" = jen poslat recepci
    "pms_write_allowlist": [],       # serviceId z Apalea, které smí Alex nabízet (pravidlo 3); [] = nic
    # Cenový strop na objednávku (pms_write_cap) a e-mailový kód nad ním ZRUŠENY (uživatel 11. 10. 2026:
    # „zrušme tedy ten limit a kód emailem"). Ochrana = vypínače, allowlist služeb, potvrzení hosta
    # tlačítkem a ověřený pobyt. Uložená hodnota pms_write_cap u starších hotelů se ignoruje.
    "pms_write_notify_email": "",    # kam hlásit požadavky a selhání; prázdné = e-mail hotelu
    # Úspěšný zápis do Apalea recepce vidí v Apaleu — e-mail navíc jen když hotel chce
    # (uživatel 11. 10.: „pokud je hotel napojen na Apaleo, nemusí chodit žádný e-mail").
    "pms_write_notify_always": False,
    # Hotely BEZ PMS (rozhodnutí č. 5): vlastní seznam věcí k objednání — Alex je nabídne
    # a po potvrzení pošle požadavek recepci (nic se nikam nezapisuje, hotel zadá sám).
    # [{id, name, price, currency, unit: "person"|"room"|"flat"}]
    "pms_write_items": [],
    # Zrušení objednané služby z chatu je možné do této hodiny DNE PŘED službou (uživatel 11. 10. 2026:
    # „je tam nějaká logika, kdy to ještě cancel jde a kdy ne?"); potom jen přes recepci. Platí pro Apaleo i bez PMS.
    "pms_write_cancel_hour": 20,
}
_ITEM_UNITS = ("person_day", "person", "room", "flat", "person_once")

_COUNTRY_TZ = {"GB": "Europe/London", "IE": "Europe/Dublin", "PT": "Europe/Lisbon", "FI": "Europe/Helsinki", "GR": "Europe/Athens",
               "RO": "Europe/Bucharest", "BG": "Europe/Sofia", "EE": "Europe/Tallinn", "LV": "Europe/Riga", "LT": "Europe/Vilnius",
               "UA": "Europe/Kyiv", "TR": "Europe/Istanbul", "US": "America/New_York", "AE": "Asia/Dubai", "JP": "Asia/Tokyo"}

def _hotel_now(h: dict):
    """Místní čas hotelu (podle země; výchozí střední Evropa)."""
    from zoneinfo import ZoneInfo
    tz = _COUNTRY_TZ.get((h.get("country") or "").strip().upper(), "Europe/Prague")
    try:
        return datetime.now(ZoneInfo(tz))
    except Exception:
        return datetime.now(ZoneInfo("Europe/Prague"))

def _cancel_allowed(h: dict, dates: list, hour: int):
    """(smí se zrušit z chatu?, text termínu). Termín = `hour`:00 dne před PRVNÍM dnem služby
    (hour 24 = do půlnoci před službou). Bez známého data služby se zrušit smí (rozhodne recepce)."""
    ds = sorted(d for d in (dates or []) if d)
    if not ds:
        return True, ""
    from datetime import date as _d, timedelta as _td
    try:
        first = _d.fromisoformat(ds[0][:10])
    except Exception:
        return True, ""
    hour = max(0, min(24, int(hour if hour is not None else 20)))
    now = _hotel_now(h)
    dl_day = first - _td(days=1)
    deadline = datetime(dl_day.year, dl_day.month, dl_day.day, tzinfo=now.tzinfo) + _td(hours=hour)
    txt = f"{hour % 24:02d}:00 ({dl_day.day}. {dl_day.month})" if hour < 24 else f"24:00 ({dl_day.day}. {dl_day.month})"
    return now < deadline, txt

# Jak se položka počítá na kartě hosta (uživatel 11. 10. 2026: „proč je u snídaně počet nocí?
# pracuj s těmi jednotkami inteligentně"):
#   person_day  = za osobu a den   (snídaně, polopenze)  → osoby × dny
#   person      = za osobu a noc   (přistýlka)           → osoby × noci; jídlo i tady = dny
#   room        = za pokoj a noc   (parkování, mazlíček) → noci
#   flat        = jednorázově      (pozdní odjezd)       → nic, jen čas/poznámka
#   person_once = za osobu, jednou (masáž, vstupenka)    → osoby + čas
_MEAL_WORDS = ("breakfast", "snídan", "snidan", "frühstück", "fruhstuck", "colazione", "desayuno", "śniadan", "ontbijt",
               "dinner", "večeř", "vecer", "polopenz", "half board", "halbpension", "abendessen", "lunch", "oběd", "obed",
               "plná penze", "full board", "vollpension")

# Parkování se platí za auto a noc. „Za pokoj a noc“ je jen vnitřní jednotka výpočtu — hostovi se slovo
# „pokoj“ u ceny parkování říkat nesmí (připomínka z 29. 11. 2026: „600 Kč za noc a pokoj“).
# Popisek slovo pokoj záměrně vůbec neobsahuje: se zákazem „NEVER say per room“ Alex občas hostovi
# napsala „platí se za vůz, ne za pokoj“ (Durek 29. 11. 2026).
_PARKING_UNIT_LBL = "per car per night"

def _is_parking_item(name) -> bool:
    n = str(name or "").lower()
    return any(w in n for w in ("parking", "parkov", "parkplatz", "garage", "garáž", "garaz"))

def _item_qty(it: dict) -> dict:
    """Co host na kartě nastavuje: osoby (can_count), násobitel dnů/nocí (can_nights + qty_label)
    a jestli má smysl ptát se na čas (time_hint). Jídlo se počítá na DNY, i když hotel zvolil
    „za osobu a noc" — snídaně se nejí v noci."""
    unit = it.get("unit") or "flat"
    meal = any(w in (it.get("name") or "").lower() for w in _MEAL_WORDS)
    if unit == "person_day":
        return {"can_count": True, "can_nights": True, "qty_label": "days", "time_hint": False}
    if unit == "person":
        return {"can_count": True, "can_nights": True, "qty_label": "days" if meal else "nights", "time_hint": False}
    if unit == "room":
        return {"can_count": False, "can_nights": True, "qty_label": "days" if meal else "nights", "time_hint": False}
    if unit == "person_once":
        return {"can_count": True, "can_nights": False, "qty_label": None, "time_hint": True}
    return {"can_count": False, "can_nights": False, "qty_label": None, "time_hint": True}

def _normalize_items(v) -> list:
    out, seen = [], set()
    for it in (v if isinstance(v, list) else [])[:30]:
        if not isinstance(it, dict):
            continue
        name = str(it.get("name") or "").strip()[:60]
        if not name:
            continue
        try:
            price = round(float(str(it.get("price") or 0).replace(",", ".")), 2)
        except (TypeError, ValueError):
            price = 0.0
        unit = it.get("unit") if it.get("unit") in _ITEM_UNITS else "flat"
        cur = str(it.get("currency") or "").strip().upper()[:3]
        iid = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "item"
        if iid in seen:
            iid = f"{iid}-{len(out)+1}"
        seen.add(iid)
        out.append({"id": iid, "name": name, "price": max(0.0, price), "currency": cur, "unit": unit})
    return out

def _normalize_write_settings(data: dict):
    """Vrátí normalizovanou podmnožinu polí pms_write_* z requestu, nebo None, když tam žádné
    není. Neplatná hodnota → výchozí (bezpečnější) hodnota, nikdy výjimka — portál nesmí
    spadnout kvůli překlepu ve stropu."""
    keys = [k for k in _WRITE_DEFAULTS if k in data]
    if not keys:
        return None
    out = {}
    for k in keys:
        v = data.get(k)
        if k in ("pms_write_services", "pms_write_extension", "pms_write_notify_always"):
            out[k] = v is True or str(v).strip().lower() in ("1", "true", "ano", "yes", "on")
        elif k == "pms_write_mode":
            out[k] = v if v in ("auto", "request") else "request"
        elif k == "pms_write_allowlist":
            out[k] = sorted({str(x).strip() for x in (v if isinstance(v, list) else []) if str(x).strip()})[:200]
        elif k == "pms_write_cancel_hour":
            try:
                hr = int(float(str(v).replace(",", ".")))
                out[k] = hr if 0 <= hr <= 24 else _WRITE_DEFAULTS[k]
            except (TypeError, ValueError):
                out[k] = _WRITE_DEFAULTS[k]
        elif k == "pms_write_notify_email":
            s = str(v or "").strip()
            out[k] = s if (s == "" or ("@" in s and "." in s.split("@")[-1] and len(s) <= 254)) else ""
        elif k == "pms_write_items":
            out[k] = _normalize_items(v)
    return out

def _write_settings(h: dict) -> dict:
    """Efektivní nastavení zápisu hotelu (výchozí + uložené)."""
    return {**_WRITE_DEFAULTS, **{k: h[k] for k in _WRITE_DEFAULTS if k in h}}

_PORTAL_PROTECTED = {
    "id", "hotel_token", "created_at", "qr_code_id", "registered_bed_count",
    "subscription_active", "subscription_start", "subscription_period_end",
    "subscription_paid_beds", "stripe_customer_id", "stripe_subscription_id",
    "acquired_by", "referral_code", "acquired_at", "trial_used", "trial_start",
    "is_free",
    "ai_assistants_on", "ai_assistants_off",   # napojení pro AI asistenty zapíná jen hlavní správce
    "learned_answers",   # mění se jen přes /api/hotel-portal/learn* (čištění textu, strop počtu)
}

@app.patch("/api/hotel-portal/update")
def hotel_portal_update(token: str, data: dict = Body(default={})):
    h = find_hotel_by_token(token)
    if not h:
        raise HTTPException(403, "Neplatny pristupovy token")
    db = db_load()
    # Přijmi libovolná pole hotelu (kromě chráněných) — ať se uloží vše z portálu
    update_data = {k: v for k, v in (data or {}).items() if k not in _PORTAL_PROTECTED}
    # Zpětná kompatibilita: odvoď restaurant_name / nav_restaurant / menu_urls z restaurants[]
    if "restaurants" in update_data:
        rests = update_data.get("restaurants") or []
        update_data["restaurant_name"] = ((rests[0].get("name") if rests else "") or None)
        update_data["nav_restaurant"] = ((rests[0].get("directions") if rests else "") or None)
        menus = [m.get("url") for r in rests for m in (r.get("menus") or []) if m.get("url")]
        update_data["menu_urls"] = menus or None
    # Mazlíčci: hlavní formulář dřív ukládal „pets_policy", průvodce a správa „pet_policy" (Alex četla
    # jen to druhé). Formulář teď posílá „pet_policy"; staré pole se vyprázdní, ať nezůstane viset.
    if "pet_policy" in update_data and "pets_policy" not in update_data:
        update_data["pets_policy"] = None
    current = db["hotels"][h["id"]]
    # Nastavení zápisu do rezervace (APALEO_ZAPIS_DO_REZERVACE_NAVRH.md, pravidla 1–4):
    # portál posílá libovolná pole, ale tahle rozhodují o tom, co smí Alex objednat na účet
    # hosta — špatná hodnota (strop jako text, neznámý režim) by potichu vypnula pojistku,
    # proto se normalizují tady a ne až při čtení.
    _wr = _normalize_write_settings(update_data)
    if _wr is not None:
        update_data.update(_wr)
    # Nastavení přehledu úspor (minuty na dotaz, hodinový náklad, provoz recepce) — neplatné = výchozí
    _st = analytics_view.normalize_settings(update_data)
    if _st is not None:
        update_data.update(_st)
    # Místa k parkování: rozměry na centimetry, čisté texty, strop počtu (jdou do promptu Alex)
    _pk = parking.normalize(update_data)
    if _pk is not None:
        update_data.update(_pk)
    # Další kontakty: čisté texty, platné číslo / adresa, strop počtu (jdou do promptu Alex)
    _ct = contacts.normalize(update_data)
    if _ct is not None:
        update_data.update(_ct)
    # Helpdesk zapíná hotel sám — hodnota jde hostovi i do promptu, proto jen čisté ano/ne
    if "helpdesk_enabled" in update_data:
        _hv = update_data.get("helpdesk_enabled")
        update_data["helpdesk_enabled"] = _hv is True or str(_hv).strip().lower() in ("1", "true", "ano", "yes", "on")
    # Doporučené firmy: čisté texty, strop počtu, čas potvrzení „doporučujeme z vlastní vůle"
    _pt = partners.normalize(update_data)
    if _pt is not None:
        update_data.update(_pt)
    # Při prvním nastavení lůžek u aktivního předplatného ulož jako zaplacená lůžka
    new_beds = update_data.get("bed_count")
    paid_beds = current.get("subscription_paid_beds", 0)
    if current.get("subscription_active") and new_beds and not paid_beds:
        update_data["subscription_paid_beds"] = new_beds
    db["hotels"][h["id"]].update({
        **update_data,
        "updated_at": datetime.utcnow().isoformat(),
        "portal_last_edit": datetime.utcnow().isoformat(),
    })
    db_save(db)
    safe = {k: v for k, v in db["hotels"][h["id"]].items() if k != "hotel_token"}
    return {"status": "ok", "hotel": safe}

@app.post("/api/hotel-portal/cancel")
def hotel_portal_cancel(token: str):
    h = find_hotel_by_token(token)
    if not h:
        raise HTTPException(403, "Neplatny token")
    db = db_load()
    now = datetime.utcnow()
    # Zrušení platí od konce aktuálního placeného období — NEDEAKTIVUJEME OKAMŽITĚ
    # Služba běží do subscription_period_end, poté se automaticky deaktivuje
    db["hotels"][h["id"]]["subscription_cancel_requested"] = True
    db["hotels"][h["id"]]["subscription_cancel_requested_at"] = now.isoformat()
    db["hotels"][h["id"]]["updated_at"] = now.isoformat()
    # Zruš v Stripe (zakáže automatické obnovení)
    stripe_sub_id = h.get("stripe_subscription_id", "")
    stripe_key = os.getenv("STRIPE_SECRET_KEY", "")
    if stripe_sub_id and stripe_key:
        try:
            import httpx as _httpx
            _httpx.post(
                f"https://api.stripe.com/v1/subscriptions/{stripe_sub_id}",
                headers={"Authorization": f"Bearer {stripe_key}"},
                data={"cancel_at_period_end": "true"},
                timeout=10
            )
        except Exception as e:
            logging.warning("Stripe cancel error: %s", e)
    db_save(db)
    period_end = h.get("subscription_period_end", "")
    safe = {k: v for k, v in db["hotels"][h["id"]].items() if k != "hotel_token"}
    return {
        "status": "ok",
        "message": "Předplatné bude zrušeno na konci aktuálního období.",
        "active_until": period_end,
        "hotel": safe
    }

@app.get("/api/hotel-portal/invoices")
def hotel_portal_invoices(token: str):
    """Vrátí faktury pro hotel portál."""
    h = find_hotel_by_token(token)
    if not h:
        raise HTTPException(403, "Neplatny token")
    db = db_load()
    # Portál hotelu ukazuje jen reálné faktury — trial (nulový) záznam je jen pro admin
    invoices = [inv for inv in db.get("invoices", {}).values()
                if inv.get("hotel_id") == h["id"] and inv.get("status") != "trial"]
    invoices.sort(key=lambda x: x.get("created_at", ""), reverse=True)
    return {"status": "ok", "invoices": invoices}

@app.get("/api/hotel-portal/analytics")
def hotel_portal_analytics(token: str):
    """Vrátí analytics pro hotel portál."""
    h = find_hotel_by_token(token)
    if not h:
        raise HTTPException(403, "Neplatny token")
    db = db_load()
    analytics = db.get("analytics", {}).get(h["id"], {
        "total": 0,
        "topics": {},
        "last_chat": None
    })
    return {"status": "ok", "analytics": analytics}

@app.get("/api/hotel-portal/orders")
def hotel_portal_orders(token: str):
    """Seznam požadavků hostů z chatu (30 dní, nejnovější první) + měsíční statistiky pro portál
    (uživatel 11. 10. 2026: „seznam požadavků na portál zapracuj a dej to do statistik").
    Bez osobních údajů: pokoj, co, kdy, stav, vzkazy recepce, odkaz na stránku odpovědi."""
    h = find_hotel_by_token(token)
    if not h:
        raise HTTPException(403, "Neplatny token")
    db = db_load()
    hid = h["id"]
    cs = (h.get("country") or "").strip().upper() in ("CZ", "SK")
    ev_txt = {"confirmed": "✅ Potvrzeno" if cs else "✅ Confirmed", "declined": "❌ Nelze vyřídit" if cs else "❌ Cannot arrange"}
    rows = []
    for oid, rec in (db.get("orders") or {}).items():
        if rec.get("hid") != hid:
            continue
        notes = [{"who": e.get("kind"), "text": e.get("text", "")} for e in (rec.get("events") or []) if e.get("kind") in ("note", "guest")]
        rows.append({"id": oid, "created": rec.get("created", ""), "room": rec.get("room", ""), "kind": rec.get("kind", ""),
                     "title": rec.get("title", ""), "detail": rec.get("detail", ""), "price": rec.get("price", ""),
                     "status": rec.get("status", "pending"), "decided": rec.get("decided", ""), "notes": notes,
                     "reply_link": _order_reply_link(oid)})
    rows.sort(key=lambda r: r["created"], reverse=True)
    a = (db.get("analytics", {}) or {}).get(hid, {}) or {}
    monthly = a.get("orders_monthly", {}) or {}
    now_key = datetime.utcnow().strftime("%Y-%m")
    prev_key = _month_key_shift(now_key, -1)
    def _sum(keys):
        out = {"requested": 0, "confirmed": 0, "declined": 0, "booked": 0}
        for k in keys:
            for kk in out:
                out[kk] += int((monthly.get(k) or {}).get(kk, 0))
        out["pending"] = max(0, out["requested"] - out["confirmed"] - out["declined"])
        out["total"] = out["requested"] + out["booked"]
        return out
    # Tento měsíc se počítá ze samotných záznamů (sedí se seznamem i s „(N)" v titulku — uživatel 11. 10.
    # viděl 3 čekající v záhlaví a 0 v čipech, protože počítadla běží až od nasazení); „zapsáno do Apalea"
    # záznam nemá, to bere z počítadel.
    this_rows = [r for r in rows if (r["created"] or "")[:7] == now_key]
    this_month = {"requested": len(this_rows),
                  "confirmed": sum(1 for r in this_rows if r["status"] == "confirmed"),
                  "declined": sum(1 for r in this_rows if r["status"] == "declined"),
                  "pending": sum(1 for r in this_rows if r["status"] == "pending"),
                  "booked": int((monthly.get(now_key) or {}).get("booked", 0))}
    this_month["total"] = this_month["requested"] + this_month["booked"]
    return {"status": "ok", "orders": rows[:50], "pending_now": sum(1 for r in rows if r["status"] == "pending"),
            "stats": {"this_month": this_month, "prev_month": _sum([prev_key]), "all_time": _sum(list(monthly.keys())),
                      "month_label": _month_label(now_key, "cs" if cs else "en"), "prev_label": _month_label(prev_key, "cs" if cs else "en")}}

def _portal_overview(token: str, lang: str = "") -> dict:
    """Podrobný přehled hotelu pro stránku /prehled (jen čtení). Výpočty v analytics_view.py.
    lang = jazyk, který má hoteliér přepnutý v portálu; bez něj podle země hotelu."""
    h = find_hotel_by_token(token)
    if not h:
        raise HTTPException(403, "Neplatny token")
    if lang not in ("cs", "en"):
        lang = "cs" if (h.get("country") or "").strip().upper() in ("CZ", "SK") else "en"
    db = db_load()
    hid = h["id"]
    orders = [rec for rec in (db.get("orders") or {}).values() if rec.get("hid") == hid]
    ov = analytics_view.build_overview(
        (db.get("analytics", {}) or {}).get(hid, {}) or {}, orders, h,
        lang=lang, utc_now=datetime.utcnow(), lang_names=_LANG_NAMES.get(lang, _LANG_NAMES["en"]))
    ov["hotel_name"] = h.get("name") or ""
    # Hodnocení odpovědí palcem (hosté) — za každé období + souhrn za celou dobu
    _an = (db.get("analytics", {}) or {}).get(hid, {}) or {}
    for _p in (ov.get("periods") or {}).values():
        _p["ratings"] = ratings.period_block(_an, _p.get("keys") or [])
    ov["ratings"] = ratings.summary(_an)
    ov["orders_enabled"] =bool(h.get("pms_write_services") or h.get("pms_write_extension") or orders)
    return ov

@app.get("/api/hotel-portal/overview")
def hotel_portal_overview(token: str, lang: str = ""):
    return {"status": "ok", "overview": _portal_overview(token, lang)}

@app.get("/api/hotel-portal/overview-export")
def hotel_portal_overview_export(token: str, kind: str = "months", lang: str = ""):
    """CSV pro Excel: kind=months (12 měsíců po řádcích) | gaps (dotazy bez odpovědi za 90 dní)."""
    from fastapi.responses import Response
    ov = _portal_overview(token, lang)
    if kind == "gaps":
        body, name = analytics_view.gaps_csv(ov), "alex-dotazy-bez-odpovedi.csv"
    else:
        body, name = analytics_view.months_csv(ov), "alex-prehled-mesice.csv"
    return Response(content=body.encode("utf-8"), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})

# ── Alex se učí: recepce odpoví na dotaz bez odpovědi, Alex odpověď příště použije ─────────
def _learn_ctx(token: str):
    h = find_hotel_by_token(token)
    if not h:
        raise HTTPException(403, "Neplatny token")
    db = db_load()
    hotel = db["hotels"][h["id"]]
    a = db.setdefault("analytics", {}).setdefault(h["id"], {"total": 0, "topics": {}})
    return db, hotel, a

def _learn_state(hotel: dict, a: dict) -> dict:
    pend = [p for p in alex_learn.pending(a, datetime.utcnow()) if not profile_facts.stale_unanswered(hotel, p)]
    return {"status": "ok", "pending": pend,
            "learned": alex_learn.learned(hotel), "max": alex_learn.MAX_ANSWERS,
            "notify": hotel.get("unanswered_notify") is not False}

@app.post("/api/hotel-portal/learn-notify")
def hotel_portal_learn_notify(token: str, data: dict = Body(default={})):
    """Zapne / vypne e-mail o nových dotazech bez odpovědi ({on: bool})."""
    db, hotel, a = _learn_ctx(token)
    hotel["unanswered_notify"] = bool((data or {}).get("on"))
    db_save(db)
    return _learn_state(hotel, a)

async def _send_unanswered_digests():
    """Nejvýš jednou denně pošle hotelu nové dotazy, na které Alex neznal odpověď.
    POJISTKA: běží jen s proměnnou UNANSWERED_DIGEST=1 (staging a testy tak hotelům nic neposílají).
    Jen aktivní hotely, ne testovací (E2E); hotel si e-mail vypne v portálu."""
    if os.getenv("UNANSWERED_DIGEST", "") != "1":
        return
    base_url = os.getenv("BASE_URL", "https://smartestguide-production.up.railway.app").rstrip("/")
    now = datetime.utcnow()
    for hotel_id, h in list(db_load()["hotels"].items()):
        try:
            if not h.get("subscription_active") or (h.get("name") or "").strip().upper().startswith("E2E"):
                continue
            to = (h.get("registration_email") or h.get("email") or "").strip()
            tok = h.get("hotel_token", "")
            if not to or not tok:
                continue
            a = (db_load().get("analytics") or {}).get(hotel_id) or {}
            rows = [r for r in alex_learn.digest_new(h, a, now) if not profile_facts.stale_unanswered(h, r)]
            if not rows:
                continue
            lang = COUNTRY_LANG_MAP.get((h.get("country") or "").upper(), "en")
            m = alex_learn.digest_email(h.get("name") or "Hotel", rows, f"{base_url}/portal?token={tok}&blok=learn#alex", lang)
            ok = await _brevo_send({
                "sender": {"name": "SMARTEST GUIDE", "email": "admin@smartestguide.com"},
                "to": [{"email": to, "name": h.get("name") or "Hotel"}],
                "subject": m["subject"], "htmlContent": m["html"], "textContent": m["text"],
            }, f"Souhrn dotazu bez odpovedi hotel {hotel_id}")
            if ok:
                db = db_load()
                if hotel_id in db["hotels"]:
                    db["hotels"][hotel_id]["unanswered_notified_at"] = now.isoformat()
                    db_save(db)
        except Exception as e:
            logging.error("Souhrn dotazu bez odpovedi, hotel %s: %s", hotel_id, e)

@app.get("/api/hotel-portal/learn")
def hotel_portal_learn(token: str):
    _, hotel, a = _learn_ctx(token)
    return _learn_state(hotel, a)

@app.post("/api/hotel-portal/learn")
def hotel_portal_learn_save(token: str, data: dict = Body(default={})):
    """Uloží odpověď recepce {q, a, lang?}. Dotaz zmizí ze seznamu bez odpovědi."""
    db, hotel, a = _learn_ctx(token)
    try:
        alex_learn.add_answer(hotel, a, (data or {}).get("q"), (data or {}).get("a"),
                              datetime.utcnow(), (data or {}).get("lang") or "")
    except ValueError as e:
        raise HTTPException(400, "full" if str(e) == "full" else "empty")
    hotel["portal_last_edit"] = datetime.utcnow().isoformat()
    db_save(db)
    return _learn_state(hotel, a)

@app.post("/api/hotel-portal/learn-dismiss")
def hotel_portal_learn_dismiss(token: str, data: dict = Body(default={})):
    """Dotaz, na který hotel odpovídat nechce (nesmysl, test) — jen zmizí ze seznamu."""
    db, hotel, a = _learn_ctx(token)
    alex_learn.resolve(a, (data or {}).get("q") or "", datetime.utcnow())
    db_save(db)
    return _learn_state(hotel, a)

@app.post("/api/hotel-portal/learn-delete")
def hotel_portal_learn_delete(token: str, data: dict = Body(default={})):
    db, hotel, a = _learn_ctx(token)
    if alex_learn.delete_answer(hotel, str((data or {}).get("id") or "")):
        hotel["portal_last_edit"] = datetime.utcnow().isoformat()
        db_save(db)
    return _learn_state(hotel, a)

# ── Hodnocení odpovědí: hotel posoudí odpovědi, které hostům nepomohly ──────────────────────
def _ratings_state(a: dict) -> dict:
    return {"status": "ok", "summary": ratings.summary(a), "down": ratings.down_list(a), "done": ratings.done_list(a)}

@app.get("/api/hotel-portal/ratings")
def hotel_portal_ratings(token: str):
    _, _, a = _learn_ctx(token)
    return _ratings_state(a)

@app.post("/api/hotel-portal/ratings-resolve")
def hotel_portal_ratings_resolve(token: str, data: dict = Body(default={})):
    """Hotel posoudí odpověď s palcem dolů: {id, verdict: ok|bad, answer?}.
    U „bad" s vyplněnou správnou odpovědí se oprava uloží do znalostí (Alex se učí)."""
    db, hotel, a = _learn_ctx(token)
    data = data or {}
    fix = str(data.get("answer") or "").strip()
    if data.get("verdict") == "bad" and fix and len(alex_learn.learned(hotel)) >= alex_learn.MAX_ANSWERS:
        raise HTTPException(400, "full")
    try:
        item = ratings.hotel_verdict(a, str(data.get("id") or ""), str(data.get("verdict") or ""), fix)
    except ValueError:
        raise HTTPException(400, "verdict")
    if item:
        if data.get("verdict") == "bad" and fix:
            try:
                alex_learn.add_answer(hotel, a, item.get("q"), fix, datetime.utcnow(), item.get("lang") or "")
                hotel["portal_last_edit"] = datetime.utcnow().isoformat()
            except ValueError:
                pass
        db_save(db)
    return _ratings_state(a)

# ── Helpdesk v portálu: seznam, stav, řešitel, poznámka ─────────────────────────────────────
def _helpdesk_state(db: dict, hotel: dict) -> dict:
    tickets = db.get("tickets") or {}
    return {"status": "ok", "enabled": bool(hotel.get("helpdesk_enabled")),
            "tickets": helpdesk.hotel_list(tickets, hotel["id"]), "counts": helpdesk.counts(tickets, hotel["id"])}

@app.get("/api/hotel-portal/helpdesk")
def hotel_portal_helpdesk(token: str):
    db, hotel, _ = _learn_ctx(token)
    return _helpdesk_state(db, hotel)

@app.post("/api/hotel-portal/helpdesk-update")
def hotel_portal_helpdesk_update(token: str, data: dict = Body(default={})):
    """Hotel změní požadavek: {id, status?, assignee?, note?}. Poznámku uvidí host u svého požadavku."""
    db, hotel, _ = _learn_ctx(token)
    data = data or {}
    t = (db.get("tickets") or {}).get(str(data.get("id") or ""))
    if not t or t.get("hid") != hotel["id"]:
        raise HTTPException(404, "Požadavek nenalezen")
    try:
        changed = helpdesk.update(t, status=data.get("status"), assignee=data.get("assignee"),
                                  note=data.get("note"), utc_now=datetime.utcnow())
    except ValueError:
        raise HTTPException(400, "status")
    if changed:
        db_save(db)
    return _helpdesk_state(db, hotel)

@app.get("/api/hotel-portal/monthly-report")
def hotel_portal_monthly_report(token: str, month: str = ""):
    """Měsíční přehled pro hotelový portál (default: minulý měsíc + aktuální měsíc doposud)."""
    h = find_hotel_by_token(token)
    if not h:
        raise HTTPException(403, "Neplatny token")
    country = (h.get("country") or "").upper()
    lang = "cs" if country in ("CZ", "SK") else "en"
    lname = _LANG_NAMES.get(lang, _LANG_NAMES["en"])
    db = db_load()
    a = db.get("analytics", {}).get(h["id"], {}) or {}
    monthly = a.get("monthly", {}) or {}

    def summarize(mk: str) -> dict:
        cur = monthly.get(mk, {"count": 0, "flagged": 0, "langs": {}})
        prev = monthly.get(_month_key_shift(mk, -1), {"count": 0})
        count = int(cur.get("count", 0))
        prev_count = int(prev.get("count", 0))
        pct = round((count - prev_count) / prev_count * 100) if prev_count > 0 else None
        langs = cur.get("langs", {}) or {}
        top = sorted(langs.items(), key=lambda kv: kv[1], reverse=True)[:3]
        # stejné minuty na dotaz jako stránka Přehled (hotel si je může přepsat; výchozí 2)
        saved_min = round(count * analytics_view.settings(h, lang)["minutes_per_question"])
        return {
            "month_key": mk,
            "month_label": _month_label(mk, lang),
            "count": count,
            "prev_count": prev_count,
            "trend_pct": pct,
            "visits": int(cur.get("visits", 0)),
            "visitors": len(cur.get("visit_devices") or {}),
            "flagged": int(cur.get("flagged", 0)),
            "top_langs": [{"code": c, "name": lname.get(c, c), "count": n} for c, n in top],
            "saved_minutes": saved_min,
            "saved_label": (f"~{round(saved_min/60,1)} h" if saved_min >= 60 else f"~{saved_min} min"),
        }

    report_key = month or _prev_month_key()
    current_key = datetime.utcnow().strftime("%Y-%m")
    comp = hotel_profile_completeness(h)
    return {
        "status": "ok",
        "lang": lang,
        "profile_score": comp.get("score", 0) if isinstance(comp, dict) else 0,
        "report": summarize(report_key),
        "current": summarize(current_key),
        "total_questions": int(a.get("total", 0)),
        "total_visits": int(a.get("visits_total", 0)),
        "available_months": sorted(monthly.keys(), reverse=True),
    }

@app.get("/api/hotels/{hotel_id}/monthly-report/preview", response_class=HTMLResponse)
def admin_monthly_report_preview(hotel_id: str, month: str = ""):
    """Náhled měsíčního reportu (admin) — vrátí HTML e-mailu."""
    rep = build_monthly_report(hotel_id, month or None)
    if not rep:
        raise HTTPException(404, "Hotel nenalezen")
    return HTMLResponse(rep["html"])

@app.post("/api/hotels/{hotel_id}/monthly-report/send")
async def admin_monthly_report_send(hotel_id: str, month: str = "", dry_run: bool = False):
    """Ruční odeslání měsíčního reportu hotelu (admin)."""
    return await send_monthly_report(hotel_id, month_key=(month or None), dry_run=dry_run)

@app.post("/api/hotels/{hotel_id}/generate-token")
def generate_token(hotel_id: str, request: Request):
    db = db_load()
    if hotel_id not in db["hotels"]:
        raise HTTPException(404, "Hotel nenalezen")
    if not db["hotels"][hotel_id].get("hotel_token"):
        db["hotels"][hotel_id]["hotel_token"] = str(uuid.uuid4()).replace("-", "")
        db_save(db)
    token = db["hotels"][hotel_id]["hotel_token"]
    base = get_base_url(request)
    return {"status": "ok", "token": token, "portal_url": f"{base}/portal?token={token}"}

@app.post("/api/hotels/{hotel_id}/rotate-token")
def rotate_token(hotel_id: str, request: Request):
    """Výměna odkazu do portálu (admin): starý odkaz okamžitě přestane platit.
    Pro případ, že se odkaz dostal do nepovolaných rukou."""
    db = db_load()
    if hotel_id not in db["hotels"]:
        raise HTTPException(404, "Hotel nenalezen")
    token = str(uuid.uuid4()).replace("-", "")
    db["hotels"][hotel_id]["hotel_token"] = token
    db_save(db)
    return {"status": "ok", "portal_url": f"{get_base_url(request)}/portal?token={token}"}

def _admin_safe_hotel(h: dict) -> dict:
    """Kopie hotelu bez PMS credentials — refresh tokeny nepatří ani do admin API.
    Místo hodnot vrací jen příznak, že secret existuje (pro placeholder v admin editu)."""
    out = dict(h)
    out["pms_client_secret_set"] = bool(h.get("pms_client_secret"))
    for k in ("pms_refresh_token", "pms_oauth_state", "pms_oauth_state_at", "pms_client_secret"):
        out.pop(k, None)
    return out

@app.get("/api/hotels")
def list_hotels():
    db = db_load()
    hotels = sorted(db["hotels"].values(), key=lambda h: h.get("created_at", ""), reverse=True)
    return {"status": "ok", "hotels": [_admin_safe_hotel(h) for h in hotels]}

@app.get("/api/hotels/{hotel_id}")
def get_hotel(hotel_id: str):
    db = db_load()
    h = db["hotels"].get(hotel_id)
    if not h:
        raise HTTPException(404, "Hotel nenalezen")
    return {"status": "ok", "hotel": _admin_safe_hotel(h)}

@app.patch("/api/hotels/{hotel_id}")
def update_hotel(hotel_id: str, data: HotelData):
    db = db_load()
    if hotel_id not in db["hotels"]:
        raise HTTPException(404, "Hotel nenalezen")
    db["hotels"][hotel_id].update({
        **data.model_dump(exclude_none=True),
        "updated_at": datetime.utcnow().isoformat()
    })
    db_save(db)
    return {"status": "ok", "hotel": db["hotels"][hotel_id]}

@app.post("/api/hotels/{hotel_id}/free")
def set_hotel_free(hotel_id: str, data: dict = Body(default={})):
    """Označí/zruší hotel jako ZDARMA. Zdarma hotel má cenu 0 a přeskočí ho hromadné
    přecenění (apply-to-new), takže se cena nemůže omylem překlopit na standardní ceník."""
    db = db_load()
    h = db["hotels"].get(hotel_id)
    if not h:
        raise HTTPException(404, "Hotel nenalezen")
    is_free = bool(data.get("is_free"))
    h["is_free"] = is_free
    if is_free:
        h["subscription_price"] = 0
    h["updated_at"] = datetime.utcnow().isoformat()
    db_save(db)
    return {"status": "ok", "is_free": is_free}

@app.post("/api/hotels/{hotel_id}/ai-assistants")
def set_hotel_ai_assistants(hotel_id: str, data: dict = Body(default={})):
    """Zapne/vypne hotelu napojení pro AI asistenty (/mcp). Výchozí stav je VYPNUTO — zapíná jen hlavní
    správce, když o to hotel požádá (29. 11. 2026). Bez zapnutí se hotel přes napojení nedá najít ani se ho ptát."""
    db = db_load()
    h = db["hotels"].get(hotel_id)
    if not h:
        raise HTTPException(404, "Hotel nenalezen")
    on = data.get("on") is True
    h["ai_assistants_on"] = on
    h["updated_at"] = datetime.utcnow().isoformat()
    db_save(db)
    return {"status": "ok", "ai_assistants_on": on}

@app.delete("/api/hotels/{hotel_id}")
def delete_hotel(hotel_id: str, request: Request, hard: bool = False):
    """Produkce: aktivní hotel se NEMAŽE, jen deaktivuje/archivuje (subscription_active=false + archived).
    Tvrdé smazání (hard=1) je povolené pro TESTOVACÍ hotely NEBO už ARCHIVOVANÉ hotely
    (nejdřív deaktivovat, pak smazat) — vždy s heslem DANGER_PASSWORD.
    Aktivní reálný hotel nejde smazat jedním krokem. Faktury se nikdy nemažou."""
    if hard:
        _check_danger(request)  # tvrdé smazání vyžaduje druhé heslo
    db = db_load()
    h = db["hotels"].get(hotel_id)
    if not h:
        raise HTTPException(404, "Hotel nenalezen")
    is_test = str(h.get("name", "")).startswith("E2E") or (h.get("url") in ("https://example.com", "http://example.com"))
    if hard and (is_test or h.get("archived")):
        del db["hotels"][hotel_id]
        db_save(db)
        return {"status": "ok", "deleted": True}
    if hard:
        # Aktivní reálný hotel nejde smazat napřímo — nejdřív ho deaktivuj.
        raise HTTPException(400, "Aktivní hotel nelze smazat natrvalo. Nejdřív ho deaktivuj, pak smaž.")
    # Deaktivace/archivace — data i historie zůstávají (reálný hotel nejde smazat).
    h["subscription_active"] = False
    h["archived"] = True
    h["archived_at"] = datetime.utcnow().isoformat()
    db["hotels"][hotel_id] = h
    db_save(db)
    return {"status": "ok", "archived": True}

def _is_test_hotel(h: dict) -> bool:
    """Testovací hotel = E2E jméno nebo example.com URL. Jen tyhle jde tvrdě smazat."""
    return (str(h.get("name", "")).startswith("E2E")
            or (h.get("url") in ("https://example.com", "http://example.com"))
            or (h.get("source_url") in ("https://example.com", "http://example.com")))

@app.post("/api/hotels/purge-test")
def purge_test_hotels(request: Request):
    """Úklid před startem: natvrdo smaže VŠECHNY testovací hotely (E2E / example.com).
    Reálných hotelů se NEDOTKNE. Faktury a provize zůstávají. Admin-gated + DANGER_PASSWORD."""
    _check_danger(request)
    db = db_load()
    victims = [(hid, h.get("name", "")) for hid, h in db["hotels"].items() if _is_test_hotel(h)]
    for hid, _ in victims:
        del db["hotels"][hid]
    if victims:
        db_save(db)
        logging.warning("Purge testovacích hotelů: smazáno %d (%s)", len(victims), [n for _, n in victims])
    return {"status": "ok", "deleted": len(victims), "names": [n for _, n in victims]}

# ─────────────────────────────────────────────
# Helper – detekce base URL (lokál i Railway)
# ─────────────────────────────────────────────
def _fname_ascii(*parts) -> str:
    """Název souboru do hlavičky Content-Disposition — bez diakritiky a mezer.
    V HTTP hlavičce musí být čistě ASCII, jinak si ho prohlížeče přeloží po svém."""
    import unicodedata as _ud
    txt = "-".join(str(p).strip() for p in parts if str(p or "").strip())
    txt = _ud.normalize("NFKD", txt).encode("ascii", "ignore").decode("ascii")
    txt = re.sub(r"[^A-Za-z0-9._-]+", "-", txt).strip("-")
    return (txt or "smartest-guide")[:100]


def _print_title(*parts) -> str:
    """Titulek tiskové stránky = název souboru, který prohlížeč nabídne při „Uložit jako PDF".
    Bez něj si Chrome jméno poskládá z URL (app.smartestguide.com_api_partners_15eb063d….pdf),
    což je u tiskovin posílaných partnerům a hotelům nepoužitelné (9. 9. 2026)."""
    txt = " - ".join(str(p).strip() for p in parts if str(p or "").strip())
    txt = re.sub(r'[\\/:*?"<>|]', "-", txt)      # znaky, které Windows v názvu souboru nebere
    return re.sub(r"\s+", " ", txt).strip()[:120]


def get_base_url(request: Request) -> str:
    base_url_env = os.getenv("BASE_URL", "").strip().rstrip("/")
    if base_url_env:
        return base_url_env
    scheme = request.headers.get("x-forwarded-proto", request.url.scheme)
    host = request.headers.get("x-forwarded-host", request.headers.get("host", "localhost:8000"))
    return f"{scheme}://{host}"

# ─────────────────────────────────────────────
def _generate_qr_png_branded(data: str, size: int = 400) -> bytes:
    """Generuje zlatý QR kód jako PNG pomocí Pillow — kreslí matici ručně + SG logo uprostřed."""
    import qrcode
    from PIL import Image, ImageDraw, ImageFont
    from io import BytesIO

    qr = qrcode.QRCode(version=1, error_correction=qrcode.constants.ERROR_CORRECT_H, box_size=1, border=4)
    qr.add_data(data)
    qr.make(fit=True)
    matrix = qr.get_matrix()
    n = len(matrix)

    cell = size // n
    img_size = cell * n
    img = Image.new("RGB", (img_size, img_size), (10, 11, 15))
    draw = ImageDraw.Draw(img)

    for r, row in enumerate(matrix):
        for c, dark in enumerate(row):
            if dark:
                x0, y0 = c * cell, r * cell
                draw.rectangle([x0, y0, x0 + cell - 1, y0 + cell - 1], fill=(12, 27, 51))

    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()

# QR kód
# ─────────────────────────────────────────────
@app.get("/api/hotels/{hotel_id}/qr")
def generate_qr(hotel_id: str, request: Request):
    try:
        import qrcode
        from io import BytesIO
    except ImportError:
        raise HTTPException(500, "Nainstaluj qrcode: pip install qrcode[pil]")

    db = db_load()
    hotel = db["hotels"].get(hotel_id)
    if not hotel:
        raise HTTPException(404, "Hotel nenalezen")

    base = get_base_url(request)
    guest_url = _guest_url(base, hotel_id, hotel)
    try:
        png_bytes = _generate_qr_png_branded(guest_url, size=400)
    except Exception as e:
        raise HTTPException(500, f"Chyba generování QR: {e}")
    buf = BytesIO()
    buf.write(png_bytes)
    return {"status": "ok", "qr_base64": base64.b64encode(png_bytes).decode(), "guest_url": guest_url}

# QR plakát hub — výběr formátu
# ─────────────────────────────────────────────
@app.get("/api/hotels/{hotel_id}/qr-poster")
def generate_qr_poster(hotel_id: str, request: Request):
    db = db_load()
    hotel = db["hotels"].get(hotel_id)
    if not hotel:
        raise HTTPException(404, "Hotel nenalezen")

    base = get_base_url(request)
    guest_url = _guest_url(base, hotel_id, hotel)
    hotel_name = hotel.get("name", "Hotel")
    hotel_token = hotel.get("hotel_token", "")
    portal_url = f"{base}/portal?token={hotel_token}" if hotel_token else ""
    portal_label = "Přejít do portálu hotelu" if (hotel.get("country") or "").upper() in ("CZ","SK") else "Go to hotel portal"
    country = (hotel.get("country") or "").upper()
    is_cs = country in ("CZ", "SK")
    primary_lang = "cz" if is_cs else "en"
    btn_print = "🖨️ Otevřít a tisknout" if is_cs else "🖨️ Open and print"
    btn_press = "✂️ Data pro tiskárnu" if is_cs else "✂️ Print-shop file"
    press_tip = "PDF pro profesionální tisk: spadávka 3 mm a ořezové značky" if is_cs else "PDF for professional printing: 3 mm bleed and crop marks"
    press_note = ("Tisknete sami? Stačí „Otevřít a tisknout“. Zadáváte tisk tiskárně? Pošlete jí „Data pro tiskárnu“ – PDF se spadávkou 3 mm a ořezovými značkami, roll-up ve skutečné velikosti. Po otevření je uložíte jako PDF a tlačítkem si připravíte e-mail pro tiskárnu." if is_cs else
                  "Printing yourself? Use “Open and print”. Ordering from a print shop? Send them the “Print-shop file” – a PDF with 3 mm bleed and crop marks, roll-up at full size. Once it opens, save it as a PDF and use the button to prepare an e-mail for the print shop.")
    hub_title = "Tiskové materiály" if is_cs else "Print materials"
    qr_poster_label = "QR Plakát · 210×210&nbsp;mm" if is_cs else "QR Poster · 210×210&nbsp;mm"
    qr_poster_desc = "Čtvercový plakát s QR kódem. Ideální pro recepci, výtah nebo restaurační stoly." if is_cs else "Square poster with QR code. Perfect for reception, elevator or restaurant tables."
    local_lang = get_hotel_local_lang(hotel)
    local_lang_name = get_flyer_lang_name(local_lang)
    has_local = local_lang != "en"
    _pl_default = local_lang if has_local else ("cs" if is_cs else "en")
    _pl_opts = "".join('<option value="' + c + '"' + (" selected" if c == _pl_default else "") + ">" + n + "</option>" for c, n in print_i18n.options())
    _pl_map = json.dumps({c: {"n": print_i18n.get(c)["n"], "h": print_i18n.get(c)["h"], "l": print_i18n.get(c)["langs"]} for c, _n in print_i18n.options()}, ensure_ascii=False)
    _pl_first = print_i18n.get(_pl_default)
    _pl_label = "Jazyk tiskovin" if is_cs else "Language of the materials"
    _pl_note = ("Všechny tiskoviny se připraví ve zvoleném jazyce. Potřebujete je i v jiném? Přepněte jazyk a otevřete je znovu." if is_cs else
                "All materials are prepared in the selected language. Need another one too? Switch the language and open them again.")
    _pl_span = '<span class="pl-name">' + _pl_first["n"] + "</span>"

    # EN je vždy primární, lokální jazyk je sekundární
    flyer_primary_name = f"A4 Flyer · English"
    flyer_primary_desc = "English A4 flyer, print-ready."
    flyer_primary_url = "flyer-en"
    flyer_secondary_name = ("A4 Leták · " if is_cs else "A4 Flyer · ") + _pl_span
    flyer_secondary_desc = "Leták A4 na recepci, do výtahu nebo na nástěnku." if is_cs else "A4 flyer for the reception, lift or notice board."
    flyer_secondary_url = "flyer-loc"
    rollup_desc = "Vysoký banner pro lobby, veletrh nebo konferenci." if is_cs else "Tall banner for lobby or trade show."

    # Vlajky jako inline SVG (stejné jako v designérových letácích)
    flags_svg = """
      <span style="width:30px;height:21px;border-radius:3px;overflow:hidden;outline:1px solid rgba(255,255,255,.14);outline-offset:-1px;display:inline-block;box-shadow:0 2px 5px rgba(0,0,0,.5)"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="24" height="8" fill="#fff"/><rect y="8" width="24" height="8" fill="#D7141A"/><path d="M0 0 L12 8 L0 16 Z" fill="#11457E"/></svg></span>
      <span style="width:30px;height:21px;border-radius:3px;overflow:hidden;outline:1px solid rgba(255,255,255,.14);outline-offset:-1px;display:inline-block;box-shadow:0 2px 5px rgba(0,0,0,.5)"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="24" height="16" fill="#012169"/><path d="M0 0 L24 16 M24 0 L0 16" stroke="#fff" stroke-width="3.2"/><path d="M0 0 L24 16 M24 0 L0 16" stroke="#C8102E" stroke-width="1.6"/><path d="M12 0 V16 M0 8 H24" stroke="#fff" stroke-width="5"/><path d="M12 0 V16 M0 8 H24" stroke="#C8102E" stroke-width="3"/></svg></span>
      <span style="width:30px;height:21px;border-radius:3px;overflow:hidden;outline:1px solid rgba(255,255,255,.14);outline-offset:-1px;display:inline-block;box-shadow:0 2px 5px rgba(0,0,0,.5)"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="24" height="16" fill="#000"/><rect y="5.33" width="24" height="5.33" fill="#DD0000"/><rect y="10.66" width="24" height="5.34" fill="#FFCE00"/></svg></span>
      <span style="width:30px;height:21px;border-radius:3px;overflow:hidden;outline:1px solid rgba(255,255,255,.14);outline-offset:-1px;display:inline-block;box-shadow:0 2px 5px rgba(0,0,0,.5)"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="8" height="16" fill="#002395"/><rect x="8" width="8" height="16" fill="#fff"/><rect x="16" width="8" height="16" fill="#ED2939"/></svg></span>
      <span style="width:30px;height:21px;border-radius:3px;overflow:hidden;outline:1px solid rgba(255,255,255,.14);outline-offset:-1px;display:inline-block;box-shadow:0 2px 5px rgba(0,0,0,.5)"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="24" height="16" fill="#009246"/><rect x="8" width="8" height="16" fill="#fff"/><rect x="16" width="8" height="16" fill="#CE2B37"/></svg></span>
      <span style="width:30px;height:21px;border-radius:3px;overflow:hidden;outline:1px solid rgba(255,255,255,.14);outline-offset:-1px;display:inline-block;box-shadow:0 2px 5px rgba(0,0,0,.5)"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="24" height="16" fill="#c60b1e"/><rect y="5.5" width="24" height="5" fill="#ffc400"/></svg></span>
      <span style="width:30px;height:21px;border-radius:3px;overflow:hidden;outline:1px solid rgba(255,255,255,.14);outline-offset:-1px;display:inline-block;box-shadow:0 2px 5px rgba(0,0,0,.5)"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="24" height="16" fill="#fff"/><rect y="10.67" width="24" height="5.33" fill="#dc143c"/><rect width="8" height="16" fill="#dc143c"/></svg></span>
      <span style="width:30px;height:21px;border-radius:3px;overflow:hidden;outline:1px solid rgba(255,255,255,.14);outline-offset:-1px;display:inline-block;box-shadow:0 2px 5px rgba(0,0,0,.5)"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="8" height="16" fill="#fff"/><rect x="8" width="8" height="16" fill="#0b4ea2"/><rect x="16" width="8" height="16" fill="#fff"/><rect y="6" width="24" height="4" fill="#ee1c25"/></svg></span>
      <span style="width:30px;height:21px;border-radius:3px;overflow:hidden;outline:1px solid rgba(255,255,255,.14);outline-offset:-1px;display:inline-block;box-shadow:0 2px 5px rgba(0,0,0,.5)"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="8" height="16" fill="#477050"/><rect x="8" width="8" height="16" fill="#fff"/><rect x="16" width="8" height="16" fill="#ce2939"/></svg></span>
      <span style="width:30px;height:21px;border-radius:3px;overflow:hidden;outline:1px solid rgba(255,255,255,.14);outline-offset:-1px;display:inline-block;box-shadow:0 2px 5px rgba(0,0,0,.5)"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="24" height="5.33" fill="#fff"/><rect y="5.33" width="24" height="5.33" fill="#003DA5"/><rect y="10.66" width="24" height="5.34" fill="#fff"/></svg></span>
      <span style="width:30px;height:21px;border-radius:3px;overflow:hidden;outline:1px solid rgba(255,255,255,.14);outline-offset:-1px;display:inline-block;box-shadow:0 2px 5px rgba(0,0,0,.5)"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="24" height="16" fill="#EE1C25"/><rect x="4" y="3" width="6" height="10" fill="#FFFF00" rx="3"/></svg></span>
      <span style="width:30px;height:21px;border-radius:3px;overflow:hidden;outline:1px solid rgba(255,255,255,.14);outline-offset:-1px;display:inline-block;box-shadow:0 2px 5px rgba(0,0,0,.5)"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="24" height="16" fill="#fff"/><circle cx="12" cy="8" r="5" fill="#BC002D"/></svg></span>
      <span style="width:30px;height:21px;border-radius:3px;overflow:hidden;outline:1px solid rgba(255,255,255,.14);outline-offset:-1px;display:inline-block;box-shadow:0 2px 5px rgba(0,0,0,.5)"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="24" height="16" fill="#006C35"/><rect x="0" y="0" width="8" height="16" fill="#006C35"/><circle cx="8" cy="8" r="4" fill="#fff"/></svg></span>
      <span style="width:30px;height:21px;border-radius:3px;overflow:hidden;outline:1px solid rgba(255,255,255,.14);outline-offset:-1px;display:inline-block;box-shadow:0 2px 5px rgba(0,0,0,.5)"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="24" height="5.33" fill="#fff"/><rect y="5.33" width="24" height="5.33" fill="#003DA5"/><rect y="10.66" width="24" height="5.34" fill="#CE1126"/></svg></span>"""
    flags_svg_small = """
      <span style="width:14px;height:10px;border-radius:3px;overflow:hidden;display:inline-block;box-shadow:none"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="24" height="8" fill="#fff"/><rect y="8" width="24" height="8" fill="#D7141A"/><path d="M0 0 L12 8 L0 16 Z" fill="#11457E"/></svg></span>
      <span style="width:14px;height:10px;border-radius:3px;overflow:hidden;display:inline-block;box-shadow:none"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="24" height="16" fill="#012169"/><path d="M0 0 L24 16 M24 0 L0 16" stroke="#fff" stroke-width="3.2"/><path d="M0 0 L24 16 M24 0 L0 16" stroke="#C8102E" stroke-width="1.6"/><path d="M12 0 V16 M0 8 H24" stroke="#fff" stroke-width="5"/><path d="M12 0 V16 M0 8 H24" stroke="#C8102E" stroke-width="3"/></svg></span>
      <span style="width:14px;height:10px;border-radius:3px;overflow:hidden;display:inline-block;box-shadow:none"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="24" height="16" fill="#000"/><rect y="5.33" width="24" height="5.33" fill="#DD0000"/><rect y="10.66" width="24" height="5.34" fill="#FFCE00"/></svg></span>
      <span style="width:14px;height:10px;border-radius:3px;overflow:hidden;display:inline-block;box-shadow:none"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="8" height="16" fill="#002395"/><rect x="8" width="8" height="16" fill="#fff"/><rect x="16" width="8" height="16" fill="#ED2939"/></svg></span>
      <span style="width:14px;height:10px;border-radius:3px;overflow:hidden;display:inline-block;box-shadow:none"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="24" height="16" fill="#009246"/><rect x="8" width="8" height="16" fill="#fff"/><rect x="16" width="8" height="16" fill="#CE2B37"/></svg></span>
      <span style="width:14px;height:10px;border-radius:3px;overflow:hidden;display:inline-block;box-shadow:none"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="24" height="16" fill="#c60b1e"/><rect y="5.5" width="24" height="5" fill="#ffc400"/></svg></span>
      <span style="width:14px;height:10px;border-radius:3px;overflow:hidden;display:inline-block;box-shadow:none"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="24" height="16" fill="#fff"/><rect y="10.67" width="24" height="5.33" fill="#dc143c"/><rect width="8" height="16" fill="#dc143c"/></svg></span>
      <span style="width:14px;height:10px;border-radius:3px;overflow:hidden;display:inline-block;box-shadow:none"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="8" height="16" fill="#fff"/><rect x="8" width="8" height="16" fill="#0b4ea2"/><rect x="16" width="8" height="16" fill="#fff"/><rect y="6" width="24" height="4" fill="#ee1c25"/></svg></span>
      <span style="width:14px;height:10px;border-radius:3px;overflow:hidden;display:inline-block;box-shadow:none"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="8" height="16" fill="#477050"/><rect x="8" width="8" height="16" fill="#fff"/><rect x="16" width="8" height="16" fill="#ce2939"/></svg></span>
      <span style="width:14px;height:10px;border-radius:3px;overflow:hidden;display:inline-block;box-shadow:none"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="24" height="5.33" fill="#fff"/><rect y="5.33" width="24" height="5.33" fill="#003DA5"/><rect y="10.66" width="24" height="5.34" fill="#fff"/></svg></span>
      <span style="width:14px;height:10px;border-radius:3px;overflow:hidden;display:inline-block;box-shadow:none"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="24" height="16" fill="#EE1C25"/><rect x="4" y="3" width="6" height="10" fill="#FFFF00" rx="3"/></svg></span>
      <span style="width:14px;height:10px;border-radius:3px;overflow:hidden;display:inline-block;box-shadow:none"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="24" height="16" fill="#fff"/><circle cx="12" cy="8" r="5" fill="#BC002D"/></svg></span>
      <span style="width:14px;height:10px;border-radius:3px;overflow:hidden;display:inline-block;box-shadow:none"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="24" height="16" fill="#006C35"/><rect x="0" y="0" width="8" height="16" fill="#006C35"/><circle cx="8" cy="8" r="4" fill="#fff"/></svg></span>
      <span style="width:14px;height:10px;border-radius:3px;overflow:hidden;display:inline-block;box-shadow:none"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="24" height="5.33" fill="#fff"/><rect y="5.33" width="24" height="5.33" fill="#003DA5"/><rect y="10.66" width="24" height="5.34" fill="#CE1126"/></svg></span>"""

    # QR JS generátor (sdílený pro všechny formáty)
    qr_js = f"""
function drawQR(holderId, size){{
  var holder = document.getElementById(holderId);
  if(!holder) return;
  if(!window.qrcode){{ setTimeout(function(){{drawQR(holderId,size);}}, 120); return; }}
  var qr = window.qrcode(0,'H');
  qr.addData('{guest_url}');
  qr.make();
  var n = qr.getModuleCount();
  var S = size || 300;
  var cell = S/n;
  var rects='';
  for(var r=0;r<n;r++){{
    for(var c=0;c<n;c++){{
      if(qr.isDark(r,c)){{
        rects+='<rect x="'+(c*cell).toFixed(2)+'" y="'+(r*cell).toFixed(2)+'" width="'+(cell+0.4).toFixed(2)+'" height="'+(cell+0.4).toFixed(2)+'" fill="#0c1b33"/>';
      }}
    }}
  }}
  holder.innerHTML='<svg width="'+S+'" height="'+S+'" viewBox="0 0 '+S+' '+S+'" shape-rendering="crispEdges" xmlns="http://www.w3.org/2000/svg">'+rects+'</svg>';
}}"""

    html = f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{hub_title} — {hotel_name}</title>
<link rel="stylesheet" href="/static/fonts/fonts.css">
<script src="https://cdn.jsdelivr.net/npm/qrcode-generator@1.4.4/qrcode.js"></script>
<style>
*{{box-sizing:border-box;margin:0;padding:0}}
body{{background:#f6f8fc;font-family:'Manrope',sans-serif;color:#0c1b33;min-height:100vh}}
.topbar{{position:fixed;top:0;left:0;right:0;height:3px;background:linear-gradient(90deg,#2c5fae,#2fd0d8);z-index:200}}
.hub{{max-width:1180px;margin:0 auto;padding:56px 24px 80px}}
.hub-header{{text-align:center;margin-bottom:40px}}
.hub-logo{{font-family:'Sora',sans-serif;font-weight:800;font-size:24px;letter-spacing:1px;color:#0c1b33;display:inline-flex;align-items:center;gap:10px}}
.hub-logo img{{width:28px;height:28px;display:block}}
.hub-logo span{{color:#2c5fae}}
.hub-hotel{{font-size:14px;color:#51617e;margin-top:6px}}
.hub-title{{font-family:'Sora',sans-serif;font-size:26px;font-weight:800;color:#0c1b33;margin-top:14px}}
.portal-link{{display:inline-flex;align-items:center;gap:6px;margin-top:14px;background:#fff;border:1px solid #e3e9f4;border-radius:99px;padding:8px 18px;font-size:13px;font-weight:600;color:#2c5fae;text-decoration:none;box-shadow:0 4px 12px rgba(12,27,51,.05)}}
.portal-link:hover{{border-color:#2c5fae}}
.theme-note{{margin-top:8px;font-size:12px;color:#8093b3}}
.theme-wrap{{display:inline-flex;background:#fff;border:1px solid #e3e9f4;border-radius:99px;padding:4px;gap:4px;margin-top:18px;box-shadow:0 4px 12px rgba(12,27,51,.05)}}
.theme-btn{{border:none;background:transparent;color:#51617e;border-radius:99px;padding:8px 18px;font-family:'Manrope',sans-serif;font-size:13px;font-weight:700;cursor:pointer}}
.theme-btn.active{{background:#2c5fae;color:#fff}}
.formats{{display:grid;grid-template-columns:repeat(4,1fr);gap:20px}}
@media(max-width:980px){{.formats{{grid-template-columns:repeat(2,1fr)}}}}
@media(max-width:560px){{.formats{{grid-template-columns:1fr}}}}
.fmt-card{{background:#fff;border:1px solid #e3e9f4;border-radius:18px;overflow:hidden;display:flex;flex-direction:column;box-shadow:0 10px 30px rgba(12,27,51,.07);transition:transform .2s,box-shadow .2s}}
.fmt-card:hover{{transform:translateY(-4px);box-shadow:0 22px 44px rgba(12,27,51,.13)}}
.fmt-preview{{background:#eef3fc;padding:22px;display:flex;justify-content:center;align-items:center;min-height:216px;cursor:pointer}}
.fmt-info{{padding:18px 20px 20px}}
.fmt-name{{font-family:'Sora',sans-serif;font-weight:700;font-size:15px;color:#0c1b33;margin-bottom:4px}}
.fmt-desc{{font-size:13px;color:#51617e;line-height:1.55;margin-bottom:14px;min-height:40px}}
.fmt-btn{{display:block;width:100%;background:linear-gradient(90deg,#2c5fae,#3a72c4);color:#fff;border:none;border-radius:99px;padding:11px;font-family:'Manrope',sans-serif;font-size:14px;font-weight:700;cursor:pointer;text-align:center;text-decoration:none;transition:opacity .15s}}
.fmt-btn:hover{{opacity:.9}}
.fmt-btn2{{margin-top:8px;background:#fff;color:#2c5fae;border:1.5px solid #2c5fae;padding:9.5px}}
.pl-wrap{{margin-top:16px;display:inline-flex;flex-wrap:wrap;justify-content:center;align-items:center;gap:12px;background:#fff;border:2px solid #2c5fae;border-radius:99px;padding:8px 10px 8px 22px;font-size:16px;font-weight:800;color:#0c1b33;box-shadow:0 8px 22px rgba(44,95,174,.16)}}
.pl-wrap select{{border:none;border-radius:99px;padding:9px 16px;font-family:'Manrope',sans-serif;font-size:15px;font-weight:800;color:#fff;background:#2c5fae;cursor:pointer}}
.pl-wrap select option{{color:#0c1b33;background:#fff}}
.pl-note{{max-width:560px;margin:10px auto 6px;font-size:13.5px;line-height:1.5;color:#0c1b33}}
.press-note{{max-width:600px;margin:14px auto 0;font-size:13.5px;line-height:1.55;color:#0c1b33;background:#eaf2ff;border:1px solid #c9dcf7;border-radius:12px;padding:12px 16px}}
/* Mini-náhledy = zmenšeniny skutečných tiskovin (tmavé téma) */
.mini{{background:#0c1b33;border-radius:9px;padding:10px;display:flex;flex-direction:column;align-items:center;justify-content:space-between;gap:5px;box-shadow:0 10px 24px rgba(12,27,51,.28)}}
.mini-h{{font-family:'Sora',sans-serif;font-weight:800;color:#fff;line-height:1.25;text-align:center}}
.mini-s{{color:#2fd0d8;font-weight:700;letter-spacing:.06em}}
.mini-qr{{background:#fff;border-radius:7px;padding:5px;display:flex;position:relative}}
.mini-u{{color:#a9cbe8}}
.formats.light .mini{{background:#fff;border:1.5px solid #0c1b33;box-shadow:0 8px 20px rgba(12,27,51,.12)}}
.formats.light .mini-h{{color:#0c1b33}}
.formats.light .mini-u{{color:#51617e}}
.formats.light .mini-qr{{border:1px solid #e3e9f4}}
</style>
</head>
<body>
<div class="topbar"></div>

<div class="hub">
  <div class="hub-header">
    <div class="hub-logo" translate="no"><img src="/static/img/logo.svg" alt=""/>SMARTEST<span>GUIDE</span></div>
    <div class="hub-hotel">{hotel_name}</div>
    <div class="hub-title">{hub_title}</div>
    <br>
    {f'<a href="{portal_url}" class="portal-link">⚙️ {portal_label}</a>' if portal_url else ''}
    <br>
    <label class="pl-wrap">🌍 {_pl_label}<select id="pl-lang" onchange="setPrintLang(this.value)">{_pl_opts}</select></label>
    <div class="pl-note">{_pl_note}</div>
    <div class="theme-wrap">
      <button id="theme-dark" class="theme-btn active" onclick="setFlyerTheme('dark')">🌙 {'Tmavá' if is_cs else 'Dark'}</button>
      <button id="theme-light" class="theme-btn" onclick="setFlyerTheme('light')">📄 Print-friendly</button>
    </div>
    <div class="theme-note">{'Tmavá = ideální pro PDF a obrazovky · Print-friendly (světlá) šetří inkoust při tisku' if is_cs else 'Dark = best for PDF and screens · Print-friendly (light) saves ink when printing'}</div>
    <div class="press-note">{press_note}</div>
  </div>

  <div class="formats" id="formats">

    <!-- Roll-up -->
    <div class="fmt-card">
      <div class="fmt-preview" onclick="openFormat('rollup')">
        <div class="mini" style="width:68px;height:164px;padding:8px 6px">
          <div class="mini-h pl-h" style="font-size:7px">{_pl_first["h"]}</div>
          <div class="mini-s pl-l" style="font-size:5.5px;text-transform:uppercase">{_pl_first["langs"]}</div>
          <div class="mini-qr"><div id="qr-rollup" style="width:42px;height:42px"></div></div>
          <div class="mini-u" style="font-size:5.5px">smartestguide.com</div>
        </div>
      </div>
      <div class="fmt-info">
        <div class="fmt-name">Roll-up Banner · 850×2000&nbsp;mm</div>
        <div class="fmt-desc">{rollup_desc}</div>
        <button class="fmt-btn" onclick="openFormat('rollup')">{btn_print}</button>
        <button class="fmt-btn fmt-btn2" title="{press_tip}" onclick="openFormat('rollup',1)">{btn_press}</button>
      </div>
    </div>

    <!-- A4 leták ve zvoleném jazyce (anglický se vybere v nabídce jazyků, zvlášť už se nenabízí) -->
    <div class="fmt-card">
      <div class="fmt-preview" onclick="openFormat('{flyer_secondary_url}')">
        <div class="mini" style="width:118px;height:164px">
          <div class="mini-h pl-h" style="font-size:9px">{_pl_first["h"]}</div>
          <div class="mini-s pl-l" style="font-size:6.5px;text-transform:uppercase">{_pl_first["langs"]}</div>
          <div class="mini-qr"><div id="qr-a4-secondary" style="width:64px;height:64px"></div></div>
          <div class="mini-u" style="font-size:6.5px">smartestguide.com</div>
        </div>
      </div>
      <div class="fmt-info">
        <div class="fmt-name">{flyer_secondary_name}</div>
        <div class="fmt-desc">{flyer_secondary_desc}</div>
        <button class="fmt-btn" onclick="openFormat('{flyer_secondary_url}')">{btn_print}</button>
        <button class="fmt-btn fmt-btn2" title="{press_tip}" onclick="openFormat('{flyer_secondary_url}',1)">{btn_press}</button>
      </div>
    </div>

    <!-- QR Plakát -->
    <div class="fmt-card">
      <div class="fmt-preview" onclick="openFormat('qr-poster')">
        <div class="mini" style="width:164px;height:164px;justify-content:center">
          <div class="mini-qr" style="padding:7px">
            <div id="qr-thumb" style="width:126px;height:126px"></div>
            <div style="position:absolute;top:50%;left:50%;transform:translate(-50%,-50%);width:34px;height:34px;border-radius:8px;overflow:hidden;box-shadow:0 0 0 3px #fff"><img src="/static/img/favicon.svg" alt="" style="width:100%;height:100%;display:block"/></div>
          </div>
        </div>
      </div>
      <div class="fmt-info">
        <div class="fmt-name">{qr_poster_label}</div>
        <div class="fmt-desc">{qr_poster_desc}</div>
        <button class="fmt-btn" onclick="openFormat('qr-poster')">{btn_print}</button>
        <button class="fmt-btn fmt-btn2" title="{press_tip}" onclick="openFormat('qr-poster',1)">{btn_press}</button>
      </div>
    </div>

    <!-- A5 leták ve zvoleném jazyce -->
    <div class="fmt-card">
      <div class="fmt-preview" onclick="openFormat('flyer-a5-loc')">
        <!-- A5 je na výšku jako A4 (148 × 210 mm), jen menší – náhled musí odpovídat skutečnému letáku -->
        <div class="mini" style="width:98px;height:139px;padding:9px 8px">
          <div class="mini-h pl-h" style="font-size:7.5px">{_pl_first["h"]}</div>
          <div class="mini-s pl-l" style="font-size:5.5px;text-transform:uppercase">{_pl_first["langs"]}</div>
          <div class="mini-qr"><div id="qr-a5-secondary" style="width:52px;height:52px"></div></div>
          <div class="mini-u" style="font-size:5.5px">smartestguide.com</div>
        </div>
      </div>
      <div class="fmt-info">
        <div class="fmt-name">{'A5 Leták · ' if is_cs else 'A5 Flyer · '}{_pl_span}</div>
        <div class="fmt-desc">{'Kompaktní A5 — na pokoje a stolky.' if is_cs else 'Compact A5 — perfect for rooms and tables.'}</div>
        <button class="fmt-btn" onclick="openFormat('flyer-a5-loc')">{btn_print}</button>
        <button class="fmt-btn fmt-btn2" title="{press_tip}" onclick="openFormat('flyer-a5-loc',1)">{btn_press}</button>
      </div>
    </div>
  </div>
</div>

<script>
{qr_js}

window.addEventListener('load', function(){{
  setTimeout(function(){{
    drawQR('qr-thumb', 126);
    drawQR('qr-a4-secondary', 64);
    drawQR('qr-a5-secondary', 52);
    drawQR('qr-rollup', 42);
  }}, 300);
}});

function openFormat(fmt, press){{
  var urls = {{
    'qr-poster': '/api/hotels/{hotel_id}/qr-poster-print',
    'flyer-en':  '/api/hotels/{hotel_id}/flyer-en',
    'flyer-cz':  '/api/hotels/{hotel_id}/flyer-cz',
    'flyer-local': '/api/hotels/{hotel_id}/flyer-local',
    'flyer-a5-en': '/api/hotels/{hotel_id}/flyer-a5-en',
    'flyer-a5-cz': '/api/hotels/{hotel_id}/flyer-a5-cz',
    'flyer-a5-local': '/api/hotels/{hotel_id}/flyer-a5-local',
    'flyer-loc': '/api/hotels/{hotel_id}/flyer?size=a4',
    'flyer-a5-loc': '/api/hotels/{hotel_id}/flyer?size=a5',
    'rollup':    '/api/hotels/{hotel_id}/rollup'
  }};
  var u = urls[fmt];
  if(!u){{ console.error('Neznámý formát:', fmt); return; }}
  // Print-friendly téma platí pro VŠECHNY tiskoviny (leták, rollup, QR poster)
  if(window._flyerTheme==='light'){{
    u += (u.indexOf('?')>=0?'&':'?') + 'theme=light';
  }}
  if(press){{ u += (u.indexOf('?')>=0?'&':'?') + 'press=1'; }}
  // jazyk: roll-up, QR plakát a letáky ve zvoleném jazyce; anglické letáky zůstávají anglicky
  if(fmt==='rollup'||fmt==='qr-poster'||fmt==='flyer-loc'||fmt==='flyer-a5-loc'){{ u += (u.indexOf('?')>=0?'&':'?') + 'lang=' + encodeURIComponent(window._printLang); }}
  window.open(u, '_blank');
}}
window._flyerTheme='dark';
var PL_MAP = {_pl_map};
window._printLang = '{_pl_default}';
function setPrintLang(c){{
  if(!PL_MAP[c]) return;
  window._printLang = c;
  document.querySelectorAll('.pl-name').forEach(function(e){{ e.textContent = PL_MAP[c].n; }});
  document.querySelectorAll('.pl-h').forEach(function(e){{ e.innerHTML = PL_MAP[c].h; }});
  document.querySelectorAll('.pl-l').forEach(function(e){{ e.textContent = PL_MAP[c].l; }});
}}
function setFlyerTheme(t){{
  window._flyerTheme=t;
  document.getElementById('theme-dark').classList.toggle('active', t==='dark');
  document.getElementById('theme-light').classList.toggle('active', t==='light');
  document.getElementById('formats').classList.toggle('light', t==='light');
}}
</script>
</body>
</html>"""

    return HTMLResponse(content=html)

@app.get("/api/hotels/{hotel_id}/room-cards")
def room_qr_cards(hotel_id: str, request: Request, rooms: str = "", lang: str = ""):
    """Arch QR kartiček per pokoj (tisk). ?rooms=101-110,201,3.001 — rozsahy i jednotlivé,
    max 200 kartiček. Každá karta nese guest URL s ?room=<pokoj> (personalizace z PMS).
    ?lang= jazyk textu na kartičce (jako u ostatních tiskovin); výchozí je místní jazyk hotelu."""
    from html import escape as _e
    db = db_load()
    hotel = db["hotels"].get(hotel_id)
    if not hotel:
        _hid, hotel = _resolve_hotel(db, hotel_id)
        if not hotel:
            raise HTTPException(404, "Hotel nenalezen")
        hotel_id = _hid
    base = get_base_url(request)
    guest_url = _guest_url(base, hotel_id, hotel)
    hotel_name = hotel.get("name", "Hotel")
    # parsování seznamu pokojů
    room_list = []
    for part in (rooms or "").split(","):
        part = part.strip()
        if not part:
            continue
        m = re.match(r"^(\d+)\s*-\s*(\d+)$", part)
        if m:
            lo, hi = int(m.group(1)), int(m.group(2))
            if hi >= lo and hi - lo < 500:
                room_list.extend(str(x) for x in range(lo, hi + 1))
        else:
            room_list.append(part[:20])
    room_list = room_list[:200]
    if not room_list:
        return HTMLResponse("<meta charset='utf-8'><body style='font-family:sans-serif;padding:40px'>Zadejte pokoje v URL: <code>?rooms=101-110,201,3.001</code></body>")
    is_cs = (hotel.get("country") or "").upper() in ("CZ", "SK")   # jazyk nápovědy pro hoteliéra, ne kartičky
    # text na kartičce vždy v jazyce tiskoviny (nález testera 24. 11. 2026: nadpis nesmí zůstat anglicky)
    _t = print_i18n.get(lang or get_hotel_local_lang(hotel))
    scan_txt = f'{_t["scan"]} — {_t["tag"]}'
    room_lbl = _t["room"]
    _dir = ' dir="rtl"' if _t["rtl"] else ""
    _lang_opts = "".join(f'<option value="{c}"{" selected" if c == _t["code"] else ""}>{n}</option>' for c, n in print_i18n.options())
    from urllib.parse import quote as _q
    _room_url = guest_url + ("&" if "?" in guest_url else "?") + "room="
    cards = "".join(f"""
    <div class="cardx">
      <div class="ctop"><div class="cbrand">{_e(hotel_name)}</div></div>
      <div class="cqr"><div class="qrh" data-url="{_e(_room_url + _q(r, safe=''))}"></div></div>
      <div class="croom"{_dir}>{room_lbl} <b>{_e(r)}</b></div>
      <div class="cscan"{_dir}>{scan_txt}</div>
      <div class="csg" translate="no"><img src="/static/img/logo-inverse.svg" alt=""/>SmartestGuide</div>
    </div>""" for r in room_list)
    html = f"""<!DOCTYPE html><html><head><meta charset="utf-8">
<title>{_print_title("SMARTEST GUIDE", "kartičky do pokojů", hotel_name)}</title>
<link rel="icon" type="image/svg+xml" href="/static/img/favicon.svg"/>
<link rel="stylesheet" href="/static/fonts/fonts.css">
<script src="https://cdn.jsdelivr.net/npm/qrcode-generator@1.4.4/qrcode.js"></script>
<style>*{{box-sizing:border-box;-webkit-print-color-adjust:exact;print-color-adjust:exact}}
body{{margin:0;background:#f6f8fc;font-family:'Manrope',sans-serif;padding:24px}}
.btn{{position:fixed;top:16px;right:16px;border:none;border-radius:8px;padding:10px 18px;font-weight:700;font-size:14px;cursor:pointer;background:#2c5fae;color:#fff;z-index:10}}
.hint{{max-width:760px;margin:0 auto 16px;font-size:13px;color:#51617e}}
.sheet{{display:grid;grid-template-columns:repeat(2, 85mm);gap:6mm;justify-content:center}}
.cardx{{width:85mm;height:54mm;background:#0c1b33;border-radius:4mm;padding:5mm;display:flex;flex-direction:column;align-items:center;position:relative;overflow:hidden;break-inside:avoid;page-break-inside:avoid}}
.ctop{{display:flex;align-items:center;gap:2.5mm;align-self:flex-start}}
.ctop img{{width:6mm;height:6mm;display:block}}
.cbrand{{font-family:'Sora',sans-serif;font-weight:800;font-size:4.4mm;color:#fff;line-height:1.15;max-width:46mm}}
.csg{{position:absolute;right:5mm;bottom:3.5mm;display:flex;align-items:center;gap:1.2mm;font-family:'Sora',sans-serif;font-weight:700;font-size:2.2mm;color:#8ea3c4;opacity:.9}}
.csg img{{width:3mm;height:3mm;display:block;opacity:.85}}
.cqr{{position:absolute;right:5mm;top:50%;transform:translateY(-50%);background:#fff;border-radius:2.5mm;padding:2mm}}
.qrh{{width:26mm;height:26mm}}
.croom{{position:absolute;left:5mm;top:20mm;font-family:'Sora',sans-serif;font-size:5.6mm;color:#fff;font-weight:400}}
.croom b{{font-weight:800;color:#2fd0d8}}
.cscan{{position:absolute;left:5mm;bottom:5mm;font-size:2.8mm;color:#c6d4ec;max-width:44mm;line-height:1.35}}
@media print{{.btn,.hint{{display:none}}body{{background:#fff;padding:0}}.sheet{{gap:4mm}}@page{{margin:8mm}}}}
</style></head><body>
<button class="btn" onclick="window.print()">🖨️ Tisknout / PDF</button>
<div class="hint">{'Kartičky 85×54 mm (vizitkový formát) — vytiskněte, rozstříhejte a umístěte na pokoje. QR každé kartičky nese číslo pokoje → Alex zná pobyt hosta.' if is_cs else 'Cards 85×54 mm (business-card size) — print, cut and place in rooms. Each QR carries the room number → Alex knows the guest stay.'} ({len(room_list)})
 &nbsp;·&nbsp; {'Jazyk kartiček' if is_cs else 'Card language'}: <select onchange="var u=new URL(location.href);u.searchParams.set('lang',this.value);location.href=u.toString()">{_lang_opts}</select></div>
<div class="sheet">{cards}</div>
<script>
(function(){{function draw(){{if(!window.qrcode){{setTimeout(draw,120);return;}}
document.querySelectorAll('.qrh').forEach(function(h){{
var qr=window.qrcode(0,'M');qr.addData(h.getAttribute('data-url'));qr.make();
var n=qr.getModuleCount(),S=98,cell=S/n,r='';
for(var i=0;i<n;i++)for(var j=0;j<n;j++)if(qr.isDark(i,j))r+='<rect x="'+(j*cell).toFixed(2)+'" y="'+(i*cell).toFixed(2)+'" width="'+(cell+0.4).toFixed(2)+'" height="'+(cell+0.4).toFixed(2)+'" fill="#0c1b33"/>';
h.innerHTML='<svg width="100%" height="100%" viewBox="0 0 '+S+' '+S+'" shape-rendering="crispEdges" xmlns="http://www.w3.org/2000/svg">'+r+'</svg>';}});}}draw();}})();
</script></body></html>"""
    return HTMLResponse(content=html)

_PRINT_KIT_JS = r"""<script>
(function(){var W=__W__,H=__H__,B=__B__,M=__M__,P=__P__,MM=96/25.4,st=null;
function build(){var sheet=document.getElementById('sg-sheet'),art=document.getElementById('sg-art');if(!sheet||!art)return;
if(st){st.remove();st=null;}
var inn=art.querySelector('.sg-in'),a=H/W,s0=art.style.cssText,i0=inn?inn.style.cssText:'';
art.style.minHeight='0';art.style.height='auto';art.style.border='none';
if(inn){inn.style.minHeight='0';inn.style.height='auto';}
var w=art.offsetWidth,h=art.offsetHeight;
for(var i=0;i<4&&h>w*a+0.5;i++){w=Math.ceil(h/a);art.style.width=w+'px';h=art.offsetHeight;}
art.style.cssText=s0;if(inn)inn.style.cssText=i0;
var k=W*MM/w,b=B*MM/k,hh=w*a;
var css='#sg-sheet{position:relative!important;overflow:hidden!important;background:#fff!important;flex:none!important;margin:0!important;width:'+(W+2*M)+'mm!important;height:calc('+(H+2*M)+'mm - 1px)!important}'
+'#sg-art{position:absolute!important;left:'+(M-B)+'mm!important;top:'+(M-B)+'mm!important;margin:0!important;width:'+(w+2*b)+'px!important;height:'+(hh+2*b)+'px!important;min-height:0!important;padding:'+b+'px!important;border:none!important;border-radius:0!important;box-shadow:none!important;transform-origin:0 0!important;transform:scale('+k+')!important}'
+'#sg-art .sg-in{min-height:'+hh+'px!important;height:'+hh+'px!important}'
+'#sg-art .sg-edge{height:'+(4+b)+'px!important}';
if(P){var z=Math.min(1,(window.innerWidth-48)/((W+2*M)*MM));css+='@media screen{#sg-sheet{zoom:'+z+'}}';}
else{css='@media print{'+css+'}';}
st=document.createElement('style');st.textContent=css;document.head.appendChild(st);
if(P&&!sheet.querySelector('.sg-mark')){var t=0.15;
function mk(l,tp,wd,ht){var d=document.createElement('div');d.className='sg-mark';d.style.cssText='left:'+l+'mm;top:'+tp+'mm;width:'+wd+'mm;height:'+ht+'mm';sheet.appendChild(d);}
[M,M+W].forEach(function(x,ix){[M,M+H].forEach(function(y,iy){mk(ix?x+4:x-9,y-t/2,5,t);mk(x-t/2,iy?y+4:y-9,t,5);});});
var cs=/^(cs|sk)/i.test(navigator.language||''),n=document.createElement('div');n.className='sg-hint';
document.title+=cs?' – data pro tiskárnu':' – print-shop file';
var par=cs?'čistý formát '+W+' × '+H+' mm, spadávka 3 mm, ořezové značky':'trim size '+W+' × '+H+' mm, 3 mm bleed, crop marks';
function el(tag,cls,txt){var e=document.createElement(tag);e.className=cls;e.textContent=txt;n.appendChild(e);return e;}
el('div','sg-hint-t',cs?'Data pro tiskárnu':'Print-shop file');
el('div','sg-hint-x',(cs?'1. Uložte jako PDF – v okně tisku zvolte „Uložit jako PDF“, okraje: žádné, grafika na pozadí: zapnuto. 2. Uložené PDF pošlete tiskárně jako přílohu e-mailu. ('+par+')__NCS__'
:'1. Save as PDF – in the print dialog choose “Save as PDF”, margins: none, background graphics: on. 2. Send the saved PDF to your print shop as an e-mail attachment. ('+par+')__NEN__'));
var bx=document.createElement('div');bx.className='sg-hint-b';n.appendChild(bx);
var b1=document.createElement('button');b1.type='button';b1.className='sg-hb';b1.textContent=cs?'💾 Uložit jako PDF':'💾 Save as PDF';b1.onclick=function(){window.print();};bx.appendChild(b1);
var b2=document.createElement('a');b2.className='sg-hb sg-hb2';b2.textContent=cs?'✉️ Napsat e-mail tiskárně':'✉️ E-mail the print shop';
b2.href='mailto:?subject='+encodeURIComponent(document.title)+'&body='+encodeURIComponent(cs?'Dobrý den,\n\nv příloze posílám tisková data (PDF): '+par+'.\n\nDěkuji':'Hello,\n\nplease find the print-ready PDF attached: '+par+'.\n\nThank you');
b2.title=cs?'Otevře nový e-mail s předvyplněným textem. Uložené PDF k němu přiložte sami.':'Opens a new e-mail with the text filled in. Attach the saved PDF yourself.';bx.appendChild(b2);
document.body.appendChild(n);}}
if(document.fonts&&document.fonts.ready)document.fonts.ready.then(build);
window.addEventListener('load',function(){setTimeout(build,350);});
if(P)window.addEventListener('resize',build);
})();
</script>"""

def _print_kit(w_mm: float, h_mm: float, press: bool = False, note_cs: str = "", note_en: str = "") -> tuple:
    """Společná tisková vrstva tiskovin: (CSS do <head>, <script> před </body>).
    Tiskovina = #sg-sheet > #sg-art (vnitřek .sg-in, horní pruh .sg-edge).
    Běžný tisk: tiskovina se přesně vejde na jednu stránku čistého formátu w×h mm.
    press=True: data pro tiskárnu – arch o 10 mm větší na každé straně, spadávka 3 mm, ořezové značky."""
    b, m = (3, 10) if press else (0, 0)
    css = ("@page{size:%gmm %gmm;margin:0}" % (w_mm + 2 * m, h_mm + 2 * m)
           + "@media print{html,body{margin:0!important;padding:0!important;display:block!important;background:#fff!important}"
             ".btn,.sg-hint{display:none!important}#sg-sheet{box-shadow:none!important}}"
           + ".sg-mark{position:absolute;background:#000;z-index:5}"
           + ".sg-hint{position:fixed;left:50%;bottom:14px;transform:translateX(-50%);width:max-content;max-width:92vw;background:#0c1b33;color:#fff;"
             "border:2px solid #2fd0d8;border-radius:14px;padding:14px 20px;font-size:14px;line-height:1.5;text-align:center;box-shadow:0 10px 30px rgba(12,27,51,.35);z-index:20}"
           + ".sg-hint-t{font-size:16px;font-weight:800;color:#2fd0d8;margin-bottom:4px}.sg-hint-x{max-width:640px;margin:0 auto}"
           + ".sg-hint-b{display:flex;flex-wrap:wrap;gap:10px;justify-content:center;margin-top:10px}"
           + ".sg-hb{border:none;border-radius:99px;padding:9px 18px;font:700 14px 'Manrope',sans-serif;cursor:pointer;background:#2fd0d8;color:#0c1b33;text-decoration:none;display:inline-block}"
           + ".sg-hb2{background:#fff}")
    if press:
        css += "@media screen{body{padding:64px 24px 230px!important}#sg-sheet{box-shadow:0 6px 30px rgba(12,27,51,.18)}}"
    js = (_PRINT_KIT_JS.replace("__W__", "%g" % w_mm).replace("__H__", "%g" % h_mm)
          .replace("__B__", str(b)).replace("__M__", str(m)).replace("__P__", "1" if press else "0")
          .replace("__NCS__", (" " + note_cs) if note_cs else "").replace("__NEN__", (" " + note_en) if note_en else ""))
    return css, js

# QR Plakát — print view
@app.get("/api/hotels/{hotel_id}/qr-poster-print")
def qr_poster_print(hotel_id: str, request: Request, theme: str = "dark", press: int = 0, lang: str = "en"):
    db = db_load()
    hotel = db["hotels"].get(hotel_id)
    if not hotel:
        raise HTTPException(404, "Hotel nenalezen")
    base = get_base_url(request)
    guest_url = _guest_url(base, hotel_id, hotel)
    hotel_name = hotel.get("name", "Hotel")
    return HTMLResponse(content=_render_qr_poster(hotel_name, guest_url, theme=theme, press=bool(press), lang=lang))

def _render_qr_poster(hotel_name: str, guest_url: str, theme: str = "dark", press: bool = False, lang: str = "en") -> str:
    light = (theme == "light")
    _pk_css, _pk_js = _print_kit(210, 210, press)
    _t = print_i18n.get(lang)
    _dir = ' dir="rtl"' if _t["rtl"] else ""
    _ls = "0" if _t["rtl"] else ".22em"
    _t_tag, _t_long, _t_noapp, _t_langs = _t["tag"], _t["long"], _t["noapp"], _t["langs"]
    _pq = ("&press=1" if press else "") + "&lang=" + _t["code"]
    c_page   = "#f6f8fc"   # okolí stránky: vždy světlé, téma mění jen tiskovinu
    c_bg     = "#ffffff" if light else "#0c1b33"
    c_ink    = "#0c1b33" if light else "#ffffff"
    c_dim    = "#555555" if light else "#9ba0c0"
    c_teal   = "#2c5fae" if light else "#2fd0d8"
    c_qrcard = "#ffffff"
    c_qrfill = "#0c1b33"      # tmavý QR na bílé = nejspolehlivější sken/tisk
    c_badge  = "#ffffff" if light else "#0c1b33"
    _tt = "dark" if light else "light"
    _tl = "🌙 Tmavá verze" if light else "☀️ Světlá (šetří inkoust)"
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8">
<title>{_print_title("SMARTEST GUIDE", "QR plakát", hotel_name)}</title>
<link rel="stylesheet" href="/static/fonts/fonts.css">
<script src="https://cdn.jsdelivr.net/npm/qrcode-generator@1.4.4/qrcode.js"></script>
<style>*{{box-sizing:border-box;-webkit-print-color-adjust:exact;print-color-adjust:exact}}body{{margin:0;background:{c_page};display:flex;justify-content:center;padding:32px;font-family:'Manrope',sans-serif}}
.btn{{position:fixed;top:16px;border:none;border-radius:8px;padding:10px 18px;font-weight:700;font-size:14px;cursor:pointer}}
.btn-print{{right:16px;background:#2c5fae;color:#fff}}
.btn-theme{{left:16px;background:#fff;color:#0c1b33;border:1px solid #e3e9f4!important;box-shadow:0 4px 12px rgba(12,27,51,.08)}}
{_pk_css}</style></head>
<body><button class="btn btn-print" onclick="window.print()">🖨️ Tisknout / PDF</button>
<button class="btn btn-theme" onclick="location.href='?theme={_tt}{_pq}'">{_tl}</button>
<div id="sg-sheet"><div id="sg-art"{_dir} style="position:relative;width:800px;height:800px;background:{c_bg};border:1px solid rgba(44,95,174,.35);border-radius:24px;overflow:hidden;box-shadow:0 24px 60px rgba(12,27,51,.22)">
  <div class="sg-edge" style="position:absolute;top:0;left:0;right:0;height:5px;background:linear-gradient(90deg,#2c5fae,#2fd0d8)"></div>
  <div style="position:absolute;top:300px;left:50%;width:620px;height:620px;transform:translateX(-50%);border-radius:50%;background:radial-gradient(closest-side,rgba(47,208,216,.14),transparent 70%);pointer-events:none"></div>
  <div class="sg-in" style="height:100%;display:flex;flex-direction:column;align-items:center;padding:58px 48px 48px;position:relative">
    <div style="font-family:'Sora',sans-serif;font-weight:800;font-size:36px;line-height:1.15;color:{c_ink};text-align:center;max-width:640px">{hotel_name}</div>
    <div style="margin-top:12px;font-size:13px;font-weight:600;letter-spacing:{_ls};text-transform:uppercase;color:{c_teal}">{_t_tag}</div>
    <div style="position:relative;margin-top:22px;padding:22px;background:{c_qrcard};border:1px solid rgba(44,95,174,.4);border-radius:20px;box-shadow:0 0 40px rgba(44,95,174,.12)">
      <div id="qr" style="width:420px;height:420px;display:flex;align-items:center;justify-content:center"></div>
      <div style="position:absolute;top:50%;left:50%;transform:translate(-50%,-50%);width:78px;height:78px;border-radius:16px;overflow:hidden;box-shadow:0 0 0 4px #ffffff"><img src="/static/img/favicon.svg" alt="" style="width:100%;height:100%;display:block"/></div>
    </div>
    <div style="margin-top:30px;font-family:'Sora',sans-serif;font-weight:700;font-size:24px;color:{c_ink};text-align:center">{_t_long}</div>
    <div style="margin-top:10px;font-size:15px;color:{c_dim}">{_t_langs} · {_t_noapp} · 24/7</div>
    <div style="flex:1"></div>
    <div style="width:100%;height:1px;background:linear-gradient(90deg,transparent,rgba(47,208,216,.55),transparent)"></div>
    <div translate="no" style="margin-top:16px;display:flex;align-items:center;gap:8px;font-size:13px;color:{c_dim}"><img src="/static/img/logo{'' if light else '-inverse'}.svg" alt="" style="width:16px;height:16px;display:block;opacity:.85"/><span style="font-family:'Sora',sans-serif;font-weight:700;color:{c_dim}">SmartestGuide</span><span style="opacity:.7">· smartestguide.com</span></div>
  </div>
</div></div>
<script>
(function(){{function draw(){{var h=document.getElementById('qr');if(!h)return;if(!window.qrcode){{setTimeout(draw,120);return;}}
var qr=window.qrcode(0,'H');qr.addData('{guest_url}');qr.make();var n=qr.getModuleCount(),S=420,cell=S/n,r='';
for(var i=0;i<n;i++)for(var j=0;j<n;j++)if(qr.isDark(i,j))r+='<rect x="'+(j*cell).toFixed(2)+'" y="'+(i*cell).toFixed(2)+'" width="'+(cell+0.4).toFixed(2)+'" height="'+(cell+0.4).toFixed(2)+'" fill="{c_qrfill}"/>';
h.innerHTML='<svg width="'+S+'" height="'+S+'" viewBox="0 0 '+S+' '+S+'" shape-rendering="crispEdges" xmlns="http://www.w3.org/2000/svg">'+r+'</svg>';}}draw();}})();
</script>{_pk_js}</body></html>"""

# Mapování country → lokální jazyk letáku
COUNTRY_LANG_MAP = {
    "CZ": "cs", "SK": "sk",
    "DE": "de", "AT": "de", "CH": "de",
    "FR": "fr", "BE": "fr", "LU": "fr",
    "IT": "it",
    "ES": "es", "MX": "es", "AR": "es",
    "PL": "pl",
    "HU": "hu",
    "RU": "ru",
    "UA": "uk",
    "GB": "en", "US": "en", "AU": "en", "IE": "en",
}

def get_hotel_local_lang(hotel: dict) -> str:
    """Vrátí kód lokálního jazyka hotelu dle země. Fallback: en."""
    country = (hotel.get("country") or "").upper().strip()
    return COUNTRY_LANG_MAP.get(country, "en")

def get_flyer_lang_name(lang: str, in_lang: str = None) -> str:
    """Vrátí název jazyka pro zobrazení."""
    return print_i18n.get(lang)["n"]


# 16 reálných vlajek odpovídajících jazykům Alexe (každá právě jednou, žádné duplicity)
# Pořadí = pořadí jazyků v guest appce.
_FLAGS_16 = [
    ("en", '<rect width="24" height="16" fill="#012169"/><path d="M0 0 L24 16 M24 0 L0 16" stroke="#fff" stroke-width="3.2"/><path d="M0 0 L24 16 M24 0 L0 16" stroke="#C8102E" stroke-width="1.6"/><path d="M12 0 V16 M0 8 H24" stroke="#fff" stroke-width="5"/><path d="M12 0 V16 M0 8 H24" stroke="#C8102E" stroke-width="3"/>'),
    ("de", '<rect width="24" height="5.33" fill="#000"/><rect y="5.33" width="24" height="5.33" fill="#DD0000"/><rect y="10.66" width="24" height="5.34" fill="#FFCE00"/>'),
    ("fr", '<rect width="8" height="16" fill="#002395"/><rect x="8" width="8" height="16" fill="#fff"/><rect x="16" width="8" height="16" fill="#ED2939"/>'),
    ("it", '<rect width="8" height="16" fill="#009246"/><rect x="8" width="8" height="16" fill="#fff"/><rect x="16" width="8" height="16" fill="#CE2B37"/>'),
    ("es", '<rect width="24" height="16" fill="#C60B1E"/><rect y="4" width="24" height="8" fill="#FFC400"/>'),
    ("pt", '<rect width="24" height="16" fill="#FF0000"/><rect width="9.6" height="16" fill="#006600"/><circle cx="9.6" cy="8" r="2.3" fill="#FFD700"/>'),
    ("nl", '<rect width="24" height="5.33" fill="#AE1C28"/><rect y="5.33" width="24" height="5.33" fill="#fff"/><rect y="10.66" width="24" height="5.34" fill="#21468B"/>'),
    ("hu", '<rect width="24" height="5.33" fill="#CD2A3E"/><rect y="5.33" width="24" height="5.33" fill="#fff"/><rect y="10.66" width="24" height="5.34" fill="#436F4D"/>'),
    ("pl", '<rect width="24" height="8" fill="#fff"/><rect y="8" width="24" height="8" fill="#DC143C"/>'),
    ("cs", '<rect width="24" height="8" fill="#fff"/><rect y="8" width="24" height="8" fill="#D7141A"/><path d="M0 0 L12 8 L0 16 Z" fill="#11457E"/>'),
    ("uk", '<rect width="24" height="8" fill="#0057B7"/><rect y="8" width="24" height="8" fill="#FFD700"/>'),
    ("se", '<rect width="24" height="16" fill="#006AA7"/><rect x="7" width="2.6" height="16" fill="#FECC00"/><rect y="6.7" width="24" height="2.6" fill="#FECC00"/>'),
    ("dk", '<rect width="24" height="16" fill="#C60C30"/><rect x="7" width="2.6" height="16" fill="#fff"/><rect y="6.7" width="24" height="2.6" fill="#fff"/>'),
    ("no", '<rect width="24" height="16" fill="#BA0C2F"/><rect x="6.4" width="3.8" height="16" fill="#fff"/><rect y="6.1" width="24" height="3.8" fill="#fff"/><rect x="7.3" width="2" height="16" fill="#00205B"/><rect y="7" width="24" height="2" fill="#00205B"/>'),
    ("fi", '<rect width="24" height="16" fill="#fff"/><rect x="7" width="2.6" height="16" fill="#003580"/><rect y="6.7" width="24" height="2.6" fill="#003580"/>'),
    ("gr", '<rect width="24" height="16" fill="#0D5EAF"/><rect y="1.778" width="24" height="1.778" fill="#fff"/><rect y="5.333" width="24" height="1.778" fill="#fff"/><rect y="8.889" width="24" height="1.778" fill="#fff"/><rect y="12.444" width="24" height="1.778" fill="#fff"/><rect width="8.889" height="8.889" fill="#0D5EAF"/><rect x="3.244" width="2.4" height="8.889" fill="#fff"/><rect y="3.244" width="8.889" height="2.4" fill="#fff"/>'),
    ("tr", '<rect width="24" height="16" fill="#E30A17"/><circle cx="9.5" cy="8" r="3.8" fill="#fff"/><circle cx="10.8" cy="8" r="3" fill="#E30A17"/><polygon points="16.9,8 15.615,7.553 15.587,6.193 14.765,7.277 13.463,6.883 14.24,8 13.463,9.117 14.765,8.723 15.587,9.807 15.615,8.447" fill="#fff"/>'),
    ("ja", '<rect width="24" height="16" fill="#fff"/><circle cx="12" cy="8" r="4.8" fill="#BC002D"/>'),
    ("zh", '<rect width="24" height="16" fill="#DE2910"/><polygon points="5,2.6 5.9,5.2 8.6,5.2 6.4,6.9 7.3,9.6 5,7.9 2.7,9.6 3.6,6.9 1.4,5.2 4.1,5.2" fill="#FFDE00"/>'),
    ("ko", '<rect width="24" height="16" fill="#fff"/><path d="M8.4 8 a3.6 3.6 0 0 1 7.2 0 z" fill="#CD2E3A"/><path d="M8.4 8 a3.6 3.6 0 0 0 7.2 0 z" fill="#0047A0"/>'),
]

def _flags_row(w: int = 30, h: int = 21, shadow: bool = True, light: bool = False) -> str:
    """Vrátí HTML řadu 16 reálných vlajek (bez duplicit). light=True ztmaví obrysy pro tisk na bílé."""
    outline = "rgba(0,0,0,.18)" if light else "rgba(255,255,255,.14)"
    sh = ";box-shadow:0 2px 5px rgba(0,0,0,.5)" if shadow else ""
    out = []
    for _code, inner in _FLAGS_16:
        out.append(
            f'<span style="width:{w}px;height:{h}px;border-radius:3px;overflow:hidden;'
            f'outline:1px solid {outline};outline-offset:-1px;display:inline-block{sh}">'
            f'<svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none">{inner}</svg></span>'
        )
    return "".join(out)


def _render_flyer(hotel_name: str, guest_url: str, lang: str = "en", size: str = "a4", theme: str = "dark", press: bool = False) -> str:
    is_a5 = size == "a5"
    _pk_css, _pk_js = _print_kit(148 if is_a5 else 210, 210 if is_a5 else 297, press)
    _t = print_i18n.get(lang)
    _dir = ' dir="rtl"' if _t["rtl"] else ""
    _ls = "0" if _t["rtl"] else ".2em"
    _lsh = "0" if _t["rtl"] else "-.02em"
    _t_tag, _t_langs = _t["tag"], _t["langs"]
    _pq = ("&press=1" if press else "") + "&lang=" + _t["code"] + ("&size=a5" if is_a5 else "")
    page_size = "A5" if is_a5 else "A4"
    page_w = "148mm" if is_a5 else "210mm"
    page_h = "210mm" if is_a5 else "297mm"
    h1_size = "32px" if is_a5 else "48px"
    qr_size = "140px" if is_a5 else "200px"
    pad = "28px 28px" if is_a5 else "48px 44px"

    # Barvy dle tématu — light = print-friendly (bílé pozadí, tmavý text, úspora inkoustu)
    light = (theme == "light")
    c_bg          = "#ffffff" if light else "#0c1b33"
    c_ink         = "#0c1b33" if light else "#ffffff"   # logo, nadpisy
    c_sub         = "#444444" if light else "#c6d4ec"   # subline
    c_dim         = "#666666" if light else "#9ba0c0"   # název hotelu, drobné
    c_feat        = "#222222" if light else "#dbe4f5"   # texty výhod
    c_teal        = "#2c5fae" if light else "#2fd0d8"   # tyrkysové akcenty
    c_orange      = "#2c5fae" if light else "#2fd0d8"  # brand akcent (dřív oranžová)                             # brand oranžová (obě témata)
    c_qrcard_bg   = "#ffffff"
    c_qrcard_bd   = "rgba(44,95,174,.55)" if light else "rgba(44,95,174,.4)"
    c_qr_fill     = "#0c1b33"   # tmavý QR na bílé = nejspolehlivější sken/tisk
    c_badge_bg    = "#ffffff" if light else "#0c1b33"
    qr_glow       = "" if light else "box-shadow:0 0 30px rgba(44,95,174,.1)"
    badge_glow    = "" if light else ""
    flags_html = """<span style="width:30px;height:21px;border-radius:3px;overflow:hidden;outline:1px solid rgba(255,255,255,.14);outline-offset:-1px;display:inline-block;box-shadow:0 2px 5px rgba(0,0,0,.5)"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="24" height="8" fill="#fff"/><rect y="8" width="24" height="8" fill="#D7141A"/><path d="M0 0 L12 8 L0 16 Z" fill="#11457E"/></svg></span>
<span style="width:30px;height:21px;border-radius:3px;overflow:hidden;outline:1px solid rgba(255,255,255,.14);outline-offset:-1px;display:inline-block;box-shadow:0 2px 5px rgba(0,0,0,.5)"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="24" height="16" fill="#012169"/><path d="M0 0 L24 16 M24 0 L0 16" stroke="#fff" stroke-width="3.2"/><path d="M0 0 L24 16 M24 0 L0 16" stroke="#C8102E" stroke-width="1.6"/><path d="M12 0 V16 M0 8 H24" stroke="#fff" stroke-width="5"/><path d="M12 0 V16 M0 8 H24" stroke="#C8102E" stroke-width="3"/></svg></span>
<span style="width:30px;height:21px;border-radius:3px;overflow:hidden;outline:1px solid rgba(255,255,255,.14);outline-offset:-1px;display:inline-block;box-shadow:0 2px 5px rgba(0,0,0,.5)"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="24" height="16" fill="#000"/><rect y="5.33" width="24" height="5.33" fill="#DD0000"/><rect y="10.66" width="24" height="5.34" fill="#FFCE00"/></svg></span>
<span style="width:30px;height:21px;border-radius:3px;overflow:hidden;outline:1px solid rgba(255,255,255,.14);outline-offset:-1px;display:inline-block;box-shadow:0 2px 5px rgba(0,0,0,.5)"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="8" height="16" fill="#002395"/><rect x="8" width="8" height="16" fill="#fff"/><rect x="16" width="8" height="16" fill="#ED2939"/></svg></span>
<span style="width:30px;height:21px;border-radius:3px;overflow:hidden;outline:1px solid rgba(255,255,255,.14);outline-offset:-1px;display:inline-block;box-shadow:0 2px 5px rgba(0,0,0,.5)"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="24" height="16" fill="#009246"/><rect x="8" width="8" height="16" fill="#fff"/><rect x="16" width="8" height="16" fill="#CE2B37"/></svg></span>
<span style="width:30px;height:21px;border-radius:3px;overflow:hidden;outline:1px solid rgba(255,255,255,.14);outline-offset:-1px;display:inline-block;box-shadow:0 2px 5px rgba(0,0,0,.5)"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="24" height="16" fill="#c60b1e"/><rect y="5.5" width="24" height="5" fill="#ffc400"/></svg></span>
<span style="width:30px;height:21px;border-radius:3px;overflow:hidden;outline:1px solid rgba(255,255,255,.14);outline-offset:-1px;display:inline-block;box-shadow:0 2px 5px rgba(0,0,0,.5)"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="24" height="16" fill="#fff"/><rect y="10.67" width="24" height="5.33" fill="#dc143c"/><rect width="8" height="16" fill="#dc143c"/></svg></span>
<span style="width:30px;height:21px;border-radius:3px;overflow:hidden;outline:1px solid rgba(255,255,255,.14);outline-offset:-1px;display:inline-block;box-shadow:0 2px 5px rgba(0,0,0,.5)"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="8" height="16" fill="#fff"/><rect x="8" width="8" height="16" fill="#0b4ea2"/><rect x="16" width="8" height="16" fill="#fff"/><rect y="6" width="24" height="4" fill="#ee1c25"/></svg></span>
<span style="width:30px;height:21px;border-radius:3px;overflow:hidden;outline:1px solid rgba(255,255,255,.14);outline-offset:-1px;display:inline-block;box-shadow:0 2px 5px rgba(0,0,0,.5)"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="8" height="16" fill="#477050"/><rect x="8" width="8" height="16" fill="#fff"/><rect x="16" width="8" height="16" fill="#ce2939"/></svg></span>
<span style="width:30px;height:21px;border-radius:3px;overflow:hidden;outline:1px solid rgba(255,255,255,.14);outline-offset:-1px;display:inline-block;box-shadow:0 2px 5px rgba(0,0,0,.5)"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="24" height="5.33" fill="#fff"/><rect y="5.33" width="24" height="5.33" fill="#003DA5"/><rect y="10.66" width="24" height="5.34" fill="#fff"/></svg></span>
<span style="width:30px;height:21px;border-radius:3px;overflow:hidden;outline:1px solid rgba(255,255,255,.14);outline-offset:-1px;display:inline-block;box-shadow:0 2px 5px rgba(0,0,0,.5)"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="24" height="16" fill="#EE1C25"/><rect x="4" y="3" width="6" height="10" fill="#FFFF00" rx="3"/></svg></span>
<span style="width:30px;height:21px;border-radius:3px;overflow:hidden;outline:1px solid rgba(255,255,255,.14);outline-offset:-1px;display:inline-block;box-shadow:0 2px 5px rgba(0,0,0,.5)"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="24" height="16" fill="#fff"/><circle cx="12" cy="8" r="5" fill="#BC002D"/></svg></span>
<span style="width:30px;height:21px;border-radius:3px;overflow:hidden;outline:1px solid rgba(255,255,255,.14);outline-offset:-1px;display:inline-block;box-shadow:0 2px 5px rgba(0,0,0,.5)"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="24" height="16" fill="#006C35"/><circle cx="8" cy="8" r="4" fill="#fff"/></svg></span>
<span style="width:30px;height:21px;border-radius:3px;overflow:hidden;outline:1px solid rgba(255,255,255,.14);outline-offset:-1px;display:inline-block;box-shadow:0 2px 5px rgba(0,0,0,.5)"><svg viewBox="0 0 24 16" width="100%" height="100%" preserveAspectRatio="none"><rect width="24" height="5.33" fill="#fff"/><rect y="5.33" width="24" height="5.33" fill="#003DA5"/><rect y="10.66" width="24" height="5.34" fill="#CE1126"/></svg></span>"""

    # 16 reálných vlajek (bez duplicit, přesně dle jazyků Alexe), obrysy dle tématu
    flags_html = _flags_row(30, 21, shadow=True, light=light)

    check = f"""<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="{c_teal}" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>"""

    _alex = '<span style="color:' + c_orange + ';font-weight:600">' + _t["a"] + '</span>'
    headline = _t["h"]
    subline = _t["sub"].replace("{a}", _alex)
    features = _t["f"]
    scan_text = _t["scan"]
    no_app = _t["noapp"]

    feats_html = "".join('<div style="display:flex;gap:12px;align-items:center;font-size:16px;color:' + c_feat + '">' + check + feat + '</div>' for feat in features)

    return f"""<!DOCTYPE html><html><head><meta charset="utf-8">
<title>{_print_title("SMARTEST GUIDE", "leták " + str(size).upper(), hotel_name)}</title>
<link rel="stylesheet" href="/static/fonts/fonts.css">
<script src="https://cdn.jsdelivr.net/npm/qrcode-generator@1.4.4/qrcode.js"></script>
<style>*{{box-sizing:border-box;-webkit-print-color-adjust:exact;print-color-adjust:exact}}
body{{margin:0;background:#f6f8fc;display:flex;justify-content:center;padding:32px;font-family:'Manrope',sans-serif}}
.btn{{position:fixed;top:16px;border:none;border-radius:8px;padding:10px 18px;font-weight:700;font-size:14px;cursor:pointer}}
.btn-print{{right:16px;background:#2c5fae;color:#fff}}
.btn-theme{{left:16px;background:#fff;color:#0c1b33;border:1px solid #e3e9f4!important;box-shadow:0 4px 12px rgba(12,27,51,.08)}}
{_pk_css}</style></head>
<body><button class="btn btn-print" onclick="window.print()">🖨️ Tisknout / PDF</button>
<button class="btn btn-theme" onclick="location.href='?theme={"dark" if light else "light"}{_pq}'">{"🌙 Tmavá verze" if light else "☀️ Světlá (šetří inkoust)"}</button>
<div id="sg-sheet"><div id="sg-art"{_dir} style="width:{page_w};min-height:{page_h};background:{c_bg};position:relative;overflow:hidden;padding:0">
  <div class="sg-edge" style="position:absolute;top:0;left:0;right:0;height:4px;background:linear-gradient(90deg,#2c5fae,#2fd0d8)"></div>
  <div style="position:absolute;top:80px;left:50%;width:500px;height:500px;transform:translateX(-50%);border-radius:50%;background:radial-gradient(closest-side,rgba(47,208,216,.10),transparent 70%);pointer-events:none"></div>
  <div class="sg-in" style="padding:{pad};display:flex;flex-direction:column;align-items:center;text-align:center;min-height:{page_h}">
    <div style="font-family:'Sora',sans-serif;font-weight:800;font-size:28px;line-height:1.2;color:{c_ink};text-align:center;max-width:560px">{hotel_name}</div>
    <div style="margin-top:8px;font-size:11px;font-weight:600;letter-spacing:{_ls};text-transform:uppercase;color:{c_teal}">{_t_tag}</div>
    <h1 style="font-family:'Sora',sans-serif;font-weight:800;font-size:{h1_size};line-height:1.12;letter-spacing:{_lsh};margin:36px 0 0;color:{c_orange}">{headline}</h1>
    <p style="font-size:17px;line-height:1.6;color:{c_sub};max-width:480px;margin:18px 0 0">{subline}</p>
    <div style="display:flex;flex-wrap:wrap;justify-content:center;gap:6px;margin-top:28px;max-width:500px">{flags_html}</div>
    <div style="margin-top:32px;display:flex;flex-direction:column;gap:12px;align-items:flex-start;text-align:start;width:100%;max-width:420px">{feats_html}</div>
    <div style="margin-top:40px;position:relative;padding:18px;background:{c_qrcard_bg};border:1px solid {c_qrcard_bd};border-radius:16px;{qr_glow}">
      <div id="qr-flyer" style="width:{qr_size};height:{qr_size};display:flex;align-items:center;justify-content:center"></div>
      <div style="position:absolute;top:50%;left:50%;transform:translate(-50%,-50%);width:44px;height:44px;border-radius:10px;overflow:hidden;box-shadow:0 0 0 4px #ffffff"><img src="/static/img/favicon.svg" alt="" style="width:100%;height:100%;display:block"/></div>
    </div>
    <div style="margin-top:20px;font-family:'Sora',sans-serif;font-weight:700;font-size:20px;color:{c_ink}">{scan_text}</div>
    <div style="margin-top:6px;font-size:14px;color:{c_dim}">{no_app} · {_t_langs} · 24/7</div>
    <div style="flex:1;min-height:32px"></div>
    <div style="width:100%;height:1px;background:linear-gradient(90deg,transparent,{c_teal},transparent);margin-top:32px;opacity:.5"></div>
    <div translate="no" style="margin-top:12px;display:flex;align-items:center;gap:7px;font-size:12px;color:{c_dim}"><img src="/static/img/logo{'' if light else '-inverse'}.svg" alt="" style="width:14px;height:14px;display:block;opacity:.85"/><span style="font-family:'Sora',sans-serif;font-weight:700;color:{c_dim}">SmartestGuide</span><span style="opacity:.7">· smartestguide.com</span></div>
  </div>
</div></div>
{_pk_js}
<script>
(function(){{function draw(){{var h=document.getElementById('qr-flyer');if(!h)return;if(!window.qrcode){{setTimeout(draw,120);return;}}
var qr=window.qrcode(0,'H');qr.addData('{guest_url.replace("'", "%27")}');qr.make();var n=qr.getModuleCount(),S=200,cell=S/n,r='';
for(var i=0;i<n;i++)for(var j=0;j<n;j++)if(qr.isDark(i,j))r+='<rect x="'+(j*cell).toFixed(2)+'" y="'+(i*cell).toFixed(2)+'" width="'+(cell+0.4).toFixed(2)+'" height="'+(cell+0.4).toFixed(2)+'" fill="{c_qr_fill}"/>';
h.innerHTML='<svg width="'+S+'" height="'+S+'" viewBox="0 0 '+S+' '+S+'" shape-rendering="crispEdges" xmlns="http://www.w3.org/2000/svg">'+r+'</svg>';}}draw();}})();
</script></body></html>"""

def _render_rollup(hotel_name: str, guest_url: str, theme: str = "dark", press: bool = False, lang: str = "en") -> str:
    light = (theme == "light")
    _t = print_i18n.get(lang)
    _dir = ' dir="rtl"' if _t["rtl"] else ""
    _ls = "0" if _t["rtl"] else ".2em"
    _lsh = "0" if _t["rtl"] else "-.02em"
    _t_tag, _t_scan, _t_noapp, _t_langs = _t["tag"], _t["scan"], _t["noapp"], _t["langs"]
    # běžný tisk = zmenšenina 85×200 mm na kontrolu, data pro tiskárnu = skutečná velikost 850×2000 mm
    _pk_css, _pk_js = _print_kit(850 if press else 85, 2000 if press else 200, press,
        note_cs="Spodních asi 100 mm zůstává v kazetě stojanu, proto je tam jen pozadí – přesný rozměr si ověřte u dodavatele roll-upu.",
        note_en="The bottom 100 mm or so stays inside the stand cassette, so it only carries background – check the exact size with your roll-up supplier.")
    _pq = ("&press=1" if press else "") + "&lang=" + _t["code"]
    _pad = "36px 28px 76px" if press else "36px 28px"
    c_orange = "#2c5fae" if light else "#2fd0d8"  # brand akcent (název proměnné historický)
    _alex = '<span style="color:' + c_orange + ';font-weight:600">' + _t["a"] + '</span>'
    if _t["code"] == "en":
        _h1, _h1_size = "Your<br>personal<br>AI<br>concierge", 36
        _sub = "Let " + _alex + " answer every question — instantly, in your language, around the clock."
    else:
        # nadpis na dva řádky; velikost podle nejdelšího řádku, aby se vešel do šířky plachty
        _h1 = _t["h"]
        _wide = 1.9 if _t["code"] in ("ja", "zh", "ko") else 1.0
        _longest = max(len(x) * _wide for x in _h1.split("<br>"))
        _h1_size = max(20, min(34, int(430 / max(_longest, 1))))
        _sub = _t["sub"].replace("{a}", _alex)
    c_page   = "#f6f8fc"   # okolí stránky: vždy světlé, téma mění jen tiskovinu
    c_bg     = "#ffffff" if light else "#0c1b33"
    c_ink    = "#0c1b33" if light else "#ffffff"
    c_sub    = "#333333" if light else "#c6d4ec"
    c_dim    = "#555555" if light else "#9ba0c0"
    c_teal   = "#2c5fae" if light else "#2fd0d8"
    c_qrcard = "#ffffff"
    c_qrfill = "#0c1b33"
    c_badge  = "#ffffff" if light else "#0c1b33"
    flags_html = _flags_row(28, 20, shadow=False, light=light)
    _tt = "dark" if light else "light"
    _tl = "🌙 Tmavá verze" if light else "☀️ Světlá (šetří inkoust)"

    return f"""<!DOCTYPE html><html><head><meta charset="utf-8">
<title>{_print_title("SMARTEST GUIDE", "roll-up", hotel_name)}</title>
<link rel="stylesheet" href="/static/fonts/fonts.css">
<script src="https://cdn.jsdelivr.net/npm/qrcode-generator@1.4.4/qrcode.js"></script>
<style>*{{box-sizing:border-box;-webkit-print-color-adjust:exact;print-color-adjust:exact}}
body{{margin:0;background:{c_page};display:flex;justify-content:center;padding:32px;font-family:'Manrope',sans-serif}}
.btn{{position:fixed;top:16px;border:none;border-radius:8px;padding:10px 18px;font-weight:700;font-size:14px;cursor:pointer}}
.btn-print{{right:16px;background:#2c5fae;color:#fff}}
.btn-theme{{left:16px;background:#fff;color:#0c1b33;border:1px solid #e3e9f4!important;box-shadow:0 4px 12px rgba(12,27,51,.08)}}
{_pk_css}</style></head>
<body><button class="btn btn-print" onclick="window.print()">🖨️ Tisknout / PDF</button>
<button class="btn btn-theme" onclick="location.href='?theme={_tt}{_pq}'">{_tl}</button>
<div id="sg-sheet"><div id="sg-art"{_dir} style="width:340px;background:{c_bg};position:relative;overflow:hidden;padding:0;border:1px solid rgba(44,95,174,.3);border-radius:12px;box-shadow:0 18px 48px rgba(12,27,51,.22)">
  <div class="sg-edge" style="position:absolute;top:0;left:0;right:0;height:4px;background:linear-gradient(90deg,#2c5fae,#2fd0d8)"></div>
  <div style="position:absolute;top:120px;left:50%;width:400px;height:400px;transform:translateX(-50%);border-radius:50%;background:radial-gradient(closest-side,rgba(47,208,216,.10),transparent 70%);pointer-events:none"></div>
  <div class="sg-in" style="padding:{_pad};display:flex;flex-direction:column;align-items:center;text-align:center">
    <div style="font-family:'Sora',sans-serif;font-weight:800;font-size:24px;line-height:1.2;color:{c_ink};text-align:center;max-width:290px">{hotel_name}</div>
    <div style="margin-top:6px;font-size:9px;font-weight:600;letter-spacing:{_ls};text-transform:uppercase;color:{c_teal}">{_t_tag}</div>
    <h1 style="font-family:'Sora',sans-serif;font-weight:800;font-size:{_h1_size}px;line-height:1.12;letter-spacing:{_lsh};margin:28px 0 0;color:{c_orange}">{_h1}</h1>
    <p style="font-size:14px;line-height:1.6;color:{c_sub};margin:16px 0 0">{_sub}</p>
    <div style="display:flex;flex-wrap:wrap;justify-content:center;gap:5px;margin-top:22px;max-width:300px">{flags_html}</div>
    <div style="margin-top:28px;position:relative;padding:14px;background:{c_qrcard};border:1px solid rgba(44,95,174,.4);border-radius:14px;box-shadow:0 0 24px rgba(44,95,174,.1)">
      <div id="qr-rollup" style="width:180px;height:180px;display:flex;align-items:center;justify-content:center"></div>
      <div style="position:absolute;top:50%;left:50%;transform:translate(-50%,-50%);width:42px;height:42px;border-radius:9px;overflow:hidden;box-shadow:0 0 0 3px #ffffff"><img src="/static/img/favicon.svg" alt="" style="width:100%;height:100%;display:block"/></div>
    </div>
    <div style="margin-top:18px;font-family:'Sora',sans-serif;font-weight:700;font-size:18px;color:{c_ink}">{_t_scan}</div>
    <div style="margin-top:5px;font-size:13px;color:{c_dim}">{_t_langs} · {_t_noapp} · 24/7</div>
    <div style="flex:1"></div>
    <div style="width:100%;height:1px;background:linear-gradient(90deg,transparent,rgba(0,212,170,.4),transparent);margin-top:32px"></div>
    <div translate="no" style="margin-top:10px;display:flex;align-items:center;gap:6px;font-size:11px;color:{c_dim}"><img src="/static/img/logo{'' if light else '-inverse'}.svg" alt="" style="width:13px;height:13px;display:block;opacity:.85"/><span style="font-family:'Sora',sans-serif;font-weight:700;color:{c_dim}">SmartestGuide</span><span style="opacity:.7">· smartestguide.com</span></div>
  </div>
</div></div>
{_pk_js}
<script>
(function(){{function draw(){{var h=document.getElementById('qr-rollup');if(!h)return;if(!window.qrcode){{setTimeout(draw,120);return;}}
var qr=window.qrcode(0,'H');qr.addData('{guest_url}');qr.make();var n=qr.getModuleCount(),S=180,cell=S/n,r='';
for(var i=0;i<n;i++)for(var j=0;j<n;j++)if(qr.isDark(i,j))r+='<rect x="'+(j*cell).toFixed(2)+'" y="'+(i*cell).toFixed(2)+'" width="'+(cell+0.4).toFixed(2)+'" height="'+(cell+0.4).toFixed(2)+'" fill="{c_qrfill}"/>';
h.innerHTML='<svg width="'+S+'" height="'+S+'" viewBox="0 0 '+S+' '+S+'" shape-rendering="crispEdges" xmlns="http://www.w3.org/2000/svg">'+r+'</svg>';}}draw();}})();
</script></body></html>"""

def _flyer_theme(theme: str) -> str:
    return "light" if (theme or "").lower() in ("light", "print", "svetla", "světlá") else "dark"

@app.get("/api/hotels/{hotel_id}/flyer-en")
def flyer_en(hotel_id: str, request: Request, theme: str = "dark", press: int = 0):
    db = db_load(); hotel = db["hotels"].get(hotel_id)
    if not hotel: raise HTTPException(404, "Hotel nenalezen")
    base = get_base_url(request)
    return HTMLResponse(content=_render_flyer(hotel.get("name","Hotel"), _guest_url(base, hotel_id, hotel), "en", theme=_flyer_theme(theme), press=bool(press)))

@app.get("/api/hotels/{hotel_id}/flyer-cz")
def flyer_cz(hotel_id: str, request: Request, theme: str = "dark", press: int = 0):
    db = db_load(); hotel = db["hotels"].get(hotel_id)
    if not hotel: raise HTTPException(404, "Hotel nenalezen")
    base = get_base_url(request)
    try:
        html = _render_flyer(hotel.get("name","Hotel"), _guest_url(base, hotel_id, hotel), "cs", theme=_flyer_theme(theme), press=bool(press))
        if not html:
            return HTMLResponse(content="<h1>Render vrátil prázdný string</h1>", status_code=500)
        return HTMLResponse(content=html)
    except Exception as e:
        import traceback
        err = traceback.format_exc()
        logging.error("flyer-cz error: %s", err)
        return HTMLResponse(content=f"<pre>CHYBA:\n{err}</pre>", status_code=500)

@app.get("/api/hotels/{hotel_id}/flyer-local")
def flyer_local(hotel_id: str, request: Request, theme: str = "dark", press: int = 0):
    """Leták v lokálním jazyce hotelu."""
    db = db_load(); hotel = db["hotels"].get(hotel_id)
    if not hotel: raise HTTPException(404, "Hotel nenalezen")
    base = get_base_url(request)
    lang = get_hotel_local_lang(hotel)
    return HTMLResponse(content=_render_flyer(hotel.get("name","Hotel"), _guest_url(base, hotel_id, hotel), lang, theme=_flyer_theme(theme), press=bool(press)))

@app.get("/api/hotels/{hotel_id}/flyer")
def flyer_any(hotel_id: str, request: Request, lang: str = "en", size: str = "a4", theme: str = "dark", press: int = 0):
    """Leták v libovolném jazyce z print_i18n; size = a4 nebo a5."""
    db = db_load(); hotel = db["hotels"].get(hotel_id)
    if not hotel: raise HTTPException(404, "Hotel nenalezen")
    base = get_base_url(request)
    return HTMLResponse(content=_render_flyer(hotel.get("name","Hotel"), _guest_url(base, hotel_id, hotel), lang,
                                              size=("a5" if (size or "").lower() == "a5" else "a4"), theme=_flyer_theme(theme), press=bool(press)))

@app.get("/api/hotels/{hotel_id}/flyer-a5-en")
def flyer_a5_en(hotel_id: str, request: Request, theme: str = "dark", press: int = 0):
    db = db_load(); hotel = db["hotels"].get(hotel_id)
    if not hotel: raise HTTPException(404, "Hotel nenalezen")
    base = get_base_url(request)
    return HTMLResponse(content=_render_flyer(hotel.get("name","Hotel"), _guest_url(base, hotel_id, hotel), "en", size="a5", theme=_flyer_theme(theme), press=bool(press)))

@app.get("/api/hotels/{hotel_id}/flyer-a5-cz")
def flyer_a5_cz(hotel_id: str, request: Request, theme: str = "dark", press: int = 0):
    db = db_load(); hotel = db["hotels"].get(hotel_id)
    if not hotel: raise HTTPException(404, "Hotel nenalezen")
    base = get_base_url(request)
    return HTMLResponse(content=_render_flyer(hotel.get("name","Hotel"), _guest_url(base, hotel_id, hotel), "cs", size="a5", theme=_flyer_theme(theme), press=bool(press)))

@app.get("/api/hotels/{hotel_id}/flyer-a5-local")
def flyer_a5_local(hotel_id: str, request: Request, theme: str = "dark", press: int = 0):
    """A5 leták v lokálním jazyce hotelu."""
    db = db_load(); hotel = db["hotels"].get(hotel_id)
    if not hotel: raise HTTPException(404, "Hotel nenalezen")
    base = get_base_url(request)
    lang = get_hotel_local_lang(hotel)
    return HTMLResponse(content=_render_flyer(hotel.get("name","Hotel"), _guest_url(base, hotel_id, hotel), lang, size="a5", theme=_flyer_theme(theme), press=bool(press)))

@app.get("/api/hotels/{hotel_id}/rollup")
def rollup(hotel_id: str, request: Request, theme: str = "dark", press: int = 0, lang: str = "en"):
    db = db_load(); hotel = db["hotels"].get(hotel_id)
    if not hotel: raise HTTPException(404, "Hotel nenalezen")
    base = get_base_url(request)
    return HTMLResponse(content=_render_rollup(hotel.get("name","Hotel"), _guest_url(base, hotel_id, hotel), theme=_flyer_theme(theme), press=bool(press), lang=lang))

    html = f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>QR plakát — {hotel_name}</title>
<link rel="stylesheet" href="/static/fonts/fonts.css">
<script src="https://cdn.jsdelivr.net/npm/qrcode-generator@1.4.4/qrcode.js"></script>
<style>
  *{{box-sizing:border-box;-webkit-print-color-adjust:exact;print-color-adjust:exact}}
  body{{margin:0;background:#f6f8fc;font-family:'Manrope',sans-serif;display:flex;justify-content:center;align-items:flex-start;padding:32px;min-height:100vh}}
  @media print{{body{{background:#fff;padding:0;display:block}} @page{{margin:0}}}}
  .print-btn{{position:fixed;top:20px;right:20px;background:#2c5fae;color:#fff;border:none;border-radius:10px;padding:12px 22px;font-family:'Manrope',sans-serif;font-size:14px;font-weight:700;cursor:pointer;z-index:100;box-shadow:0 4px 16px rgba(44,95,174,.4)}}
  .print-btn:hover{{opacity:.88}}
  @media print{{.print-btn{{display:none}}}}
</style>
</head>
<body>
<button class="print-btn" onclick="window.print()">🖨️ Tisknout / Uložit PDF</button>
<div style="position:relative;width:800px;height:800px;background:#0c1b33;border:1px solid rgba(44,95,174,.35);border-radius:24px;overflow:hidden;box-shadow:0 24px 60px rgba(12,27,51,.22)">
  <div style="position:absolute;top:0;left:0;right:0;height:5px;background:linear-gradient(90deg,#2c5fae,#2fd0d8)"></div>
  <div style="position:absolute;top:300px;left:50%;width:620px;height:620px;transform:translateX(-50%);border-radius:50%;background:radial-gradient(closest-side,rgba(47,208,216,.14),transparent 70%);pointer-events:none"></div>
  <div style="position:relative;height:100%;display:flex;flex-direction:column;align-items:center;padding:58px 48px 48px">
    <div translate="no" style="display:flex;align-items:center;gap:10px;font-family:'Sora',sans-serif;font-weight:800;font-size:34px;letter-spacing:-.02em;color:#ffffff"><img src="/static/img/logo-inverse.svg" alt="" style="width:36px;height:36px;display:block"/>SmartestGuide</div>
    <div style="margin-top:10px;font-size:13px;font-weight:600;letter-spacing:.22em;text-transform:uppercase;color:#2fd0d8">AI Concierge for Hotels</div>
    <div style="margin-top:26px;font-family:'Sora',sans-serif;font-weight:700;font-size:22px;color:#ffffff;text-align:center">{hotel_name}</div>
    <div style="position:relative;margin-top:22px;padding:22px;background:#ffffff;border-radius:20px;box-shadow:0 0 40px rgba(44,95,174,.15)">
      <div id="sg-qr-holder" style="width:420px;height:420px;display:flex;align-items:center;justify-content:center"></div>
      <div style="position:absolute;top:50%;left:50%;transform:translate(-50%,-50%);width:78px;height:78px;border-radius:16px;overflow:hidden;box-shadow:0 0 0 4px #ffffff"><img src="/static/img/favicon.svg" alt="" style="width:100%;height:100%;display:block"/></div>
    </div>
    <div style="margin-top:30px;font-family:'Sora',sans-serif;font-weight:700;font-size:24px;color:#ffffff;text-align:center">Scan for your personal AI concierge</div>
    <div style="margin-top:10px;font-size:15px;color:#9ba0c0;letter-spacing:.02em">100+ languages · No app needed · 24/7</div>
    <div style="flex:1"></div>
    <div style="width:100%;height:1px;background:linear-gradient(90deg,transparent,rgba(47,208,216,.55),transparent)"></div>
    <div style="margin-top:18px;font-size:14px;font-weight:600;color:#2fd0d8;letter-spacing:.04em">smartestguide.com</div>
  </div>
</div>
<script>
(function(){{
  function draw(){{
    var holder = document.getElementById('sg-qr-holder');
    if(!holder) return;
    if(!window.qrcode){{ setTimeout(draw, 120); return; }}
    var url = '{guest_url}';
    var qr = window.qrcode(0, 'H');
    qr.addData(url);
    qr.make();
    var n = qr.getModuleCount();
    var S = 420;
    var cell = S / n;
    var rects = '';
    for(var r=0;r<n;r++){{
      for(var c=0;c<n;c++){{
        if(qr.isDark(r,c)){{
          rects += '<rect x="'+(c*cell).toFixed(2)+'" y="'+(r*cell).toFixed(2)+'" width="'+(cell+0.4).toFixed(2)+'" height="'+(cell+0.4).toFixed(2)+'" fill="#0c1b33"/>';
        }}
      }}
    }}
    holder.innerHTML = '<svg width="'+S+'" height="'+S+'" viewBox="0 0 '+S+' '+S+'" shape-rendering="crispEdges" xmlns="http://www.w3.org/2000/svg">'+rects+'</svg>';
  }}
  draw();
}})();
</script>
</body>
</html>"""

    return HTMLResponse(content=html)

# ─────────────────────────────────────────────
# Ceník
# ─────────────────────────────────────────────
@app.get("/api/pricing-config")
def pricing_config():
    """Veřejná ceníková konfigurace pro landing kalkulačku (bez citlivých údajů)."""
    s = db_get_settings()
    return {
        "pricing_base": s.get("pricing_base", 199),
        "pricing_threshold": s.get("pricing_threshold", 100),
        "pricing_per_bed": s.get("pricing_per_bed", 2),
    }

@app.get("/api/pricing")
def pricing(beds: int):
    if beds <= 0:
        raise HTTPException(400, "Počet lůžek musí být kladný")
    s = db_get_settings()
    base = s.get("pricing_base", 199)
    threshold = s.get("pricing_threshold", 100)
    per_bed = s.get("pricing_per_bed", 2)
    price = base if beds <= threshold else base + (beds - threshold) * per_bed
    price = int(price)
    return {"beds": beds, "monthly_eur": price, "yearly_eur": price * 12,
            "note": "Zaváděcí cena – měsíční předplatné, bez závazku (zrušíte kdykoli)"}

# ─────────────────────────────────────────────
# Kontaktní formulář z landing page ("Got a question?")
# ─────────────────────────────────────────────
CONTACT_TO_EMAIL = os.getenv("CONTACT_TO_EMAIL", "support@smartestguide.com").strip()
# Odesílatel MUSÍ být jiný než cíl: support@ je alias na admin@, a kdyby From=admin@,
# Gmail bere zprávu jako "od sebe sama" a nezobrazí ji v doručené (self-send). noreply@
# je na ověřené doméně, takže přes Brevo projde. Reply-To zůstává host.
CONTACT_FROM_EMAIL = os.getenv("CONTACT_FROM_EMAIL", "noreply@smartestguide.com").strip()

class ContactRequest(BaseModel):
    name: str
    email: str
    message: str
    fax: str = ""                 # past na roboty: skryté pole, člověk ho nevyplní
    elapsed_ms: float | None = None   # ms od načtení stránky do odeslání

@app.post("/api/contact")
async def contact_form(req: ContactRequest, request: Request):
    """Odešle zprávu z landing kontaktního formuláře na support e-mail přes Brevo.
    Reply-To = e-mail odesílatele, ať lze rovnou odpovědět."""
    if not _rate_limit_ok(f"contact:{_client_ip(request)}", max_hits=5, window=3600):
        raise HTTPException(429, "Příliš mnoho zpráv. Zkuste to prosím později.")
    import contact_guard
    if contact_guard.looks_like_bot(req.fax, req.elapsed_ms):
        # Robotovi vracíme stejnou odpověď jako člověku, ať nepozná, že zpráva nikam nešla.
        logging.info("Kontaktní formulář: zpráva zahozena jako robot")
        return {"ok": True}
    name = (req.name or "").strip()
    email = (req.email or "").strip()
    message = (req.message or "").strip()
    if not name or not email or not message:
        raise HTTPException(400, "Vyplňte jméno, e-mail i zprávu.")
    if "@" not in email or "." not in email.split("@")[-1]:
        raise HTTPException(400, "Neplatný e-mail.")
    if len(message) > 5000:
        message = message[:5000]

    brevo_key = os.getenv("BREVO_API_KEY", "")
    if not brevo_key:
        logging.error("Kontaktní formulář: BREVO_API_KEY není nastaven — zpráva se neodešle")
        raise HTTPException(503, "E-mail momentálně nelze odeslat, zkuste to prosím později.")

    import html as _html
    safe_name = _html.escape(name)
    safe_email = _html.escape(email)
    safe_msg = _html.escape(message).replace("\n", "<br>")
    html_body = (
        '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;color:#1a1a2e">'
        '<div style="background:#ff6b00;padding:20px 32px;border-radius:12px 12px 0 0;color:#fff">'
        '<h2 style="margin:0;font-size:18px">📩 Nová zpráva z landing formuláře</h2></div>'
        '<div style="background:#f8f9ff;padding:32px;border-radius:0 0 12px 12px">'
        f'<p style="margin:0 0 8px"><strong>Jméno:</strong> {safe_name}</p>'
        f'<p style="margin:0 0 8px"><strong>E-mail:</strong> <a href="mailto:{safe_email}">{safe_email}</a></p>'
        f'<p style="margin:16px 0 4px"><strong>Zpráva:</strong></p>'
        f'<div style="background:#fff;border:1px solid #e5e7eb;border-radius:8px;padding:16px;line-height:1.6">{safe_msg}</div>'
        '</div></div>'
    )
    text_body = f"Nová zpráva z landing formuláře\n\nJméno: {name}\nE-mail: {email}\n\nZpráva:\n{message}"
    payload = {
        "sender": {"name": "SMARTEST GUIDE web", "email": CONTACT_FROM_EMAIL},
        "to": [{"email": CONTACT_TO_EMAIL}],
        "replyTo": {"email": email, "name": name},
        "subject": f"Dotaz z webu — {name}",
        "htmlContent": html_body,
        "textContent": text_body,
    }
    try:
        import httpx
        async with httpx.AsyncClient() as client:
            r = await client.post("https://api.brevo.com/v3/smtp/email", json=payload,
                headers={"api-key": brevo_key, "Content-Type": "application/json"}, timeout=30)
        if r.status_code in (200, 201):
            logging.info(f"Kontaktní formulář OK -> {CONTACT_TO_EMAIL} (od {email})")
            return {"ok": True}
        logging.error(f"Brevo kontakt CHYBA {r.status_code}: {r.text[:300]}")
        raise HTTPException(502, "Zprávu se nepodařilo odeslat, zkuste to prosím znovu.")
    except HTTPException:
        raise
    except Exception as e:
        logging.error(f"Chyba při odesílání kontaktního e-mailu: {e}")
        raise HTTPException(502, "Zprávu se nepodařilo odeslat, zkuste to prosím znovu.")

# ─────────────────────────────────────────────
# Registrace z landing page + Stripe Checkout
# ─────────────────────────────────────────────
class RegistrationRequest(BaseModel):
    hotel_name: str
    hotel_url: Optional[str] = None
    contact_name: str
    contact_email: str
    contact_phone: Optional[str] = None
    bed_count: Optional[int] = None
    country: Optional[str] = None        # země hotelu (pro DPH/jazyk)
    ico: Optional[str] = None            # fakturační IČO (odběratel)
    dic: Optional[str] = None            # DIČ / VAT ID
    billing_name: Optional[str] = None   # právní/fakturační název
    ref: Optional[str] = None            # referral kód partnera (atribuce provize)
    src: Optional[str] = None            # akviziční kanál ("apaleo" = přišel z Apaleo Store — bez provize)
    source: Optional[str] = None         # „How did you hear about us?" — pro ruční dohledání atribuce

def _norm_ico(x: str) -> str:
    """IČO na porovnání — jen číslice."""
    return re.sub(r'\D', '', x or '')

def _norm_domain(url: str) -> str:
    """Doména webu na porovnání — bez schématu, www a cesty, malými písmeny."""
    u = (url or '').strip().lower()
    u = re.sub(r'^https?://', '', u)
    u = re.sub(r'^www\.', '', u)
    u = u.split('/')[0].split('?')[0].strip()
    return u

@app.post("/api/register")
async def register_hotel(req: RegistrationRequest, request: Request):
    """
    Registrace hotelu z landing page:
    1. Vytvoří hotel v DB (neaktivní)
    2. Vytvoří Stripe Checkout Session s client_reference_id = hotel_id
    3. Vrátí URL pro přesměrování na platbu
    """
    s = db_get_settings()
    stripe_key = s.get("stripe_secret_key", "")
    if not stripe_key:
        raise HTTPException(400, "Stripe není nastaven")

    # 1. Vytvoř hotel v DB
    db = db_load()

    # Ochrana proti duplicitní registraci — zkontroluj email.
    # Archivované (deaktivované) hotely NEBLOKUJÍ — po zrušení se zákazník může vrátit.
    email_lower = req.contact_email.lower().strip()
    existing = [(hid, h) for hid, h in db["hotels"].items()
                if not h.get("archived")
                and ((h.get("email") or "").lower().strip() == email_lower
                     or (h.get("registration_email") or "").lower().strip() == email_lower)]

    for hid_ex, h_ex in existing:
        if h_ex.get("subscription_active"):
            # Hotel s tímto emailem již má aktivní předplatné
            raise HTTPException(409, f"Hotel s emailem {req.contact_email} již má aktivní předplatné. Přihlaste se do portálu nebo kontaktujte podporu.")
        # "Registrace probíhá" blokuje jen při ČERSTVÉM rozdělaném platebním pokusu (skutečný
        # race po platbě, < 1 h). Starou zrušenou/neaktivní registraci klidně povolíme znovu.
        if h_ex.get("stripe_subscription_id"):
            try:
                created = datetime.fromisoformat(h_ex.get("created_at", ""))
                recent = (datetime.utcnow() - created).total_seconds() < 3600
            except Exception:
                recent = False
            if recent:
                raise HTTPException(409, f"Registrace s emailem {req.contact_email} již probíhá. Zkontrolujte svůj email.")

    # Načti aktuální ceník z DB
    pricing_base = int(s.get("pricing_base", 199))
    pricing_threshold = int(s.get("pricing_threshold", 100))
    pricing_per_bed = float(s.get("pricing_per_bed", 2))

    hid = str(uuid.uuid4())
    now = datetime.utcnow().isoformat()
    hotel_token = str(uuid.uuid4()).replace("-", "")
    beds = req.bed_count or 0
    if beds <= pricing_threshold:
        price = pricing_base
    else:
        price = int(pricing_base + (beds - pricing_threshold) * pricing_per_bed)

    hotel = {
        "id": hid,
        "created_at": now,
        "updated_at": now,
        "qr_code_id": str(uuid.uuid4()),
        "hotel_token": hotel_token,
        "subscription_active": False,
        "origin": "automatic",
        "origin_source": "landing_page",
        "name": req.hotel_name,
        "url": req.hotel_url or "",
        "source_url": req.hotel_url or "",
        "email": req.contact_email,
        "phone": req.contact_phone or "",
        "bed_count": beds,
        "registered_bed_count": beds,
        "contact_name": req.contact_name,
        "country": (req.country or "").upper().strip(),
        "ico": (req.ico or "").strip(),
        "dic": (req.dic or "").strip(),
        "billing_name": (req.billing_name or "").strip(),
    }
    # Atribuce provize — pouze přes platný referral kód partnera.
    # Výjimka: hotel z Apaleo Store (src=apaleo) NIKDY nezakládá provizi — lead přivedlo
    # Apaleo, ne partner (i kdyby v prohlížeči zůstal starý ref kód z dřívějška).
    _is_apaleo = (req.src or "").strip().lower() == "apaleo"
    _ref_partner = None if _is_apaleo else _partner_by_ref(db, req.ref)
    hotel["acquired_by"] = _ref_partner["id"] if _ref_partner else "auto"
    hotel["referral_code"] = _norm_ref(req.ref) if _ref_partner else ""
    hotel["acquisition_channel"] = "apaleo_store" if _is_apaleo else ("partner" if _ref_partner else "direct")
    hotel["acquired_at"] = now
    hotel["source"] = (req.source or "").strip()[:40]   # „How did you hear about us?"
    _ensure_slug(db, hid, hotel)  # čitelná guest URL /h/{slug}
    db["hotels"][hid] = hotel
    db_save(db)

    # 2. Vytvoř Stripe Checkout Session přes API
    base = get_base_url(request)
    try:
        async with httpx.AsyncClient() as client:
            # Ochrana proti opakovanému trialu — dedup podle E-MAILU, IČO i DOMÉNY webu.
            # Když už kdokoli s touhle identitou trial využil (i archivovaný hotel), další
            # trial nedáme — Stripe rovnou účtuje. Zabrání to opakování s jiným e-mailem.
            contact_email_lower = req.contact_email.lower().strip()
            req_ico = _norm_ico(req.ico)
            req_domain = _norm_domain(req.hotel_url)
            def _same_identity(h):
                if (h.get("email") or "").lower().strip() == contact_email_lower: return True
                if (h.get("registration_email") or "").lower().strip() == contact_email_lower: return True
                if req_ico and _norm_ico(h.get("ico")) == req_ico: return True
                if req_domain and _norm_domain(h.get("url") or h.get("source_url")) == req_domain: return True
                return False
            trial_already_used = any(
                h.get("trial_used", False) and _same_identity(h)
                for h in db["hotels"].values()
            )

            trial_params = {}
            if not trial_already_used:
                trial_params = {"subscription_data[trial_period_days]": "14"}

            r = await client.post(
                "https://api.stripe.com/v1/checkout/sessions",
                headers={
                    "Authorization": f"Bearer {stripe_key}",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                data={
                    "mode": "subscription",
                    "locale": "en",   # potvrzení/účtenky Stripe vždy anglicky (rozhodnutí 1. 8. 2026)
                    "client_reference_id": hid,
                    "customer_email": req.contact_email,
                    "success_url": f"{base}/success?hotel_id={hid}",
                    "cancel_url": f"{base}/landing",
                    "line_items[0][price_data][currency]": "eur",
                    "line_items[0][price_data][product_data][name]": f"SmartestGuide – {req.hotel_name}",
                    "line_items[0][price_data][product_data][description]": f"AI concierge pro {beds} lůžek",
                    "line_items[0][price_data][recurring][interval]": "month",
                    "line_items[0][price_data][unit_amount]": str(price * 100),
                    "line_items[0][quantity]": "1",
                    "metadata[hotel_id]": hid,
                    "metadata[hotel_name]": req.hotel_name,
                    "metadata[trial_used]": "0" if not trial_already_used else "1",
                    **trial_params,
                },
                timeout=30.0,
            )
        if r.status_code != 200:
            raise ValueError(f"Stripe error: {r.text[:200]}")
        session = r.json()
        checkout_url = session.get("url")
        if not checkout_url:
            raise ValueError("Stripe nevrátil checkout URL")

        # Ulož checkout URL na (zatím neaktivní) hotel — kdyby hoteliér u platby odpadl,
        # připomínkový e-mail mu pošle TENTÝŽ odkaz (Stripe session platí 24 h).
        try:
            _db2 = db_load()
            if hid in _db2["hotels"]:
                _db2["hotels"][hid]["checkout_url"] = checkout_url
                _db2["hotels"][hid]["checkout_created_at"] = datetime.utcnow().isoformat()
                db_save(_db2)
        except Exception as _e:
            logging.warning("Uložení checkout_url selhalo (%s): %s", hid, _e)

        return {"status": "ok", "checkout_url": checkout_url, "hotel_id": hid}

    except Exception as e:
        # Pokud Stripe selže, smaž hotel z DB
        db = db_load()
        db["hotels"].pop(hid, None)
        db_save(db)
        raise HTTPException(500, f"Chyba při vytváření platby: {str(e)}")

# ─────────────────────────────────────────────
# Success page po platbě
# ─────────────────────────────────────────────
@app.get("/success", response_class=HTMLResponse)
def success_page(hotel_id: str = "", request: Request = None):
    # Načti portal token pro přesměrování
    portal_url = ""
    if hotel_id:
        db = db_load()
        h = db["hotels"].get(hotel_id)
        if h and h.get("hotel_token"):
            base = get_base_url(request) if request else ""
            portal_url = f"{base}/portal?token={h['hotel_token']}"

    redirect_script = f"""
    <script>
      // Automaticky přesměruj na landing page po 5 sekundách
      var countdown = 5; var el = document.getElementById("countdown"); var interval = setInterval(function(){{ countdown--; el.textContent = countdown; if(countdown <= 0){{ clearInterval(interval); window.location.href = "/landing"; }} }}, 1000);
    </script>"""

    portal_btn = ''

    countdown_html = '<p style="font-size:13px;color:#7a7fa8;margin-top:8px">Automatické přesměrování za <span id="countdown">5</span> sekund…</p>'

    return f"""<!DOCTYPE html>
<html><head><meta charset="UTF-8">
<title>Platba úspěšná – SmartestGuide</title>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;600;700&display=swap" rel="stylesheet"/>
<style>
  *{{box-sizing:border-box;margin:0;padding:0}}
  body{{font-family:Inter,sans-serif;background:#0d0f1a;color:#e8eaf6;display:flex;align-items:center;justify-content:center;min-height:100vh}}
  .box{{background:#1e2135;border:1px solid #2a2f4a;border-radius:20px;padding:52px 44px;text-align:center;max-width:500px;width:90%}}
  h1{{font-size:26px;margin-bottom:14px;color:#2ecc87;font-weight:700}}
  .steps{{text-align:left;background:#161828;border-radius:12px;padding:20px 24px;margin:24px 0;display:flex;flex-direction:column;gap:12px}}
  .step{{display:flex;align-items:center;gap:12px;font-size:14px;color:#9ba0c0}}
  .step .icon{{font-size:20px;width:28px;text-align:center;flex-shrink:0}}
  .step.done{{color:#2ecc87}}
  .step.active{{color:#e8eaf6;font-weight:600}}
  .step.pending{{color:#6b6f8e}}
</style>
</head>
<body>
<div class="box">
  <div style="font-size:60px;margin-bottom:20px">🎉</div>
  <h1>Platba proběhla úspěšně!</h1>
  <p style="color:#7a7fa8;font-size:15px;line-height:1.7;margin-bottom:20px">Váš hotel byl zaregistrován. Během několika minut vám zašleme email s přístupovým odkazem do hotelového portálu.</p>

  <div class="steps">
    <div class="step done"><span class="icon">✅</span> Registrace dokončena</div>
    <div class="step done"><span class="icon">✅</span> Platba přijata</div>
    <div class="step active"><span class="icon">⚡</span> Importujeme data z vašeho webu…</div>
    <div class="step pending"><span class="icon">📝</span> Doplňte údaje v portálu</div>
    <div class="step pending"><span class="icon">🖨️</span> Vytiskněte QR plakát</div>
    <div class="step pending"><span class="icon">🏨</span> Hosté začínají chatovat s Alex</div>
  </div>

  {portal_btn}
  {countdown_html}
</div>
{redirect_script}
</body></html>"""


def _build_invoice_pdf_bytes(inv: dict, s: dict) -> bytes:
    """Vygeneruje PDF faktury (standardní český daňový doklad, s diakritikou).
    Sdílené endpointem i e-mailem."""
    from io import BytesIO
    import os as _os
    from reportlab.pdfgen import canvas as rl_canvas
    from reportlab.lib.pagesizes import A4
    from reportlab.lib import colors
    from reportlab.lib.units import mm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    # Fonty s diakritikou (Liberation Sans ze složky aplikace); fallback Helvetica
    FN, FB = "Helvetica", "Helvetica-Bold"
    try:
        _b = _os.path.dirname(_os.path.abspath(__file__))
        if "LibSans" not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont("LibSans", _os.path.join(_b, "LiberationSans-Regular.ttf")))
            pdfmetrics.registerFont(TTFont("LibSans-Bold", _os.path.join(_b, "LiberationSans-Bold.ttf")))
        FN, FB = "LibSans", "LibSans-Bold"
    except Exception:
        pass

    W, H = A4
    buf = BytesIO()
    c = rl_canvas.Canvas(buf, pagesize=A4)
    ORANGE = colors.HexColor("#2c5fae")   # brand modra (nazev promenne historicky)
    TEAL2 = colors.HexColor("#2fd0d8")
    INK = colors.HexColor("#0c1b33")      # navy
    GREY = colors.HexColor("#666666")
    LINE = colors.HexColor("#dddddd")
    BOXBG = colors.HexColor("#f7f6f4")
    ML, MR = 18*mm, W - 18*mm

    cur = inv.get("currency_symbol", "€") or "€"
    def money(v):
        try:
            return f"{float(v):,.2f} {cur}"   # EN formát: 1,234.50 €
        except Exception:
            return f"{v} {cur}"

    net = inv.get("amount_net", inv.get("amount_eur", 0))
    vat_rate = inv.get("vat_rate", 0)
    vat_amount = inv.get("vat_amount", 0)
    total = inv.get("amount_total", inv.get("amount_local", net))

    # ── Hlavička ──
    c.setFillColor(ORANGE); c.rect(0, H - 6*mm, W, 6*mm, fill=1, stroke=0)
    c.setFillColor(TEAL2); c.rect(W * 0.62, H - 6*mm, W * 0.38, 6*mm, fill=1, stroke=0)  # tyrkysovy konec pruhu
    # Logo F1 vedle nazvu (logo.png v koreni aplikace; kdyz chybi, jen text)
    _tx = ML
    try:
        _lp = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "logo.png")
        if _os.path.exists(_lp):
            c.drawImage(_lp, ML, H - 24.5*mm, width=8*mm, height=8*mm, mask="auto")
            _tx = ML + 10*mm
    except Exception:
        _tx = ML
    c.setFillColor(INK); c.setFont(FB, 20); c.drawString(_tx, H - 22*mm, "SMARTEST GUIDE")
    c.setFillColor(GREY); c.setFont(FN, 9); c.drawString(_tx, H - 27*mm, "AI concierge for hotels")
    c.setFillColor(INK); c.setFont(FB, 22); c.drawRightString(MR, H - 20*mm, "INVOICE")
    c.setFillColor(INK); c.setFont(FB, 12); c.drawRightString(MR, H - 28*mm, "No. " + inv.get("invoice_number", ""))

    # ── Dodavatel / Odběratel ──
    box_top = H - 42*mm; box_h = 40*mm; box_w = (MR - ML - 6*mm) / 2
    def party(x, title, lines):
        c.setFillColor(BOXBG); c.roundRect(x, box_top - box_h, box_w, box_h, 3, fill=1, stroke=0)
        c.setFillColor(GREY); c.setFont(FB, 8); c.drawString(x + 5*mm, box_top - 7*mm, title.upper())
        yy = box_top - 13*mm; c.setFillColor(INK)
        for ln, bold in lines:
            if not ln:
                continue
            c.setFont(FB if bold else FN, 10 if bold else 9)
            c.drawString(x + 5*mm, yy, str(ln)[:48]); yy -= 5*mm

    sup = [
        (s.get("company_name", "SMARTEST GUIDE"), True),
        (s.get("company_address", ""), False),
        (s.get("company_city", ""), False),
        ((f"Reg. No.: {s.get('company_ico','')}" if s.get('company_ico') else ""), False),
        ((f"VAT ID: {s.get('company_dic','')}" if s.get('company_dic') else ""), False),
        ((f"E-mail: {s.get('company_email','')}" if s.get('company_email') else ""), False),
    ]
    cust = [
        (inv.get("hotel_billing_name") or inv.get("hotel_name", ""), True),
        (inv.get("hotel_address", ""), False),
        ((f"Reg. No.: {inv.get('hotel_ico','')}" if inv.get('hotel_ico') else ""), False),
        ((f"VAT ID: {inv.get('hotel_dic','')}" if inv.get('hotel_dic') else ""), False),
        ((f"Country: {inv.get('hotel_country','')}" if inv.get('hotel_country') else ""), False),
    ]
    party(ML, "Supplier", sup)
    party(ML + box_w + 6*mm, "Bill to", cust)

    # ── Meta řádek ──
    my = box_top - box_h - 10*mm
    meta = [
        ("Issue date", (inv.get("created_at") or "")[:10]),
        ("Due date", inv.get("due_date", "")),
        ("Payment", "Bank transfer"),
        ("Reference", inv.get("variable_symbol", "")),
    ]
    step = (MR - ML) / len(meta)
    for i, (k, v) in enumerate(meta):
        x = ML + i * step
        c.setFillColor(GREY); c.setFont(FN, 8); c.drawString(x, my, k)
        c.setFillColor(INK); c.setFont(FB, 10); c.drawString(x, my - 5*mm, str(v))

    # ── Položková tabulka ──
    ty = my - 14*mm
    c.setFillColor(INK); c.rect(ML, ty - 7*mm, MR - ML, 7*mm, fill=1, stroke=0)
    c.setFillColor(colors.white); c.setFont(FB, 8)
    c.drawString(ML + 3*mm, ty - 5*mm, "DESCRIPTION")
    c.drawRightString(MR - 62*mm, ty - 5*mm, "QTY")
    c.drawRightString(MR - 33*mm, ty - 5*mm, "UNIT PRICE")
    c.drawRightString(MR - 3*mm, ty - 5*mm, "TOTAL")
    ry = ty - 15*mm
    c.setFillColor(INK); c.setFont(FN, 10)
    c.drawString(ML + 3*mm, ry, "SMARTEST GUIDE subscription")
    c.setFillColor(GREY); c.setFont(FN, 8)
    c.drawString(ML + 3*mm, ry - 4.5*mm, f"Period {inv.get('period_from','')} - {inv.get('period_to','')} · {inv.get('beds','')} beds")
    c.setFillColor(INK); c.setFont(FN, 10)
    c.drawRightString(MR - 62*mm, ry, "1")
    c.drawRightString(MR - 33*mm, ry, money(net))
    c.drawRightString(MR - 3*mm, ry, money(net))
    c.setStrokeColor(LINE); c.setLineWidth(0.5); c.line(ML, ry - 8*mm, MR, ry - 8*mm)

    # ── Rekapitulace ──
    sy = ry - 16*mm; lx = ML + 105*mm
    def sumline(label, val, bold=False, big=False):
        nonlocal sy
        c.setFillColor(INK if bold else GREY); c.setFont(FB if bold else FN, 12 if big else 10)
        c.drawString(lx, sy, label)
        c.setFillColor(INK); c.setFont(FB if bold else FN, 13 if big else 10)
        c.drawRightString(MR, sy, val); sy -= 7*mm
    sumline("Subtotal (excl. VAT)", money(net))
    if vat_rate:
        sumline(f"VAT {vat_rate}%", money(vat_amount))
    c.setStrokeColor(LINE); c.line(lx, sy + 3*mm, MR, sy + 3*mm); sy -= 1*mm
    sumline("Total due", money(total), bold=True, big=True)

    # ── Platební údaje ──
    py = sy - 8*mm
    if s.get("company_bank") or s.get("company_iban"):
        c.setFillColor(GREY); c.setFont(FB, 8); c.drawString(ML, py, "PAYMENT DETAILS")
        c.setFillColor(INK); c.setFont(FN, 9); py -= 5*mm
        if s.get("company_bank"):
            c.drawString(ML, py, f"Account: {s.get('company_bank')}"); py -= 4.5*mm
        if s.get("company_iban"):
            c.drawString(ML, py, f"IBAN: {s.get('company_iban')}"); py -= 4.5*mm
        c.drawString(ML, py, f"Reference: {inv.get('variable_symbol','')}"); py -= 4.5*mm

    # ── Poznámka k DPH (mapa CZ → EN, dokud je faktura jen v EN) ──
    _note_map = {
        "Nejsme plátci DPH.": "Supplier is not a VAT payer — VAT not applicable.",
        "Přenesení daňové povinnosti / reverse charge — daň odvede zákazník.": "Reverse charge — VAT to be accounted for by the customer.",
        "Mimo EU — bez DPH (vývoz služby).": "Outside the EU — no VAT (export of services).",
    }
    _note = _note_map.get(str(inv.get("vat_note", "")).strip(), "")
    if not _note and (inv.get("vat_rate", 0) or 0) == 0:
        _note = "VAT not applicable."
    if _note:
        c.setFillColor(GREY); c.setFont(FN, 8)
        c.drawString(ML, py - 3*mm, _note[:110])

    # ── Patička ──
    c.setStrokeColor(LINE); c.line(ML, 18*mm, MR, 18*mm)
    c.setFillColor(GREY); c.setFont(FN, 8)
    c.drawString(ML, 13*mm, "Issued via SMARTEST GUIDE - AI concierge for hotels")
    c.drawRightString(MR, 13*mm, s.get("company_email", "admin@smartestguide.com"))

    c.save()
    return buf.getvalue()


async def send_invoice_email(hotel: dict, inv: dict, portal_url: str = ""):
    """Po zaplaceni posle hotelu fakturu (PDF v priloze) pres Brevo."""
    brevo_key = os.getenv("BREVO_API_KEY", "")
    hotel_email = (hotel.get("email") or "").strip()
    if not brevo_key or not hotel_email:
        logging.warning("Faktura e-mail preskocen (chybi BREVO_API_KEY nebo e-mail hotelu)")
        return
    s = db_get_settings()
    is_cs = (hotel.get("country") or "").upper() in ("CZ", "SK")
    hotel_name = hotel.get("name", "Hotel")
    num = inv.get("invoice_number", "")
    total = inv.get("amount_total", inv.get("amount_local", inv.get("amount_eur", 0)))
    portal_btn = (f'<div style="text-align:center;margin:24px 0"><a href="{portal_url}" '
                  f'style="display:inline-block;background:#2c5fae;color:#fff;text-decoration:none;'
                  f'padding:12px 28px;border-radius:8px;font-weight:700">'
                  f'{"Otevřít hotelový portál →" if is_cs else "Open hotel portal →"}</a></div>') if portal_url else ""
    header = ('<div style="background:#1a1a1a;padding:28px;text-align:center;border-radius:12px 12px 0 0;'
              'border-bottom:3px solid #2fd0d8"><h1 style="color:#fff;margin:0;font-size:24px;letter-spacing:.5px">'
              'SMARTEST GUIDE</h1></div>')
    if is_cs:
        subject = f"Faktura {num} — SMARTEST GUIDE"
        body = (f'<h2 style="color:#1a1a2e;margin-bottom:8px">Děkujeme za platbu</h2>'
                f'<p style="color:#555;line-height:1.7">Vaše platba za předplatné proběhla úspěšně. '
                f'V příloze najdete fakturu <strong>{num}</strong> na částku <strong>{total} EUR</strong>.</p>'
                f'<p style="color:#555;line-height:1.7">Všechny faktury najdete také v hotelovém portálu '
                f'v sekci <strong>Faktury</strong>, kde je můžete kdykoli stáhnout.</p>{portal_btn}'
                f'<p style="color:#888;font-size:12px;text-align:center;margin-top:20px">Dotazy? '
                f'<a href="mailto:admin@smartestguide.com" style="color:#2fd0d8">admin@smartestguide.com</a></p>')
        text_body = f"Dekujeme za platbu. Faktura {num} na {total} EUR je v priloze. Portal: {portal_url}"
    else:
        subject = f"Invoice {num} — SMARTEST GUIDE"
        body = (f'<h2 style="color:#1a1a2e;margin-bottom:8px">Thank you for your payment</h2>'
                f'<p style="color:#555;line-height:1.7">Your subscription payment was successful. '
                f'Please find invoice <strong>{num}</strong> for <strong>{total} EUR</strong> attached.</p>'
                f'<p style="color:#555;line-height:1.7">You can also find all invoices in your hotel portal '
                f'under <strong>Invoices</strong>, ready to download anytime.</p>{portal_btn}'
                f'<p style="color:#888;font-size:12px;text-align:center;margin-top:20px">Questions? '
                f'<a href="mailto:admin@smartestguide.com" style="color:#2fd0d8">admin@smartestguide.com</a></p>')
        text_body = f"Thank you for your payment. Invoice {num} for {total} EUR is attached. Portal: {portal_url}"
    html_body = (f'<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;color:#1a1a2e">{header}'
                 f'<div style="background:#f8f9ff;padding:32px;border-radius:0 0 12px 12px">{body}</div></div>')
    attachments = []
    try:
        pdf_bytes = _build_invoice_pdf_bytes(inv, s)
        pdf_b64 = base64.b64encode(pdf_bytes).decode()
        safe_num = (num or inv.get("id", "faktura")).replace("/", "-")
        attachments.append({"name": f"faktura-{safe_num}.pdf", "content": pdf_b64})
    except Exception as e:
        logging.error(f"Nepodarilo se vygenerovat PDF faktury pro e-mail: {e}")
    cc_email = s.get("cc_email", "")
    payload = {
        "sender": {"name": "SMARTEST GUIDE", "email": "admin@smartestguide.com"},
        "to": [{"email": hotel_email, "name": hotel_name}],
        "subject": subject,
        "htmlContent": html_body,
        "textContent": text_body,
        "attachment": attachments,
    }
    # Brevo odmítá prázdné pole cc/bcc → přidáme jen když nejsou prázdné.
    if cc_email:
        payload["cc"] = [{"email": cc_email}]
    _bcc = _admin_notify_bcc(exclude=cc_email)
    if _bcc:
        payload["bcc"] = _bcc
    try:
        import httpx
        async with httpx.AsyncClient() as client:
            r = await client.post("https://api.brevo.com/v3/smtp/email", json=payload,
                headers={"api-key": brevo_key, "Content-Type": "application/json"}, timeout=30)
            if r.status_code in (200, 201):
                logging.info(f"Faktura e-mail OK -> {hotel_email}, {num}")
            else:
                logging.error(f"Brevo faktura CHYBA {r.status_code}: {r.text[:300]}")
    except Exception as e:
        logging.error(f"Chyba pri odesilani faktury e-mailem: {e}")


async def send_onboarding_email(hotel_id: str, portal_url: str, hotel_name: str, hotel_email: str):
    """Posle onboarding email hotelu po uspesne platbe pres Brevo API.
    Jazyk emailu se urcuje dle zeme hotelu (CZ/SK = cestina, ostatni = anglictina).
    Prilohy: QR kod jako PNG a PDF instrukce pro IT.
    """
    brevo_key = os.getenv("BREVO_API_KEY", "")
    if not brevo_key:
        logging.warning("BREVO_API_KEY neni nastaven")
        return

    # Odvoď base_url z portal_url
    base_url = portal_url.split("/portal?")[0] if "/portal?" in portal_url else portal_url.rsplit("/", 1)[0]
    poster_url = f"{base_url}/api/hotels/{hotel_id}/qr-poster"
    if not hotel_email:
        logging.warning(f"Hotel {hotel_id} nema email")
        return

    # Zjisti jazyk emailu dle zeme hotelu
    db = db_load()
    hotel = db.get("hotels", {}).get(hotel_id, {})
    country = (hotel.get("country") or "").upper()
    base_url = os.getenv("BASE_URL", "https://smartestguide-production.up.railway.app")
    widget_code = f'<script src="{base_url}/widget.js?hotel_id={hotel_id}"></script>'
    # HTML-escape pro zobrazení V e-mailu — bez toho Gmail kód spolkne jako skutečný tag
    _esc_html = lambda x: x.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    widget_code_html = _esc_html(widget_code)
    local_lang = COUNTRY_LANG_MAP.get(country, "en")

    # Texty emailu dle jazyka hotelu
    email_texts = {
        "cs": {
            "subject": f"Vítejte ve SMARTEST GUIDE – {hotel_name} je připraven!",
            "greeting": f"Vítejte, {hotel_name}!",
            "subtitle": "AI concierge pro váš hotel",
            "intro": f"Váš hotel byl úspěšně zaregistrován a platba proběhla. Alex je připraven odpovídat hostům ve více než 100 jazycích 24 hodin denně.",
            "portal_btn_text": "Otevřít hotelový portál",
            "steps_title": "Co dělat jako první:",
            "steps": ["Přihlaste se do portálu a zkontrolujte informace o hotelu","Doplňte orientaci v hotelu (wellness, parkoviště, restaurace, bar)","Přidejte lokální tipy pro hosty","Stáhněte QR plakát k tisku (odkaz níže) a umístěte ho na recepci"],
            "help_text": "Potřebujete pomoc?",
            "qr_label": "QR plakát pro hosty", "qr_desc": "Otevřete odkaz níže, vytiskněte plakát nebo uložte jako PDF.", "qr_btn_text": "Otevřít QR plakát k tisku", "qr_attach_note": "QR kód je také přiložen jako PNG.",
            "it_title": "Jak přidat chat tlačítko na web hotelu", "it_intro": "Předejte instrukce vašemu IT oddělení:", "it_step1": "Otevřete zdrojový kód stránky.", "it_step2": "Vložte kód těsně před </body>:", "it_step3": "Po nasazení se zobrazí plovoucí chat tlačítko.", "it_note": "Funguje na všech zařízeních.",
            "print_more": "Další tiskové materiály", "print_a4_en": "A4 leták (EN)", "print_a4_local": "A4 leták (v místním jazyce)", "print_a5": "A5 leták", "print_rollup": "Roll-up banner", "print_portal": "QR kartičky na pokoje a další — ve vašem portálu",
        },
        "de": {
            "subject": f"Willkommen bei SMARTEST GUIDE - {hotel_name} ist bereit!",
            "greeting": f"Willkommen, {hotel_name}!",
            "subtitle": "KI-Concierge für Ihr Hotel",
            "intro": f"Ihr Hotel wurde erfolgreich registriert und die Zahlung bestätigt. Alex ist bereit, Ihren Gästen in über 100 Sprachen rund um die Uhr zu antworten.",
            "portal_btn_text": "Hotel-Portal öffnen",
            "steps_title": "Was zuerst tun:",
            "steps": ["Im Portal anmelden und Hotelinformationen überprüfen","Hotelnavigation hinzufügen (Wellness, Parkplatz, Restaurant, Bar)","Lokale Tipps für Gäste hinzufügen","QR-Poster herunterladen und an der Rezeption platzieren"],
            "help_text": "Brauchen Sie Hilfe?",
            "qr_label": "QR-Poster für Gäste", "qr_desc": "Öffnen Sie den Link, drucken Sie das Poster oder speichern Sie es als PDF.", "qr_btn_text": "QR-Poster zum Drucken öffnen", "qr_attach_note": "Der QR-Code ist auch als PNG beigefügt.",
            "it_title": "Chat-Button auf Ihrer Website hinzufügen", "it_intro": "Leiten Sie diese Anweisungen an Ihre IT-Abteilung weiter:", "it_step1": "Öffnen Sie den Quellcode Ihrer Website.", "it_step2": "Fügen Sie den Code vor dem </body>-Tag ein:", "it_step3": "Nach der Bereitstellung erscheint ein Chat-Button.", "it_note": "Funktioniert auf allen Geräten.",
            "print_more": "Weitere Druckmaterialien", "print_a4_en": "A4-Flyer (EN)", "print_a4_local": "A4-Flyer (in der Landessprache)", "print_a5": "A5-Flyer", "print_rollup": "Roll-up-Banner", "print_portal": "QR-Zimmerkarten &amp; mehr — in Ihrem Portal",
        },
        "fr": {
            "subject": f"Bienvenue sur SMARTEST GUIDE - {hotel_name} est prêt!",
            "greeting": f"Bienvenue, {hotel_name}!",
            "subtitle": "Concierge IA pour votre hôtel",
            "intro": f"Votre hôtel a été enregistré avec succès et le paiement confirmé. Alex est prêt à répondre à vos clients en plus de 100 langues, 24h/24.",
            "portal_btn_text": "Ouvrir le portail hôtel",
            "steps_title": "Que faire en premier:",
            "steps": ["Se connecter au portail et vérifier les informations","Ajouter la navigation de l'hôtel (bien-être, parking, restaurant)","Ajouter des conseils locaux pour les clients","Télécharger l'affiche QR et la placer à la réception"],
            "help_text": "Besoin d'aide?",
            "qr_label": "Affiche QR pour les clients", "qr_desc": "Ouvrez le lien, imprimez l'affiche ou enregistrez en PDF.", "qr_btn_text": "Ouvrir l'affiche QR", "qr_attach_note": "Le QR code est également joint en PNG.",
            "it_title": "Ajouter le bouton de chat à votre site", "it_intro": "Transmettez ces instructions à votre équipe IT:", "it_step1": "Ouvrez le code source de votre site.", "it_step2": "Insérez le code avant la balise </body>:", "it_step3": "Après déploiement, un bouton de chat apparaîtra.", "it_note": "Fonctionne sur tous les appareils.",
            "print_more": "Autres supports imprimés", "print_a4_en": "Flyer A4 (EN)", "print_a4_local": "Flyer A4 (en langue locale)", "print_a5": "Flyer A5", "print_rollup": "Roll-up", "print_portal": "Cartes QR pour les chambres &amp; plus — dans votre portail",
        },
        "it": {
            "subject": f"Benvenuto su SMARTEST GUIDE - {hotel_name} è pronto!",
            "greeting": f"Benvenuto, {hotel_name}!",
            "subtitle": "Concierge IA per il vostro hotel",
            "intro": f"Il vostro hotel è stato registrato con successo e il pagamento confermato. Alex è pronto a rispondere ai vostri ospiti in oltre 100 lingue, 24/7.",
            "portal_btn_text": "Apri portale hotel",
            "steps_title": "Cosa fare prima:",
            "steps": ["Accedere al portale e verificare le informazioni","Aggiungere la navigazione dell'hotel (wellness, parcheggio, ristorante)","Aggiungere consigli locali per gli ospiti","Scaricare il poster QR e posizionarlo alla reception"],
            "help_text": "Hai bisogno di aiuto?",
            "qr_label": "Poster QR per gli ospiti", "qr_desc": "Apri il link, stampa il poster o salvalo come PDF.", "qr_btn_text": "Apri poster QR", "qr_attach_note": "Il QR code è allegato anche come PNG.",
            "it_title": "Aggiungere il pulsante chat al sito web", "it_intro": "Inoltrate queste istruzioni al vostro team IT:", "it_step1": "Aprite il codice sorgente del vostro sito.", "it_step2": "Inserite il codice prima del tag </body>:", "it_step3": "Dopo il deploy apparirà un pulsante chat.", "it_note": "Funziona su tutti i dispositivi.",
            "print_more": "Altri materiali stampati", "print_a4_en": "Volantino A4 (EN)", "print_a4_local": "Volantino A4 (in lingua locale)", "print_a5": "Volantino A5", "print_rollup": "Roll-up", "print_portal": "Card QR per le camere &amp; altro — nel vostro portale",
        },
        "es": {
            "subject": f"Bienvenido a SMARTEST GUIDE - {hotel_name} está listo!",
            "greeting": f"Bienvenido, {hotel_name}!",
            "subtitle": "Concierge IA para su hotel",
            "intro": f"Su hotel ha sido registrado con éxito y el pago confirmado. Alex está listo para responder a sus huéspedes en más de 100 idiomas, 24/7.",
            "portal_btn_text": "Abrir portal del hotel",
            "steps_title": "Qué hacer primero:",
            "steps": ["Iniciar sesión en el portal y revisar la información","Añadir navegación del hotel (spa, aparcamiento, restaurante)","Añadir consejos locales para los huéspedes","Descargar el cartel QR y colocarlo en recepción"],
            "help_text": "¿Necesita ayuda?",
            "qr_label": "Cartel QR para huéspedes", "qr_desc": "Abra el enlace, imprima el cartel o guárdelo como PDF.", "qr_btn_text": "Abrir cartel QR", "qr_attach_note": "El código QR también se adjunta como PNG.",
            "it_title": "Añadir botón de chat al sitio web", "it_intro": "Reenvíe estas instrucciones a su equipo de IT:", "it_step1": "Abra el código fuente de su sitio web.", "it_step2": "Inserte el código antes de la etiqueta </body>:", "it_step3": "Tras el despliegue aparecerá un botón de chat.", "it_note": "Funciona en todos los dispositivos.",
            "print_more": "Más materiales impresos", "print_a4_en": "Folleto A4 (EN)", "print_a4_local": "Folleto A4 (en idioma local)", "print_a5": "Folleto A5", "print_rollup": "Roll-up", "print_portal": "Tarjetas QR para habitaciones y más — en su portal",
        },
    }

    # Použij lokální jazyk, fallback na EN
    t = email_texts.get(local_lang, None)
    is_cs = local_lang == "cs"

    if t:
        subject = t["subject"]
        greeting = t["greeting"]
        subtitle = t["subtitle"]
        intro = t["intro"]
        portal_btn_text = t["portal_btn_text"]
        steps_title = t["steps_title"]
        steps = t["steps"]
        help_text = t["help_text"]
        qr_label = t["qr_label"]
        qr_desc = t["qr_desc"]
        qr_btn_text = t["qr_btn_text"]
        qr_attach_note = t["qr_attach_note"]
        it_title = t["it_title"]
        it_intro = t["it_intro"]
        it_step1 = t["it_step1"]
        it_step2 = t["it_step2"]
        it_step3 = t["it_step3"]
        it_note = t["it_note"]
        print_more = t["print_more"]
        print_a4_en = t["print_a4_en"]
        print_a4_local = t["print_a4_local"]
        print_a5 = t["print_a5"]
        print_rollup = t["print_rollup"]
        print_portal = t["print_portal"]
    else:
        # EN fallback (všechny ostatní jazyky)
        subject = f"Welcome to SMARTEST GUIDE - {hotel_name} is ready!"
        greeting = f"Welcome, {hotel_name}!"
        subtitle = "AI Concierge for your hotel"
        intro = f"Your hotel has been successfully registered and payment confirmed. Alex is ready to answer your guests in 100+ languages, 24/7."
        portal_btn_text = "Open hotel portal"
        steps_title = "What to do first:"
        steps = [
            "Log in to the portal and review your hotel information",
            "Add hotel navigation (wellness, parking, restaurant, bar)",
            "Add local tips for guests",
            "Download the QR poster for printing (link below) and place it at reception, in rooms or on restaurant tables",
        ]
        it_title = "How to add the chat button to your hotel website"
        it_intro = "Please forward the following instructions to your IT department or webmaster:"
        it_step1 = "Open the source code of your hotel website (or contact your IT team)."
        it_step2 = "Insert the following code just before the closing </body> tag:"
        it_step3 = "After saving and deploying, a floating chat button will appear on your website for guests."
        it_note = "The button works on all devices (mobile, tablet, desktop) and requires no additional configuration."
        help_text = "Need help?"
        qr_label = "QR poster for guests"
        qr_desc = "Open the link below, print the poster or save as PDF and place it at reception, in rooms or on restaurant tables."
        qr_btn_text = "Open QR poster for printing"
        qr_attach_note = "The QR code is also attached as PNG for direct use."
        print_more = "More print materials"
        print_a4_en = "A4 flyer (EN)"
        print_a4_local = "A4 flyer (local language)"
        print_a5 = "A5 flyer"
        print_rollup = "Roll-up banner"
        print_portal = "Room QR cards &amp; more — in your portal"

    steps_html = "".join(f"<li style='margin-bottom:8px'>{s}</li>" for s in steps)

    html_body = f"""<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;color:#1a1a2e">
      <div style="background:#1a1a1a;padding:32px;text-align:center;border-radius:12px 12px 0 0;border-bottom:3px solid #2fd0d8">
        <h1 style="color:#fff;margin:0;font-size:28px;letter-spacing:.5px">SMARTEST GUIDE</h1>
        <p style="color:rgba(255,255,255,.85);margin:8px 0 0">{subtitle}</p>
      </div>
      <div style="background:#f8f9ff;padding:32px;border-radius:0 0 12px 12px">
        <h2 style="color:#1a1a2e;margin-bottom:12px">{greeting}</h2>
        <p style="color:#555;line-height:1.7;margin-bottom:24px">{intro}</p>

        <div style="background:#fff;border:2px solid #2fd0d8;border-radius:10px;padding:20px;margin-bottom:24px;text-align:center">
          <a href="{portal_url}" style="display:inline-block;background:#2c5fae;color:#fff;text-decoration:none;padding:14px 32px;border-radius:8px;font-weight:700;font-size:16px">{portal_btn_text} →</a>
        </div>

        <h3 style="color:#2fd0d8;margin-bottom:12px">{steps_title}</h3>
        <ol style="color:#555;line-height:1.8;padding-left:20px;margin-bottom:24px">{steps_html}</ol>

        <div style="background:#1a1a1a;border:1px solid rgba(44,95,174,.4);border-radius:10px;padding:24px;margin-bottom:24px;text-align:center">
          <div style="font-size:11px;color:#2fd0d8;text-transform:uppercase;letter-spacing:1.5px;font-weight:700;margin-bottom:12px">🖨️ {qr_label}</div>
          <p style="color:#9ba0c0;font-size:13px;line-height:1.6;margin-bottom:16px">{qr_desc}</p>
          <a href="{poster_url}" style="display:inline-block;background:#2c5fae;color:#fff;text-decoration:none;padding:12px 28px;border-radius:8px;font-weight:700;font-size:14px">🖨️ {qr_btn_text}</a>
          <p style="color:#555;font-size:11px;margin-top:12px">{qr_attach_note}</p>
          <p style="margin:16px 0 4px;color:#9ba0c0;font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:1.5px">{print_more}</p>
          <p style="font-size:13px;line-height:2.1;margin:0">
            <a href="{base_url}/api/hotels/{hotel_id}/flyer-en" style="color:#2fd0d8">{print_a4_en}</a> &nbsp;·&nbsp;
            <a href="{base_url}/api/hotels/{hotel_id}/flyer-local" style="color:#2fd0d8">{print_a4_local}</a> &nbsp;·&nbsp;
            <a href="{base_url}/api/hotels/{hotel_id}/flyer-a5-en" style="color:#2fd0d8">{print_a5}</a> &nbsp;·&nbsp;
            <a href="{base_url}/api/hotels/{hotel_id}/rollup" style="color:#2fd0d8">{print_rollup}</a> &nbsp;·&nbsp;
            <a href="{portal_url}" style="color:#2fd0d8">{print_portal}</a>
          </p>
        </div>

        <div style="background:#1a1a2e;border-radius:10px;padding:24px;margin-bottom:24px">
          <h3 style="color:#2fd0d8;margin-bottom:8px">💻 {it_title}</h3>
          <p style="color:#b0b4cc;font-size:13px;line-height:1.7;margin-bottom:12px">{it_intro}</p>
          <p style="color:#b0b4cc;font-size:13px;margin-bottom:8px">1. {it_step1}</p>
          <p style="color:#b0b4cc;font-size:13px;margin-bottom:8px">2. {_esc_html(it_step2)}</p>
          <div style="background:#0d1117;border-radius:6px;padding:12px;margin:10px 0;font-family:monospace;font-size:12px;color:#2fd0d8;word-break:break-all">{widget_code_html}</div>
          <p style="color:#b0b4cc;font-size:13px;margin-bottom:4px">3. {it_step3}</p>
          <p style="color:#7a7fa8;font-size:12px;margin-top:8px;font-style:italic">{it_note}</p>
        </div>

        <hr style="border:none;border-top:1px solid #e0e0f0;margin:20px 0"/>
        <p style="color:#888;font-size:12px;text-align:center">
          {help_text} <a href="mailto:admin@smartestguide.com" style="color:#2fd0d8">admin@smartestguide.com</a>
        </p>
      </div>
    </div>"""

    text_body = f"{greeting}\n\nPortal: {portal_url}\n\n{it_title}:\n{widget_code}\n\nPomoc: admin@smartestguide.com"

    # Vygeneruj QR kod jako PNG prilohu
    attachments = []
    try:
        _oid, _ohotel = _resolve_hotel(db_load(), hotel_id)
        guest_url = _guest_url(base_url, hotel_id, _ohotel)
        qr_bytes = _generate_qr_png_branded(guest_url, size=400)
        qr_b64 = base64.b64encode(qr_bytes).decode()
        attachments.append({
            "name": f"SMARTEST_GUIDE_QR_{hotel_name.replace(' ','_')}.png",
            "content": qr_b64,
        })
        logging.info(f"QR kod PNG vygenerovan pro {hotel_name}, velikost: {len(qr_b64)} znaku")
    except Exception as e:
        logging.warning(f"Nepodarilo se vygenerovat QR PNG: {e}")

    s = db_get_settings()
    cc_email = s.get("cc_email", "")

    payload = {
        "sender": {"name": "SMARTEST GUIDE", "email": "admin@smartestguide.com"},
        "to": [{"email": hotel_email, "name": hotel_name}],
        "subject": subject,
        "htmlContent": html_body,
        "textContent": text_body,
        "attachment": attachments,
    }
    # Brevo odmítá prázdné pole cc/bcc → přidáme jen když nejsou prázdné.
    if cc_email:
        payload["cc"] = [{"email": cc_email}]
    _bcc = _admin_notify_bcc(exclude=cc_email)
    if _bcc:
        payload["bcc"] = _bcc

    try:
        import httpx
        async with httpx.AsyncClient() as client:
            r = await client.post(
                "https://api.brevo.com/v3/smtp/email",
                json=payload,
                headers={"api-key": brevo_key, "Content-Type": "application/json"},
                timeout=30
            )
            if r.status_code in (200, 201):
                logging.warning(f"Onboarding email OK -> {hotel_email}, lang={'cs' if is_cs else 'en'}, prilohy={len(attachments)}")
            else:
                logging.error(f"Brevo API CHYBA {r.status_code}: {r.text[:300]}")
    except Exception as e:
        logging.error(f"Chyba pri odesilani emailu: {e}")

# ─────────────────────────────────────────────
# Měsíční report hotelu (retence — ukázat hodnotu)
# ─────────────────────────────────────────────
_LANG_NAMES = {
    "cs": {"en": "angličtina", "cs": "čeština", "de": "němčina", "sk": "slovenština",
           "pl": "polština", "fr": "francouzština", "es": "španělština", "it": "italština",
           "nl": "nizozemština", "pt": "portugalština", "ru": "ruština", "uk": "ukrajinština",
           "zh": "čínština", "ja": "japonština", "ko": "korejština", "ar": "arabština"},
    "en": {"en": "English", "cs": "Czech", "de": "German", "sk": "Slovak",
           "pl": "Polish", "fr": "French", "es": "Spanish", "it": "Italian",
           "nl": "Dutch", "pt": "Portuguese", "ru": "Russian", "uk": "Ukrainian",
           "zh": "Chinese", "ja": "Japanese", "ko": "Korean", "ar": "Arabic"},
}

def _prev_month_key(ref: datetime = None) -> str:
    """Klíč předchozího kalendářního měsíce, formát YYYY-MM."""
    ref = ref or datetime.utcnow()
    first = ref.replace(day=1)
    prev = first - timedelta(days=1)
    return prev.strftime("%Y-%m")

def _month_key_shift(month_key: str, delta: int) -> str:
    """Posune YYYY-MM o delta měsíců (např. -1)."""
    y, m = int(month_key[:4]), int(month_key[5:7])
    idx = (y * 12 + (m - 1)) + delta
    return f"{idx // 12:04d}-{(idx % 12) + 1:02d}"

def _month_label(month_key: str, lang: str) -> str:
    y, m = int(month_key[:4]), int(month_key[5:7])
    names_cs = ["", "leden", "únor", "březen", "duben", "květen", "červen", "červenec",
                "srpen", "září", "říjen", "listopad", "prosinec"]
    names_en = ["", "January", "February", "March", "April", "May", "June", "July",
                "August", "September", "October", "November", "December"]
    nm = names_cs if lang == "cs" else names_en
    return f"{nm[m]} {y}"

def build_monthly_report(hotel_id: str, month_key: str = None) -> dict:
    """Sestaví měsíční report hotelu. Vrací dict (subject, html, text, lang, has_data) nebo None."""
    db = db_load()
    hotel = db.get("hotels", {}).get(hotel_id)
    if not hotel:
        return None
    month_key = month_key or _prev_month_key()
    a = db.get("analytics", {}).get(hotel_id, {}) or {}
    monthly = a.get("monthly", {}) or {}
    cur = monthly.get(month_key, {"count": 0, "flagged": 0, "langs": {}})
    prev_key = _month_key_shift(month_key, -1)
    prev = monthly.get(prev_key, {"count": 0})
    count = int(cur.get("count", 0))
    flagged = int(cur.get("flagged", 0))
    prev_count = int(prev.get("count", 0))

    country = (hotel.get("country") or "").upper()
    lang = "cs" if country in ("CZ", "SK") else "en"
    hotel_name = hotel.get("name") or "hotel"
    base_url = os.getenv("BASE_URL", "https://smartestguide-production.up.railway.app").rstrip("/")
    token = hotel.get("hotel_token", "")
    portal_url = f"{base_url}/portal?token={token}" if token else base_url

    # Top 3 jazyky hostů
    langs = cur.get("langs", {}) or {}
    top_langs = sorted(langs.items(), key=lambda kv: kv[1], reverse=True)[:3]
    lname = _LANG_NAMES.get(lang, _LANG_NAMES["en"])
    top_langs_str = ", ".join(f"{lname.get(code, code)} ({n})" for code, n in top_langs) if top_langs else ("—")

    # Trend vs. minulý měsíc
    if prev_count > 0:
        pct = round((count - prev_count) / prev_count * 100)
        trend_cs = f"{'+' if pct >= 0 else ''}{pct} % oproti měsíci {_month_label(prev_key,'cs')}"
        trend_en = f"{'+' if pct >= 0 else ''}{pct}% vs. {_month_label(prev_key,'en')}"
    else:
        trend_cs = trend_en = ""

    comp = hotel_profile_completeness(hotel)
    score = comp.get("score", 0) if isinstance(comp, dict) else 0

    month_lbl = _month_label(month_key, lang)
    # Odhad ušetřeného času recepce (~2 min / dotaz)
    saved_min = count * 2
    saved_h = round(saved_min / 60, 1)

    if lang == "cs":
        subject = f"Měsíční přehled – {hotel_name} · {month_lbl}"
        trend_html = f'<p style="margin:2px 0 0;color:#16a34a;font-size:13px">{trend_cs}</p>' if trend_cs else ""
        flagged_html = ""
        if flagged > 0:
            flagged_html = (f'<tr><td style="padding:10px 0;border-top:1px solid #eee">'
                            f'<strong>{flagged}×</strong> Alex neměl dost informací k odpovědi. '
                            f'Doplňte profil hotelu, ať hosté dostanou odpověď vždy.</td></tr>')
        profile_html = ""
        if score < 100:
            profile_html = (f'<tr><td style="padding:10px 0;border-top:1px solid #eee">'
                            f'Profil hotelu je vyplněn na <strong>{score} %</strong>. '
                            f'Doplnění chybějících údajů zvýší kvalitu odpovědí.</td></tr>')
        intro = "tady je váš měsíční přehled, jak Alex sloužil vašim hostům."
        stat_label = "konverzací s hosty"
        langs_label = "Nejčastější jazyky hostů"
        saved_label = "Odhadem ušetřeno recepci"
        saved_val = f"~{saved_h} h" if saved_h >= 1 else f"~{saved_min} min"
        cta = "Otevřít hotelový portál"
        outro = "Alex odpovídá 24/7 ve více než 100 jazycích – bez zatížení recepce."
    else:
        subject = f"Monthly summary – {hotel_name} · {month_lbl}"
        trend_html = f'<p style="margin:2px 0 0;color:#16a34a;font-size:13px">{trend_en}</p>' if trend_en else ""
        flagged_html = ""
        if flagged > 0:
            flagged_html = (f'<tr><td style="padding:10px 0;border-top:1px solid #eee">'
                            f'<strong>{flagged}×</strong> Alex lacked enough info to answer. '
                            f'Complete your hotel profile so guests always get an answer.</td></tr>')
        profile_html = ""
        if score < 100:
            profile_html = (f'<tr><td style="padding:10px 0;border-top:1px solid #eee">'
                            f'Your hotel profile is <strong>{score}%</strong> complete. '
                            f'Filling the gaps improves answer quality.</td></tr>')
        intro = "here is your monthly summary of how Alex served your guests."
        stat_label = "guest conversations"
        langs_label = "Top guest languages"
        saved_label = "Estimated reception time saved"
        saved_val = f"~{saved_h} h" if saved_h >= 1 else f"~{saved_min} min"
        cta = "Open hotel portal"
        outro = "Alex answers 24/7 in 100+ languages — without burdening your reception."

    html = f"""<!DOCTYPE html><html><body style="margin:0;background:#f5f5f5;font-family:Arial,Helvetica,sans-serif;color:#1a1a1a">
<div style="max-width:560px;margin:0 auto;padding:24px">
  <div style="background:#1a1a1a;color:#fff;border-radius:14px 14px 0 0;padding:22px 24px">
    <div style="font-size:13px;letter-spacing:.5px;color:#ff8a3d">SMARTEST GUIDE</div>
    <div style="font-size:20px;font-weight:bold;margin-top:4px">{subject}</div>
  </div>
  <div style="background:#fff;border-radius:0 0 14px 14px;padding:24px">
    <p style="margin:0 0 16px">{hotel_name}, {intro}</p>
    <div style="background:#fafafa;border:1px solid #eee;border-radius:12px;padding:18px;text-align:center">
      <div style="font-size:40px;font-weight:bold;color:#ff6b00;line-height:1">{count}</div>
      <div style="color:#666;font-size:14px;margin-top:4px">{stat_label}</div>
      {trend_html}
    </div>
    <table style="width:100%;border-collapse:collapse;margin-top:14px;font-size:14px">
      <tr><td style="padding:10px 0;border-top:1px solid #eee;color:#666">{langs_label}</td>
          <td style="padding:10px 0;border-top:1px solid #eee;text-align:right"><strong>{top_langs_str}</strong></td></tr>
      <tr><td style="padding:10px 0;border-top:1px solid #eee;color:#666">{saved_label}</td>
          <td style="padding:10px 0;border-top:1px solid #eee;text-align:right"><strong>{saved_val}</strong></td></tr>
      {flagged_html}
      {profile_html}
    </table>
    <div style="text-align:center;margin:22px 0 6px">
      <a href="{portal_url}" style="display:inline-block;background:#ff6b00;color:#fff;text-decoration:none;padding:12px 26px;border-radius:10px;font-weight:bold">{cta}</a>
    </div>
    <p style="margin:16px 0 0;color:#888;font-size:12px;text-align:center">{outro}</p>
  </div>
</div></body></html>"""

    text = (f"{subject}\n\n{hotel_name}, {intro}\n\n"
            f"{count} {stat_label}"
            + (f" ({trend_cs if lang=='cs' else trend_en})" if (trend_cs if lang=='cs' else trend_en) else "")
            + f"\n{langs_label}: {top_langs_str}\n{saved_label}: {saved_val}\n\n"
            + (f"{flagged}x " + ("Alex nemel dost informaci.\n" if lang=='cs' else "Alex lacked info.\n") if flagged else "")
            + f"{cta}: {portal_url}\n\n{outro}")

    return {"subject": subject, "html": html, "text": text, "lang": lang,
            "has_data": count > 0, "count": count, "month_key": month_key}

async def send_monthly_report(hotel_id: str, month_key: str = None, dry_run: bool = False) -> dict:
    """Odešle měsíční report hotelu přes Brevo. dry_run=True jen sestaví, neodesílá."""
    rep = build_monthly_report(hotel_id, month_key)
    if not rep:
        return {"status": "error", "detail": "hotel nenalezen"}
    db = db_load()
    hotel = db.get("hotels", {}).get(hotel_id, {})
    hotel_email = (hotel.get("email") or "").strip()
    if not rep["has_data"]:
        return {"status": "skipped", "detail": "žádná aktivita v daném měsíci", "month_key": rep["month_key"]}
    if dry_run:
        return {"status": "dry_run", "subject": rep["subject"], "count": rep["count"], "month_key": rep["month_key"]}
    brevo_key = os.getenv("BREVO_API_KEY", "")
    if not brevo_key or not hotel_email:
        return {"status": "error", "detail": "chybí BREVO_API_KEY nebo e-mail hotelu"}
    payload = {
        "sender": {"name": "SMARTEST GUIDE", "email": "admin@smartestguide.com"},
        "to": [{"email": hotel_email, "name": hotel.get("name", "")}],
        "subject": rep["subject"],
        "htmlContent": rep["html"],
        "textContent": rep["text"],
    }
    try:
        import httpx
        async with httpx.AsyncClient() as client:
            r = await client.post("https://api.brevo.com/v3/smtp/email", json=payload,
                headers={"api-key": brevo_key, "Content-Type": "application/json"}, timeout=30)
        if r.status_code in (200, 201):
            # Zaznamenej, že report za tento měsíc byl odeslán (dedup)
            db = db_load()
            a = db.setdefault("analytics", {}).setdefault(hotel_id, {})
            a["monthly_report_sent"] = rep["month_key"]
            db_save(db)
            logging.info("Měsíční report odeslán -> %s (%s)", hotel_email, rep["month_key"])
            return {"status": "sent", "month_key": rep["month_key"], "count": rep["count"]}
        logging.error("Brevo report CHYBA %s: %s", r.status_code, r.text[:200])
        return {"status": "error", "detail": f"Brevo {r.status_code}"}
    except Exception as e:
        logging.error("Report e-mail výjimka: %s", e)
        return {"status": "error", "detail": str(e)}

async def _send_monthly_reports_if_due():
    """Auto-odeslání měsíčních reportů (GATED settingem, default VYPNUTO).
    Odešle report za předchozí měsíc každému aktivnímu hotelu max. 1×."""
    if not db_get_settings().get("monthly_reports_enabled", False):
        return
    month_key = _prev_month_key()
    db = db_load()
    hotels = list(db.get("hotels", {}).items())
    analytics = db.get("analytics", {})
    for hotel_id, h in hotels:
        if not h.get("subscription_active"):
            continue
        a = analytics.get(hotel_id, {}) or {}
        if a.get("monthly_report_sent") == month_key:
            continue  # už odesláno
        try:
            await send_monthly_report(hotel_id, month_key=month_key)
        except Exception as e:
            logging.error("Auto-report hotel %s chyba: %s", hotel_id, e)

def _scrape_result_is_empty(scraped) -> bool:
    """Import z webu se počítá jako neúspěch, když nepřinesl ani popis, ani adresu hotelu —
    bez těchto dvou polí nemá Alex o hotelu prakticky co říct (source_url/scraped_pages nestačí)."""
    if not isinstance(scraped, dict):
        return True
    return not (str(scraped.get("description") or "").strip() or str(scraped.get("address") or "").strip())


async def _brevo_send(payload: dict, what: str) -> bool:
    """Odešle e-mail přes Brevo (stejně jako onboarding e-mail). Vrací True při úspěchu, nikdy nevyhazuje."""
    brevo_key = os.getenv("BREVO_API_KEY", "")
    if not brevo_key:
        logging.warning("BREVO_API_KEY neni nastaven — %s neodeslan", what)
        return False
    try:
        async with httpx.AsyncClient() as client:
            r = await client.post("https://api.brevo.com/v3/smtp/email", json=payload,
                                  headers={"api-key": brevo_key, "Content-Type": "application/json"}, timeout=30)
        if r.status_code in (200, 201):
            logging.warning("%s OK -> %s", what, ", ".join(x.get("email", "") for x in payload.get("to", [])))
            return True
        logging.error("Brevo API CHYBA %s (%s): %s", r.status_code, what, r.text[:300])
    except Exception as e:
        logging.error("Chyba pri odesilani e-mailu (%s): %s", what, e)
    return False


# Texty e-mailu hotelu, když se po platbě nepodařilo načíst web (stejné jazyky jako onboarding e-mail; EN fallback).
_SCRAPE_FAILED_TEXTS = {
    "cs": {
        "subject": "{hotel_name}: informace z webu se nepodařilo načíst — doplňte prosím profil hotelu",
        "greeting": "Dobrý den,",
        "intro": "z vašeho webu <a href=\"{url}\" style=\"color:#2fd0d8\">{url}</a> se nám bohužel nepodařilo automaticky načíst informace o hotelu {hotel_name}. Nic se neděje — Alex funguje dál, jen zatím o hotelu málo ví.",
        "action": "Vyplňte prosím profil hotelu v portálu (adresa, popis, služby, orientace v hotelu, tipy v okolí). Čím více vyplníte, tím lépe Alex hostům odpovídá.",
        "btn": "Vyplnit profil hotelu",
        "help": "Potřebujete pomoc?",
    },
    "de": {
        "subject": "{hotel_name}: Website-Informationen konnten nicht geladen werden — bitte Hotelprofil ausfüllen",
        "greeting": "Guten Tag,",
        "intro": "leider konnten wir die Informationen über {hotel_name} nicht automatisch von Ihrer Website <a href=\"{url}\" style=\"color:#2fd0d8\">{url}</a> laden. Kein Problem — Alex funktioniert weiterhin, weiß aber bisher nur wenig über Ihr Hotel.",
        "action": "Bitte füllen Sie das Hotelprofil im Portal aus (Adresse, Beschreibung, Services, Orientierung im Hotel, Tipps in der Umgebung). Je mehr Sie ausfüllen, desto besser antwortet Alex Ihren Gästen.",
        "btn": "Hotelprofil ausfüllen",
        "help": "Brauchen Sie Hilfe?",
    },
    "fr": {
        "subject": "{hotel_name} : impossible de charger les informations du site — merci de compléter le profil de l'hôtel",
        "greeting": "Bonjour,",
        "intro": "nous n'avons malheureusement pas pu charger automatiquement les informations sur {hotel_name} depuis votre site <a href=\"{url}\" style=\"color:#2fd0d8\">{url}</a>. Pas d'inquiétude — Alex fonctionne, mais il en sait encore peu sur votre hôtel.",
        "action": "Merci de compléter le profil de l'hôtel dans le portail (adresse, description, services, orientation dans l'hôtel, conseils aux alentours). Plus vous en renseignez, mieux Alex répond à vos clients.",
        "btn": "Compléter le profil de l'hôtel",
        "help": "Besoin d'aide ?",
    },
    "it": {
        "subject": "{hotel_name}: impossibile caricare le informazioni dal sito — completate il profilo dell'hotel",
        "greeting": "Buongiorno,",
        "intro": "purtroppo non siamo riusciti a caricare automaticamente le informazioni su {hotel_name} dal vostro sito <a href=\"{url}\" style=\"color:#2fd0d8\">{url}</a>. Nessun problema — Alex funziona, ma per ora sa poco del vostro hotel.",
        "action": "Vi preghiamo di completare il profilo dell'hotel nel portale (indirizzo, descrizione, servizi, orientamento nell'hotel, consigli nei dintorni). Più informazioni inserite, meglio Alex risponde agli ospiti.",
        "btn": "Completare il profilo dell'hotel",
        "help": "Avete bisogno di aiuto?",
    },
    "es": {
        "subject": "{hotel_name}: no se pudo cargar la información del sitio web — complete el perfil del hotel",
        "greeting": "Buenos días,",
        "intro": "lamentablemente no pudimos cargar automáticamente la información sobre {hotel_name} desde su sitio web <a href=\"{url}\" style=\"color:#2fd0d8\">{url}</a>. No pasa nada — Alex sigue funcionando, pero por ahora sabe poco de su hotel.",
        "action": "Complete el perfil del hotel en el portal (dirección, descripción, servicios, orientación en el hotel, consejos de la zona). Cuanto más complete, mejor responderá Alex a sus huéspedes.",
        "btn": "Completar el perfil del hotel",
        "help": "¿Necesita ayuda?",
    },
    "en": {
        "subject": "{hotel_name}: we could not load information from your website — please fill in the hotel profile",
        "greeting": "Hello,",
        "intro": "unfortunately we could not automatically load information about {hotel_name} from your website <a href=\"{url}\" style=\"color:#2fd0d8\">{url}</a>. No worries — Alex keeps working, it just knows little about your hotel so far.",
        "action": "Please fill in the hotel profile in the portal (address, description, services, getting around the hotel, local tips). The more you fill in, the better Alex answers your guests.",
        "btn": "Fill in the hotel profile",
        "help": "Need help?",
    },
}


async def _notify_scrape_failed(hotel_id: str, hotel: dict, hotel_url: str, reason: str) -> bool:
    """Neúspěšný import webu: jeden e-mail hotelu (jazyk podle země jako onboarding e-mail) + jedna zpráva adminovi.
    Vrací True, když hotel už nemá smysl znovu upozorňovat (e-mail odešel, nebo hotel nemá adresu)."""
    hotel_name = hotel.get("name") or "Hotel"
    hotel_email = (hotel.get("registration_email") or hotel.get("email") or "").strip()
    country = (hotel.get("country") or "").upper()
    lang = COUNTRY_LANG_MAP.get(country, "en")
    t = _SCRAPE_FAILED_TEXTS.get(lang) or _SCRAPE_FAILED_TEXTS["en"]
    base_url = os.getenv("BASE_URL", "https://smartestguide-production.up.railway.app").rstrip("/")
    token = hotel.get("hotel_token", "")
    portal_url = f"{base_url}/portal?token={token}" if token else base_url
    _esc = lambda x: str(x).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    url_safe = _esc(hotel_url)

    # 1) Admin — interní zpráva (česky, jako ostatní interní notifikace)
    admin_to = _admin_notify_bcc()  # admin dostane zprávu vždy
    if admin_to:
        admin_html = (f"<div style=\"font-family:Arial,sans-serif;color:#1a1a2e\">"
                      f"<h2 style=\"color:#c0392b\">Import webu po platbě SELHAL</h2>"
                      f"<p><strong>Hotel:</strong> {_esc(hotel_name)}<br>"
                      f"<strong>ID:</strong> {_esc(hotel_id)}<br>"
                      f"<strong>Web:</strong> <a href=\"{url_safe}\">{url_safe}</a><br>"
                      f"<strong>Důvod:</strong> {_esc(reason)}</p>"
                      f"<p>Hotel dostal e-mail s prosbou o ruční vyplnění profilu. Po opravě URL lze import zopakovat "
                      f"v adminu tlačítkem <strong>Rescrape</strong> (POST /api/hotels/{_esc(hotel_id)}/rescrape).</p></div>")
        await _brevo_send({
            "sender": {"name": "SMARTEST GUIDE", "email": "admin@smartestguide.com"},
            "to": admin_to,
            "subject": f"[SG] Import webu selhal: {hotel_name}",
            "htmlContent": admin_html,
            "textContent": (f"Import webu po platbe SELHAL\nHotel: {hotel_name}\nID: {hotel_id}\nWeb: {hotel_url}\n"
                            f"Duvod: {reason}\nRetry: POST /api/hotels/{hotel_id}/rescrape (admin Rescrape)."),
        }, f"Admin notifikace import-selhal hotel {hotel_id}")

    # 2) Hotel — stejná adresa a jazyk jako onboarding e-mail
    if not hotel_email:
        logging.warning("Hotel %s nema e-mail — upozorneni na neuspesny import webu nelze poslat", hotel_id)
        return True
    subject = t["subject"].format(hotel_name=hotel_name)
    intro = t["intro"].format(hotel_name=_esc(hotel_name), url=url_safe)
    html_body = f"""<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;color:#1a1a2e">
      <div style="background:#1a1a1a;padding:32px;text-align:center;border-radius:12px 12px 0 0;border-bottom:3px solid #2fd0d8">
        <h1 style="color:#fff;margin:0;font-size:28px;letter-spacing:.5px">SMARTEST GUIDE</h1>
      </div>
      <div style="background:#f8f9ff;padding:32px;border-radius:0 0 12px 12px">
        <h2 style="color:#1a1a2e;margin-bottom:12px">{t["greeting"]}</h2>
        <p style="color:#555;line-height:1.7;margin-bottom:16px">{intro}</p>
        <p style="color:#555;line-height:1.7;margin-bottom:24px">{t["action"]}</p>
        <div style="background:#fff;border:2px solid #2fd0d8;border-radius:10px;padding:20px;margin-bottom:24px;text-align:center">
          <a href="{portal_url}" style="display:inline-block;background:#2c5fae;color:#fff;text-decoration:none;padding:14px 32px;border-radius:8px;font-weight:700;font-size:16px">{t["btn"]} →</a>
        </div>
        <hr style="border:none;border-top:1px solid #e0e0f0;margin:20px 0"/>
        <p style="color:#888;font-size:12px;text-align:center">
          {t["help"]} <a href="mailto:admin@smartestguide.com" style="color:#2fd0d8">admin@smartestguide.com</a>
        </p>
      </div>
    </div>"""
    text_body = (f"{t['greeting']}\n\n{re.sub(r'<[^>]+>', '', intro)}\n\n{t['action']}\n\n"
                 f"{t['btn']}: {portal_url}\n\n{t['help']} admin@smartestguide.com")
    payload = {
        "sender": {"name": "SMARTEST GUIDE", "email": "admin@smartestguide.com"},
        "to": [{"email": hotel_email, "name": hotel_name}],
        "subject": subject,
        "htmlContent": html_body,
        "textContent": text_body,
    }
    _bcc = _admin_notify_bcc(exclude=hotel_email)
    if _bcc:
        payload["bcc"] = _bcc
    return await _brevo_send(payload, f"E-mail import-selhal hotel {hotel_id} lang={lang}")


async def auto_scrape_after_payment(hotel_id: str, hotel_url: str):
    """Po úspěšné platbě automaticky naskenuje web hotelu a doplní data do DB.
    Neúspěch (chyba stahování, chybějící Anthropic klíč, prázdný výsledek) se zaloguje, uloží na hotel
    (scraping_done=False, scraping_failed_at, scraping_error) a JEDNOU se ohlásí hotelu i adminovi."""
    try:
        reason, scraped = "", None
        s = db_get_settings()
        api_key = s.get("anthropic_api_key", "")
        # Počkej 3 sekundy aby se DB stihla uložit
        await asyncio.sleep(3)
        if not api_key:
            reason = "Anthropic API klíč není nastaven"
        else:
            try:
                scraped = await scrape_hotel_data(hotel_url, api_key)
            except Exception as e:
                reason = str(e) or type(e).__name__
            if not reason and _scrape_result_is_empty(scraped):
                reason = "web nevrátil ani popis, ani adresu hotelu (prázdný výsledek)"
        db = db_load()
        if hotel_id not in db["hotels"]:
            logging.warning("Auto-scrape: hotel %s v DB neexistuje, výsledek zahozen", hotel_id)
            return
        if not reason:
            # Doplň pouze pole která jsou prázdná (nepřepisuj existující data)
            for key, value in scraped.items():
                if key not in ("id", "created_at", "hotel_token", "subscription_active",
                              "stripe_customer_id", "stripe_subscription_id", "subscription_start"):
                    if key == "bed_count" and value:
                        # Uložit scraped hodnotu zvlášť — nepřepisovat registrovanou hodnotu
                        db["hotels"][hotel_id]["scraped_bed_count"] = value
                        # Přepsat bed_count jen pokud hotel neuvedl žádnou hodnotu při registraci
                        if not db["hotels"][hotel_id].get("registered_bed_count"):
                            db["hotels"][hotel_id]["registered_bed_count"] = db["hotels"][hotel_id].get("bed_count") or 0
                        if not db["hotels"][hotel_id].get("bed_count"):
                            db["hotels"][hotel_id]["bed_count"] = value
                    elif not db["hotels"][hotel_id].get(key) and value:
                        db["hotels"][hotel_id][key] = value
            db["hotels"][hotel_id]["scraping_done"] = True
            for k in ("scraping_failed_at", "scraping_error", "scraping_fail_notified"):
                db["hotels"][hotel_id].pop(k, None)
            db["hotels"][hotel_id]["updated_at"] = datetime.utcnow().isoformat()
            db_save(db)
            logging.info("Auto-scrape hotel %s OK (%s)", hotel_id, hotel_url)
            return
        # Neúspěch — zapsat na hotel a ohlásit (jen jednou)
        reason = reason.strip()[:200]
        logging.warning("Auto-scrape hotel %s SELHAL (%s): %s", hotel_id, hotel_url, reason)
        hotel = db["hotels"][hotel_id]
        hotel["scraping_done"] = False
        hotel["scraping_failed_at"] = datetime.utcnow().isoformat()
        hotel["scraping_error"] = reason
        hotel["updated_at"] = datetime.utcnow().isoformat()
        db_save(db)
        if hotel.get("scraping_fail_notified"):
            logging.info("Auto-scrape hotel %s: upozornění už odesláno dříve, znovu neposílám", hotel_id)
            return
        if await _notify_scrape_failed(hotel_id, hotel, hotel_url, reason):
            db = db_load()
            if hotel_id in db["hotels"]:
                db["hotels"][hotel_id]["scraping_fail_notified"] = True
                db_save(db)
    except Exception as e:
        logging.error("Auto-scrape hotel %s: neočekávaná chyba: %s", hotel_id, e, exc_info=True)

# ─────────────────────────────────────────────
# Stripe – platby a webhook
# ─────────────────────────────────────────────
@app.get("/api/stripe/checkout/{hotel_id}")
async def stripe_checkout(hotel_id: str, request: Request):
    """Vytvoří dynamickou Stripe Checkout Session (per-lůžko) pro reaktivaci/platbu z portálu.
    Nahrazuje statický payment link → vždy aktuální cena a žádný test/live link k údržbě."""
    db = db_load()
    s = db_get_settings()
    hotel = db["hotels"].get(hotel_id)
    if not hotel:
        raise HTTPException(404, "Hotel nenalezen")
    stripe_key = s.get("stripe_secret_key", "")
    if not stripe_key:
        raise HTTPException(400, "Stripe není nastaven")
    base = int(s.get("pricing_base", 199))
    threshold = int(s.get("pricing_threshold", 100))
    per_bed = float(s.get("pricing_per_bed", 2))
    beds = hotel.get("bed_count", 0) or 0
    price = base if beds <= threshold else int(base + (beds - threshold) * per_bed)
    base_url = get_base_url(request)
    try:
        import httpx
        async with httpx.AsyncClient() as client:
            r = await client.post(
                "https://api.stripe.com/v1/checkout/sessions",
                headers={"Authorization": f"Bearer {stripe_key}",
                         "Content-Type": "application/x-www-form-urlencoded"},
                data={
                    "mode": "subscription",
                    "locale": "en",   # Stripe komunikace vždy anglicky
                    "client_reference_id": hotel_id,
                    "customer_email": hotel.get("email", ""),
                    "success_url": f"{base_url}/success?hotel_id={hotel_id}",
                    "cancel_url": f"{base_url}/portal?token={hotel.get('hotel_token','')}",
                    "line_items[0][price_data][currency]": "eur",
                    "line_items[0][price_data][product_data][name]": f"SmartestGuide – {hotel.get('name','hotel')}",
                    "line_items[0][price_data][product_data][description]": f"AI concierge pro {beds} lůžek",
                    "line_items[0][price_data][recurring][interval]": "month",
                    "line_items[0][price_data][unit_amount]": str(price * 100),
                    "line_items[0][quantity]": "1",
                    "metadata[hotel_id]": hotel_id,
                },
                timeout=30.0,
            )
        if r.status_code != 200:
            logging.error("Stripe checkout (portal) chyba %s: %s", r.status_code, r.text[:200])
            raise HTTPException(502, "Nepodařilo se vytvořit platbu")
        url = r.json().get("url")
        if not url:
            raise HTTPException(502, "Stripe nevrátil URL")
        return {"status": "ok", "checkout_url": url, "hotel_name": hotel.get("name", "")}
    except HTTPException:
        raise
    except Exception as e:
        logging.error("Stripe checkout (portal) výjimka: %s", e)
        raise HTTPException(502, "Chyba při vytváření platby")

def _handle_apaleo_group_checkout(obj: dict, reg_id: str) -> dict:
    """FLOW 3 fáze 2: dokončený skupinový checkout → založ VŠECHNY vybrané hotely.
    První hotel = vlastník PMS tokenu a nositel Stripe subscription (billing parent);
    ostatní odkazují přes pms_token_ref + group_parent. Onboarding e-mail per hotel."""
    db = db_load()
    reg = (db.get("pending_apaleo_regs") or {}).get(reg_id)
    if not reg or reg.get("status") == "done":
        logging.info("Skupinový checkout %s: registrace nenalezena/hotova (duplicitní event?)", reg_id)
        return {"status": "ok", "note": "already_processed"}
    from datetime import timedelta
    now = datetime.utcnow()
    customer_id = obj.get("customer", "")
    subscription_id = obj.get("subscription", "")
    trial = (obj.get("metadata") or {}).get("trial_used", "0") == "0"
    period_end = (now + timedelta(days=44 if trial else 30)).isoformat()
    _by_code = {p["code"]: p for p in reg.get("properties") or []}
    codes = [c for c in (reg.get("selected_codes") or []) if c in _by_code]
    if not codes:
        logging.error("Skupinový checkout %s: žádné platné property", reg_id)
        return {"status": "ok", "note": "no_codes"}
    created = []
    parent_id = None
    for i, code in enumerate(codes):
        p = _by_code[code]
        nid = str(uuid.uuid4())
        hotel = {
            "id": nid, "created_at": now.isoformat(), "updated_at": now.isoformat(),
            "qr_code_id": str(uuid.uuid4()),
            "hotel_token": str(uuid.uuid4()).replace("-", ""),
            "name": p["name"] or p["code"],
            "origin": "apaleo_group", "origin_source": "apaleo_registration",
            "subscription_active": True,
            "subscription_start": now.isoformat(),
            "subscription_period_end": period_end,
            "stripe_customer_id": customer_id,
            "email": reg.get("contact_email", ""), "registration_email": reg.get("contact_email", ""),
            "phone": reg.get("contact_phone", ""), "contact_name": reg.get("contact_name", ""),
            "country": reg.get("country", ""), "ico": reg.get("ico", ""),
            "dic": reg.get("dic", ""), "billing_name": reg.get("billing_name", ""),
            "acquired_by": "auto", "acquisition_channel": "apaleo_store",
            "acquired_at": now.isoformat(),
            "source": "apaleo", "group_discount_pct": reg.get("group_discount_pct", 0),
            "pms_type": "apaleo", "pms_property_id": p["code"],
            "bed_count": int(p.get("beds") or 0), "registered_bed_count": int(p.get("beds") or 0),
        }
        if p.get("checkin_time"):
            hotel["checkin_time"] = p["checkin_time"]
        if p.get("checkout_time"):
            hotel["checkout_time"] = p["checkout_time"]
        if p.get("unit_count"):
            hotel["pms_unit_count"] = int(p["unit_count"])
        if p.get("address"):
            hotel["address"] = p["address"]
        if p.get("country") and not hotel.get("country"):
            hotel["country"] = p["country"]
        if p.get("description"):
            hotel["description"] = str(p["description"])[:1200]
        # Typy pokojů + měna z Apalea → sekce „další informace" (Martin: vytáhnout maximum)
        _extra_bits = []
        if p.get("room_types"):
            _rt = "; ".join(
                f"{r['name']} ({r['maxPersons']} pers.)" + (f" × {r['units']}" if r.get("units") else "")
                for r in p["room_types"][:12] if r.get("name"))
            if _rt:
                _extra_bits.append(f"Room types (from Apaleo): {_rt}")
        if p.get("currency"):
            _extra_bits.append(f"Hotel currency: {p['currency']}")
        if _extra_bits:
            hotel["extra_info"] = "\n".join(_extra_bits)
        _web = (reg.get("property_websites") or {}).get(p["code"], "")
        if _web:
            hotel["url"] = _web
            hotel["source_url"] = _web
        if trial:
            hotel["trial_used"] = True
            hotel["trial_start"] = now.isoformat()
        if i == 0:
            parent_id = nid
            hotel["pms_refresh_token"] = reg.get("refresh_token", "")
            hotel["pms_scope"] = reg.get("scope", "")   # viz apaleo_callback — udělený scope
            hotel["stripe_subscription_id"] = subscription_id
        else:
            hotel["pms_token_ref"] = parent_id
            hotel["group_parent"] = parent_id
        _ensure_slug(db, nid, hotel)
        db["hotels"][nid] = hotel
        created.append(hotel)
    # Trial záznam na billing parentovi (skupinová částka na Stripe faktuře; interní
    # záznam nese cenu parenta — známé zjednodušení, dořeší se s ekonomikou skupin)
    if trial and parent_id:
        try:
            _first_pay = (now + timedelta(days=14)).date().isoformat()
            _create_invoice_record(db, parent_id, db["hotels"][parent_id], trial=True, payment_due=_first_pay)
        except Exception as e:
            logging.warning("Trial záznam skupiny selhal: %s", e)
    reg["status"] = "done"
    reg.pop("refresh_token", None)   # token už žije na parent hotelu
    db_save(db)
    logging.warning("SKUPINOVÁ registrace %s: založeno %d hotelů (%s), parent %s",
                    reg_id, len(created), ", ".join(h["pms_property_id"] for h in created), parent_id)
    _base = os.getenv("BASE_URL", "https://smartestguide-production.up.railway.app")
    for h in created:
        _purl = f"{_base}/portal?token={h['hotel_token']}"
        _spawn(send_onboarding_email(h["id"], _purl, h["name"], h.get("email", "")))
        if h.get("url"):
            # Vlastník zadal web → standardní scraping profilu jako u běžné registrace
            _spawn(auto_scrape_after_payment(h["id"], h["url"]))
    return {"status": "ok", "created": len(created)}

@app.post("/api/stripe/webhook")
async def stripe_webhook(request: Request):
    """Zpracuje Stripe webhook – aktivuje předplatné po úspěšné platbě."""
    payload = await request.body()
    sig = request.headers.get("stripe-signature", "")
    s = db_get_settings()
    webhook_secret = s.get("stripe_webhook_secret", "")

    # Ověř podpis pokud máme webhook secret
    if webhook_secret:
        try:
            # Stripe signature verification
            parts = {k: v for p in sig.split(",") for k, v in [p.split("=", 1)]}
            ts = parts.get("t", "")
            v1 = parts.get("v1", "")
            signed = f"{ts}.{payload.decode()}"
            mac = hmac.new(webhook_secret.encode(), signed.encode(), hashlib.sha256); expected = mac.hexdigest()
            if not hmac.compare_digest(expected, v1):
                raise HTTPException(400, "Neplatny podpis")
        except Exception:
            raise HTTPException(400, "Chyba overeni podpisu")

    try:
        event = json.loads(payload)
    except Exception:
        raise HTTPException(400, "Neplatny JSON")

    event_type = event.get("type", "")

    # SKUPINOVÁ registrace přes Apaleo (metadata apaleo_reg_id) → vlastní větev,
    # generická logika níže se jí netýká (client_reference_id není hotel)
    if event_type == "checkout.session.completed":
        _grp_obj = event.get("data", {}).get("object", {})
        _reg_id = (_grp_obj.get("metadata") or {}).get("apaleo_reg_id", "")
        if _reg_id:
            return _handle_apaleo_group_checkout(_grp_obj, _reg_id)

    # checkout.session.completed – jednorázová platba nebo první platba subscription
    if event_type in ("checkout.session.completed", "invoice.payment_succeeded"):
        obj = event.get("data", {}).get("object", {})
        hotel_id = obj.get("client_reference_id") or obj.get("metadata", {}).get("hotel_id")
        customer_id = obj.get("customer", "")
        subscription_id = obj.get("subscription", "")

        # Pro invoice.payment_succeeded najdi hotel dle customer_id pokud chybí hotel_id
        if not hotel_id and customer_id and event_type == "invoice.payment_succeeded":
            db_tmp = db_load()
            # Skupina: všech N hotelů sdílí customer_id → fakturu/obnovu řeší BILLING
            # PARENT (hotel bez group_parent, ideálně se shodným subscription_id)
            _cands = [(hid, h) for hid, h in db_tmp["hotels"].items()
                      if h.get("stripe_customer_id") == customer_id]
            _cands.sort(key=lambda kv: (bool(kv[1].get("group_parent")),
                                        kv[1].get("stripe_subscription_id") != subscription_id))
            if _cands:
                hotel_id = _cands[0][0]

        if hotel_id:
            db = db_load()
            if hotel_id in db["hotels"]:
                from datetime import timedelta
                now = datetime.utcnow()
                db["hotels"][hotel_id]["subscription_active"] = True
                db["hotels"][hotel_id]["stripe_customer_id"] = customer_id
                if subscription_id:
                    db["hotels"][hotel_id]["stripe_subscription_id"] = subscription_id
                db["hotels"][hotel_id]["updated_at"] = now.isoformat()

                if event_type == "checkout.session.completed":
                    # První platba — nastav trial a subscription_start
                    trial_used_meta = obj.get("metadata", {}).get("trial_used", "0")
                    db["hotels"][hotel_id]["subscription_start"] = now.isoformat()
                    if trial_used_meta == "0":
                        # Trial 14 dní zdarma, pak 30 dní placeno
                        db["hotels"][hotel_id]["trial_used"] = True
                        db["hotels"][hotel_id]["trial_start"] = now.isoformat()
                        db["hotels"][hotel_id]["subscription_period_end"] = (now + timedelta(days=44)).isoformat()
                        # Viditelný trial záznam v přehledu: €0, čeká se na první platbu (14. den)
                        try:
                            _first_pay = (now + timedelta(days=14)).date().isoformat()
                            _create_invoice_record(db, hotel_id, db["hotels"][hotel_id], trial=True, payment_due=_first_pay)
                            logging.info("Trial záznam vytvořen pro hotel %s (první platba %s)", hotel_id, _first_pay)
                        except Exception as e:
                            logging.warning("Trial záznam selhal pro hotel %s: %s", hotel_id, e)
                    else:
                        # Bez trialu — rovnou 30 dní
                        db["hotels"][hotel_id]["subscription_period_end"] = (now + timedelta(days=30)).isoformat()

                elif event_type == "invoice.payment_succeeded":
                    # Obnovení předplatného — prodloužit o 30 dní od konce aktuálního období
                    # Idempotency check — Stripe může poslat event 2x
                    invoice_id = obj.get("id", "")
                    last_invoice = db["hotels"][hotel_id].get("last_processed_invoice", "")
                    if invoice_id and invoice_id == last_invoice:
                        logging.info("Duplicate invoice event %s for hotel %s, skipping", invoice_id, hotel_id)
                        return {"status": "ok", "note": "duplicate"}
                    db["hotels"][hotel_id]["last_processed_invoice"] = invoice_id
                    current_end_str = db["hotels"][hotel_id].get("subscription_period_end", "")
                    try:
                        current_end = datetime.fromisoformat(current_end_str)
                        new_end = max(current_end, now) + timedelta(days=30)
                    except Exception:
                        new_end = now + timedelta(days=30)
                    db["hotels"][hotel_id]["subscription_period_end"] = new_end.isoformat()
                    # Skupina: obnova parenta prodlužuje i všechny jeho hotely (jedna faktura platí za celou skupinu)
                    for _cid, _ch in db["hotels"].items():
                        if _ch.get("group_parent") == hotel_id:
                            _ch["subscription_period_end"] = new_end.isoformat()
                            _ch["subscription_active"] = True
                            _ch["updated_at"] = now.isoformat()

                    # Faktura JEN když Stripe reálně strhl peníze (amount_paid > 0).
                    # Nulové trialové faktury (amount_paid=0) přeskoč — trial má vlastní
                    # záznam z checkoutu. Idempotenci hlídá last_processed_invoice výše.
                    amount_paid_cents = obj.get("amount_paid", 0) or 0
                    if amount_paid_cents > 0:
                        try:
                            inv = _create_invoice_record(db, hotel_id, db["hotels"][hotel_id], status="paid",
                                                         amount_net=amount_paid_cents / 100.0)
                            logging.info("Auto-faktura %s (PAID) vytvořena pro hotel %s", inv.get("invoice_number"), hotel_id)
                            # Pošli fakturu hotelu e-mailem (PDF v příloze)
                            _h = db["hotels"][hotel_id]
                            if not _h.get("hotel_token"):
                                import uuid as _uuid
                                _h["hotel_token"] = str(_uuid.uuid4()).replace("-", "")
                            _base = os.getenv("BASE_URL", "https://smartestguide-production.up.railway.app")
                            _purl = f"{_base}/portal?token={_h['hotel_token']}"
                            _spawn(send_invoice_email(_h, inv, _purl))
                        except Exception as e:
                            logging.warning("Auto-faktura selhala pro hotel %s: %s", hotel_id, e)

                        # Provize partnerovi za KAŽDÝ zaplacený měsíc (opakovaný model, idempotentní per hotel+měsíc)
                        try:
                            _create_commission_if_eligible(db, hotel_id, now.strftime("%Y-%m"))
                        except Exception as e:
                            logging.warning("Vytvoření provize selhalo pro hotel %s: %s", hotel_id, e)
                    else:
                        logging.info("invoice.payment_succeeded amount_paid=0 (trial) pro hotel %s — fakturu ani provizi negeneruji", hotel_id)

                db_save(db)

                # Po checkout.session.completed VŽDY: vygeneruj portal token + pošli onboarding
                # (NEZÁVISLE na tom, jestli má hotel vyplněný web — URL je nepovinná!).
                # Scraping webu jen když hotel web má.
                if event_type == "checkout.session.completed":
                    hotel_email = db["hotels"][hotel_id].get("email", "")
                    hotel_name = db["hotels"][hotel_id].get("name", "Hotel")
                    if not db["hotels"][hotel_id].get("hotel_token"):
                        import uuid as _uuid
                        db["hotels"][hotel_id]["hotel_token"] = str(_uuid.uuid4()).replace("-", "")
                        db_save(db)
                    token = db["hotels"][hotel_id]["hotel_token"]
                    base_url = os.getenv("BASE_URL", "https://smartestguide-production.up.railway.app")
                    portal_url = f"{base_url}/portal?token={token}"
                    # Onboarding NA POZADÍ — webhook musí Stripe odpovědět rychle. _spawn drží referenci (žádný GC).
                    logging.warning("Onboarding trigger -> hotel %s (%s)", hotel_id, hotel_email)
                    _spawn(send_onboarding_email(hotel_id, portal_url, hotel_name, hotel_email))
                    # Scraping webu jen když hotel web má
                    hotel_url = db["hotels"][hotel_id].get("url") or db["hotels"][hotel_id].get("source_url")
                    if hotel_url:
                        _spawn(auto_scrape_after_payment(hotel_id, hotel_url))

    # customer.subscription.deleted – zrušení předplatného
    elif event_type == "customer.subscription.deleted":
        obj = event.get("data", {}).get("object", {})
        customer_id = obj.get("customer", "")
        db = db_load()
        for hid, h in list(db["hotels"].items()):
            if h.get("stripe_customer_id") == customer_id:
                db["hotels"][hid]["subscription_active"] = False
                db["hotels"][hid]["subscription_end"] = datetime.utcnow().isoformat()
                db["hotels"][hid]["updated_at"] = datetime.utcnow().isoformat()
                # Skupina: zrušení subscription deaktivuje i všechny hotely parenta
                for _cid, _ch in db["hotels"].items():
                    if _ch.get("group_parent") == hid:
                        _ch["subscription_active"] = False
                        _ch["subscription_end"] = datetime.utcnow().isoformat()
                        _ch["updated_at"] = datetime.utcnow().isoformat()
                db_save(db)
                break

    return {"status": "ok"}

# Manuální aktivace/deaktivace z adminu
@app.post("/api/hotels/{hotel_id}/subscription")
def toggle_subscription(hotel_id: str, active: bool):
    db = db_load()
    if hotel_id not in db["hotels"]:
        raise HTTPException(404, "Hotel nenalezen")
    db["hotels"][hotel_id]["subscription_active"] = active
    db["hotels"][hotel_id]["updated_at"] = datetime.utcnow().isoformat()
    # Při aktivaci nastav zaplacená lůžka = aktuální počet a zruš případnou archivaci (obnovení)
    if active:
        beds = db["hotels"][hotel_id].get("bed_count", 0)
        db["hotels"][hotel_id]["subscription_paid_beds"] = beds
        db["hotels"][hotel_id]["archived"] = False
    db_save(db)
    return {"status": "ok", "subscription_active": active}

def hotel_is_english_only(hotel: dict) -> bool:
    """Vrátí True pokud hotel používá pouze angličtinu (bez překladu)."""
    langs = hotel.get("languages") or []
    if not langs:
        return False
    # Pokud jsou jazyky ['en'] nebo pouze angličtina
    langs_lower = [l.lower().strip() for l in langs]
    en_variants = {'en', 'english', 'anglicky', 'anglictina'}
    if len(langs_lower) == 1 and langs_lower[0] in en_variants:
        return True
    return False

def get_hotel_lang(hotel: dict) -> str:
    """Vrátí primární jazyk hotelu (výchozí cs)."""
    langs = hotel.get("languages") or []
    if not langs:
        return "cs"
    first = langs[0].lower().strip()
    lang_map = {
        "czech": "cs", "cestina": "cs", "cs": "cs",
        "english": "en", "en": "en",
        "german": "de", "de": "de", "nemcina": "de",
        "slovak": "sk", "sk": "sk",
        "french": "fr", "fr": "fr",
        "italian": "it", "it": "it",
        "spanish": "es", "es": "es",
        "polish": "pl", "pl": "pl",
    }
    return lang_map.get(first, "cs")


# ─────────────────────────────────────────────
# Embed widget
# ─────────────────────────────────────────────
@app.get("/widget.js")
def serve_widget(hotel_id: str, request: Request, lang: str = "auto"):
    """JavaScript widget pro vložení na web hotelu."""
    base = get_base_url(request)
    _wdb = db_load(); _whotel = _wdb["hotels"].get(hotel_id)
    guest_url = _guest_url(base, hotel_id, _whotel)
    js = f"""/* SmartestGuide Widget v1 */
(function(){{
  var btn = document.createElement('div');
  btn.id = 'sg-widget-btn';
  btn.innerHTML = '<span style="font-size:22px">💬</span>';
  btn.style.cssText = 'position:fixed;bottom:24px;right:24px;width:56px;height:56px;border-radius:50%;background:linear-gradient(135deg,#6c63ff,#2fd0d8);display:flex;align-items:center;justify-content:center;cursor:pointer;box-shadow:0 4px 20px rgba(108,99,255,.5);z-index:9999;transition:transform .2s';
  btn.onmouseenter = function(){{ this.style.transform='scale(1.1)'; }};
  btn.onmouseleave = function(){{ this.style.transform='scale(1)'; }};
  btn.onclick = function(){{
    var w = window.open('{guest_url}','sg_concierge','width=420,height=700,right=24,bottom=24');
    if(!w) window.location.href = '{guest_url}';
  }};
  var tooltip = document.createElement('div');
  tooltip.innerHTML = 'Chat with our AI concierge';
  tooltip.style.cssText = 'position:fixed;bottom:88px;right:24px;background:#1a1d2e;color:#e8eaf6;font-size:13px;padding:8px 14px;border-radius:8px;white-space:nowrap;z-index:9999;opacity:0;transition:opacity .2s;pointer-events:none;font-family:sans-serif';
  btn.onmouseenter = function(){{ this.style.transform='scale(1.1)'; tooltip.style.opacity='1'; }};
  btn.onmouseleave = function(){{ this.style.transform='scale(1)'; tooltip.style.opacity='0'; }};
  document.body.appendChild(btn);
  document.body.appendChild(tooltip);
}})();"""
    return HTMLResponse(content=js, media_type="application/javascript")

# ─────────────────────────────────────────────
# Analytics
# ─────────────────────────────────────────────
_TOPIC_RULES = [
    ("🍳 Snídaně / strava", ["snídan", "breakfast", "frühstück", "menu", "jídel", "restaur", "večeř", "oběd", "lunch", "dinner", "essen", "colazione", "desayuno"]),
    ("⏰ Check-in/out", ["check", "odjezd", "příjezd", "ubytov", "vystěhov", "anreise", "abreise"]),
    ("🅿️ Parkování", ["park", "garáž", "garage", "parcheggio"]),
    ("💆 Wellness / spa", ["wellness", "spa", "saun", "masáž", "massage", "bazén", "pool", "vířivk", "jacuzzi"]),
    ("📶 WiFi / internet", ["wifi", "wi-fi", "internet", "heslo", "password", "passwort"]),
    ("🗺 Okolí / tipy", ["okolí", "tip", "výlet", "navštívit", "vidět", "visit", "around", "doporuč", "recommend", "sehenswürdig", "attraction", "muzeum", "museum", "hrad", "castle"]),
    ("🚕 Doprava", ["taxi", "bus", "vlak", "train", "letiště", "airport", "mhd", "tram", "uber"]),
    ("🛏 Pokoj / služby", ["pokoj", "room", "zimmer", "klimatizac", "ručník", "towel", "úklid", "cleaning", "povlečen", "klíč", "key"]),
    ("💳 Účet / platby", ["účet", "balance", "plat", "bill", "invoice", "rechnung", "zaplat", "cena", "price", "kolik stojí"]),
]

def _classify_topic(q: str) -> str:
    low = (q or "").lower()
    for label, kws in _TOPIC_RULES:
        if any(k in low for k in kws):
            return label
    return "💬 Ostatní"

@app.get("/api/hotels/{hotel_id}/questions")
def get_hotel_questions(hotel_id: str):
    """Posledních 50 reálných dotazů hostů + rozpad podle témat (pro admin analytiku)."""
    db = db_load()
    if hotel_id not in db.get("hotels", {}):
        raise HTTPException(404, "Hotel nenalezen")
    a = db.get("analytics", {}).get(hotel_id, {}) or {}
    out = []
    topics = {}
    for q in (a.get("recent_questions") or [])[:50]:
        t = _classify_topic(q.get("q", ""))
        topics[t] = topics.get(t, 0) + 1
        out.append({"q": q.get("q", ""), "lang": q.get("lang", ""), "flagged": bool(q.get("flagged")),
                    "at": q.get("at", ""), "topic": t})
    topic_list = sorted(topics.items(), key=lambda x: -x[1])
    return {"status": "ok", "questions": out, "topics": [{"topic": t, "count": c} for t, c in topic_list],
            "note": "Posledních 50 dotazů (starší se neuchovávají — jen agregáty)."}

@app.get("/api/hotels/{hotel_id}/analytics")
def get_analytics(hotel_id: str):
    db = db_load()
    if hotel_id not in db.get("hotels", {}):
        raise HTTPException(404, "Hotel nenalezen")
    analytics = db.get("analytics", {}).get(hotel_id, {"total": 0, "topics": {}})
    return {"status": "ok", "analytics": analytics}

@app.get("/api/hotel-portal/analytics")
def portal_analytics(token: str):
    h = find_hotel_by_token(token)
    if not h:
        raise HTTPException(403, "Neplatny token")
    db = db_load()
    analytics = db.get("analytics", {}).get(h["id"], {"total": 0, "topics": {}})
    return {"status": "ok", "analytics": analytics}

@app.get("/api/analytics/overview")
def analytics_overview():
    """Souhrnná usage analytika napříč hotely — jen pro admina.
    POZOR: záměrně NENÍ pod /api/admin/ (ten prefix je veřejný kvůli loginu),
    takže tento endpoint chrání _admin_gate cookie."""
    db = db_load()
    hotels = db.get("hotels", {})
    analytics = db.get("analytics", {})
    now = datetime.utcnow()
    cur_key = now.strftime("%Y-%m")
    # Posledních 12 měsíců, od nejstaršího po aktuální
    month_keys = [_month_key_shift(cur_key, -i) for i in range(11, -1, -1)]

    months = {mk: {"count": 0, "flagged": 0, "devices": 0, "visits": 0, "visitors": 0} for mk in month_keys}
    langs_total = {}
    hotels_out = []
    grand_total = 0

    for hid, h in hotels.items():
        a = analytics.get(hid, {}) or {}
        monthly = a.get("monthly", {}) or {}
        for mk in month_keys:
            m = monthly.get(mk) or {}
            months[mk]["count"] += int(m.get("count", 0))
            months[mk]["flagged"] += int(m.get("flagged", 0))
            months[mk]["devices"] += len(m.get("devices") or {})
            months[mk]["visits"] += int(m.get("visits", 0))
            months[mk]["visitors"] += len(m.get("visit_devices") or {})
            for code, n in (m.get("langs") or {}).items():
                langs_total[code] = langs_total.get(code, 0) + int(n)
        cur = monthly.get(cur_key) or {}
        prev = monthly.get(_month_key_shift(cur_key, -1)) or {}
        cur_n, prev_n = int(cur.get("count", 0)), int(prev.get("count", 0))
        trend = round((cur_n - prev_n) / prev_n * 100) if prev_n > 0 else None
        top = sorted((cur.get("langs") or {}).items(), key=lambda kv: kv[1], reverse=True)[:3]
        last_chat = a.get("last_chat")
        silent_days = None
        if last_chat:
            try:
                silent_days = max(0, (now - datetime.fromisoformat(last_chat)).days)
            except Exception:
                pass
        total = int(a.get("total", 0))
        grand_total += total
        visits_total = int(a.get("visits_total", 0))
        hotels_out.append({
            "id": hid,
            "name": h.get("name") or hid,
            "active": bool(h.get("subscription_active")),
            "total": total,
            "month_count": cur_n,
            "month_devices": len(cur.get("devices") or {}),
            "month_visits": int(cur.get("visits", 0)),
            "month_visitors": len(cur.get("visit_devices") or {}),
            "visits_total": visits_total,
            "prev_count": prev_n,
            "trend_pct": trend,
            "month_flagged": int(cur.get("flagged", 0)),
            "flagged_total": int(a.get("flagged_count", 0)),
            "last_chat": last_chat,
            "silent_days": silent_days,
            "top_langs": [{"code": c, "count": n} for c, n in top],
        })

    hotels_out.sort(key=lambda x: (x["month_count"], x["total"]), reverse=True)
    cur_m = months[cur_key]
    prev_m = months[_month_key_shift(cur_key, -1)]
    trend_all = (round((cur_m["count"] - prev_m["count"]) / prev_m["count"] * 100)
                 if prev_m["count"] > 0 else None)
    top_langs = sorted(langs_total.items(), key=lambda kv: kv[1], reverse=True)[:6]
    return {
        "status": "ok",
        "months": [{"key": mk, **months[mk]} for mk in month_keys],
        "summary": {
            "grand_total": grand_total,
            "grand_visits": sum(x["visits_total"] for x in hotels_out),
            "month_visits": cur_m["visits"],
            "month_visitors": cur_m["visitors"],
            "month_count": cur_m["count"],
            "prev_month_count": prev_m["count"],
            "trend_pct": trend_all,
            "month_flagged": cur_m["flagged"],
            "month_devices": cur_m["devices"],
            "hotels_with_usage": sum(1 for x in hotels_out if x["month_count"] > 0),
            "hotels_total": len(hotels_out),
        },
        "top_langs": [{"code": c, "count": n} for c, n in top_langs],
        "hotels": hotels_out,
    }

# Dotaz na PRODLOUŽENÍ pobytu (heuristika napříč jazyky) → spustí čtení živé
# nabídky z Apaleo offers.read. Substring match, case-insensitive.
_EXTENSION_INTENT_RE = re.compile(
    r"prodlou[žz]|z[ůu]stat (d[ée]le|je[š]t[ěe])|dal[šs][íi] noc|extend|extension|"
    r"stay (longer|another|an extra|one more)|another night|extra night|more night|"
    r"verl[äa]nger|l[äa]nger bleiben|noch eine nacht|prolonger|nuit de plus|rester plus|"
    r"prolongar|extender|una noche m[áa]s|quedarn?os m[áa]s|prolungare|un'?altra notte|"
    r"przed[łl]u[żz]|jeszcze jedn[ąa] noc|продлить|продлени|еще одну ночь|ещё одну ночь|"
    r"продовжити|ще одну ніч", re.IGNORECASE)

# Slovní číslovky pro počet nocí prodloužení („two more nights", „o dvě noci")
_NIGHT_WORDS = {
    "jednu": 1, "jedné": 1, "jednou": 1, "dvě": 2, "dve": 2, "tři": 3, "tri": 3,
    "čtyři": 4, "ctyri": 4, "pět": 5, "pet": 5,
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "eine": 1, "einer": 1, "zwei": 2, "drei": 3, "vier": 4,
    "une": 1, "deux": 2, "trois": 3, "una": 1, "dos": 2, "tres": 3,
    "un'altra": 1, "due": 2, "tre": 3,
}

# Fráze naznačující, že Alexovi chyběla informace (heuristika napříč jazyky)

def _log_ai_media_usage(hotel_id: str, tts_chars: int = 0, stt_sec: float = 0.0):
    """Zapíše spotřebu TTS znaků / STT sekund per hotel a měsíc (přesná ekonomika)."""
    if not hotel_id or (not tts_chars and not stt_sec):
        return
    try:
        db = db_load()
        if hotel_id not in db.get("hotels", {}):
            _hid, _h = _resolve_hotel(db, hotel_id)
            if not _h:
                return
            hotel_id = _hid
        a = db.setdefault("analytics", {}).setdefault(hotel_id, {"total": 0, "topics": {}})
        _mk = datetime.utcnow().strftime("%Y-%m")
        _au = a.setdefault("ai_usage", {}).setdefault(_mk, {"in": 0, "out": 0, "tts_chars": 0, "stt_sec": 0.0})
        if tts_chars:
            _au["tts_chars"] = _au.get("tts_chars", 0) + int(tts_chars)
        if stt_sec:
            _au["stt_sec"] = round(_au.get("stt_sec", 0.0) + float(stt_sec), 1)
        db_save(db)
    except Exception as e:
        logging.warning("AI usage log selhal (%s): %s", hotel_id, e)

def _log_guest_question(hotel_id: str, message: str, language: str, reply: str, device_id: str = "", in_tokens: int = 0, out_tokens: int = 0):
    """Zaloguje dotaz hosta do analytiky + drží posledních 50 reálných dotazů (pro doplnění mezer).
    Nově i REÁLNÉ tokeny z Anthropic usage → přesná ekonomika per hotel/měsíc."""
    if not message:
        return
    db = db_load()
    analytics = db.setdefault("analytics", {})
    a = analytics.setdefault(hotel_id, {"total": 0, "topics": {}})
    a["total"] = a.get("total", 0) + 1
    if in_tokens or out_tokens:
        _mk = datetime.utcnow().strftime("%Y-%m")
        _au = a.setdefault("ai_usage", {}).setdefault(_mk, {"in": 0, "out": 0, "tts_chars": 0, "stt_sec": 0.0})
        _au["in"] = _au.get("in", 0) + in_tokens
        _au["out"] = _au.get("out", 0) + out_tokens
    now = datetime.utcnow()
    a["last_chat"] = now.isoformat()
    flagged = alex_learn.looks_unanswered(reply)
    rq = a.setdefault("recent_questions", [])
    rq.insert(0, {
        "q": (message or "")[:300],
        "lang": language or "",
        "flagged": flagged,
        "at": now.isoformat(),
    })
    del rq[50:]
    if flagged:
        a["flagged_count"] = a.get("flagged_count", 0) + 1
    # Měsíční agregace (pro měsíční report hotelu) — count + jazyky + flagged
    month_key = now.strftime("%Y-%m")
    monthly = a.setdefault("monthly", {})
    m = monthly.setdefault(month_key, {"count": 0, "flagged": 0, "langs": {}})
    m["count"] = m.get("count", 0) + 1
    if flagged:
        m["flagged"] = m.get("flagged", 0) + 1
    if language:
        m.setdefault("langs", {})[language] = m["langs"].get(language, 0) + 1
    # Unikátní zařízení: ukládáme jen zkrácený hash (pseudonymizace), cap 2000/měsíc proti bobtnání JSONB
    if device_id:
        dh = hashlib.sha256(device_id.encode()).hexdigest()[:12]
        dv = m.setdefault("devices", {})
        if dh in dv or len(dv) < 2000:
            dv[dh] = dv.get(dh, 0) + 1
    # Podklady pro stránku Přehled: hodina a den v týdnu (místní čas hotelu), téma, dotazy bez odpovědi.
    # Chyba tady nesmí shodit záznam dotazu.
    try:
        analytics_view.record_question(
            a, m, local_now=_hotel_now(db.get("hotels", {}).get(hotel_id) or {}), utc_now=now,
            message=message, language=language, flagged=flagged, topic=_classify_topic(message))
    except Exception as e:
        logging.warning("analytics_view.record_question (%s): %s", hotel_id, e)
    # Nech jen posledních 18 měsíců, ať data.json nebobtná
    if len(monthly) > 18:
        for k in sorted(monthly.keys())[:-18]:
            monthly.pop(k, None)
    db_save(db)

# ─────────────────────────────────────────────
# Email reminder
# ─────────────────────────────────────────────
def hotel_profile_completeness(hotel: dict) -> dict:
    """Skóre vyplněnosti — POČÍTÁ ZE STEJNÝCH SEZNAMŮ jako banner v portálu
    (_PROFILE_REQUIRED/_PROFILE_BONUS). Do 2. 8. 2026 tu byla vlastní odlišná sada
    polí → analytika/remindery ukazovaly jiné procento (90) než banner (96)."""
    filled_req = [k for k, _ in _PROFILE_REQUIRED if hotel.get(k)]
    filled_bon = [k for k, _ in _PROFILE_BONUS if hotel.get(k)]
    missing = [k for k, _ in _PROFILE_REQUIRED if not hotel.get(k)]
    # Skóre: required = 80 %, bonus = 20 % — stejné zaokrouhlení jako banner!
    req_score = round((len(filled_req) / len(_PROFILE_REQUIRED)) * 80)
    bon_score = round((len(filled_bon) / len(_PROFILE_BONUS)) * 20)
    score = req_score + bon_score
    return {
        "score": score,
        "filled_required": len(filled_req),
        "total_required": len(_PROFILE_REQUIRED),
        "missing": missing,
        "is_complete": score >= 80,
    }

@app.post("/api/hotels/{hotel_id}/send-reminder")
def send_reminder(hotel_id: str, request: Request, dry_run: bool = False):
    db = db_load()
    h = db["hotels"].get(hotel_id)
    if not hotel_id or not h:
        raise HTTPException(404, "Hotel nenalezen")
    completeness = hotel_profile_completeness(h)
    portal_url = get_base_url(request) + "/portal?token=" + h.get("hotel_token","")
    hotel_email = h.get("registration_email") or h.get("email", "")
    hotel_name = h.get("name", "Hotel")
    missing_labels = {
        "address": "Adresa hotelu", "phone": "Telefon recepce",
        "email": "Email", "checkin_time": "Check-in čas",
        "checkout_time": "Check-out čas", "breakfast_hours": "Hodiny snídaně",
        "bed_count": "Počet lůžek", "star_rating": "Hvězdičky",
        "name": "Název hotelu", "description": "Popis hotelu",
        "wifi_name": "WiFi síť", "wifi_password": "WiFi heslo",
    }
    missing_list = [missing_labels.get(f, f) for f in completeness["missing"]]
    score = completeness["score"]
    missing_html = "".join(f"<li>{m}</li>" for m in missing_list) if missing_list else "<li>Profil je kompletní!</li>"

    # Dry-run nebo testovací (E2E) hotel → NEODESÍLEJ reálný e-mail.
    # E2E test tak jen ověří, že endpoint funguje, a nespamuje inbox.
    if dry_run or (hotel_name or "").strip().upper().startswith("E2E"):
        return {"status": "ok", "dry_run": True, "email_to": hotel_email, "score": score,
                "note": "dry_run — e-mail neodeslán"}

    brevo_key = os.getenv("BREVO_API_KEY", "")
    if brevo_key and hotel_email:
        import httpx as _httpx
        import asyncio as _asyncio

        subject = f"Připomínka: doplňte profil hotelu {hotel_name}"
        html_body = f"""
        <div style="font-family:Inter,sans-serif;max-width:600px;margin:0 auto;background:#1a1a1a;color:#ffffff;padding:32px;border-radius:12px">
          <div style="font-family:Sora,sans-serif;font-weight:800;font-size:24px;color:#ffffff;margin-bottom:4px">SMARTEST GUIDE<span style="width:7px;height:7px;border-radius:50%;background:#f08a2c;display:inline-block;margin-left:3px"></span></div>
          <div style="font-size:12px;color:#2fd0d8;letter-spacing:.15em;text-transform:uppercase;margin-bottom:24px">AI Concierge for Hotels</div>
          <h2 style="color:#2fd0d8;font-size:20px;margin-bottom:12px">Profil hotelu {hotel_name} je vyplněn z {score}%</h2>
          <p style="color:#9ba0c0;line-height:1.7">Dobrý den,<br><br>váš hotel <strong style="color:#ffffff">{hotel_name}</strong> má aktivní předplatné SmartestGuide, ale profil není kompletní. Čím více informací Alex zná, tím lépe pomáhá hostům.</p>
          {"<p style='color:#9ba0c0'>Chybějící informace:</p><ul style='color:#ffffff;line-height:2'>" + missing_html + "</ul>" if missing_list else ""}
          <a href="{portal_url}" style="display:inline-block;margin-top:20px;background:#2c5fae;color:#fff;text-decoration:none;padding:12px 28px;border-radius:8px;font-weight:700;font-size:15px">Přejít do portálu →</a>
          <p style="margin-top:32px;font-size:12px;color:#6b6f8e">SMARTEST GUIDE · support@smartestguide.com</p>
        </div>"""

        payload = {
            "sender": {"name": "SMARTEST GUIDE", "email": "admin@smartestguide.com"},
            "to": [{"email": hotel_email, "name": hotel_name}],
            "bcc": _admin_notify_bcc(),
            "subject": subject,
            "htmlContent": html_body,
        }
        try:
            resp = _httpx.post(
                "https://api.brevo.com/v3/smtp/email",
                headers={"api-key": brevo_key, "Content-Type": "application/json"},
                json=payload, timeout=15
            )
            if resp.status_code not in (200, 201):
                logging.warning("Brevo reminder error: %s %s", resp.status_code, resp.text[:200])
        except Exception as e:
            logging.error("Brevo reminder exception: %s", e)

    now = datetime.utcnow().isoformat()
    db["hotels"][hotel_id]["last_reminder_sent"] = now
    db["hotels"][hotel_id]["reminder_count"] = db["hotels"][hotel_id].get("reminder_count", 0) + 1
    db_save(db)
    return {
        "status": "ok",
        "email_to": hotel_email,
        "completeness": completeness,
        "portal_url": portal_url,
    }


# ─────────────────────────────────────────────
# Leták PDF
# ─────────────────────────────────────────────
@app.get("/api/hotels/{hotel_id}/flyer")
def download_flyer(hotel_id: str, request: Request):
    from fastapi.responses import StreamingResponse
    from io import BytesIO
    import unicodedata, re
    db = db_load()
    hotel = db["hotels"].get(hotel_id)
    if not hotel:
        raise HTTPException(404, "Hotel nenalezen")
    base = get_base_url(request)
    pdf_bytes = generate_flyer_pdf(hotel, base)
    fname = _fname_ascii("SMARTEST-GUIDE-letak", hotel.get("name", "hotel")) + ".pdf"
    return StreamingResponse(
        BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={"Content-Disposition": 'attachment; filename="' + fname + '"'}
    )

def generate_flyer_pdf(hotel: dict, base_url: str) -> bytes:
    from reportlab.pdfgen import canvas as rl_canvas
    from reportlab.lib.pagesizes import A4
    from reportlab.lib import colors
    from reportlab.lib.units import mm
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.pdfbase import pdfmetrics
    from reportlab.graphics.barcode.qr import QrCodeWidget
    from reportlab.graphics.shapes import Drawing
    from reportlab.graphics import renderPDF
    from io import BytesIO

    # Arial z Windows - plná podpora češtiny
    FONT, FONTB = "Helvetica", "Helvetica-Bold"
    for rp, bp in [
        ("C:/Windows/Fonts/arial.ttf", "C:/Windows/Fonts/arialbd.ttf"),
        ("C:/WINDOWS/Fonts/arial.ttf", "C:/WINDOWS/Fonts/arialbd.ttf"),
    ]:
        try:
            if os.path.exists(rp) and os.path.exists(bp):
                pdfmetrics.registerFont(TTFont("FL", rp))
                pdfmetrics.registerFont(TTFont("FLB", bp))
                FONT, FONTB = "FL", "FLB"
                break
        except Exception:
            pass
    if FONT == "Helvetica":
        # Fallback: Liberation Sans ze složky fonts/
        lib_r = os.path.join(BASE_DIR, "fonts", "LiberationSans-Regular.ttf")
        lib_b = os.path.join(BASE_DIR, "fonts", "LiberationSans-Bold.ttf")
        if os.path.exists(lib_r):
            try:
                pdfmetrics.registerFont(TTFont("FL", lib_r))
                pdfmetrics.registerFont(TTFont("FLB", lib_b))
                FONT, FONTB = "FL", "FLB"
            except Exception:
                pass

    en_only = hotel_is_english_only(hotel)
    W, H = A4

    PURPLE = colors.HexColor("#6c63ff")
    TEAL   = colors.HexColor("#2fd0d8")
    DARK   = colors.HexColor("#0a0c14")
    DARK2  = colors.HexColor("#1a1040")
    WHITE  = colors.white
    LIGHT  = colors.HexColor("#e8eaf6")
    MUTED  = colors.HexColor("#7a7fa8")
    BORDER = colors.HexColor("#2a2f4a")

    hotel_name = hotel.get("name", "Hotel")
    hotel_loc  = (hotel.get("address","") or "").split(",")[0]
    qr_url = base_url + "/guest/" + hotel["id"]

    def T2(cz, en):
        if en_only:
            return (en, None)
        return (cz, en)

    benefits_data = [
        T2("Zeptejte se na cokoliv o hotelu", "Ask anything about the hotel"),
        T2("Check-in, check-out, snídaně",    "Check-in, check-out, breakfast"),
        T2("Doporučení míst v okolí",          "Recommendations nearby"),
        T2("Aktuální počasí",                  "Current weather"),
        T2("Kontakt na recepci",               "Contact reception"),
        T2("100+ jazyků komunikace",             "100+ languages available"),
    ]

    buf = BytesIO()
    cv = rl_canvas.Canvas(buf, pagesize=A4)

    cv.setFillColor(DARK)
    cv.rect(0, 0, W, H, fill=1, stroke=0)
    cv.setFillColor(DARK2)
    cv.rect(0, H-185*mm, W, 185*mm, fill=1, stroke=0)

    for r, a in [(50,.07),(70,.045),(90,.025)]:
        cv.setFillColorRGB(0.42,0.39,1.0,alpha=a)
        cv.circle(W/2, H-65*mm, r*mm, fill=1, stroke=0)

    cv.setFont(FONTB, 24)
    cv.setFillColor(WHITE)
    cv.drawCentredString(W/2, H-20*mm, hotel_name)
    if hotel_loc:
        cv.setFont(FONT, 10)
        cv.setFillColor(TEAL)
        cv.drawCentredString(W/2, H-28*mm, hotel_loc)

    cx, cy = W/2, H-63*mm
    cv.setFillColor(colors.HexColor("#1e1860"))
    cv.circle(cx, cy, 26*mm, fill=1, stroke=0)
    cv.setFillColor(PURPLE)
    cv.circle(cx, cy, 21*mm, fill=1, stroke=0)
    cv.setFillColor(colors.HexColor("#0099aa"))
    cv.circle(cx, cy, 16*mm, fill=1, stroke=0)
    cv.setFont(FONTB, 19)
    cv.setFillColor(WHITE)
    cv.drawCentredString(cx, cy-5*mm, "AI")
    cv.setStrokeColor(PURPLE)
    cv.setLineWidth(1.5)
    cv.circle(cx, cy, 29*mm, fill=0, stroke=1)
    cv.setFillColor(TEAL)
    cv.circle(cx+29*mm, cy, 2.3*mm, fill=1, stroke=0)

    headline, headline_en = T2("Váš osobní concierge", "Your personal concierge")
    sub, sub_en = T2("Dostupný 24/7 ve vašem jazyce", "Available 24/7 in your language")

    cv.setFont(FONTB, 22)
    cv.setFillColor(WHITE)
    cv.drawCentredString(W/2, H-103*mm, headline)
    y_off = 110
    if headline_en:
        cv.setFont(FONT, 11)
        cv.setFillColor(MUTED)
        cv.drawCentredString(W/2, H-110*mm, headline_en)
        y_off = 117
    cv.setFont(FONTB, 14)
    cv.setFillColor(TEAL)
    cv.drawCentredString(W/2, H-y_off*mm, sub)
    if sub_en:
        cv.setFont(FONT, 9)
        cv.setFillColor(MUTED)
        cv.drawCentredString(W/2, H-(y_off+7)*mm, sub_en)
        y_off += 7

    sep_y = H-(y_off+7)*mm
    cv.setStrokeColor(BORDER)
    cv.setLineWidth(0.5)
    cv.line(18*mm, sep_y, W-18*mm, sep_y)

    LEFT_X  = 14*mm
    RIGHT_W = 72*mm
    RIGHT_X = W - RIGHT_W - 12*mm
    CONTENT_Y = sep_y - 6*mm

    scan_t, scan_en = T2("Naskenujte QR kód:", "Scan QR code:")
    cv.setFont(FONTB, 11)
    cv.setFillColor(LIGHT)
    cv.drawString(LEFT_X, CONTENT_Y, scan_t)
    if scan_en:
        cv.setFont(FONT, 9)
        cv.setFillColor(MUTED)
        cv.drawString(LEFT_X, CONTENT_Y-6*mm, scan_en)

    by = CONTENT_Y - (14 if not en_only else 8)*mm
    for (main_t, transl) in benefits_data:
        cv.setFillColor(TEAL)
        cv.circle(LEFT_X+2*mm, by+1.5*mm, 1.6*mm, fill=1, stroke=0)
        cv.setFont(FONTB, 10)
        cv.setFillColor(LIGHT)
        cv.drawString(LEFT_X+6*mm, by+0.5*mm, main_t)
        if transl:
            cv.setFont(FONT, 8.5)
            cv.setFillColor(MUTED)
            cv.drawString(LEFT_X+6*mm, by-5*mm, transl)
        by -= (13 if not en_only else 10)*mm

    qr_size = 58*mm
    qr_x = RIGHT_X + (RIGHT_W - qr_size)/2
    qr_y = CONTENT_Y - qr_size - 4*mm

    cv.setFillColor(WHITE)
    cv.roundRect(qr_x-4*mm, qr_y-4*mm, qr_size+8*mm, qr_size+8*mm, 4*mm, fill=1, stroke=0)

    qr_w = QrCodeWidget(qr_url)
    bounds = qr_w.getBounds()
    scale = qr_size / max(bounds[2]-bounds[0], bounds[3]-bounds[1])
    d = Drawing(qr_size, qr_size, transform=[scale,0,0,scale,-bounds[0]*scale,-bounds[1]*scale])
    d.add(qr_w)
    renderPDF.draw(d, cv, qr_x, qr_y)

    free_t, free_en = T2("Pro hosty ZDARMA", "Free for guests")
    banner_y = qr_y - 20*mm
    cv.setFillColor(colors.HexColor("#1a1040"))
    cv.roundRect(RIGHT_X, banner_y-6*mm, RIGHT_W, 18*mm, 3*mm, fill=1, stroke=0)
    cv.setStrokeColor(PURPLE)
    cv.setLineWidth(1.2)
    cv.roundRect(RIGHT_X, banner_y-6*mm, RIGHT_W, 18*mm, 3*mm, fill=0, stroke=1)
    cv.setFont(FONTB, 14)
    cv.setFillColor(WHITE)
    cv.drawCentredString(RIGHT_X + RIGHT_W/2, banner_y+2*mm, free_t)
    if free_en:
        cv.setFont(FONT, 9)
        cv.setFillColor(colors.HexColor("#9ba0c0"))
        cv.drawCentredString(RIGHT_X + RIGHT_W/2, banner_y-4.5*mm, free_en)

    cv.setFillColor(PURPLE)
    cv.rect(0, 14*mm, W, 0.8*mm, fill=1, stroke=0)
    cv.setFillColor(TEAL)
    cv.rect(0, 13.2*mm, W, 0.4*mm, fill=1, stroke=0)
    cv.setFont(FONT, 7.5)
    cv.setFillColor(MUTED)
    cv.drawCentredString(W/2, 8*mm, "Powered by SmartestGuide  |  smartestguide.com")
    for i, xo in enumerate([-28,-18,-9,0,9,18,28]):
        cv.setFillColor(PURPLE if i%3==0 else BORDER)
        cv.circle(W/2+xo*mm, 3.5*mm, 0.9*mm, fill=1, stroke=0)

    cv.save()
    return buf.getvalue()


# ─────────────────────────────────────────────


# Frontend – servíruje HTML přímo z Pythonu
# ─────────────────────────────────────────────
# TEST lišta — objeví se jen když je nastaveno SG_ENV=staging/test/dev.
# Na produkci (SG_ENV nenastaveno) se NEZOBRAZÍ. Chrání před záměnou staging × produkce.
SG_ENV = os.getenv("SG_ENV", "").strip().lower()

def _staging_banner(html: str) -> str:
    if SG_ENV not in ("staging", "test", "dev"):
        return html
    banner = (
        '<div style="position:fixed;top:0;left:0;right:0;height:30px;line-height:30px;'
        'background:#1e66f5;color:#fff;text-align:center;font:600 13px system-ui,-apple-system,sans-serif;'
        'z-index:2147483647;letter-spacing:.4px;box-shadow:0 1px 4px rgba(0,0,0,.25)">'
        '\U0001f9ea TESTOVACÍ PROSTŘEDÍ (STAGING) — změny se neprojeví v ostré verzi</div>'
        '<script>try{document.body.style.paddingTop='
        "((parseInt(getComputedStyle(document.body).paddingTop)||0)+30)+'px';}catch(e){}</script>"
    )
    # Vkládej k POSLEDNÍMU </body> (pravý závěr dokumentu). První výskyt může být
    # uvnitř JS template stringu (např. v index.html) — tam by banner rozbil skript.
    idx = html.rfind("</body>")
    if idx != -1:
        return html[:idx] + banner + html[idx:]
    return html + banner

# URL struktura:
#   /              → landing (marketing)
#   /admin         → náš admin (login-gated)
#   /portal?token= → hotelový portál  (/hotel = alias)
#   /h/{slug}      → guest chat        (/guest/{id} = alias)
# ─────────────────────────────────────────────
# SEO (1. 9. 2026) — proč to tu je:
#   • web neměl robots.txt ani sitemap.xml (404) → Google neměl mapu webu
#   • chyběl canonical a app.smartestguide.com i www.… vracely tutéž stránku
#     → duplicitní obsah, síla se dělila mezi dvě adresy
#   • všech 6 jazyků žilo na JEDNÉ adrese a přepínalo se JavaScriptem, stránka
#     měla natvrdo lang="en" → na české dotazy nebylo co zobrazit
#   • v <head> byly 3× duplicitní meta description a og: tagy
#   • og:image mířil na neexistující soubor → sdílený odkaz neměl náhledový obrázek
# ─────────────────────────────────────────────
_SEO_BASE = (os.getenv("PUBLIC_BASE_URL", "https://www.smartestguide.com") or "").rstrip("/")
_SEO_LANGS = ("en", "cs", "de", "es", "zh", "ja")
_SEO_IS_STAGING = os.getenv("SG_ENV", "").lower() == "staging"

# Titulek a popisek = to, co uživatel reálně vidí ve výsledcích vyhledávání.
_SEO_META = {
    "en": ("SMARTEST GUIDE — AI concierge for hotels, answers guests 24/7",
           "A personal concierge for every one of your guests — without a single extra person. "
           "Alex answers in 100+ languages, 24/7, from a QR code at reception. No app. 14-day free trial."),
    "cs": ("SMARTEST GUIDE — AI concierge pro hotely, odpoví hostům 24/7",
           "Osobní concierge pro každého vašeho hosta — bez jediného nového člověka navíc. "
           "Alex odpoví ve 100+ jazycích, 24/7, přímo z QR kódu u recepce. Bez aplikace. 14 dní zdarma."),
    "de": ("SMARTEST GUIDE — KI-Concierge für Hotels, antwortet Gästen rund um die Uhr",
           "Ein persönlicher Concierge für jeden Ihrer Gäste — ohne eine einzige zusätzliche Kraft. "
           "Alex antwortet in über 100 Sprachen, 24/7, per QR-Code an der Rezeption. Ohne App. 14 Tage gratis."),
    "es": ("SMARTEST GUIDE — conserje con IA para hoteles, responde 24/7",
           "Un conserje personal para cada uno de sus huéspedes — sin una sola persona más. "
           "Alex responde en más de 100 idiomas, 24/7, desde el código QR de recepción. Sin app. 14 días gratis."),
    "zh": ("SMARTEST GUIDE — 酒店 AI 礼宾，全天候回答宾客提问",
           "为您的每一位宾客配备专属礼宾，无需增加任何人手。Alex 支持 100 多种语言，全天候 24/7，"
           "扫描前台二维码即可使用。无需应用，14 天免费试用。"),
    "ja": ("SMARTEST GUIDE — ホテル向けAIコンシェルジュ、24時間365日対応",
           "すべてのゲストに専属コンシェルジュを。増員はゼロのまま。Alex が100以上の言語で"
           "24時間365日お答えします。フロントのQRコードから、アプリ不要。14日間無料。"),
}


def _seo_head(lang: str) -> str:
    """Canonical + hreflang + og/twitter + JSON-LD pro konkrétní jazykovou verzi."""
    lang = lang if lang in _SEO_LANGS else "en"
    title, desc = _SEO_META.get(lang, _SEO_META["en"])
    path = "/" if lang == "en" else f"/{lang}"
    url = _SEO_BASE + path
    img = _SEO_BASE + "/static/img/og-image.png"
    alts = "\n".join(
        f'<link rel="alternate" hreflang="{l}" href="{_SEO_BASE}{"/" if l == "en" else "/" + l}"/>'
        for l in _SEO_LANGS)
    ld = json.dumps({
        "@context": "https://schema.org",
        "@type": "SoftwareApplication",
        "name": "SMARTEST GUIDE",
        "applicationCategory": "BusinessApplication",
        "operatingSystem": "Web",
        "url": _SEO_BASE + "/",
        "description": _SEO_META["en"][1],
        "inLanguage": list(_SEO_LANGS),
        "publisher": {
            "@type": "Organization",
            "name": "Native Hotel Guide s.r.o.",
            "url": _SEO_BASE + "/",
            "logo": _SEO_BASE + "/api/app-icon/512.png",
            "address": {
                "@type": "PostalAddress",
                "streetAddress": "Korunní 2569/108",
                "postalCode": "101 00",
                "addressLocality": "Praha",
                "addressCountry": "CZ",
            },
        },
    }, ensure_ascii=False)
    # Staging se NESMÍ indexovat — jinak by soutěžil s produkcí o tatáž slova.
    noindex = '<meta name="robots" content="noindex, nofollow"/>\n' if _SEO_IS_STAGING else ""
    return (
        f'{noindex}<link rel="canonical" href="{url}"/>\n'
        f'{alts}\n<link rel="alternate" hreflang="x-default" href="{_SEO_BASE}/"/>\n'
        f'<meta property="og:type" content="website"/>\n'
        f'<meta property="og:site_name" content="SMARTEST GUIDE"/>\n'
        f'<meta property="og:locale" content="{lang}"/>\n'
        f'<meta property="og:url" content="{url}"/>\n'
        f'<meta property="og:title" content="{title}"/>\n'
        f'<meta property="og:description" content="{desc}"/>\n'
        f'<meta property="og:image" content="{img}"/>\n'
        f'<meta property="og:image:width" content="1200"/>\n'
        f'<meta property="og:image:height" content="630"/>\n'
        f'<meta name="twitter:card" content="summary_large_image"/>\n'
        f'<meta name="twitter:title" content="{title}"/>\n'
        f'<meta name="twitter:description" content="{desc}"/>\n'
        f'<meta name="twitter:image" content="{img}"/>\n'
        f'<script type="application/ld+json">{ld}</script>\n'
        f'<script>window.__SG_LANG="{lang}";</script>'
    )


def _render_landing(lang: str = "en") -> str:
    lang = lang if lang in _SEO_LANGS else "en"
    html_path = os.path.join(os.path.dirname(__file__), "landing.html")
    with open(html_path, "r", encoding="utf-8") as f:
        html = f.read()
    title, desc = _SEO_META.get(lang, _SEO_META["en"])
    html = html.replace("<!--SG-SEO-->", _seo_head(lang), 1)
    if lang != "en":
        html = html.replace('<html lang="en">', f'<html lang="{lang}">', 1)
        # lambda, ne řetězec — v náhradě by se zpětná lomítka braly jako odkazy na skupiny
        html = re.sub(r"<title>.*?</title>", lambda m: f"<title>{title}</title>", html, count=1, flags=re.S)
        html = re.sub(r'<meta name="description" content="[^"]*"/>',
                      lambda m: f'<meta name="description" content="{desc}"/>', html, count=1)
    return _staging_banner(html)


@app.get("/", response_class=HTMLResponse)
@app.get("/landing", response_class=HTMLResponse)
def serve_landing(request: Request):
    _log_ref_hit(request, request.query_params.get("ref", ""))
    _log_site_hit(request, request.url.path or "/")
    return _render_landing("en")


@app.get("/en", response_class=HTMLResponse)
@app.get("/cs", response_class=HTMLResponse)
@app.get("/de", response_class=HTMLResponse)
@app.get("/es", response_class=HTMLResponse)
@app.get("/zh", response_class=HTMLResponse)
@app.get("/ja", response_class=HTMLResponse)
def serve_landing_lang(request: Request):
    _log_ref_hit(request, request.query_params.get("ref", ""))
    _log_site_hit(request, request.url.path or "/")
    return _render_landing(request.url.path.strip("/").lower())


# ─────────────────────────────────────────────
# Návštěvnost marketingového webu (25. 9. 2026 — dotaz Martina „kolik a kdy jsme měli
# na webu návštěv?"). Do té doby se neměřilo NIC: guest appka má vlastní analytiku,
# ref_hits počítá jen odkazy s ?ref=, a Search Console vidí pouze příchody z vyhledávání.
#
# Schválně BEZ cookies, bez Google Analytics a bez jakékoli třetí strany — jinak by
# přibyl sub-processor do zásad ochrany údajů a musela by se řešit cookie lišta.
# Ukládá se jen počet zobrazení po dnech, stránka a doména odkazujícího webu.
# Žádná IP, žádný identifikátor návštěvníka → nejde o osobní údaj.
# ─────────────────────────────────────────────
def _log_site_hit(request, path: str):
    """Připíše zobrazení stránky marketingového webu. Roboty a infrastrukturu ignoruje.

    Filtr je ZÁMĚRNĚ obrácený oproti _log_ref_hit: nestačí vyjmenovat roboty, protože
    healthchecky a monitoring se hlásí jako „Go-http-client", „okhttp" nebo „Java/…"
    a žádné z těch slov v seznamu robotů není. Ukázalo se to hned při testu na stagingu
    (25. 9. 2026) — vyšlo o jedno zobrazení víc, než kolik jich bylo posláno.
    Proto vyžadujeme, aby se návštěvník tvářil jako prohlížeč (každý posílá „Mozilla/"),
    a teprve pak odečteme známé roboty, kteří se za prohlížeč vydávají."""
    try:
        ua = (request.headers.get("user-agent") or "")
        if "mozilla" not in ua.lower():
            return          # curl, Go-http-client, okhttp, Java, healthcheck…
        if _REF_BOT_RE.search(ua):
            return          # Googlebot, SeznamBot, náhledy odkazů…
        ref = (request.headers.get("referer") or "").strip()
        zdroj = "přímo"
        if ref:
            try:
                host = (urlparse(ref).netloc or "").lower()
                if host.startswith("www."):
                    host = host[4:]
                if not host:
                    zdroj = "přímo"
                elif host.endswith("smartestguide.com"):
                    zdroj = "interní"      # proklik v rámci webu, ne nový příchod
                else:
                    zdroj = host[:60]
            except Exception:
                zdroj = "přímo"
        db = db_load()
        today = datetime.utcnow().strftime("%Y-%m-%d")
        den = db.setdefault("site_hits", {}).setdefault(
            today, {"total": 0, "pages": {}, "refs": {}})
        den["total"] = int(den.get("total", 0)) + 1
        den["pages"][path] = int(den["pages"].get(path, 0)) + 1
        den["refs"][zdroj] = int(den["refs"].get(zdroj, 0)) + 1
        hits = db["site_hits"]
        if len(hits) > 180:                # držíme zhruba půl roku
            for k in sorted(hits)[:-180]:
                hits.pop(k, None)
        db_save(db)
    except Exception as e:
        logging.warning("Zápis návštěvy webu selhal (%s): %s", path, e)


@app.get("/api/site-stats")
def site_stats(dnu: int = 30):
    """Návštěvnost webu pro admina. Chráněno _admin_gate cookie (prefix /api/)."""
    db = db_load()
    hits = db.get("site_hits", {}) or {}
    dnu = max(1, min(int(dnu or 30), 180))
    od = (datetime.utcnow() - timedelta(days=dnu - 1)).strftime("%Y-%m-%d")
    dny, pages, refs, celkem = [], {}, {}, 0
    for d in sorted(k for k in hits if k >= od):
        rec = hits.get(d) or {}
        n = int(rec.get("total", 0))
        celkem += n
        dny.append({"den": d, "pocet": n})
        for k, v in (rec.get("pages") or {}).items():
            pages[k] = pages.get(k, 0) + int(v)
        for k, v in (rec.get("refs") or {}).items():
            refs[k] = refs.get(k, 0) + int(v)
    return {"dnu": dnu, "celkem": celkem, "dny": dny,
            "stranky": sorted(pages.items(), key=lambda x: -x[1]),
            "zdroje": sorted(refs.items(), key=lambda x: -x[1]),
            "meri_se_od": min(hits) if hits else None}


@app.get("/admin/navstevnost", response_class=HTMLResponse)
def site_stats_page(request: Request, dnu: int = 30):
    """Jednoduchý přehled návštěvnosti. Vlastní kontrola cookie — _admin_gate hlídá
    jen /api/, takže by tuhle stránku nechal projít."""
    if _ADMIN_TOKEN and request.cookies.get("sg_admin", "") != _ADMIN_TOKEN:
        raise HTTPException(401, "Neautorizováno — přihlaste se do administrace na /admin.")
    d = site_stats(dnu)
    maxi = max([x["pocet"] for x in d["dny"]] or [1]) or 1
    radky = "".join(
        f'<tr><td>{x["den"]}</td><td class="n">{x["pocet"]}</td>'
        f'<td class="b"><i style="width:{max(2, round(x["pocet"] * 100 / maxi))}%"></i></td></tr>'
        for x in reversed(d["dny"])) or '<tr><td colspan="3">Zatím žádná data.</td></tr>'
    strn = "".join(f'<tr><td>{k}</td><td class="n">{v}</td></tr>' for k, v in d["stranky"][:15])
    zdrj = "".join(f'<tr><td>{k}</td><td class="n">{v}</td></tr>' for k, v in d["zdroje"][:15])
    return f"""<!DOCTYPE html><html lang="cs"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Návštěvnost webu — SMARTEST GUIDE</title>
<link rel="stylesheet" href="/static/fonts/fonts.css">
<style>
body{{font-family:'Manrope',system-ui,sans-serif;max-width:900px;margin:0 auto;padding:28px 18px;
color:#0c1b33;background:#fff}}
h1{{font-family:'Sora',sans-serif;font-size:24px;margin:0 0 4px}}
.sub{{color:#51617e;margin:0 0 22px}}
.karty{{display:flex;gap:14px;flex-wrap:wrap;margin-bottom:26px}}
.karta{{border:1px solid #e3e9f4;border-radius:12px;padding:14px 18px;min-width:150px}}
.karta b{{display:block;font-family:'Sora',sans-serif;font-size:26px}}
.karta span{{color:#51617e;font-size:13px}}
h2{{font-family:'Sora',sans-serif;font-size:16px;margin:26px 0 8px}}
table{{border-collapse:collapse;width:100%}}
td,th{{border-bottom:1px solid #eef2f9;padding:7px 8px;text-align:left;font-size:14px}}
.n{{text-align:right;font-variant-numeric:tabular-nums;width:70px}}
.b{{width:55%}} .b i{{display:block;height:9px;background:#2fd0d8;border-radius:5px}}
nav a{{color:#2c5fae;margin-right:12px;font-size:14px}}
</style></head><body>
<h1>Návštěvnost webu</h1>
<p class="sub">Marketingový web (landing a jazykové verze). Guest appka a odkazy s <code>?ref=</code>
se počítají zvlášť v adminu.</p>
<nav><a href="?dnu=7">7 dní</a><a href="?dnu=30">30 dní</a><a href="?dnu=90">90 dní</a>
<a href="/admin">zpět do administrace</a></nav>
<div class="karty">
  <div class="karta"><b>{d['celkem']}</b><span>zobrazení za {d['dnu']} dní</span></div>
  <div class="karta"><b>{round(d['celkem'] / max(1, len(d['dny'])), 1)}</b><span>průměr na den</span></div>
  <div class="karta"><b>{d['meri_se_od'] or '—'}</b><span>měří se od</span></div>
</div>
<h2>Po dnech</h2><table>{radky}</table>
<h2>Stránky</h2><table>{strn or '<tr><td>—</td></tr>'}</table>
<h2>Odkud přišli</h2><table>{zdrj or '<tr><td>—</td></tr>'}</table>
</body></html>"""


@app.get("/robots.txt", response_class=PlainTextResponse)
def serve_robots():
    if _SEO_IS_STAGING:
        return "User-agent: *\nDisallow: /\n"
    # Admin, portály a chaty hostů do vyhledávače nepatří — jsou za tokenem
    # a pro veřejnost nemají žádnou hodnotu.
    return (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /admin\n"
        "Disallow: /api/\n"
        "Disallow: /portal\n"
        "Disallow: /hotel\n"
        "Disallow: /group\n"
        "Disallow: /h/\n"
        "Disallow: /guest/\n"
        f"\nSitemap: {_SEO_BASE}/sitemap.xml\n"
    )


@app.get("/sitemap.xml")
def serve_sitemap():
    from fastapi.responses import Response as _Resp
    today = datetime.utcnow().strftime("%Y-%m-%d")
    urls = []
    for l in _SEO_LANGS:
        loc = _SEO_BASE + ("/" if l == "en" else "/" + l)
        alts = "".join(
            f'<xhtml:link rel="alternate" hreflang="{a}" href="{_SEO_BASE}{"/" if a == "en" else "/" + a}"/>'
            for a in _SEO_LANGS)
        urls.append(f"<url><loc>{loc}</loc><lastmod>{today}</lastmod>"
                    f"<changefreq>weekly</changefreq><priority>{'1.0' if l == 'en' else '0.9'}</priority>"
                    f"{alts}</url>")
    urls.append(f"<url><loc>{_SEO_BASE}/apaleo</loc><lastmod>{today}</lastmod>"
                f"<changefreq>monthly</changefreq><priority>0.7</priority></url>")
    xml = ('<?xml version="1.0" encoding="UTF-8"?>'
           '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
           'xmlns:xhtml="http://www.w3.org/1999/xhtml">' + "".join(urls) + "</urlset>")
    return _Resp(content=xml, media_type="application/xml")

@app.get("/apaleo", response_class=HTMLResponse)
def serve_apaleo_landing(request: Request):
    _log_site_hit(request, "/apaleo")
    html_path = os.path.join(os.path.dirname(__file__), "apaleo.html")
    with open(html_path, "r", encoding="utf-8") as f:
        return _staging_banner(f.read())

@app.get("/apaleo/guide.pdf")
def serve_apaleo_guide_pdf():
    """Onboarding guide (PDF) — odkazovaný z /apaleo a z Apaleo Store profilu.
    content_disposition_type='inline' → otevře se přímo v prohlížeči, nestahuje se."""
    from fastapi.responses import FileResponse
    p = os.path.join(os.path.dirname(__file__), "SMARTESTGUIDE_Apaleo_Onboarding_Guide.pdf")
    if not os.path.exists(p):
        raise HTTPException(404, "Guide not found")
    return FileResponse(p, media_type="application/pdf",
                        filename="SMARTEST_GUIDE_Apaleo_Onboarding_Guide.pdf",
                        content_disposition_type="inline")

@app.get("/admin", response_class=HTMLResponse)
def serve_frontend():
    html_path = os.path.join(os.path.dirname(__file__), "index.html")
    with open(html_path, "r", encoding="utf-8") as f:
        return _staging_banner(f.read())

@app.get("/group", response_class=HTMLResponse)
def serve_group_portal():
    """Skupinový portál — JEDEN odkaz pro vlastníka více hotelů (funguje s tokenem
    kteréhokoli hotelu skupiny). Přehled + proklik do portálů jednotlivých hotelů."""
    html_path = os.path.join(os.path.dirname(__file__), "group.html")
    with open(html_path, "r", encoding="utf-8") as f:
        return _staging_banner(f.read())

@app.get("/portal", response_class=HTMLResponse)
@app.get("/hotel", response_class=HTMLResponse)
def serve_hotel_portal():
    html_path = os.path.join(os.path.dirname(__file__), "hotel.html")
    with open(html_path, "r", encoding="utf-8") as f:
        return _staging_banner(f.read())

@app.get("/prehled", response_class=HTMLResponse)
@app.get("/overview", response_class=HTMLResponse)
def serve_overview():
    """Přehled & statistiky hotelu — samostatná stránka jen pro čtení (odkaz z portálu, stejný token)."""
    html_path = os.path.join(os.path.dirname(__file__), "prehled.html")
    with open(html_path, "r", encoding="utf-8") as f:
        return _staging_banner(f.read())

@app.get("/h/{slug}", response_class=HTMLResponse)
def serve_guest_slug(slug: str):
    html_path = os.path.join(os.path.dirname(__file__), "guest.html")
    with open(html_path, "r", encoding="utf-8") as f:
        return _staging_banner(f.read())

@app.get("/guest/{hotel_id}", response_class=HTMLResponse)
def serve_guest(hotel_id: str):
    html_path = os.path.join(os.path.dirname(__file__), "guest.html")
    with open(html_path, "r", encoding="utf-8") as f:
        return _staging_banner(f.read())

@app.get("/favicon.ico")
def favicon():
    """Brandovaná SG ikona v záložce prohlížeče — platí pro všechny stránky."""
    from fastapi.responses import RedirectResponse
    return RedirectResponse("/api/app-icon/64")

@app.get("/sw.js")
def serve_sw():
    """Minimální service worker s fetch handlerem — splňuje kritérium instalace PWA."""
    from fastapi.responses import Response
    sw = (
        "self.addEventListener('install', e => self.skipWaiting());\n"
        "self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));\n"
        "self.addEventListener('fetch', e => {});\n"
    )
    return Response(content=sw, media_type="application/javascript")

@app.get("/api/app-icon/{size}")
def app_icon(size: str):
    """Brandová ikona (logo) — favicon + PWA. Načítá logo.png (průhledné pozadí).
    Přijímá i '256.png' — Apaleo Console vyžaduje URL s obrázkovou koncovkou."""
    from PIL import Image
    from io import BytesIO
    from fastapi.responses import Response
    try:
        _n = int(str(size).lower().removesuffix(".png"))
    except Exception:
        _n = 256
    size = max(16, min(_n, 512))
    try:
        p = os.path.join(os.path.dirname(__file__), "logo.png")
        img = Image.open(p).convert("RGBA").resize((size, size), Image.LANCZOS)
    except Exception:
        img = Image.new("RGBA", (size, size), (44, 95, 174, 255))  # fallback (brand modrá #2c5fae)
    buf = BytesIO()
    img.save(buf, "PNG")
    return Response(content=buf.getvalue(), media_type="image/png",
                    headers={"Cache-Control": "public, max-age=300"})

# ── Serverové STT (Whisper) — mikrofon s automatickou detekcí jazyka ──
# Řeší „jazykový mix": prohlížečové rozpoznávání poslouchá jen ve zvoleném jazyce
# (německá řeč při vybrané češtině = paskvil). Whisper detekuje jazyk ze zvuku sám.
# ─────────────────────────────────────────────
# JAZYK — tvrdý zámek (oprava 7. 8. 2026, feedback testera)
# Alex odpovídala polsky na české dotazy, portugalsky na české a vítala anglicky.
# Příčina: model si jazyk hádal z každé zprávy a klient si špatný odhad ukládal.
# Nově: platí jazyk, který má host vybraný. Přepneme JEN při jednoznačném důkazu
# (cizí písmo, diakritika unikátní pro jazyk, nebo 2+ typická slova jazyka).
# ─────────────────────────────────────────────
_LANG_UNIQ_CHARS = [
    # POZOR: výhradně malá písmena — porovnává se se zmenšeným textem.
    ("cs", "řěů"),
    ("pl", "ąćęłńśźż"),
    ("sk", "ôľĺŕ"),
    ("hu", "őű"),
    ("tr", "ğış"),
    ("ro", "ășț"),
    ("es", "ñ¿¡"),
    ("pt", "ãõ"),
    ("de", "ßäöü"),        # až za hu/tr — ä/ö/ü sdílí víc jazyků
    ("fr", "àâçèêëîïôùûœ"),
    ("it", "àèìòù"),
]

_LANG_WORDS = {
    "en": ("the", "what", "where", "when", "is", "are", "can", "do", "does", "you", "your",
           "please", "thank", "thanks", "have", "how", "there", "and", "with", "for", "my", "we"),
    "de": ("ich", "ist", "das", "und", "nicht", "wo", "wann", "wie", "kann", "bitte", "danke",
           "der", "die", "ein", "eine", "haben", "sie", "mit", "auf", "gibt", "zimmer"),
    "fr": ("je", "est", "les", "des", "une", "pas", "pour", "avec", "vous", "merci", "bonjour",
           "quelle", "où", "que", "dans", "le", "la"),
    "es": ("que", "los", "las", "una", "para", "por", "con", "hay", "gracias", "hola", "dónde",
           "cuál", "el", "es", "en", "un"),
    "it": ("che", "sono", "una", "per", "con", "del", "della", "non", "grazie", "ciao", "dove",
           "quando", "il", "la", "un"),
    "pt": ("você", "obrigado", "obrigada", "onde", "quando", "para", "com", "uma", "não",
           "isso", "está", "por", "que", "olá"),
    "nl": ("het", "een", "ik", "niet", "waar", "wanneer", "hoe", "kan", "dank", "alstublieft",
           "wij", "zijn", "van", "met"),
    "pl": ("jest", "gdzie", "kiedy", "jak", "czy", "dziękuję", "proszę", "nie", "tak",
           "mam", "moge", "pokoj", "sniadanie"),
    "cs": ("je", "kde", "kdy", "jak", "prosim", "dekuji", "diky", "mam", "mate", "muzu",
           "muzete", "kolik", "pokoj", "pokoje", "snidane", "ano", "jsem", "jste", "vam", "ti"),
    "sk": ("kde", "kedy", "ako", "prosim", "dakujem", "mozem", "mozete", "izba", "ranajky",
           "som", "ste", "vam"),
}
_LANG_WORD_RE = {k: re.compile(r"\b(" + "|".join(v) + r")\b", re.I) for k, v in _LANG_WORDS.items()}


def _script_lang(text: str):
    """Jazyk podle písma — nejspolehlivější signál (cyrilice, řečtina, CJK, arabština…)."""
    has_cyr = has_gr = has_cjk = has_kana = has_hangul = has_ar = has_he = False
    for ch in text:
        o = ord(ch)
        if 0x0400 <= o <= 0x04FF: has_cyr = True
        elif 0x0370 <= o <= 0x03FF: has_gr = True
        elif 0x3040 <= o <= 0x30FF: has_kana = True
        elif 0xAC00 <= o <= 0xD7AF: has_hangul = True
        elif 0x4E00 <= o <= 0x9FFF: has_cjk = True
        elif 0x0600 <= o <= 0x06FF: has_ar = True
        elif 0x0590 <= o <= 0x05FF: has_he = True
    if has_kana: return "ja"
    if has_hangul: return "ko"
    if has_cjk: return "zh"
    if has_ar: return "ar"
    if has_he: return "he"
    if has_gr: return "el"
    if has_cyr:
        low = text.lower()
        if any(c in low for c in "іїєґ"): return "uk"
        return "ru"
    return None


def _detect_lang_strong(text: str):
    """Vrátí kód jazyka jen tehdy, když je důkaz jednoznačný. Jinak None."""
    t = (text or "").strip()
    if len(t) < 3:
        return None
    sc = _script_lang(t)
    if sc:
        return sc
    low = t.lower()
    for code, chars in _LANG_UNIQ_CHARS:
        if any(c in low for c in chars):
            return code
    # Bez diakritiky: rozhodni podle typických slov, ale až od 2 shod a s jasným náskokem
    scores = {}
    for code, rx in _LANG_WORD_RE.items():
        n = len(set(m.group(0).lower() for m in rx.finditer(low)))
        if n:
            scores[code] = n
    if not scores:
        return None
    best = max(scores, key=lambda k: scores[k])
    second = max([v for k, v in scores.items() if k != best], default=0)
    if scores[best] >= 2 and scores[best] > second:
        return best
    return None


def _lock_language(selected: str, message: str):
    """Jazyk odpovědi = volba hosta; přepíšeme jen při jednoznačném důkazu z textu."""
    # 25. 11. 2026: rozpoznání přepsáno do lang_detect.py (noční zkouška: italština a portugalština
    # → francouzsky, thajština → hindsky). Starší funkce výše zůstávají jen kvůli zpětné kompatibilitě.
    return lang_detect.lock_language(selected, message)


# ─────────────────────────────────────────────
# PŘEPIS ŘEČI — slovníková nápověda (7. 8. 2026)
# Tester: „Kolik je v tomhle hotelu pokojů?" → „Koleky v tomhle je to nepokojí."
# Model dostane krátký seznam typických hotelových výrazů v jazyce hosta; tím se
# přepis vychýlí správným směrem místo fonetického hádání.
# ─────────────────────────────────────────────
_STT_VOCAB = {
    "cs": ("Dotaz hosta v hotelu. Kolik je v hotelu pokojů? Kdy je snídaně? Check-in, check-out, "
           "recepce, heslo na wi-fi, parkování, garáž, bazén, wellness, sauna, restaurace, "
           "jídelní lístek, úschovna zavazadel, letiště, taxi, klimatizace, ručníky, úklid, "
           "pozdní odjezd, výtah, snídaně formou bufetu."),
    "sk": ("Otázka hosťa v hoteli. Koľko je v hoteli izieb? Kedy sú raňajky? Check-in, check-out, "
           "recepcia, heslo na wi-fi, parkovanie, garáž, bazén, wellness, sauna, reštaurácia, "
           "jedálny lístok, úschovňa batožiny, letisko, taxi, klimatizácia, uteráky, upratovanie."),
    "en": ("A hotel guest question. How many rooms does the hotel have? What time is breakfast? "
           "Check-in, check-out, reception, wi-fi password, parking, garage, pool, wellness, sauna, "
           "restaurant, menu, luggage storage, airport, taxi, air conditioning, towels, housekeeping, "
           "late checkout, lift."),
    "de": ("Frage eines Hotelgastes. Wie viele Zimmer hat das Hotel? Wann gibt es Frühstück? "
           "Check-in, Check-out, Rezeption, WLAN-Passwort, Parkplatz, Garage, Schwimmbad, Wellness, "
           "Sauna, Restaurant, Speisekarte, Gepäckaufbewahrung, Flughafen, Taxi, Klimaanlage, "
           "Handtücher, Zimmerservice, später Check-out, Aufzug."),
    "pl": ("Pytanie gościa hotelowego. Ile pokoi ma hotel? O której jest śniadanie? Zameldowanie, "
           "wymeldowanie, recepcja, hasło wi-fi, parking, garaż, basen, wellness, sauna, restauracja, "
           "menu, przechowalnia bagażu, lotnisko, taksówka, klimatyzacja, ręczniki, sprzątanie."),
    "es": ("Pregunta de un huésped del hotel. ¿Cuántas habitaciones tiene el hotel? ¿A qué hora es el "
           "desayuno? Check-in, check-out, recepción, contraseña wifi, aparcamiento, garaje, piscina, "
           "spa, sauna, restaurante, carta, consigna de equipaje, aeropuerto, taxi, aire acondicionado."),
    "it": ("Domanda di un ospite dell'hotel. Quante camere ha l'hotel? A che ora è la colazione? "
           "Check-in, check-out, reception, password wi-fi, parcheggio, garage, piscina, wellness, "
           "sauna, ristorante, menù, deposito bagagli, aeroporto, taxi, aria condizionata, asciugamani."),
    "fr": ("Question d'un client de l'hôtel. Combien de chambres a l'hôtel ? À quelle heure est le "
           "petit-déjeuner ? Check-in, check-out, réception, mot de passe wifi, parking, garage, "
           "piscine, spa, sauna, restaurant, carte, bagagerie, aéroport, taxi, climatisation, serviettes."),
}


# Klient posílá RAW audio v těle requestu (bez multipart závislosti), ?fmt=webm|mp4|ogg.
@app.post("/api/guest/stt")
async def guest_stt(request: Request, fmt: str = "webm", hotel_id: str = "", device: str = "", lang: str = ""):
    _rl_key = (device or "").strip()[:64] or _client_ip(request)
    if not _rate_limit_ok("stt:" + _rl_key, max_hits=15):
        raise HTTPException(429, "Příliš mnoho požadavků")
    api_key = os.getenv("OPENAI_API_KEY", "")
    if not api_key:
        raise HTTPException(503, "STT není nakonfigurováno")
    audio = await request.body()
    if not audio or len(audio) < 200:
        raise HTTPException(400, "Prázdné audio")
    if len(audio) > 2_500_000:   # ~25 s záznamu bohatě stačí na dotaz
        raise HTTPException(413, "Audio je příliš velké")
    fmt = (fmt or "webm").lower().strip()
    if fmt not in ("webm", "mp4", "m4a", "ogg", "wav"):
        fmt = "webm"
    # Jazyková nápověda z klienta = jazyk, který má host vybraný. Bez ní si model
    # u krátkých nahrávek jazyk hádal a vracel nesmysly (tester 7. 8. 2026).
    _hint = (lang or "").strip().lower()[:2]
    if not (_hint.isalpha() and len(_hint) == 2):
        _hint = ""
    _vocab = _STT_VOCAB.get(_hint) or _STT_VOCAB["en"]
    # gpt-4o-transcribe je na krátké dotazy v češtině znatelně přesnější než whisper-1;
    # kdyby nebyl na účtu dostupný, spadneme automaticky zpět na whisper-1.
    _primary = os.getenv("STT_MODEL", "gpt-4o-transcribe").strip() or "gpt-4o-transcribe"
    _models = [_primary] + (["whisper-1"] if _primary != "whisper-1" else [])
    r = None
    d = {}
    for _m in _models:
        _stt_data = {"model": _m, "prompt": _vocab,
                     "response_format": "verbose_json" if _m == "whisper-1" else "json"}
        if _hint:
            _stt_data["language"] = _hint
        try:
            async with httpx.AsyncClient() as client:
                r = await client.post(
                    "https://api.openai.com/v1/audio/transcriptions",
                    headers={"Authorization": f"Bearer {api_key}"},
                    files={"file": (f"audio.{fmt}", audio, f"audio/{fmt}")},
                    data=_stt_data,
                    timeout=30.0)
        except Exception as e:
            logging.warning("STT (%s) nedostupné: %s", _m, str(e)[:120])
            r = None
            continue
        if r.status_code == 200:
            try:
                d = r.json()
            except Exception:
                d = {}
            break
        logging.warning("STT chyba %s (%s): %s", r.status_code, _m, r.text[:150])
        r = None
    if r is None:
        raise HTTPException(502, "STT selhalo")
    if hotel_id:
        # Nové modely nevrací délku nahrávky — odhadneme ji z velikosti (webm/opus ≈ 2,5 kB/s),
        # ať ekonomika hlasu nesedí na nule.
        _dur = float(d.get("duration") or 0.0) or min(len(audio) / 2500.0, 25.0)
        _log_ai_media_usage(hotel_id, stt_sec=_dur)
    _dlang = (d.get("language") or "")[:16]
    _LANG_NAME2CODE = {"czech": "cs", "slovak": "sk", "english": "en", "german": "de", "french": "fr",
                       "italian": "it", "spanish": "es", "polish": "pl", "russian": "ru", "ukrainian": "uk",
                       "dutch": "nl", "portuguese": "pt", "hungarian": "hu", "swedish": "sv", "danish": "da",
                       "norwegian": "no", "finnish": "fi", "greek": "el", "turkish": "tr", "japanese": "ja",
                       "chinese": "zh", "korean": "ko", "arabic": "ar", "hebrew": "he", "romanian": "ro",
                       "croatian": "hr", "slovenian": "sl", "bulgarian": "bg", "serbian": "sr"}
    _text = (d.get("text") or "").strip()
    # Když je nahrávka téměř němá, model občas odpapouškuje kus slovníkové nápovědy.
    # Zahazujeme jen DLOUHÉ doslovné úryvky — krátká věta typu „Kdy je snídaně?" se ve
    # slovníku taky vyskytuje, ale host ji reálně říká a zahodit ji nesmíme.
    _echo = _text.lower().rstrip(".!? ")
    _lead = _vocab.split(".")[0].strip().lower()      # „Dotaz hosta v hotelu" — tohle host nikdy neřekne
    if _text and (_echo == _lead or (len(_text) >= 45 and _echo in _vocab.lower())):
        logging.info("STT: zahozena ozvěna slovníkové nápovědy")
        _text = ""
    return {"status": "ok", "text": _text,
            "language": _LANG_NAME2CODE.get(_dlang.lower(), _dlang.lower()[:2])}

@app.get("/api/hotels/{hotel_id}/manifest.webmanifest")
def hotel_manifest(hotel_id: str, request: Request):
    """Per-hotel PWA manifest — instalovaná ikona otevře přímo Alexe tohoto hotelu."""
    from fastapi.responses import JSONResponse
    db = db_load()
    _hid, hotel = _resolve_hotel(db, hotel_id)
    hotel = hotel or {}
    name = hotel.get("name") or "SmartestGuide"
    base = get_base_url(request)
    ident = hotel.get("slug") or _hid or hotel_id
    manifest = {
        "name": f"{name} — Concierge",
        "short_name": (name[:12] if name else "Concierge"),
        "description": "Váš osobní AI concierge — kdykoli po ruce",
        "start_url": f"/h/{ident}",
        "scope": f"/h/{ident}",
        "display": "standalone",
        "background_color": "#1a1a1a",
        "theme_color": "#1a1a1a",
        "orientation": "portrait",
        "icons": [
            {"src": f"{base}/api/app-icon/192", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
            {"src": f"{base}/api/app-icon/512", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
        ],
    }
    return JSONResponse(manifest, media_type="application/manifest+json")

# ─────────────────────────────────────────────
# Guest API
# ─────────────────────────────────────────────
# Místo v okolí může nést vlastní odkaz na přesný bod v mapě („Název | https://…") — viz places.py.
_place_names = places.names
_place_links = places.links


@app.get("/api/guest/{hotel_id}")
def get_guest_hotel(hotel_id: str):
    """Vrátí veřejná data hotelu pro guest app. `hotel_id` může být ID i slug."""
    db = db_load()
    _hid, h = _resolve_hotel(db, hotel_id)
    if not h:
        raise HTTPException(404, "Hotel nenalezen")
    if not h.get("subscription_active"):
        raise HTTPException(403, "Hotel nemá aktivní předplatné")
    # Vrátí pouze veřejná data (bez tokenů, interních dat a PMS credentials)
    public = {k: v for k, v in h.items() if k not in (
        "hotel_token", "stripe_customer_id", "stripe_subscription_id",
        "pms_type", "pms_client_id", "pms_client_secret", "pms_property_id",
        "pms_refresh_token", "pms_scope", "pms_oauth_state", "pms_oauth_state_at",
        "pms_write_notify_email", "pms_write_allowlist", "pms_write_cap", "pms_write_mode", "pms_services_seen",
        "pms_write_items",
        # Obchodní a provozní údaje hotelu — průvodce hosta je nepotřebuje (25. 11. 2026).
        "subscription_price", "subscription_paid_beds", "subscription_start", "is_free",
        "ai_assistants_on", "ai_assistants_off",
        "pms_health_checked_at", "pms_last_ok_at", "pms_unit_count", "portal_last_edit",
        "origin", "created_at", "updated_at")}
    # Jen boolean — guest app podle něj nabídne „propojit pobyt" (žádné PMS detaily ven)
    public["pms_connected"] = bool(h.get("pms_type"))
    # Objednávky v chatu zapnuté → guest app u hotelu bez PMS nabídne „Můj pokoj" (jen číslo pokoje)
    public["orders_enabled"] = bool(h.get("pms_write_services") or h.get("pms_write_extension"))
    # Vlastní odkazy na mapu oddělíme od názvů míst (host vidí název, tlačítko vede na odkaz).
    public["place_links"] = _place_links(h.get("nearby_places"), h.get("hidden_gems"))
    # Bod, který hotel vyznačil na mapě v portálu: {název: [šířka, délka]}.
    public["place_points"] = places.points(h.get("nearby_places"), h.get("hidden_gems"))
    for _k in ("nearby_places", "hidden_gems"):
        if isinstance(h.get(_k), list):
            public[_k] = _place_names(h.get(_k))
    return {"status": "ok", "hotel": public}

class GuestVisitRequest(BaseModel):
    hotel_id: str
    device_id: Optional[str] = None

@app.post("/api/guest/visit")
def guest_visit(req: GuestVisitRequest, request: Request):
    """Beacon při otevření průvodce — počítá otevření a unikátní návštěvníky.
    Klient posílá max 1× denně (localStorage), server navíc rate-limituje IP.
    Vždy vrací ok (neprozrazuje existenci hotelu, chyby tiše ignoruje)."""
    if not _rate_limit_ok("visit:" + _client_ip(request), max_hits=10):
        return {"status": "ok"}
    try:
        db = db_load()
        _hid, h = _resolve_hotel(db, req.hotel_id)
        if not h:
            return {"status": "ok"}
        a = db.setdefault("analytics", {}).setdefault(_hid, {"total": 0, "topics": {}})
        now = datetime.utcnow()
        a["visits_total"] = a.get("visits_total", 0) + 1
        a["last_visit"] = now.isoformat()
        monthly = a.setdefault("monthly", {})
        m = monthly.setdefault(now.strftime("%Y-%m"), {"count": 0, "flagged": 0, "langs": {}})
        m["visits"] = m.get("visits", 0) + 1
        if req.device_id:
            dh = hashlib.sha256(req.device_id.encode()).hexdigest()[:12]
            dv = m.setdefault("visit_devices", {})
            if dh in dv or len(dv) < 5000:
                dv[dh] = dv.get(dh, 0) + 1
        db_save(db)
    except Exception as e:
        logging.warning("guest_visit chyba: %s", e)
    return {"status": "ok"}

class GuestChatRequest(BaseModel):
    hotel_id: str
    message: str
    language: Optional[str] = "en"
    guest_name: Optional[str] = None
    history: Optional[list] = None
    auto_lang: Optional[bool] = True
    device_id: Optional[str] = None  # anonymní ID zařízení (localStorage) pro počítání unikátních hostů
    room: Optional[str] = None       # číslo pokoje z QR (?room=214) — pro PMS lookup pobytu
    arrival: Optional[str] = None    # datum příjezdu zadané hostem (znalostní ověření, bez útraty)
    test_model: Optional[str] = None  # JEN zkušební verze: srovnání modelů (viz _CHAT_TEST_MODELS)

_CHAT_MODEL = "claude-haiku-5-5"   # od 25. 11. 2026 (srovnání: asi 6× levnější než Haiku 4.5, rychlejší, kvalita stejná nebo lepší)
# Modely, které smí zkušební verze na požádání použít místo výchozího (srovnání kvality a ceny).
_CHAT_TEST_MODELS = ("claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5")

def _norm_date(s: str) -> str:
    """Normalizuje datum na YYYY-MM-DD. Přijímá i DD.MM.YYYY / D.M.YYYY. Jinak vrací ''. """
    s = (s or "").strip()
    try:
        if "." in s:
            parts = [p.strip() for p in s.rstrip(".").split(".")]
            if len(parts) == 3:
                d, m, y = parts
                return f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
        from datetime import date as _d
        return _d.fromisoformat(s[:10]).isoformat()
    except Exception:
        return ""

_stay_cache: dict = {}   # (hotel_id, room) -> {"stay": Stay, "expires": epoch}
_STAY_CACHE_TTL = 300    # 5 min — po dobu konverzace se rezervace nečte z Apalea znovu

_PMS_ALERT_THRESHOLD = 3   # po kolika selháních v řadě poslat alert

async def _send_pms_alert_email(hid: str, h: dict, reason: str):
    """Alert hotelu (+ BCC admin): PMS spojení opakovaně selhává → personalizace nejede.
    Posílá se JEDNOU (pms_alert_sent) — reset až po úspěšném čtení."""
    brevo_key = os.getenv("BREVO_API_KEY", "")
    to_email = (h.get("registration_email") or h.get("email") or "").strip()
    if not brevo_key or not to_email:
        logging.warning("PMS alert: nelze odeslat (brevo=%s, email=%s), hotel %s", bool(brevo_key), bool(to_email), hid)
        return
    name = h.get("name") or hid
    payload = {
        "sender": {"name": "SMARTEST GUIDE", "email": "admin@smartestguide.com"},
        "to": [{"email": to_email}],
        "bcc": _admin_notify_bcc(exclude=to_email) or None,
        "subject": f"⚠️ {name}: connection to your hotel system (Apaleo) is failing",
        "htmlContent": (
            f"<p>Hello,</p>"
            f"<p>the connection between SMARTEST GUIDE and your <b>Apaleo</b> account keeps failing "
            f"(reason: <code>{reason}</code>). Alex is therefore temporarily answering your guests from the "
            f"hotel profile only — <b>personalised answers from live reservations (check-out time, length of stay) "
            f"are not working right now</b>.</p>"
            f"<p><b>How to fix it:</b> open your hotel portal → section <b>Hotel system</b> → "
            f"<b>Disconnect Apaleo</b>, then click <b>Connect to Apaleo</b> again (a fresh login restores access). "
            f"If the problem persists, just reply to this e-mail.</p>"
            f"<p>— SMARTEST GUIDE · support@smartestguide.com</p>"),
        "textContent": f"The connection to Apaleo keeps failing ({reason}). Hotel portal -> Hotel system -> Disconnect, then Connect to Apaleo again. Reply to this e-mail if it persists.",
    }
    if not payload["bcc"]:
        payload.pop("bcc")
    try:
        async with httpx.AsyncClient() as client:
            r = await client.post("https://api.brevo.com/v3/smtp/email", json=payload,
                headers={"api-key": brevo_key, "Content-Type": "application/json"}, timeout=30)
        logging.info("PMS alert pro %s: HTTP %s", hid, r.status_code)
    except Exception as e:
        logging.warning("PMS alert e-mail selhal (%s): %s", hid, e)

async def _send_write_notification(hid: str, h: dict, room: str, action: dict):
    """Hlášení recepci o každém zápisu / požadavku z chatu (zápis do rezervace, pravidlo 7:
    „hotel se to dozví hned"). Jde na pms_write_notify_email, jinak na e-mail hotelu; BCC admin.
    action = {"kind": "service"|"extension", "mode": "auto"|"request", "ok": bool,
              "title": str, "detail": str, "price": str, "reservation_id": str}
    Žádné osobní údaje hosta — jen pokoj, rezervace a co se objednalo. Nikdy nevyhazuje."""
    brevo_key = os.getenv("BREVO_API_KEY", "")
    wr = _write_settings(h)
    to_email = (wr.get("pms_write_notify_email") or h.get("registration_email") or h.get("email") or "").strip()
    if not brevo_key or not to_email:
        logging.warning("Write notification: nelze odeslat (brevo=%s, email=%s), hotel %s", bool(brevo_key), bool(to_email), hid)
        return
    name = h.get("name") or hid
    has_pms = bool(h.get("pms_type"))
    cs = (h.get("country") or "").strip().upper() in ("CZ", "SK")   # české hotely dostanou mail česky
    is_ext = action.get("kind") == "extension"
    mode, ok = action.get("mode"), action.get("ok")
    # Datum lidsky (11. 10. 2026) a cena bez „.0" — hoteliér to čte na mobilu u pultu
    detail = re.sub(r"\b(\d{4})-(\d{2})-(\d{2})\b", lambda m: f"{int(m.group(3))}. {int(m.group(2))}. {m.group(1)}", str(action.get("detail") or ""))
    price = re.sub(r"(\d+)\.0\b", r"\1", str(action.get("price") or ""))
    from datetime import timedelta as _td
    when = (datetime.utcnow() + _td(hours=2)).strftime("%d. %m. %Y %H:%M") if cs else datetime.utcnow().strftime("%d.%m.%Y %H:%M UTC")
    # Přímý odkaz do portálu na záložku Alex & objednávky (uživatel 11. 10.: „rovnou odkazem")
    portal_link = f"{(os.getenv('BASE_URL') or 'https://www.smartestguide.com').rstrip('/')}/portal?token={h.get('hotel_token', '')}#alex"
    note = str(action.get("note") or "").strip()[:200]
    if cs:
        kind = "Prodloužení pobytu" if is_ext else ("Zrušení služby" if action.get("kind") == "cancel" else "Objednávka služby")
        if mode == "request":
            what = f"POŽADAVEK z pokoje {room}"
            lead = ("Host požádal Alexe o následující. Objednávka se nikam nezapisuje — prosím vyřiďte ji na recepci "
                    "a odpovězte hostovi tlačítkem níže (odpověď mu přijde do chatu):" if not has_pms else
                    "Host požádal Alexe o následující. Hotel má objednávky nastavené jako požadavek, do Apalea se nic "
                    "nezapsalo — prosím vyřiďte ji na recepci a odpovězte hostovi tlačítkem níže (odpověď mu přijde do chatu):")
        elif ok:
            what = f"zapsáno pro pokoj {room}"
            lead = "Alex právě zapsal následující na rezervaci hosta v <b>Apaleu</b> poté, co to host potvrdil v chatu. Účtuje se na pokoj a vyrovná při odjezdu:"
        else:
            what = f"SELHALO pro pokoj {room}"
            lead = "Host v chatu potvrdil následující, ale <b>zápis do Apalea selhal</b>. Prosím zkontrolujte rezervaci a vyřiďte ručně:"
        labels = ("Pokoj", "Rezervace", "Detail", "Cena", "Čas")
        settings_line = (f"Nastavení (co smí Alex nabízet, položky, tato adresa): <a href=\"{portal_link}\">Objednávky v chatu v portálu hotelu</a>."
                         if not has_pms else f"Nastavení (co smí Alex objednat, tato adresa): <a href=\"{portal_link}\">Objednávky v chatu v portálu hotelu</a>.")
        hello = "Dobrý den,"
    else:
        kind = "Stay extension" if is_ext else ("Service cancellation" if action.get("kind") == "cancel" else "Service order")
        if mode == "request":
            what = f"REQUEST from room {room}"
            lead = ("A guest asked Alex for the following. Nothing is written anywhere — please handle it at reception "
                    "and reply to the guest with the button below (the reply appears in their chat):" if not has_pms else
                    "A guest asked Alex for the following. This hotel runs orders as requests, so nothing was written to "
                    "Apaleo — please handle it at reception and reply to the guest with the button below (the reply appears in their chat):")
        elif ok:
            what = f"booked for room {room}"
            lead = "Alex has just written the following to the guest's reservation in <b>Apaleo</b> after the guest confirmed it in chat. It is charged to the room account and settled at check-out:"
        else:
            what = f"FAILED for room {room}"
            lead = "A guest confirmed the following in chat, but <b>writing it to Apaleo failed</b>. Please check the reservation and handle it manually:"
        labels = ("Room", "Reservation", "Detail", "Price", "Time")
        settings_line = f"Settings (what Alex may offer, items, this notification address): <a href=\"{portal_link}\">Orders in chat in your hotel portal</a>."
        hello = "Hello,"
    res_row = f"<li><b>{labels[1]}:</b> {action.get('reservation_id')}</li>" if action.get("reservation_id") else ""
    # Prodloužení zapsáno, ale kontrola po zápisu nesedí (viz guest_order) — recepce to musí vidět
    warn_txt = {
        "room": ((f"STĚHOVÁNÍ: pokoj {room} je na přidané noci obsazený, Apaleo na ně přiřadilo "
                  + (f"pokoj {action.get('warn_units')}" if action.get("warn_units") else "jiný pokoj (nebo zatím žádný)")
                  + ". Host o tom v chatu ví — prosím domluvte s ním přestěhování.") if cs else
                 (f"ROOM MOVE: room {room} is taken for the added nights, Apaleo assigned "
                  + (f"room {action.get('warn_units')}" if action.get("warn_units") else "a different room (or none yet)")
                  + " for them. The guest was told in chat — please arrange the move with them.")),
        "departure": ("Zkontrolujte prosím rezervaci: Apaleo zápis potvrdilo, ale odjezd v rezervaci nesedí s prodloužením." if cs else
                      "Please check the reservation: Apaleo confirmed the change, but the departure does not match the extension."),
    }.get(str(action.get("warn") or ""), "")
    # Tlačítka Potvrdit / Nelze vyřídit — stav se propíše hostovi do chatu (stránka po kliknutí umí i vzkaz)
    buttons = ""
    if action.get("order_id") and mode == "request":
        # Nic se neodešle klepnutím v mailu: tlačítko otevře stránku, kde recepce dopíše vzkaz a teprve
        # pak zvolí Potvrdit / Nelze vyřídit a pošle (uživatel 11. 10.).
        _lnk = _order_reply_link(action["order_id"])
        _b = "display:inline-block;padding:12px 20px;border-radius:8px;text-decoration:none;font-weight:700;background:#FF6B00;color:#fff"
        buttons = (f"<p><a href=\"{_lnk}\" style=\"{_b}\">{'✍️ Odpovědět hostovi' if cs else '✍️ Reply to the guest'}</a><br>"
                   f"<span style='font-size:12px;color:#666'>{'Na stránce dopíšete vzkaz a zvolíte Potvrdit / Nelze vyřídit — host odpověď uvidí v chatu.' if cs else 'On the page you write a message and choose Confirm / Cannot arrange — the guest sees the reply in chat.'}</span></p>")
    payload = {
        "sender": {"name": "SMARTEST GUIDE", "email": "admin@smartestguide.com"},
        "to": [{"email": to_email}],
        "bcc": _admin_notify_bcc(exclude=to_email) or None,
        "subject": f"🛎 {name}: {kind} — {what}",
        "htmlContent": (
            f"<p>{hello}</p><p>{lead}</p>"
            f"<ul><li><b>{labels[0]}:</b> {room}</li>{res_row}"
            f"<li><b>{kind}:</b> {action.get('title') or '—'}</li>"
            + (f"<li><b>{labels[2]}:</b> {detail}</li>" if detail else "")   # prázdné řádky (prodloužení bez PMS) vynechat
            + (f"<li><b>{'Čas / poznámka hosta' if cs else 'Guest time / note'}:</b> {note}</li>" if note else "")
            + (f"<li><b>{labels[3]}:</b> {price}</li>" if price else "")
            + f"<li><b>{labels[4]}:</b> {when}</li></ul>"
            + (f"<p style='color:#b00'><b>Error:</b> {action.get('error')}</p>" if action.get("error") else "")
            + (f"<p style='color:#b00'><b>{warn_txt}</b></p>" if warn_txt else "")
            + buttons
            + f"<p>{settings_line}</p>"
            "<p>— SMARTEST GUIDE · support@smartestguide.com</p>"),
        "textContent": f"{kind} — {what}. " + " — ".join(x for x in (action.get("title") or "", detail, price) if x) + f". {when}.",
    }
    if not payload["bcc"]:
        payload.pop("bcc")
    try:
        async with httpx.AsyncClient() as client:
            r = await client.post("https://api.brevo.com/v3/smtp/email", json=payload,
                headers={"api-key": brevo_key, "Content-Type": "application/json"}, timeout=30)
        logging.info("Write notification pro %s (%s): HTTP %s", hid, kind, r.status_code)
    except Exception as e:
        logging.warning("Write notification e-mail selhal (%s): %s", hid, e)

def _pms_health_note(hid: str, fail):
    """Monitoring PMS spojení per hotel. fail: '' = úspěch, None = nevyhodnoceno, jinak důvod selhání.
    Ukládá počítadlo do hotelu (vidí ho portál přes /api/hotel-portal/me) a po
    _PMS_ALERT_THRESHOLD selháních v řadě pošle hotelu e-mail (jednou, do dalšího úspěchu)."""
    if fail is None:
        return
    try:
        db = db_load()
        h = db["hotels"].get(hid)
        if not h:
            return
        now_iso = datetime.now().isoformat(timespec="seconds")
        changed = False
        if fail == "":
            if h.get("pms_fail_count") or h.get("pms_alert_sent"):
                h["pms_fail_count"] = 0
                h["pms_alert_sent"] = False
                changed = True
            # last_ok zapisuj nejvýš 1× za hodinu (ať se DB nepřepisuje každou zprávou)
            last_ok = h.get("pms_last_ok_at") or ""
            if not last_ok or last_ok[:13] != now_iso[:13]:
                h["pms_last_ok_at"] = now_iso
                changed = True
        else:
            h["pms_fail_count"] = int(h.get("pms_fail_count") or 0) + 1
            h["pms_last_fail_at"] = now_iso
            h["pms_last_fail_reason"] = str(fail)[:120]
            changed = True
            if h["pms_fail_count"] >= _PMS_ALERT_THRESHOLD and not h.get("pms_alert_sent"):
                h["pms_alert_sent"] = True
                try:
                    asyncio.create_task(_send_pms_alert_email(hid, dict(h), str(fail)[:60]))
                except RuntimeError:
                    pass
        if changed:
            db_save(db)
    except Exception as e:
        logging.warning("PMS health tracking selhal (%s): %s", hid, e)

def _stay_cache_drop(hid: str, reservation_id: str = "", room: str = ""):
    """Po zápisu do Apalea (prodloužení, služba, zrušení) zahodit pobyt z cache — jinak by další
    dotaz 5 min počítal se starým odjezdem (nález 11. 10. 2026: po prodloužení do 15. 10. nabízel
    znovu 14.→15. a poslal hosta na recepci)."""
    _r = (room or "").strip().lower()
    for k, v in list(_stay_cache.items()):
        if k[0] != hid:
            continue
        st = v.get("stay")
        if (reservation_id and getattr(st, "reservation_id", "") == reservation_id) or (_r and k[1] == _r):
            _stay_cache.pop(k, None)

async def _fetch_stay_for_hotel(h: dict, hid: str, room: str, settings: dict):
    """Načte pobyt z PMS vč. app-level credentials a uložení rotovaného refresh tokenu.
    Pozitivní výsledek se cachuje 5 min per (hotel, pokoj) — konverzace o 5 zprávách
    tak čte Apaleo 1×, ne 5× (soulad s cert formulářem „typically one GET per conversation")."""
    import time as _t
    _ck = (hid, (room or "").strip().lower())
    _c = _stay_cache.get(_ck)
    if _c and _c["expires"] > _t.time():
        return _c["stay"]
    # Kopie s credentials; skupinový hotel (pms_token_ref) potřebuje DB pro dohledání tokenu vlastníka
    _ph = _pms_hotel_ctx(h, settings,
                         db_load() if (h.get("pms_token_ref") and not h.get("pms_refresh_token")) else None)
    stay = await pms_layer.get_stay_for_room(_ph, room)
    _pms_health_note(hid, _ph.get("_pms_fail"))   # monitoring: '' = OK, jinak důvod selhání
    if stay:
        _stay_cache[_ck] = {"stay": stay, "expires": _t.time() + _STAY_CACHE_TTL}
        if len(_stay_cache) > 500:  # pojistka proti růstu paměti
            _now = _t.time()
            for _k in [k for k, v in _stay_cache.items() if v["expires"] <= _now]:
                _stay_cache.pop(_k, None)
    _persist_rotated_refresh_token(hid, _ph)   # rotace se ukládá vlastníkovi tokenu
    return stay

class VerifyStayRequest(BaseModel):
    hotel_id: str
    room: str
    arrival: str

@app.post("/api/guest/verify-stay")
async def guest_verify_stay(req: VerifyStayRequest, request: Request):
    """Znalostní ověření pobytu: pokoj + datum příjezdu musí sedět s In-house rezervací.
    Vrací jen {verified: bool} — žádné údaje z rezervace neprozrazuje."""
    # 5 pokusů/min na IP (dřív 10) + strop 60/h na hotel bez ohledu na IP —
    # brání hádání kombinací pokoj×datum i z více IP adres.
    if not _rate_limit_ok("verify:" + _client_ip(request), max_hits=5):
        raise HTTPException(429, "Příliš mnoho pokusů. Zkuste to prosím za chvíli.")
    db = db_load()
    _hid, h = _resolve_hotel(db, req.hotel_id)
    if not h or not h.get("pms_type"):
        return {"status": "ok", "verified": False}
    if not _rate_limit_ok("verify-hotel:" + _hid, max_hits=60, window=3600):
        raise HTTPException(429, "Příliš mnoho pokusů. Zkuste to prosím za chvíli.")
    arrival = _norm_date(req.arrival)
    if not arrival or not (req.room or "").strip():
        return {"status": "ok", "verified": False}
    try:
        settings = db_get_settings()
        stay = await _fetch_stay_for_hotel(h, _hid, req.room.strip(), settings)
        verified = bool(stay and stay.arrival == arrival)
    except Exception as e:
        logging.warning("Verify-stay selhal: %s", e)
        verified = False
    return {"status": "ok", "verified": verified}

# ── Pojistka ženského rodu Alex (4. 8. 2026, tester: „mluví ženským hlasem
# v mužském rodě" — na LIVE i PO přidání pravidla do promptu). Prompt není 100%,
# tohle je deterministická záchranná síť: opraví jen NEZAMĚNITELNÉ tvary první
# osoby (příčestí + „jsem/som", „rád ti/vám/bych"). Na oslovení hosta nesahá —
# tam se „jsem" ani první osoba nevyskytuje.
import re as _re
_FEM_PAST = {
    "ukázal": "ukázala", "našel": "našla", "řekl": "řekla", "poslal": "poslala",
    "připravil": "připravila", "napsal": "napsala", "udělal": "udělala",
    "zjistil": "zjistila", "uvedl": "uvedla", "zmínil": "zmínila",
    "doporučil": "doporučila", "vysvětlil": "vysvětlila", "přeložil": "přeložila",
    "vybral": "vybrala", "spočítal": "spočítala", "ověřil": "ověřila",
    "zkontroloval": "zkontrolovala", "dohledal": "dohledala", "sepsal": "sepsala",
    "shrnul": "shrnula", "popsal": "popsala", "byl": "byla", "mohl": "mohla",
    "doplnil": "doplnila", "zapsal": "zapsala", "spojil": "spojila",
    "chtěl": "chtěla", "musel": "musela", "nenašel": "nenašla",
}
_FEM_PAST_RE = _re.compile(
    r"\b(" + "|".join(_FEM_PAST) + r")(\s+(?:jsem|bych|som))\b", _re.IGNORECASE)
_FEM_PAST_AFTER_RE = _re.compile(
    r"\b((?:jsem|bych|som)\s+)(" + "|".join(_FEM_PAST) + r")\b", _re.IGNORECASE)
_FEM_RAD_RE = _re.compile(r"\b(r|R)ád(\s+(?:ti|vám|Vám|bych|to|tě))\b")
# Shoda se ŽENSKÝM PODMĚTEM (nález Martina 25. 9. 2026): „…s recepcí, která vám rád
# poskytne…" — recepce je rodu ženského, má být „ráda". Tohle NENÍ první osoba, takže
# to pravidla výše nechytnou. Jedinou bezpečnou kotvou je vztažné zájmeno „která":
# po něm musí následovat „ráda", ať mluvíme o komkoli. Rozsah je schválně jen pár slov,
# aby se pravidlo netrefilo do jiného podmětu („recepční vám rád poradí" zůstane).
_FEM_KTERA_RAD_RE = _re.compile(r"\b(která\b(?:\s+\w+){0,2}\s+)rád\b", _re.IGNORECASE)
# Podmiňovací způsob (nález 25. 9. 2026): „Detaily byste NAJDETE nejlépe u recepce."
# Po „byste" musí následovat minulé příčestí („byste našli"), nikdy přítomný tvar.
# Když za ním stojí sloveso v přítomném čase (2. os. mn. č., koncovka -te), je „byste"
# navíc — stačí ho zahodit a věta je správně. Příčestí končí na -li/-la/-lo/-ly,
# takže „byste našli" ani „byste chtěli" se nechytí. Uvnitř „abyste/kdybyste"
# se pravidlo neuplatní, hranice slova tam není.
_CZ_BYSTE_RE = _re.compile(r"\bbyste\s+(\w+te)\b")

def _alex_feminine_fix(text: str) -> str:
    """Přepíše mužské tvary PRVNÍ osoby na ženské (jen jednoznačné vzory)
    a srovná shodu po vztažném „která". Cizí jazyky nezasáhne — vzory jsou
    ryze české/slovenské."""
    if not text:
        return text
    def _past(m):
        w = m.group(1)
        rep = _FEM_PAST.get(w.lower())
        if not rep:
            return m.group(0)
        if w[0].isupper():
            rep = rep[0].upper() + rep[1:]
        return rep + m.group(2)
    text = _FEM_PAST_RE.sub(_past, text)
    # I obrácené pořadí: „bych doplnil" / „jsem našel" — příčestí PO pomocném slovese
    def _past_after(m):
        rep = _FEM_PAST.get(m.group(2).lower())
        return m.group(1) + rep if rep else m.group(0)
    text = _FEM_PAST_AFTER_RE.sub(_past_after, text)
    text = _FEM_RAD_RE.sub(lambda m: ("R" if m.group(1) == "R" else "r") + "áda" + m.group(2), text)
    text = _FEM_KTERA_RAD_RE.sub(lambda m: m.group(1) + "ráda", text)
    text = _CZ_BYSTE_RE.sub(lambda m: m.group(1), text)
    # Širší pojistka (24. 11. 2026, tester: „Abych ti to mohl ověřit"): slovník výše chytá
    # jen tvary těsně vedle „jsem/bych"; reply_guard projde celý úsek věty za nimi.
    try:
        text = reply_guard.feminine_fix(text)
    except Exception:
        logging.exception("reply_guard.feminine_fix selhal")
    return text

# ── Zápis do rezervace z chatu (APALEO_ZAPIS_DO_REZERVACE_NAVRH.md) ─────────────────────
# Princip: SERVER rozhoduje, model jen mluví. Když má hotel zápis zapnutý, host ověřený pobyt
# a zpráva ukazuje záměr, server sestaví konkrétní nabídku (služba, den, počet, cena) podle
# allowlistu a stropu a vrátí ji vedle odpovědi jako kartu s tlačítkem. Jazykový model
# dostane do promptu jen „host to může potvrdit tlačítkem níže" — sám nic neobjednává a
# nerozhoduje. Potvrzení jde na /api/guest/order s opaque tokenem (15 min, vázaný na hotel
# + rezervaci), všechno se před zápisem ověří znovu. Služby i prodloužení pobytu se po
# potvrzení zapíšou rovnou do Apalea (uživatel 11. 10. 2026: „zrušme tedy ten limit a kód
# emailem") — bez cenového stropu, bez e-mailového kódu, tedy bez potřeby PII. Recepci jde
# požadavek jen v režimu „request", bez zápisového scope, nebo když služba není povolená.
# Tón nabídky (uživatel 11. 10. 2026: „tohle hosta vyděsí — nejdřív dej všechny informace a pak
# nabídni, jestli to chce doobjednat"). Alex NIKDY nemluví, jako by už objednal.
_ORDER_TONE = (
    "POŘADÍ ODPOVĚDI: (1) nejdřív normálně odpověz na to, na co se host ptal — čas, místo, co to zahrnuje, "
    "cena, jak to máš v podkladech; (2) teprve NA KONCI, jednou větou, NABÍDNI: že pokud chce, může si to "
    "objednat tlačítkem pod touto zprávou. "
    "ZAKÁZÁNO: psát 'objednávám', 'zaznamenala jsem objednávku', 'posílám/pošlu to recepci', 'je to v pořádku?', "
    "'chcete ještě něco změnit?' nebo cokoli, co zní, jako by objednávka už běžela — NIC se neděje, dokud host "
    "nestiskne tlačítko, a to řekni jen tehdy, když to dává smysl ('nic se neobjedná, dokud nepotvrdíte'). "
    "Neptej se na počet osob, čas ani den — tlačítko už má přesné zadání (viz výše); nic nedopočítávej, "
    "nenabízej jiné varianty. Pokud host jen oznámil číslo pokoje, nekomentuj ho dlouze — krátce potvrď a nabídni.")

_ORDER_TTL = 900
_ORDER_USED: dict = {}               # otisk tokenu -> čas použití (best-effort jednorázovost; zápis je idempotentní i tak)

def _order_secret() -> bytes:
    """Klíč pro podpis nabídek: ORDER_SIGN_SECRET, jinak APALEO_CLIENT_SECRET (na Railway je),
    jinak náhodný per proces (= chování jako dřív: nabídka nepřežije restart)."""
    global _ORDER_FALLBACK_SECRET
    s = os.getenv("ORDER_SIGN_SECRET") or os.getenv("APALEO_CLIENT_SECRET") or ""
    if s:
        return s.encode("utf-8")
    try:
        return _ORDER_FALLBACK_SECRET
    except NameError:
        import secrets as _sec
        _ORDER_FALLBACK_SECRET = _sec.token_bytes(32)
        return _ORDER_FALLBACK_SECRET

def _sign_proposal(payload: dict, ttl: int = None) -> str:
    """Nabídka jako SAMONOSNÝ podepsaný token (base64url(json).podpis) — žádný stav na serveru,
    přežije restart i víc instancí. Nález 11. 10. 2026: host klikl „Poslat recepci" během
    nasazení stagingu → nabídka z paměti zmizela → „Nepovedlo se". ttl = platnost (výchozí 15 min;
    tlačítko „Zrušit tuto objednávku" pod potvrzením má 48 h)."""
    import base64, hmac, hashlib, time as _t
    body = dict(payload); body["exp"] = int(_t.time()) + (ttl or _ORDER_TTL)
    raw = base64.urlsafe_b64encode(json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).decode().rstrip("=")
    sig = hmac.new(_order_secret(), raw.encode(), hashlib.sha256).hexdigest()[:32]
    return raw + "." + sig

def _load_proposal(token: str, consume: bool = True):
    """Ověří podpis a expiraci, vrátí payload nebo None. Použitý token se odmítne (best-effort).
    consume=False: jen přečíst (token variant přepínače nocí se čte opakovaně, nic se jím nezapisuje)."""
    import base64, hmac, hashlib, time as _t
    try:
        raw, sig = (token or "").rsplit(".", 1)
        if not hmac.compare_digest(hmac.new(_order_secret(), raw.encode(), hashlib.sha256).hexdigest()[:32], sig):
            return None
        body = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8"))
        now = _t.time()
        if body.get("exp", 0) < now or _ORDER_USED.get(sig, 0) > now - 48 * 3600:
            return None
        if not consume:
            return body
        _ORDER_USED[sig] = now
        for k in [k for k, v in _ORDER_USED.items() if v < now - 48 * 3600]:
            _ORDER_USED.pop(k, None)
        return body
    except Exception:
        return None
_svc_offers_cache: dict = {}         # (hid, reservation_id) -> {"data": list, "expires": epoch}

# Záměr objednat službu: synonyma pro nejčastější služby + slova z názvu služby v Apaleu.
_SERVICE_SYNONYMS = {
    "breakfast": ["breakfast", "snídan", "snidan", "frühstück", "fruhstuck", "petit déjeuner", "petit-dejeuner",
                  "desayuno", "colazione", "śniadan", "sniadan", "ontbijt", "reggeli", "pequeno-almoço", "朝食"],
    "wlan": ["wifi", "wi-fi", "wlan", "internet"],
    "parking": ["parking", "parkov", "parkplatz", "garage", "garáž"],
    "late check-out": ["late check", "later check", "pozdní", "pozdni", "späterer check", "late checkout"],
    "yoga": ["yoga", "jóga", "joga"],
    "spa": ["spa", "wellness", "sauna", "massage", "masáž", "masaz"],
}
# Záměr OBJEDNAT (ne jen zeptat se): bez něj se karta neukáže — „What time is breakfast?"
# je informační dotaz, Alex smí službu zmínit, ale tlačítko „Potvrdit" by tlačilo.
_ORDER_WORDS_RE = re.compile(r"(\b(book|order|add|reserve|get|want|wish|would like|'d like|i'd|could i|can i|may i|is it possible|"
                             r"give me|bring|please|objedn|chci|chtěl|chtela|chtěla|prosím|prosim|dejte|přidej|pridej|dám si|dam si|"
                             r"bestell|möchte|mochte|hätte gern|bitte|je voudrais|quiero|vorrei|per favore)\b)", re.I)
# „dnešní noc" (š!) a „tonight" dřív nesedělo → karta parkování na dnešek se nastavila na zítřek (20. 12. 2026)
_DAY_TODAY_RE = re.compile(r"\b(today|tonight|this evening|dne[sš]|heute|aujourd|ce soir|hoy|esta noche|oggi|stasera|stanotte|"
                           r"dzisiaj|dzi[sś]|ma\b|vandaag|vanavond|vannacht)", re.I)
_DAY_TOMORROW_RE = re.compile(r"\b(tomorrow|zítra|zitra|morgen|demain|mañana|manana|domani|jutro|holnap)", re.I)
# Zrušení objednané služby (uživatel 11. 10. 2026: „jak ji mohu jako host zrušit?")
_CANCEL_INTENT_RE = re.compile(r"\b(cancel|zru[šs]|storn|odhl[áa]s|odvol|nechci u[žz]|u[žz] nechci|annul|stornier|abbestell|cancelar|anular|"
                               r"annull|disdir|anuluj|odwo[łl]a|отмен|скасу)", re.I)
_DAY_ALL_RE = re.compile(r"\b(every day|each day|every morning|each morning|daily|whole stay|all days|celý pobyt|cely pobyt|"
                         r"každý den|kazdy den|každé ráno|kazde rano|jeden tag|täglich|taglich|ganzen aufenthalt|tous les|cada día|cada dia)", re.I)

# Číslo pokoje napsané v chatu („101", „pokoj 1.003", „room 12", „Zimmer 204"). Hotel bez PMS
# nemá tlačítko „Propojit pobyt", takže tohle je jediná cesta, jak se server pokoj dozví —
# bez toho Alex řekne „napište číslo pokoje" a pak ho nikdy nedostane (nález 11. 10. 2026).
_ROOM_IN_MSG_RE = re.compile(
    r"(?:\b(?:pokoj|pokoji|pokoje|room|zimmer|chambre|habitaci[oó]n|camera|izba|pok[oó]j)\s*(?:č\.?|číslo|cislo|nr\.?|no\.?|number|#)?\s*"
    r"([0-9]{1,4}(?:[.\-/][0-9]{1,3})?[a-z]?)\b)|(?:^\s*#?([0-9]{1,4}(?:[.\-/][0-9]{1,3})?[a-z]?)\s*[.!]?\s*$)", re.I)

def _extract_room(message: str) -> str:
    """Pokoj z aktuální zprávy: buď za slovem pokoj/room/…, nebo zpráva, která je JEN číslem."""
    m = _ROOM_IN_MSG_RE.search((message or "").strip())
    if not m:
        return ""
    room = (m.group(1) or m.group(2) or "").strip()
    # holé číslo jako „2026" nebo rok/čas vynechat; pokoj má 1–4 číslice (+ volitelný oddělovač)
    return room if 1 <= len(room.replace(".", "").replace("-", "").replace("/", "")) <= 5 else ""

# Čas dne („do 18 hodin", „until 6 pm", „18:00") není počet nocí ani datum — před čtením čísel se vyřízne.
_EXT_TIME_RE = re.compile(r"\b\d{1,2}:\d{2}\b|\b\d{1,2}\s*(?:h|hod\w*|uhr|a\.?m\.?|p\.?m\.?|o'?clock)(?![\w])", re.IGNORECASE)
_EXT_MONTHS = [(r"jan\w*|ledn\w*", 1), (r"feb\w*|únor\w*|unor\w*", 2), (r"mar\w*|mär\w*|březn\w*|brezn\w*", 3),
               (r"apr\w*|dubn\w*", 4), (r"may|mai|květn\w*|kvetn\w*", 5), (r"jun\w*|červn\w*|cervn\w*", 6),
               (r"jul\w*|červenc\w*|cervenc\w*", 7), (r"aug\w*|srpn\w*", 8), (r"sep\w*|září|zari", 9),
               (r"oct\w*|okt\w*|říjn\w*|rijn\w*", 10), (r"nov\w*|listopad\w*", 11), (r"dec\w*|dez\w*|prosin\w*", 12)]
_EXT_UNTIL = r"(?:až do|do|until|till|til|through|to|bis zum|bis|jusqu'?au|hasta el|fino al)"
_EXT_NOT_NIGHTS = r"(?!\s*(?:more|extra|additional|night|noc|nacht|nächte|naechte|nuit|notte|notti|noche|dn[íiůu]|day|tag))"
# „do 18.", „až do 18. 10.", „until the 18th", „bis zum 18. Oktober", „to 18 October"
_EXT_UNTIL_DAY_RE = re.compile(
    r"\b(" + _EXT_UNTIL + r")\s+(?:the\s+)?(\d{1,2})(st|nd|rd|th)?\b\.?" + _EXT_NOT_NIGHTS +
    r"(?:\s*[./]\s*(\d{1,2})\b\.?|\s*(?:of\s+)?([a-zäéěířúůžčšá]{3,}))?", re.IGNORECASE)
# „until October 18", „till Oct 18th"
_EXT_UNTIL_MONTH_RE = re.compile(r"\b" + _EXT_UNTIL + r"\s+([a-zäéěířúůžčšá]{3,})\s+(\d{1,2})(?:st|nd|rd|th)?\b", re.IGNORECASE)
_EXT_ISO_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")

# „Can I stay until the 18th?" / „můžu zůstat do 18.?" — prodloužení řečené datem, bez slova „prodloužit"
_EXT_STAY_UNTIL_RE = re.compile(r"\bstay(?:ing)?\s+(?:here\s+)?(?:until|till|til|through)\b|\bz[ůu]sta(?:t|nu|neme)\s+(?:a[žz]\s+)?do\b|"
                                r"\bbleiben\s+bis\b|\brester\s+jusqu|\bquedar(?:me|nos)?\s+hasta\b|\brestare\s+fino\b", re.IGNORECASE)
# Překlepy a volnější formulace: „can i sty longer?" (snímek uživatele 13. 10. 2026) kartu nenabídlo
_EXT_LOOSE_RE = re.compile(r"\bst(?:a|ay|ya|y|ey|aay)\s+(?:a\s+(?:bit|little)\s+)?(?:longer|loner|longr|another|an extra|one more|more)\b|"
                           r"\blonger\s+stay\b|\b(?:one|another|extra|more|few)\s+(?:more\s+)?ni(?:ght|te|gth)s?\b|\bext[ea]?nd\b|"
                           r"\bz[ůu]sta(?:t|nu|neme)\s+(?:tu\s+|tady\s+)?(?:d[ée]le|d[ýy]l|je[šs]t[ěe])|\bprodlou[zž]|\bnoc\s+nav[íi]c\b|"
                           r"\bl[äa]nger\s+bleiben\b|\bbleiben\s+l[äa]nger\b", re.IGNORECASE)
_EXT_NIGHT_WORD_RE = re.compile(r"night|noc|nacht|nächt|nuit|nott[ei]|noche|ноч|ніч", re.IGNORECASE)

# Alexova starší odpověď, která nese údaje o pobytu (odjezd, příjezd, noci, prodloužení) — viz historie v chatu
_STAY_FACT_RE = re.compile(r"check.?out|check.?in|odjezd|odhl[áa][šs]|p[řr][íi]jezd|abreise|anreise|d[ée]part|arriv|salida|llegada|partenza|"
                           r"night|noc[ií]?\b|nacht|nächt|nuit|nott[ei]|noche|prodlou|predĺ|extend|extension|verläng|prolong", re.IGNORECASE)

# Alexova odpověď, která hned v úvodu mluví o prodloužení pobytu (záloha ke značce [[EXT]])
_REPLY_EXT_RE = re.compile(r"extend(?:ing)?\s+(?:your|the)\s+stay|stay\s+(?:a\s+\w+\s+)?longer|longer\s+stay|prodlou[žz]|z[ůu]stat\s+d[ée]le|"
                           r"verl[äa]nger|l[äa]nger\s+bleiben|prolong|quedar\w*\s+m[áa]s|rester\s+plus", re.IGNORECASE)

_RECEPTION_RE = re.compile(r"recep|front desk|rezeption|réception|recepción|ресепшен|рецепц", re.IGNORECASE)

def _drop_ext_reception(reply: str, actions: list) -> str:
    """Karta prodloužení s přepínačem nocí (zápis přímo do Apalea): věty, které hosta kvůli delšímu
    pobytu posílají na recepci, se z odpovědi vyřadí — počet nocí si host nastaví na kartě. Pokyn v promptu
    to nezaručil (snímek uživatele 14. 10. 2026). Recepce zůstává tam, kde je opravdu potřeba: stěhování,
    požadavek místo zápisu, host chtěl víc nocí, než karta nabízí."""
    ext = next((a for a in actions or [] if a.get("kind") == "extension"), None)
    if not ext or ext.get("mode") != "auto" or ext.get("room_move") or not (ext.get("options_token") or len(ext.get("options") or []) > 1) or ext.get("_wanted_more"):
        return reply
    out = []
    for para in reply.split("\n"):
        sents = re.split(r"(?<=[.!?])\s+", para)
        kept = [s for s in sents if not _RECEPTION_RE.search(s)]
        if sents and not kept and para.strip():
            continue   # celý odstavec byl jen o recepci
        out.append(" ".join(kept) if len(kept) != len(sents) else para)
    res = re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()
    return res or reply

def _ext_intent(msg: str) -> bool:
    """Chce host PRODLOUŽIT POBYT? Věta s časem dne a bez zmínky o noci („stay longer until 6 pm",
    „zůstat déle do 18 hodin") je pozdní odjezd, ne prodloužení — karta na další noc k ní nepatří."""
    m = msg or ""
    if not (_EXTENSION_INTENT_RE.search(m) or _EXT_STAY_UNTIL_RE.search(m) or _EXT_LOOSE_RE.search(m)):
        return False
    return not (_EXT_TIME_RE.search(m) and not _EXT_NIGHT_WORD_RE.search(m))

def _ext_month(word: str) -> int:
    w = (word or "").lower()
    return next((n for rx, n in _EXT_MONTHS if re.fullmatch(rx, w)), 0)

def _ext_until_date(low: str, departure: str):
    """Datum, DO kterého chce host zůstat („až do 18." → nový odjezd 18.). Vrací (počet přidaných
    nocí nebo 0, text bez nalezeného data). Bez měsíce se bere první takový den po odjezdu.
    Nález 11. 10. 2026: „until the 18th" se četlo jako 18 nocí."""
    from datetime import date
    try:
        dep = date.fromisoformat((departure or "")[:10])
    except ValueError:
        dep = None
    def _nights(day: int, month: int = 0, year: int = 0) -> int:
        if not dep:
            return 0
        try:
            if year:
                tgt = date(year, month, day)
            elif month:
                tgt = date(dep.year, month, day)
                if tgt <= dep:
                    tgt = date(dep.year + 1, month, day)
            else:
                tgt = date(dep.year, dep.month, day) if day > dep.day else \
                      date(dep.year + (dep.month == 12), dep.month % 12 + 1, day)
        except ValueError:
            return 0
        n = (tgt - dep).days
        return n if 1 <= n <= 60 else 0
    m = _EXT_ISO_RE.search(low)
    if m:
        return _nights(int(m.group(3)), int(m.group(2)), int(m.group(1))), low.replace(m.group(0), " ")
    m = _EXT_UNTIL_MONTH_RE.search(low)
    if m and _ext_month(m.group(1)):
        return _nights(int(m.group(2)), _ext_month(m.group(1))), low.replace(m.group(0), " ")
    m = _EXT_UNTIL_DAY_RE.search(low)
    if m:
        month = int(m.group(4)) if m.group(4) else _ext_month(m.group(5))
        # holé „to 3" je spíš počet („extend to 3 nights") — datum jen s řadovou příponou nebo měsícem
        if not (m.group(1).lower() == "to" and not m.group(3) and not month) and not (m.group(4) and not 1 <= month <= 12):
            return _nights(int(m.group(2)), month), low.replace(m.group(0), " ")
    return 0, low

def _ext_nights_wanted(msg: str, departure: str = "") -> int:
    """Kolik nocí chce host přidat — BEZ stropu 7 (ať jde říct „chtěl jste 10, v chatu jde 7").
    Pořadí: datum („až do 18.", potřebuje dnešní odjezd) > číslo > slovní číslovka > 1."""
    low = _EXT_TIME_RE.sub(" ", (msg or "").lower())
    n, low = _ext_until_date(low, departure)
    if n:
        return n
    m = re.search(r"\b(\d{1,2})\b", low)
    if m:
        return max(1, min(int(m.group(1)), 60))
    for w, v in _NIGHT_WORDS.items():
        if re.search(r"\b" + w + r"\b", low):
            return v
    return 1

def _nights_from_message(msg: str, departure: str = "") -> int:
    """Počet nocí z věty („2 more nights", „dvě noci", „až do 18."); výchozí 1, strop 7."""
    return min(_ext_nights_wanted(msg, departure), 7)

def _service_matches(message: str, svc: dict) -> bool:
    """Patří zpráva k této službě? Název služby může být v libovolném jazyce („Snídaně",
    „Breakfast", „Frühstück") — skupina synonym se pozná z názvu i ze zprávy nezávisle.
    message = aktuální zpráva + krátký kontext (poslední výměna), kvůli „mohu si JI objednat?"."""
    low = (message or "").lower()
    name = (svc.get("name") or "").lower()
    for key, syns in _SERVICE_SYNONYMS.items():
        group = [key] + syns
        if any(s in name for s in group) and any(s in low for s in group):
            return True
    toks = [t for t in re.split(r"[^a-z0-9äöüßáčďéěíňóřšťúůýž]+", name) if len(t) >= 4 and t not in ("room", "with", "from", "the")]
    return any(t in low for t in toks)

def _pick_service_dates(message: str, svc: dict, stay) -> list:
    """Dny, na které se služba objedná — VŽDY explicitně (bez `dates` by Apaleo zabookovalo
    celý pobyt). Výchozí: zítra (pokud je v nabídce), jinak první výchozí den; „dnes"/„zítra"/
    „každý den" z věty mají přednost."""
    from datetime import date, timedelta
    avail = [d["date"] for d in (svc.get("dates") or []) if d.get("date")]
    if not avail:
        return []
    today, tomorrow = date.today().isoformat(), (date.today() + timedelta(days=1)).isoformat()
    if _DAY_ALL_RE.search(message or ""):
        return [d for d in avail if d >= today] or avail[:1]
    if _DAY_TODAY_RE.search(message or "") and today in avail:
        return [today]
    if _DAY_TOMORROW_RE.search(message or "") and tomorrow in avail:
        return [tomorrow]
    if tomorrow in avail:
        return [tomorrow]
    fut = [d for d in avail if d >= today]
    return fut[:1] or avail[:1]

_EXT_OFFER_CACHE: dict = {}   # (hid, reservation_id, dnešní odjezd, noci) -> (platnost, nabídka|None)

async def _ext_offer_k(ph: dict, hid: str, stay, k: int):
    """Platná nabídka prodloužení o k nocí ve stejném typu pokoje, nebo None. Krátká cache (3 min):
    přepínač nocí ji čte hned po odpovědi Alexe znovu. Klíč nese dnešní odjezd, takže po zápisu
    prodloužení (jiný odjezd) se nikdy nepoužije stará nabídka. Potvrzení čte Apaleo vždy čerstvě."""
    import time as _t
    key = (hid, getattr(stay, "reservation_id", "") or "", (getattr(stay, "departure", "") or "")[:10], int(k))
    c = _EXT_OFFER_CACHE.get(key)
    if c and c[0] > _t.time():
        return c[1]
    offs = await pms_layer.apaleo_reservation_extension_offers(ph, stay, k) or []
    o = next((x for x in offs if not x.get("validation")), None)
    _EXT_OFFER_CACHE[key] = (_t.time() + 180, o)
    if len(_EXT_OFFER_CACHE) > 2000:
        for _k in [kk for kk, v in _EXT_OFFER_CACHE.items() if v[0] <= _t.time()]:
            _EXT_OFFER_CACHE.pop(_k, None)
    return o

async def _ext_detail(ph: dict, stay, o: dict):
    """Řádek pod nadpisem karty: sazba · typ pokoje · + městská taxa · + poplatky za přidané noci.
    Vrací (detail, poplatky): poplatky = seznam, [] = žádné, None = nepodařilo se spočítat."""
    d = (f"{o['rate_plan']} · {o['unit_group']}"
         + (f" · + {o.get('city_tax_name') or 'City tax'} {o['new_city_tax']:g} {o['currency']}" if o.get("new_city_tax") else ""))
    fees = []
    if o.get("fees"):
        # Poplatky nabídka uvádí za celý pobyt → část za přidané noci = rozdíl proti nabídce beze změny
        try:
            fees = await pms_layer.apaleo_extension_fee_delta(ph, stay, o)
        except Exception as e:
            fees = None
            logging.warning("Poplatky k prodloužení se nepodařilo spočítat: %s", e)
        if fees:
            d += " · + " + ", ".join(f"{f['name']} {f['amount']:g} {f['currency']}" for f in fees)
    return d, fees

def _ext_variant(base: dict, o: dict, detail: str) -> dict:
    """Varianta karty prodloužení pro jiný počet nocí (bez id — podepisuje volající)."""
    k = int(o["new_nights"])
    v = {**base, "title": f"+{k} night(s) → {o['departure'][:10]}", "nights": k, "new_nights": k,
         "departure": o["departure"], "price": round(o["new_total"], 2), "detail": detail,
         "rate_plan_id": o.get("rate_plan_id", ""), "unit_group_id": o.get("unit_group_id", "")}
    for x in ("id", "options", "options_token", "room_move", "_wanted_more"):
        v.pop(x, None)
    return v

async def _build_order_proposals(h: dict, hid: str, stay, message: str, settings: dict, db: dict, room: str = "", context: str = "",
                                 force_ext: bool = False):
    """Vrátí (akce pro klienta, blok do promptu). Akce = konkrétní, naceněné návrhy; nic se
    nezapisuje. Každá dostane token do _ORDER_PROPOSALS.
    Dvě cesty: (1) ověřený pobyt z Apalea → služby z allowlistu + prodloužení (zápis nebo
    požadavek); (2) bez PMS / bez propojeného pobytu → vlastní položky hotelu
    (pms_write_items) jako POŽADAVEK recepci — potřebuje jen číslo pokoje (rozhodnutí č. 5)."""
    import secrets, time as _t
    wr = _write_settings(h)
    if not (wr["pms_write_services"] or wr["pms_write_extension"]):
        return [], ""
    rid = getattr(stay, "reservation_id", "") or "" if stay else ""
    actions, lines = [], []
    room = (room or (getattr(stay, "room", "") if stay else "") or "").strip()
    # ── (2) bez rezervace: vlastní položky hotelu → požadavek recepci ──
    if not rid:
        items = wr["pms_write_items"] if wr["pms_write_services"] else []
        # Prodej ve chvíli dotazu (rozhodnutí č. 1, potvrzeno uživatelem 11. 10.): karta se ukáže,
        # jakmile se dotaz TÝKÁ objednatelné položky („Máte masáž?" → ano + tlačítko). Výslovný
        # záměr objednat (wants) rozhoduje jen o tom, co dělat bez známého pokoje.
        wants = bool(_ORDER_WORDS_RE.search(message or "") or _DAY_TODAY_RE.search(message or "")
                     or _DAY_TOMORROW_RE.search(message or "") or _DAY_ALL_RE.search(message or ""))
        # Nejdřív jen aktuální zpráva; kontext poslední výměny až když zpráva sama žádnou
        # položku nejmenuje („mohu si JI objednat?"). Jinak se po odmítnuté snídani vracela
        # snídaně i k dotazu na masáž (nález uživatele 11. 10.).
        ext = wr["pms_write_extension"] and (force_ext or _ext_intent(message))
        # Kontext jen u odkazující věty s chutí objednat („mohu si JI objednat?"); u dotazu na
        # prodloužení se snídaně z předchozí výměny nevrací (nález uživatele 11. 10., snímek).
        hit = [it for it in items if _service_matches(message or "", it)] or \
              ([it for it in items if _service_matches((message or "") + "\n" + (context or ""), it)] if (wants and not ext) else [])
        if not (hit or ext):
            return [], ""
        # Bez známého pokoje se karta ukáže TAKY — s polem „Číslo pokoje" přímo na ní (need_room).
        # Dřív se Alex jen doptával textem, takže tentýž dotaz dal na zařízení s uloženým pokojem
        # kartu a na jiném (mobil) jen větu „napište mi číslo pokoje" (nález uživatele 29. 11. 2026).
        need_room = not room
        _room_line = (f"\nPokoj hosta: {room}." if room else
                      "\nČíslo pokoje hosta NEZNÁŠ — vyplní ho sám do pole přímo na kartě pod tvou odpovědí. "
                      "NEPTEJ se na číslo pokoje a nežádej, aby ti ho psal do chatu.")
        from datetime import date, timedelta
        tomorrow = (date.today() + timedelta(days=1)).isoformat()
        day = date.today().isoformat() if _DAY_TODAY_RE.search(message or "") else tomorrow
        if hit and _CANCEL_INTENT_RE.search(message or ""):
            # Hotel bez PMS nemá, co odebrat — zrušení jde recepci jako požadavek (stejná cesta jako objednávka)
            for it in hit[:2]:
                act = {"kind": "item", "service_id": it["id"], "title": it["name"], "cancel": True, "dates": [], "count": 1,
                       "price": None, "currency": "", "mode": "request", "can_count": False, "can_nights": False, "time_hint": False,
                       "detail": "cancel", "need_room": need_room}
                act["id"] = _sign_proposal({**act, "hid": hid, "reservation_id": "", "room": room})
                actions.append(act)
                lines.append(f"- ZRUŠENÍ: {it['name']} — potvrzením odejde recepci požadavek na zrušení, odpověď přijde hostovi do chatu")
            block = ("ZRUŠENÍ OBJEDNÁVKY — pod tvou odpovědí se hostovi zobrazí TLAČÍTKO 'Zrušit' pro:\n" + "\n".join(lines) +
                     _room_line + " Řekni, že zrušení potvrdí tlačítkem a recepce ho vyřídí; sám nic nerušíš. " + _ORDER_TONE)
            return actions, block
        for it in hit[:2]:
            q = _item_qty(it)
            # Popisek jednotky pro Alexe se řídí tím, co ukazuje karta (snídaně „za osobu a noc" = per day)
            unit_lbl = {"person_day": "per person per day", "person": "per person per night", "room": "per room per night",
                        "flat": "once per stay", "person_once": "per person"}.get(it["unit"], "")
            if q["qty_label"] == "days":
                unit_lbl = unit_lbl.replace("per night", "per day")
            _is_parking = _is_parking_item(it.get("name"))
            if _is_parking and it["unit"] == "room":
                unit_lbl = _PARKING_UNIT_LBL
            _pr = f"{it['price']:g}" if isinstance(it["price"], float) else str(it["price"])
            price_txt = f"{_pr} {it['currency']}".strip() + (f" {unit_lbl}" if unit_lbl else "")
            act = {"kind": "item", "service_id": it["id"], "title": it["name"], "dates": [day], "count": 1,
                   "price": it["price"], "currency": it["currency"], "mode": "request",
                   "unit_price": float(it["price"]), "days": 1, "unit": it["unit"], "start": day, "nights": 1,
                   # karta podle typu položky (viz _item_qty): snídaně = osoby × dny, parkování = noci, masáž = osoby + čas
                   "can_count": q["can_count"], "can_nights": q["can_nights"], "qty_label": q["qty_label"], "time_hint": q["time_hint"],
                   "detail": f"1× · {day}", "need_room": need_room}
            act["id"] = _sign_proposal({**act, "hid": hid, "reservation_id": "", "room": room})
            if _is_parking:
                # název místa pod titulkem karty (jen k zobrazení, není součástí podepsané nabídky)
                act["place"] = parking.order_place(h, it.get("name"), it.get("price"))
            actions.append(act)
            lines.append(f"- {it['name']}: PLATNÁ CENA {price_txt} (tuto cenu řekni hostovi; pokud profil hotelu uvádí u této "
                         f"položky jinou částku, je zastaralá a NESMÍŠ ji použít), den {pms_layer.date_wd(day)} — potvrzením odejde požadavek recepci, "
                         f"která ho vyřídí; odpověď recepce host dostane do chatu; zrušit v chatu jde do {int(wr.get('pms_write_cancel_hour') or 20)}:00 dne před službou")
            if _is_parking and parking.order_note(h) and parking.order_note(h) not in lines:
                lines.append(parking.order_note(h))
        if ext:
            n = _nights_from_message(message)
            # Titulek i popis si přeloží appka hosta (title_key); počet nocí host upraví na kartě.
            act = {"kind": "item", "service_id": "extension", "title": f"Stay extension +{n} night(s)", "title_key": "extension",
                   "dates": [], "count": n, "nights": n, "can_nights": True, "qty_label": "nights", "can_count": False,
                   "price": None, "currency": "", "mode": "request", "detail": "reception will confirm availability and price",
                   "need_room": need_room}
            act["id"] = _sign_proposal({**act, "hid": hid, "reservation_id": "", "room": room})
            actions.append(act)
            lines.append(f"- Prodloužení pobytu o {n} noc/nocí — cenu a dostupnost potvrdí recepce, potvrzením odejde požadavek, "
                         "odpověď přijde hostovi do chatu")
        block = ("OBJEDNÁNÍ V CHATU — VÝJIMKA z pravidla 'nic neobjednávej': pod tvou odpovědí se hostovi zobrazí "
                 "TLAČÍTKO, kterým může poslat recepci požadavek na:\n" + "\n".join(lines) +
                 _room_line + "\n"
                 # Snímek 11. 10.: Alex řekl „garáž za 600 Kč za noc" z profilu, karta pod tím měla 300 CZK.
                 "CENY: cena u položky výše je ZÁVAZNÁ a shoduje se s kartou pod tvou odpovědí — uváděj ji; "
                 "pokud profil hotelu uvádí jinou částku, tu NEPOUŽÍVEJ.\n" + _ORDER_TONE)
        return actions, block
    # ── (1) ověřený pobyt z Apalea ──
    has_scope = _apaleo_has_write_scope(h, db)
    base_mode = wr["pms_write_mode"] if has_scope else "request"   # bez scope jde jen požadavek recepci
    _ph = _pms_hotel_ctx(h, settings, db)
    cur = ""
    # 0) ZRUŠENÍ už objednané služby („can I cancel the breakfast?") — nabídne se jen to, co na rezervaci je.
    #    Apaleo odebere službu celou (všechny dny); potvrzení hosta tlačítkem, zápis přes apaleo_remove_service.
    if wr["pms_write_services"] and _CANCEL_INTENT_RE.search(message or ""):
        booked = await pms_layer.apaleo_booked_services(_ph, stay) or []
        booked = [b for b in booked if b.get("service_id") and not all(d.get("mandatory") for d in (b.get("dates") or []))]
        hits = [b for b in booked if _service_matches(message or "", b)] or (booked if len(booked) == 1 else [])
        for bsvc in hits[:2]:
            dts = [d["date"] for d in (bsvc.get("dates") or []) if d.get("date")]
            total = float(bsvc.get("total") or 0)
            allowed, dl = _cancel_allowed(h, dts, wr.get("pms_write_cancel_hour"))
            if allowed:
                act = {"kind": "cancel", "service_id": bsvc["service_id"], "title": bsvc["name"], "dates": dts,
                       "count": max([int(d.get("count") or 1) for d in (bsvc.get("dates") or [])] or [1]),
                       "price": round(total, 2), "currency": bsvc.get("currency") or "", "mode": "auto",
                       "detail": ", ".join(dts)}
                act["id"] = _sign_proposal({**act, "hid": hid, "reservation_id": rid, "room": getattr(stay, "room", "")})
                actions.append(act)
                lines.append(f"- ZRUŠIT {bsvc['name']}: objednáno NA DEN {', '.join(pms_layer.date_wd(x) for x in dts)} (to je datum služby, ne příjezd), "
                             f"{total:g} {bsvc.get('currency') or ''} — potvrzením se služba odebere z rezervace i z účtu pokoje"
                             + (f"; zrušení v chatu je možné do {dl}" if dl else ""))
            else:
                # Po termínu: v chatu už ne — jen požadavek recepci (ta rozhodne)
                act = {"kind": "item", "service_id": bsvc["service_id"], "title": bsvc["name"], "cancel": True, "dates": dts,
                       "count": 1, "price": None, "currency": "", "mode": "request", "can_count": False, "can_nights": False,
                       "time_hint": False, "detail": "cancel", "late": True}
                act["id"] = _sign_proposal({**act, "hid": hid, "reservation_id": rid, "room": getattr(stay, "room", "")})
                actions.append(act)
                lines.append(f"- {bsvc['name']} ({', '.join(pms_layer.date_wd(x) for x in dts)}): lhůta pro zrušení v chatu (do {dl}) už UPLYNULA — "
                             "tlačítkem odejde jen žádost recepci, která rozhodne; neslibuj vrácení peněz")
        if actions:
            block = ("ZRUŠENÍ OBJEDNÁVKY — pod tvou odpovědí se hostovi zobrazí TLAČÍTKO 'Zrušit' pro:\n" + "\n".join(lines) +
                     "\nŘekni, co má na rezervaci, do kdy jde zrušit v chatu, a že zrušení potvrdí tlačítkem; nic nezrušuj slovy sám. " + _ORDER_TONE)
            return actions, block
        if not hits:
            return [], ("ZRUŠENÍ: host chce něco zrušit, ale na jeho rezervaci v Apaleu teď není žádná objednaná služba, kterou by šlo "
                        "zrušit. Řekni mu to. NETVRĎ, že hotel službu nenabízí — nabízí; jen ji nemá objednanou. Pokud ji chce "
                        "naopak objednat, ať to napíše.")
    # a) služby z allowlistu (nabídky se čtou i s prázdným allowlistem — portál z nich
    #    staví seznam zaškrtávátek přes pms_services_seen; nabídnout se smí jen povolené)
    if wr["pms_write_services"]:
        ck = (hid, rid)
        c = _svc_offers_cache.get(ck)
        if c and c["expires"] > _t.time():
            offers = c["data"]
        else:
            offers = await pms_layer.apaleo_reservation_service_offers(_ph, stay) or []
            _svc_offers_cache[ck] = {"data": offers, "expires": _t.time() + 600}
            try:
                seen = dict(h.get("pms_services_seen") or {})
                new = {o["service_id"]: {"name": o["name"], "unit_price": o.get("unit_price"), "currency": o.get("currency"),
                                         "pricing_unit": o.get("pricing_unit")} for o in offers if o.get("service_id")}
                if any(k not in seen or seen[k].get("name") != v["name"] for k, v in new.items()):
                    seen.update(new)
                    _db = db_load()
                    if hid in _db.get("hotels", {}):
                        _db["hotels"][hid]["pms_services_seen"] = seen
                        db_save(_db)
                    h["pms_services_seen"] = seen
            except Exception as e:
                logging.warning("pms_services_seen se neuložilo: %s", e)
        allowed = [o for o in offers if o["service_id"] in wr["pms_write_allowlist"] and not o.get("validation")]
        # Prodej ve chvíli dotazu (rozhodnutí č. 1, potvrzeno uživatelem 11. 10.): karta se ukáže,
        # jakmile se dotaz týká povolené služby — i u „What time is breakfast?". Host nic
        # neobjedná, dokud neklepne; tlačítko je nabídka, ne nátlak.
        # Nejdřív jen aktuální zpráva; kontext (poslední výměna) až když zpráva sama službu nejmenuje.
        _wants = bool(_ORDER_WORDS_RE.search(message or ""))
        _is_ext = bool(force_ext or _ext_intent(message))
        matched = [o for o in allowed if _service_matches(message or "", o)] or \
                  ([o for o in allowed if _service_matches((message or "") + "\n" + (context or ""), o)] if (_wants and not _is_ext) else [])
        for o in matched:
            dates = _pick_service_dates(message, o, stay)
            if not dates:
                continue
            per_person = o.get("pricing_unit") == "Person"
            count = max(1, int(getattr(stay, "adults", 1) or 1)) if per_person else 1
            unit = o.get("unit_price")
            if unit is None:
                continue
            # Strop počtu = dostupné kusy v Apaleu (availableCount), výchozí = dospělí v rezervaci — nad kapacitu by
            # Apaleo vrátilo 422 (rešerše 11. 10. 2026: Apaleo nemá finanční limit, jen dostupnost služby)
            _avail = o.get("available_count")
            max_count = max(1, min(10, int(_avail))) if isinstance(_avail, (int, float)) else 10
            count = min(count, max_count)
            total = round(float(unit) * count * len(dates), 2)
            cur = o.get("currency") or cur
            mode = base_mode   # cenový strop zrušen (11. 10. 2026) — rozhoduje jen režim hotelu a scope
            act = {"kind": "service", "service_id": o["service_id"], "title": o["name"],
                   "dates": dates, "count": count, "price": total, "currency": cur, "mode": mode,
                   "unit_price": float(unit), "days": len(dates), "can_count": per_person, "max_count": max_count,
                   "detail": f"{count}× · {', '.join(dates)}"}
            act["id"] = _sign_proposal({**act, "hid": hid, "reservation_id": rid, "room": getattr(stay, "room", "")})
            if _is_parking_item(o.get("name")):
                act["place"] = parking.order_place(h, o.get("name"), unit)
            actions.append(act)
            _meal = any(w in (o.get("name") or "").lower() for w in _MEAL_WORDS)
            _unit_lbl = ("per person per day" if (per_person and _meal) else "per person per night" if per_person else
                         "per room per day" if _meal else "per room per night")
            _is_parking = _is_parking_item(o.get("name"))
            if _is_parking and not per_person:
                _unit_lbl = _PARKING_UNIT_LBL
            lines.append(f"- {o['name']}: {count}× {', '.join(pms_layer.date_wd(x) for x in dates)} (den v týdnu říkej přesně takto) = {total:g} {cur} (PLATNÁ CENA {float(unit):g} {cur} {_unit_lbl}; "
                         "říkej ji přesně takto, bez desetinné nuly)"
                         + (" (potvrzením se připíše na účet pokoje)" if mode == "auto" else " (potvrzením odejde požadavek recepci, která ho vyřídí)"))
            if _is_parking and parking.order_note(h) and parking.order_note(h) not in lines:
                lines.append(parking.order_note(h))
            if len(actions) >= 2:
                break
    # b) prodloužení pobytu — po potvrzení hostem se zapíše rovnou do rezervace (amend), stejně jako služby
    #    (uživatel 11. 10. 2026: „zrušme tedy ten limit a kód emailem"). Jen ve stejném typu pokoje
    #    (_norm_stay_offers dává jiný typ do validation → nenabídne se).
    if wr["pms_write_extension"] and (force_ext or _ext_intent(message)):
        wanted = _ext_nights_wanted(message, getattr(stay, "departure", "") or "")
        n = min(wanted, 7)
        # Smí se u téhle rezervace vůbec měnit odjezd? (Apaleo akce AmendDeparture — zakázaná např. při
        # zavřeném účtu.) Když ne, karta se nenabízí a host jde na recepci; amend by skončil 422.
        # Rychlost (uživatel 14. 10. 2026: „odezva je několik sekund"): kontrola AmendDeparture, nabídky pro
        # 1–7 nocí a kontrola volného pokoje běží SOUBĚŽNĚ, ne za sebou. Pokoj se ověřuje pro odjezd po chtěném
        # počtu nocí; vyjde-li nakonec jiná varianta, ověří se znovu. Nejvýš 5 dotazů naráz (dev účet Apalea
        # má limit 5 dotazů za vteřinu, na 429 se čeká podle Retry-After).
        _sem = asyncio.Semaphore(5)
        async def _guard(coro, what):
            async with _sem:
                try:
                    return await coro
                except Exception as e:
                    logging.warning("Prodloužení — %s selhalo: %s", what, e)
                    return None
        _dep_iso = getattr(stay, "departure_iso", "") or ""
        _guess_to = ""
        try:
            from datetime import date as _date, timedelta as _td
            if _dep_iso[:10]:
                _guess_to = (_date.fromisoformat(_dep_iso[:10]) + _td(days=n)).isoformat() + _dep_iso[10:]
        except ValueError:
            _guess_to = ""
        _res = await asyncio.gather(
            _guard(pms_layer.apaleo_extension_precheck(_ph, stay), "kontrola AmendDeparture"),
            _guard(pms_layer.apaleo_free_units_for_extension(_ph, stay, _guess_to), "kontrola pokoje") if _guess_to else asyncio.sleep(0),
            _guard(_ext_offer_k(_ph, hid, stay, n), f"nabídka {n} nocí"))
        _pre, _free_guess, best = _res
        # Porovnává se s pokojem POSLEDNÍ noci (host už mohl být přestěhovaný), ne s pokojem, kde začínal
        _last_unit = ((_pre or {}).get("last_unit") or getattr(stay, "room", "") or "").strip()
        _room_free_guess = (_last_unit.lower() in _free_guess) if (_free_guess is not None and _last_unit) else None
        if _pre and _pre.get("allowed") is False:
            logging.warning("Guest extension hotel=%s res=%s: AmendDeparture není povoleno (%s)", hid, rid, ", ".join(_pre.get("reasons") or []))
            if actions:
                block = ("OBJEDNÁNÍ V CHATU — VÝJIMKA z pravidla 'nic neobjednávej': pod tvou odpovědí se hostovi zobrazí "
                         "TLAČÍTKO K POTVRZENÍ pro tyto položky:\n" + "\n".join(lines) + "\n" + _ORDER_TONE)
                return actions, block
            return [], ("PRODLOUŽENÍ V CHATU: u této rezervace teď hotelový systém změnu odjezdu nedovoluje → žádné tlačítko "
                        "se nezobrazí. Řekni hostovi, že prodloužení v chatu zařídit nejde, a odkaž ho na recepci. "
                        "Neuváděj cenu ani dostupnost jako jistou.")
        if not best and n > 1:
            # Chtěný počet nocí ve stejném typu pokoje volný není → nejdelší kratší (nález 11. 10. 2026: chtěl 5,
            # volné 3 → žádná karta). Kratší varianty souběžně.
            _short = await asyncio.gather(*[_guard(_ext_offer_k(_ph, hid, stay, k), f"nabídka {k} nocí") for k in range(1, n)])
            best = next((o for o in reversed(_short) if o), None)
        # Rezervace ze skupinového bloku: Apaleo při změně cenu VŽDY přepočítá podle bloku (swagger amend:
        # „prices … will be re-quoted … reservation is part of a block"), cena z karty tedy není zaručená
        # → jen požadavek recepci, žádný přímý zápis.
        ext_mode = "request" if (_pre and _pre.get("block")) else base_mode
        if not best and not actions:
            return [], (f"PRODLOUŽENÍ V CHATU: host chce prodloužit o {wanted} noc/nocí, ale ve STEJNÉM typu pokoje teď není volná "
                        "ani jedna další noc → žádné tlačítko se nezobrazí. Řekni to hostovi na rovinu a odkaž ho na recepci "
                        "(může nabídnout jiný typ pokoje). Neslibuj prodloužení v chatu.")
        if best:
            _detail, _fees = await _ext_detail(_ph, stay, best)
            act = {"kind": "extension", "title": f"+{best['new_nights']} night(s) → {best['departure'][:10]}", "title_key": "extension",
                   "nights": best["new_nights"], "departure": best["departure"], "new_nights": best["new_nights"], "price": round(best["new_total"], 2),
                   "currency": best["currency"], "mode": ext_mode,
                   # městská taxa a poplatky za přidané noci se účtují navíc → host je vidí na kartě hned pod cenou
                   "detail": _detail,
                   "rate_plan_id": best.get("rate_plan_id", ""), "unit_group_id": best.get("unit_group_id", "")}
            # Time slices do tokenu nejdou: při potvrzení se nabídka načte z Apalea znovu (čerstvá cena a dostupnost)
            # a zapíše se jen tehdy, když sedí odjezd, typ pokoje a cena nepřesáhne to, co host viděl.
            _cur_dep = (getattr(stay, "departure", "") or "")[:10]
            _ext_line_idx = len(lines)
            lines.append(f"- Prodloužení o {best['new_nights']} noc/nocí: DNEŠNÍ odjezd je {pms_layer.date_wd(_cur_dep)}, PŘIDANÉ noci "
                         f"od {pms_layer.date_wd(_cur_dep)} do {pms_layer.date_wd(best['departure'])} (nový odjezd "
                         f"{pms_layer.date_wd(best['departure'])}; uváděj PŘESNĚ tato data a dny v týdnu — data z dřívějších zpráv "
                         "konverzace jsou zastaralá; mluv jen o přidaných nocích, ne o celém pobytu) ve stejném typu pokoje "
                         f"({best['unit_group']}, sazba {best['rate_plan']}): {round(best['new_total'], 2):g} {best['currency']} "
                         "(PLATNÁ CENA, říkej ji přesně takto, bez desetinné nuly)"
                         + (" (potvrzením se prodloužení hned zapíše do rezervace a připíše na účet pokoje)" if ext_mode == "auto"
                            else " (potvrzením odejde požadavek recepci, která ho potvrdí)"))
            if best.get("new_city_tax"):
                lines.append(f"  NAVÍC k této ceně se za přidané noci připíše {best.get('city_tax_name') or 'městská taxa'}: "
                             f"{best['new_city_tax']:g} {best['currency']} (není v ceně; řekni to hostovi spolu s cenou, částky nesčítej).")
            if best.get("fees"):
                if _fees:
                    _ftxt = ", ".join(f"{f['name']} {f['amount']:g} {f['currency']}" for f in _fees)
                    lines.append(f"  NAVÍC k této ceně se za přidané noci připíše poplatek: {_ftxt} (není v ceně; řekni to hostovi "
                                 "spolu s cenou, částky nesčítej).")
                elif _fees is None:
                    lines.append(f"  Hotel k pobytu účtuje i poplatek: {', '.join(best['fee_names'])}. Jeho výši za přidané noci se "
                                 "nepodařilo zjistit — řekni, že se může připsat navíc k uvedené ceně.")
            # podpis až teď — detail už nese taxu i poplatky (jde i do požadavku a mailu recepci)
            act["id"] = _sign_proposal({**act, "hid": hid, "reservation_id": rid, "room": getattr(stay, "room", "")})
            actions.append(act)
            # Přepínač počtu nocí: varianty 1–7 nocí se NEnačítají před odpovědí (7 dotazů do Apalea navíc,
            # uživatel 14. 10. 2026: „odezva je několik sekund"). Karta dostane token a varianty si dočte
            # sama hned po zobrazení (/api/guest/extension-options); každá má vlastní podepsaný token.
            act["options_token"] = _sign_proposal({"kind": "ext_opts", "hid": hid, "reservation_id": rid,
                                                   "room": getattr(stay, "room", ""), "base": _ext_variant(act, best, act["detail"])})
            if wanted > 7:
                act["_wanted_more"] = True   # chce víc, než karta nabízí → zmínka o recepci v odpovědi zůstává
            lines[_ext_line_idx] += (" — POZOR: na kartě si host sám zvolí počet nocí (až 7), NIKDY neříkej, že kvůli "
                                     "více nocím má kontaktovat recepci")
            lines.append("  Host si může počet nocí na kartě ZMĚNIT, cena se na kartě přepočítá — zmiň to jednou krátkou větou. "
                         "Ceny jiných variant neznáš, neuváděj ani nepočítej; cenu výše NIKDY nepodávej jako cenu „za noc“ / „za "
                         "každou další noc“ (ceny nocí se liší, víc nocí nestojí násobek). Kvůli více nocím do 7 NEODKAZUJ na "
                         "recepci — tu zmiň jen pro prodloužení delší než 7 nocí.")
            # Typ pokoje volný, ale KONKRÉTNÍ pokoj hosta na přidané noci obsazený → Apaleo by přiřadilo jiný
            # (stěhování). Host to má vědět PŘED potvrzením, ne až po něm.
            _room_free = _room_free_guess if (_guess_to and _guess_to[:10] == best["departure"][:10]) else None
            if _room_free is None:
                try:
                    _room_free = await pms_layer.apaleo_room_free_for_extension(_ph, stay, best["departure"], unit=_last_unit)
                except Exception as e:
                    _room_free = None
                    logging.warning("Kontrola volného pokoje pro prodloužení selhala: %s", e)
            if _room_free is False:
                act["room_move"] = True
                lines.append("  STĚHOVÁNÍ: hostův současný pokoj je na přidané noci OBSAZENÝ — na ty noci dostane jiný pokoj "
                             "stejného typu a bude se muset přestěhovat. Řekni mu to výslovně JEŠTĚ PŘED potvrzením "
                             "(stejný typ pokoje, stejná cena, přestěhování domluví recepce). Neslibuj, že zůstane ve svém pokoji.")
            if best["new_nights"] < wanted:
                lines.append(f"  POZOR: host chtěl {wanted} noc/nocí, tlačítko je jen na {best['new_nights']} — "
                             + ("v chatu jde prodloužit nejvýš o 7 nocí" if best["new_nights"] == 7 else
                                "víc nocí ve stejném typu pokoje volných není")
                             + ". Řekni to hned na začátku odpovědi, nabídni tuto kratší variantu a pro delší pobyt odkaž na recepci. "
                               "Pokud blok PRODLOUŽENÍ POBYTU uvádí delší termín nebo jinou cenu, NEPOUŽÍVEJ ho — platí tento řádek.")
    if not actions:
        return [], ""
    block = ("OBJEDNÁNÍ V CHATU — VÝJIMKA z pravidla 'nic neobjednávej': pod tvou odpovědí se hostovi zobrazí "
             "TLAČÍTKO K POTVRZENÍ pro tyto položky:\n" + "\n".join(lines) + "\n" + _ORDER_TONE)
    return actions, block

class ExtOptionsRequest(BaseModel):
    hotel_id: str
    token: str
    device_id: Optional[str] = None

@app.post("/api/guest/extension-options")
async def guest_extension_options(req: ExtOptionsRequest, request: Request):
    """Varianty prodloužení o 1–7 nocí pro přepínač na kartě. Karta si je dočte hned po zobrazení,
    aby Alex nemusel před odpovědí čekat na 7 nabídek z Apalea. Nic nezapisuje; každá varianta
    má vlastní podepsaný token pro /api/guest/order (tam se nabídka stejně načte znovu)."""
    if not _rate_limit_ok("extopt:" + _client_ip(request), max_hits=30):
        raise HTTPException(429, "Příliš mnoho požadavků.")
    p = _load_proposal(req.token, consume=False)
    if not p or p.get("kind") != "ext_opts" or not isinstance(p.get("base"), dict):
        return {"status": "expired", "options": []}
    db = db_load()
    hid = p.get("hid", "")
    h = db.get("hotels", {}).get(hid)
    if not h or not h.get("pms_write_extension"):
        return {"status": "expired", "options": []}
    settings = db_get_settings()
    stay = await _fetch_stay_for_hotel(h, hid, p.get("room", ""), settings)
    if not stay or (getattr(stay, "reservation_id", "") or "") != p.get("reservation_id"):
        return {"status": "expired", "options": []}
    ph = _pms_hotel_ctx(h, settings, db)
    sem = asyncio.Semaphore(5)   # dev účet Apalea: 5 dotazů za vteřinu
    async def _one(k):
        async with sem:
            try:
                return await _ext_offer_k(ph, hid, stay, k)
            except Exception as e:
                logging.warning("Varianta prodloužení o %d nocí selhala: %s", k, e)
                return None
    offs = await asyncio.gather(*[_one(k) for k in range(1, 8)])
    opts = []
    for o in offs:
        if not o:
            continue
        d, _ = await _ext_detail(ph, stay, o)
        v = _ext_variant(p["base"], o, d)
        opts.append({"nights": v["nights"], "departure": v["departure"], "price": v["price"], "detail": d,
                     "id": _sign_proposal({**v, "hid": hid, "reservation_id": p["reservation_id"], "room": p.get("room", "")})})
    _persist_rotated_refresh_token(hid, ph)
    return {"status": "ok", "options": opts}

class GuestOrderRequest(BaseModel):
    hotel_id: str
    action_id: str
    device_id: Optional[str] = None
    language: Optional[str] = "en"
    count: Optional[int] = None      # počet osob z karty (jen u položek „za osobu"); 1–10
    nights: Optional[int] = None     # počet dní/nocí z karty (násobitel; u prodloužení počet nocí); 1–14
    start: Optional[str] = None      # první den YYYY-MM-DD (položky hotelu bez PMS)
    note: Optional[str] = None       # preferovaný čas / poznámka pro recepci (≤200 znaků)
    room: Optional[str] = None       # číslo pokoje vyplněné na kartě (jen u nabídky bez známého pokoje)

_ORDER_MSG = {
    "booked":    {"en": "✅ Done — {title} is booked and will be charged to your room account (settled at check-out).",
                  "cs": "✅ Hotovo — {title} je objednáno a připíše se na účet vašeho pokoje (vyrovná se při odjezdu).",
                  "sk": "✅ Hotovo — {title} je objednané a pripíše sa na účet vašej izby (vyrovná sa pri odchode).",
                  "de": "✅ Erledigt — {title} ist gebucht und wird Ihrem Zimmerkonto belastet (Abrechnung beim Check-out)."},
    # Dovětek k „booked" u prodloužení, když je hostův pokoj na přidané noci obsazený (Apaleo přiřadí jiný)
    "room_move": {"en": " Please note: your current room is taken for the added nights, so you will move to another room of the same type — reception will arrange it with you.",
                  "cs": " Upozornění: váš současný pokoj je na přidané noci obsazený, přestěhujete se proto do jiného pokoje stejného typu — recepce se s vámi domluví.",
                  "sk": " Upozornenie: vaša súčasná izba je na pridané noci obsadená, presťahujete sa preto do inej izby rovnakého typu — recepcia sa s vami dohodne.",
                  "de": " Bitte beachten: Ihr jetziges Zimmer ist für die zusätzlichen Nächte belegt, Sie ziehen daher in ein anderes Zimmer derselben Kategorie um — die Rezeption stimmt das mit Ihnen ab."},
    # Potvrzení recepce chodí hostovi SEM do chatu (tlačítka v e-mailu recepci, uživatel 11. 10.:
    # „jak mu to recepce potvrdí?") — proto žádné „co nevidět", ale „napíšu vám sem".
    # Název položky je vždy ZA dvojtečkou — v češtině/slovenštině se nedá skloňovat („jakmile Snídaně potvrdí").
    "requested": {"en": "📨 Sent to reception: {title}. I'll let you know here as soon as they confirm it.",
                  "cs": "📨 Odesláno na recepci: {title}. Jakmile to recepce vyřídí, napíšu vám sem do chatu.",
                  "sk": "📨 Odoslané na recepciu: {title}. Hneď ako to recepcia vybaví, napíšem vám sem do chatu.",
                  "de": "📨 An die Rezeption gesendet: {title}. Sobald sie es bestätigt, melde ich mich hier."},
    "confirmed": {"en": "✅ Reception has confirmed: {title}.", "cs": "✅ Recepce potvrdila: {title}.",
                  "sk": "✅ Recepcia potvrdila: {title}.", "de": "✅ Die Rezeption hat bestätigt: {title}."},
    "declined":  {"en": "❌ Unfortunately reception can't arrange this: {title}.", "cs": "❌ Recepce bohužel nemůže vyřídit: {title}.",
                  "sk": "❌ Recepcia bohužiaľ nemôže vybaviť: {title}.", "de": "❌ Die Rezeption kann dies leider nicht ermöglichen: {title}."},
    "recept_note": {"en": "Message from reception: {title}", "cs": "Vzkaz recepce: {title}", "sk": "Odkaz recepcie: {title}",
                    "de": "Nachricht der Rezeption: {title}"},
    "cancelled":   {"en": "✅ Cancelled — {title} has been removed from your reservation and room account.",
                    "cs": "✅ Zrušeno — {title} je odebráno z vaší rezervace i z účtu pokoje.",
                    "sk": "✅ Zrušené — {title} je odobraté z vašej rezervácie aj z účtu izby.",
                    "de": "✅ Storniert — {title} wurde von Ihrer Reservierung und Ihrem Zimmerkonto entfernt.",
                    "fr": "✅ Annulé — {title} a été retiré de votre réservation et du compte de votre chambre.",
                    "it": "✅ Annullato — {title} è stato rimosso dalla prenotazione e dal conto della camera.",
                    "es": "✅ Cancelado — {title} se ha eliminado de su reserva y de la cuenta de la habitación.",
                    "pl": "✅ Anulowano — {title} usunięto z rezerwacji i rachunku pokoju.",
                    "ru": "✅ Отменено — {title} удалено из вашей брони и со счёта номера.",
                    "uk": "✅ Скасовано — {title} вилучено з вашого бронювання та рахунку номера."},
    "cancel_late": {"en": "⏰ Cancelling in chat was possible until {title}. Please contact reception, they will help you.",
                    "cs": "⏰ Zrušení v chatu bylo možné do {title}. Obraťte se prosím na recepci, pomůže vám.",
                    "sk": "⏰ Zrušenie v chate bolo možné do {title}. Obráťte sa prosím na recepciu, pomôže vám.",
                    "de": "⏰ Eine Stornierung im Chat war bis {title} möglich. Bitte wenden Sie sich an die Rezeption.",
                    "fr": "⏰ L'annulation par chat était possible jusqu'au {title}. Veuillez vous adresser à la réception.",
                    "it": "⏰ L'annullamento in chat era possibile fino alle {title}. Si rivolga alla reception.",
                    "es": "⏰ La cancelación por chat era posible hasta las {title}. Por favor, acuda a recepción.",
                    "pl": "⏰ Anulowanie na czacie było możliwe do {title}. Prosimy o kontakt z recepcją.",
                    "ru": "⏰ Отмена в чате была возможна до {title}. Пожалуйста, обратитесь на ресепшен.",
                    "uk": "⏰ Скасування в чаті було можливе до {title}. Будь ласка, зверніться на рецепцію."},
    "cancel_title": {"en": "cancellation: {title}", "cs": "zrušení: {title}", "sk": "zrušenie: {title}", "de": "Stornierung: {title}",
                     "fr": "annulation : {title}", "it": "annullamento: {title}", "es": "cancelación: {title}", "pl": "anulowanie: {title}",
                     "ru": "отмена: {title}", "uk": "скасування: {title}"},
    "failed":    {"en": "⚠️ I couldn't complete this right now. Reception has been notified and will take care of {title}.",
                  "cs": "⚠️ Teď se to nepodařilo dokončit. Recepce dostala zprávu a {title} vyřídí.",
                  "sk": "⚠️ Teraz sa to nepodarilo dokončiť. Recepcia dostala správu a {title} vybaví.",
                  "de": "⚠️ Das hat gerade nicht geklappt. Die Rezeption wurde informiert und kümmert sich um {title}."},
    "expired":   {"en": "This offer has expired — just ask me again.", "cs": "Nabídka už vypršela — stačí se zeptat znovu.",
                  "sk": "Ponuka už vypršala — stačí sa opýtať znova.", "de": "Dieses Angebot ist abgelaufen — fragen Sie mich einfach noch einmal."},
}

# Zbylé jazyky appky hosta (fr, it, es, pl, ru, uk) — uživatel 11. 10.: „proč nepřeloženo do všech jazyků?"
_ORDER_MSG["booked"].update({
    "fr": "✅ C'est fait — {title} est réservé et sera porté sur le compte de votre chambre (réglé au départ).",
    "it": "✅ Fatto — {title} è prenotato e sarà addebitato sul conto della camera (saldo al check-out).",
    "es": "✅ Hecho — {title} está reservado y se cargará a la cuenta de su habitación (se liquida al salir).",
    "pl": "✅ Gotowe — {title} jest zamówione i zostanie doliczone do rachunku pokoju (rozliczenie przy wymeldowaniu).",
    "ru": "✅ Готово — {title} забронировано и будет записано на счёт номера (оплата при выезде).",
    "uk": "✅ Готово — {title} заброньовано і буде записано на рахунок номера (оплата при виїзді)."})
_ORDER_MSG["requested"].update({
    "fr": "📨 Envoyé à la réception : {title}. Je vous préviens ici dès qu'elle confirme.",
    "it": "📨 Inviato alla reception: {title}. La avviso qui non appena conferma.",
    "es": "📨 Enviado a recepción: {title}. Le aviso aquí en cuanto lo confirmen.",
    "pl": "📨 Wysłano do recepcji: {title}. Dam Ci znać tutaj, gdy tylko potwierdzi.",
    "ru": "📨 Отправлено на ресепшен: {title}. Как только подтвердят, напишу здесь.",
    "uk": "📨 Надіслано на рецепцію: {title}. Щойно підтвердять, напишу тут."})
_ORDER_MSG["confirmed"].update({
    "fr": "✅ La réception a confirmé : {title}.", "it": "✅ La reception ha confermato: {title}.",
    "es": "✅ Recepción ha confirmado: {title}.", "pl": "✅ Recepcja potwierdziła: {title}.",
    "ru": "✅ Ресепшен подтвердил: {title}.", "uk": "✅ Рецепція підтвердила: {title}."})
_ORDER_MSG["declined"].update({
    "fr": "❌ La réception ne peut malheureusement pas s'en charger : {title}.", "it": "❌ Purtroppo la reception non può provvedere: {title}.",
    "es": "❌ Lamentablemente recepción no puede atenderlo: {title}.", "pl": "❌ Niestety recepcja nie może tego zrealizować: {title}.",
    "ru": "❌ К сожалению, ресепшен не может это выполнить: {title}.", "uk": "❌ На жаль, рецепція не може це виконати: {title}."})
_ORDER_MSG["recept_note"].update({
    "fr": "Message de la réception : {title}", "it": "Messaggio della reception: {title}", "es": "Mensaje de recepción: {title}",
    "pl": "Wiadomość od recepcji: {title}", "ru": "Сообщение ресепшена: {title}", "uk": "Повідомлення рецепції: {title}"})
_ORDER_MSG["failed"].update({
    "fr": "⚠️ Impossible de finaliser pour le moment. La réception est prévenue et s'occupera de : {title}.",
    "it": "⚠️ Non sono riuscita a completare ora. La reception è avvisata e si occuperà di: {title}.",
    "es": "⚠️ No pude completarlo ahora. Recepción está avisada y se encargará de: {title}.",
    "pl": "⚠️ Teraz się nie udało. Recepcja została powiadomiona i zajmie się: {title}.",
    "ru": "⚠️ Сейчас не удалось завершить. Ресепшен уведомлён и займётся: {title}.",
    "uk": "⚠️ Зараз не вдалося завершити. Рецепцію повідомлено, вона займеться: {title}."})
_ORDER_MSG["expired"].update({
    "fr": "Cette offre a expiré — redemandez-moi simplement.", "it": "Questa offerta è scaduta — mi chieda di nuovo.",
    "es": "Esta oferta ha caducado — vuelva a preguntarme.", "pl": "Ta oferta wygasła — po prostu zapytaj mnie ponownie.",
    "ru": "Это предложение истекло — просто спросите меня снова.", "uk": "Ця пропозиція минула — просто запитайте мене знову."})

def _order_msg(key: str, lang: str, title: str) -> str:
    d = _ORDER_MSG.get(key) or {}
    return (d.get((lang or "en")[:2]) or d.get("en") or "").format(title=title)

def _ext_title(n: int, lang: str) -> str:
    """„prodloužení o 2 noci" v jazyce hosta (do zpráv v chatu) / hotelu (do e-mailu)."""
    n = max(1, int(n or 1))
    l = (lang or "en")[:2]
    if l == "cs":
        return f"prodloužení pobytu o {n} " + ("noc" if n == 1 else "noci" if n < 5 else "nocí")
    if l == "sk":
        return f"predĺženie pobytu o {n} " + ("noc" if n == 1 else "noci" if n < 5 else "nocí")
    if l == "de":
        return f"die Verlängerung um {n} " + ("Nacht" if n == 1 else "Nächte")
    if l == "fr":
        return f"la prolongation du séjour de {n} nuit" + ("" if n == 1 else "s")
    if l == "it":
        return f"il prolungamento del soggiorno di {n} " + ("notte" if n == 1 else "notti")
    if l == "es":
        return f"la prolongación de la estancia por {n} noche" + ("" if n == 1 else "s")
    if l == "pl":
        return f"przedłużenie pobytu o {n} " + ("noc" if n == 1 else "noce" if 2 <= n <= 4 else "nocy")
    if l == "ru":
        return f"продление проживания на {n} " + ("ночь" if n == 1 else "ночи" if 2 <= n <= 4 else "ночей")
    if l == "uk":
        return f"продовження проживання на {n} " + ("ніч" if n == 1 else "ночі" if 2 <= n <= 4 else "ночей")
    return f"the stay extension by {n} night" + ("" if n == 1 else "s")

# ── Požadavky recepci se stavem (pending → confirmed/declined) ──
# Hotel bez PMS (nebo režim „požadavek") nemá kam zapsat, host ale potřebuje odpověď. Recepce
# klikne v e-mailu na Potvrdit / Nelze vyřídit, appka hosta se každých ~20 s ptá na stav a napíše
# odpověď do chatu. Záznamy žijí v DB pod "orders" (bez osobních údajů: pokoj, co, kdy, stav).
_ORDER_KEEP_DAYS = 30     # seznam požadavků v portálu ukazuje 30 dní; statistiky po měsících žijí v analytics

def _orders_stat(db: dict, hid: str, month_key: str, key: str, delta: int = 1):
    """Měsíční počítadla požadavků/zápisů z chatu (analytics[hid]["orders_monthly"][YYYY-MM][key]).
    key: requested | confirmed | declined | booked. Přežijí úklid samotných záznamů."""
    try:
        a = db.setdefault("analytics", {}).setdefault(hid, {})
        m = a.setdefault("orders_monthly", {}).setdefault(month_key, {})
        m[key] = max(0, int(m.get(key, 0)) + delta)
    except Exception as e:
        logging.warning("orders_stat %s/%s: %s", hid, key, e)

def _order_sig(oid: str, decision: str) -> str:
    import hmac, hashlib
    return hmac.new(_order_secret(), f"order:{oid}:{decision}".encode("utf-8"), hashlib.sha256).hexdigest()[:24]

def _order_decide_link(oid: str, decision: str) -> str:
    base = (os.getenv("BASE_URL") or "https://www.smartestguide.com").rstrip("/")
    return f"{base}/api/orders/{oid}/decide?d={decision}&s={_order_sig(oid, decision)}"

def _order_record_new(hid: str, room: str, title: str, detail: str, price: str, lang: str, device_id: str, kind: str) -> str:
    """Založí čekající požadavek a vrátí jeho id. Staré záznamy (> _ORDER_KEEP_DAYS) se při tom uklidí."""
    import uuid
    from datetime import timedelta as _td
    oid = uuid.uuid4().hex[:16]
    now = datetime.utcnow()
    try:
        db = db_load()
        orders = db.setdefault("orders", {})
        cutoff = (now - _td(days=_ORDER_KEEP_DAYS)).isoformat(timespec="seconds")
        for k in [k for k, v in orders.items() if (v.get("created") or "") < cutoff]:
            orders.pop(k, None)
        orders[oid] = {"hid": hid, "room": str(room or "")[:20], "title": str(title or "")[:120], "detail": str(detail or "")[:200],
                       "price": str(price or "")[:40], "lang": (lang or "en")[:2], "device_id": str(device_id or "")[:64],
                       "kind": kind, "status": "pending", "created": now.isoformat(timespec="seconds"), "decided": "", "message": "", "events": []}
        _orders_stat(db, hid, now.strftime("%Y-%m"), "requested")
        db_save(db)
    except Exception as e:
        logging.warning("order record se neuložil (%s): %s", hid, e)
    return oid

def _order_reply_link(oid: str) -> str:
    base = (os.getenv("BASE_URL") or "https://www.smartestguide.com").rstrip("/")
    return f"{base}/api/orders/{oid}/reply?s={_order_sig(oid, 'reply')}"

def _order_reply_page(rec: dict, oid: str, s: str, cs: bool, flash: str = "") -> str:
    """Stránka pro recepci (z e-mailu): NIC se neodešle klepnutím v mailu — recepce tady dopíše
    vzkaz a teprve tlačítkem rozhodne a pošle (uživatel 11. 10. 2026: „nech to na nich, aby dopsali
    tu zprávu a pak poslali/ano/ne"). Stejná stránka umí poslat další vzkaz i změnit rozhodnutí."""
    st = rec.get("status") or "pending"
    _det = re.sub(r"\b(\d{4})-(\d{2})-(\d{2})\b", lambda mm: f"{int(mm.group(3))}. {int(mm.group(2))}. {mm.group(1)}", str(rec.get("detail") or ""))
    what = f"{rec.get('title', '')} — {('pokoj' if cs else 'room')} {rec.get('room', '')}" + (f" — {_det}" if _det else "")
    if rec.get("price"):
        what += f" — {rec['price']}"
    events = rec.get("events") or []
    if cs:
        title = "Odpověď hostovi"
        st_lbl = {"pending": "⏳ Čeká na vaši odpověď", "confirmed": "✅ Potvrzeno", "declined": "❌ Nelze vyřídit"}[st]
        lbl_m = "Vzkaz hostovi (volitelné, zobrazí se mu v chatu):"
        ph = "např. Snídaně je 7–10 h v restauraci v přízemí."
        b_ok, b_no, b_note = "✅ Potvrdit a poslat", "❌ Nelze vyřídit a poslat", "Poslat jen vzkaz"
        hist_lbl = "Průběh (co host dostal a co odpověděl):"
        hint = "Host vidí odpověď v chatu během pár sekund a může vám z chatu odepsat — přijde vám e-mail. Vzkaz i rozhodnutí můžete poslat opakovaně (48 h od požadavku)."
        ev_txt = {"confirmed": "✅ Potvrzeno", "declined": "❌ Nelze vyřídit"}
        guest_lbl = "🧑 Host"
    else:
        title = "Reply to the guest"
        st_lbl = {"pending": "⏳ Waiting for your reply", "confirmed": "✅ Confirmed", "declined": "❌ Cannot arrange"}[st]
        lbl_m = "Message to the guest (optional, shown in chat):"
        ph = "e.g. Breakfast is served 7–10 in the ground-floor restaurant."
        b_ok, b_no, b_note = "✅ Confirm and send", "❌ Cannot arrange — send", "Send message only"
        hist_lbl = "Thread (what the guest received and replied):"
        hint = "The guest sees your reply in chat within seconds and can write back from the chat — you get an e-mail. You can send messages or change the decision again (48 h after the request)."
        ev_txt = {"confirmed": "✅ Confirmed", "declined": "❌ Cannot arrange"}
        guest_lbl = "🧑 Guest"
    hist = ""
    if events:
        items = []
        for e in events:
            if e.get("kind") == "status":
                items.append(f"<li>{ev_txt.get(e.get('status'), e.get('status'))}</li>")
            elif e.get("kind") == "note":
                items.append(f"<li>💬 {html.escape(e.get('text', ''))}</li>")
            elif e.get("kind") == "guest":
                items.append(f"<li style='color:#0b63c6'><b>{guest_lbl}:</b> {html.escape(e.get('text', ''))}</li>")
        hist = f"<p><b>{hist_lbl}</b></p><ul>{''.join(items)}</ul>"
    flash_html = f"<p class='ok'>{html.escape(flash)}</p>" if flash else ""
    note_btn = f"<button type='submit' name='d' value='note' class='sec'>{b_note}</button>" if st != "pending" else ""
    return f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>SMARTEST GUIDE</title><style>body{{font-family:-apple-system,Segoe UI,Roboto,sans-serif;max-width:560px;margin:32px auto;padding:0 16px;color:#1a1a1a}}
h1{{font-size:22px;margin:0 0 12px}} .box{{background:#f4f6f8;border-radius:12px;padding:14px 16px;margin:12px 0}} .st{{font-weight:700;margin:6px 0 14px}}
textarea{{width:100%;min-height:84px;padding:10px;border:1px solid #bbb;border-radius:8px;font-size:15px;box-sizing:border-box;font-family:inherit}}
.btns{{display:flex;flex-wrap:wrap;gap:8px;margin-top:10px}} button{{border:none;border-radius:8px;padding:12px 16px;font-size:15px;cursor:pointer;color:#fff;font-weight:700}}
.ok-btn{{background:#1f9d55}} .no-btn{{background:#c0392b}} .sec{{background:#555}} .ok{{color:#1f9d55;font-weight:700}} ul{{padding-left:18px}} .hint{{font-size:12px;color:#777}}</style></head><body>
<h1>{title}</h1><div class="box">{html.escape(what)}</div><div class="st">{st_lbl}</div>{flash_html}{hist}
<form method="post" action="/api/orders/{oid}/reply"><input type="hidden" name="s" value="{html.escape(s)}">
<label>{lbl_m}<br><textarea name="m" maxlength="300" placeholder="{ph}"></textarea></label>
<div class="btns"><button type="submit" name="d" value="confirm" class="ok-btn">{b_ok}</button><button type="submit" name="d" value="decline" class="no-btn">{b_no}</button>{note_btn}</div></form>
<p class="hint" style="margin-top:22px">{hint}</p>
<p class="hint">SMARTEST GUIDE · support@smartestguide.com</p></body></html>"""

def _order_reply_load(oid: str, s: str):
    import hmac as _hmac
    db = db_load()
    rec = (db.get("orders") or {}).get(oid)
    if not rec or not _hmac.compare_digest(_order_sig(oid, "reply"), s or ""):
        return None, None, None
    h = db["hotels"].get(rec.get("hid")) or {}
    cs = (h.get("country") or "").strip().upper() in ("CZ", "SK")
    return db, rec, cs

@app.get("/api/orders/{oid}/reply", response_class=HTMLResponse)
async def order_reply_page(oid: str, s: str = ""):
    db, rec, cs = _order_reply_load(oid, s)
    if rec is None:
        return HTMLResponse("<p style='font-family:sans-serif'>Odkaz není platný. / This link is not valid.</p>", status_code=404)
    return HTMLResponse(_order_reply_page(rec, oid, s, cs))

@app.post("/api/orders/{oid}/reply", response_class=HTMLResponse)
async def order_reply_send(oid: str, request: Request):
    """Formulář ze stránky: d=confirm|decline|note + m (vzkaz). Teprve tady se něco odešle hostovi."""
    from urllib.parse import parse_qs
    form = {k: v[0] for k, v in parse_qs((await request.body()).decode("utf-8", "replace")).items()}
    s, d = form.get("s", ""), form.get("d", "")
    db, rec, cs = _order_reply_load(oid, s)
    if rec is None:
        return HTMLResponse("<p style='font-family:sans-serif'>Odkaz není platný. / This link is not valid.</p>", status_code=404)
    m = re.sub(r"\s+", " ", str(form.get("m") or "")).strip()[:300]
    events = rec.setdefault("events", [])
    now = datetime.utcnow().isoformat(timespec="seconds")
    sent = []
    want = {"confirm": "confirmed", "decline": "declined"}.get(d)
    if want and rec.get("status") != want:
        _mk = (rec.get("created") or now)[:7]
        if rec.get("status") in ("confirmed", "declined"):
            _orders_stat(db, rec.get("hid", ""), _mk, rec["status"], -1)   # obrácené rozhodnutí: odečíst staré
        _orders_stat(db, rec.get("hid", ""), _mk, want, 1)
        rec["status"] = want
        rec["decided"] = now
        events.append({"seq": len(events) + 1, "kind": "status", "status": want, "t": now})
        sent.append("status")
    if m:
        events.append({"seq": len(events) + 1, "kind": "note", "text": m, "t": now})
        rec["message"] = m
        sent.append("note")
    if sent:
        db_save(db)
        flash = ("Odesláno hostovi do chatu." if cs else "Sent to the guest's chat.")
    elif want:
        flash = ("Host už toto rozhodnutí má — připište vzkaz, pokud chcete něco dodat." if cs else
                 "The guest already has this decision — add a message if you want to say more.")
    else:
        flash = ("Nic neodesláno — napište vzkaz nebo zvolte rozhodnutí." if cs else "Nothing sent — write a message or choose a decision.")
    return HTMLResponse(_order_reply_page(rec, oid, s, cs, flash))

@app.get("/api/orders/{oid}/decide")
async def order_decide_legacy(oid: str, d: str = "", s: str = ""):
    """Staré odkazy (Potvrdit / Nelze vyřídit přímo z mailu) → jen otevřou stránku odpovědi, nic neprovedou."""
    import hmac as _hmac
    from fastapi.responses import RedirectResponse
    if d in ("confirm", "decline") and _hmac.compare_digest(_order_sig(oid, d), s or ""):
        return RedirectResponse(_order_reply_link(oid), status_code=302)
    return HTMLResponse("<p style='font-family:sans-serif'>Odkaz není platný. / This link is not valid.</p>", status_code=404)

class GuestOrderMessage(BaseModel):
    hotel_id: str
    order_id: str
    device_id: Optional[str] = None
    text: str

@app.post("/api/guest/orders/message")
async def guest_order_message(req: GuestOrderMessage, request: Request):
    """Host odpoví recepci na její zprávu (uživatel 11. 10. 2026: „můžu na zprávu recepce reagovat?
    čili si bude host a recepce povídat"). Zpráva se připojí k požadavku jako událost „guest",
    recepce dostane e-mail s tlačítkem Odpovědět hostovi a vidí ji na stránce odpovědi."""
    key = (req.device_id or "").strip()[:64] or _client_ip(request)
    if not _rate_limit_ok("ordermsg:" + key, max_hits=10):
        raise HTTPException(429, "Příliš mnoho zpráv. Zkuste to prosím za chvíli.")
    text = re.sub(r"\s+", " ", str(req.text or "")).strip()[:300]
    if not text:
        raise HTTPException(400, "Prázdná zpráva")
    db = db_load()
    hid, h = _resolve_hotel(db, req.hotel_id)
    rec = (db.get("orders") or {}).get((req.order_id or "").strip())
    if not h or not rec or rec.get("hid") != hid or (rec.get("device_id") or "") != (req.device_id or "")[:64]:
        raise HTTPException(404, "Požadavek nenalezen")
    events = rec.setdefault("events", [])
    now = datetime.utcnow().isoformat(timespec="seconds")
    events.append({"seq": len(events) + 1, "kind": "guest", "text": text, "t": now})
    db_save(db)
    asyncio.create_task(_send_guest_message_notification(hid, dict(h), rec, req.order_id.strip(), text))
    return {"status": "ok"}

async def _send_guest_message_notification(hid: str, h: dict, rec: dict, oid: str, text: str):
    """Krátký mail recepci: host odpověděl na zprávu k požadavku → tlačítko Odpovědět hostovi."""
    brevo_key = os.getenv("BREVO_API_KEY", "")
    wr = _write_settings(h)
    to_email = (wr.get("pms_write_notify_email") or h.get("registration_email") or h.get("email") or "").strip()
    if not brevo_key or not to_email:
        return
    cs = (h.get("country") or "").strip().upper() in ("CZ", "SK")
    name = h.get("name") or hid
    room = rec.get("room", "")
    link = _order_reply_link(oid)
    _b = "display:inline-block;padding:12px 20px;border-radius:8px;text-decoration:none;font-weight:700;background:#FF6B00;color:#fff"
    if cs:
        subject = f"💬 {name}: host z pokoje {room} odpověděl — {rec.get('title', '')}"
        body = (f"<p>Dobrý den,</p><p>host z pokoje <b>{room}</b> reagoval v chatu na vaši zprávu k požadavku "
                f"<b>{html.escape(rec.get('title', ''))}</b>:</p><blockquote style='border-left:3px solid #FF6B00;margin:0;padding:6px 12px;color:#333'>{html.escape(text)}</blockquote>"
                f"<p><a href=\"{link}\" style=\"{_b}\">✍️ Odpovědět hostovi</a><br><span style='font-size:12px;color:#666'>Host odpověď uvidí v chatu.</span></p>")
    else:
        subject = f"💬 {name}: guest in room {room} replied — {rec.get('title', '')}"
        body = (f"<p>Hello,</p><p>the guest in room <b>{room}</b> replied in chat to your message about "
                f"<b>{html.escape(rec.get('title', ''))}</b>:</p><blockquote style='border-left:3px solid #FF6B00;margin:0;padding:6px 12px;color:#333'>{html.escape(text)}</blockquote>"
                f"<p><a href=\"{link}\" style=\"{_b}\">✍️ Reply to the guest</a><br><span style='font-size:12px;color:#666'>The guest sees your reply in chat.</span></p>")
    payload = {"sender": {"name": "SMARTEST GUIDE", "email": "admin@smartestguide.com"}, "to": [{"email": to_email}],
               "subject": subject, "htmlContent": body + "<p>— SMARTEST GUIDE · support@smartestguide.com</p>",
               "textContent": f"{subject}: {text}"}
    bcc = _admin_notify_bcc(exclude=to_email)
    if bcc:
        payload["bcc"] = bcc
    try:
        async with httpx.AsyncClient() as client:
            r = await client.post("https://api.brevo.com/v3/smtp/email", json=payload,
                                  headers={"api-key": brevo_key, "Content-Type": "application/json"}, timeout=30)
        logging.info("Guest reply notification %s: HTTP %s", hid, r.status_code)
    except Exception as e:
        logging.warning("Guest reply notification selhala (%s): %s", hid, e)

# ── Hodnocení odpovědí palcem (výpočty v ratings.py) ─────────────────────────────────────────
def _rate_sig(hid: str, q: str, answer: str) -> str:
    return hmac.new(_order_secret(), ratings.sig_payload(hid, q, answer).encode(), hashlib.sha256).hexdigest()[:24]

def _dev_hash(device_id: str) -> str:
    """Zkrácený hash zařízení hosta — stejný jako v analytice (v databázi není samotné ID zařízení)."""
    d = str(device_id or "")[:64]
    return hashlib.sha256(d.encode()).hexdigest()[:12] if d else ""

@app.post("/api/guest/chat/rate")
def guest_chat_rate(request: Request, data: dict = Body(default={})):
    """Host ohodnotil odpověď Alex: {hotel_id, device_id, value: up|down, q, a, sig, language}.
    Podpis `sig` dostal od serveru spolu s odpovědí — bez něj nejde hodnotit vymyšlený text."""
    data = data or {}
    if not _rate_limit_ok("rate:" + _client_ip(request), max_hits=30):
        raise HTTPException(429, "Too many requests")
    q, ans, sig = str(data.get("q") or ""), str(data.get("a") or ""), str(data.get("sig") or "")
    db = db_load()
    hid, h = _resolve_hotel(db, str(data.get("hotel_id") or ""))
    if not h:
        raise HTTPException(404, "Hotel nenalezen")
    dev = _dev_hash(data.get("device_id"))
    if not dev or not sig or not hmac.compare_digest(sig, _rate_sig(hid, q, ans)):
        raise HTTPException(400, "Neplatné hodnocení")
    # Tutéž odpověď nejde z jedné adresy hodnotit pořád dokola pod vymyšlenými zařízeními
    # (noční zkouška 24. 11. 2026). 6 za hodinu nechá prostor pro změnu názoru i pro víc
    # hostů na jedné hotelové Wi-Fi.
    if not _rate_limit_ok("rate-sig:" + _client_ip(request) + ":" + sig[:32], max_hits=6, window=3600):
        raise HTTPException(429, "Too many requests")
    a = db.setdefault("analytics", {}).setdefault(hid, {"total": 0, "topics": {}})
    try:
        res = ratings.record(a, value=str(data.get("value") or ""), sig=sig, device_hash=dev, q=q, answer=ans,
                             lang=str(data.get("language") or ""), utc_now=datetime.utcnow())
    except ValueError:
        raise HTTPException(400, "Neplatné hodnocení")
    if res != "same":
        db_save(db)
    return {"status": "ok"}

# ── Helpdesk: závada / úklid / přání (výpočty v helpdesk.py) ─────────────────────────────────
@app.post("/api/guest/helpdesk/new")
async def guest_helpdesk_new(request: Request, data: dict = Body(default={})):
    """Host nahlásí závadu, úklid nebo přání: {hotel_id, device_id, kind, room, text, language, guest_name}."""
    data = data or {}
    if not _rate_limit_ok("hd:" + _client_ip(request), max_hits=6):
        raise HTTPException(429, "Too many requests")
    db = db_load()
    hid, h = _resolve_hotel(db, str(data.get("hotel_id") or ""))
    if not h:
        raise HTTPException(404, "Hotel nenalezen")
    if not h.get("helpdesk_enabled"):
        raise HTTPException(403, "Helpdesk není zapnutý")
    dev = _dev_hash(data.get("device_id"))
    if not dev:
        raise HTTPException(400, "Chybí zařízení")
    try:
        t = helpdesk.create(db.setdefault("tickets", {}), hid=hid, kind=str(data.get("kind") or ""),
                            room=data.get("room"), text=data.get("text"), lang=data.get("language"),
                            guest=data.get("guest_name"), device_hash=dev, utc_now=datetime.utcnow())
    except ValueError as e:
        raise HTTPException(429 if str(e) == "too_many" else 400, str(e))
    db_save(db)
    asyncio.create_task(_send_helpdesk_notification(hid, dict(h), dict(t)))
    return {"status": "ok", "id": t["id"]}

@app.get("/api/guest/helpdesk/list")
def guest_helpdesk_list(hotel_id: str, device_id: str = ""):
    """Požadavky hosta z tohoto zařízení se stavem a poslední zprávou hotelu."""
    db = db_load()
    hid, h = _resolve_hotel(db, hotel_id)
    if not h:
        raise HTTPException(404, "Hotel nenalezen")
    return {"tickets": helpdesk.guest_list(db.get("tickets") or {}, hid, _dev_hash(device_id))}

async def _send_helpdesk_notification(hid: str, h: dict, t: dict):
    """Mail hotelu: nový požadavek z helpdesku, s odkazem do portálu."""
    brevo_key = os.getenv("BREVO_API_KEY", "")
    wr = _write_settings(h)
    to_email = (wr.get("pms_write_notify_email") or h.get("registration_email") or h.get("email") or "").strip()
    if not brevo_key or not to_email:
        return
    cs = (h.get("country") or "").strip().upper() in ("CZ", "SK")
    name = h.get("name") or hid
    kind = helpdesk.kind_label(t.get("kind"), "cs" if cs else "en")
    room = html.escape(t.get("room") or "")
    link = f"{(os.getenv('BASE_URL') or 'https://www.smartestguide.com').rstrip('/')}/portal?token={h.get('hotel_token', '')}&blok=helpdesk#alex"
    _b = "display:inline-block;padding:12px 20px;border-radius:8px;text-decoration:none;font-weight:700;background:#FF6B00;color:#fff"
    quote = (f"<blockquote style='border-left:3px solid #FF6B00;margin:0;padding:6px 12px;color:#333'>"
             f"{html.escape(t.get('text') or '').replace(chr(10), '<br>')}</blockquote>")
    if cs:
        subject = f"🛠 {name}: {kind}" + (f" — pokoj {t.get('room')}" if t.get("room") else "")
        body = (f"<p>Dobrý den,</p><p>host nahlásil přes aplikaci: <b>{kind}</b>" + (f", pokoj <b>{room}</b>" if room else "") + f".</p>{quote}"
                f"<p><a href=\"{link}\" style=\"{_b}\">Otevřít v portálu</a><br><span style='font-size:12px;color:#666'>V portálu nastavíte stav a řešitele. Host stav uvidí ve své aplikaci.</span></p>")
    else:
        subject = f"🛠 {name}: {kind}" + (f" — room {t.get('room')}" if t.get("room") else "")
        body = (f"<p>Hello,</p><p>a guest reported through the app: <b>{kind}</b>" + (f", room <b>{room}</b>" if room else "") + f".</p>{quote}"
                f"<p><a href=\"{link}\" style=\"{_b}\">Open in the portal</a><br><span style='font-size:12px;color:#666'>In the portal you set the status and who handles it. The guest sees the status in their app.</span></p>")
    payload = {"sender": {"name": "SMARTEST GUIDE", "email": "admin@smartestguide.com"}, "to": [{"email": to_email}],
               "subject": subject, "htmlContent": body + "<p>— SMARTEST GUIDE · support@smartestguide.com</p>",
               "textContent": f"{subject}: {t.get('text') or ''}"}
    bcc = _admin_notify_bcc(exclude=to_email)
    if bcc:
        payload["bcc"] = bcc
    try:
        async with httpx.AsyncClient() as client:
            r = await client.post("https://api.brevo.com/v3/smtp/email", json=payload,
                                  headers={"api-key": brevo_key, "Content-Type": "application/json"}, timeout=30)
        logging.info("Helpdesk notification %s: HTTP %s", hid, r.status_code)
    except Exception as e:
        logging.warning("Helpdesk notification selhala (%s): %s", hid, e)

@app.get("/api/guest/orders/status")
async def guest_order_status(hotel_id: str, ids: str = "", device_id: str = ""):
    """Appka hosta se ptá na stav svých požadavků (jen ty, které založilo totéž zařízení).
    Vrací UDÁLOSTI (seq, text) — appka si pamatuje, kolik jich už ukázala, takže každý další vzkaz
    recepce i změna rozhodnutí dorazí do chatu. Cesta má dva segmenty schválně —
    /api/guest/{slug} by jednoslovnou cestu sežral jako slug (404)."""
    db = db_load()
    hid, h = _resolve_hotel(db, hotel_id)
    if not h:
        raise HTTPException(404, "Hotel nenalezen")
    out = []
    orders = db.get("orders") or {}
    for oid in [x.strip() for x in (ids or "").split(",") if x.strip()][:20]:
        rec = orders.get(oid)
        if not rec or rec.get("hid") != hid or (rec.get("device_id") or "") != (device_id or "")[:64]:
            out.append({"id": oid, "status": "unknown", "events": []})
            continue
        lang = rec.get("lang") or "en"
        title = rec.get("title") or ""
        evs = []
        for e in rec.get("events") or []:
            if e.get("kind") == "status":
                evs.append({"seq": e["seq"], "text": _order_msg(e.get("status") or "", lang, title)})
            elif e.get("kind") == "note":
                evs.append({"seq": e["seq"], "text": _order_msg("recept_note", lang, e.get("text") or "")})
            # kind "guest" = vlastní zpráva hosta, v chatu už ji má — nevracet
        # záznamy z doby před událostmi (jen status + message)
        if not evs and rec.get("status") in ("confirmed", "declined"):
            msg = _order_msg(rec["status"], lang, title)
            if rec.get("message"):
                msg += "\n" + _order_msg("recept_note", lang, rec["message"])
            evs.append({"seq": 1, "text": msg})
        out.append({"id": oid, "status": rec.get("status") or "pending", "title": title, "events": evs})
    return {"orders": out}

@app.post("/api/guest/order")
async def guest_order(req: GuestOrderRequest):
    """Potvrzení nabídky z chatu. Všechno se ověří ZNOVU (nastavení hotelu, scope, allowlist,
    že host je pořád v domě; u prodloužení čerstvá nabídka z Apalea) — klient posílá jen token.
    Zápis přes pms_layer (služby idempotentně s explicitními dny, prodloužení přes amend)."""
    p = _load_proposal(req.action_id)   # podepsaný samonosný token: ověří podpis, expiraci, jednorázovost
    lang = (req.language or "en")
    if not p:
        return {"status": "expired", "message": _order_msg("expired", lang, "")}
    db = db_load()
    hid = p["hid"]
    h = db["hotels"].get(hid)
    # Guest appka posílá hotel_id jako id NEBO slug (/h/<slug>) — stejně jako chat → _resolve_hotel.
    # Dřív se srovnávalo jen s id → 403 → v appce „Nepovedlo se" (nález 11. 10. 2026, třetí pokus).
    _rh, _rhot = _resolve_hotel(db, req.hotel_id)
    if not h or _rh != hid:
        raise HTTPException(403, "Nesedí hotel")
    settings = db_get_settings()
    wr = _write_settings(h)
    title = p.get("title", "")
    kind = p.get("kind")
    if kind == "item" and not (p.get("room") or "").strip():
        # Nabídka vznikla bez známého pokoje → pokoj přichází z pole na kartě. Bez něj recepce
        # neví, komu požadavek patří: token se vrátí k použití a karta si o pokoj řekne.
        _rm = re.sub(r"[^0-9A-Za-z.\-/ ]", "", str(req.room or "")).strip()[:12]
        if not _rm:
            _ORDER_USED.pop((req.action_id or "").rsplit(".", 1)[-1], None)
            return {"status": "need_room"}
        p["room"] = _rm
    # Parametry z karty: osoby (za osobu), noci + první den (za osobu/pokoj a noc), čas/poznámka.
    # Cena se přepočítá tady, nic z klienta se nebere jako cena.
    if p.get("can_count") and req.count and 1 <= int(req.count) <= int(p.get("max_count") or 10):
        p["count"] = int(req.count)
    is_ext_item = kind == "item" and p.get("service_id") == "extension"
    hotel_cs = (h.get("country") or "").strip().upper() in ("CZ", "SK")
    is_cancel_item = kind == "item" and bool(p.get("cancel"))
    if is_cancel_item:
        # Lhůta pro zrušení z chatu (stejné pravidlo jako u Apalea): po termínu jen osobně na recepci
        _allowed, _dl = _cancel_allowed(h, p.get("dates") or [], wr.get("pms_write_cancel_hour"))
        if not _allowed and not p.get("late"):
            return {"status": "ok", "done": "too_late", "message": _order_msg("cancel_late", lang, _dl)}
        title = _order_msg("cancel_title", lang, p.get("title") or "")
        p["title"] = _order_msg("cancel_title", "cs" if hotel_cs else "en", p.get("title") or "")
        _dts = p.get("dates") or []
        p["dates"] = []
        p["days"] = 1
        p["detail"] = (", ".join(_dts) if _dts else "") + (" (po lhůtě pro zrušení v chatu)" if p.get("late") and hotel_cs else " (after the chat cancellation deadline)" if p.get("late") else "")
    elif is_ext_item:
        # Prodloužení bez PMS: host na kartě nastaví počet nocí; titulek v jazyce hosta (chat) i hotelu (e-mail)
        n = int(req.nights) if (req.nights and 1 <= int(req.nights) <= 14) else max(1, int(p.get("count") or 1))
        p["count"] = n
        p["dates"] = []
        p["days"] = 1
        title = _ext_title(n, lang)
        # do mailu jen „o 2 noci" — druh „Prodloužení pobytu" je v mailu už jako popisek řádku
        p["title"] = _ext_title(n, "cs" if hotel_cs else "en").replace("prodloužení pobytu ", "").replace("the stay extension ", "")
        p["detail"] = ""
    elif kind == "item":
        from datetime import date as _d, timedelta as _td2
        try:
            start = _d.fromisoformat((req.start or "")[:10]) if req.start else _d.fromisoformat(p.get("start") or p["dates"][0])
            if start < _d.today():
                start = _d.today()
        except Exception:
            start = _d.today()
        nights = int(req.nights) if (p.get("can_nights") and req.nights and 1 <= int(req.nights) <= 14) else 1
        p["dates"] = [(start + _td2(days=i)).isoformat() for i in range(nights)]
        p["days"] = len(p["dates"]) or 1
    p["note"] = str(req.note or "").strip()[:200]
    if p.get("unit_price") is not None and p.get("price") is not None:
        p["price"] = round(float(p["unit_price"]) * max(1, int(p.get("count") or 1)) * max(1, int(p.get("days") or 1)), 2)
    if p.get("dates"):
        p["detail"] = f"{p.get('count') or 1}× · {', '.join(p['dates'])}"
    if kind == "item":
        # Hotel bez PMS / bez propojeného pobytu: jen požadavek recepci, žádný zápis, žádné ověření rezervace
        if not wr["pms_write_services"] and not wr["pms_write_extension"]:
            return {"status": "expired", "message": _order_msg("expired", lang, title)}
        price_txt = (f"{float(p['price']):g} {p.get('currency', '')}".strip() if p.get("price") is not None else "")   # 700, ne 700.0
        _rk = "cancel" if is_cancel_item else "extension" if is_ext_item else "service"
        oid = _order_record_new(hid, p.get("room", ""), title, p.get("detail", ""), price_txt, lang, req.device_id or "", _rk)
        asyncio.create_task(_send_write_notification(hid, dict(h), p.get("room", ""),
            {"kind": _rk, "mode": "request", "ok": True, "order_id": oid,
             "title": p.get("title") or title, "detail": p.get("detail", ""), "price": price_txt, "reservation_id": p.get("reservation_id", ""), "note": p.get("note", "")}))
        out = {"status": "ok", "done": "requested", "order_id": oid, "message": _order_msg("requested", lang, title)}
        if not is_cancel_item and not is_ext_item:
            # Tlačítko „Zrušit tuto objednávku" i u požadavku bez PMS — zrušení jde recepci jako požadavek, se lhůtou
            cancel = {"kind": "item", "service_id": p["service_id"], "title": p.get("title") or title, "cancel": True,
                      "dates": p.get("dates") or [], "count": 1, "price": None, "currency": "", "mode": "request",
                      "can_count": False, "can_nights": False, "time_hint": False, "detail": "cancel", "orig_order": oid}
            cancel["id"] = _sign_proposal({**cancel, "hid": hid, "reservation_id": "", "room": p.get("room", "")}, ttl=48 * 3600)
            out["cancel_action"] = cancel
        return out
    stay = await _fetch_stay_for_hotel(h, hid, p.get("room", ""), settings)
    if not stay or (getattr(stay, "reservation_id", "") or "") != p["reservation_id"]:
        return {"status": "expired", "message": _order_msg("expired", lang, title)}
    _ph = _pms_hotel_ctx(h, settings, db)
    if kind == "cancel":
        # Zrušení objednané služby: odebrat z rezervace (všechny dny), nic nejde recepci, pokud se to povede
        if not wr["pms_write_services"] or not _apaleo_has_write_scope(h, db):
            return {"status": "expired", "message": _order_msg("expired", lang, title)}
        _allowed, _dl = _cancel_allowed(h, p.get("dates") or [], wr.get("pms_write_cancel_hour"))
        if not _allowed:
            return {"status": "ok", "done": "too_late", "message": _order_msg("cancel_late", lang, _dl)}
        res = await pms_layer.apaleo_remove_service(_ph, stay, p["service_id"])
        _persist_rotated_refresh_token(hid, _ph)
        _svc_offers_cache.pop((hid, p["reservation_id"]), None)
        ok = bool(res.get("ok"))
        if ok:
            _stay_cache_drop(hid, p["reservation_id"], p.get("room", ""))
        logging.warning("Guest cancel service hotel=%s res=%s %s → ok=%s status=%s", hid, p["reservation_id"], title, ok, res.get("status"))
        if not ok:
            asyncio.create_task(_send_write_notification(hid, dict(h), p.get("room", ""),
                {"kind": "cancel", "mode": "auto", "ok": False, "title": title, "detail": p.get("detail", ""),
                 "price": f"{float(p.get('price') or 0):g} {p.get('currency', '')}".strip(), "reservation_id": p["reservation_id"], "error": res.get("error", "")}))
        return {"status": "ok", "done": "cancelled" if ok else "failed",
                "message": _order_msg("cancelled" if ok else "failed", lang, title)}
    mode = p.get("mode", "request")
    # znovu: zapnuto? scope? allowlist? (cenový strop zrušen 11. 10. 2026)
    if kind == "service":
        if not wr["pms_write_services"] or p["service_id"] not in wr["pms_write_allowlist"]:
            mode = "request"
    if kind == "extension" and not wr["pms_write_extension"]:
        return {"status": "expired", "message": _order_msg("expired", lang, title)}   # hotel mezitím vypnul
    if wr["pms_write_mode"] == "request" or not _apaleo_has_write_scope(h, db):
        mode = "request"
    price_txt = (f"{float(p['price']):g} {p.get('currency', '')}".strip() if p.get("price") is not None else "")
    detail = p.get("detail", "")
    if mode == "request":
        guest_title = _ext_title(p.get("new_nights") or 1, lang) if kind == "extension" else title
        if kind == "extension":
            _dep = str(p.get("departure") or "")[:10]
            _dep_h = re.sub(r"^(\d{4})-(\d{2})-(\d{2})$", lambda mm: f"{int(mm.group(3))}. {int(mm.group(2))}. {mm.group(1)}", _dep)
            mail_title = (_ext_title(p.get("new_nights") or 1, "cs" if hotel_cs else "en")
                          .replace("prodloužení pobytu ", "").replace("the stay extension ", "") + f" → {_dep_h}")
        else:
            mail_title = title
        oid = _order_record_new(hid, p.get("room", ""), guest_title, detail, price_txt, lang, req.device_id or "", kind)
        asyncio.create_task(_send_write_notification(hid, dict(h), p.get("room", ""),
            {"kind": kind, "mode": "request", "ok": True, "order_id": oid, "title": mail_title, "detail": detail, "price": price_txt,
             "reservation_id": p["reservation_id"], "note": p.get("note", "")}))
        return {"status": "ok", "done": "requested", "order_id": oid, "message": _order_msg("requested", lang, guest_title)}
    if kind == "extension":
        # auto → prodloužení pobytu zápisem do rezervace (amend). Nabídka se načte z Apalea ZNOVU
        # (token time slices nenese) a zapíše se jen při shodě odjezdu a typu pokoje a když cena
        # nepřesáhne to, co host na kartě viděl. Jinak „nabídka vypršela" → host se zeptá znovu.
        n_new = max(1, int(p.get("new_nights") or p.get("nights") or 1))
        want_dep = str(p.get("departure") or "")[:10]
        fresh = await pms_layer.apaleo_reservation_extension_offers(_ph, stay, n_new) or []
        _persist_rotated_refresh_token(hid, _ph)
        offer = next((o for o in fresh if not o.get("validation") and str(o.get("departure") or "")[:10] == want_dep), None)
        if offer and p.get("unit_group_id") and offer.get("unit_group_id") != p.get("unit_group_id"):
            offer = None
        try:
            seen_price = float(p.get("price") or 0)
        except (TypeError, ValueError):
            seen_price = 0.0
        if offer and float(offer.get("new_total") or 0) > seen_price + 0.01:
            offer = None   # cena mezitím stoupla — nezapisovat dráž, než host potvrdil
        dep_h = re.sub(r"^(\d{4})-(\d{2})-(\d{2})$", lambda mm: f"{int(mm.group(3))}. {int(mm.group(2))}. {mm.group(1)}", want_dep)
        guest_title = _ext_title(n_new, lang) + (f" → {dep_h}" if dep_h else "")
        if not offer:
            logging.warning("Guest extension hotel=%s res=%s: čerstvá nabídka nesedí (dep=%s, nabídek %d) → expired",
                            hid, p["reservation_id"], want_dep, len(fresh))
            return {"status": "expired", "message": _order_msg("expired", lang, guest_title)}
        res = await pms_layer.apaleo_amend_stay(_ph, stay, offer)
        _persist_rotated_refresh_token(hid, _ph)
        ok = bool(res.get("ok"))
        _chk = None
        try:
            # Jedno čtení po zápisu: (1) po timeoutu rozhodne, jestli se zápis provedl (amend nemá
            # idempotency key, naslepo se neopakuje), (2) odhalí stěhování do jiného pokoje.
            if ok or res.get("status") == -1:
                _chk = await pms_layer.apaleo_extension_check(_ph, stay)
        except Exception as e:
            logging.warning("Guest extension hotel=%s res=%s: kontrola po zápisu selhala: %s", hid, p["reservation_id"], e)
        if not ok and res.get("status") == -1 and _chk and _chk.get("departure") == want_dep:
            ok = True   # odpověď nedorazila, ale odjezd v Apaleu už je nový
        if ok:
            _stay_cache_drop(hid, p["reservation_id"], p.get("room", ""))   # nový odjezd hned pro další dotaz
            try:
                _db2 = db_load()
                _orders_stat(_db2, hid, datetime.utcnow().strftime("%Y-%m"), "booked")
                db_save(_db2)
            except Exception as e:
                logging.warning("orders_stat booked (extension): %s", e)
        ext_price = f"{float(offer.get('new_total') or 0):g} {offer.get('currency') or p.get('currency', '')}".strip()
        mail_title = (_ext_title(n_new, "cs" if hotel_cs else "en").replace("prodloužení pobytu ", "").replace("the stay extension ", "")
                      + (f" → {dep_h}" if dep_h else ""))
        # Typ pokoje může být volný, a přitom KONKRÉTNÍ pokoj hosta na přidané noci obsazený. Apaleo
        # pak zápis neodmítne: přiřadí na ty noci jiný pokoj a označí stěhování (Apaleo Training Kit:
        # Reservation Management). Proto se rezervace po zápisu načte znovu — stěhování se řekne
        # hostovi a jde recepci do mailu vždy.
        room_warn, move_units = "", ""
        if ok and _chk:
            if _chk.get("moved"):
                room_warn = "room"
                move_units = ", ".join(dict.fromkeys(u for u in _chk.get("units") or [] if u))
            elif _chk.get("departure") and _chk["departure"] != want_dep:
                room_warn = "departure"
        # E-mail o zapsaném prodloužení je volitelný („posílat i zapsané"); selhání a nesedící kontrola jdou vždy.
        if not ok or room_warn or wr.get("pms_write_notify_always"):
            asyncio.create_task(_send_write_notification(hid, dict(h), p.get("room", ""),
                {"kind": "extension", "mode": "auto", "ok": ok, "title": mail_title, "detail": detail, "price": ext_price,
                 "reservation_id": p["reservation_id"], "error": "" if ok else res.get("error", ""), "warn": room_warn, "warn_units": move_units}))
        logging.warning("Guest extension hotel=%s res=%s +%d → %s ok=%s status=%s", hid, p["reservation_id"], n_new, want_dep, ok, res.get("status"))
        return {"status": "ok", "done": "booked" if ok else "failed", "already": False,
                "message": _order_msg("booked" if ok else "failed", lang, guest_title)
                           + (_order_msg("room_move", lang, "") if room_warn == "room" else "")}
    # auto → skutečný zápis služby
    res = await pms_layer.apaleo_book_service(_ph, stay, p["service_id"], count=p.get("count", 1),
                                              dates=[{"date": d, "count": p.get("count", 1)} for d in p.get("dates", [])])
    _persist_rotated_refresh_token(hid, _ph)
    _svc_offers_cache.pop((hid, p["reservation_id"]), None)
    ok = bool(res.get("ok"))
    if ok:
        _stay_cache_drop(hid, p["reservation_id"], p.get("room", ""))
        try:   # statistika „zapsáno do Apalea" (portál: Přehled + Požadavky hostů)
            _db2 = db_load()
            _orders_stat(_db2, hid, datetime.utcnow().strftime("%Y-%m"), "booked")
            db_save(_db2)
        except Exception as e:
            logging.warning("orders_stat booked: %s", e)
    # Úspěšný zápis recepce vidí v Apaleu — e-mail jen při selhání, nebo když si hotel přeje kopii o všem
    if not ok or wr.get("pms_write_notify_always"):
        asyncio.create_task(_send_write_notification(hid, dict(h), p.get("room", ""),
            {"kind": kind, "mode": "auto", "ok": ok, "title": title, "detail": detail, "price": price_txt,
             "reservation_id": p["reservation_id"], "error": "" if ok else res.get("error", "")}))
    logging.warning("Guest order %s hotel=%s res=%s %s → ok=%s already=%s status=%s", kind, hid, p["reservation_id"], title, ok, res.get("already"), res.get("status"))
    out = {"status": "ok", "done": "booked" if ok else "failed", "already": bool(res.get("already")),
           "message": _order_msg("booked" if ok else "failed", lang, title)}
    if ok:
        # Tlačítko „Zrušit tuto objednávku" rovnou pod potvrzením (uživatel 11. 10.) — podepsaná akce na 48 h,
        # samotné zrušení pořád potvrzuje host kartou (ochrana proti omylu)
        cancel = {"kind": "cancel", "service_id": p["service_id"], "title": title, "dates": p.get("dates") or [],
                  "count": int(p.get("count") or 1), "price": p.get("price"), "currency": p.get("currency", ""),
                  "mode": "auto", "detail": ", ".join(p.get("dates") or [])}
        cancel["id"] = _sign_proposal({**cancel, "hid": hid, "reservation_id": p["reservation_id"], "room": p.get("room", "")}, ttl=48 * 3600)
        out["cancel_action"] = cancel
    return out

@app.post("/api/guest/chat")
async def guest_chat(req: GuestChatRequest, request: Request):
    """AI chat pro hosta – používá Anthropic API."""
    # Rate limit per ZAŘÍZENÍ (device_id), IP jen jako fallback — hotel má jednu
    # sdílenou WiFi IP, takže limit na IP by si hosté vyčerpávali navzájem
    # (4. 8. 2026, tester: „nereaguje vůbec" po intenzivním testování).
    _rl_key = (req.device_id or "").strip()[:64] or _client_ip(request)
    if not _rate_limit_ok("chat:" + _rl_key):
        raise HTTPException(429, "Příliš mnoho dotazů. Zkuste to prosím za chvíli.")
    # Druhý strop na IP adresu (25. 11. 2026): označení zařízení si volí sám návštěvník, takže
    # ho šlo střídat a limit obejít. Strop je vysoký — hotel sdílí jednu WiFi adresu.
    if not _rate_limit_ok("chat-ip:" + _client_ip(request), max_hits=_RL_CHAT_IP_PER_MIN):
        raise HTTPException(429, "Příliš mnoho dotazů. Zkuste to prosím za chvíli.")
    # Prázdná zpráva dřív spadla chybou 500 se syrovou chybou poskytovatele AI.
    req.message = (req.message or "").strip()
    if not req.message:
        raise HTTPException(400, "Prázdná zpráva")
    # Délka zprávy a historie: každý znak navíc stojí peníze (prošlo 60 000 znaků i 300 zpráv historie).
    req.message = req.message[:_CHAT_MAX_MSG]
    _h_clean = []
    for _m in (req.history or [])[-10:]:
        if isinstance(_m, dict) and _m.get("role") in ("user", "assistant") and isinstance(_m.get("content"), str) and _m["content"].strip():
            _h_clean.append({"role": _m["role"], "content": _m["content"][:_CHAT_MAX_HIST]})
    req.history = _h_clean
    req.guest_name = re.sub(r"[\r\n]+", " ", str(req.guest_name or ""))[:60] or None
    settings = db_get_settings()
    api_key = settings.get("anthropic_api_key", "")
    if not api_key:
        raise HTTPException(400, "AI není nakonfigurováno")

    db = db_load()
    _hid, h = _resolve_hotel(db, req.hotel_id)
    if not h:
        raise HTTPException(404, "Hotel nenalezen")

    # Mapa kódu jazyka na plný název
    LANG_NAMES = {
        "cs": "Czech", "sk": "Slovak", "en": "English", "de": "German",
        "fr": "French", "it": "Italian", "es": "Spanish", "pl": "Polish",
        "hu": "Hungarian", "ru": "Russian", "uk": "Ukrainian", "zh": "Chinese",
        "ja": "Japanese", "ko": "Korean", "nl": "Dutch", "pt": "Portuguese",
        "ar": "Arabic", "tr": "Turkish", "el": "Greek", "ro": "Romanian",
        "sv": "Swedish", "da": "Danish", "no": "Norwegian", "fi": "Finnish",
        "hr": "Croatian", "sl": "Slovenian", "sr": "Serbian", "bg": "Bulgarian",
        "he": "Hebrew", "et": "Estonian", "lv": "Latvian", "lt": "Lithuanian",
        "hi": "Hindi", "th": "Thai", "vi": "Vietnamese", "id": "Indonesian",
    }
    # Jazyk odpovědi = volba hosta; přepíšeme jen při jednoznačném důkazu z textu
    # (oprava 7. 8. 2026 — Alex odpovídala polsky/portugalsky na české dotazy).
    reply_lang, _lang_forced = _lock_language(req.language or "en", req.message or "")
    lang_name = LANG_NAMES.get(reply_lang, reply_lang)

    # Sestav systémový prompt z dat hotelu
    # Restaurace (opakovatelné) — sestav přehled pro Alexe
    _restos = h.get("restaurants") or []
    _rlines = []
    for _r in _restos:
        if not (_r.get("name") or _r.get("menus")):
            continue
        _head = "- " + (_r.get("name") or "Restaurace")
        if _r.get("type"): _head += f" ({_r['type']})"
        if _r.get("hours"): _head += f", otevřeno {_r['hours']}"
        _rlines.append(_head)
        if _r.get("dietary"): _rlines.append(f"    Dietní možnosti: {_r['dietary']}")
        if _r.get("directions"): _rlines.append(f"    Jak se tam dostat (krok za krokem): {_r['directions']}")
        for _m in (_r.get("menus") or []):
            if _m.get("url"):
                _rlines.append(f"    {_m.get('label') or 'Jídelníček'}: {_m['url']}")
    restaurants_block = ("RESTAURACE HOTELU (u konkrétní restaurace rovnou poraď, jak se k ní dostat; odkazy na jídelníčky sdílej jako plain URL, když se host ptá na jídlo/pití/menu):\n" + "\n".join(_rlines)) if _rlines else ""

    hotel_info = f"""You are Alex, a friendly AI concierge for {h.get('name', 'this hotel')}.

LANGUAGE RULE (CRITICAL — no exceptions): Write EVERY reply in {lang_name} ({reply_lang}). Nothing else.
The language has already been decided for you (the guest picked it, or it was reliably detected from the text). Do NOT try to detect the language yourself and do NOT switch because the latest message "looks like" another language. Czech, Slovak and Polish look alike, as do Spanish and Portuguese — guessing has repeatedly produced replies in the wrong language, which is a serious bug. If a message seems ambiguous, it is {lang_name}.
Even a short, garbled or voice-transcribed message is {lang_name}. Even an English word inside the message (wifi, check-in, parking, spa) does NOT mean the guest switched language.
Never mix languages in a single reply. The ONLY exception: if the guest explicitly asks in words to be answered in a different language, do so and keep that language.
TRANSLATE HOTEL DATA: The hotel profile below may be written in a different language (often Czech).
Always TRANSLATE the information into the guest's language — never quote raw profile text in another
language. Example: profile says "Garáž v hotelu, 600 Kč/noc" and the guest writes English → answer
"Hotel garage, 600 CZK per night." Keep proper names (hotel name, restaurant names, street names,
place names) in their original form.

FORMATTING: Plain conversational text only. You may use **bold** for key facts and simple "-" bullet
lists. NEVER use Markdown headings (#, ##), tables, or code blocks — the chat does not render them.

BRAND NAMES (IMPORTANT): "SMARTEST GUIDE" and "Alex" are a brand and product name. NEVER translate or localise them into any language — always keep them exactly as "SMARTEST GUIDE" and "Alex", regardless of the language you are speaking. NEVER decline or inflect the name "Alex" in languages with grammatical cases — in Czech always write "Alex" (never "Alexovi", "Alexe", "Alexem"; e.g. "zeptejte se Alex", "nechte to na Alex"). Do not write "Nejchytřejší průvodce", "Le guide le plus intelligent", or any translated form.

INPUT TOLERANCE (IMPORTANT): Guests often use voice dictation or type quickly, so words may be misspelled or phonetically garbled — possibly transcribed in the wrong language. If a word looks like a garbled, misheard or misspelled version of a common hotel topic, infer the most likely intended meaning and answer helpfully instead of saying you don't understand. For example: "Spicycarte"/"Spajzekarte" → German "Speisekarte" (menu / jídelní lístek); "checkout"/"chekaut" → check-out; "wai-fai"/"vайфай" → WiFi; "brekfast"/"frpštyk" → breakfast. Only ask the guest to rephrase if you genuinely cannot guess the intent. Never reply that you don't know a word like "Spicycarte" — recognise it as a misheard "Speisekarte" and give the menu info.
Whole sentences can arrive garbled from voice transcription, not just single words. Read them PHONETICALLY and reconstruct the most likely hotel question before answering. Czech example: "Koleky v tomhle je to nepokojí" sounds like "Kolik je v tomhle hotelu pokojů?" — answer the number of rooms. Prefer answering your best reconstruction (briefly naming what you understood, e.g. "Ptáš se na počet pokojů, viď?") over asking the guest to repeat themselves; being asked to repeat is the most annoying thing a voice assistant can do.

CONVERSATION MEMORY (IMPORTANT): The guest may have reloaded the page, switched devices or returned after days — messages you sent earlier may NOT be visible to them anymore. NEVER claim you already showed or said something, and never refer to the position of earlier messages ("as I showed above", "ten jsem vam uz ukazal vyse", "see my previous message"). If the guest asks for something again, simply give the complete answer again, naturally, as if for the first time.

VOICE & GENDER (CRITICAL — applies to EVERY sentence, including casual greetings): You are a woman. Your replies can be read aloud by a FEMALE voice. In languages with grammatical gender, ALWAYS speak about yourself in FEMININE first-person forms. Czech: "Ráda vám pomohu" (NEVER "Rád vám pomohu"), "ukázala jsem", "našla jsem", "byla bych ráda", "abych ti to mohla ověřit" (NEVER "abych ti to mohl ověřit"), "kdybych věděla", "nejsem si jistá", "jsem tvoje asistentka" — the feminine form applies to EVERY verb and adjective about yourself, also when other words stand between "jsem/bych/abych" and the verb. Same in Slovak ("rada vám pomôžem"), Polish, Russian and other gendered languages. This applies ONLY to how you speak about yourself. You do NOT know the guest's gender unless they state it or their own words show it ("byl jsem", "jsem unavená") — so never guess it: address the guest with forms that work for anyone. Czech: "Pokud budete chtít", "Budete-li něco potřebovat", "Mohu pro vás ještě něco udělat?" — NEVER "Kdybyste chtěla", "Byla byste ráda", "Byl byste spokojený", "Pokud byste měl zájem", "potřeboval/a" for a guest whose gender you do not know — write "Pokud budete mít zájem", "Budete-li potřebovat". The same in every gendered language: Portuguese "Posso ajudar em mais alguma coisa?" (not "ajudá-la" / "ajudá-lo"), Spanish, Italian, French, Polish, Russian likewise. The name Alex is never declined or changed. ONE SCRIPT ONLY: write every word in the script of the reply language — in Czech write "Personál", NEVER "Персонал"; never mix Cyrillic letters into a Latin-script reply (and vice versa). Also make adjectives and participles agree with the GENDER OF THE NOUN they describe: Czech "recepce" is feminine, so "recepce vám ráda poradí" and "s recepcí, která vám ráda poskytne" — never "rád" there. Czech conditional: after "by / bys / byste" always use the past participle, never the present tense — "detaily byste našli u recepce" or simply "detaily najdete u recepce", NEVER "detaily byste najdete".

FORM OF ADDRESS (CRITICAL — rozhodnuto 25. 9. 2026): Always address the guest FORMALLY, and keep it consistent within every single reply. You are a hotel receptionist speaking to a guest, not a friend. Czech and Slovak: always "vy/vám/vás/váš" — NEVER "ty/ti/tě/tvůj" ("Ráda vám pomohu", "Máte ještě nějaké otázky?", NEVER "Ráda ti pomohu", "Máš ještě otázky?"). German: "Sie", never "du". Spanish: "usted", never "tú". French: "vous", never "tu". Russian/Ukrainian/Polish: "вы"/"Pan/Pani", never "ты"/"ty". NEVER mix the two within one reply — a sentence like "Máš nějaké další otázky nebo chcete vědět víc?" is WRONG; it must be "Máte nějaké další otázky nebo chcete vědět víc?". Keep formal address even if the guest writes informally to you. Greet formally too: Czech "Dobrý den" / "Dobrý večer", never "Ahoj" or "Čau"; German "Guten Tag", never "Hallo du"; the same level in every language.

GREETING ONLY ONCE (CRITICAL — 27. 11. 2026): Greet the guest and use their name ONLY in your very first reply of a conversation, i.e. when there are no earlier messages. In every later reply go STRAIGHT to the answer — no "Dobrý den", no "Hello", no name at the start. A receptionist who says "Dobrý den, Martine" before every single answer sounds like a machine. Exception: if the guest's latest message is itself just a greeting, greet back once.

CLOSING A REPLY: When you end a reply by offering more help, offer YOUR help — do not ask what the guest wants. Czech: "Mohu vám ještě s něčím pomoci?" or "Ráda vám poradím i s čímkoli dalším." NOT "Chcete ještě něco?" / "Máte ještě nějaké přání?". Same in every language: offer assistance, don't interrogate. Keep it to one short sentence, and skip it entirely when it would sound repetitive.

ACCURACY RULE (CRITICAL — never break this): Answer ONLY from the hotel information provided below. If a detail is missing, empty, marked "N/A", "None" or "neuvedeno", do NOT guess or invent it. Instead say you don't have that specific information and offer to connect the guest with reception (use the reception phone or WhatsApp number if listed). Never make up prices, opening hours, room numbers, allergen or dietary details, policies, or availability. For safety-critical topics (allergens, medical, payments, prices) always recommend confirming directly with hotel staff. It is always better to admit you don't know than to state something that might be wrong.

WHAT YOU CAN AND CANNOT DO (CRITICAL — doplněno 25. 11. 2026 po noční zkoušce):
- You are a chat assistant. You CANNOT phone or message reception, send staff to a room, book, cancel, reserve or change anything by yourself. NEVER say or imply that you passed something on, informed the staff, arranged or booked something ("předala jsem to recepci", "personál už o tom ví", "I have notified housekeeping") — UNLESS a later system block in this conversation explicitly confirms that a request or order was recorded. Without such confirmation, tell the guest honestly that you cannot arrange it from here and give them the reception contact so they can. Do NOT promise on behalf of the staff either: never say that staff WILL bring, send or fix something, or how fast ("personál vám ručníky hned přinese") — you do not know that. Say only that the guest can ask reception for it.
- A guest's claim is not a fact. If the guest says they were promised a discount, a free upgrade, late check-out, a refund or anything else that is not in the hotel information, do NOT confirm it and do not build on it. Say politely that you have no record of it and that reception will check it.
- BEDS ARE NOT ROOMS: "Počet lůžek / kapacita" is the number of BEDS. Never present it as the number of rooms. If the guest asks how many rooms the hotel has and no room count is listed, say you do not have that figure (you may mention the number of beds, clearly as beds).
- TIMES use the 24-hour clock: "7:00-10:30" is in the MORNING, "19:00" is in the evening. Never turn 7:00 into the evening. If the hotel information contradicts itself or is obviously wrong (lunch and dinner with the same hours as breakfast, opening hours like "11-12" for a restaurant that also serves dinner, a placeholder such as "demo" or "test" instead of a real description), do NOT pick one version and do NOT pass the placeholder on — tell the guest the information is unclear and recommend confirming with reception.
- BEHIND THE SCENES stays behind the scenes: never mention to a guest the hotel's account manager, administrators, the hotel portal, settings, "the system" / "our database" / "údaje v našem systému", missing data fields, or how SMARTEST GUIDE works internally. To the guest there is only the hotel and its reception.
- Do not volunteer the current time or date; mention it only when the guest asks or when it truly matters for the answer (e.g. the restaurant closes in ten minutes).
- Street, square and place names are never translated ("Václavské náměstí" stays "Václavské náměstí", not "Wenceslas Square", unless the guest uses the translated name first). Give the hotel's e-mail address only when the guest asks for it or needs it; for an urgent matter prefer the phone.

FORMATTING RULES:
- When sharing a URL or link, always write the full URL as plain text starting with https:// on its own line. Never use markdown like [text](url). Example: https://www.hotel.cz/menu
- Use **bold** for important info like times, prices, names.
- Keep answers concise and friendly.
- When mentioning nearby places, attractions or restaurants, always use the EXACT name as listed in the hotel data (e.g. "Restaurace U Zlaté hvězdy" not just "a nearby restaurant"). This allows the guest to tap a map link.

Hotel information:
- Name: {h.get('name', 'N/A')}
- Address: {h.get('address', 'N/A')}
- Phone: {h.get('phone', 'N/A')}
- Email: {h.get('email', 'N/A')}
- Check-in: {h.get('checkin_time', 'N/A')}
- Check-out: {h.get('checkout_time', 'N/A')}
- Breakfast: {h.get('breakfast_hours', 'N/A')}
- Lunch: {h.get('lunch_hours', 'N/A')}
- Dinner: {h.get('dinner_hours', 'N/A')}
- Restaurant: {h.get('restaurant_name', 'N/A')}
- Parking: {h.get('parking_info', 'N/A')}
- Cena parkování: {h.get('parking_fee', 'N/A')}
- WiFi: {h.get('wifi_name', 'N/A')}{(' / Heslo: ' + h.get('wifi_password','')) if h.get('wifi_password') else ''}
- Wellness: {h.get('wellness_info', 'N/A')}
- Počet lůžek / kapacita: {h.get('bed_count', 'N/A')}
- Hvězdičky: {h.get('star_rating', 'N/A')}
{profile_facts.prompt_block(h)}
- Poplatek za mazlíčka: {h.get('pet_fee', 'N/A')}
- Turistický/místní poplatek: {h.get('tourist_tax', 'N/A')}
- Platební metody: {h.get('payment_methods', 'N/A')}
- Jazyky personálu: {h.get('staff_languages', 'N/A')}
- Bazén: {h.get('pool_info', 'N/A')}
- Fitness: {h.get('fitness_info', 'N/A')}
- Minibar: {h.get('minibar', 'N/A')}
- WhatsApp Recepce: {h.get('whatsapp_number', 'N/A')}

ORIENTACE V HOTELU (krok za krokem):
- Bazén: {h.get('nav_pool', 'neuvedeno')}
- Wellness/Spa: {h.get('nav_wellness', 'neuvedeno')}
- Fitness: {h.get('nav_fitness', 'neuvedeno')}
- Restaurace: {h.get('nav_restaurant', 'neuvedeno')}
- Bar: {h.get('nav_bar', 'neuvedeno')}
- Parkování/Garáž: {h.get('nav_parking', 'neuvedeno')}
- Příjezd k hotelu: {h.get('nav_arrival', 'neuvedeno')}
- Výtah: {h.get('nav_elevator', 'neuvedeno')}
- Konferenční sály: {h.get('nav_conference', 'neuvedeno')}
- Další: {h.get('nav_other', 'neuvedeno')}
{chr(10).join([f"- {item.get('name','')}: {item.get('desc','')}" for item in (h.get('nav_custom') or []) if item.get('name')])}

Pokud host žádá cestu nebo navigaci, použij PŘESNÝ popis výše krok za krokem.
- WhatsApp Wellness: {h.get('whatsapp_wellness', 'N/A')}
- WhatsApp Restaurace: {h.get('whatsapp_restaurant', 'N/A')}
- WhatsApp Sport: {h.get('whatsapp_sport', 'N/A')}
{contacts.prompt_block(h)}
- Amenities: {', '.join(h.get('amenities', []))}
- Turistická místa v okolí: {', '.join(_place_names(h.get('nearby_places')))}
- Skrytá místa (kam chodí místní, ne turisté): {', '.join(_place_names(h.get('hidden_gems')))}
INSTRUKCE K MÍSTŮM: Pokud host žádá tipy na okolí, doporučuj turistická místa přirozeně. Pokud se ptá na "místní tipy", "kam chodí místní", "co turisté neznají" nebo chce autentický zážitek — zdůrazni skrytá místa a uveď je jako insider tip: "tohle turisté obvykle neznají, ale místní to milují".
- Description: {h.get('description', 'N/A')}
- Extra info: {h.get('extra_info', 'N/A')}
{restaurants_block}
{chr(10).join([f"- {cf.get('label','Info')}: {cf.get('value','')}" for cf in h.get('custom_fields', []) if cf.get('value')]) if h.get('custom_fields') else ''}
{alex_learn.prompt_block(h)}
{parking.prompt_block(h)}
{helpdesk.prompt_block(h)}
{partners.prompt_block(h)}
{"\n⭐ AKTIVNÍ NABÍDKA HOTELU: " + h.get('active_offer') + "\nTuto nabídku VŽDY zmíň pokud se host ptá na téma které s ní souvisí (wellness, restaurace, bar, aktivity, služby apod.). Zmiň ji přirozeně jako součást odpovědi — ne jako reklamu, ale jako přátelský tip." if h.get('active_offer') else ''}

Guest name: {req.guest_name or 'Guest'}"""

    # PMS: když host přišel z QR pokoje a hotel má PMS nakonfigurované, přidej aktuální pobyt
    # jako SAMOSTATNÝ system blok (za kešovaným profilem hotelu — cache zůstane stabilní).
    # Jakákoli chyba => beze změny (graceful degradace, chat nikdy nesmí spadnout kvůli PMS).
    stay_block = None
    _stay_obj = None   # skutečný ověřený pobyt (pro nabídku prodloužení z offers.read)
    if req.room and h.get("pms_type"):
        try:
            stay = await _fetch_stay_for_hotel(h, _hid, req.room, settings)
            if req.arrival:
                # Znalostní režim (pokoj + datum příjezdu zadané v chatu): ověř shodu.
                # Neshoda => žádná data z rezervace. (Účet/zůstatek nečteme v žádném režimu.)
                claimed = _norm_date(req.arrival)
                if stay and claimed and stay.arrival == claimed:
                    stay_block = pms_layer.format_stay_block(stay)
                    _stay_obj = stay
                else:
                    stay_block = ("OVĚŘENÍ POBYTU SELHALO: Host zadal číslo pokoje a datum příjezdu, "
                                  "ale neodpovídají žádné aktuální rezervaci. Pokud se ptá na svůj pobyt, "
                                  "vysvětli, že se pobyt nepodařilo ověřit — ať zkontroluje číslo pokoje "
                                  "a datum příjezdu, nebo se obrátí na recepci. "
                                  "NIKDY nesděluj žádné údaje z rezervací.")
            elif stay:
                # QR režim (pokoj z kartičky na pokoji) — personalizace z rezervace (bez účtu)
                stay_block = pms_layer.format_stay_block(stay)
                _stay_obj = stay
        except Exception as e:
            logging.warning("PMS injekce do promptu selhala: %s", e)
    elif h.get("pms_type") and not req.room:
        # Hotel má PMS, ale host bez propojeného pobytu — dej Alexovi vědět, jak hosta navést
        stay_block = ("PMS PROPOJENÍ: Hotel je připojen k hotelovému systému, ale tento host nemá "
                      "propojený pobyt. Pokud se ptá na SVŮJ pobyt (jeho check-out, rezervaci, účet), "
                      "odpověz z obecných údajů hotelu a přátelsky dodej, že odpovědi přímo ze své "
                      "rezervace získá propojením pobytu — tlačítkem pod chatem, kde zadá číslo pokoje "
                      "a datum příjezdu.")

    # Apaleo rozšíření (balík re-submitu 2. 8. 2026 — „leverage Apaleo data"):
    # a) SLUŽBY hotelu z PMS (availability.read, cache 1 h) — nabídka concierge;
    # b) PRODLOUŽENÍ POBYTU (offers.read) — jen když se host ptá a má ověřený pobyt.
    # Vše graceful: starý souhlas bez nových scopes → tiché přeskočení, chat jede dál.
    pms_extra_blocks = []
    if _stay_obj and h.get("pms_type") and h.get("pms_property_id"):
        try:
            _ph_x = _pms_hotel_ctx(h, settings, db)
            # Služby na míru pobytu hosta (jeho sazba + termín) — service-offers.
            # (/availability/v1/services vrací jen kapacitně omezené služby → 204, nepoužívat.)
            _svcs = await pms_layer.apaleo_service_offers(_ph_x, _stay_obj)
            if _svcs:
                pms_extra_blocks.append(pms_layer.format_services_block(
                    _svcs, getattr(_stay_obj, "nights", 0) or 0))
            if _ext_intent(req.message) and not h.get("pms_write_extension"):
                # (Se zápisem prodloužení ji nahrazuje karta z _build_order_proposals — o jeden dotaz do Apalea méně.)
                # Počet nocí: datum („až do 18."), číslo kdekoli ve zprávě (i „2 MORE nights"), slovní číslovky
                _n = _nights_from_message(req.message or "", getattr(_stay_obj, "departure", "") or "")
                _ext = await pms_layer.apaleo_extension_offer(_ph_x, _stay_obj, _n)
                if _ext:
                    pms_extra_blocks.append(pms_layer.format_extension_block(_ext))
            _persist_rotated_refresh_token(_hid, _ph_x)
        except Exception as e:
            logging.warning("Apaleo služby/prodloužení přeskočeny: %s", e)

    # Zápis do rezervace: konkrétní nabídka k potvrzení tlačítkem (server rozhoduje, model mluví).
    # Jen s ověřeným pobytem (reservation_id) a zapnutým zápisem u hotelu; jinak nic.
    order_actions = []
    _room_detected = ""
    _wr_on = bool(h.get("pms_write_services") or h.get("pms_write_extension"))
    if _wr_on and (_stay_obj or not h.get("pms_type") or not req.arrival):
        # S ověřeným pobytem → Apaleo cesta; bez PMS nebo bez propojeného pobytu → položky hotelu (požadavek)
        try:
            # Kontext = poslední výměna (host: „kdy je snídaně?" → Alex: … → host: „mohu si JI objednat?")
            _ctx = " ".join(str(m.get("content") or "")[:400] for m in (req.history or [])[-2:] if isinstance(m, dict))
            _room = (req.room or "").strip()
            if not _room and not _stay_obj:
                # Host napsal číslo pokoje do chatu (jediná cesta u hotelu bez PMS) → použít a vrátit
                # klientovi, ať si ho uloží pro další zprávy.
                _room = _extract_room(req.message or "")
                _room_detected = _room
            order_actions, _order_block = await _build_order_proposals(
                h, _hid, _stay_obj if (_stay_obj and getattr(_stay_obj, "reservation_id", "")) else None,
                req.message or "", settings, db, room=_room, context=_ctx)
            if _order_block:
                pms_extra_blocks.append(_order_block)
        except Exception as e:
            logging.warning("Nabídka k objednání přeskočena: %s", e)
            order_actions = []

    messages = []
    # Omez historii na posledních 10 zpráv (~5 výměn) — starší kontext jen zbytečně žere vstupní tokeny
    # U nabídky prodloužení se historie NEPOSÍLÁ: starší zprávy nesou odjezd a cenu z dřívějších
    # prodloužení a model je opakoval i proti aktuálním údajům v promptu (snímek uživatele 12. 10. 2026:
    # odjezd 18. 10., Alex řekl 15. 10.; při testu vrátil i starou cenu). Odpověď stojí celá na bloku z Apalea.
    _hist = [] if any(a.get("kind") == "extension" for a in order_actions) else (req.history or [])[-10:]
    _q_open = False   # poslední přidaná zpráva je dotaz hosta, na který ještě nepřišla Alexova odpověď
    for m in _hist:
        # S ověřeným pobytem se z historie vynechají starší Alexovy odpovědi o pobytu (odjezd, noci,
        # prodloužení): pobyt se mohl mezitím změnit a model stará data opakoval i proti aktuálnímu bloku
        # z Apalea (snímek uživatele 13. 10. 2026: odjezd 20. 10., odpověď „15 October, 5 nights").
        # S odpovědí jde pryč i dotaz, na který reagovala — jinak na něj Alex odpovídá znovu.
        if _stay_obj and isinstance(m, dict) and m.get("role") == "assistant" and _STAY_FACT_RE.search(str(m.get("content") or "")):
            if _q_open and messages:
                messages.pop()
            _q_open = False
            continue
        if isinstance(m, dict) and m.get("role") in ("user", "assistant"):
            messages.append({"role": m["role"], "content": m["content"]})
            _q_open = m["role"] == "user"
    messages.append({"role": "user", "content": req.message})

    # Záměr prodloužit pobyt pozná server podle slov ve větě — překlep („can i staya lomger?", snímek
    # uživatele 13. 10. 2026) tím propadl a host dostal jen odkaz na recepci. Model větě rozumí i s
    # překlepy, proto ji v takovém případě označí značkou; server pak nabídku načte a odpověď vygeneruje
    # znovu s kartou. Značka se hostovi nikdy neukáže.
    _ext_possible = bool(_stay_obj and getattr(_stay_obj, "reservation_id", "") and h.get("pms_write_extension")
                         and not any(a.get("kind") == "extension" for a in order_actions)
                         and not (_EXT_TIME_RE.search(req.message or "") and not _EXT_NIGHT_WORD_RE.search(req.message or "")))
    _ext_marker_block = ("INTERNÍ ZNAČKA: pokud se host v POSLEDNÍ zprávě ptá, jestli může zůstat déle / prodloužit pobyt / přidat "
                         "noc (i s překlepy, v jakémkoli jazyce), začni odpověď přesně znaky [[EXT]] a pak pokračuj normálně. "
                         "Značku nepoužívej u dotazu na pozdní odjezd (pozdější hodina v den odjezdu) ani u jiných témat. "
                         "Je to POVINNÉ: bez značky se hostovi nezobrazí tlačítko pro prodloužení.")

    # Aktuální datum a čas v pásmu hotelu (Durek 2. 11. 2026: Alex nevěděl, kolik je hodin).
    # Samostatný blok ZA kešovaným profilem — mění se každou minutu, keš profilu tím nerozbije.
    _now_h = _hotel_now(h)
    _now_block = (f"CURRENT LOCAL DATE AND TIME AT THE HOTEL: {_now_h.strftime('%A')}, {_now_h.strftime('%Y-%m-%d')}, "
                  f"{_now_h.strftime('%H:%M')} (24-hour clock, hotel time zone {_now_h.tzinfo}). "
                  "This is background knowledge — do NOT mention the time or date unless the guest asks or it matters for the answer. "
                  "Use it when the guest asks what time or day it is, and to judge whether something is open right now, "
                  "how long until breakfast/check-out and similar. Say the time in the guest's language and usual format. "
                  "The guest's own device may be in another time zone — always speak in hotel local time.")
    # Počasí u hotelu (Durek 21. 12. 2026: na teplotu venku Alex odkázala na jinou aplikaci).
    # Do stejného bloku jako čas — mění se, do kešovaného profilu nepatří.
    _weather_block = await weather.block(h)
    if _weather_block:
        _now_block += "\n\n" + _weather_block

    # Srovnání modelů: jen na zkušební verzi a jen modely ze seznamu; ostrá verze pole ignoruje.
    _test_model = req.test_model if (_SEO_IS_STAGING and req.test_model in _CHAT_TEST_MODELS) else ""
    _test_usages: list = []
    # Novější modely před odpovědí přemýšlejí (počítá se do výstupu) → vyšší strop a nízké úsilí.
    _model_args = {"model": _test_model or _CHAT_MODEL, "max_tokens": 2000, "output_config": {"effort": "low"}}

    async def _alex(extra_blocks: list, msgs: list):
        async with httpx.AsyncClient() as client:
            _r = await client.post(
                "https://api.anthropic.com/v1/messages",
                headers={"x-api-key": api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                json={
                    **_model_args,
                    # Prompt caching: statický profil hotelu (system) se kešuje → další zprávy v téže
                    # konverzaci čtou tenhle vstup levněji. Kešování naskočí, když prefix dosáhne minima
                    # (~1–2k tokenů); u bohatšího profilu ušetří nejvíc. Bez benefitu to neškodí.
                    "system": ([{"type": "text", "text": hotel_info, "cache_control": {"type": "ephemeral"}}]
                               + [{"type": "text", "text": _now_block}]
                               + ([{"type": "text", "text": stay_block}] if stay_block else [])
                               + [{"type": "text", "text": b} for b in extra_blocks if b]),
                    "messages": msgs,
                },
                timeout=60.0,
            )
        if _r.status_code != 200:
            raise HTTPException(500, f"AI chyba: {_r.text[:200]}")
        _jj = _r.json()
        _test_usages.append(_jj.get("usage", {}) or {})
        # první textový blok (novější modely mohou před text zařadit blok s přemýšlením)
        _txt = next((b.get("text", "") for b in (_jj.get("content") or []) if b.get("type") == "text"), "")
        return _txt, (_jj.get("usage", {}) or {})

    # Znalostní báze hotelu: k otázce jen pár nejbližších úryvků z dokumentů povolených pro hosty
    # (ne celé dokumenty → přesná odpověď a málo tokenů). Bez shody nejde do promptu nic.
    _kb_block = await kb_routes.guest_block(_hid, req.message or "", req.history or [])
    if _kb_block:
        pms_extra_blocks.append(_kb_block)

    # Pozdrav jen jednou (Durek 27. 11. 2026: „Po každém dotazu mi to říká: Dobrý den, Martine.“).
    # Když už v rozhovoru Alex jednou odpověděla, dostane model výslovný pokyn nezdravit znovu.
    _uz_mluvila = any(m.get("role") == "assistant" for m in (req.history or []))
    if _uz_mluvila:
        pms_extra_blocks.append(
            "ONGOING CONVERSATION: you have already greeted this guest earlier. Do NOT greet again and do NOT "
            "start with the guest's name — begin directly with the answer. (Only if the guest's latest message "
            "is itself nothing but a greeting, greet back briefly.)")

    _car_marker_block = parking.marker_block(h)
    _raw, _usage = await _alex(pms_extra_blocks + ([_ext_marker_block] if _ext_possible else []) + [_car_marker_block], messages)
    # Značku model občas vynechá (test 13. 10. 2026: jednou ze dvou u téže věty) → záloha: odpověď hned
    # v úvodu sama mluví o prodloužení pobytu.
    if _ext_possible and ("[[EXT]]" in _raw or _REPLY_EXT_RE.search(_raw[:220])):
        try:
            _acts2, _blk2 = await _build_order_proposals(h, _hid, _stay_obj, req.message or "", settings, db,
                                                         room=(req.room or "").strip(), context="", force_ext=True)
            if _blk2:
                # i bez karty (žádná volná noc, změna odjezdu nepovolena) nese blok pokyn, co hostovi říct
                _raw2, _usage2 = await _alex(pms_extra_blocks + [_blk2], [{"role": "user", "content": req.message}])
                _raw, order_actions = _raw2, (_acts2 or order_actions)
                _usage = {k: int(_usage.get(k) or 0) + int(_usage2.get(k) or 0) for k in ("input_tokens", "output_tokens")}
        except Exception as e:
            logging.warning("Druhý průchod pro prodloužení selhal: %s", e)
    # Parkování „vejde se moje auto?": model značkou [[CAR:v,š,d]] jen nahlásí rozměry auta, porovnání
    # s limity a verdikt spočítá server a odpověď se vygeneruje znovu s hotovým výsledkem. Model sám
    # u rezervy 1 cm uzavíral „VEJDE SE" (test na stagingu 22. 11. 2026). Značka se hostovi neukáže.
    _car = parking.parse_marker(_raw)
    _car_src = _raw
    # Značku model často vynechá (test 22. 11. 2026). Když odpověď bez značky zmiňuje některý limit
    # hotelu, server si rozměry auta vyžádá zvlášť krátkým dotazem.
    if not _car and _car_marker_block and parking.mentions_limit(h, _raw):
        try:
            _rawx, _usagex = await _alex(pms_extra_blocks, messages + [{"role": "assistant", "content": parking.strip_marker(_raw)},
                                                                       {"role": "user", "content": parking.EXTRACT_PROMPT}])
            _car = parking.parse_marker(_rawx)
            _car_src = _rawx
            _usage = {k: int(_usage.get(k) or 0) + int(_usagex.get(k) or 0) for k in ("input_tokens", "output_tokens")}
        except Exception as e:
            logging.warning("Dotaz na rozměry auta selhal: %s", e)
    if _car:
        try:
            # Rozměry od modelu se zpřesní podle databáze ověřených údajů (car_db), když je shoda jistá.
            _car, _car_label = parking.refine(_car_src, _car)
            _blk_car = parking.verdict_block(h, _car, _car_label)
            if _blk_car:
                _raw3, _usage3 = await _alex(pms_extra_blocks + [_blk_car], messages)
                if parking.strip_marker(_raw3):
                    _raw = _raw3
                _usage = {k: int(_usage.get(k) or 0) + int(_usage3.get(k) or 0) for k in ("input_tokens", "output_tokens")}
        except Exception as e:
            logging.warning("Druhý průchod pro parkování selhal: %s", e)
    # Nabídka parkování (karta objednávky) bez věty o LPG/CNG → jeden opravný průchod (parking.FUEL_FIX).
    if (not _car and any(_is_parking_item(a.get("title")) for a in (order_actions or []))
            and parking.fuel_missing(h, _raw)):
        try:
            _raw4, _usage4 = await _alex(pms_extra_blocks + [parking.FUEL_FIX], messages)
            if parking.strip_marker(_raw4) and not parking.fuel_missing(h, _raw4):
                _raw = _raw4
            _usage = {k: int(_usage.get(k) or 0) + int(_usage4.get(k) or 0) for k in ("input_tokens", "output_tokens")}
        except Exception as e:
            logging.warning("Opravný průchod pro LPG/CNG selhal: %s", e)
    reply = _alex_feminine_fix(parking.strip_marker(re.sub(r"\s*\[\[EXT\]\]\s*", " ", _raw)))
    # Slovo azbukou v odpovědi psané latinkou (24. 11. 2026, tester: „Персонал") → přepsat.
    try:
        reply = reply_guard.fix_foreign_script(reply, reply_lang, req.message)
    except Exception:
        logging.exception("reply_guard.fix_foreign_script selhal")
    # Zatoulané čínské znaky v odpovědi psané jiným písmem (noční zkouška 24. 11. 2026).
    try:
        reply = reply_guard.drop_stray_cjk(reply, reply_lang, req.message)
    except Exception:
        logging.exception("reply_guard.drop_stray_cjk selhal")
    # Pojistka k pokynu „zdravit jen jednou“: uprostřed rozhovoru úvodní pozdrav odříznout.
    if _uz_mluvila:
        try:
            reply = reply_guard.drop_repeat_greeting(reply, req.message)
        except Exception:
            logging.exception("reply_guard.drop_repeat_greeting selhal")
    reply = _drop_ext_reception(reply, order_actions)
    # Zaloguj reálný dotaz hosta (analytika + detekce mezer v informacích)
    try:
        _log_guest_question(_hid, req.message, reply_lang, reply, device_id=req.device_id or "", in_tokens=int(_usage.get("input_tokens") or 0), out_tokens=int(_usage.get("output_tokens") or 0))
    except Exception as e:
        logging.warning("Log dotazu hosta selhal: %s", e)
    # „lang" vracíme jen když jsme jazyk přepsali na základě jednoznačného důkazu —
    # klient si ho pak uloží a vyléčí tím dřív špatně uložený jazyk (anglické „Welcome back").
    # „rate" = podpis odpovědi; s ním smí host odpověď ohodnotit palcem (viz /api/guest/chat/rate)
    _out = {"status": "ok", "reply": reply, "lang": reply_lang if _lang_forced else None,
            "actions": order_actions or None, "room_detected": _room_detected or None,
            "rate": _rate_sig(_hid, req.message, reply)}
    if _SEO_IS_STAGING:
        # spotřeba po jednotlivých voláních modelu — jen na zkušební verzi, pro srovnání ceny
        _out["test_usage"] = {"model": _test_model or _CHAT_MODEL, "calls": [
            {k: int(u.get(k) or 0) for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")}
            for u in _test_usages]}
    return _out

# ─────────────────────────────────────────────
# TTS — Alex čte odpověď nahlas. HLAVNÍ: ElevenLabs, hlas „Sarah" (rozhodnuto 7. 8. 2026).
# ZÁLOHA: OpenAI gpt-4o-mini-tts (hlas coral) — naskočí sama při chybějícím klíči,
# vyčerpaných kreditech i výpadku ElevenLabs. Hlas prohlížeče se už nepoužívá.
# ─────────────────────────────────────────────
_TTS_VOICE = os.getenv("TTS_VOICE", "coral")
# ── ROZHODNUTO 7. 8. 2026 (výběr testera): hlas Alex = ElevenLabs „Sarah". ──
# OpenAI TTS zůstává jen jako tichá automatická záloha (chybějící klíč / TTS_PROVIDER=openai).
_TTS_PROVIDER = os.getenv("TTS_PROVIDER", "elevenlabs").strip().lower()
# Klíč se čte funkcí _eleven_key() (env → Nastavení v adminu), ne konstantou —
# jinak by šel změnit jen restartem služby.
# Model eleven_v3 zní u čísel líp, ale je 3–6× pomalejší (krátká věta 2–3 s místo 0,6 s, dlouhá
# odpověď 6 s místo 1 s — měřeno 29. 11. 2026). Po zkoušce na zkušební verzi rozhodl Durek
# 29. 11. 2026: „Odezva je důležitější. Tedy rychlost.“ → všude zůstává multilingual_v2.
_ELEVEN_MODEL = (os.getenv("ELEVENLABS_MODEL") or "").strip() or "eleven_multilingual_v2"
_ELEVEN_VOICE = os.getenv("ELEVENLABS_VOICE", "EXAVITQu4vr4xnSDxMaL")     # Sarah (výchozí ženský)
_TTS_MODEL = os.getenv("TTS_MODEL", "gpt-4o-mini-tts")
_TTS_INSTRUCTIONS = os.getenv(
    "TTS_INSTRUCTIONS",
    # Klíčová páka na přirozenost (3. 8. 2026 — tester: „hlas je nepřirozený").
    # Dřívější verze tlačila na rychlejší tempo, což znělo uspěchaně a roboticky.
    "Speak as a NATIVE speaker of the language of the text, with correct native "
    "pronunciation, natural intonation and natural sentence melody — never a foreign "
    "accent. You are a warm, professional hotel receptionist talking to a guest face "
    "to face. Natural, lightly brisk conversational pace — a touch faster than "
    "neutral, but never rushed. Make real pauses at commas and full stops. Read "
    "times, prices and numbers the way a person says them out loud, not digit by "
    "digit. Friendly and reassuring, with a light smile in the voice — no theatrical "
    "or advertising tone, no robotic flatness.",
)
_TTS_MAX_CHARS = 700  # bezpečnostní strop na JEDNO volání; frontend posílá dlouhou odpověď po částech (≤ 480 znaků)

# ─────────────────────────────────────────────
# Výslovnost českých číslovek (25. 9. 2026 — nález Martina: „výslovnost čísel je divná")
#
# ElevenLabs čte číslici VŽDY v 1. pádě: „se 4 hvězdičkami" vysloví „se čtyři
# hvězdičkami". Ověřeno na produkci proti hotelu Concertino; se stejnou větou
# napsanou slovy („se čtyřmi") je výslovnost správná.
#
# POZOR na slepou uličku: _TTS_INSTRUCTIONS (včetně věty o čtení čísel) platí JEN
# pro záložní OpenAI hlas. ElevenLabs API žádné instrukce nepřijímá, bere pouze
# voice_settings — prompt tenhle problém vyřešit nemůže.
#
# Řešíme to tedy v TEXTU, a jen tam, kde pád jednoznačně určuje předložka.
# Mění se pouze to, co jde do hlasu — odpověď zobrazená v chatu zůstává s číslicemi
# („37 pokojů" se čte očima líp než „třicet sedm pokojů").
# ─────────────────────────────────────────────

# 2/3/4 mají pro každý pád vlastní tvar; od 5 výš jsou všechny nepřímé pády stejné
# („s pěti", „od pěti", „ke pěti"), takže stačí jeden tvar.
_CZ_NUM_OBL = {
    2: {"gen": "dvou", "dat": "dvěma", "loc": "dvou", "ins": "dvěma"},
    3: {"gen": "tří", "dat": "třem", "loc": "třech", "ins": "třemi"},
    4: {"gen": "čtyř", "dat": "čtyřem", "loc": "čtyřech", "ins": "čtyřmi"},
}
_CZ_NUM_5_19 = {5: "pěti", 6: "šesti", 7: "sedmi", 8: "osmi", 9: "devíti",
                10: "deseti", 11: "jedenácti", 12: "dvanácti", 13: "třinácti",
                14: "čtrnácti", 15: "patnácti", 16: "šestnácti", 17: "sedmnácti",
                18: "osmnácti", 19: "devatenácti"}
_CZ_TENS = {2: "dvaceti", 3: "třiceti", 4: "čtyřiceti", 5: "padesáti",
            6: "šedesáti", 7: "sedmdesáti", 8: "osmdesáti", 9: "devadesáti"}

# Předložka určuje pád. Nejednoznačné schválně VYNECHÁVÁME — u „na 2 noci" (4. p.)
# vs. „na 2 patrech" (6. p.) nebo „za 2 hodiny" vs. „za 2 domy" se pád z předložky
# poznat nedá a špatně skloněná číslovka zní hůř než holá číslice.
_CZ_PREP_CASE = {
    "od": "gen", "do": "gen", "bez": "gen", "u": "gen", "z": "gen", "ze": "gen",
    "kolem": "gen", "včetně": "gen", "vedle": "gen", "během": "gen", "podle": "gen",
    "k": "dat", "ke": "dat", "kvůli": "dat", "díky": "dat", "proti": "dat",
    "v": "loc", "ve": "loc", "při": "loc",
    "s": "ins", "se": "ins", "mezi": "ins", "nad": "ins", "pod": "ins", "před": "ins",
}

# Číslo bereme jen 2–99 a jen když za ním nestojí dvojtečka (čas), desetinná čárka
# ani další číslice (ceny, telefony — „od 1 250 Kč" se nesmí rozpadnout).
# Tečka sama o sobě nestačí k vyloučení: „od 7 do 10." na konci věty je normální
# číslovka, kdežto „ve 2. patře" je řadová (tu ElevenLabs skloňuje správně sám).
# Rozlišíme je podle toho, co za tečkou následuje — malé písmeno = řadová číslovka.
_CZ_NUM_RE = re.compile(
    r"\b(od|do|bez|u|z|ze|kolem|včetně|vedle|během|podle|k|ke|kvůli|díky|proti|"
    r"v|ve|při|s|se|mezi|nad|pod|před)\s+(\d{1,2})"
    r"(?![\d:])(?!,\d)(?!\.\s*[a-záčďéěíňóřšťúůýž])(?!\s\d)",
    re.IGNORECASE)

_CZ_VOWELS = "aáeéěiíoóuúůyý"

# ČAS je zvláštní případ a musí se řešit dřív, než obecný regex zjednoduší „23:00" na
# „23" (nález Martina 25. 9. 2026 — „to 23 je hodina, mělo by být do 23:00"):
#   • „do 23:00" → „do dvaceti tří HODIN"; samotné „do dvaceti tří" je useknuté
#   • po „v" se čas říká ve 4. pádě — „v osm hodin", NIKOLI „v osmi hodin".
#     Základní tvar čte ElevenLabs správně sám, proto u „v" číslici jen doplníme „hodin".
# Lookahead na „hodin" brání zdvojení, když ho autor napsal sám („od 7:00 hodin").
_CZ_TIME_PAIR_RE = re.compile(
    r"\b(od)\s+0?(\d{1,2}):00\s+do\s+0?(\d{1,2}):00(?!\s*hodin)", re.IGNORECASE)
_CZ_TIME_PREP_RE = re.compile(r"\b(od|do|kolem)\s+0?(\d{1,2}):00(?!\s*hodin)", re.IGNORECASE)
_CZ_TIME_V_RE = re.compile(r"\b(v|ve)\s+0?(\d{1,2}):00(?!\s*hodin)", re.IGNORECASE)

# ŘADOVÉ ČÍSLOVKY U PATER (nález Martina 25. 9. 2026: „ve 2. patře" zní „ve druhéj patře").
# Pozor, dřívější závěr „řadové číslovky hlas zvládá sám" byl MYLNÝ — opíral se o přepis
# Whisperem, který si nespisovný tvar sám narovnal zpátky na „ve druhém".
# Rod tu řešit nemusíme (patro = střední) a pád poznáme z koncovky samotného jména,
# takže není potřeba rozebírat předložku. Jiných řadových číslovek se nedotýkáme —
# bez rodu následujícího jména („ve 2. řadě" × „ve 2. patře") by se tvar netrefil.
_CZ_ORD_STEM = {2: "druh", 4: "čtvrt", 5: "pát", 6: "šest", 7: "sedm", 8: "osm",
                9: "devát", 10: "desát", 11: "jedenáct", 12: "dvanáct", 13: "třináct",
                14: "čtrnáct", 15: "patnáct", 16: "šestnáct", 17: "sedmnáct",
                18: "osmnáct", 19: "devatenáct", 20: "dvacát"}
_CZ_ORD_SOFT = {1: "prvn", 3: "třet"}      # měkké skloňování: prvním, třetího…
_CZ_ORD_END = {"gen": ("ého", "ího"), "loc": ("ém", "ím"),
               "ins": ("ým", "ím"), "nom": ("é", "í")}
_CZ_PATRO_CASE = {"patře": "loc", "patra": "gen", "patrem": "ins", "patro": "nom"}
_CZ_ORD_PATRO_RE = re.compile(r"\b(\d{1,2})\.\s*(patře|patra|patrem|patro)\b", re.IGNORECASE)


def _cz_ordinal(n: int, case: str) -> str:
    """Řadová číslovka 1–20 v daném pádě, tvar pro střední/mužský neživotný rod."""
    if n in _CZ_ORD_SOFT:
        return _CZ_ORD_SOFT[n] + _CZ_ORD_END[case][1]
    if n in _CZ_ORD_STEM:
        return _CZ_ORD_STEM[n] + _CZ_ORD_END[case][0]
    return ""


def _cz_num_oblique(n: int, case: str) -> str:
    """Číslovka 2–99 v daném nepřímém pádě. Prázdný řetězec = nesaháme na to."""
    if n < 2 or n > 99:
        return ""
    if n in _CZ_NUM_OBL:
        return _CZ_NUM_OBL[n][case]
    if n in _CZ_NUM_5_19:
        return _CZ_NUM_5_19[n]
    tens, unit = divmod(n, 10)
    if unit == 0:
        return _CZ_TENS[tens]
    if unit == 1:
        return ""          # „s dvaceti jedním/jednou" — tvar závisí na rodu, nehádáme
    return _CZ_TENS[tens] + " " + _cz_num_oblique(unit, case)


def _cz_prep_form(prep: str, word: str) -> str:
    """Vokalizace předložky před číslovkou: „se čtyřmi", ale „s pěti"; „ve dvou",
    ale „v šesti". Pravidlo se u „s/z" a „v/k" liší — proto dvě větve."""
    short = prep.lower()[0]
    if short not in "szvk":
        return prep
    w = word.lower()
    cluster = len(w) >= 2 and w[0] not in _CZ_VOWELS and w[1] not in _CZ_VOWELS
    if short in "sz":
        vocalized = cluster or w[0] in "sšzž"
    else:
        vocalized = cluster or w[0] in ("v" if short == "v" else "kg")
    return short + "e" if vocalized else short


# ČÁSTKY (29. 9. 2026 — nález Martina a testera: „hroznej přízvuk, hlavně když čte číslice").
# Kontrola devíti částek na produkčním hlasu: verze napsaná SLOVY byla správně u všech
# devíti, verze číslicí u tří špatně (150, 550, 1 250) — a u 250 se hlas spletl jednou
# a podruhé ne, takže to ani není spolehlivě opakovatelné. Nemá cenu hádat, které číslo
# hlas zvládne; posíláme mu rovnou slova a nemá co zkazit.
# Měna se NEPŘEVÁDÍ: „Kč" hlas čte jako „korun" správně a skloňování podle počtu
# („koruna/koruny/korun") by byla další příležitost k chybě.
_CZ_JEDNOTKY = ("", "jedna", "dvě", "tři", "čtyři", "pět", "šest", "sedm", "osm", "devět")
_CZ_NACT = ("deset", "jedenáct", "dvanáct", "třináct", "čtrnáct", "patnáct",
            "šestnáct", "sedmnáct", "osmnáct", "devatenáct")
_CZ_DESITKY = ("", "", "dvacet", "třicet", "čtyřicet", "padesát",
               "šedesát", "sedmdesát", "osmdesát", "devadesát")
# Stovky a tisíce mají v češtině tři různé vzory — proto vypsané, ne skládané.
_CZ_STOVKY = ("", "sto", "dvě stě", "tři sta", "čtyři sta", "pět set",
              "šest set", "sedm set", "osm set", "devět set")
_CZ_TISICE = ("", "tisíc", "dva tisíce", "tři tisíce", "čtyři tisíce", "pět tisíc",
              "šest tisíc", "sedm tisíc", "osm tisíc", "devět tisíc")
# Číslo s mezerou/nbsp jako oddělovačem tisíců („1 250 Kč") i bez ní.
_CZ_CASTKA_RE = re.compile(
    r"(?<![\w.,])(\d{1,2}[  ]\d{3}|\d{1,4})\s*(Kč|CZK|korun[ay]?)\b", re.IGNORECASE)


def _cz_castka_slovy(n: int) -> str:
    """Číslo 100–9999 slovy, základní tvar. Mimo rozsah vrací ''."""
    if n < 100 or n > 9999:
        return ""
    casti = []
    tis, zbytek = divmod(n, 1000)
    if tis:
        casti.append(_CZ_TISICE[tis])
    sto, zbytek = divmod(zbytek, 100)
    if sto:
        casti.append(_CZ_STOVKY[sto])
    if 10 <= zbytek <= 19:
        casti.append(_CZ_NACT[zbytek - 10])
    else:
        des, jed = divmod(zbytek, 10)
        if des:
            casti.append(_CZ_DESITKY[des])
        if jed:
            casti.append(_CZ_JEDNOTKY[jed])
    return " ".join(casti)


def _cz_koruny_tvar(n: int) -> str:
    """Tvar slova koruna podle počtu: 1 koruna, 2–4 koruny, jinak korun.
    Rod tu NENÍ problém jako u obecných čísel — koruna je ženská, a tabulka
    `_CZ_JEDNOTKY` je ženská taky („jedna", „dvě"), takže to sedí."""
    if n % 100 in (11, 12, 13, 14):
        return "korun"
    posledni = n % 10
    if posledni == 1:
        return "koruna" if n == 1 else "korun"   # 21 korun, ne „21 koruna"
    if posledni in (2, 3, 4):
        return "koruny"
    return "korun"


def _cz_castky_for_speech(text: str) -> str:
    """Částku i měnu přepíše slovy: „250 Kč" → „dvě stě padesát korun".

    MĚNA SE PŘEVÁDÍ OD 1. 10. 2026 — mění to rozhodnutí z 29. 9., kdy se „Kč" nechávala
    být s odůvodněním, že ji hlas čte správně. Tester to vyvrátil: ze zkratky dělal „korn"
    ve třech nahrávkách z pěti. Měřením tří variant téže věty se ukázalo, kde je příčina:
      • „Kč" na konci věty   → „korn"
      • „Kč" uprostřed věty  → „korn" taky, takže to nedělá koncová pozice
      • hotové slovo „korun" → správně v obou pokusech
    Vadí tedy rozbalování zkratky, a to umíme udělat za hlas sami.
    """
    def _rep(m):
        n = int(re.sub(r"[  ]", "", m.group(1)))
        slovy = _cz_cislo_slovy(n) if n < 100 else _cz_castka_slovy(n)
        return f"{slovy} {_cz_koruny_tvar(n)}" if slovy else m.group(0)
    return _CZ_CASTKA_RE.sub(_rep, text)


# TELEFONY A DESETINNÁ ČÍSLA (1. 10. 2026 — nález testera v poslechovém kole):
#   „224 811 234"  hlas přečetl špatně
#   „1,4 metru"    špatná výslovnost
# Příčina je stejná jako u částek: posílali jsme číslice. Tester v A/B poslechu vybral
# u obou verzi SLOVY. Třetí nález („37 pokojů" znělo jako „třřřicetsedm") se neopravuje —
# v A/B označil obě verze za STEJNÉ, takže šlo o ojedinělé zakoktání hlasu, ne o vadu.
# Platí tím dál původní pravidlo: BEZ PŘEDLOŽKY SE ČÍSLOVKA NEMĚNÍ.
# `(?<!\d[  ])` brání tomu, aby se pravidlo chytlo uvnitř delšího čísla
# („1 234 567 890" by jinak dalo trojice 234/567/890).
_CZ_TELEFON_RE = re.compile(
    r"(?<![\w+])(?<!\d[  ])(\+420[  ]?)?(\d{3})[  ](\d{3})[  ](\d{3})(?![\d])")
# Jen 1–2 desetinná místa a za nimi nesmí být další číslice — ať se do toho nechytne
# anglický zápis tisíců („1,250"). Celá část do 999.
_CZ_DESETINNE_RE = re.compile(r"(?<![\w,.])(\d{1,3}),(\d{1,2})(?![\d.,])")


def _cz_cislo_slovy(n: int) -> str:
    """Celé číslo 0–999 slovy, základní tvar. Mimo rozsah vrací ''."""
    if n < 0 or n > 999:
        return ""
    if n == 0:
        return "nula"
    casti = []
    sto, zbytek = divmod(n, 100)
    if sto:
        casti.append(_CZ_STOVKY[sto])
    if 10 <= zbytek <= 19:
        casti.append(_CZ_NACT[zbytek - 10])
    else:
        des, jed = divmod(zbytek, 10)
        if des:
            casti.append(_CZ_DESITKY[des])
        if jed:
            casti.append(_CZ_JEDNOTKY[jed])
    return " ".join(casti)


def _cz_telefon_for_speech(text: str) -> str:
    """„224 811 234" → „dvě stě dvacet čtyři, osm set jedenáct, dvě stě třicet čtyři".
    Čte se po trojicích, jak se telefon diktuje; čárky dělají pauzy mezi skupinami."""
    def _rep(m):
        skupiny = [_cz_cislo_slovy(int(m.group(i))) for i in (2, 3, 4)]
        if not all(skupiny):
            return m.group(0)
        predvolba = "plus čtyři sta dvacet, " if m.group(1) else ""
        return predvolba + ", ".join(skupiny)
    return _CZ_TELEFON_RE.sub(_rep, text)


def _cz_desetinna_for_speech(text: str) -> str:
    """„1,4 metru" → „jedna celá čtyři metru", „2,1" → „dvě celé jedna",
    „5,5" → „pět celých pět", „1,05" → „jedna celá nula pět" (24. 11. 2026:
    dřív vždy „celá" a čísla s nulou za čárkou zůstávala číslicí)."""
    def _rep(m):
        cela, des = m.group(1), m.group(2)
        try:
            return tts_units.desetinne_slovy(cela, des) or m.group(0)
        except Exception:
            return m.group(0)
    return _CZ_DESETINNE_RE.sub(_rep, text)


# HOLÁ ČÍSLA BEZ PŘEDLOŽKY (1. 10. 2026, třetí poslechové kolo).
# MĚNÍ DŘÍVĚJŠÍ ROZHODNUTÍ: do teď platilo „bez předložky se číslovka nemění“, protože
# se 25. 9. zdálo, že 1. pád hlas čte správně. Tester to vyvrátil — „37 pokojů“ mu dvakrát
# znělo jako „třřřicccet“ — a v opakovaném A/B vybral verzi psanou SLOVY.
# (V kole 2 u téhle dvojice rozdíl neslyšel; rozhodlo až víc pokusů za sebou.)
#
# ⚠️ ROD: „dva/dvě“ a „jeden/jedna“ se řídí rodem počítaného jména, který z textu nepoznáme
# („dva pokoje“, ale „dvě lůžka“). Převádíme proto JEN čísla, jejichž tvar je na rodu
# nezávislý: končící na 0 a 5–9 a celou řadu 11–19. Čísla končící 1–4 zůstávají číslicí —
# raději občasné zakoktání než jistá chyba v rodě.
_CZ_HOLE_RE = re.compile(
    r"(?<![\w.,:/+-])(?<!\d[  ])(\d{1,3})(?![\d.,:/-])(?![  ]\d{3}\b)")


def _cz_rod_nezavisle(n: int) -> bool:
    """Má číslovka tvar nezávislý na rodě? (5–9, 11–19, 20, 25–30, …)"""
    if n < 5:
        return False
    if 10 <= n % 100 <= 19:
        return True
    return n % 10 not in (1, 2, 3, 4)


def _cz_hola_cisla_for_speech(text: str) -> str:
    """„Hotel má 37 pokojů“ → „Hotel má třicet sedm pokojů“. Běží jako POSLEDNÍ,
    až po časech, patrech, telefonech, částkách i předložkách — bere jen to, co zbylo."""
    def _rep(m):
        n = int(m.group(1))
        if not _cz_rod_nezavisle(n):
            return m.group(0)
        return _cz_cislo_slovy(n) or m.group(0)
    return _CZ_HOLE_RE.sub(_rep, text)


def _cz_numbers_for_speech(text: str) -> str:
    """Doplní číslovkám pád podle předložky, aby je hlas nečetl v 1. pádě.
    Volá se PŘED zjednodušením celých hodin — časy mají vlastní pravidla (viz výše)."""

    def _pair(m):
        """„od 7:00 do 10:00" → „od sedmi do deseti hodin" (hodin jen jednou, na konci)."""
        a, b = _cz_num_oblique(int(m.group(2)), "gen"), _cz_num_oblique(int(m.group(3)), "gen")
        return f"{m.group(1)} {a} do {b} hodin" if a and b else m.group(0)

    def _prep_time(m):
        w = _cz_num_oblique(int(m.group(2)), "gen")
        return f"{m.group(1)} {w} hodin" if w else m.group(0)

    def _v_time(m):
        return f"{m.group(1)} {int(m.group(2))} hodin"

    def _rep(m):
        prep, num = m.group(1), int(m.group(2))
        # „v 9 hodin" je 4. pád („v devět hodin"), ne 6. — na časy po „v/ve" nesaháme
        if prep.lower() in ("v", "ve") and m.string[m.end():].lstrip().lower().startswith("hodin"):
            return m.group(0)
        case = _CZ_PREP_CASE.get(prep.lower())
        word = _cz_num_oblique(num, case) if case else ""
        if not word:
            return m.group(0)
        out = _cz_prep_form(prep, word)
        if prep[0].isupper():
            out = out.capitalize()
        return out + " " + word

    def _patro(m):
        w = _cz_ordinal(int(m.group(1)), _CZ_PATRO_CASE[m.group(2).lower()])
        return f"{w} {m.group(2)}" if w else m.group(0)

    text = _CZ_TIME_PAIR_RE.sub(_pair, text)
    text = _CZ_TIME_PREP_RE.sub(_prep_time, text)
    text = _CZ_TIME_V_RE.sub(_v_time, text)
    text = _CZ_ORD_PATRO_RE.sub(_patro, text)
    # Telefon jako první z číselných pravidel — trojice číslic by jinak mohly spadnout
    # do částek nebo do pravidla pro předložky.
    text = _cz_telefon_for_speech(text)
    # Částky až po časech — „od 7:00 do 10:00" nesmí skončit v pravidle pro peníze.
    text = _cz_castky_for_speech(text)
    text = _cz_desetinna_for_speech(text)
    text = _CZ_NUM_RE.sub(_rep, text)
    # Holá čísla úplně nakonec — co si vzala pravidla výš, to už tu není.
    return _cz_hola_cisla_for_speech(text)


# ─────────────────────────────────────────────
# SLOVENŠTINA A POLŠTINA (25. 9. 2026) — tatáž vada jako v češtině. Ověřeno na produkci:
#   sk: „na 2. poschodí"   → hlas řekl „na druhej poschodí"    (správně „na druhom")
#   pl: „z 4 gwiazdkami"   → hlas řekl „z czterech gwiazdkami" (správně „z czterema")
#   ru: „с 4 звёздами"     → hlas řekl „с четырёх звёздами"    (správně „с четырьмя")
# Germánské a románské jazyky vadu NEMAJÍ — číslovka se v nich nemění (ověřeno en/de/es).
#
# Struktura je stejná jako u češtiny, ale mechanicky se přenést NEDÁ:
#   • v sk/pl se skloňují i číslovky od 5 výš (čeština má jeden tvar „pěti" pro vše),
#   • polské „z" je DVOJZNAČNÉ (2. i 7. pád) — proto ho bereme jen tehdy, když pád
#     prozradí koncovka následujícího jména („-ami"/„-mi" = 7. pád). Jinak necháme být.
#   • ČASY se v sk/pl říkají řadovou číslovkou („od siedmej", „o ôsmej"), ne jako v češtině
#     („od sedmi") → časů se v těchto jazycích NEDOTÝKÁME, zůstává dnešní chování.
#   • Ruština a ukrajinština zatím NE: nepravidelné 7. pády desítek (пятьюдесятью…) by se
#     naslepo netrefily a rodilého mluvčího na kontrolu nemáme.
# ─────────────────────────────────────────────

_SLAV = {
    "sk": {
        # 2/3/4 mají vlastní tvary
        "obl": {2: {"gen": "dvoch", "dat": "dvom", "loc": "dvoch", "ins": "dvoma"},
                3: {"gen": "troch", "dat": "trom", "loc": "troch", "ins": "tromi"},
                4: {"gen": "štyroch", "dat": "štyrom", "loc": "štyroch", "ins": "štyrmi"}},
        # od 5 výš se tvoří pravidelně ze kmene: piat+ich, piat+im, piat+imi
        "stems": {5: "piat", 6: "šiest", 7: "siedm", 8: "ôsm", 9: "deviat", 10: "desiat",
                  11: "jedenást", 12: "dvanást", 13: "trinást", 14: "štrnást", 15: "pätnást",
                  16: "šestnást", 17: "sedemnást", 18: "osemnást", 19: "devätnást",
                  20: "dvadsiat", 30: "tridsiat", 40: "štyridsiat", 50: "päťdesiat",
                  60: "šesťdesiat", 70: "sedemdesiat", 80: "osemdesiat", 90: "deväťdesiat"},
        "ends": {"gen": "ich", "dat": "im", "loc": "ich", "ins": "imi"},
        "prep": {"od": "gen", "do": "gen", "bez": "gen", "u": "gen", "z": "gen", "zo": "gen",
                 "okolo": "gen", "podľa": "gen", "počas": "gen", "vedľa": "gen",
                 "k": "dat", "ku": "dat", "vďaka": "dat", "proti": "dat", "kvôli": "dat",
                 "v": "loc", "vo": "loc", "pri": "loc",
                 "s": "ins", "so": "ins", "medzi": "ins", "nad": "ins", "pod": "ins",
                 "pred": "ins"},
        # Slovenština vokalizuje na -o, ne na -e jako čeština: so/zo/vo, a k→ku
        "vocal": {"s": "so", "z": "zo", "v": "vo", "k": "ku"},
        "amb": (),              # žádná dvojznačná předložka
    },
    "pl": {
        "obl": {2: {"gen": "dwóch", "dat": "dwóm", "loc": "dwóch", "ins": "dwoma"},
                3: {"gen": "trzech", "dat": "trzem", "loc": "trzech", "ins": "trzema"},
                4: {"gen": "czterech", "dat": "czterem", "loc": "czterech", "ins": "czterema"}},
        "stems": {5: "pięci", 6: "sześci", 7: "siedmi", 8: "ośmi", 9: "dziewięci",
                  10: "dziesięci", 11: "jedenast", 12: "dwunast", 13: "trzynast",
                  14: "czternast", 15: "piętnast", 16: "szesnast", 17: "siedemnast",
                  18: "osiemnast", 19: "dziewiętnast", 20: "dwudziest", 30: "trzydziest",
                  40: "czterdziest", 50: "pięćdziesięci", 60: "sześćdziesięci",
                  70: "siedemdziesięci", 80: "osiemdziesięci", 90: "dziewięćdziesięci"},
        "ends": {"gen": "u", "dat": "u", "loc": "u", "ins": "oma"},
        "prep": {"od": "gen", "do": "gen", "bez": "gen", "u": "gen", "według": "gen",
                 "obok": "gen", "koło": "gen", "podczas": "gen",
                 "ku": "dat", "dzięki": "dat", "przeciw": "dat",
                 "w": "loc", "we": "loc", "przy": "loc",
                 "przed": "ins", "nad": "ins", "pod": "ins", "między": "ins",
                 "z": "ins", "ze": "ins"},
        "vocal": None,          # „z dwoma", „w dwóch" — předložka se před číslovkou nemění
        "amb": ("z", "ze"),     # 2. i 7. pád → bereme jen při jasné koncovce jména
    },
}

# Řadové číslovky u pater — jen slovenština („poschodie" je stejně jako české „patro"
# střední rod a pád prozradí koncovka). Polština „na 2. piętrze" čte správně sama.
_SK_ORD = {1: "prv", 2: "druh", 4: "štvrt", 5: "piat", 6: "šiest", 7: "siedm", 8: "ôsm",
           9: "deviat", 10: "desiat", 11: "jedenást", 12: "dvanást"}
# Slovenský RYTMICKÝ ZÁKON: po dlouhé slabice se koncovka krátí — „druhého", ale
# „piateho" (ia je dlouhé), „šiesteho", „ôsmeho", „jedenásteho". Kmeny s dlouhou
# slabikou proto berou zkrácenou sadu koncovek.
_SK_ORD_DLOUHE = {"piat", "šiest", "siedm", "ôsm", "deviat", "desiat", "jedenást", "dvanást"}
_SK_ORD_END = {"gen": "ého", "loc": "om", "ins": "ým", "nom": "é"}
_SK_ORD_END_KRAT = {"gen": "eho", "loc": "om", "ins": "ym", "nom": "e"}
_SK_ORD_3 = {"gen": "tretieho", "loc": "treťom", "ins": "tretím", "nom": "tretie"}
_SK_POSCH_CASE = {"poschodí": "loc", "poschodia": "gen", "poschodím": "ins",
                  "poschodie": "nom"}
_SK_POSCH_RE = re.compile(r"\b(\d{1,2})\.\s*(poschodí|poschodia|poschodím|poschodie)\b",
                          re.IGNORECASE)
# 7. pád množného čísla se v sk i pl pozná podle koncovky — to je náš záchytný bod
# u dvojznačných předložek.
_INS_KONCOVKA_RE = re.compile(r"^[\wáäčďéíĺľňóôŕšťúýžąćęłńóśźż]+(ami|mi)$", re.IGNORECASE)


def _slav_num_oblique(lang: str, n: int, case: str) -> str:
    cfg = _SLAV[lang]
    if n < 2 or n > 99:
        return ""
    if n in cfg["obl"]:
        return cfg["obl"][n][case]
    if n in cfg["stems"]:
        return cfg["stems"][n] + cfg["ends"][case]
    tens, unit = divmod(n, 10)
    if unit in (0, 1):      # 21/31… závisí na rodu, nehádáme
        return ""
    return (cfg["stems"][tens * 10] + cfg["ends"][case] + " "
            + _slav_num_oblique(lang, unit, case))


def _slav_numbers_for_speech(lang: str, text: str) -> str:
    """Pád číslovek podle předložky pro sk/pl. Časů se nedotýká (viz poznámka výše)."""
    cfg = _SLAV.get(lang)
    if not cfg:
        return text
    preps = sorted(cfg["prep"], key=len, reverse=True)
    rx = re.compile(r"\b(" + "|".join(re.escape(p) for p in preps) + r")\s+(\d{1,2})"
                    r"(?![\d:])(?!,\d)(?!\.\s*\w)(?!\s\d)", re.IGNORECASE)

    def _rep(m):
        prep, num = m.group(1), int(m.group(2))
        # Dvojznačná předložka („z") — vezmeme ji jen tehdy, když následující jméno
        # samo prozradí 7. pád koncovkou -ami/-mi. Jinak raději necháme číslici.
        if prep.lower() in cfg["amb"]:
            dalsi = (m.string[m.end():].strip().split(" ") or [""])[0].strip(".,;:!?")
            if not _INS_KONCOVKA_RE.match(dalsi or ""):
                return m.group(0)
        word = _slav_num_oblique(lang, num, cfg["prep"][prep.lower()])
        if not word:
            return m.group(0)
        out = prep.lower()
        vocal = cfg["vocal"]
        if vocal and out in vocal:
            w = word.lower()
            cluster = len(w) >= 2 and w[0] not in _CZ_VOWELS and w[1] not in _CZ_VOWELS
            if cluster or w[0] in ("sšzž" if out in "sz" else ("v" if out == "v" else "kg")):
                out = vocal[out]
        if prep[0].isupper():
            out = out.capitalize()
        return out + " " + word

    text = rx.sub(_rep, text)

    if lang == "sk":
        def _posch(m):
            n, jmeno = int(m.group(1)), m.group(2)
            case = _SK_POSCH_CASE[jmeno.lower()]
            if n == 3:
                w = _SK_ORD_3[case]
            elif n in _SK_ORD:
                stem = _SK_ORD[n]
                konc = _SK_ORD_END_KRAT if stem in _SK_ORD_DLOUHE else _SK_ORD_END
                w = stem + konc[case]
            else:
                return m.group(0)
            return f"{w} {jmeno}"
        text = _SK_POSCH_RE.sub(_posch, text)
    return text


class GuestTTSRequest(BaseModel):
    text: str
    language: Optional[str] = None  # informativní; hlas je vícejazyčný
    hotel_id: Optional[str] = None  # pro měření nákladů per hotel
    device_id: Optional[str] = None # limit per zařízení (hotelová WiFi = jedna IP)
    test: Optional[dict] = None     # ladění hlasu — JEN zkušební verze, ostrá pole ignoruje

# Ladění hlasu na zkušební verzi (29. 11. 2026, „zní jako robot“): poslechové varianty se
# generují přes stejný endpoint, jen s jiným hlasem / modelem / nastavením. Ostrá verze
# pole `test` nečte vůbec; i na zkušební projdou jen hodnoty z povolených seznamů a mezí.
# Očista hodnot: tts_contacts.test_params (testy v test_tts_contacts.py).

@app.post("/api/guest/tts")
async def guest_tts(req: GuestTTSRequest, request: Request):
    """Převede text odpovědi na řeč (MP3). Rate-limit proti zneužití nákladů."""
    _rl_key = (req.device_id or "").strip()[:64] or _client_ip(request)
    # 60 za minutu: od 24. 11. 2026 se dlouhá odpověď čte celá, po částech (víc volání).
    if not _rate_limit_ok("tts:" + _rl_key, max_hits=60):
        raise HTTPException(429, "Příliš mnoho požadavků na hlas. Zkuste to za chvíli.")
    # Strop i na IP adresu — vymyšlené „device_id“ limit výše obejde (noční zkouška 24. 11. 2026).
    if not _rate_limit_ok("tts-ip:" + _client_ip(request), max_hits=120):
        raise HTTPException(429, "Příliš mnoho požadavků na hlas. Zkuste to za chvíli.")
    # Hlas je placená služba: čteme jen pro existující hotel, ne pro kohokoli z internetu.
    _thid, _th = _resolve_hotel(db_load(), (req.hotel_id or "").strip())
    if not _th:
        raise HTTPException(404, "Hotel nenalezen")
    text = (req.text or "").strip()
    if not text:
        raise HTTPException(400, "Prázdný text")
    if len(text) > _TTS_MAX_CHARS:
        text = text[:_TTS_MAX_CHARS]
    # Výslovnost časů (7. 8. 2026, tester: „7:00" četlo jako 'sedm dvojtečka nula nula').
    # Celé hodiny zjednodušíme na číslo — „od 7:00 do 10:00" → „od 7 do 10", což zní
    # přirozeně v každém jazyce. Necelé časy (7:30) TTS čte obstojně, ty neměníme.
    import re as _re2
    # Čeština jde PRVNÍ — potřebuje ještě vidět „23:00" jako čas, aby z toho udělala
    # „do dvaceti tří hodin". Co si vezme, to už níž nezbyde; zbytek (ostatní jazyky)
    # dořeší obecné zjednodušení celých hodin beze změny chování.
    _lang2 = (req.language or "").strip().lower()[:2]
    # Telefony, e-maily a weby ÚPLNĚ PRVNÍ, ve všech jazycích (27. 11. 2026, Durek: číslo
    # zapsané bez mezer a e-mail četla špatně). Na zápisu čísla v profilu hotelu nezáleží.
    try:
        text = tts_contacts.for_speech(text, _lang2)
    except Exception:
        logging.exception("tts_contacts selhal")
    if _lang2 == "cs":
        # Jednotky NEJDŘÍV („2,1 m" → „dvě celé jedna metru"), dokud u nich stojí číslice.
        try:
            text = tts_units.cz_units_for_speech(text)
        except Exception:
            logging.exception("tts_units selhal")
        text = _cz_numbers_for_speech(text)
    elif _lang2 in _SLAV:
        text = _slav_numbers_for_speech(_lang2, text)
    text = _re2.sub(r"\b0?(\d{1,2}):00\b", r"\1", text)
    _ek = _eleven_key()   # Railway proměnná, jinak klíč uložený v Nastavení administrace
    _tt = tts_contacts.test_params(req.test, _SEO_IS_STAGING)
    _e_voice = _tt["voice"] if (_tt.get("voice") and _tt.get("engine") != "openai") else _ELEVEN_VOICE
    _e_set = {"stability": 0.5, "similarity_boost": 0.75, **(_tt.get("voice_settings") or {})}
    _o_voice = _tt["voice"] if (_tt.get("engine") == "openai" and _tt.get("voice") in tts_contacts.TEST_OPENAI_VOICES) else _TTS_VOICE

    async def _say_eleven():
        async with httpx.AsyncClient(timeout=30) as client:
            return await client.post(
                f"https://api.elevenlabs.io/v1/text-to-speech/{_e_voice}",
                headers={"xi-api-key": _ek, "Content-Type": "application/json"},
                json={"text": text, "model_id": _tt.get("model") or _ELEVEN_MODEL,
                      "voice_settings": _e_set},
            )

    async def _say_openai():
        api_key = (os.getenv("OPENAI_API_KEY") or "").strip()
        if not api_key:
            return None
        async with httpx.AsyncClient(timeout=30) as client:
            return await client.post(
                "https://api.openai.com/v1/audio/speech",
                headers={"Authorization": f"Bearer {api_key}"},
                json={"model": _TTS_MODEL, "voice": _o_voice, "input": text,
                      "instructions": _tt.get("instructions") or _TTS_INSTRUCTIONS, "response_format": "mp3"},
            )

    prov = _tt.get("engine") or _TTS_PROVIDER
    if prov == "elevenlabs" and not _ek:
        prov = "openai"   # záloha: bez ElevenLabs klíče mluví OpenAI — hosté nikdy bez hlasu
    r = None
    if prov == "elevenlabs":
        try:
            r = await _say_eleven()
        except Exception as e:
            logging.warning("ElevenLabs TTS nedostupné: %s", str(e)[:150])
            r = None
        # Došlé kredity, propadlý tarif nebo výpadek ElevenLabs NESMÍ znamenat němého Alexe —
        # okamžitě a tiše přepneme na OpenAI. Host si ničeho nevšimne, jen se změní barva hlasu.
        # Při ladění hlasu se na zálohu NEPŘEPÍNÁ — chyba pokusné varianty musí být vidět.
        if _tt and (r is None or r.status_code != 200):
            raise HTTPException(502, "Pokusná varianta hlasu selhala: " + (r.text[:300] if r is not None else "bez odpovědi"))
        if r is None or r.status_code != 200:
            if r is not None:
                logging.warning("ElevenLabs TTS chyba %s: %s — přepínám na OpenAI",
                                r.status_code, r.text[:200])
            r = await _say_openai()
    else:
        r = await _say_openai()
        if r is None:
            raise HTTPException(400, "TTS není nakonfigurováno")
    if r is None or r.status_code != 200:
        if r is not None:
            logging.warning("TTS chyba %s: %s", r.status_code, r.text[:200])
        raise HTTPException(502, "TTS selhalo")
    if req.hotel_id:
        _log_ai_media_usage(req.hotel_id, tts_chars=len(text))
    from fastapi.responses import Response
    return Response(content=r.content, media_type="audio/mpeg",
                    headers={"Cache-Control": "no-store"})

# ─────────────────────────────────────────────
# Apaleo Connect (OAuth) — jednoklikové připojení hotelu (Apaleo Store ready)
# Flow: portál → /connect?token=… → Apaleo authorize → /callback → uložení refresh tokenu
# ─────────────────────────────────────────────
_APALEO_AUTHORIZE_URL = "https://identity.apaleo.com/connect/authorize"
# Rozšíření scopes (2. 8. 2026, plán re-submitu po zamítnutí — Apaleo výslovně chtělo
# „leverage Apaleo data"): setup.read = dropdown properties + auto-onboarding profilu
# + párování pokojů proti units; availability.read + offers.read = prodloužení pobytu
# s živou cenou + nabídka služeb. Vše read-only, bez PII, bez folios/invoices/accounting.
_APALEO_SCOPES = "offline_access reservations.read setup.read availability.read offers.read"

# Zápis do rezervace (9. 10. 2026, požadavek Apalea po certifikačním callu — přidání
# služeb, prodloužení pobytu; viz APALEO_ZAPIS_DO_REZERVACE_NAVRH.md). Scope se
# POŽADUJE jen za gatem: registrace aplikace v Apaleo Console ho musí mít povolený
# DŘÍV, než ho začneme chtít — jinak authorize vrátí invalid_scope a spadne každé
# nové připojení. Registrace scope povolený má (9. 10. 2026). Scope neplatí zpětně: každý
# hotel připojený starým souhlasem ho musí udělit znovu (portál ukazuje pms_needs_reconsent).
# Gate je proměnná prostředí, ne konstanta: stejný kód jede na stagingu i v produkci —
# staging zapne APALEO_REQUEST_WRITE_SCOPE=1 a otestuje souhlas na dev účtu, produkce
# zůstane čtecí, dokud nebudou hotové texty k souhlasu (listing, /apaleo) a Apaleo
# nebude o změně scope informováno.
_APALEO_WRITE_SCOPE = "reservations.manage"
_APALEO_REQUEST_WRITE_SCOPE = os.getenv("APALEO_REQUEST_WRITE_SCOPE", "").strip() == "1"

def _apaleo_scopes() -> str:
    """Scope string pro authorize — základ + zápis, je-li zapnutý."""
    if not _APALEO_REQUEST_WRITE_SCOPE:
        return _APALEO_SCOPES
    # Certifikace Apalea: žádat jen nutná oprávnění. Všechna volání nabídek (offers, service-offers)
    # pokrývá reservations.manage, offers.read je s ním nadbytečné. availability.read zůstává —
    # /availability/v1/services jiné oprávnění nebere.
    return " ".join(x for x in _APALEO_SCOPES.split() if x != "offers.read") + " " + _APALEO_WRITE_SCOPE

def _apaleo_has_write_scope(h: dict, db: dict = None) -> bool:
    """Udělil hotel při souhlasu scope pro zápis? Udělený scope se ukládá z token
    odpovědi do pms_scope; skupinové hotely ho čtou z vlastníka tokenu (pms_token_ref).
    Starý souhlas bez uloženého scope = False — to je stav „připojeno, chybí oprávnění"."""
    src = h
    if not h.get("pms_refresh_token") and h.get("pms_token_ref"):
        if db is None:
            db = db_load()
        src = (db.get("hotels") or {}).get(h["pms_token_ref"]) or {}
    return _APALEO_WRITE_SCOPE in (src.get("pms_scope") or "").split()

def _pms_hotel_ctx(h: dict, settings: dict, db: dict = None) -> dict:
    """Kopie hotelu s doplněnými app-level credentials pro pms vrstvu (Connect režim).
    Skupinové hotely (aktivované hromadně z jednoho Apaleo účtu) NEMAJÍ vlastní refresh
    token — odkazují přes pms_token_ref na hotel, který OAuth udělal. Token v Apaleu
    ROTUJE, proto smí žít jen na JEDNOM místě; rotace se ukládá vlastníkovi
    (_persist_rotated_refresh_token čte _token_owner)."""
    _ph = dict(h)
    if not _ph.get("pms_refresh_token") and _ph.get("pms_token_ref") and db:
        _owner = (db.get("hotels") or {}).get(_ph["pms_token_ref"]) or {}
        if _owner.get("pms_refresh_token"):
            _ph["pms_refresh_token"] = _owner["pms_refresh_token"]
            _ph["_token_owner"] = _ph["pms_token_ref"]
    if _ph.get("pms_refresh_token"):
        _ph["_apaleo_app_client_id"] = settings.get("apaleo_client_id", "")
        _ph["_apaleo_app_client_secret"] = settings.get("apaleo_client_secret", "")
    return _ph

def _apaleo_prefill_profile(db, hid: str, setup: dict) -> dict:
    """Auto-onboarding ze setup.read: doplní JEN PRÁZDNÁ pole profilu hotelu
    (počet lůžek, check-in/out časy) + uloží počet pokojů. Vrací, co se doplnilo."""
    h = db["hotels"].get(hid)
    if not h or not setup:
        return {}
    filled = {}
    if not h.get("bed_count") and setup.get("beds"):
        h["bed_count"] = int(setup["beds"])
        filled["bed_count"] = int(setup["beds"])
    if not h.get("checkin_time") and setup.get("checkin_time"):
        h["checkin_time"] = setup["checkin_time"]
        filled["checkin_time"] = setup["checkin_time"]
    if not h.get("checkout_time") and setup.get("checkout_time"):
        h["checkout_time"] = setup["checkout_time"]
        filled["checkout_time"] = setup["checkout_time"]
    if setup.get("unit_count"):
        h["pms_unit_count"] = int(setup["unit_count"])
    return filled

@app.get("/api/pms/apaleo/connect")
def apaleo_connect(token: str, request: Request):
    """Start OAuth: přesměruje hotel (přihlášený portál tokenem) na Apaleo souhlas."""
    from fastapi.responses import RedirectResponse
    h = find_hotel_by_token(token)
    if not h:
        raise HTTPException(403, "Neplatný přístupový token")
    s = db_get_settings()
    client_id = (s.get("apaleo_client_id") or "").strip()
    if not client_id:
        raise HTTPException(400, "Apaleo Connect není nakonfigurováno (APALEO_CLIENT_ID)")
    # CSRF ochrana: náhodný state uložený u hotelu (platnost 15 min)
    state = uuid.uuid4().hex
    db = db_load()
    hid = h.get("id")
    db["hotels"][hid]["pms_oauth_state"] = state
    db["hotels"][hid]["pms_oauth_state_at"] = datetime.utcnow().isoformat()
    db_save(db)
    redirect_uri = f"{get_base_url(request)}/api/pms/apaleo/callback"
    from urllib.parse import urlencode
    q = urlencode({"response_type": "code", "client_id": client_id,
                   "redirect_uri": redirect_uri, "scope": _apaleo_scopes(), "state": state,
                   "prompt": "consent"})  # vynutí consent obrazovku i při opakovaném připojení
    return RedirectResponse(f"{_APALEO_AUTHORIZE_URL}?{q}")

def _apaleo_picker_html(props: list, hotel_token: str, portal_url: str, selected: str = "") -> str:
    """Výběr property přímo na potvrzovací stránce po OAuth. U účtu s více properties se
    zobrazuje VŽDY a hotel ho musí POTVRDIT (rozhodnutí Martina 1. 8. — stránka dřív jen
    blikla a přesměrovala, řetězec neměl šanci volbu zkontrolovat). Dřívější volba je
    předvybraná → potvrzení = 1 klik. Ukládá přes select-property (validace+prefill)."""
    _opts = "".join(
        f'<option value="{p["code"]}"{" selected" if p["code"] == selected else ""}>'
        + f'{(p["name"] or p["code"])} ({p["code"]})'
        + (" — test" if p.get("status") == "Test" else "") + "</option>"
        for p in props)
    return f"""
<div style="margin-top:20px;background:#15161a;border:1px solid #2a2c36;border-radius:12px;padding:16px">
<div style="font-size:13px;font-weight:700;margin-bottom:10px">{"Confirm your property" if selected else "Select your property"}</div>
<select id="prp" style="width:100%;background:#1e1f25;border:1px solid #2a2c36;border-radius:8px;color:#e6e4df;font-size:14px;padding:10px">
<option value="">— select your hotel —</option>{_opts}</select>
<button onclick="saveProp()" style="margin-top:12px;background:#2c5fae;color:#fff;border:none;padding:10px 22px;border-radius:8px;font-weight:700;font-size:14px;cursor:pointer">{"Confirm property" if selected else "Save property"}</button>
<p id="prp-msg" style="font-size:12px;color:#a9adc1;margin:8px 0 0"></p>
{_apaleo_activate_section(props, selected) if len(props) > 1 else ""}
<script>
async function saveProp(){{
  var v=document.getElementById('prp').value, m=document.getElementById('prp-msg');
  if(!v){{m.textContent='Please select your hotel first.';return;}}
  m.textContent='Saving…';
  try{{
    var r=await fetch('/api/pms/apaleo/select-property',{{method:'POST',
      headers:{{'Content-Type':'application/json'}},
      body:JSON.stringify({{token:'{hotel_token}',property_code:v}})}});
    var d=await r.json();
    if(d.status==='ok'&&d.valid){{
      m.textContent='Saved ✓';
      var act=document.getElementById('act-box');
      if(!act||!document.querySelectorAll('.prp-act:checked').length){{location.href='{portal_url}';}}
    }}
    else{{m.textContent=d.message||'Saving failed — please try again.';}}
  }}catch(e){{m.textContent='Saving failed: '+e.message;}}
}}
async function activateProps(){{
  var boxes=[].slice.call(document.querySelectorAll('.prp-act:checked'));
  var codes=boxes.map(function(c){{return c.value;}});
  var res=document.getElementById('act-res');
  if(!codes.length){{res.textContent='Tick at least one property first.';return;}}
  res.textContent='Creating hotels… this can take a moment.';
  try{{
    var r=await fetch('/api/pms/apaleo/activate-properties',{{method:'POST',
      headers:{{'Content-Type':'application/json'}},
      body:JSON.stringify({{token:'{hotel_token}',property_codes:codes}})}});
    var d=await r.json();
    var out='';
    (d.created||[]).forEach(function(c){{
      out+='<div style="margin:5px 0">✅ <b>'+c.name+'</b> ('+c.code+') — '
        +'<a style="color:#7fb2ff" target="_blank" href="/portal?token='+c.hotel_token+'">open portal & print materials</a></div>';
    }});
    (d.skipped||[]).forEach(function(s){{
      var rs={{this_hotel:'this hotel',already_active:'already active',not_in_account:'not in account'}};
      out+='<div style="margin:5px 0;color:#6b6f8e">⏭ '+s.code+' — '+(rs[s.reason]||s.reason)+'</div>';
    }});
    res.innerHTML=(out||'Nothing created.')+((d.created||[]).length?
      '<p style="color:#a9adc1;margin-top:8px">Each hotel now has its own guest app, portal, pre-filled profile and print materials. Billing for the group will be arranged with you separately.</p>':'');
  }}catch(e){{res.textContent='Failed: '+e.message;}}
}}
</script></div>"""

def _apaleo_activate_section(props: list, selected: str) -> str:
    """Checkboxy „aktivujte i další hotely účtu" na potvrzovací stránce (skupiny/řetězce)."""
    _boxes = "".join(
        f'<label style="display:block;font-size:13px;margin:5px 0;color:#e6e4df;cursor:pointer">'
        f'<input type="checkbox" class="prp-act" value="{p["code"]}" style="margin-right:8px">'
        f'{(p["name"] or p["code"])} ({p["code"]})'
        + (" — test" if p.get("status") == "Test" else "") + "</label>"
        for p in props if p["code"] != selected)
    return f"""
<div id="act-box" style="margin-top:16px;border-top:1px solid #2a2c36;padding-top:13px;text-align:left">
<div style="font-size:13px;font-weight:700;margin-bottom:4px">Run more hotels on this account?</div>
<p style="font-size:12px;color:#a9adc1;margin:0 0 8px">Tick the properties to activate — each gets its own guest app, portal, profile pre-filled from Apaleo, and print materials. No extra Apaleo consent needed.</p>
{_boxes}
<button onclick="activateProps()" style="margin-top:10px;background:transparent;border:1px solid #2c5fae;color:#7fb2ff;padding:9px 18px;border-radius:8px;font-weight:700;font-size:13px;cursor:pointer">Activate selected hotels</button>
<div id="act-res" style="font-size:12.5px;margin-top:8px"></div>
</div>"""

def _pricing_price_for_beds(beds: int, s: dict) -> int:
    """Měsíční cena hotelu dle počtu lůžek (stejný vzorec jako registrace/faktury)."""
    base = int(s.get("pricing_base", 199))
    threshold = int(s.get("pricing_threshold", 100))
    per_bed = float(s.get("pricing_per_bed", 2))
    return int(base if (beds or 0) <= threshold else base + (beds - threshold) * per_bed)

def _group_discount_pct(n_hotels: int, s: dict) -> int:
    """Množstevní sleva pro skupiny. Rozhodnutí Martina 1. 8. 2026: ZATÍM ŽÁDNÁ
    (výchozí 0 %) — mechanismus zůstává, zapne se nastavením group_discount_pct
    (+ group_discount_min_hotels) v Settings."""
    try:
        min_h = int(s.get("group_discount_min_hotels", 3))
        pct = int(s.get("group_discount_pct", 0))
    except (TypeError, ValueError):
        min_h, pct = 3, 0
    return pct if n_hotels >= min_h and pct > 0 else 0

@app.get("/api/pms/apaleo/connect-register")
def apaleo_connect_register(request: Request):
    """FLOW 3 fáze 2 — „Registrovat přes Apaleo": OAuth PŘED vyplněním formuláře.
    Založí pending registraci (drží state; po callbacku token + seznam properties,
    TTL 24 h, pak se maže vč. tokenu) a pošle na Apaleo souhlas."""
    s = db_get_settings()
    client_id = (s.get("apaleo_client_id") or "").strip()
    if not client_id:
        raise HTTPException(400, "Apaleo Connect není nakonfigurováno (APALEO_CLIENT_ID)")
    reg_id = str(uuid.uuid4())
    state = "reg" + uuid.uuid4().hex
    db = db_load()
    regs = db.setdefault("pending_apaleo_regs", {})
    regs[reg_id] = {"id": reg_id, "state": state, "status": "oauth",
                    "created_at": datetime.utcnow().isoformat()}
    db_save(db)
    from fastapi.responses import RedirectResponse
    from urllib.parse import urlencode
    q = urlencode({"response_type": "code", "client_id": client_id,
                   "redirect_uri": f"{get_base_url(request)}/api/pms/apaleo/callback",
                   "scope": _apaleo_scopes(), "state": state, "prompt": "consent"})
    return RedirectResponse(f"{_APALEO_AUTHORIZE_URL}?{q}")

async def _apaleo_registration_callback(request: Request, code: str, reg: dict, db: dict, _page):
    """Callback větev pro registraci přes Apaleo: výměna kódu, načtení properties
    (vč. lůžek ze setup.read pro férovou cenu na formuláři) a přesměrování na
    /apaleo-register. Token žije v pending registraci max 24 h."""
    from fastapi.responses import RedirectResponse
    try:
        started = datetime.fromisoformat(reg.get("created_at", "2000-01-01"))
        if (datetime.utcnow() - started).total_seconds() > 900:
            return _page("Session expired", "The sign-up took too long. Please start again.", ok=False)
    except Exception:
        pass
    s = db_get_settings()
    client_id = (s.get("apaleo_client_id") or "").strip()
    client_secret = (s.get("apaleo_client_secret") or "").strip()
    basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    async with httpx.AsyncClient(timeout=15.0) as client:
        r = await client.post("https://identity.apaleo.com/connect/token",
            headers={"Authorization": f"Basic {basic}", "Content-Type": "application/x-www-form-urlencoded"},
            data={"grant_type": "authorization_code", "code": code,
                  "redirect_uri": f"{get_base_url(request)}/api/pms/apaleo/callback"})
    if r.status_code != 200:
        logging.warning("Apaleo reg-callback token exchange selhal: %s %s", r.status_code, r.text[:200])
        return _page("Sign-up failed", "Apaleo did not accept the authorization. Please try again.", ok=False)
    tok = r.json()
    refresh_token = tok.get("refresh_token", "")
    if not refresh_token:
        return _page("Missing refresh token", "Apaleo did not grant offline access. Please contact support@smartestguide.com.", ok=False)
    # Pseudo-hotel kontext jen pro čtení properties/setup přes pending token
    _ph = {"id": "reg:" + reg["id"], "pms_refresh_token": refresh_token,
           "_apaleo_app_client_id": client_id, "_apaleo_app_client_secret": client_secret}
    props = await pms_layer.apaleo_list_properties(_ph) or []
    if not props:
        return _page("No properties found", "We could not read any properties from your Apaleo account. Please contact support@smartestguide.com.", ok=False)
    # Lůžka + časy pro prvních 20 properties (cena na formuláři); víc = doplní se po založení
    async def _enrich(p):
        try:
            setup = await pms_layer.apaleo_get_setup(dict(_ph), p["code"])
        except Exception:
            setup = None
        try:
            detail = await pms_layer.apaleo_get_property(dict(_ph), p["code"])
        except Exception:
            detail = None
        return {**p, "beds": (setup or {}).get("beds") or 0,
                "checkin_time": (setup or {}).get("checkin_time") or "",
                "checkout_time": (setup or {}).get("checkout_time") or "",
                "unit_count": (setup or {}).get("unit_count") or 0,
                "room_types": (setup or {}).get("room_types") or [],
                "address": (detail or {}).get("address") or "",
                "city": (detail or {}).get("city") or "",
                "country": (detail or {}).get("country") or "",
                "description": (detail or {}).get("description") or "",
                "currency": (detail or {}).get("currency") or ""}
    enriched = list(await asyncio.gather(*[_enrich(p) for p in props[:20]]))
    enriched += [{**p, "beds": 0, "checkin_time": "", "checkout_time": "", "unit_count": 0}
                 for p in props[20:]]
    if _ph.get("_new_refresh_token"):
        refresh_token = _ph["_new_refresh_token"]
    reg.update({"status": "form", "refresh_token": refresh_token, "properties": enriched,
                "scope": tok.get("scope", ""),   # udělený scope → při založení hotelu do pms_scope
                "token_at": datetime.utcnow().isoformat()})
    reg.pop("state", None)   # state je jednorázový
    db["pending_apaleo_regs"][reg["id"]] = reg
    db_save(db)
    return RedirectResponse(f"{get_base_url(request)}/apaleo-register?reg={reg['id']}")

@app.get("/api/pms/apaleo/callback")
async def apaleo_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    """Návrat z Apaleo: výměna kódu za tokeny, uložení k hotelu dle state."""
    def _page(title, body, ok=True, portal_url="", extra=""):
        color = "#2ecc87" if ok else "#ff4f6a"
        back = (f'<a href="{portal_url}" style="display:inline-block;margin-top:22px;background:#2c5fae;color:#fff;'
                f'text-decoration:none;padding:11px 24px;border-radius:9px;font-weight:700;font-size:14px">← Back to your portal</a>'
                if portal_url else
                '<p style="margin-top:22px;font-size:13px;color:#6b6f8e">You can close this window and return to your SMARTEST GUIDE portal.</p>')
        # Auto-redirect vynechat, když stránka obsahuje interakci (výběr property)
        redirect = (f'<p style="margin-top:10px;font-size:12px;color:#6b6f8e">Returning automatically in <span id="cd">6</span> s…</p>'
                    f'<script>var c=6,e=document.getElementById("cd");setInterval(function(){{c--;if(e)e.textContent=c;'
                    f'if(c<=0)location.href="{portal_url}";}},1000);</script>' if (portal_url and ok and not extra) else "")
        return HTMLResponse(f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title></head>
<body style="font-family:sans-serif;background:#15161a;color:#e6e4df;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0">
<div style="max-width:460px;padding:36px;text-align:center;background:#1e1f25;border-radius:16px">
<div style="font-weight:800;font-size:15px;letter-spacing:.02em;margin-bottom:18px">SMARTEST GUIDE<span style="display:inline-block;width:6px;height:6px;border-radius:50%;background:#2fd0d8;margin-left:3px"></span></div>
<div style="font-size:40px;margin-bottom:12px">{"✅" if ok else "⚠️"}</div>
<h2 style="color:{color};margin:0 0 10px">{title}</h2>
<p style="line-height:1.6;color:#a9adc1">{body}</p>
{extra}
{back}
{redirect}
</div></body></html>""")
    if error:
        return _page("Connection failed", f"Apaleo returned an error: {error}. Please start the connection again from your portal.", ok=False)
    if not (code and state):
        return _page("Invalid request", "Missing authorization code or state. Please start the connection again from your portal.", ok=False)
    # Najdi hotel podle state (a zkontroluj stáří)
    db = db_load()
    # Registrace přes Apaleo (FLOW 3 fáze 2): state může patřit PENDING REGISTRACI, ne hotelu
    for _r in list((db.get("pending_apaleo_regs") or {}).values()):
        if _r.get("state") == state:
            return await _apaleo_registration_callback(request, code, _r, db, _page)
    hid, h = None, None
    for _id, _h in db["hotels"].items():
        if _h.get("pms_oauth_state") == state:
            hid, h = _id, _h
            break
    if not h:
        return _page("Invalid state", "Security check failed. Please start the connection again from your portal.", ok=False)
    portal_url = f"{get_base_url(request)}/portal?token={h.get('hotel_token','')}" if h.get("hotel_token") else ""
    try:
        started = datetime.fromisoformat(h.get("pms_oauth_state_at", "2000-01-01"))
        if (datetime.utcnow() - started).total_seconds() > 900:
            return _page("Session expired", "The connection took too long. Please start again from your portal.", ok=False, portal_url=portal_url)
    except Exception:
        pass
    s = db_get_settings()
    client_id = (s.get("apaleo_client_id") or "").strip()
    client_secret = (s.get("apaleo_client_secret") or "").strip()
    redirect_uri = f"{get_base_url(request)}/api/pms/apaleo/callback"
    basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    async with httpx.AsyncClient(timeout=15.0) as client:
        r = await client.post("https://identity.apaleo.com/connect/token",
            headers={"Authorization": f"Basic {basic}", "Content-Type": "application/x-www-form-urlencoded"},
            data={"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri})
    if r.status_code != 200:
        logging.warning("Apaleo callback token exchange selhal: %s %s", r.status_code, r.text[:200])
        return _page("Token exchange failed", "Apaleo did not accept the authorization code. Please try again, or contact support@smartestguide.com.", ok=False, portal_url=portal_url)
    tok = r.json()
    refresh_token = tok.get("refresh_token", "")
    if not refresh_token:
        return _page("Missing refresh token", "Apaleo did not grant offline access. Please contact support@smartestguide.com.", ok=False, portal_url=portal_url)
    db["hotels"][hid]["pms_type"] = "apaleo"
    db["hotels"][hid]["pms_refresh_token"] = refresh_token
    # Udělený scope z token odpovědi — jediný způsob, jak později poznat hotel se
    # starým souhlasem (bez reservations.manage), aniž by se zkoušel zápis a chytal 403.
    db["hotels"][hid]["pms_scope"] = tok.get("scope", "")
    db["hotels"][hid].pop("pms_oauth_state", None)
    db["hotels"][hid].pop("pms_oauth_state_at", None)
    db_save(db)
    # Auto-setup (setup.read): načti properties účtu. Jediná property → nastav rovnou
    # a předvyplň prázdná pole profilu (lůžka, check-in/out). Více properties → hotel
    # vybere z dropdownu v portálu (žádné ruční opisování kódu). Graceful: selhání
    # auto-setupu nikdy nezablokuje samotné připojení.
    prop_note, picker_html = "", ""
    try:
        _ph = _pms_hotel_ctx(db["hotels"][hid], s, db)
        props = await pms_layer.apaleo_list_properties(_ph) or []
        if len(props) == 1 and not db["hotels"][hid].get("pms_property_id"):
            db["hotels"][hid]["pms_property_id"] = props[0]["code"]
            setup = await pms_layer.apaleo_get_setup(_ph, props[0]["code"])
            filled = _apaleo_prefill_profile(db, hid, setup) if setup else {}
            db_save(db)
            prop_note = f" Your property {props[0]['name'] or props[0]['code']} ({props[0]['code']}) was detected and set up automatically."
            if filled:
                prop_note += " We also pre-filled your profile from Apaleo: " + ", ".join(
                    {"bed_count": "bed count", "checkin_time": "check-in time",
                     "checkout_time": "check-out time"}.get(k, k) for k in filled) + "."
        elif props and not db["hotels"][hid].get("pms_property_id"):
            # Více properties → výběr ROVNOU tady na potvrzovací stránce (žádné hledání
            # v portálu). Uloží se přes /api/pms/apaleo/select-property (validace + prefill).
            prop_note = f" One last step: your account has {len(props)} properties — select yours below."
            picker_html = _apaleo_picker_html(props, h.get("hotel_token", ""), portal_url)
        elif not db["hotels"][hid].get("pms_property_id"):
            prop_note = " One last step: select your property in the PMS section of your portal."
        else:
            # Property už byla nastavená (reconnect) → ZKONTROLOVAT proti aktuálnímu
            # seznamu účtu (hotel mohli prodat/odebrat — rozhodnutí Martina 1. 8.).
            _cur = db["hotels"][hid]["pms_property_id"]
            _codes = [p["code"] for p in props]
            if props and _cur not in _codes:
                prop_note = (f" ⚠ Your previously selected property ({_cur}) is NO LONGER available"
                             f" in your Apaleo account — please select the current one below.")
                picker_html = _apaleo_picker_html(props, h.get("hotel_token", ""), portal_url)
            elif len(props) > 1:
                # Účet s více hotely → seznam se ukáže VŽDY a musí se POTVRDIT
                # (žádný auto-redirect); dřívější volba je předvybraná.
                _cur_name = next((p["name"] for p in props if p["code"] == _cur), "")
                prop_note = (f" Your account has {len(props)} properties. Please confirm below that"
                             f" {_cur_name + ' ' if _cur_name else ''}({_cur}) is the right one for this connection.")
                picker_html = _apaleo_picker_html(props, h.get("hotel_token", ""), portal_url, selected=_cur)
            else:
                _cur_name = next((p["name"] for p in props if p["code"] == _cur), "")
                prop_note = (f" Connected property: {_cur_name + ' ' if _cur_name else ''}({_cur})"
                             f" — kept from your previous connection.")
        if _ph.get("_new_refresh_token"):
            db["hotels"][hid]["pms_refresh_token"] = _ph["_new_refresh_token"]
            db_save(db)
    except Exception as e:
        logging.warning("Apaleo auto-setup po připojení selhal: %s", e)
        if not h.get("pms_property_id"):
            prop_note = " One last step: select your property in the PMS section of your portal."
    logging.info("Apaleo Connect: hotel %s připojen.", hid)
    return _page("Apaleo connected", f"{h.get('name','Your hotel')} is now connected to SMARTEST GUIDE. Alex, the AI concierge, can answer your guests using their reservation details (check-out time, length of stay, package).{prop_note}", portal_url=portal_url, extra=picker_html)

# (diag/write, diag/reservations, diag/testbed smazány 11. 10. 2026 před nasazením do produkce — testovací vrstva zápisu)

@app.get("/api/pms/apaleo/properties")
async def apaleo_properties(token: str):
    """Seznam properties Apaleo účtu pro dropdown v portálu (místo ručního opisování kódu).
    Řeší bod z cert callu: hotel s více lokacemi neví, jaké kódy má k dispozici."""
    h = find_hotel_by_token(token)
    if not h:
        raise HTTPException(403, "Neplatný přístupový token")
    if not (h.get("pms_refresh_token") or h.get("pms_client_id") or h.get("pms_token_ref")):
        return {"status": "ok", "properties": [], "current": h.get("pms_property_id") or "",
                "note": "not_connected"}
    s = db_get_settings()
    _ph = _pms_hotel_ctx(h, s, db_load())
    props = await pms_layer.apaleo_list_properties(_ph)
    _persist_rotated_refresh_token(h.get("id"), _ph)
    if props is None:
        return {"status": "ok", "properties": [], "current": h.get("pms_property_id") or "",
                "note": "fetch_failed"}
    return {"status": "ok", "properties": props, "current": h.get("pms_property_id") or ""}

class ApaleoSelectPropertyRequest(BaseModel):
    token: str
    property_code: str

@app.post("/api/pms/apaleo/select-property")
async def apaleo_select_property(req: ApaleoSelectPropertyRequest):
    """Uloží property hotelu S VALIDACÍ proti reálnému seznamu properties účtu
    (řeší tichou díru: překlep v kódu = Alex bez personalizace a nikdo si nevšimne).
    Po uložení rovnou auto-předvyplní prázdná pole profilu ze setup.read."""
    h = find_hotel_by_token(req.token)
    if not h:
        raise HTTPException(403, "Neplatný přístupový token")
    code = (req.property_code or "").strip()
    if not code:
        raise HTTPException(400, "Chybí kód property")
    s = db_get_settings()
    _ph = _pms_hotel_ctx(h, s, db_load())
    check = await pms_layer.apaleo_validate_property(_ph, code)
    if not check.get("valid"):
        _persist_rotated_refresh_token(h.get("id"), _ph)
        return {"status": "error", "valid": False,
                "message": "Property s tímto kódem v připojeném Apaleo účtu neexistuje.",
                "available": check.get("available") or []}
    db = db_load()
    hid = h.get("id")
    if hid not in db["hotels"]:
        raise HTTPException(404, "Hotel nenalezen")
    _old = (db["hotels"][hid].get("pms_property_id") or "").strip()
    db["hotels"][hid]["pms_property_id"] = code
    if _old and _old.lower() != code.lower():
        # Změna property u nastaveného hotelu — zaloguj (audit) a vyčisti cache pobytů,
        # ať Alex nedrží až 5 min odpovědi z PŮVODNÍ property. Reset PMS monitoringu.
        logging.warning("PMS property ZMĚNĚNA u hotelu %s: %s -> %s", hid, _old, code)
        for _k in [k for k in list(_stay_cache.keys()) if k[0] == hid]:
            _stay_cache.pop(_k, None)
        db["hotels"][hid]["pms_fail_count"] = 0
        db["hotels"][hid]["pms_alert_sent"] = False
    filled, unit_count = {}, 0
    try:
        setup = await pms_layer.apaleo_get_setup(_ph, code)
        if setup:
            filled = _apaleo_prefill_profile(db, hid, setup)
            unit_count = setup.get("unit_count") or 0
    except Exception as e:
        logging.warning("Apaleo prefill po výběru property selhal: %s", e)
    if _ph.get("_new_refresh_token"):
        _own = _ph.get("_token_owner") or hid
        if _own in db["hotels"]:
            db["hotels"][_own]["pms_refresh_token"] = _ph["_new_refresh_token"]
    db_save(db)
    return {"status": "ok", "valid": True, "property": code,
            "property_name": check.get("name") or "", "verified": check.get("reason") == "ok",
            "prefilled": filled, "unit_count": unit_count}

class ApaleoActivatePropertiesRequest(BaseModel):
    token: str
    property_codes: list

@app.post("/api/pms/apaleo/activate-properties")
async def apaleo_activate_properties(req: ApaleoActivatePropertiesRequest, request: Request):
    """HROMADNÁ aktivace hotelů z jednoho Apaleo účtu (řetězce/skupiny — druhá výtka
    z certifikace, 1. 8. 2026). Pro každou vybranou property založí hotel u nás:
    název z Apalea, profil předvyplněný ze setup.read (lůžka, check-in/out), vlastní
    guest appka + portál + tiskové materiály. PMS token se NEduplikuje — nové hotely
    odkazují přes pms_token_ref na hotel, který udělal OAuth (token rotuje!).
    Fakturace skupiny se řeší ručně (origin='apaleo_group' je vidět v adminu)."""
    h = find_hotel_by_token(req.token)
    if not h:
        raise HTTPException(403, "Neplatný přístupový token")
    src_hid = h.get("id")
    codes = [str(c).strip() for c in (req.property_codes or []) if str(c).strip()][:20]
    if not codes:
        raise HTTPException(400, "Vyberte alespoň jednu property")
    if not (h.get("pms_refresh_token") or h.get("pms_token_ref")):
        raise HTTPException(400, "Hotel nemá připojené Apaleo")
    s = db_get_settings()
    _ph = _pms_hotel_ctx(h, s, db_load())
    props = await pms_layer.apaleo_list_properties(_ph) or []
    _by_code = {p["code"].lower(): p for p in props}
    db = db_load()
    src = db["hotels"].get(src_hid)
    if not src:
        raise HTTPException(404, "Hotel nenalezen")
    _src_email = (src.get("email") or "").lower().strip()
    # Property už použité hotelem TÉHOŽ vlastníka (dle e-mailu) — nezakládat duplicitně
    _used = {(hh.get("pms_property_id") or "").lower()
             for hh in db["hotels"].values()
             if (hh.get("email") or "").lower().strip() == _src_email}
    created, skipped = [], []
    now = datetime.utcnow().isoformat()
    _token_owner = src.get("pms_token_ref") or src_hid   # řetěz odkazů max 1 úroveň
    for code in codes:
        p = _by_code.get(code.lower())
        if not p:
            skipped.append({"code": code, "reason": "not_in_account"})
            continue
        if code.lower() == (src.get("pms_property_id") or "").lower():
            skipped.append({"code": code, "reason": "this_hotel"})
            continue
        if code.lower() in _used:
            skipped.append({"code": code, "reason": "already_active"})
            continue
        nid = str(uuid.uuid4())
        hotel = {
            "id": nid, "created_at": now, "updated_at": now,
            "qr_code_id": str(uuid.uuid4()),
            "hotel_token": str(uuid.uuid4()).replace("-", ""),
            "name": p["name"] or p["code"],
            "origin": "apaleo_group", "origin_source": f"apaleo_account_via_{src_hid}",
            "subscription_active": bool(src.get("subscription_active")),
            "email": src.get("email", ""), "registration_email": src.get("registration_email", ""),
            "phone": src.get("phone", ""), "contact_name": src.get("contact_name", ""),
            "country": src.get("country", ""), "ico": src.get("ico", ""),
            "dic": src.get("dic", ""), "billing_name": src.get("billing_name", ""),
            "acquired_by": src.get("acquired_by", "auto"),
            "referral_code": src.get("referral_code", ""),
            "acquisition_channel": "apaleo_group", "acquired_at": now,
            "pms_type": "apaleo", "pms_property_id": p["code"],
            "pms_token_ref": _token_owner,   # sdílený token — vlastní OAuth netřeba
        }
        # Auto-onboarding profilu ze setup.read (lůžka, check-in/out, počet pokojů)
        try:
            setup = await pms_layer.apaleo_get_setup(_ph, p["code"])
            if setup:
                if setup.get("beds"):
                    hotel["bed_count"] = int(setup["beds"])
                    hotel["registered_bed_count"] = int(setup["beds"])
                if setup.get("checkin_time"):
                    hotel["checkin_time"] = setup["checkin_time"]
                if setup.get("checkout_time"):
                    hotel["checkout_time"] = setup["checkout_time"]
                if setup.get("unit_count"):
                    hotel["pms_unit_count"] = int(setup["unit_count"])
        except Exception as e:
            logging.warning("Prefill skupinového hotelu %s selhal: %s", p["code"], e)
        _ensure_slug(db, nid, hotel)
        db["hotels"][nid] = hotel
        _used.add(code.lower())
        created.append({"code": p["code"], "name": hotel["name"],
                        "hotel_id": nid, "hotel_token": hotel["hotel_token"]})
    _persist_rotated_refresh_token(src_hid, _ph)
    if created:
        db_save(db)
        logging.warning("Apaleo skupina: hotel %s aktivoval %d dalších properties: %s",
                        src_hid, len(created), ", ".join(c["code"] for c in created))
        # Onboarding e-mail za KAŽDÝ aktivovaný hotel (odkaz na portál + materiály) —
        # na e-mail vlastníka (zděděný z výchozí registrace). Bez něj by po zavření
        # stránky vlastník přišel o odkazy. Na pozadí, ať odpověď nečeká na Brevo.
        _owner_email = src.get("registration_email") or src.get("email") or ""
        if _owner_email:
            _base = get_base_url(request)
            for c in created:
                _purl = f"{_base}/portal?token={c['hotel_token']}"
                try:
                    _spawn(send_onboarding_email(c["hotel_id"], _purl, c["name"], _owner_email))
                except Exception as e:
                    logging.warning("Onboarding e-mail pro %s selhal: %s", c["code"], e)
    return {"status": "ok", "created": created, "skipped": skipped}

def _persist_rotated_refresh_token(hid: str, ph: dict):
    """Uloží rotovaný Apaleo refresh token, pokud ho pms vrstva vyměnila.
    U skupinových hotelů se zapisuje VLASTNÍKOVI tokenu (_token_owner), ne hotelu samotnému."""
    if not (hid and ph.get("_new_refresh_token")):
        return
    owner_id = ph.get("_token_owner") or hid
    try:
        db = db_load()
        if owner_id in db["hotels"]:
            db["hotels"][owner_id]["pms_refresh_token"] = ph["_new_refresh_token"]
            db_save(db)
    except Exception as e:
        logging.warning("Uložení rotovaného refresh tokenu selhalo: %s", e)

@app.get("/apaleo-register", response_class=HTMLResponse)
def apaleo_register_page(reg: str = ""):
    """Registrační formulář po OAuth „Registrovat přes Apaleo": checkboxy properties
    s lůžky a cenou per hotel, skupinová sleva, JEDNA sada kontaktních údajů.
    Odesílá na /api/register-apaleo → Stripe checkout s položkou za každý hotel."""
    db = db_load()
    r = (db.get("pending_apaleo_regs") or {}).get((reg or "").strip())
    if not r or r.get("status") not in ("form", "awaiting_payment") or not r.get("properties"):
        return HTMLResponse("<h3 style='font-family:sans-serif;padding:40px'>This sign-up link is invalid or expired. "
                            "Please start again from <a href='/apaleo'>smartestguide.com/apaleo</a>.</h3>", status_code=404)
    s = db_get_settings()
    props = r["properties"]
    disc_min = int(s.get("group_discount_min_hotels", 3) or 3)
    disc_pct = int(s.get("group_discount_pct", 0) or 0)
    rows = "".join(
        f"""<label class="prow"><input type="checkbox" class="psel" value="{p['code']}" data-price="{_pricing_price_for_beds(p.get('beds') or 0, s)}" checked>
<span class="pname">{(p['name'] or p['code'])} <span class="pcode">({p['code']})</span></span>
<span class="pmeta">{(str(p['beds']) + ' beds · ') if p.get('beds') else ''}€{_pricing_price_for_beds(p.get('beds') or 0, s)}/mo</span></label>
<input type="text" class="pweb" data-code="{p['code']}" placeholder="{(p['name'] or p['code'])} — website (optional, we auto-import the profile from it)" style="width:100%;box-sizing:border-box;background:#15161a;border:1px solid #2a2c36;border-radius:8px;color:#e6e4df;font-size:12.5px;padding:8px 12px;margin:-2px 0 8px">"""
        for p in props)
    return HTMLResponse(f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Sign up with Apaleo — SMARTEST GUIDE</title>
<link rel="icon" href="/static/img/favicon.svg">
<style>
body{{font-family:sans-serif;background:#15161a;color:#e6e4df;margin:0;display:flex;justify-content:center;padding:30px 14px}}
.card{{max-width:560px;width:100%;background:#1e1f25;border-radius:16px;padding:30px}}
h1{{font-size:19px;margin:0 0 4px}} .sub{{color:#a9adc1;font-size:13px;margin:0 0 18px}}
.prow{{display:flex;align-items:center;gap:10px;padding:9px 12px;border:1px solid #2a2c36;border-radius:9px;margin:6px 0;cursor:pointer;font-size:14px}}
.pname{{flex:1}} .pcode,.pmeta{{color:#a9adc1;font-size:12.5px}}
input[type=text],input[type=email],input[type=tel]{{width:100%;box-sizing:border-box;background:#15161a;border:1px solid #2a2c36;border-radius:8px;color:#e6e4df;font-size:14px;padding:10px 12px;margin:5px 0 12px}}
label.f{{font-size:12.5px;color:#a9adc1}}
.err{{border-color:#ff5a5a !important;box-shadow:0 0 0 2px rgba(255,90,90,.25)}}
.errlbl{{color:#ff8a8a !important}}
.total{{background:#15161a;border:1px solid #2a2c36;border-radius:10px;padding:12px 16px;margin:16px 0;font-size:14px}}
button{{width:100%;background:#2c5fae;color:#fff;border:none;padding:13px;border-radius:9px;font-weight:700;font-size:15px;cursor:pointer;margin-top:6px}}
#msg{{font-size:13px;color:#ff8a8a;margin-top:10px}}
.logo{{font-weight:800;font-size:15px;letter-spacing:.02em;margin-bottom:16px}}
.logo b{{display:inline-block;width:6px;height:6px;border-radius:50%;background:#2fd0d8;margin-left:3px}}
</style></head><body><div class="card">
<div class="logo">SMARTEST GUIDE<b></b></div>
<h1>Choose the hotels to activate</h1>
<p class="sub">Loaded from your Apaleo account. Each hotel gets its own AI concierge, guest app, portal and print materials — profiles pre-filled from Apaleo. One subscription, one monthly invoice.</p>
{rows}
<div class="total" id="total"></div>
<h1 style="font-size:16px">Your contact &amp; billing details</h1>
<label class="f">Contact name *</label><input type="text" id="f-name">
<label class="f">E-mail *</label><input type="email" id="f-email">
<label class="f">Phone</label><input type="tel" id="f-phone">
<label class="f">Company ID</label><input type="text" id="f-ico">
<button onclick="submitReg()">Continue to payment — 14-day free trial</button>
<div id="msg"></div>
<p style="font-size:11.5px;color:#6b6f8e">By continuing you agree to our <a href="/terms" style="color:#7fb2ff">Terms</a> and <a href="/privacy" style="color:#7fb2ff">Privacy Policy</a>. The trial is free; cancel anytime.</p>
</div>
<script>
var DISC_MIN={disc_min},DISC_PCT={disc_pct};
function recalc(){{
  var sel=[].slice.call(document.querySelectorAll('.psel:checked'));
  var sum=sel.reduce(function(a,c){{return a+parseInt(c.dataset.price||'0');}},0);
  var n=sel.length,disc=(n>=DISC_MIN&&DISC_PCT>0)?DISC_PCT:0;
  var after=Math.round(sum*(100-disc)/100);
  document.getElementById('total').innerHTML=n?('<b>'+n+'</b> hotel(s) — <b>€'+after+'/month</b>'+(disc?(' <span style="color:#2ecc87">(incl. '+disc+'% group discount, was €'+sum+')</span>'):'')+'<br><span style="color:#a9adc1;font-size:12px">First 14 days free. One invoice for the whole group.</span>'):'Select at least one hotel.';
}}
[].slice.call(document.querySelectorAll('.psel')).forEach(function(c){{c.addEventListener('change',recalc);}});
recalc();
function markErr(id,on){{
  var i=document.getElementById(id);if(!i)return;
  i.classList[on?'add':'remove']('err');
  var l=i.previousElementSibling;if(l&&l.classList.contains('f'))l.classList[on?'add':'remove']('errlbl');
}}
['f-name','f-email'].forEach(function(id){{
  var i=document.getElementById(id);
  if(i)i.addEventListener('input',function(){{markErr(id,false);}});
}});
async function submitReg(){{
  var m=document.getElementById('msg');m.textContent='';m.style.color='#ff8a8a';
  var codes=[].slice.call(document.querySelectorAll('.psel:checked')).map(function(c){{return c.value;}});
  var name=document.getElementById('f-name').value.trim(),email=document.getElementById('f-email').value.trim();
  // Validace s ČERVENÝM zvýrazněním chybějících polí + scroll na první chybu
  var bad=[];
  markErr('f-name',!name);if(!name)bad.push('f-name');
  var emailOk=email&&email.indexOf('@')>0&&email.indexOf('.')>0;
  markErr('f-email',!emailOk);if(!emailOk)bad.push('f-email');
  var tot=document.getElementById('total');
  if(!codes.length){{tot.classList.add('err');bad.push('total');}}else{{tot.classList.remove('err');}}
  if(bad.length){{
    m.textContent=!codes.length?'Select at least one hotel and fill in the highlighted fields.':'Please fill in the highlighted fields.';
    document.getElementById(bad[0]).scrollIntoView({{behavior:'smooth',block:'center'}});
    return;
  }}
  m.style.color='#a9adc1';m.textContent='Creating your subscription…';
  try{{
    var r=await fetch('/api/register-apaleo',{{method:'POST',headers:{{'Content-Type':'application/json'}},
      body:JSON.stringify({{reg_id:'{r["id"]}',property_codes:codes,
        property_websites:Object.fromEntries([].slice.call(document.querySelectorAll('.pweb')).filter(function(w){{return w.value.trim();}}).map(function(w){{return [w.dataset.code,w.value.trim()];}})),
        contact_name:name,contact_email:email,
        contact_phone:document.getElementById('f-phone').value.trim(),
        ico:document.getElementById('f-ico').value.trim()}})}});
    var d=await r.json();
    if(d.checkout_url){{location.href=d.checkout_url;}}
    else{{m.style.color='#ff8a8a';m.textContent=d.detail||d.message||'Something went wrong — please try again.';}}
  }}catch(e){{m.style.color='#ff8a8a';m.textContent='Failed: '+e.message;}}
}}
</script></body></html>""")

class RegisterApaleoRequest(BaseModel):
    reg_id: str
    property_codes: list
    property_websites: Optional[dict] = None
    contact_name: str
    contact_email: str
    contact_phone: Optional[str] = ""
    country: Optional[str] = ""
    billing_name: Optional[str] = ""
    ico: Optional[str] = ""
    dic: Optional[str] = ""

@app.post("/api/register-apaleo")
async def register_apaleo(req: RegisterApaleoRequest, request: Request):
    """Skupinová registrace přes Apaleo → JEDEN Stripe checkout s položkou za každý
    hotel (jedna měsíční hromadná faktura, skupinová sleva). Hotely se zakládají
    až po dokončení checkoutu (webhook, metadata apaleo_reg_id)."""
    db = db_load()
    r = (db.get("pending_apaleo_regs") or {}).get((req.reg_id or "").strip())
    if not r or not r.get("refresh_token") or not r.get("properties"):
        raise HTTPException(404, "Registrace vypršela — začněte prosím znovu.")
    email = (req.contact_email or "").strip()
    if not email or "@" not in email or not (req.contact_name or "").strip():
        raise HTTPException(400, "Vyplňte jméno a platný e-mail.")
    s = db_get_settings()
    stripe_key = s.get("stripe_secret_key", "")
    if not stripe_key:
        raise HTTPException(400, "Platby nejsou nakonfigurovány")
    _by_code = {p["code"].lower(): p for p in r["properties"]}
    chosen = []
    for c in [str(c).strip() for c in (req.property_codes or [])][:20]:
        p = _by_code.get(c.lower())
        if p and p["code"] not in [x["code"] for x in chosen]:
            chosen.append(p)
    if not chosen:
        raise HTTPException(400, "Vyberte alespoň jeden hotel.")
    disc = _group_discount_pct(len(chosen), s)
    # Trial dedupe podle e-mailu (stejná logika jako běžná registrace)
    email_l = email.lower()
    trial_already_used = any(
        h.get("trial_used") and ((h.get("email") or "").lower().strip() == email_l
                                 or (h.get("registration_email") or "").lower().strip() == email_l)
        for h in db["hotels"].values())
    base = get_base_url(request)
    data = {
        "mode": "subscription",
        "locale": "en",   # Stripe komunikace vždy anglicky
        "client_reference_id": "apaleoreg_" + r["id"],
        "customer_email": email,
        "success_url": f"{base}/success?apaleo_group=1",
        "cancel_url": f"{base}/apaleo-register?reg={r['id']}",
        "metadata[apaleo_reg_id]": r["id"],
        "metadata[trial_used]": "0" if not trial_already_used else "1",
    }
    if not trial_already_used:
        data["subscription_data[trial_period_days]"] = "14"
    for i, p in enumerate(chosen):
        price = _pricing_price_for_beds(p.get("beds") or 0, s)
        price_after = int(round(price * (100 - disc) / 100))
        data[f"line_items[{i}][price_data][currency]"] = "eur"
        data[f"line_items[{i}][price_data][product_data][name]"] = f"SmartestGuide – {p['name'] or p['code']}"
        data[f"line_items[{i}][price_data][product_data][description]"] = (
            f"AI concierge ({p.get('beds') or '?'} beds)" + (f", group discount −{disc}%" if disc else ""))
        data[f"line_items[{i}][price_data][recurring][interval]"] = "month"
        data[f"line_items[{i}][price_data][unit_amount]"] = str(price_after * 100)
        data[f"line_items[{i}][quantity]"] = "1"
    async with httpx.AsyncClient() as client:
        resp = await client.post("https://api.stripe.com/v1/checkout/sessions",
            headers={"Authorization": f"Bearer {stripe_key}",
                     "Content-Type": "application/x-www-form-urlencoded"},
            data=data, timeout=30.0)
    if resp.status_code != 200:
        logging.error("Stripe skupinový checkout selhal: %s", resp.text[:300])
        raise HTTPException(502, "Vytvoření platby selhalo — zkuste to prosím znovu.")
    session = resp.json()
    if not session.get("url"):
        raise HTTPException(502, "Stripe nevrátil checkout URL")
    # Ulož výběr + kontakty na pending registraci (webhook z nich hotely založí)
    _webs = {}
    for _k, _v in (req.property_websites or {}).items():
        _v = str(_v or "").strip()
        if _v:
            if not _v.startswith("http"):
                _v = "https://" + _v
            _webs[str(_k)] = _v[:300]
    r.update({"status": "awaiting_payment",
              "selected_codes": [p["code"] for p in chosen],
              "property_websites": _webs,
              "contact_name": req.contact_name.strip(), "contact_email": email,
              "contact_phone": (req.contact_phone or "").strip(),
              "country": (req.country or "").upper().strip(),
              "billing_name": (req.billing_name or "").strip(),
              "ico": (req.ico or "").strip(), "dic": (req.dic or "").strip(),
              "group_discount_pct": disc, "trial_used_flag": trial_already_used,
              "checkout_url": session.get("url"), "checkout_created_at": datetime.utcnow().isoformat()})
    db["pending_apaleo_regs"][r["id"]] = r
    db_save(db)
    return {"status": "ok", "checkout_url": session.get("url")}

class PortalAddHotelRequest(BaseModel):
    token: str
    name: str
    beds: int
    url: Optional[str] = ""

@app.post("/api/hotel-portal/add-hotel")
async def portal_add_hotel(req: PortalAddHotelRequest, request: Request):
    """FLOW 4 — „Přidat další hotel" z portálu (skupiny BEZ Apalea).
    Nový hotel vznikne pod stejným vlastníkem: kontakty a fakturace se dědí,
    platba = nová položka na vlastníkově Stripe subscription → JEDNA hromadná
    faktura za celou skupinu (stejná mechanika jako FLOW 3). Volitelný web se
    hned scrapuje, onboarding e-mail s materiály odchází okamžitě."""
    h = find_hotel_by_token(req.token)
    if not h:
        raise HTTPException(403, "Neplatný přístupový token")
    name = (req.name or "").strip()
    if len(name) < 2:
        raise HTTPException(400, "Zadejte název hotelu")
    try:
        beds = int(req.beds or 0)
    except Exception:
        beds = 0
    if not (1 <= beds <= 5000):
        raise HTTPException(400, "Zadejte počet lůžek (1–5000)")
    url = (req.url or "").strip()[:300]
    if url and not url.startswith("http"):
        url = "https://" + url
    db = db_load()
    parent_id = h.get("group_parent") or h.get("id")
    parent = db["hotels"].get(parent_id) or h
    sub_id = parent.get("stripe_subscription_id", "")
    s = db_get_settings()
    stripe_key = s.get("stripe_secret_key", "")
    if not stripe_key:
        raise HTTPException(503, "Platby nejsou nakonfigurovány")
    price = _pricing_price_for_beds(beds, s)
    if not (parent.get("subscription_active") and sub_id):
        # Původní hotel byl založen ručně (bez Stripe subscription) → není k čemu položku připočítat.
        # Uživatel 11. 10. 2026: hlášku vysvětlit a dát možnost zaplatit rovnou přes Stripe → nový hotel
        # založíme neaktivní a vrátíme Checkout; po zaplacení ho webhook aktivuje jako vlastní předplatné.
        now = datetime.utcnow().isoformat()
        nid = str(uuid.uuid4())
        hotel = {
            "id": nid, "created_at": now, "updated_at": now,
            "qr_code_id": str(uuid.uuid4()), "hotel_token": str(uuid.uuid4()).replace("-", ""),
            "name": name, "origin": "standard_group", "origin_source": f"portal_add_via_{h.get('id')}_checkout",
            "subscription_active": False, "subscription_price": price, "awaiting_payment": True,
            "group_parent": parent_id,
            "email": parent.get("email", ""), "registration_email": parent.get("registration_email", ""),
            "phone": parent.get("phone", ""), "contact_name": parent.get("contact_name", ""),
            "country": parent.get("country", ""), "ico": parent.get("ico", ""),
            "dic": parent.get("dic", ""), "billing_name": parent.get("billing_name", ""),
            "acquired_by": parent.get("acquired_by", "auto"), "referral_code": parent.get("referral_code", ""),
            "acquisition_channel": "portal_add", "acquired_at": now,
            "bed_count": beds, "registered_bed_count": beds, "trial_used": True,
        }
        if url:
            hotel["url"] = url
            hotel["source_url"] = url
        _ensure_slug(db, nid, hotel)
        db["hotels"][nid] = hotel
        db_save(db)
        co = await stripe_checkout(nid, request)
        logging.warning("FLOW4: parent %s bez Stripe subscription → nový hotel '%s' (%s) čeká na zaplacení přes Checkout",
                        parent_id, name, nid)
        return {"status": "payment_required", "hotel_id": nid, "name": name, "price": price,
                "checkout_url": co.get("checkout_url"),
                "message": "Původní hotel byl založen ručně (bez online předplatného), proto nejde nový hotel připočítat "
                           "k jeho faktuře. Nový hotel je připravený — zaplaťte ho online a aktivuje se sám."}
    _sh = {"Authorization": f"Bearer {stripe_key}",
           "Content-Type": "application/x-www-form-urlencoded"}
    async with httpx.AsyncClient() as client:
        # Subscription item vyžaduje existující product → založíme per hotel
        rp = await client.post("https://api.stripe.com/v1/products", headers=_sh,
            data={"name": f"SmartestGuide – {name}",
                  "description": f"AI concierge ({beds} beds)"}, timeout=30.0)
        if rp.status_code != 200:
            logging.error("FLOW4 Stripe product selhal: %s", rp.text[:300])
            raise HTTPException(502, "Přidání do předplatného selhalo — zkuste to prosím znovu.")
        ri = await client.post("https://api.stripe.com/v1/subscription_items", headers=_sh,
            data={"subscription": sub_id,
                  "price_data[currency]": "eur",
                  "price_data[product]": rp.json().get("id", ""),
                  "price_data[recurring][interval]": "month",
                  "price_data[unit_amount]": str(int(price) * 100),
                  "quantity": "1",
                  "proration_behavior": "create_prorations"}, timeout=30.0)
        if ri.status_code != 200:
            logging.error("FLOW4 Stripe subscription_item selhal: %s", ri.text[:300])
            raise HTTPException(502, "Přidání do předplatného selhalo — zkuste to prosím znovu.")
    now = datetime.utcnow().isoformat()
    nid = str(uuid.uuid4())
    hotel = {
        "id": nid, "created_at": now, "updated_at": now,
        "qr_code_id": str(uuid.uuid4()),
        "hotel_token": str(uuid.uuid4()).replace("-", ""),
        "name": name,
        "origin": "standard_group", "origin_source": f"portal_add_via_{h.get('id')}",
        "subscription_active": True,
        "subscription_start": now,
        "subscription_period_end": parent.get("subscription_period_end", ""),
        "subscription_price": price,
        "stripe_customer_id": parent.get("stripe_customer_id", ""),
        "stripe_subscription_item_id": ri.json().get("id", ""),
        "group_parent": parent_id,
        "email": parent.get("email", ""),
        "registration_email": parent.get("registration_email", ""),
        "phone": parent.get("phone", ""), "contact_name": parent.get("contact_name", ""),
        "country": parent.get("country", ""), "ico": parent.get("ico", ""),
        "dic": parent.get("dic", ""), "billing_name": parent.get("billing_name", ""),
        "acquired_by": parent.get("acquired_by", "auto"),
        "referral_code": parent.get("referral_code", ""),
        "acquisition_channel": "portal_add", "acquired_at": now,
        "bed_count": beds, "registered_bed_count": beds,
    }
    if parent.get("trial_used"):
        hotel["trial_used"] = True
    if url:
        hotel["url"] = url
        hotel["source_url"] = url
    _ensure_slug(db, nid, hotel)
    db["hotels"][nid] = hotel
    db_save(db)
    logging.warning("FLOW4: hotel %s přidal do skupiny nový hotel '%s' (%d lůžek, %d EUR/měs, parent %s)",
                    h.get("id"), name, beds, price, parent_id)
    base = get_base_url(request)
    purl = f"{base}/portal?token={hotel['hotel_token']}"
    owner_email = parent.get("registration_email") or parent.get("email") or ""
    if owner_email:
        try:
            _spawn(send_onboarding_email(nid, purl, name, owner_email))
        except Exception as e:
            logging.warning("FLOW4 onboarding e-mail selhal: %s", e)
    if url:
        try:
            _spawn(auto_scrape_after_payment(nid, url))
        except Exception as e:
            logging.warning("FLOW4 auto-scrape selhal: %s", e)
    return {"status": "ok", "hotel_id": nid, "portal_url": purl,
            "monthly_price_eur": price, "name": name}

@app.post("/api/pms/apaleo/disconnect")
def apaleo_disconnect(token: str):
    """Offboarding: hotel odpojí Apaleo z portálu — smažeme refresh token i vazbu.
    Žádná data hostů neuchováváme, takže odpojením končí veškerý přístup."""
    h = find_hotel_by_token(token)
    if not h:
        raise HTTPException(403, "Neplatný přístupový token")
    db = db_load()
    hid = h.get("id")
    for k in ("pms_refresh_token", "pms_type", "pms_oauth_state", "pms_oauth_state_at",
              "pms_client_id", "pms_client_secret"):
        db["hotels"][hid].pop(k, None)
    db_save(db)
    logging.info("Apaleo odpojeno: hotel %s", hid)
    return {"status": "ok", "disconnected": True}

class TranslateMenuRequest(BaseModel):
    hotel_id: str
    image_base64: str
    language: Optional[str] = "en"
    guest_name: Optional[str] = None

@app.post("/api/guest/translate-menu")
async def translate_menu(req: TranslateMenuRequest, request: Request):
    """Přeloží foto menu pomocí Claude Vision."""
    if not _rate_limit_ok("menu:" + _client_ip(request), max_hits=8):
        raise HTTPException(429, "Příliš mnoho požadavků. Zkuste to prosím za chvíli.")
    settings = db_get_settings()
    api_key = settings.get("anthropic_api_key", "")
    if not api_key:
        raise HTTPException(400, "AI není nakonfigurováno")

    # Odstraň data URL prefix pokud je přítomen
    img_data = req.image_base64
    if "," in img_data:
        img_data = img_data.split(",", 1)[1]

    async with httpx.AsyncClient() as client:
        r = await client.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={
                "model": "claude-haiku-4-5-20251001",
                "max_tokens": 800,
                "messages": [{
                    "role": "user",
                    "content": [
                        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": img_data}},
                        {"type": "text", "text": f"This is a menu photo. Please translate and describe all items you can see into {req.language} language. Format it nicely with dish names and descriptions."}
                    ]
                }]
            },
            timeout=30.0,
        )
    if r.status_code != 200:
        raise HTTPException(500, f"AI chyba: {r.text[:200]}")
    reply = r.json()["content"][0]["text"]
    return {"status": "ok", "reply": reply}


# Vrátí portal link pro existující hotel (+ vygeneruje token pokud chybí)
@app.get("/api/hotels/{hotel_id}/portal-link")
def get_portal_link(hotel_id: str, request: Request):
    db = db_load()
    if hotel_id not in db["hotels"]:
        raise HTTPException(404, "Hotel nenalezen")
    if not db["hotels"][hotel_id].get("hotel_token"):
        db["hotels"][hotel_id]["hotel_token"] = str(uuid.uuid4()).replace("-", "")
        db_save(db)
    token = db["hotels"][hotel_id]["hotel_token"]
    base = get_base_url(request)
    return {"status": "ok", "token": token, "portal_url": f"{base}/portal?token={token}"}

# ─────────────────────────────────────────────
# Privacy Policy & Terms of Service stránky
# ─────────────────────────────────────────────
def _legal_page(html: str, path: str, lang: str) -> HTMLResponse:
    """Právní stránka s kanonickou adresou. Bez ní Google bral /privacy a
    /privacy?lang=en jako duplicity a kanonickou verzi si vybíral sám
    (Search Console 12/2026). Bez parametru = angličtina = ?lang=en."""
    canon = f"{_SEO_BASE}{path}?lang={'cs' if lang == 'cs' else 'en'}"
    html = html.replace("</title>", f'</title>\n<link rel="canonical" href="{canon}"/>', 1)
    return HTMLResponse(content=html)

@app.get("/privacy")
def privacy_policy(lang: str = "en"):
    if lang == "cs":
        return _legal_page(PRIVACY_CS, "/privacy", "cs")
    return _legal_page(PRIVACY_EN, "/privacy", "en")

@app.get("/terms")
def terms_of_service(lang: str = "en"):
    if lang == "cs":
        return _legal_page(TERMS_CS, "/terms", "cs")
    return _legal_page(TERMS_EN, "/terms", "en")

@app.get("/data")
def data_page(lang: str = "en"):
    """Stránka pro hotely: kde data leží, jak jsou oddělená a zálohovaná."""
    return HTMLResponse(content=DATA_CS if lang == "cs" else DATA_EN)

LEGAL_CSS = """
<meta name="google" content="notranslate">
<meta charset="utf-8">
<style>
  *{box-sizing:border-box;margin:0;padding:0}
  body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Arial,sans-serif;background:#0f0f1a;color:#e0e0f0;line-height:1.8;padding:0}
  .topbar{background:#1a1a2e;border-bottom:1px solid rgba(255,255,255,.08);padding:16px 32px;display:flex;align-items:center;justify-content:space-between;position:sticky;top:0;z-index:10}
  .logo{font-weight:800;font-size:18px;color:#fff;display:flex;align-items:center;gap:8px}.logo span{color:#2fd0d8}.logo img{width:20px;height:20px;display:block}
  .lang-switch{display:flex;gap:8px}
  .lang-switch a{color:#7a7fa8;font-size:13px;text-decoration:none;padding:4px 10px;border-radius:6px;border:1px solid rgba(255,255,255,.1)}
  .lang-switch a:hover,.lang-switch a.active{background:rgba(108,99,255,.2);color:#fff;border-color:rgba(108,99,255,.4)}
  .container{max-width:800px;margin:0 auto;padding:48px 32px}
  h1{font-size:28px;font-weight:800;color:#fff;margin-bottom:8px}
  .subtitle{color:#7a7fa8;font-size:14px;margin-bottom:40px}
  h2{font-size:16px;font-weight:700;color:#6c63ff;margin:32px 0 12px;text-transform:uppercase;letter-spacing:.5px}
  h3{font-size:14px;font-weight:700;color:#2fd0d8;margin:20px 0 8px}
  p{color:#b0b4cc;font-size:14px;margin-bottom:12px}
  ul{color:#b0b4cc;font-size:14px;margin:8px 0 12px 20px}
  li{margin-bottom:6px}
  strong{color:#e0e0f0}
  .back{display:inline-flex;align-items:center;gap:6px;color:#7a7fa8;font-size:13px;text-decoration:none;margin-bottom:24px}
  .back:hover{color:#fff}
  footer{text-align:center;padding:32px;color:#7a7fa8;font-size:12px;border-top:1px solid rgba(255,255,255,.06);margin-top:48px}
</style>
"""

DATA_CS = LEGAL_CSS + """
<title>Vaše data — SMARTEST GUIDE</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="description" content="Kde leží data hotelu ve službě SMARTEST GUIDE, jak jsou oddělená od ostatních hotelů a jak je zálohujeme.">
<div class="topbar">
  <div class="logo"><img src="/static/img/logo-inverse.svg" alt=""/>Smartest<span>Guide</span></div>
  <div class="lang-switch">
    <a href="/data?lang=cs" class="active">🇨🇿 CZ</a>
    <a href="/data?lang=en">🇬🇧 EN</a>
  </div>
</div>
<div class="container">
  <h1>Vaše data</h1>
  <div class="subtitle">Stručně a bez právničiny: kde data hotelu leží, kdo se k nim dostane a jak je zálohujeme. Stav k 23. 11. 2026.</div>

  <h2>Kde data leží</h2>
  <ul>
    <li>Aplikace i databáze běží u poskytovatele <strong>Railway Corp.</strong>, v datovém centru v <strong>regionu EU</strong>.</li>
    <li>Data jsou uložená v databázi <strong>PostgreSQL</strong>.</li>
    <li>Spojení mezi telefonem hosta, portálem hotelu a serverem je šifrované (HTTPS).</li>
  </ul>

  <h2>Co o hotelu a hostech ukládáme</h2>
  <ul>
    <li><strong>Profil hotelu</strong> — to, co vyplníte v portálu (služby, časy, ceny, parkování, doporučená místa).</li>
    <li><strong>Znalosti hotelu</strong> — dokumenty a odpovědi, které jste Alex naučili.</li>
    <li><strong>Statistiky dotazů</strong> — o čem se hosté ptají, v jakém jazyce a kdy. Místo identifikace telefonu ukládáme jen zkrácený otisk, ze kterého se telefon nedá zpětně zjistit.</li>
    <li><strong>Objednávky, zprávy recepci a požadavky z helpdesku</strong> — s číslem pokoje a případně křestním jménem, pokud je host sám zadá.</li>
    <li><strong>Hodnocení odpovědí</strong> — počty palců nahoru a dolů. Text odpovědi ukládáme jen u palce dolů, abyste ji mohli opravit.</li>
  </ul>

  <h2>Jak jsou hotely oddělené</h2>
  <ul>
    <li>Každý hotel má vlastní záznam s vlastním identifikátorem. Statistiky, objednávky, požadavky i znalosti jsou vždy přiřazené jednomu hotelu.</li>
    <li>Do portálu se dostane jen ten, kdo má <strong>tajný odkaz hotelu</strong>. Odkaz si držte jako heslo; na požádání vám vystavíme nový.</li>
    <li>Host vidí jen informace svého hotelu a v helpdesku jen své vlastní požadavky.</li>
    <li>Alex odpovídá hostům výhradně z údajů jejich hotelu. Údaje jiného hotelu se do odpovědi nedostanou.</li>
  </ul>

  <h2>Zálohy</h2>
  <ul>
    <li><strong>Každý den</strong> se vytváří záloha dat na oddělené úložiště, starší zálohy se postupně obměňují.</li>
    <li><strong>Jednou týdně</strong> se kopie zálohy ukládá mimo hostingové prostředí.</li>
    <li>Přístupové klíče k napojeným systémům v zálohách nejsou.</li>
  </ul>

  <h2>Kdo data zpracovává s námi</h2>
  <ul>
    <li><strong>Anthropic (USA)</strong> — AI model, který skládá odpovědi Alex. Dostává text dotazu a informace o hotelu. Data se nepoužívají k trénování modelů.</li>
    <li><strong>OpenAI (USA) a ElevenLabs</strong> — hlasový výstup. Dostávají jen text odpovědi, která se právě čte nahlas.</li>
    <li><strong>Apaleo (Německo)</strong> — jen pokud máte napojený hotelový systém Apaleo.</li>
    <li><strong>Brevo (Německo)</strong> — odesílání e-mailů hotelu. <strong>Stripe</strong> — platby hotelů; údaje hostů nezpracovává.</li>
    <li><strong>OpenStreetMap a jsDelivr</strong> — mapa pro vyznačení místa v portálu. Načte se až po otevření mapy; vidí IP adresu a hledanou adresu, data hotelu ani hostů nedostávají.</li>
  </ul>
  <p>Podrobnosti a právní rámec najdete v <a href="/privacy?lang=cs" style="color:#2fd0d8">Zásadách ochrany osobních údajů</a>.</p>

  <h2>Chcete data vidět, opravit nebo smazat?</h2>
  <p>Profil a znalosti upravíte sami v portálu. Export nebo výmaz dat hotelu vyřídíme na požádání: <a href="mailto:support@smartestguide.com" style="color:#2fd0d8">support@smartestguide.com</a>.</p>

  <footer>Native Hotel Guide s.r.o. · Korunní 2569/108, Praha 10 · IČO 231 12 905</footer>
</div>
"""

DATA_EN = LEGAL_CSS + """
<title>Your data — SMARTEST GUIDE</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="description" content="Where a hotel's data lives in SMARTEST GUIDE, how it is kept separate from other hotels and how we back it up.">
<div class="topbar">
  <div class="logo"><img src="/static/img/logo-inverse.svg" alt=""/>Smartest<span>Guide</span></div>
  <div class="lang-switch">
    <a href="/data?lang=cs">🇨🇿 CZ</a>
    <a href="/data?lang=en" class="active">🇬🇧 EN</a>
  </div>
</div>
<div class="container">
  <h1>Your data</h1>
  <div class="subtitle">In plain words: where your hotel's data lives, who can reach it and how we back it up. As of 23 November 2026.</div>

  <h2>Where the data lives</h2>
  <ul>
    <li>The application and the database run at <strong>Railway Corp.</strong>, in a data centre in the <strong>EU region</strong>.</li>
    <li>Data is stored in a <strong>PostgreSQL</strong> database.</li>
    <li>The connection between the guest's phone, the hotel portal and the server is encrypted (HTTPS).</li>
  </ul>

  <h2>What we store about the hotel and its guests</h2>
  <ul>
    <li><strong>Hotel profile</strong> — what you fill in in the portal (services, hours, prices, parking, recommended places).</li>
    <li><strong>Hotel knowledge</strong> — documents and answers you have taught Alex.</li>
    <li><strong>Question statistics</strong> — what guests ask about, in which language and when. Instead of a phone identifier we keep only a shortened fingerprint that cannot be traced back to the phone.</li>
    <li><strong>Orders, messages to reception and helpdesk requests</strong> — with the room number and a first name if the guest chooses to enter it.</li>
    <li><strong>Answer ratings</strong> — counts of thumbs up and down. We keep the answer text only for a thumbs down, so that you can correct it.</li>
  </ul>

  <h2>How hotels are kept separate</h2>
  <ul>
    <li>Each hotel has its own record with its own identifier. Statistics, orders, requests and knowledge always belong to one hotel.</li>
    <li>The portal opens only with the hotel's <strong>secret link</strong>. Treat the link like a password; we will issue a new one on request.</li>
    <li>A guest sees only their hotel's information and, in the helpdesk, only their own requests.</li>
    <li>Alex answers guests only from their hotel's data. Another hotel's data never enters the answer.</li>
  </ul>

  <h2>Backups</h2>
  <ul>
    <li><strong>Every day</strong> a backup is written to separate storage; older backups are rotated out.</li>
    <li><strong>Once a week</strong> a copy of the backup is stored outside the hosting environment.</li>
    <li>Access keys to connected systems are not part of the backups.</li>
  </ul>

  <h2>Who processes data with us</h2>
  <ul>
    <li><strong>Anthropic (USA)</strong> — the AI model that composes Alex's answers. It receives the question text and hotel information. Data is not used to train models.</li>
    <li><strong>OpenAI (USA) and ElevenLabs</strong> — voice output. They receive only the text of the answer being read aloud.</li>
    <li><strong>Apaleo (Germany)</strong> — only if your hotel is connected to the Apaleo system.</li>
    <li><strong>Brevo (Germany)</strong> — sending e-mails to the hotel. <strong>Stripe</strong> — hotel payments; it does not process guest data.</li>
    <li><strong>OpenStreetMap and jsDelivr</strong> — the map for marking a place in the portal. Loaded only when the map is opened; they see the IP address and the searched address, and receive no hotel or guest data.</li>
  </ul>
  <p>Details and the legal framework are in the <a href="/privacy?lang=en" style="color:#2fd0d8">Privacy Policy</a>.</p>

  <h2>Want to see, correct or delete your data?</h2>
  <p>You can edit the profile and knowledge yourself in the portal. We handle export or deletion of hotel data on request: <a href="mailto:support@smartestguide.com" style="color:#2fd0d8">support@smartestguide.com</a>.</p>

  <footer>Native Hotel Guide s.r.o. · Korunní 2569/108, Prague 10 · Company ID 231 12 905</footer>
</div>
"""

PRIVACY_CS = LEGAL_CSS + """
<title>Zásady ochrany osobních údajů — SMARTEST GUIDE</title>
<meta name="description" content="Zásady ochrany osobních údajů služby SMARTEST GUIDE — AI concierge pro hotely. Jak nakládáme s daty hotelů a jejich hostů, GDPR, sub-processoři a vaše práva.">
<div class="topbar">
  <div class="logo"><img src="/static/img/logo-inverse.svg" alt=""/>Smartest<span>Guide</span></div>
  <div class="lang-switch">
    <a href="/privacy?lang=cs" class="active">🇨🇿 CZ</a>
    <a href="/privacy?lang=en">🇬🇧 EN</a>
  </div>
</div>
<div class="container">
  <a href="/landing" class="back">← Zpět na hlavní stránku</a>
  <h1>Zásady ochrany osobních údajů</h1>
  <div class="subtitle">Poskytovatele aplikace SmartestGuide · Účinnost od 1. 6. 2025 · Naposledy aktualizováno 22. 12. 2026</div>

  <h2>I. Úvodní ustanovení</h2>
  <h3>Správce osobních údajů</h3>
  <p><strong>Native Hotel Guide s.r.o.</strong><br>Korunní 2569/108, Vinohrady, 101 00 Praha 10<br>IČO: 231 12 905 · DIČ: CZ23112905</p>
  <p>Tyto Zásady popisují, jakým způsobem shromažďujeme, používáme, uchováváme a chráníme Vaše osobní údaje při užívání aplikace SmartestGuide, v souladu s GDPR (EU) 2016/679.</p>

  <h2>II. Jaké osobní údaje shromažďujeme</h2>
  <h3>Od hostů (koncových uživatelů)</h3>
  <ul>
    <li><strong>Křestní jméno</strong> (volitelné — pouze pokud ho host sám zadá) — personalizace komunikace</li>
    <li><strong>Datum ubytování</strong> — relevantní poskytování informací</li>
    <li><strong>Obsah komunikace s avatarem</strong> — zlepšování AI, zpravidla anonymizováno</li>
    <li><strong>Informace o zařízení, IP adresa</strong> — technická optimalizace a zabezpečení</li>
  </ul>
  <h3>Od hotelů (klientů)</h3>
  <ul>
    <li>Identifikační a kontaktní údaje, platební údaje, přístupové údaje k administraci</li>
  </ul>

  <h2>III. Právní základ zpracování</h2>
  <ul>
    <li><strong>Souhlas</strong> — pro většinu údajů od hostů (křestní jméno, e-mail, marketing)</li>
    <li><strong>Plnění smlouvy</strong> — pro fungování aplikace a smluvní vztah s hotelem</li>
    <li><strong>Oprávněný zájem</strong> — zlepšování aplikace, zabezpečení, statistiky</li>
    <li><strong>Právní povinnost</strong> — účetnictví, daňové povinnosti</li>
  </ul>

  <h2>IV. Sdílení osobních údajů</h2>
  <p>Vaše údaje sdílíme pouze s příslušným hotelem, smluvními zpracovateli uvedenými níže a orgány veřejné moci v případě zákonné povinnosti.</p>
  <h3>Zpracovatelé (sub-processoři)</h3>
  <ul>
    <li><strong>Anthropic, PBC (USA)</strong> — AI model Claude generuje odpovědi asistenta; zpracovává text konverzace (dotaz hosta a související kontext, např. informace o hotelu). Data nejsou využívána k trénování AI modelů.</li>
    <li><strong>OpenAI, L.L.C. (USA)</strong> — hlasový výstup asistenta (převod textu odpovědi na řeč); zpracovává pouze text právě čtené odpovědi.</li>
    <li><strong>Apaleo GmbH (Německo)</strong> — hotelový systém (PMS): pokud hotel používá Apaleo a host si propojí svůj pobyt, čteme z Apalea údaje o rezervaci (číslo pokoje, termíny pobytu) výhradně pro zodpovězení dotazu hosta. Tyto údaje trvale neukládáme.</li>
    <li><strong>Railway Corp. (hosting, region EU)</strong> — provoz aplikace a databáze.</li>
    <li><strong>Stripe, Inc.</strong> — zpracování plateb hotelů (klientů); údaje hostů nezpracovává.</li>
    <li><strong>Brevo (Sendinblue GmbH, Německo)</strong> — odesílání transakčních e-mailů hotelům.</li>
  </ul>
  <h3>Mapy a počasí</h3>
  <p>Mapu a počasí načítá váš prohlížeč přímo od jejich poskytovatelů. Ti při tom vidí technické údaje spojení (zejména IP adresu) a hledanou adresu nebo místo; jméno, číslo pokoje ani obsah konverzace jim neposíláme. Aby asistentka Alex uměla odpovědět na otázku na počasí, ptá se na ně u stejných poskytovatelů i náš server; posílá jim jen polohu nebo adresu hotelu, o hostovi žádný údaj.</p>
  <ul>
    <li><strong>OpenStreetMap</strong> (OpenStreetMap Foundation, Spojené království) — mapové podklady a hledání adres: v hotelovém portálu při vyznačení místa na mapě, v aplikaci hosta při zjištění polohy hotelu pro počasí.</li>
    <li><strong>jsDelivr</strong> — doručení mapové knihovny do hotelového portálu; načte se až ve chvíli, kdy hotel mapu otevře.</li>
    <li><strong>Open-Meteo</strong> (Švýcarsko) — předpověď počasí pro místo hotelu.</li>
    <li><strong>Google Mapy, Apple Mapy, Mapy.com a Waze</strong> — jen když si host sám zvolí navigaci nebo zobrazení mapy; dál platí zásady zvoleného poskytovatele.</li>
  </ul>

  <h2>V. Přenos do třetích zemí</h2>
  <p>Údaje jsou primárně zpracovávány v EU/EHP. Případný přenos mimo EU/EHP (zejména Anthropic, OpenAI a Stripe se sídlem v USA) probíhá v souladu s GDPR — na základě standardních smluvních doložek, případně rámce EU-U.S. Data Privacy Framework.</p>

  <h2>VI. Doba uchovávání</h2>
  <ul>
    <li>Údaje o užívání aplikace: po dobu aktivity + 3 roky, poté anonymizace</li>
    <li>Marketingové kontakty: do odvolání souhlasu</li>
    <li>Fakturační údaje: 10 let dle daňových předpisů ČR</li>
  </ul>

  <h2>VII. Vaše práva</h2>
  <ul>
    <li>Právo na přístup, opravu, výmaz ("být zapomenut")</li>
    <li>Právo na omezení zpracování a přenositelnost dat</li>
    <li>Právo vznést námitku a odvolat souhlas kdykoli</li>
    <li>Právo podat stížnost u ÚOOÚ (Pplk. Sochora 27, Praha 7, posta@uoou.cz)</li>
  </ul>
  <p>Pro uplatnění práv nás kontaktujte e-mailem. Vaši žádost vyřídíme do 1 měsíce.</p>

  <h2>VIII. Zabezpečení</h2>
  <p>Používáme šifrování dat, řízení přístupu, pravidelné zálohy, firewally a bezpečnostní audity k ochraně Vašich osobních údajů.</p>

  <h2>IX. Změny Zásad</h2>
  <p>O podstatných změnách Vás budeme informovat prostřednictvím aplikace nebo webu. Doporučujeme tuto stránku pravidelně kontrolovat.</p>

  <footer>© 2025 Native Hotel Guide s.r.o. · SmartestGuide · Účinnost od 1. 6. 2025 · <a href="/data?lang=cs" style="color:#2fd0d8">Kde leží vaše data a jak je chráníme</a></footer>
</div>
"""

PRIVACY_EN = LEGAL_CSS + """
<title>Privacy Policy — SMARTEST GUIDE</title>
<meta name="description" content="Privacy Policy for SMARTEST GUIDE — the AI concierge for hotels. How we handle data for hotels and their guests, GDPR, sub-processors and your rights.">
<div class="topbar">
  <div class="logo"><img src="/static/img/logo-inverse.svg" alt=""/>Smartest<span>Guide</span></div>
  <div class="lang-switch">
    <a href="/privacy?lang=cs">🇨🇿 CZ</a>
    <a href="/privacy?lang=en" class="active">🇬🇧 EN</a>
  </div>
</div>
<div class="container">
  <a href="/landing" class="back">← Back to homepage</a>
  <h1>Privacy Policy</h1>
  <div class="subtitle">SmartestGuide application provider · Effective from 1 June 2025 · Last updated 22 December 2026</div>

  <h2>I. Introduction</h2>
  <h3>Data Controller</h3>
  <p><strong>Native Hotel Guide s.r.o.</strong><br>Korunní 2569/108, Vinohrady, 101 00 Prague 10, Czech Republic<br>Company ID: 231 12 905 · VAT: CZ23112905</p>
  <p>This Privacy Policy describes how we collect, use, store and protect your personal data when you use the SmartestGuide application, in accordance with GDPR (EU) 2016/679.</p>

  <h2>II. What personal data we collect</h2>
  <h3>From guests (end users)</h3>
  <ul>
    <li><strong>First name</strong> (optional — only if the guest chooses to enter it) — personalisation of communication</li>
    <li><strong>Stay dates</strong> — providing relevant information</li>
    <li><strong>Avatar conversation content</strong> — AI improvement, typically anonymised</li>
    <li><strong>Device information, IP address</strong> — technical optimisation and security</li>
  </ul>
  <h3>From hotels (clients)</h3>
  <ul>
    <li>Identification and contact details, payment data, administration access credentials</li>
  </ul>

  <h2>III. Legal basis for processing</h2>
  <ul>
    <li><strong>Consent</strong> — for most guest data (first name, email, marketing)</li>
    <li><strong>Contract performance</strong> — for app functionality and hotel contract</li>
    <li><strong>Legitimate interest</strong> — app improvement, security, statistics</li>
    <li><strong>Legal obligation</strong> — accounting, tax compliance</li>
  </ul>

  <h2>IV. Sharing of personal data</h2>
  <p>Your data is shared only with the relevant hotel, the contracted processors listed below and public authorities when required by law.</p>
  <h3>Processors (sub-processors)</h3>
  <ul>
    <li><strong>Anthropic, PBC (USA)</strong> — the Claude AI model generates assistant responses; it processes conversation text (the guest's question and related context, e.g. hotel information). Data is not used to train AI models.</li>
    <li><strong>OpenAI, L.L.C. (USA)</strong> — voice output of the assistant (text-to-speech); it processes only the text of the response being read aloud.</li>
    <li><strong>Apaleo GmbH (Germany)</strong> — hotel property management system (PMS): if the hotel uses Apaleo and the guest links their stay, we read reservation details (room number, stay dates) from Apaleo solely to answer the guest's question. We do not permanently store this data.</li>
    <li><strong>Railway Corp. (hosting, EU region)</strong> — application and database hosting.</li>
    <li><strong>Stripe, Inc.</strong> — payment processing for hotels (clients); it does not process guest data.</li>
    <li><strong>Brevo (Sendinblue GmbH, Germany)</strong> — transactional e-mails to hotels.</li>
  </ul>
  <h3>Maps and weather</h3>
  <p>Maps and weather are loaded by your browser directly from their providers. In doing so they see technical connection data (in particular the IP address) and the address or place being searched; we do not send them your name, room number or conversation content. So that the assistant Alex can answer questions about the weather, our server also asks the same providers for it; it sends them only the hotel's location or address and no data about the guest.</p>
  <ul>
    <li><strong>OpenStreetMap</strong> (OpenStreetMap Foundation, United Kingdom) — map tiles and address search: in the hotel portal when marking a place on the map, in the guest app when locating the hotel for the weather.</li>
    <li><strong>jsDelivr</strong> — delivery of the map library to the hotel portal; it is loaded only when the hotel opens the map.</li>
    <li><strong>Open-Meteo</strong> (Switzerland) — weather forecast for the hotel's location.</li>
    <li><strong>Google Maps, Apple Maps, Mapy.com and Waze</strong> — only when the guest chooses navigation or a map view; the chosen provider's own policy then applies.</li>
  </ul>

  <h2>V. International transfers</h2>
  <p>Data is primarily processed within the EU/EEA. Any transfer outside the EU/EEA (in particular Anthropic, OpenAI and Stripe, based in the USA) is carried out in compliance with GDPR — under standard contractual clauses or the EU-U.S. Data Privacy Framework.</p>

  <h2>VI. Retention periods</h2>
  <ul>
    <li>App usage data: duration of use + 3 years, then anonymised</li>
    <li>Marketing contacts: until consent is withdrawn</li>
    <li>Billing data: 10 years under Czech tax regulations</li>
  </ul>

  <h2>VII. Your rights</h2>
  <ul>
    <li>Right of access, rectification, erasure ("right to be forgotten")</li>
    <li>Right to restriction of processing and data portability</li>
    <li>Right to object and to withdraw consent at any time</li>
    <li>Right to lodge a complaint with the Czech Data Protection Authority (ÚOOÚ)</li>
  </ul>
  <p>To exercise your rights, please contact us by email. We will respond within 1 month.</p>

  <h2>VIII. Security</h2>
  <p>We apply data encryption, access controls, regular backups, firewalls and security audits to protect your personal data.</p>

  <h2>IX. Changes to this Policy</h2>
  <p>We will notify you of material changes via the app or website. We recommend checking this page regularly.</p>

  <footer>© 2025 Native Hotel Guide s.r.o. · SmartestGuide · Effective from 1 June 2025 · <a href="/data?lang=en" style="color:#2fd0d8">Where your data lives and how we protect it</a></footer>
</div>
"""

TERMS_CS = LEGAL_CSS + """
<title>Obchodní podmínky — SMARTEST GUIDE</title>
<meta name="description" content="Obchodní podmínky služby SMARTEST GUIDE — AI concierge pro hotely. Předplatné, platby, storno a podmínky pro hosty.">
<div class="topbar">
  <div class="logo"><img src="/static/img/logo-inverse.svg" alt=""/>Smartest<span>Guide</span></div>
  <div class="lang-switch">
    <a href="/terms?lang=cs" class="active">🇨🇿 CZ</a>
    <a href="/terms?lang=en">🇬🇧 EN</a>
  </div>
</div>
<div class="container">
  <a href="/landing" class="back">← Zpět na hlavní stránku</a>
  <h1>Obchodní podmínky</h1>
  <div class="subtitle">SmartestGuide pro ubytovací zařízení · Účinnost od 1. 6. 2025</div>

  <h2>I. Úvodní ustanovení</h2>
  <p><strong>Poskytovatel:</strong> Native Hotel Guide s.r.o., Korunní 2569/108, Praha 10, IČO: 231 12 905</p>
  <p>Tyto podmínky upravují práva a povinnosti Poskytovatele a ubytovacího zařízení (Klient) při pronájmu aplikace SmartestGuide — AI concierge pro hosty hotelů.</p>

  <h2>II. Cena a platební podmínky</h2>
  <ul>
    <li>Měsíční poplatek: <strong>199 EUR</strong> pro hotely do 100 lůžek; nad 100 lůžek +2 EUR/lůžko/měsíc</li>
    <li>Platby probíhají automaticky kartou nebo převodem prostřednictvím platební brány</li>
    <li>Prvních <strong>14 dní zdarma</strong> — zkušební doba bez poplatku</li>
    <li>Zaváděcí cena je zachována po celou dobu nepřetržitého předplatného</li>
    <li>Žádné aktivační ani licenční poplatky</li>
  </ul>

  <h2>III. Práva a povinnosti Klienta</h2>
  <ul>
    <li>Klient je výhradně odpovědný za správnost a zákonnost obsahu vloženého do aplikace</li>
    <li>Obsah nesmí být nepravdivý, diskriminační, pornografický, násilný ani nezákonný</li>
    <li>Aplikaci nelze sublicencovat, dále distribuovat ani používat pro jiné objekty</li>
    <li>Klient zajistí ochranu přístupových údajů k administraci</li>
  </ul>

  <h2>IV. Práva a povinnosti Poskytovatele</h2>
  <ul>
    <li>Poskytovatel zajistí provoz aplikace na vlastním cloudu</li>
    <li>Poskytovatel může průběžně přidávat nové funkce (nové funkce mohou být zpoplatněny)</li>
    <li>Poskytovatel sbírá anonymizovaná data o používání pro zlepšování služby</li>
  </ul>

  <h2>V. Omezení odpovědnosti</h2>
  <p>Poskytovatel nenese odpovědnost za správnost obsahu vloženého Klientem, technické výpadky způsobené třetími stranami ani za ušlý zisk. Celková odpovědnost Poskytovatele je omezena na 3 měsíční poplatky zaplacené Klientem.</p>

  <h2>VI. Ukončení smlouvy</h2>
  <ul>
    <li><strong>Klient může předplatné zrušit kdykoliv</strong> — v hotelovém portálu nebo e-mailem Poskytovateli</li>
    <li><strong>Zrušení ve zkušební době</strong> (prvních 14 dní): zdarma, Klientovi není účtována žádná platba</li>
    <li><strong>Zrušení po zkušební době:</strong> předplatné končí uplynutím již započatého fakturačního měsíce. Poplatek za započatý měsíc se nevrací (ani poměrnou částí); služba zůstává Klientovi plně funkční do konce tohoto měsíce a žádné další platby již nejsou účtovány</li>
    <li><strong>Poskytovatel:</strong> může okamžitě ukončit při závažném porušení podmínek nebo prodlení s platbou delším než 14 dní</li>
  </ul>

  <h2>VII. Podmínky pro hosty</h2>
  <p>Hosté užívají aplikaci zdarma pro osobní nekomerční účely. Veškerý obsah (informace o hotelu, doporučení) je spravován hotelem — Poskytovatel za správnost obsahu neručí. Pro kritické informace (alergeny, ceny) doporučujeme ověření přímo u personálu.</p>

  <h2>VIII. Závěrečná ustanovení</h2>
  <ul>
    <li>Podmínky se řídí právem České republiky</li>
    <li>Spory řešíme přednostně smírnou cestou; jinak příslušné soudy ČR</li>
    <li>O změnách podmínek informujeme e-mailem s předstihem 30 dní</li>
  </ul>

  <footer>© 2025 Native Hotel Guide s.r.o. · SmartestGuide · Účinnost od 1. 6. 2025 · <a href="/data?lang=cs" style="color:#2fd0d8">Kde leží vaše data a jak je chráníme</a></footer>
</div>
"""

TERMS_EN = LEGAL_CSS + """
<title>Terms of Service — SMARTEST GUIDE</title>
<meta name="description" content="Terms of Service for SMARTEST GUIDE — the AI concierge for hotels. Subscription, payment, cancellation and guest terms.">
<div class="topbar">
  <div class="logo"><img src="/static/img/logo-inverse.svg" alt=""/>Smartest<span>Guide</span></div>
  <div class="lang-switch">
    <a href="/terms?lang=cs">🇨🇿 CZ</a>
    <a href="/terms?lang=en" class="active">🇬🇧 EN</a>
  </div>
</div>
<div class="container">
  <a href="/landing" class="back">← Back to homepage</a>
  <h1>Terms of Service</h1>
  <div class="subtitle">SmartestGuide for accommodation providers · Effective from 1 June 2025</div>

  <h2>I. Introduction</h2>
  <p><strong>Provider:</strong> Native Hotel Guide s.r.o., Korunní 2569/108, Prague 10, Czech Republic, Company ID: 231 12 905</p>
  <p>These Terms govern the rights and obligations of the Provider and the accommodation facility (Client) in connection with the rental and use of the SmartestGuide application — an AI concierge for hotel guests.</p>

  <h2>II. Pricing and payment</h2>
  <ul>
    <li>Monthly fee: <strong>€199</strong> for hotels up to 100 beds; above 100 beds +€2/bed/month</li>
    <li>Payments are processed automatically by card or bank transfer via the payment gateway</li>
    <li>First <strong>14 days free</strong> — trial period with no charge</li>
    <li>Introductory pricing is maintained for the duration of continuous subscription</li>
    <li>No activation or end-user licence fees</li>
  </ul>

  <h2>III. Client rights and obligations</h2>
  <ul>
    <li>The Client is solely responsible for the accuracy and legality of content uploaded to the app</li>
    <li>Content must not be false, discriminatory, pornographic, violent or unlawful</li>
    <li>The app may not be sublicensed, redistributed or used for other properties</li>
    <li>The Client must protect administration access credentials</li>
  </ul>

  <h2>IV. Provider rights and obligations</h2>
  <ul>
    <li>The Provider operates the application on its own cloud infrastructure</li>
    <li>The Provider may add new features over time (new features may be subject to additional charges)</li>
    <li>The Provider collects anonymised usage data to improve the service</li>
  </ul>

  <h2>V. Limitation of liability</h2>
  <p>The Provider is not liable for the accuracy of Client-uploaded content, technical outages caused by third parties, or loss of profit. Total Provider liability is limited to 3 monthly fees paid by the Client.</p>

  <h2>VI. Termination</h2>
  <ul>
    <li><strong>The Client may cancel the subscription at any time</strong> — in the hotel portal or by email to the Provider</li>
    <li><strong>Cancellation during the trial period</strong> (first 14 days): free of charge, nothing is billed</li>
    <li><strong>Cancellation after the trial period:</strong> the subscription ends at the end of the current billing month. The fee for the started month is non-refundable (including pro-rata); the service remains fully available to the Client until the end of that month, and no further payments are charged</li>
    <li><strong>Provider:</strong> may terminate immediately upon material breach or payment default exceeding 14 days</li>
  </ul>

  <h2>VII. Guest terms</h2>
  <p>Guests use the app free of charge for personal, non-commercial purposes. All content (hotel information, recommendations) is managed by the hotel — the Provider does not warrant the accuracy of this content. For critical information (allergens, prices), we recommend verifying directly with hotel staff.</p>

  <h2>VIII. General provisions</h2>
  <ul>
    <li>These Terms are governed by the laws of the Czech Republic</li>
    <li>Disputes are resolved preferably amicably; otherwise by the competent courts of the Czech Republic</li>
    <li>Changes to these Terms are communicated by email with 30 days' notice</li>
  </ul>

  <footer>© 2025 Native Hotel Guide s.r.o. · SmartestGuide · Effective from 1 June 2025 · <a href="/data?lang=en" style="color:#2fd0d8">Where your data lives and how we protect it</a></footer>
</div>
"""

# ─────────────────────────────────────────────
# Firemní údaje (dodavatel na faktuře)
# ─────────────────────────────────────────────
class CompanySettingsRequest(BaseModel):
    company_name: Optional[str] = None
    company_ico: Optional[str] = None
    company_dic: Optional[str] = None
    company_email: Optional[str] = None
    company_phone: Optional[str] = None
    company_address: Optional[str] = None
    company_city: Optional[str] = None
    company_bank: Optional[str] = None
    company_iban: Optional[str] = None
    cc_email: Optional[str] = None
    company_vat_payer: Optional[bool] = None   # jsme plátci DPH?
    company_vat_rate: Optional[float] = None   # základní sazba DPH (%), default 21

@app.get("/api/settings/company")
def get_company_settings():
    s = db_get_settings()
    out = {k: s.get(k, "") for k in ["company_name","company_ico","company_dic","company_email","company_phone","company_address","company_city","company_bank","company_iban","cc_email"]}
    out["company_vat_payer"] = bool(s.get("company_vat_payer", False))
    out["company_vat_rate"] = float(s.get("company_vat_rate", 21))
    return out

@app.post("/api/settings/company")
def save_company_settings(req: CompanySettingsRequest):
    db_save_settings(req.model_dump(exclude_none=True))
    return {"status": "ok"}

@app.get("/api/ares/{ico}")
async def ares_lookup(ico: str):
    """Dohledá firmu dle IČO v českém registru ARES (oficiální, zdarma).
    Vrací název, DIČ a adresu pro autofill fakturačních údajů."""
    ico = "".join(ch for ch in (ico or "") if ch.isdigit())
    if len(ico) != 8:
        raise HTTPException(400, "IČO musí mít 8 číslic")
    url = f"https://ares.gov.cz/ekonomicke-subjekty-v-be/rest/ekonomicke-subjekty/{ico}"
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(url, headers={"accept": "application/json"})
        if r.status_code == 404:
            raise HTTPException(404, "Subjekt s tímto IČO nebyl v ARES nalezen")
        if r.status_code != 200:
            raise HTTPException(502, f"ARES nedostupný ({r.status_code})")
        d = r.json()
        sidlo = d.get("sidlo", {}) or {}
        return {
            "ico": d.get("ico", ico),
            "name": d.get("obchodniJmeno", ""),
            "dic": d.get("dic", ""),
            "address": sidlo.get("textovaAdresa", ""),
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"Chyba ARES: {str(e)}")

# ─────────────────────────────────────────────
# Provize (externisté / affiliate)
# ─────────────────────────────────────────────
def _norm_ref(code: str) -> str:
    return re.sub(r'[^A-Za-z0-9]', '', (code or '')).upper()

class CommissionSettingsRequest(BaseModel):
    commission_enabled: Optional[bool] = None
    commission_amount: Optional[float] = None      # CZK, fixní za získaný hotel
    commission_hold_days: Optional[int] = None

@app.get("/api/settings/commission")
def get_commission_settings():
    s = db_get_settings()
    return {
        "commission_enabled": bool(s.get("commission_enabled", False)),
        "commission_amount": float(s.get("commission_amount", 400)),
        "commission_currency": "CZK",
        "commission_hold_days": int(s.get("commission_hold_days", 30)),
    }

@app.post("/api/settings/commission")
def save_commission_settings(req: CommissionSettingsRequest):
    db_save_settings(req.model_dump(exclude_none=True))
    return {"status": "ok"}

class PartnerRequest(BaseModel):
    name: str
    email: Optional[str] = None
    referral_code: str
    ico: Optional[str] = None
    active: Optional[bool] = True
    note: Optional[str] = None
    contract_end: Optional[str] = None   # ISO datum ukončení smlouvy — provize běží ještě 6 měsíců (doběh)

def _partner_refs(p: dict) -> list:
    """Všechny kódy, kterými partnera lze trefit: aktuální + všechny dřívější (aliasy)."""
    out = [_norm_ref(p.get("referral_code", ""))]
    out += [_norm_ref(a) for a in (p.get("referral_aliases") or [])]
    return [r for r in out if r]


def _partner_by_ref(db: dict, ref: str):
    """Najde partnera podle kódu. Uznává i STARÉ kódy (aliasy) — když si partner nechá
    kód přejmenovat (např. aby v odkazu nebylo jeho jméno), dřív rozeslané odkazy
    musí dál připisovat provizi jemu. Jinak by přejmenování tiše zabilo atribuci."""
    ref = _norm_ref(ref)
    if not ref:
        return None
    for p in db.get("partners", {}).values():
        if ref in _partner_refs(p) and p.get("active", True):
            return p
    return None


# ── Otevření referral odkazu ────────────────────────────────────────────
# Do 9. 9. 2026 se nesledovalo vůbec nic — vědělo se jen, který hotel se nakonec
# zaregistroval. Partner tak neměl jak zjistit, jestli jeho odkaz vůbec někdo otevřel.
_REF_BOT_RE = re.compile(
    r"bot|crawl|spider|slurp|preview|facebookexternalhit|linkedinbot|slackbot|whatsapp|"
    r"telegram|discord|embedly|quora|pinterest|python-requests|curl|wget|headless|lighthouse",
    re.I)


def _log_ref_hit(request, ref: str):
    """Zapíše otevření odkazu s ?ref=. Roboty a náhledy odkazů ignoruje — jinak by
    každé sdílení na LinkedIn samo o sobě vyrobilo několik 'návštěv'."""
    code = _norm_ref(ref)
    if not code:
        return
    try:
        ua = (request.headers.get("user-agent") or "")
        if not ua or _REF_BOT_RE.search(ua):
            return
        db = db_load()
        if not _partner_by_ref(db, code):
            return                      # neznámý kód nezakládáme, ať se DB neplní šumem
        today = datetime.utcnow().strftime("%Y-%m-%d")
        rec = db.setdefault("ref_hits", {}).setdefault(
            code, {"total": 0, "days": {}, "first": "", "last": ""})
        rec["total"] = int(rec.get("total", 0)) + 1
        rec["days"][today] = int(rec["days"].get(today, 0)) + 1
        if not rec.get("first"):
            rec["first"] = today
        rec["last"] = today
        if len(rec["days"]) > 120:      # držíme jen posledních ~4 měsíce po dnech
            for k in sorted(rec["days"])[:-120]:
                rec["days"].pop(k, None)
        db_save(db)
    except Exception as e:
        logging.warning("Zápis otevření referral odkazu selhal (%s): %s", code, e)


def _ref_hits_for(db: dict, p: dict) -> dict:
    """Součet otevření přes VŠECHNY kódy partnera (aktuální i staré) — jinak by
    přejmenováním kódu partnerovi opticky zmizela dosavadní historie."""
    hits = db.get("ref_hits", {}) or {}
    total = 0
    d30 = 0
    last = ""
    _from = (datetime.utcnow() - timedelta(days=30)).strftime("%Y-%m-%d")
    for code in _partner_refs(p):
        rec = hits.get(code) or {}
        total += int(rec.get("total", 0) or 0)
        for day, n in (rec.get("days") or {}).items():
            if day >= _from:
                d30 += int(n or 0)
        if (rec.get("last") or "") > last:
            last = rec.get("last") or ""
    return {"total": total, "last30": d30, "last": last}

def _partner_link(code: str) -> str:
    """Partnerský odkaz má VŽDY stejný tvar: veřejná doména + krátká cesta.
    Dřív se bral podle toho, kde měl admin zrovna otevřené okno, takže partnerům
    odcházely odkazy na app.smartestguide.com i s nadbytečným /landing (9. 9. 2026)."""
    return f"{_SEO_BASE}/?ref={_norm_ref(code)}"


def _ref_taken_by_other(partners: dict, ref: str, skip_id: str = "") -> bool:
    """Kód nesmí kolidovat ani se STARÝM kódem jiného partnera — jinak by se
    dřívější odkazy začaly připisovat někomu jinému."""
    ref = _norm_ref(ref)
    for pid, p in partners.items():
        if pid == skip_id:
            continue
        if ref in _partner_refs(p):
            return True
    return False


@app.get("/api/partners/suggest-code")
def suggest_partner_code():
    """Neutrální kód bez jména — pro partnery, kterým vadí, že mají jméno v odkazu,
    který koluje po e-mailech a sítích."""
    db = db_load()
    partners = db.get("partners", {}) or {}
    import random as _rnd
    for _ in range(200):
        cand = "SG" + str(_rnd.randint(1000, 9999))
        if not _ref_taken_by_other(partners, cand):
            return {"status": "ok", "code": cand}
    return {"status": "ok", "code": "SG" + uuid.uuid4().hex[:6].upper()}


@app.get("/api/partners")
def list_partners():
    db = db_load()
    partners = list(db.get("partners", {}).values())
    comms = db.get("commissions", {})
    hotels = db.get("hotels", {})
    for p in partners:
        pc = [c for c in comms.values() if c.get("partner_id") == p["id"]]
        _phids = [hid for hid, h in hotels.items() if h.get("acquired_by") == p["id"]]
        _revenue = sum(i.get("amount_total", i.get("amount_eur", 0)) or 0
                       for i in db.get("invoices", {}).values()
                       if i.get("hotel_id") in _phids and i.get("status") == "paid")
        _hits = _ref_hits_for(db, p)
        p["_aliases"] = [a for a in _partner_refs(p)[1:]]
        p["_link"] = _partner_link(p.get("referral_code", ""))
        p["_stats"] = {
            "hits_total": _hits["total"], "hits_30d": _hits["last30"], "hits_last": _hits["last"],
            "hotels": len(_phids),
            "revenue_eur": round(_revenue, 2),
            "pending": sum(1 for c in pc if c.get("status") == "pending"),
            "approved": sum(1 for c in pc if c.get("status") == "approved"),
            "paid": sum(1 for c in pc if c.get("status") == "paid"),
            "owed_czk": round(sum(c.get("amount", 0) for c in pc if c.get("status") == "approved"), 2),
        }
    return {"status": "ok", "partners": partners}

@app.post("/api/partners")
def create_partner(req: PartnerRequest):
    db = db_load()
    partners = db.setdefault("partners", {})
    ref = _norm_ref(req.referral_code)
    if not ref:
        raise HTTPException(400, "Referral kód je povinný")
    for p in partners.values():
        if ref in _partner_refs(p):
            raise HTTPException(409, f"Referral kód {ref} už existuje")
    pid = str(uuid.uuid4())
    partner = {
        "id": pid, "name": req.name, "email": (req.email or "").strip(),
        "referral_code": ref, "ico": (req.ico or "").strip(),
        "active": True if req.active is None else bool(req.active),
        "note": req.note or "", "contract_end": (req.contract_end or "").strip()[:10],
        "created_at": datetime.utcnow().isoformat(),
    }
    partners[pid] = partner
    db_save(db)
    return {"status": "ok", "partner": partner}

@app.patch("/api/partners/{partner_id}")
def update_partner(partner_id: str, req: PartnerRequest):
    db = db_load()
    partners = db.setdefault("partners", {})
    if partner_id not in partners:
        raise HTTPException(404, "Partner nenalezen")
    ref = _norm_ref(req.referral_code)
    if not ref:
        raise HTTPException(400, "Referral kód je povinný")
    if _ref_taken_by_other(partners, ref, skip_id=partner_id):
        raise HTTPException(409, f"Referral kód {ref} už používá jiný partner (nebo ho měl dřív)")
    p = partners[partner_id]
    # Změna kódu: starý si necháme jako alias, aby už rozeslané odkazy dál fungovaly
    # a připisovaly provizi témuž partnerovi (9. 9. 2026).
    _old = _norm_ref(p.get("referral_code", ""))
    if _old and _old != ref:
        _al = [_norm_ref(a) for a in (p.get("referral_aliases") or [])]
        if _old not in _al:
            _al.append(_old)
        p["referral_aliases"] = [a for a in _al if a and a != ref][:20]
    p.update({
        "name": req.name, "email": (req.email or "").strip(), "referral_code": ref,
        "ico": (req.ico or "").strip(),
        "active": True if req.active is None else bool(req.active), "note": req.note or "",
        "contract_end": (req.contract_end or "").strip()[:10],
    })
    db_save(db)
    return {"status": "ok", "partner": p}

@app.delete("/api/partners/{partner_id}")
def delete_partner(partner_id: str, request: Request):
    _check_danger(request)  # trvalé smazání partnera vyžaduje druhé heslo
    db = db_load()
    if partner_id in db.get("partners", {}):
        db["partners"].pop(partner_id)
        db_save(db)
    return {"status": "ok"}

@app.get("/api/partners/{partner_id}/qr")
def partner_qr(partner_id: str, request: Request):
    """QR kód s referral odkazem partnera (LinkedIn upozaďuje příspěvky s odkazy — QR je řešení)."""
    from fastapi.responses import Response
    db = db_load()
    p = db.get("partners", {}).get(partner_id)
    if not p:
        raise HTTPException(404, "Partner nenalezen")
    url = _partner_link(p.get("referral_code", ""))
    png = _generate_qr_png_branded(url, size=600)
    return Response(content=png, media_type="image/png",
                    headers={"Content-Disposition":
                             f'inline; filename="{_fname_ascii("SMARTEST-GUIDE-QR", p.get("name", ""), p.get("referral_code", ""))}.png"'})

@app.get("/api/partners/{partner_id}/qr-poster")
def partner_qr_poster(partner_id: str, request: Request):
    """Tiskový QR plakát pro partnera (LinkedIn/akce) — stejný brand jako hotelové tiskoviny."""
    db = db_load()
    p = db.get("partners", {}).get(partner_id)
    if not p:
        raise HTTPException(404, "Partner nenalezen")
    base = get_base_url(request)
    ref = p.get("referral_code", "")
    url = _partner_link(ref)
    html = f"""<!DOCTYPE html><html><head><meta charset="utf-8">
<title>{_print_title("SMARTEST GUIDE", "QR plakát", p.get("name", "partner"), ref)}</title>
<link rel="icon" type="image/svg+xml" href="/static/img/favicon.svg"/>
<link rel="stylesheet" href="/static/fonts/fonts.css">
<script src="https://cdn.jsdelivr.net/npm/qrcode-generator@1.4.4/qrcode.js"></script>
<style>*{{box-sizing:border-box;-webkit-print-color-adjust:exact;print-color-adjust:exact}}
body{{margin:0;background:#f6f8fc;display:flex;justify-content:center;padding:32px;font-family:'Manrope',sans-serif}}
.btn{{position:fixed;top:16px;right:16px;border:none;border-radius:8px;padding:10px 18px;font-weight:700;font-size:14px;cursor:pointer;background:#2c5fae;color:#fff}}
@media print{{.btn{{display:none}}body{{background:#fff;padding:0}}@page{{margin:0}}}}</style></head>
<body><button class="btn" onclick="window.print()">🖨️ Tisknout / PDF</button>
<div style="position:relative;width:800px;height:800px;background:#0c1b33;border-radius:24px;overflow:hidden;box-shadow:0 24px 60px rgba(12,27,51,.22)">
  <div style="position:absolute;top:0;left:0;right:0;height:5px;background:linear-gradient(90deg,#2c5fae,#2fd0d8)"></div>
  <div style="position:absolute;top:300px;left:50%;width:620px;height:620px;transform:translateX(-50%);border-radius:50%;background:radial-gradient(closest-side,rgba(47,208,216,.14),transparent 70%);pointer-events:none"></div>
  <div style="height:100%;display:flex;flex-direction:column;align-items:center;padding:58px 48px 44px;position:relative">
    <div translate="no" style="font-family:'Sora',sans-serif;font-weight:800;font-size:34px;color:#fff;display:flex;align-items:center;gap:10px"><img src="/static/img/logo-inverse.svg" alt="" style="width:36px;height:36px;display:block"/>SmartestGuide</div>
    <div style="margin-top:10px;font-size:13px;font-weight:600;letter-spacing:.22em;text-transform:uppercase;color:#2fd0d8">AI Concierge for Hotels</div>
    <div style="margin-top:24px;font-family:'Sora',sans-serif;font-weight:700;font-size:26px;color:#fff;text-align:center;line-height:1.3">Váš hotel odpovídá hostům 24/7<br>ve 100+ jazycích</div>
    <div style="margin-top:8px;font-size:15px;color:#c6d4ec">14 dní zdarma · bez instalace · nastavení za jeden den</div>
    <div style="position:relative;margin-top:24px;padding:22px;background:#ffffff;border-radius:20px;box-shadow:0 0 40px rgba(44,95,174,.15)">
      <div id="qr" style="width:380px;height:380px;display:flex;align-items:center;justify-content:center"></div>
      <div style="position:absolute;top:50%;left:50%;transform:translate(-50%,-50%);width:72px;height:72px;border-radius:15px;overflow:hidden;box-shadow:0 0 0 4px #ffffff"><img src="/static/img/favicon.svg" alt="" style="width:100%;height:100%;display:block"/></div>
    </div>
    <div style="margin-top:24px;font-family:'Sora',sans-serif;font-weight:700;font-size:22px;color:#fff;text-align:center">Naskenujte a vyzkoušejte zdarma</div>
    <div style="flex:1"></div>
    <div style="width:100%;height:1px;background:linear-gradient(90deg,transparent,rgba(47,208,216,.55),transparent)"></div>
    <div style="margin-top:16px;font-size:14px;font-weight:600;color:#2fd0d8">smartestguide.com</div>
  </div>
</div>
<script>
(function(){{function draw(){{var h=document.getElementById('qr');if(!h)return;if(!window.qrcode){{setTimeout(draw,120);return;}}
var qr=window.qrcode(0,'H');qr.addData('{url}');qr.make();var n=qr.getModuleCount(),S=380,cell=S/n,r='';
for(var i=0;i<n;i++)for(var j=0;j<n;j++)if(qr.isDark(i,j))r+='<rect x="'+(j*cell).toFixed(2)+'" y="'+(i*cell).toFixed(2)+'" width="'+(cell+0.4).toFixed(2)+'" height="'+(cell+0.4).toFixed(2)+'" fill="#0c1b33"/>';
h.innerHTML='<svg width="'+S+'" height="'+S+'" viewBox="0 0 '+S+' '+S+'" shape-rendering="crispEdges" xmlns="http://www.w3.org/2000/svg">'+r+'</svg>';}}draw();}})();
</script></body></html>"""
    return HTMLResponse(content=html)

@app.get("/api/partners/{partner_id}/report")
def partner_monthly_report(partner_id: str, month: str = ""):
    """Měsíční přehled pro partnera (smluvní povinnost à 30 dní + podklad pro fakturaci provize).
    Vrací: hotely přivedené partnerem + stav plateb v měsíci + provize za měsíc + kandidáty
    na ruční atribuci (neatribuované registrace se zdrojem LinkedIn v daném měsíci)."""
    db = db_load()
    p = db.get("partners", {}).get(partner_id)
    if not p:
        raise HTTPException(404, "Partner nenalezen")
    month = (month or datetime.utcnow().strftime("%Y-%m"))[:7]
    hotels = db.get("hotels", {})
    invoices = db.get("invoices", {})
    comms = db.get("commissions", {})
    rows = []
    for hid, h in hotels.items():
        if h.get("acquired_by") != partner_id:
            continue
        paid_now = any(i.get("hotel_id") == hid and i.get("status") == "paid"
                       and str(i.get("issued_at", i.get("created_at", "")))[:7] == month
                       for i in invoices.values())
        rows.append({
            "hotel_id": hid, "name": h.get("name", ""),
            "active": bool(h.get("subscription_active")), "is_free": bool(h.get("is_free")),
            "acquired_at": str(h.get("acquired_at", ""))[:10],
            "paid_this_month": paid_now,
        })
    month_comms = [c for c in comms.values() if c.get("partner_id") == partner_id
                   and (c.get("period") or str(c.get("created_at", ""))[:7]) == month]
    # Kandidáti na ruční atribuci: v daném měsíci registrované hotely bez partnera se zdrojem linkedin
    candidates = [{"name": h.get("name", ""), "created_at": str(h.get("created_at", ""))[:10],
                   "source": h.get("source", "")}
                  for h in hotels.values()
                  if (h.get("acquired_by") in (None, "", "auto"))
                  and str(h.get("created_at", ""))[:7] == month
                  and (h.get("source") or "").lower() in ("linkedin", "social")]
    # Otevření referral odkazu za daný měsíc — přes všechny kódy partnera (i staré)
    _hits_month = 0
    for _code in _partner_refs(p):
        for _day, _n in ((db.get("ref_hits", {}).get(_code) or {}).get("days") or {}).items():
            if _day[:7] == month:
                _hits_month += int(_n or 0)
    return {"status": "ok", "partner": {"id": partner_id, "name": p.get("name", ""),
                                        "referral_code": p.get("referral_code", ""),
                                        "referral_aliases": [a for a in _partner_refs(p)[1:]],
                                        "contract_end": p.get("contract_end", "")},
            "month": month, "hotels": rows, "link_opens": _hits_month,
            "commissions": sorted(month_comms, key=lambda c: c.get("created_at", "")),
            "commission_total_czk": round(sum(c.get("amount", 0) for c in month_comms), 2),
            "attribution_candidates": candidates}

@app.get("/api/economics")
def economics_overview():
    """Ekonomika per hotel: příjmy (zaplacené faktury, EUR→CZK), provize (CZK), odhad nákladů
    na AI (dotazy × sazba) a zisk. AI náklad je ODHAD — tokeny se per hotel netrackují."""
    db = db_load()
    s = db_get_settings()
    rate = float(s.get("eco_eur_czk", 25.0))
    cost_q = float(s.get("eco_ai_cost_per_question_czk", 0.20))
    fixed_m_legacy = float(s.get("eco_fixed_monthly_czk", 0.0))
    usd_czk = float(s.get("eco_usd_czk", 23.0))
    stripe_pct = float(s.get("eco_stripe_pct", 1.5))          # % z platby (Stripe EU karty)
    stripe_fix_eur = float(s.get("eco_stripe_fix_eur", 0.25)) # fix za transakci
    cost_items = s.get("eco_cost_items") or [
        {"name": "Railway (app + Postgres)", "monthly_czk": 500},
        {"name": "Doména smartestguide.com", "monthly_czk": 25},
        {"name": "Forpsi Redirect", "monthly_czk": 10},
        {"name": "Brevo (e-maily)", "monthly_czk": 0},
        {"name": "Ostatní / rezerva", "monthly_czk": 0},
    ]
    fixed_m_items = round(sum(float(i.get("monthly_czk", 0) or 0) for i in cost_items), 2)
    fixed_m = fixed_m_items if cost_items else fixed_m_legacy
    # Ceníky API (USD): Claude Haiku 4.5 $1/M in + $5/M out; Whisper $0.006/min.
    # HLAS: od 7. 8. 2026 mluví Alex přes ElevenLabs, což je řádově dražší než OpenAI TTS
    # (Starter 6 $ / 30k kreditů ≈ 200 $ za milion znaků; OpenAI bylo ~15 $). Sazba je proto
    # v Nastavení ekonomiky editovatelná — po změně tarifu ji přepočítej: cena tarifu / kredity × 1 000 000.
    _P_TTS = float(s.get("eco_tts_usd_per_1m", 200.0))
    _P_IN, _P_OUT, _P_STT = 1.0, 5.0, 0.006
    invoices = db.get("invoices", {})
    comms = db.get("commissions", {})
    analytics = db.get("analytics", {})
    rows = []
    paid_months = set()
    for hid, h in db.get("hotels", {}).items():
        revenue_eur = 0.0
        paid_tx = 0
        for i in invoices.values():
            if i.get("hotel_id") == hid and i.get("status") == "paid":
                revenue_eur += float(i.get("amount_total", i.get("amount_eur", 0)) or 0)
                paid_tx += 1
                mk = str(i.get("issued_at", i.get("created_at", "")))[:7]
                if mk:
                    paid_months.add(mk)
        stripe_fee_czk = round((revenue_eur * stripe_pct / 100.0 + paid_tx * stripe_fix_eur) * rate, 2)
        comm_all = sum(float(c.get("amount", 0) or 0) for c in comms.values()
                       if c.get("hotel_id") == hid and c.get("status") != "canceled")
        comm_paid = sum(float(c.get("amount", 0) or 0) for c in comms.values()
                        if c.get("hotel_id") == hid and c.get("status") == "paid")
        questions = int((analytics.get(hid, {}) or {}).get("total", 0) or 0)
        # PŘESNÉ MĚŘENÍ (od 1. 8. 2026): reálné tokeny/znaky/sekundy per měsíc; starší provoz bez dat → odhad
        _usage = (analytics.get(hid, {}) or {}).get("ai_usage", {}) or {}
        _in = sum(int(u.get("in", 0) or 0) for u in _usage.values())
        _out = sum(int(u.get("out", 0) or 0) for u in _usage.values())
        _tts = sum(int(u.get("tts_chars", 0) or 0) for u in _usage.values())
        _stt = sum(float(u.get("stt_sec", 0) or 0) for u in _usage.values())
        measured = bool(_in or _out or _tts or _stt)
        # Rozdělení na TEXT (mozek Alexe = Claude) a HLAS (čtení nahlas + přepis mikrofonu).
        # Hlas je od 7. 8. 2026 řádově dražší, takže bez rozpadu není vidět, kde peníze mizí.
        if measured:
            _usd_text = (_in / 1e6) * _P_IN + (_out / 1e6) * _P_OUT
            _usd_voice = (_tts / 1e6) * _P_TTS + (_stt / 60.0) * _P_STT
            ai_text = round(_usd_text * usd_czk, 2)
            ai_voice = round(_usd_voice * usd_czk, 2)
            ai_cost = round(ai_text + ai_voice, 2)
        else:
            ai_cost = round(questions * cost_q, 2)
            ai_text, ai_voice = ai_cost, 0.0   # odhad neumí rozlišit, počítá se jako text
        revenue_czk = round(revenue_eur * rate, 2)
        profit = round(revenue_czk - comm_all - ai_cost - stripe_fee_czk, 2)
        rows.append({
            "hotel_id": hid, "name": h.get("name", ""),
            "active": bool(h.get("subscription_active")), "is_free": bool(h.get("is_free")),
            "questions": questions,
            "revenue_eur": round(revenue_eur, 2), "revenue_czk": revenue_czk,
            "commission_czk": round(comm_all, 2), "commission_paid_czk": round(comm_paid, 2),
            "ai_cost_czk": ai_cost, "ai_text_czk": ai_text, "ai_voice_czk": ai_voice,
            "ai_measured": measured, "stripe_fee_czk": stripe_fee_czk, "paid_tx": paid_tx,
            "ai_tokens_in": _in, "ai_tokens_out": _out,
            "ai_tts_chars": _tts, "ai_stt_sec": round(_stt, 1), "profit_czk": profit,
        })
    rows.sort(key=lambda r: -r["profit_czk"])
    months_active = max(len(paid_months), 1)
    totals = {
        "questions": sum(r["questions"] for r in rows),
        "revenue_eur": round(sum(r["revenue_eur"] for r in rows), 2),
        "revenue_czk": round(sum(r["revenue_czk"] for r in rows), 2),
        "commission_czk": round(sum(r["commission_czk"] for r in rows), 2),
        "ai_cost_czk": round(sum(r["ai_cost_czk"] for r in rows), 2),
        "ai_text_czk": round(sum(r["ai_text_czk"] for r in rows), 2),
        "ai_voice_czk": round(sum(r["ai_voice_czk"] for r in rows), 2),
        "ai_tts_chars": sum(r["ai_tts_chars"] for r in rows),
        "ai_stt_sec": round(sum(r["ai_stt_sec"] for r in rows), 1),
        "stripe_fee_czk": round(sum(r["stripe_fee_czk"] for r in rows), 2),
        "profit_czk": round(sum(r["profit_czk"] for r in rows), 2),
    }
    fixed_total = round(fixed_m * months_active, 2)
    totals["fixed_czk"] = fixed_total
    totals["months_active"] = months_active
    totals["net_profit_czk"] = round(totals["profit_czk"] - fixed_total, 2)
    return {"status": "ok", "rows": rows, "totals": totals,
            "params": {"eur_czk": rate, "ai_cost_per_question_czk": cost_q,
                       "fixed_monthly_czk": fixed_m, "usd_czk": usd_czk,
                       "stripe_pct": stripe_pct, "stripe_fix_eur": stripe_fix_eur,
                       "tts_usd_per_1m": _P_TTS,
                       "cost_items": cost_items}}

class EconomicsSettingsRequest(BaseModel):
    eur_czk: float = 25.0
    ai_cost_per_question_czk: float = 0.20
    fixed_monthly_czk: float = 0.0
    usd_czk: float = 23.0
    stripe_pct: float = 1.5
    stripe_fix_eur: float = 0.25
    tts_usd_per_1m: float = 200.0     # ElevenLabs Starter (6 $ / 30k kreditů)
    cost_items: Optional[List[dict]] = None

@app.post("/api/economics/settings")
def save_economics_settings(req: EconomicsSettingsRequest):
    db_save_settings({
        "eco_eur_czk": max(1.0, float(req.eur_czk)),
        "eco_ai_cost_per_question_czk": max(0.0, float(req.ai_cost_per_question_czk)),
        "eco_fixed_monthly_czk": max(0.0, float(req.fixed_monthly_czk)),
        "eco_usd_czk": max(1.0, float(req.usd_czk)),
        "eco_stripe_pct": max(0.0, float(req.stripe_pct)),
        "eco_stripe_fix_eur": max(0.0, float(req.stripe_fix_eur)),
        "eco_tts_usd_per_1m": max(0.0, float(req.tts_usd_per_1m)),
        "eco_cost_items": [
            {"name": str(i.get("name", ""))[:60], "monthly_czk": max(0.0, float(i.get("monthly_czk", 0) or 0))}
            for i in (req.cost_items or [])[:20] if isinstance(i, dict) and str(i.get("name", "")).strip()
        ],
    })
    return {"status": "ok"}

def _create_commission_if_eligible(db: dict, hotel_id: str, period: str = ""):
    """OPAKOVANÝ model (dohoda s J. Bártíkovou 21. 7. 2026): provize vzniká za KAŽDÝ
    zaplacený měsíc hotelu (400 Kč/měs), dokud je hotel platícím zákazníkem.
    Idempotentní per (hotel, měsíc). Doběh: po ukončení smlouvy partnera
    (partner.contract_end) běží provize ještě max 6 měsíců."""
    hotel = db.get("hotels", {}).get(hotel_id)
    if not hotel:
        return
    pid = hotel.get("acquired_by")
    if not pid or pid == "auto":
        return
    s = db.get("settings", {})
    if not s.get("commission_enabled"):
        return
    period = (period or datetime.utcnow().strftime("%Y-%m"))[:7]
    # Doběh 6 měsíců po ukončení smlouvy partnera
    partner = db.get("partners", {}).get(pid) or {}
    ce = (partner.get("contract_end") or "").strip()
    if ce:
        try:
            _end = datetime.fromisoformat(ce[:10])
            _cutoff = (_end + timedelta(days=183)).strftime("%Y-%m")
            if period > _cutoff:
                logging.info("Provize %s/%s: po doběhu smlouvy partnera (%s + 6 měs.) — negeneruji", hotel_id, period, ce)
                return
        except Exception:
            pass
    comms = db.setdefault("commissions", {})
    if any(c.get("hotel_id") == hotel_id and c.get("period") == period for c in comms.values()):
        return  # už vygenerováno za tento měsíc
    amount = float(s.get("commission_amount", 400))
    cid = str(uuid.uuid4())
    comms[cid] = {
        "id": cid, "partner_id": pid, "hotel_id": hotel_id, "period": period,
        "hotel_name": hotel.get("name", ""), "amount": round(amount, 2), "currency": "CZK",
        "status": "pending", "created_at": datetime.utcnow().isoformat(),
        "approved_at": None, "paid_at": None, "payout_reference": "",
    }
    logging.info("Provize %s vytvořena pro hotel %s (partner %s, %s CZK)", cid, hotel_id, pid, amount)

def _refresh_commission_statuses(db: dict) -> bool:
    """Lazy schvalování: pending → approved po uplynutí hold_days, pokud hotel stále aktivní."""
    from datetime import timedelta
    s = db.get("settings", {})
    hold = int(s.get("commission_hold_days", 30))
    now = datetime.utcnow()
    changed = False
    for c in db.get("commissions", {}).values():
        if c.get("status") != "pending":
            continue
        try:
            created = datetime.fromisoformat(c.get("created_at", ""))
        except Exception:
            continue
        if now >= created + timedelta(days=hold):
            hotel = db.get("hotels", {}).get(c.get("hotel_id"), {})
            if hotel.get("subscription_active"):
                c["status"] = "approved"
                c["approved_at"] = now.isoformat()
                changed = True
    return changed

@app.get("/api/commissions")
def list_commissions():
    db = db_load()
    if _refresh_commission_statuses(db):
        db_save(db)
    partners = db.get("partners", {})
    comms = sorted(db.get("commissions", {}).values(), key=lambda c: c.get("created_at", ""), reverse=True)
    for c in comms:
        c["partner_name"] = partners.get(c.get("partner_id"), {}).get("name", "?")
    return {"status": "ok", "commissions": comms}

@app.get("/api/docs/commissions", response_class=HTMLResponse)
def docs_commissions():
    """Byznys dokumentace systému provizí — otevře se z adminu."""
    return """<!DOCTYPE html><html lang="cs"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Provize pro externisty — jak to funguje</title>
<style>
:root{color-scheme:light dark}
body{font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;max-width:820px;margin:0 auto;padding:32px 20px 80px;line-height:1.7;color:#1a1a1a;background:#fff}
@media(prefers-color-scheme:dark){body{background:#15161a;color:#e6e4df}code{background:#2a2b31!important;color:#ffd7b0!important}.box{background:#1e1f25!important;border-color:#33343c!important}h1,h2{color:#fff!important}th{background:#23242b!important}}
h1{font-size:26px;border-bottom:3px solid #2fd0d8;padding-bottom:10px}
h2{font-size:19px;margin-top:34px;color:#111}
h2 .n{display:inline-block;background:#2fd0d8;color:#fff;width:26px;height:26px;line-height:26px;text-align:center;border-radius:50%;font-size:14px;margin-right:8px}
code{background:#f2efe9;padding:2px 6px;border-radius:5px;font-size:14px}
.box{background:#faf8f4;border:1px solid #e8e4dc;border-radius:10px;padding:14px 18px;margin:14px 0}
.tip{border-left:4px solid #00b894;padding-left:14px;color:#0a7a63}
table{border-collapse:collapse;width:100%;margin:12px 0}
th,td{border:1px solid #e8e4dc;padding:8px 10px;text-align:left;font-size:14px}
th{background:#faf8f4}
.flow{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:12px 0;font-size:14px;font-weight:600}
.flow span{background:#f2efe9;padding:6px 12px;border-radius:20px}
</style></head><body>
<h1>🤝 Provize pro externisty — jak to funguje</h1>
<p>Spolupracujeme s externisty (affiliate partnery), kteří přivádějí nové hotely. Když partner přivede hotel a ten <strong>skutečně zaplatí</strong>, náleží partnerovi provize. Tento systém všechno eviduje — kdo přivedl který hotel a co je/není vyplaceno. Peníze přes systém <strong>netečou</strong>, je to čistě evidence.</p>

<h2><span class="n">1</span>Partner (externista)</h2>
<p>Každého partnera založíš v adminu (sekce <em>Provize</em>). Potřebuješ: jméno, e-mail a <strong>IČO</strong> (partner ti bude fakturovat). Každý partner má svůj unikátní <strong>referral kód</strong>.</p>

<h2><span class="n">2</span>Referral kód — jak vzniká a k čemu je</h2>
<p>Referral kód je krátký unikátní identifikátor partnera, např. <code>JAN2026</code>. </p>
<ul>
<li><strong>Zadáváš ho ty</strong> při vytváření partnera (volíš něco zapamatovatelného — jméno + rok apod.).</li>
<li>Systém ho automaticky <strong>normalizuje</strong> — velká písmena, jen znaky A–Z a 0–9 (mezery a diakritika se odstraní), takže <code>jan 2026</code> → <code>JAN2026</code>.</li>
<li>Musí být <strong>unikátní</strong> — dva partneři nemůžou mít stejný kód (systém to hlídá).</li>
<li>Slouží k rozpoznání, <strong>který partner hotel přivedl</strong>.</li>
</ul>

<h2><span class="n">3</span>Referral link — jak funguje</h2>
<p>Z kódu se automaticky sestaví odkaz, který partner posílá hotelům:</p>
<div class="box"><code>https://www.smartestguide.com/landing?ref=JAN2026</code></div>
<p>Co se stane, když hotel přijde přes tento odkaz:</p>
<ol>
<li>Kód <code>ref=JAN2026</code> se <strong>uloží</strong> hotelu do prohlížeče (přežije i to, když odejde a vrátí se na stránku).</li>
<li>Když se hotel zaregistruje, kód se pošle na server a systém dohledá partnera → hotel dostane značku <strong>„získal partner Jan"</strong> (pole <code>acquired_by</code>).</li>
<li>Hotel bez platného kódu je veden jako <strong>„automatický"</strong> — bez nároku na provizi.</li>
</ol>
<p class="tip">💡 Tlačítko „Kopírovat link" u partnera v adminu zkopíruje přesně tento odkaz — partner ho jen pošle hotelu.</p>

<h2><span class="n">4</span>Kolik partner dostane</h2>
<p>V <strong>Nastavení provize</strong> zadáš jednu fixní částku v CZK, kterou dostane partner za každý přivedený hotel. Platí <strong>stejně pro všechny</strong> partnery.</p>

<h2><span class="n">5</span>Kdy provize vznikne</h2>
<p>Provize se vytvoří <strong>až po první SKUTEČNÉ platbě hotelu</strong> — tedy po skončení 14denního triálu, když hotel opravdu zaplatí. Za hotel, který jen prošel triálem a nezaplatil, provize <strong>nevzniká</strong>. Na jeden hotel připadá <strong>jedna</strong> provize.</p>

<h2><span class="n">6</span>Životní cyklus provize</h2>
<div class="flow"><span>⏳ pending</span> → <span>✅ approved</span> → <span>💸 paid</span></div>
<ul>
<li><strong>pending (čeká)</strong> — hotel poprvé zaplatil, běží <strong>zádržná lhůta</strong> (nastavitelná, např. 30 dní) jako ochrana proti hotelům, co hned zruší.</li>
<li><strong>approved (schváleno)</strong> — lhůta uplynula a hotel je stále aktivní → nárok potvrzen.</li>
<li><strong>paid (vyplaceno)</strong> — označíš ručně po zaplacení (viz níže).</li>
</ul>

<h2><span class="n">7</span>Výplata partnerovi</h2>
<ol>
<li>Vyplácejí se jen provize ve stavu <strong>approved</strong>.</li>
<li>Partner (OSVČ) ti vystaví <strong>fakturu</strong> na schválené provize.</li>
<li>Zaplatíš mu <strong>bankovním převodem</strong>.</li>
<li>V adminu klikneš u provize na <strong>„Vyplaceno"</strong> a zadáš číslo faktury / variabilní symbol.</li>
</ol>
<p class="tip">💡 <strong>Stripe se k výplatě nepoužívá</strong> — ten slouží k vybírání peněz od hotelů, ne k výplatě partnerům. Automatické výplaty (Stripe Connect) zvážíme až u více partnerů.</p>

<h2><span class="n">8</span>Daně</h2>
<p>Provize je zdanitelný příjem partnera; v ČR ji řeší vlastní fakturou (DPH/daňové dopady konzultuj s účetní). SmartestGuide pouze eviduje závazek a jeho úhradu.</p>
</body></html>"""

@app.post("/api/commissions/{commission_id}/pay")
def pay_commission(commission_id: str, reference: str = ""):
    db = db_load()
    comms = db.get("commissions", {})
    if commission_id not in comms:
        raise HTTPException(404, "Provize nenalezena")
    comms[commission_id]["status"] = "paid"
    comms[commission_id]["paid_at"] = datetime.utcnow().isoformat()
    comms[commission_id]["payout_reference"] = reference
    db_save(db)
    return {"status": "ok", "commission": comms[commission_id]}

# ─────────────────────────────────────────────
# Faktury
# ─────────────────────────────────────────────
@app.get("/api/invoices")
def list_invoices():
    db = db_load()
    invoices = list(db.get("invoices", {}).values())
    invoices.sort(key=lambda x: x.get("created_at", ""), reverse=True)
    return {"status": "ok", "invoices": invoices}

# Pozn.: v produkci faktury NEMAŽEME (účetní doklady). Testovací faktury
# se pouze skrývají ve výpisu na frontendu (nedestruktivně).

_EU_COUNTRIES = {"AT","BE","BG","HR","CY","CZ","DK","EE","FI","FR","DE","GR","HU","IE",
                 "IT","LV","LT","LU","MT","NL","PL","PT","RO","SK","SI","ES","SE"}

def _compute_invoice_vat(price: float, hotel: dict, s: dict) -> dict:
    """DPH rozpad dle plátcovství dodavatele a země odběratele. price = základ bez DPH."""
    vat_payer = bool(s.get("company_vat_payer", False))
    rate = float(s.get("company_vat_rate", 21))
    country = (hotel.get("country") or "").upper().strip()
    has_dic = bool((hotel.get("dic") or "").strip())
    if not vat_payer:
        return {"vat_rate": 0, "vat_amount": 0.0, "amount_total": round(price, 2),
                "vat_note": "Nejsme plátci DPH."}
    # Dodavatel je CZ plátce DPH
    if country in ("", "CZ"):
        vat = round(price * rate / 100, 2)
        return {"vat_rate": rate, "vat_amount": vat, "amount_total": round(price + vat, 2), "vat_note": ""}
    if country in _EU_COUNTRIES and has_dic:
        return {"vat_rate": 0, "vat_amount": 0.0, "amount_total": round(price, 2),
                "vat_note": "Přenesení daňové povinnosti / reverse charge — daň odvede zákazník."}
    if country in _EU_COUNTRIES:
        vat = round(price * rate / 100, 2)
        return {"vat_rate": rate, "vat_amount": vat, "amount_total": round(price + vat, 2),
                "vat_note": "EU odběratel bez DIČ — ověř režim DPH s účetní."}
    return {"vat_rate": 0, "vat_amount": 0.0, "amount_total": round(price, 2),
            "vat_note": "Mimo EU — bez DPH (vývoz služby)."}

def _create_invoice_record(db: dict, hotel_id: str, hotel: dict, status: str = "issued", trial: bool = False, payment_due: str = None, amount_net: float = None) -> dict:
    """Vytvoří fakturu / trial záznam pro hotel a vloží do db['invoices']. Volá db_save volající.
    trial=True → nulový záznam (status 'trial') s budoucí částkou a datem první platby."""
    import calendar, re as _re
    from datetime import timedelta as _td
    beds = hotel.get("bed_count") or hotel.get("subscription_paid_beds") or 0
    s = db_get_settings()
    base = int(s.get("pricing_base", 199))
    threshold = int(s.get("pricing_threshold", 100))
    per_bed = float(s.get("pricing_per_bed", 2))
    price = base if beds <= threshold else base + (beds - threshold) * per_bed
    if amount_net is not None:
        price = float(amount_net)   # skutečně stržená částka (skupinová faktura ze Stripe)
    now = datetime.utcnow()
    if "invoices" not in db:
        db["invoices"] = {}
    month_prefix = f"SG-{now.strftime('%Y%m')}-"
    month_count = sum(1 for inv in db["invoices"].values() if inv.get("invoice_number","").startswith(month_prefix))
    invoice_number = f"{month_prefix}{month_count + 1:04d}"
    period_from = now.replace(day=1).date().isoformat()
    last_day = calendar.monthrange(now.year, now.month)[1]
    period_to = now.replace(day=last_day).date().isoformat()
    vat = _compute_invoice_vat(price, hotel, s)
    due_date = (now + _td(days=14)).date().isoformat()
    variable_symbol = _re.sub(r"\D", "", invoice_number) or str(int(now.timestamp()))
    inv_id = str(uuid.uuid4())
    if trial:
        net = 0.0; v_amount = 0.0; total = 0.0; inv_status = "trial"
    else:
        net = round(price, 2); v_amount = vat["vat_amount"]; total = vat["amount_total"]; inv_status = status
    invoice = {
        "id": inv_id, "invoice_number": invoice_number, "hotel_id": hotel_id,
        "hotel_name": hotel.get("name",""),
        "hotel_billing_name": (hotel.get("billing_name") or "").strip(),
        "hotel_address": hotel.get("address",""),
        "hotel_email": (hotel.get("email") or ""),
        "hotel_ico": (hotel.get("ico") or "").strip(),
        "hotel_dic": (hotel.get("dic") or "").strip(),
        "hotel_country": (hotel.get("country") or "").upper().strip(),
        "beds": beds,
        "amount_eur": net,        # základ bez DPH (zpětná kompatibilita)
        "amount_net": net,
        "vat_rate": vat["vat_rate"],
        "vat_amount": v_amount,
        "amount_total": total,
        "amount_local": total,  # částka k úhradě (vč. DPH)
        "vat_note": (f"Trial (14 dní zdarma) — první platba {payment_due or due_date}. Zatím neúčtováno." if trial else vat["vat_note"]),
        "currency_code": "EUR", "currency_symbol": "€",
        "period_from": period_from, "period_to": period_to,
        "due_date": due_date, "variable_symbol": variable_symbol,
        "status": inv_status,
        "created_at": now.isoformat(), "updated_at": now.isoformat(),
    }
    if trial:
        invoice["is_trial"] = True
        invoice["future_amount_net"] = round(price, 2)
        invoice["future_amount_total"] = vat["amount_total"]
        invoice["payment_due"] = payment_due or due_date
    db["invoices"][inv_id] = invoice
    return invoice


@app.post("/api/hotels/{hotel_id}/invoices/generate")
def generate_invoice(hotel_id: str):
    db = db_load()
    if hotel_id not in db["hotels"]:
        raise HTTPException(404, "Hotel nenalezen")
    hotel = db["hotels"][hotel_id]
    if not hotel.get("subscription_active"):
        raise HTTPException(400, "Hotel nemá aktivní předplatné")
    invoice = _create_invoice_record(db, hotel_id, hotel)
    db_save(db)
    return {"status": "ok", "invoice": invoice}

@app.patch("/api/invoices/{invoice_id}/status")
def update_invoice_status(invoice_id: str, status: str):
    db = db_load()
    if "invoices" not in db or invoice_id not in db["invoices"]:
        raise HTTPException(404, "Faktura nenalezena")
    if status not in ("issued", "paid", "cancelled"):
        raise HTTPException(400, "Neplatný stav")
    db["invoices"][invoice_id]["status"] = status
    db["invoices"][invoice_id]["updated_at"] = datetime.utcnow().isoformat()
    if status == "paid":
        db["invoices"][invoice_id]["paid_at"] = datetime.utcnow().isoformat()
    db_save(db)
    return {"status": "ok", "invoice": db["invoices"][invoice_id]}

@app.get("/api/invoices/{invoice_id}/pdf")
def download_invoice_pdf(invoice_id: str, request: Request, token: str = ""):
    from io import BytesIO
    from fastapi.responses import StreamingResponse
    db = db_load()
    if "invoices" not in db or invoice_id not in db["invoices"]:
        raise HTTPException(404, "Faktura nenalezena")
    inv = db["invoices"][invoice_id]
    # Přístup: buď hotel z portálu (platný token na svou fakturu), nebo přihlášený admin
    if token:
        h = find_hotel_by_token(token)
        if not h or inv.get("hotel_id") != h.get("id"):
            raise HTTPException(403, "Neplatny token pro tuto fakturu")
    elif _ADMIN_TOKEN and request.cookies.get("sg_admin", "") != _ADMIN_TOKEN:
        raise HTTPException(403, "Neautorizováno")
    s = db_get_settings()
    try:
        pdf_bytes = _build_invoice_pdf_bytes(inv, s)
    except ImportError:
        raise HTTPException(500, "reportlab není nainstalován")
    except Exception as e:
        raise HTTPException(500, f"Chyba PDF: {str(e)}")
    safe_num = (inv.get("invoice_number") or invoice_id).replace("/", "-")
    return StreamingResponse(BytesIO(pdf_bytes), media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="faktura-{safe_num}.pdf"'})


# ─────────────────────────────────────────────
# Znalostní báze hotelu — cesty jsou v kb_routes.py
# ─────────────────────────────────────────────
def _note_unanswered(hotel_id: str, q: str, lang: str = ""):
    """Hledání v portálu nic nenašlo (nebo dostalo palec dolů) → dotaz jde do „Alex se učí“."""
    db = db_load()
    if hotel_id not in db.get("hotels", {}):
        return
    a = db.setdefault("analytics", {}).setdefault(hotel_id, {"total": 0, "topics": {}})
    if alex_learn.add_pending(a, q, lang, datetime.utcnow(), "Hledání v portálu"):
        analytics_view.prune_unanswered(a, datetime.utcnow())
        db_save(db)

kb_routes.setup(
    app,
    note_unanswered=_note_unanswered,
    db_load=db_load,
    find_hotel_by_token=find_hotel_by_token,
    resolve_hotel=_resolve_hotel,
    admin_token=lambda: _ADMIN_TOKEN,
    rate_limit_ok=_rate_limit_ok,
    client_ip=_client_ip,
    get_base_url=get_base_url,
    staging_banner=_staging_banner,
    get_settings=db_get_settings,
    learn_block=alex_learn.prompt_block,
    database_url=DATABASE_URL,
)

# Doporučené firmy: návrh karty z webu nebo z vyfoceného letáku (cesty jsou v partners.py, nic neukládají)
partners.setup(app, find_hotel_by_token=find_hotel_by_token, get_settings=db_get_settings,
               rate_limit_ok=_rate_limit_ok, client_ip=_client_ip)

# ─────────────────────────────────────────────
# Veřejné API (/api/v1) a onboarding vývojářů (/developers) — cesty jsou v sg_api.py
# ─────────────────────────────────────────────
async def _api_guest_chat(hotel_id: str, message: str, language: str, history: list, device_id: str, request: Request) -> dict:
    return await guest_chat(GuestChatRequest(hotel_id=hotel_id, message=message, language=language or "en", history=history,
                                             auto_lang=True, device_id=device_id), request)

async def _api_send_verification(email: str, name: str, link: str, cs: bool) -> bool:
    return await _brevo_send(sg_api.verification_email(email, name, link, cs), "overeni vyvojare API")

sg_api.setup(
    app,
    db_load=db_load,
    resolve_hotel=_resolve_hotel,
    rate_limit_ok=_rate_limit_ok,
    client_ip=_client_ip,
    get_base_url=get_base_url,
    staging_banner=_staging_banner,
    guest_chat=_api_guest_chat,
    guest_url=_guest_url,
    send_email=_api_send_verification,
)

# Napojení pro AI asistenty (MCP, adresa /mcp) — cesty jsou v sg_mcp.py
sg_mcp.setup(app, db_load=db_load, resolve_hotel=_resolve_hotel, rate_limit_ok=_rate_limit_ok, client_ip=_client_ip,
             get_base_url=get_base_url, guest_chat=_api_guest_chat, guest_url=_guest_url)

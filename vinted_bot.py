#!/usr/bin/env python3
"""
Vinted notifier - osservatore passivo.

- Nessun login e nessun cookie del tuo account: legge solo la ricerca pubblica.
- Non compra, non scrive messaggi, non mette preferiti: manda solo notifiche.
- Se Vinted risponde con un blocco (403/429) si ferma subito, senza insistere.

Uso:
    python vinted_bot.py          # esecuzione normale (loop per qualche minuto)
    python vinted_bot.py --test   # prova di connessione + messaggio di test
"""
import argparse
import json
import os
import random
import re
import sys
import time
from pathlib import Path

import requests
import yaml

BASE_DIR = Path(__file__).parent
CONFIG_PATH = BASE_DIR / "config.yml"
STATE_PATH = BASE_DIR / "seen.json"
MAX_SEEN_PER_SEARCH = 500

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


class Blocked(Exception):
    """Vinted ci ha bloccato (403/429): meglio fermarsi."""


# ----------------------------------------------------------------- Vinted ---
class Vinted:
    def __init__(self, domain):
        self.base = f"https://{domain}"
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": USER_AGENT,
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "it-IT,it;q=0.9,en;q=0.5",
            }
        )
        self.ready = False

    def warm_up(self):
        """Visita la home una volta per ottenere i cookie pubblici di sessione."""
        r = self.session.get(self.base, timeout=20)
        if r.status_code in (403, 429):
            raise Blocked(f"home -> HTTP {r.status_code}")
        r.raise_for_status()
        self.ready = True

    def search(self, params):
        if not self.ready:
            self.warm_up()
        url = f"{self.base}/api/v2/catalog/items"
        r = self.session.get(url, params=params, timeout=20)
        if r.status_code == 401:  # sessione scaduta: una sola ripetizione
            self.warm_up()
            r = self.session.get(url, params=params, timeout=20)
        if r.status_code in (403, 429):
            raise Blocked(f"ricerca -> HTTP {r.status_code}")
        r.raise_for_status()
        return r.json().get("items", [])


# ------------------------------------------------------------ Utilita' ---
def norm(text):
    return re.sub(r"\s+", " ", str(text).lower()).strip()


def parse_price(item):
    price = item.get("price")
    if isinstance(price, dict):
        amount, currency = price.get("amount"), price.get("currency_code", "EUR")
    else:
        amount, currency = price, item.get("currency", "EUR")
    try:
        amount = float(amount)
    except (TypeError, ValueError):
        amount = None
    return amount, currency


def item_link(item, base):
    url = item.get("url") or ""
    if url.startswith("http"):
        return url
    if url:
        return base + url
    return f"{base}/items/{item.get('id')}"


def item_photo(item):
    photo = item.get("photo") or {}
    return photo.get("full_size_url") or photo.get("url")


def matches(item, search):
    text = norm(f"{item.get('title', '')} {item.get('brand_title', '')}")
    # ogni voce di must_include e' un gruppo: basta una alternativa separata da |
    for group in search.get("must_include", []) or []:
        options = [norm(o) for o in str(group).split("|") if o.strip()]
        if options and not any(o in text for o in options):
            return False
    for word in search.get("exclude", []) or []:
        if norm(word) and norm(word) in text:
            return False
    amount, _ = parse_price(item)
    if amount is not None:
        if search.get("price_min") is not None and amount < float(search["price_min"]):
            return False
        if search.get("price_max") is not None and amount > float(search["price_max"]):
            return False
    return True


# ----------------------------------------------------------- Notifiche ---
def send_telegram(text, link=None, photo=None):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        log("Telegram: token o chat id mancanti nei Secrets, salto.")
        return False
    api = f"https://api.telegram.org/bot{token}"
    markup = None
    if link:
        markup = {"inline_keyboard": [[{"text": "Apri su Vinted", "url": link}]]}
    try:
        if photo:
            payload = {"chat_id": chat_id, "photo": photo, "caption": text[:1000]}
            if markup:
                payload["reply_markup"] = json.dumps(markup)
            r = requests.post(f"{api}/sendPhoto", data=payload, timeout=20)
            if r.ok:
                return True
        payload = {"chat_id": chat_id, "text": text}
        if markup:
            payload["reply_markup"] = json.dumps(markup)
        r = requests.post(f"{api}/sendMessage", data=payload, timeout=20)
        if not r.ok:
            log(f"Telegram errore {r.status_code}: {r.text[:200]}")
        return r.ok
    except requests.RequestException as e:
        log(f"Telegram errore di rete: {e}")
        return False


def send_discord(text, title=None, link=None, photo=None):
    hook = os.environ.get("DISCORD_WEBHOOK_URL")
    if not hook:
        log("Discord: webhook mancante nei Secrets, salto.")
        return False
    embed = {"description": text[:2000], "color": 0x09B1BA}
    if title:
        embed["title"] = title[:250]
    if link:
        embed["url"] = link
    if photo:
        embed["image"] = {"url": photo}
    try:
        r = requests.post(hook, json={"embeds": [embed]}, timeout=20)
        if not r.ok:
            log(f"Discord errore {r.status_code}: {r.text[:200]}")
        return r.ok
    except requests.RequestException as e:
        log(f"Discord errore di rete: {e}")
        return False


def notify(cfg, text, title=None, link=None, photo=None):
    channels = cfg.get("notifications", {}) or {}
    if channels.get("telegram", True):
        send_telegram(text, link=link, photo=photo)
    if channels.get("discord", False):
        send_discord(text, title=title, link=link, photo=photo)


# --------------------------------------------------------------- Stato ---
def load_state():
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state):
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


# ------------------------------------------------------------- Ricerca ---
def build_params(search):
    params = {
        "search_text": search["query"],
        "order": "newest_first",
        "per_page": 30,
        "page": 1,
    }
    if search.get("price_min") is not None:
        params["price_from"] = search["price_min"]
    if search.get("price_max") is not None:
        params["price_to"] = search["price_max"]
    return params


def check_search(vinted, cfg, state, search, base):
    name = search["name"]
    first_run = name not in state
    seen = state.setdefault(name, [])
    seen_set = set(seen)

    items = vinted.search(build_params(search))
    new_items = [i for i in items if str(i.get("id")) not in seen_set]
    found = 0

    for item in reversed(new_items):  # dal piu' vecchio al piu' recente
        seen.append(str(item.get("id")))
        if first_run:
            continue  # al primo avvio memorizzo soltanto, niente raffica di notifiche
        if not matches(item, search):
            continue
        amount, currency = parse_price(item)
        price_txt = f"{amount:.0f} {currency}" if amount is not None else "prezzo n/d"
        link = item_link(item, base)
        text = (
            f"Nuovo annuncio: {name}\n"
            f"{item.get('title', '')}\n"
            f"Prezzo: {price_txt}\n"
            f"{link}"
        )
        notify(cfg, text, title=item.get("title"), link=link, photo=item_photo(item))
        found += 1
        log(f"[{name}] notificato: {item.get('title')} ({price_txt})")

    del seen[:-MAX_SEEN_PER_SEARCH]
    if first_run:
        notify(cfg, f"Ricerca attiva: {name}\nDa ora ti avviso sui nuovi annunci compatibili.")
        log(f"[{name}] primo avvio: memorizzati {len(new_items)} annunci esistenti")
    return found


def run(cfg):
    domain = cfg.get("vinted_domain", "vinted.it")
    base = f"https://{domain}"
    run_cfg = cfg.get("run", {}) or {}
    duration = float(run_cfg.get("duration_minutes", 4)) * 60
    interval = float(run_cfg.get("interval_seconds", 75))
    searches = cfg.get("searches", []) or []
    if not searches:
        log("Nessuna ricerca in config.yml.")
        return

    vinted = Vinted(domain)
    state = load_state()
    deadline = time.time() + duration

    while True:
        for search in searches:
            try:
                check_search(vinted, cfg, state, search, base)
            except Blocked as e:
                log(f"Vinted ha bloccato la richiesta ({e}). Mi fermo per non insistere.")
                save_state(state)
                return
            except requests.RequestException as e:
                log(f"Errore di rete su '{search.get('name')}': {e}")
            time.sleep(random.uniform(2, 5))  # pausa fra una ricerca e l'altra
        save_state(state)

        wait = interval * random.uniform(0.8, 1.2)
        if time.time() + wait >= deadline:
            break
        time.sleep(wait)
    log("Giro completato.")


def test(cfg):
    domain = cfg.get("vinted_domain", "vinted.it")
    searches = cfg.get("searches", []) or []
    search = searches[0] if searches else {"query": "iphone"}
    vinted = Vinted(domain)
    try:
        params = build_params(search)
        params["per_page"] = 5
        items = vinted.search(params)
    except Blocked as e:
        msg = f"TEST FALLITO: Vinted blocca questo IP ({e})."
        log(msg)
        notify(cfg, msg)
        return
    except Exception as e:  # noqa: BLE001
        msg = f"TEST FALLITO: errore inatteso ({e})."
        log(msg)
        notify(cfg, msg)
        return
    log(f"TEST OK: Vinted risponde, letti {len(items)} annunci.")
    for it in items[:3]:
        log(f" - {it.get('title')}")
    notify(cfg, f"TEST RIUSCITO: Vinted risponde ({len(items)} annunci letti). Il bot e' pronto.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--test", action="store_true")
    args = parser.parse_args()
    cfg = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    if args.test:
        test(cfg)
    else:
        run(cfg)


if __name__ == "__main__":
    sys.exit(main())

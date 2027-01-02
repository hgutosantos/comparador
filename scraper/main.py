"""Coleta todos os sites e gera docs/data/products.json.

Uso:  python -m scraper.main            (todos os sites)
      python -m scraper.main --only Lupax
"""
import argparse
import asyncio
import datetime as dt
import hashlib
import json
import re
import shutil
import sys
import unicodedata
import urllib.request
from pathlib import Path

import yaml
from playwright.async_api import async_playwright

from .api import scrape_api
from .extract import popularity_signals, scrape_site
from .precos import best_price, detect_currency

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "data" / "products.json"
CAPT = ROOT / "capturas"
# nome de exibição para capturas manuais (o botão grava o domínio do site)
CAPTURE_NAMES = {"ggmax.com.br": "GGMAX", "blackwater.com.br": "Blackwater", "lupax.site": "Lupax", "pluffy.site": "Pluffy", "kliva.shop": "Kliva", "dfg.com.br": "DFG", "g2g.com": "G2G",
                 "prodseller.com": "Prodseller", "bunaistore.shop": "Bun AI Store", "sirmstore.site": "Sirm Store"}
TZ = dt.timezone(dt.timedelta(hours=-3))  # horário de Brasília


def now():
    return dt.datetime.now(TZ)


def log(msg):
    print(msg, flush=True)


def compile_rules(rules):
    cats = [(r["name"], re.compile(r["match"], re.I)) for r in rules.get("categories", [])]
    groups = [(r["name"], re.compile(r["match"], re.I)) for r in rules.get("groups", [])]
    excl = [re.compile(x, re.I) for x in rules.get("exclude", [])]
    return cats, groups, excl


FILLER = re.compile(
    r"\b(entrega|automatica|imediata|rapida|garantia|total|completa|brindes?|bonus|suporte|"
    r"exclusiv[oa]|privad[oa]|individual|compartilhad[oa]|tela|perfil|no seu e ?mail|na sua conta|"
    r"seu proprio e ?mail|sua propria conta|original|oficial|melhor preco( do mercado| da plataforma)?|"
    r"promocao|promo|estamos on|on|novo|nova|atualizad[oa]|com|de|do|da|e|o|a|para|por|via|\+|"
    r"subscription|account|private|shared|global|key|plan|the|and|with|monthly|lifetime)\b")
DUR_RX = [
    (re.compile(r"(\d+)\s*(dias?|d|days?)\b"), 1),
    (re.compile(r"(\d+)\s*(mes|meses|months?)\b"), 30),
    (re.compile(r"(\d+)\s*(anos?|years?)\b"), 360),  # 1 ano = 12 meses
]
DUR_WORDS = [("vitalicio", "vitalício"), ("lifetime", "vitalício"), ("anual", 360), ("yearly", 360), ("annual", 360),
             ("semestral", 180), ("trimestral", 90), ("mensal", 30), ("monthly", 30)]


def plain(text):
    t = unicodedata.normalize("NFKD", text.lower())
    t = "".join(c for c in t if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9+ ]+", " ", t)


def duration(name):
    """Duração do plano em dias. Com várias ("12 Meses | Garantia 30 dias"), vale a maior."""
    t = plain(name)
    t = re.sub(r"garantia\s+(de\s+)?\d+\s*\w+", " ", t)   # garantia não é duração do plano
    found = [int(m.group(1)) * mult for rx, mult in DUR_RX for m in rx.finditer(t)]
    found += [int(m.group(1)) * 30 for m in re.finditer(r"\b(\d{1,2})\s*m\b", t) if 0 < int(m.group(1)) <= 36]
    if found:
        return max(found)
    for word, val in DUR_WORDS:
        if word in t:
            return val
    return None


def duration_label(d):
    if d is None:
        return ""
    if isinstance(d, str):
        return d
    if d % 360 == 0:
        n = d // 360
        return f"{n} ano" + ("s" if n > 1 else "")
    if d % 30 == 0:
        n = d // 30
        return f"{n} " + ("meses" if n > 1 else "mês")
    return f"{d} dias"


def auto_key(name):
    t = plain(name)
    for rx, _ in DUR_RX:
        t = rx.sub(" ", t)
    t = FILLER.sub(" ", t)
    return re.sub(r"\s+", " ", t).strip()


def popularity(raw):
    """Estimativa: vendas e avaliações do anúncio pesam mais; destaque no site e
    contador do vendedor ajudam; aparecer cedo na página também conta um pouco."""
    score = raw.get("sold", 0) * 3 + raw.get("reviews", 0) * 2 + raw.get("seller_count", 0) * 0.2
    score += 150 * len(raw.get("highlights") or [])
    score += max(0, 60 - (raw.get("position") or 0) * 0.1)
    return round(score, 1)


# Tipo do produto dentro de um grupo, para não comparar "Claude" (assinatura) com
# "Claude - pack de 50.000 prompts" ou "API Claude créditos". Vazio = assinatura/conta.
KINDS = [
    ("conteúdo", re.compile(r"prompts?|\bpacks?\b|curso|e-?books?|m[eé]todo|mentoria|\bguia\b|aulas?\b|templates?", re.I)),
    ("engajamento", re.compile(r"curtidas|likes|views|visualiza|seguidores|inscritos|coment[aá]rios", re.I)),
    ("créditos/API", re.compile(r"\bapi\b|cr[eé]ditos?|credits?|tokens?|\bcdk\b|recarga|\bkeys? de api", re.I)),
    ("ferramenta", re.compile(r"script|\bbots?\b|extens[aã]o|plugin|automa[cç]", re.I)),
]


def product_kind(name):
    return next((k for k, rx in KINDS if rx.search(name or "")), "")


QTY_RE = re.compile(r"(?:\b|x)(\d{1,4})\s*(?:x\b|c[oó]digos?\b|contas\b|keys\b|chaves\b|unidades\b|cdks?\b|licen[cç]as\b)", re.I)


def quantity(name):
    """Quantidade vendida no anúncio ("200 códigos", "10x contas", "50 contas"). 1 se não disser."""
    m = QTY_RE.search(name or "")
    n = int(m.group(1)) if m else 1
    return n if 1 < n <= 5000 else 1


def normalize(raw, site, stamp, cats, groups):
    hay = f"{raw['name']} {raw.get('site_category', '')}"
    category = next((n for n, rx in cats if rx.search(hay)), "Outros")
    group = next((n for n, rx in groups if rx.search(raw["name"])), "")
    dur = duration(raw["name"])
    dlabel = duration_label(dur)
    if group:
        kind, qty = product_kind(raw["name"]), quantity(raw["name"])
        match_key = "|".join(x for x in (group, str(dur) if dur is not None else "", kind, f"x{qty}" if qty > 1 else "") if x)
        match_label = group + (f" · {kind}" if kind else "") + (f" · {qty} unidades" if qty > 1 else "") + (f" ({dlabel})" if dlabel else "")
    else:
        match_key = auto_key(raw["name"]) + (f"|{dur}" if dur is not None else "")
        match_label = raw["name"]
    return {
        "id": hashlib.sha1((raw["link"] + "|" + raw["name"]).encode()).hexdigest()[:12],
        "name": raw["name"],
        "category": category,
        "site_category": (raw.get("site_category") or "").strip()[:80],
        "group": group,
        "match_key": match_key,
        "match_label": match_label,
        "duration": dlabel,
        "price": round(raw["price"], 2) if raw.get("price") else None,
        "list_price": round(raw["list_price"], 2) if raw.get("list_price") else None,
        "popularity": popularity(raw),
        "currency": raw.get("currency", "BRL"),
        "price_original": raw.get("price_original"),
        "highlights": raw.get("highlights") or [],
        "link": raw["link"],
        "image": raw.get("image") or "",
        "site": site["name"],
        "seen_at": stamp,
    }


_RATES = {}


def brl_rate(currency, settings):
    """Cotação para converter em reais (AwesomeAPI, grátis); se falhar, usa a do sites.yaml."""
    if currency in _RATES:
        return _RATES[currency]
    rate = None
    try:
        url = f"https://economia.awesomeapi.com.br/json/last/{currency}-BRL"
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=15) as r:
            rate = float(json.loads(r.read())[f"{currency}BRL"]["bid"])
    except Exception as e:
        log(f"  ! cotação {currency} indisponível ({e}); usando a do sites.yaml")
    rate = rate or float(settings.get("fallback_rates", {}).get(currency, 5.5))
    _RATES[currency] = rate
    log(f"  cotação {currency}→BRL: {rate:.4f}")
    return rate


def to_brl(raw, site, settings):
    cur = site.get("currency", "BRL")
    if cur == "BRL":
        return raw
    rate = brl_rate(cur, settings)
    for r in raw:
        r["currency"] = cur
        r["price_original"] = r.get("price")
        for k in ("price", "list_price"):
            if r.get(k):
                r[k] = r[k] * rate
    return raw


def collect_downloads():
    """Move capturas manuais da pasta Downloads para comparador/capturas."""
    CAPT.mkdir(exist_ok=True)
    for d in {Path.home() / "Downloads", Path.home() / "downloads"}:
        if d.is_dir():
            for f in d.glob("captura_*.json"):
                try:
                    shutil.move(str(f), CAPT / f.name)
                    log(f"  captura importada: {f.name}")
                except OSError:
                    pass


def load_captures(stamp_now, cats, groups, max_age_days, settings=None):
    """Junta as capturas manuais: vale a mais recente de cada página; antigas demais saem."""
    collect_downloads()
    latest = {}
    for f in sorted(CAPT.glob("captura_*.json")):
        try:
            cap = json.loads(f.read_text(encoding="utf-8"))
            when = dt.datetime.fromisoformat(cap["captured_at"].replace("Z", "+00:00"))
        except Exception as e:
            log(f"  ! captura ignorada {f.name}: {e}")
            continue
        cap["site"] = CAPTURE_NAMES.get(cap["site"].lower().removeprefix("www."), cap["site"])
        key = (cap["site"], cap["page_url"])
        if key not in latest or when > latest[key][0]:
            latest[key] = (when, cap)
    products, meta = [], {}
    for (site, _), (when, cap) in latest.items():
        if (stamp_now - when).total_seconds() > max_age_days * 86400:
            continue
        seen = when.astimezone(TZ).isoformat(timespec="seconds")
        for it in cap["items"]:
            it.update(popularity_signals(it.get("text", "")))
            cur = cap.get("currency") or detect_currency(it.get("text", ""))
            # relê o preço do texto do card com as regras atuais (corrige capturas antigas,
            # ex.: "R$ 20,00 ou em até 3x de R$ 7,42" que tinha virado 7,42)
            p0, lp0 = best_price(it.get("text", ""), cur)
            if p0:
                it["price"], it["list_price"] = p0, lp0
            if cur != "BRL":
                to_brl([it], {"currency": cur}, settings or {})
            p = normalize(it, {"name": site}, seen, cats, groups)
            p["manual"] = True
            products.append(p)
        m = meta.setdefault(site, {"name": site, "url": cap["page_url"], "status": "manual", "count": 0, "last_ok": seen})
        m["last_ok"] = max(m["last_ok"], seen)
    for p in products:
        meta[p["site"]]["count"] += 1
    return products, list(meta.values())


def merge_site_meta(site_meta, manual_meta):
    """Junta o status da coleta automática com o das capturas manuais, sem repetir o site.
    Se a coleta automática falhou mas há captura, o site aparece como "manual"."""
    out = list(site_meta)
    by_name = {m["name"]: i for i, m in enumerate(out)}
    for m in manual_meta:
        i = by_name.get(m["name"])
        if i is None:
            out.append(m)
        elif out[i].get("status") != "ok":
            m = dict(m, auto_error=out[i].get("error", ""))
            out[i] = m
        else:
            out[i] = dict(out[i], manual_last=m["last_ok"])
    return out


async def run(only=None):
    sites_cfg = yaml.safe_load((ROOT / "config" / "sites.yaml").read_text(encoding="utf-8"))
    rules = yaml.safe_load((ROOT / "config" / "rules.yaml").read_text(encoding="utf-8"))
    settings = sites_cfg.get("settings", {})
    cats, groups, excl = compile_rules(rules)

    previous = {}
    if OUT.exists():
        prev = json.loads(OUT.read_text(encoding="utf-8"))
        for s in prev.get("sites", []):
            previous[s["name"]] = {"meta": s, "items": [p for p in prev["products"] if p["site"] == s["name"]]}

    stamp = now().isoformat(timespec="seconds")
    all_products, site_meta = [], []

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        for site in sites_cfg["sites"]:
            if not site.get("enabled", True):
                continue  # site desativado sai do índice
            if only and site["name"] != only:
                if site["name"] in previous:  # mantém dados de sites não rodados agora
                    all_products += previous[site["name"]]["items"]
                    site_meta.append(previous[site["name"]]["meta"])
                continue
            log(f"→ {site['name']}")
            try:
                if site.get("type") == "api":
                    raw = scrape_api(site, log)
                else:
                    raw = await scrape_site(browser, site, settings, log)
                if not raw:
                    raise RuntimeError("nenhum produto encontrado — confira product_link_regex com o discover")
                raw = to_brl(raw, site, settings)
                items = [normalize(r, site, stamp, cats, groups) for r in raw]
                kept = [p for p in items if not any(rx.search(f"{p['name']} {p['site_category']}") for rx in excl)]
                all_products += kept
                site_meta.append({"name": site["name"], "url": site["start_urls"][0], "status": "ok",
                                  "count": len(kept), "excluded": len(items) - len(kept), "last_ok": stamp})
                log(f"  ✓ {len(kept)} produtos ({len(items) - len(kept)} excluídos pelo filtro)")
            except Exception as e:
                log(f"  ✗ {site['name']} falhou: {e}")
                prev = previous.get(site["name"])
                meta = {"name": site["name"], "url": site["start_urls"][0], "status": "erro",
                        "error": str(e)[:200], "count": 0, "last_ok": None}
                if prev and prev["meta"].get("last_ok"):
                    age = now() - dt.datetime.fromisoformat(prev["meta"]["last_ok"])
                    if age.total_seconds() < settings.get("stale_after_hours", 6) * 3600:
                        all_products += prev["items"]
                        meta.update(status="desatualizado", count=len(prev["items"]), last_ok=prev["meta"]["last_ok"])
                site_meta.append(meta)
        await browser.close()

    manual, manual_meta = load_captures(now(), cats, groups, settings.get("manual_max_age_days", 7), settings)
    if manual:
        log(f"→ Capturas manuais: {len(manual)} anúncios de {len(manual_meta)} site(s)")
        all_products += manual
        site_meta = merge_site_meta(site_meta, manual_meta)

    # sem duplicados (link + nome: lojas sem página por produto usam o mesmo link)
    uniq = {p["link"] + "|" + p["name"]: p for p in all_products}
    for s in site_meta:  # contagem final, depois de juntar coleta automática e capturas
        s["count"] = sum(1 for p in uniq.values() if p["site"] == s["name"])
    data = {"generated_at": stamp, "sites": site_meta, "products": sorted(uniq.values(), key=lambda p: (p["category"], p["name"].lower()))}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    log(f"Pronto: {len(uniq)} produtos em {OUT.relative_to(ROOT)}")
    return data


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", help="rodar só um site (nome do sites.yaml)")
    args = ap.parse_args()
    asyncio.run(run(args.only))

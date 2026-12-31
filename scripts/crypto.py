"""SentiX Crypto: bias per sesi untuk BTC dan ETH + peringkat volume per sektor.

Dijalankan GitHub Actions (lihat .github/workflows/crypto.yml).
Menulis crypto/data/latest.json dan crypto/data/history.csv. Tidak menyentuh data XAUUSD.
Fungsi umum (indikator, level, FinBERT) dipakai ulang dari update.py.

Tambah koin: isi COINS. Ubah bobot: WEIGHTS. Ubah sektor: crypto_sectors.py.
"""
from __future__ import annotations

import csv
import io
import json
import math
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from xml.etree import ElementTree as ET

import pandas as pd
import requests

import crypto_calendar
import crypto_sectors
import update as xau  # indikator & level yang sama dengan versi emas
from update import _get, _h, _id, clip, current_session, safe, strength_label

DATA = os.path.join(xau.ROOT, "crypto", "data")
SIDEWAYS_BAND = xau.SIDEWAYS_BAND
MANUAL = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"  # uji: tidak masuk statistik

COINS = {
    "BTC": {"name": "Bitcoin", "pair": "BTCUSDT", "okx": "BTC-USDT-SWAP", "etf": "https://farside.co.uk/btc/",
            "etf_full": 1000, "news": r"\b(bitcoin|btc)\b"},
    "ETH": {"name": "Ethereum", "pair": "ETHUSDT", "okx": "ETH-USDT-SWAP", "etf": "https://farside.co.uk/eth/",
            "etf_full": 300, "news": r"\b(ethereum|ether|eth)\b"},
}  # etf_full = arus 5 hari (juta $) yang dianggap skor penuh

WEIGHTS = {"technical": 30, "etf": 20, "nasdaq": 15, "news": 15, "funding": 10, "usd": 10}
FNAME = {"technical": "Teknikal", "etf": "Arus ETF", "nasdaq": "Nasdaq", "news": "Berita", "funding": "Funding", "usd": "Dolar (DXY)"}
TRADFI = ("etf", "nasdaq", "usd")  # pasar ini tutup akhir pekan, jadi bobotnya dipangkas separuh
RANGE_K = 0.80  # pengali kisaran 24 jam, dikalibrasi agar memuat ~80% (scripts/crypto_backtest.py)
# Perkiraan jarak high-low 24 jam ke depan: regresi log dari data BTC+ETH Agu 2020 - Des 2024.
MOVE = {"c": 0.263, 24: 0.256, 168: 0.427, 720: 0.259, "weekend_next": -0.470, "weekend_past": 0.206}


# ---------------------------------------------------------------- data
def klines(pair: str, interval: str, limit: int) -> pd.DataFrame:
    j = _get(f"https://data-api.binance.vision/api/v3/klines?symbol={pair}&interval={interval}&limit={limit}").json()
    return pd.DataFrame([[float(x) for x in r[1:5]] for r in j], columns=["open", "high", "low", "close"],
                        index=pd.to_datetime([r[0] for r in j], unit="ms", utc=True))


def funding_rates(inst: str) -> list[float]:
    """9 funding rate terakhir (±3 hari), per interval, terbaru dulu."""
    j = _get(f"https://www.okx.com/api/v5/public/funding-rate-history?instId={inst}&limit=9").json()
    v = [float(x["realizedRate"]) for x in j["data"]]
    if len(v) < 6:
        raise ValueError("funding terlalu sedikit")
    return v


def parse_flow(x) -> float | None:
    """'(36.4)' -> -36.4; '-' atau kosong -> None (belum dilaporkan)."""
    s = str(x).strip().replace(",", "")
    m = re.fullmatch(r"\(([\d.]+)\)", s)
    try:
        v = -float(m.group(1)) if m else float(s)
    except ValueError:
        return None
    return None if math.isnan(v) else v


def etf_flows(url: str) -> list[tuple[str, float]]:
    """Total arus bersih harian semua ETF spot AS (juta $), dari Farside Investors."""
    df = max(pd.read_html(io.StringIO(_get(url).text)), key=lambda t: t.shape[0])
    total = next(i for i, c in enumerate(df.columns) if any("total" == str(p).strip().lower() for p in (c if isinstance(c, tuple) else (c,))))
    out = []
    for row in df.itertuples(index=False):
        d = pd.to_datetime(str(row[0]), format="%d %b %Y", errors="coerce")
        v = parse_flow(row[total])
        # hari berjalan / libur: semua kolom dana masih "-", totalnya bisa tampil 0.0
        if pd.isna(d) or v is None or all(parse_flow(x) is None for x in row[1:total]):
            continue
        out.append((d.date().isoformat(), v))
    if len(out) < 5:
        raise ValueError("tabel ETF terlalu pendek")
    return sorted(out)


def fear_greed() -> dict:
    d = _get("https://api.alternative.me/fng/?limit=8").json()["data"]
    return {"value": int(d[0]["value"]), "label": d[0]["value_classification"], "week_ago": int(d[-1]["value"])}


# ---------------------------------------------------------------- berita
GN = xau.GN
FEEDS = [
    (GN + "bitcoin+OR+btc+when:7d", "crypto", None),
    (GN + "ethereum+OR+ether+when:7d", "crypto", None),
    (GN + "site:bloomberg.com+(bitcoin+OR+crypto+OR+Fed+OR+inflation)+when:7d", "macro", "Bloomberg"),
    (GN + "site:reuters.com+(bitcoin+OR+crypto+OR+Fed+OR+inflation)+when:7d", "macro", "Reuters"),
    ("https://www.coindesk.com/arc/outboundfeeds/rss/", "crypto", "CoinDesk"),
]
# Rilis resmi langsung dari sumbernya: hanya bacaan, tidak masuk skor (pengaruhnya ke arah belum diuji).
OFFICIAL = [
    ("https://www.federalreserve.gov/feeds/press_monetary.xml", "The Fed", None),
    ("https://www.sec.gov/news/pressreleases.rss", "SEC", re.compile(r"crypto|bitcoin|ether|digital asset|token|blockchain|stablecoin", re.I)),
]
OFFICIAL_DAYS = 30  # rilis resmi jarang, jadi jendelanya lebih panjang dari berita
CRYPTO_RX = re.compile(r"\b(crypto\w*|bitcoin|btc|ethereum|ether|eth|stablecoins?|altcoins?|blockchain|defi)\b", re.I)
MACRO_RX = re.compile(r"\b(fed|powell|fomc|inflation|cpi|pce|payrolls?|jobs|treasur\w+|yields?|dollar|rate (cut|hike)s?|recession|tariffs?|nasdaq)\b", re.I)
JUNK_RX = re.compile(r"price prediction|how to buy|best crypto|top \d+|presale|casino|promo|giveaway", re.I)
BULL = ["inflow", "record high", "all-time high", "rall", "surge", "soar", "jump", "climb", "gain", "rebound", "recover", "approv",
        "adopt", "buys", "accumulat", "bullish", "rate cut", "breakout", "rises", "tops", "reclaims"]
BEAR = ["outflow", "hack", "exploit", "stolen", "sell-off", "selloff", "plunge", "tumble", "slump", "slide", "drop", "fall", "sinks",
        "crash", "liquidat", "lawsuit", "sues", "charges", "ban", "bearish", "rate hike", "dump", "fear", "loses", "decline", "delay"]
# sudut pandang aset berisiko: dovish/risk-on = bullish crypto (perang & tarif = bearish, kebalikan emas)
MACRO_BULL = ["dovish", "rate cut", "cut rates", "cuts rates", "easing", "cooling inflation", "inflation eases", "inflation cools",
              "inflation slows", "yields fall", "yields drop", "yields slide", "dollar falls", "dollar weakens", "dollar slips",
              "risk-on", "stocks rally", "ceasefire", "record high"]
MACRO_BEAR = ["hawkish", "rate hike", "raises rates", "higher for longer", "hot inflation", "inflation accelerates", "inflation rises",
              "sticky inflation", "yields rise", "yields climb", "yields jump", "yields surge", "dollar rises", "dollar gains",
              "dollar strengthens", "stronger dollar", "risk-off", "stocks fall", "stocks slide", "tariff", "war", "recession", "tightening"]


def lexicon(title: str, cat: str) -> int:
    low = title.lower()
    b, s = (BULL, BEAR) if cat == "crypto" else (MACRO_BULL, MACRO_BEAR)
    hit = lambda ws: sum(bool(re.search(r"\b" + re.escape(w), low)) for w in ws)
    p, n = hit(b), hit(s)
    return (p > n) - (n > p)


def fetch_news(now: datetime) -> list[dict]:
    items, seen = [], set()
    for url, mode, src0 in FEEDS:
        host = src0 or url.split("/")[2]
        try:
            root = ET.fromstring(_get(url).content)
        except Exception as e:  # noqa: BLE001
            print("news feed gagal:", host, type(e).__name__, str(e)[:80], file=sys.stderr)
            continue
        n0 = len(items)
        for it in root.iter("item"):
            try:
                ts = parsedate_to_datetime(it.findtext("pubDate")).astimezone(timezone.utc)
            except Exception:  # noqa: BLE001
                continue
            raw = (it.findtext("title") or "").strip()
            m = re.search(r"\s+-\s+([^-]{2,40})$", raw) if "news.google.com" in url else None
            title = raw[: m.start()] if m else raw
            src = src0 or (it.findtext("source") or (m.group(1) if m else "")).strip()
            key = re.sub(r"\W+", " ", title.lower()).strip()[:80]
            cat = "crypto" if CRYPTO_RX.search(title) else "makro" if mode == "macro" and MACRO_RX.search(title) else None
            link = it.findtext("link") or ""
            if (not cat or not key or key in seen or JUNK_RX.search(title) or not link.startswith("https://")
                    or not timedelta(0) <= now - ts <= timedelta(days=7)):
                continue
            seen.add(key)
            items.append({"title": title, "link": link, "ts": ts, "src": src, "cat": cat})
        print("news feed ok:", host, len(items) - n0, file=sys.stderr)
    cr = [i for i in items if i["cat"] == "crypto"]
    fb = xau.finbert_scores([i["title"] for i in cr])
    for i, v in zip(cr, fb or []):
        i["fb"] = round(v, 2)
    for i in items:
        kw = lexicon(i["title"], i["cat"])
        i["sent"] = (1 if i["fb"] > 0.3 else -1 if i["fb"] < -0.3 else kw) if "fb" in i else kw
    return items


def fetch_official(now: datetime) -> list[dict]:
    out = []
    for url, src, rx in OFFICIAL:
        try:
            res = requests.get(url, headers={"User-Agent": "SentiX/1.0 (RSS reader)"}, timeout=30)
            res.raise_for_status()
            root = ET.fromstring(res.content)
        except Exception as e:  # noqa: BLE001
            print("rilis resmi gagal:", src, type(e).__name__, str(e)[:80], file=sys.stderr)
            continue
        n0 = len(out)
        for it in root.iter("item"):
            try:
                ts = parsedate_to_datetime((it.findtext("pubDate") or "").strip()).astimezone(timezone.utc)
            except Exception:  # noqa: BLE001
                continue
            title, link = (it.findtext("title") or "").strip(), (it.findtext("link") or "").strip()
            if (title and link.startswith("https://") and timedelta(0) <= now - ts <= timedelta(days=OFFICIAL_DAYS)
                    and (rx is None or rx.search(title + " " + (it.findtext("description") or "")))):
                out.append({"title": title, "link": link, "ts": ts.isoformat(), "src": src, "cat": "resmi"})
        print("rilis resmi ok:", src, len(out) - n0, file=sys.stderr)
    return sorted(out, key=lambda x: x["ts"], reverse=True)[:15]


def with_moves(items: list[dict], candles: pd.DataFrame) -> list[dict]:
    """Tambah `move`: % gerak harga dari awal candle saat berita terbit sampai update ini. None kalau di luar data."""
    last, out = float(candles["close"].iloc[-1]), []
    for i in items:
        n = int(candles.index.searchsorted(pd.Timestamp(i["ts"]), side="right")) - 1
        out.append({**i, "move": round((last / float(candles["open"].iloc[n]) - 1) * 100, 2) if n >= 0 else None})
    return out


def f_news(items: list[dict], coin: str, now: datetime) -> dict:
    """Berita koin ini bobot penuh; berita crypto umum & makro setengah; berita khusus koin lain dibuang."""
    if not items:
        raise ValueError("tidak ada headline")
    others = [c["news"] for k, c in COINS.items() if k != coin]
    buckets = {"hari_ini": [], "kemarin": [], "minggu_ini": []}
    for i in items:
        own = bool(re.search(COINS[coin]["news"], i["title"], re.I))
        if not own and any(re.search(o, i["title"], re.I) for o in others):
            continue
        age = (now.date() - i["ts"].date()).days
        buckets["hari_ini" if age <= 0 else "kemarin" if age == 1 else "minggu_ini"].append({**i, "w": 1.0 if own else 0.5, "own": own})
    score = used = 0.0
    avg = {}
    for k, w in (("hari_ini", 0.5), ("kemarin", 0.3), ("minggu_ini", 0.2)):
        if buckets[k]:
            avg[k] = sum(i["sent"] * i["w"] for i in buckets[k]) / sum(i["w"] for i in buckets[k])
            score += avg[k] * w
            used += w
    if not used:
        raise ValueError("tidak ada headline")
    n = sum(map(len, buckets.values()))
    show = lambda v: [{"title": i["title"], "link": i["link"], "sent": i["sent"], "ts": i["ts"].isoformat(), "src": i["src"], "cat": i["cat"]}
                      for i in sorted(v, key=lambda x: (x["own"], x["ts"]), reverse=True)[:15]]
    a = lambda k: f"{avg[k]:+.2f}" if k in avg else "–"
    return {"score": clip(score / used * 2),
            "reason": f"{n} headline. Sentimen hari ini {a('hari_ini')}, kemarin {a('kemarin')}, minggu ini {a('minggu_ini')}",
            "headlines": {k: show(v) for k, v in buckets.items()}}


# ---------------------------------------------------------------- faktor
def usd(v: float) -> str:
    return f"{'-' if v < 0 else '+'}${abs(v):,.0f} juta"


def f_etf(flows: list[tuple[str, float]], full: float) -> dict:
    last5 = flows[-5:]
    s = sum(v for _, v in last5)
    return {"score": clip(s / full), "value": round(s, 1), "flows": flows[-10:],
            "reason": f"Arus bersih 5 hari bursa {usd(s)}, terakhir ({last5[-1][0]}) {usd(last5[-1][1])}"}


def f_funding(rates: list[float]) -> dict:
    """Kontrarian: funding tinggi = posisi long terlalu ramai (rawan turun), negatif = short ramai."""
    r = sum(rates) / len(rates) * 100
    word = "long terlalu ramai" if r > 0.02 else "short lebih ramai" if r < 0 else "normal"
    return {"score": clip(-(r - 0.01) / 0.03), "value": round(r, 4), "reason": f"Rata-rata 3 hari {r:+.4f}% per 8 jam ({word})"}


def f_change(df: pd.DataFrame, name: str, full: float, sign: int) -> dict:
    c = df["close"]
    chg = (float(c.iloc[-1]) / float(c.iloc[-6]) - 1) * 100
    return {"score": clip(sign * chg / full), "value": round(float(c.iloc[-1]), 2), "reason": f"{name} {c.iloc[-1]:,.2f} ({chg:+.2f}% / 5 hari)"}


def expected_move(h1: pd.DataFrame, now: datetime) -> float:
    """Perkiraan jarak high-low 24 jam ke depan (fraksi harga) dari volatilitas 1, 7, 30 hari dan porsi akhir pekan."""
    r2 = h1["close"][h1.index <= pd.Timestamp(now) - pd.Timedelta("1h")].pct_change().dropna() ** 2  # hanya candle tutup
    if len(r2) < 720:
        raise ValueError("candle 1 jam kurang dari 30 hari")
    x = MOVE["c"] + sum(MOVE[n] * math.log(max(math.sqrt(r2.tail(n).mean() * 24), 1e-5)) for n in (24, 168, 720))
    wk = lambda hours: sum((now + timedelta(hours=i)).weekday() >= 5 for i in hours) / 24
    return math.exp(x + MOVE["weekend_next"] * wk(range(24)) + MOVE["weekend_past"] * wk(range(-24, 0)))


def expected_range(price: float, move: float, k: float = RANGE_K) -> dict:
    """Kisaran wajar harga 24 jam lagi."""
    return {"low": round(price * (1 - k * move), 2), "high": round(price * (1 + k * move), 2), "pct": round(k * move * 100, 2)}


def activity(d1: pd.DataFrame, move: float, now: datetime) -> dict:
    """Perkiraan gerak dibanding jarak high-low 90 hari terakhir. Hanya soal besar gerak, bukan arah."""
    d = d1[d1.index < pd.Timestamp(now).normalize()].tail(90)
    pctl = float(((d["high"] - d["low"]) / d["open"] < move).mean() * 100)
    return {"pct": round(move * 100, 2), "percentile": round(pctl), "label": "Tenang" if pctl < 33 else "Ramai" if pctl > 67 else "Normal"}


def weights_for(now: datetime) -> dict:
    return {k: w / 2 if now.weekday() >= 5 and k in TRADFI else w for k, w in WEIGHTS.items()}


def combine(factors: dict, weights: dict) -> dict:
    av = {k: f for k, f in factors.items() if f.get("score") is not None}
    ws = sum(weights[k] for k in av)
    total = sum(f["score"] * weights[k] for k, f in av.items()) / ws * 100 if ws else 0.0
    bias = "BULLISH" if total >= SIDEWAYS_BAND else "BEARISH" if total <= -SIDEWAYS_BAND else "SIDEWAYS"
    signs = [math.copysign(1, f["score"]) for f in av.values() if abs(f["score"]) > 0.1]
    agree = abs(sum(signs)) / len(signs) if signs else 0
    return {"score": round(total, 1), "bias": bias, "coverage": f"{len(av)}/{len(factors)} faktor",
            "agreement": "Searah" if agree >= 0.7 else "Campur" if agree >= 0.3 else "Bertabrakan"}


def summary(name: str, bias: str, factors: dict, weights: dict) -> str:
    pts = {FNAME[k]: f["score"] * weights[k] for k, f in factors.items() if f.get("score") is not None}
    pos = [k for k, v in sorted(pts.items(), key=lambda x: -x[1]) if v >= 3]
    neg = [k for k, v in sorted(pts.items(), key=lambda x: x[1]) if v <= -3]
    j = lambda xs: ", ".join(xs[:-1]) + " dan " + xs[-1] if len(xs) > 1 else xs[0]
    if bias == "SIDEWAYS":
        return "Belum ada arah dominan." + (f" {j(pos)} mendorong naik." if pos else "") + (f" {j(neg)} menekan turun." if neg else "")
    main, other, verb = (pos, neg, "naik") if bias == "BULLISH" else (neg, pos, "turun")
    return f"{name} didorong {verb} oleh {j(main)}." + (f" Yang menahan: {j(other)}." if other else "")


# ---------------------------------------------------------------- riwayat
HIST_COLS = ["ts", "session", "coin", "price", "score", "bias", "atr_d1", "range_low", "range_high", "next_price", "realized", "hit",
             "price_24h", "in_range"] + [f"f_{k}" for k in WEIGHTS]
HIST = os.path.join(DATA, "history.csv")


def next_session_start(ts: datetime) -> datetime:
    for add in (0, 1):
        for h in (0, 7, 13):
            t = (ts + timedelta(days=add)).replace(hour=h, minute=0, second=0, microsecond=0)
            if t > ts:
                return t
    raise AssertionError


def next_update(now: datetime) -> str:
    return (next_session_start(now) + timedelta(minutes=10)).isoformat(timespec="minutes")


def realized(entry: float, exit_: float, atr: float) -> str:
    band = 0.25 * atr
    return "BULLISH" if exit_ - entry > band else "BEARISH" if entry - exit_ > band else "SIDEWAYS"


def settle(rows: list[dict], coin: str, h1: pd.DataFrame, now: datetime) -> None:
    """Isi hasil baris lama dari candle, di jam yang pasti (tidak tergantung keterlambatan jadwal)."""
    def at(t):
        return float(h1.loc[t, "open"]) if t <= now and t in h1.index else None
    for r in rows:
        if r["coin"] != coin:
            continue
        ts, entry = datetime.fromisoformat(r["ts"]), float(r["price"])
        if not r.get("next_price") and (x := at(next_session_start(ts))) is not None:
            r["next_price"], r["realized"] = x, realized(entry, x, float(r["atr_d1"]))
            r["hit"] = int(r["realized"] == r["bias"])
        if not r.get("price_24h") and (x := at((ts + timedelta(hours=24)).replace(minute=0, second=0, microsecond=0))) is not None:
            r["price_24h"], r["in_range"] = x, int(float(r["range_low"]) <= x <= float(r["range_high"]))


def accuracy(rows: list[dict], coin: str) -> dict:
    mine = [r for r in rows if r["coin"] == coin]
    dirs = [r for r in mine if r.get("next_price") and r["bias"] != "SIDEWAYS"][-100:]
    right = sum((float(r["next_price"]) > float(r["price"])) == (r["bias"] == "BULLISH") for r in dirs)
    rng = [r for r in mine if r.get("in_range") not in ("", None)][-100:]
    pc = lambda a, b: round(a / b * 100, 1) if b else None
    keep = ("ts", "session", "price", "score", "bias", "next_price", "realized", "hit")
    return {"n": len(dirs), "hit_rate": pc(right, len(dirs)), "range_n": len(rng),
            "range_rate": pc(sum(int(r["in_range"]) for r in rng), len(rng)), "recent": [{k: r.get(k, "") for k in keep} for r in mine[-90:]]}


def load_rows() -> list[dict]:
    if not os.path.exists(HIST):
        return []
    with open(HIST) as f:
        return list(csv.DictReader(f))


# ---------------------------------------------------------------- per koin
def build_coin(coin: str, shared: dict, now: datetime, weights: dict) -> tuple[dict, pd.DataFrame]:
    c = COINS[coin]
    d1, h1, m30 = klines(c["pair"], "1d", 730), klines(c["pair"], "1h", 1000), klines(c["pair"], "30m", 480)
    price = float(h1["close"].iloc[-1])
    tech = xau.f_technical(d1, h1)
    atr = tech["levels"]["atr_d1"]
    move = expected_move(h1, now)
    news = safe("news", f_news, shared["news"], coin, now)
    factors = {
        "technical": tech,
        "etf": safe("etf", lambda: f_etf(etf_flows(c["etf"]), c["etf_full"])),
        "nasdaq": shared["nasdaq"], "news": news,
        "funding": safe("funding", lambda: f_funding(funding_rates(c["okx"]))),
        "usd": shared["usd"],
    }
    res = combine(factors, weights)
    ladder = xau.intraday_levels(price, h1, m30, now, atr)
    zones = {}
    for side, pick in (("support", [x for x in ladder if x["price"] < price][:1]), ("resistance", [x for x in ladder if x["price"] > price][-1:])):
        if pick:
            z = xau.zone_info(pick[0], price, h1, ladder, atr)
            z.pop("pips")
            z["dist_pct"] = round(max(0.0, (price - z["high"]) if side == "support" else (z["low"] - price)) / price * 100, 2)
            zones[side] = z
    h4 = h1.resample("4h", origin="epoch").agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
    strip = ("headlines", "levels", "range_compressed")
    return {
        "coin": coin, "name": c["name"], "price": round(price, 2), "change_24h": round((price / float(h1["close"].iloc[-25]) - 1) * 100, 2),
        **res, "strength": strength_label(res["score"]), "summary": summary(c["name"], res["bias"], factors, weights),
        "range_24h": expected_range(price, move), "activity": activity(d1, move, now), "zones": zones, "ladder": ladder, "levels": tech["levels"],
        "trends": xau.trend_matrix({"M30": m30, "H1": h1, "H4": h4, "D1": d1}),
        "factors": {k: {a: (round(b, 2) if a == "score" and b is not None else b) for a, b in f.items() if a not in strip} for k, f in factors.items()},
        "headlines": {**{k: with_moves(v, m30) for k, v in news.get("headlines", {}).items()}, "resmi": with_moves(shared["official"], m30)},
    }, h1


# ---------------------------------------------------------------- Telegram
def sector_lines(sectors: list[dict]) -> list[str]:
    """Sektor yang volumenya di atas biasanya (relatif ke pasar) dan yang berpeluang tetap ramai besok.

    Uji 2025-2026: sektor >= 1,5x masih ramai besok di ~8 dari 10 kasus (biasanya 3 dari 10). Sektor sepi yang
    akan mendadak ramai tidak bisa ditebak, dan ramai tidak berarti harganya naik, jadi keduanya tidak diklaim.
    """
    word = {"masuk": "uang masuk", "tinggal": "naik tapi tertinggal", "jual": "tekanan jual", "tahan": "turun tapi lebih tahan"}
    busy = sorted((s for s in sectors if s.get("state") in word and (s.get("rel_ratio") or 0) >= 1.1), key=lambda s: -s["rel_ratio"])
    if not busy:
        return ["", "📦 Belum ada sektor yang lebih ramai dari biasanya."]
    L = ["", "📦 <b>Sektor yang sedang ramai</b>"]
    L += [f"{_h(s['name'])}: volume {_id(s['rel_ratio'], 1)}x, {word[s['state']]} ({s['vs_btc']:+.1f}% vs BTC)"
          + (f", karena {_h(s['driver'])} saja" if s.get("driver") else "") for s in busy[:5]]
    stay = [_h(s["name"]) for s in busy if s["rel_ratio"] >= 1.5]
    if stay:
        L += [f"🔥 <b>Berpeluang tetap ramai besok:</b> {', '.join(stay)}"]
    return L + ["<i>Volume dibanding kebiasaannya dan kondisi pasar. Ramai belum tentu naik.</i>"]


def telegram_text(out: dict, prev: dict) -> str:
    """Urutannya sama dengan halaman web: potensi gerak, kisaran, lalu arah sebagai konteks."""
    head = {"Tenang": "cenderung tenang", "Normal": "bergerak normal", "Ramai": "berpotensi ramai"}
    word = {"BULLISH": "condong bullish", "BEARISH": "condong bearish", "SIDEWAYS": "belum ada arah"}
    L = [f"<b>CRYPTO · Sesi {_h(out['session'])}</b>"]
    for k, c in out["coins"].items():
        r, v, old = c["range_24h"], c["activity"], prev.get(k)
        flip = f" 🔄 berubah, tadinya {word[old]}" if old and old != c["bias"] else ""
        L += ["", f"<b>{k} {_id(c['price'], 0)}</b> ({c['change_24h']:+.1f}% 24 jam)",
              f"<b>{head[v['label']].capitalize()}</b> 24 jam ke depan, high-low sekitar {_id(v['pct'], 1)}%",
              f"<code>Kisaran wajar 24 jam lagi: {_id(r['low'], 0)} – {_id(r['high'], 0)}</code>",
              f"Konteks arah: {word[c['bias']]}, skor {c['score']:+.0f}.{flip}"]
    L += sector_lines((out.get("sectors") or {}).get("list", []))
    url = os.environ.get("SITE_URL")
    return "\n".join(L + [""] + ([f"🔗 <a href=\"{_h(url)}\">Lihat detail</a>"] if url else []) + ["<i>Skor arah belum terbukti akurat. Bukan saran keuangan.</i>"])


def main():
    now = datetime.now(timezone.utc)
    session = current_session(now)
    rows = load_rows()
    if not MANUAL and any(r["session"] == session and r["ts"][:10] == now.date().isoformat() for r in rows):
        print(f"Sesi {session} hari ini sudah diproses, lewati.", file=sys.stderr)
        return
    weights = weights_for(now)
    news = safe("news", fetch_news, now)
    shared = {
        "news": news if isinstance(news, list) else [],
        "official": fetch_official(now),
        "nasdaq": safe("nasdaq", lambda: f_change(xau.yahoo("NQ=F", "1d", "1mo"), "Nasdaq futures", 4, 1)),
        "usd": safe("usd", lambda: f_change(xau.yahoo("DX-Y.NYB", "1d", "1mo"), "DXY", 1, -1)),
    }
    prev = {r["coin"]: r["bias"] for r in rows}
    ts = now.isoformat(timespec="minutes")
    coins, failed = {}, []
    for coin in COINS:
        try:
            c, h1 = build_coin(coin, shared, now, weights)
        except Exception as e:  # noqa: BLE001
            print(f"[{coin}] gagal: {type(e).__name__}: {e}", file=sys.stderr)
            failed.append(coin)
            continue
        settle(rows, coin, h1, now)
        since = ts
        for r in reversed([r for r in rows if r["coin"] == coin]):
            if r["bias"] != c["bias"]:
                break
            since = r["ts"]
        c["bias_since"] = since
        if not MANUAL:
            rows.append({"ts": ts, "session": session, "coin": coin, "price": c["price"], "score": c["score"], "bias": c["bias"],
                         "atr_d1": c["levels"]["atr_d1"], "range_low": c["range_24h"]["low"], "range_high": c["range_24h"]["high"],
                         **{f"f_{k}": "" if f["score"] is None else f["score"] for k, f in c["factors"].items()}})
        c["accuracy"] = accuracy(rows, coin)
        coins[coin] = c
        failed += [f"{FNAME[k]} {coin}" for k, f in c["factors"].items() if f["score"] is None]
    if not coins:
        print("Data harga gagal, batal update.", file=sys.stderr)
        sys.exit(1)

    os.makedirs(DATA, exist_ok=True)
    latest = os.path.join(DATA, "latest.json")
    old = {}
    if os.path.exists(latest):
        with open(latest) as f:
            old = json.load(f)
    try:
        sectors = crypto_sectors.build(os.path.join(DATA, "sector_map.json"), now)
    except Exception as e:  # noqa: BLE001
        print("[sektor] gagal:", type(e).__name__, str(e)[:200], file=sys.stderr)
        sectors = old.get("sectors")  # tampilkan data terakhir, lengkap dengan jamnya
        failed.append("Sektor")
    events = crypto_calendar.upcoming(now)
    if len(events) < 3:
        failed.append("Kalender (isi jadwal tahun baru)")
    bt = os.path.join(DATA, "backtest.json")
    fng = safe("fng", fear_greed)
    out = {"generated_at": ts, "session": session, "weights": weights, "weekend": now.weekday() >= 5, "coins": coins,
           "sectors": sectors, "events": events, "fear_greed": fng if "value" in fng else None,
           "status": {"next_update": next_update(now), "failed": failed}}
    if os.path.exists(bt):
        with open(bt) as f:
            out["backtest"] = json.load(f)
    with open(latest, "w") as f:
        json.dump(out, f, indent=1, default=str)
    if not MANUAL:
        with open(HIST, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=HIST_COLS, restval="")
            w.writeheader()
            w.writerows(rows)
    print(json.dumps({k: [c["price"], c["score"], c["bias"], c["coverage"]] for k, c in coins.items()}), "gagal:", failed)

    # Telegram: tiap sesi (3x sehari, 7 hari). Urutannya sama dengan web; perubahan arah ditandai di baris konteks.
    text = telegram_text(out, prev)
    if MANUAL:
        print("Run uji, Telegram tidak dikirim. Isi pesan:\n" + text, file=sys.stderr)
    else:
        xau.send_telegram(text)


if __name__ == "__main__":
    main()

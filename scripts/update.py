"""SentiX: hitung bias XAUUSD per sesi (Asia / London / New York).

Jalan via GitHub Actions di awal tiap sesi. Menulis data/latest.json
dan menambah baris ke data/history.csv (untuk cek akurasi bias).

Semua faktor transparan: tiap faktor punya skor -1..+1, bobot, dan alasan.
Kalau satu sumber data gagal, faktor itu ditandai "n/a" dan bobotnya
dibagi ulang ke faktor lain (bukan diam-diam dianggap netral).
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

import econ_calendar

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
UA = {"User-Agent": "Mozilla/5.0 (SentiX bias bot)"}

# Bobot faktor (total 100). Ubah di sini kalau hasil backtest menyarankan lain.
WEIGHTS = {
    "technical": 35,
    "real_yield": 20,
    "news": 15,
    "usd": 12,
    "etf": 12,
    "rrp": 6,
}
SIDEWAYS_BAND = 15  # |skor| < 15 => sideways
RANGE_K = 0.88  # kisaran 24 jam trading = harga ± 0,88 x ATR D1. Disetel agar memuat 80% di Sep 2024-Okt 2025
# Hasil uji pada data yang tidak dipakai menyetel (Nov 2025-Des 2026), tanpa faktor berita
BACKTEST = {"from": "2025-11", "to": "2026-12", "range_n": 865, "range_rate": 83.2, "stay_rate": 68.7,
            "dir_from": "2024-09", "dir_n": 1220, "dir_rate": 54.0}

SESSIONS = [  # jam UTC mulai sesi
    ("Asia", 0),
    ("London", 7),
    ("New York", 13),
]


def clip(x, lo=-1.0, hi=1.0):
    return max(lo, min(hi, x))


def current_session(now: datetime) -> str:
    name = SESSIONS[0][0]
    for n, h in SESSIONS:
        if now.hour >= h:
            name = n
    return name


# ---------------------------------------------------------------- data fetch
def clean_bars(df: pd.DataFrame, max_dev: float = 0.25) -> pd.DataFrame:
    """Perbaiki candle rusak (mis. low = 0) yang membuat ATR melonjak.

    Acuan = median close 5 candle. Close yang meleset > 25% dari acuan: candle dibuang.
    Open/high/low yang meleset: diganti dengan close candle itu.
    """
    ref = df["close"].rolling(5, center=True, min_periods=1).median()
    ok = (df["close"] - ref).abs() <= max_dev * ref
    df, ref = df[ok].copy(), ref[ok]
    fixed = int((~ok).sum())
    for c in ("open", "high", "low"):
        bad = (df[c] - ref).abs() > max_dev * ref
        df.loc[bad, c] = df.loc[bad, "close"]
        fixed += int(bad.sum())
    if fixed:
        print(f"[candle] {fixed} nilai rusak diperbaiki", file=sys.stderr)
        df["high"] = df[["open", "high", "low", "close"]].max(axis=1)
        df["low"] = df[["open", "high", "low", "close"]].min(axis=1)
    return df


def market_closed(h1: pd.DataFrame, now: datetime, max_age_h: float = 3) -> bool:
    """True bila candle H1 terakhir sudah > 3 jam: hari libur, harga diam."""
    return (now - h1.index[-1]).total_seconds() > max_age_h * 3600


def yahoo(symbol: str, interval: str, rng: str) -> pd.DataFrame:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
    r = requests.get(url, params={"interval": interval, "range": rng}, headers=UA, timeout=30)
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    df = pd.DataFrame(
        {"open": q["open"], "high": q["high"], "low": q["low"], "close": q["close"]},
        index=pd.to_datetime(res["timestamp"], unit="s", utc=True),
    ).dropna()
    return clean_bars(df)


def spot_price() -> tuple[float, str]:
    """Harga spot XAUUSD (yang dipakai broker/MT5). Coba beberapa sumber gratis."""
    errs = []
    try:
        df = yahoo("XAUUSD=X", "1h", "5d")
        return float(df["close"].iloc[-1]), "Yahoo XAUUSD=X"
    except Exception as e:  # noqa: BLE001
        errs.append(f"yahoo {type(e).__name__}")
    try:
        r = _get("https://stooq.com/q/l/?s=xauusd&f=sd2t2ohlc&h&e=csv")
        row = list(csv.DictReader(io.StringIO(r.text)))[0]
        v = float(row["Close"])
        if v > 0:
            return v, "Stooq XAUUSD"
    except Exception as e:  # noqa: BLE001
        errs.append(f"stooq {type(e).__name__}")
    try:
        j = _get("https://data-asg.goldprice.org/dbXRates/USD").json()
        return float(j["items"][0]["xauPrice"]), "goldprice.org"
    except Exception as e:  # noqa: BLE001
        errs.append(f"goldprice {type(e).__name__}")
    try:
        j = _get("https://forex-data-feed.swissquote.com/public-quotes/bboquotes/instrument/XAU/USD").json()
        q = j[0]["spreadProfilePrices"][0]
        return (float(q["bid"]) + float(q["ask"])) / 2, "Swissquote"
    except Exception as e:  # noqa: BLE001
        errs.append(f"swissquote {type(e).__name__} {str(e)[:60]}")
    try:
        j = _get("https://api.gold-api.com/price/XAU").json()
        return float(j["price"]), "gold-api.com"
    except Exception as e:  # noqa: BLE001
        errs.append(f"gold-api {type(e).__name__} {str(e)[:60]}")
    raise ValueError("; ".join(errs))


def fred(series: str) -> pd.Series:
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series}"
    r = requests.get(url, headers=UA, timeout=30)
    r.raise_for_status()
    df = pd.read_csv(io.StringIO(r.text))
    df.columns = ["date", "value"]
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    df = df.dropna()
    return pd.Series(df["value"].values, index=pd.to_datetime(df["date"]))


def _tonnes_from_table(df: pd.DataFrame) -> pd.Series:
    # cari baris header yang memuat "date" dan "tonnes"
    if not any("tonnes" in str(c).lower() for c in df.columns):
        for i in range(min(40, len(df))):
            row = [str(x).lower() for x in df.iloc[i].values]
            if any("tonnes" in x for x in row) and any("date" in x for x in row):
                df.columns = df.iloc[i].astype(str)
                df = df.iloc[i + 1:]
                break
    df = df.loc[:, [c for c in df.columns if str(c).lower() not in ("nan", "none")]]
    tcol = next(c for c in df.columns if "tonnes" in str(c).lower())
    dcol = next(c for c in df.columns if "date" in str(c).lower())
    d = pd.to_datetime(df[dcol], errors="coerce", dayfirst=True)
    t = pd.to_numeric(df[tcol].astype(str).str.replace(",", ""), errors="coerce")
    out = pd.Series(t.values, index=d).dropna()
    out = out[out.index.notna()].sort_index()
    if len(out) < 6:
        raise ValueError("data tonnes terlalu sedikit")
    return out


def gld_tonnes() -> pd.Series:
    cands = ["https://api.spdrgoldshares.com/api/v1/historical-archive?product=gld&exchange=NYSE&lang=en",
             "https://www.spdrgoldshares.com/assets/dynamic/GLD/GLD_US_archive_EN.csv",
             "https://www.spdrgoldshares.com/assets/dynamic/GLD/GLD_US_archive_EN.xlsx"]
    for page in ("https://www.spdrgoldshares.com/usa/historical-data/", "https://www.spdrgoldshares.com/usa/gld/"):
        try:
            html = _get(page).text
            links = re.findall(r'href=["\']([^"\']+\.(?:csv|xlsx?)(?:\?[^"\']*)?)["\']', html, re.I)
            for l in links:
                full = requests.compat.urljoin(page, l)
                if "gld" in full.lower() and "gldm" not in full.lower() and full not in cands:
                    cands.append(full)
        except Exception as e:  # noqa: BLE001
            print("halaman GLD gagal:", page, type(e).__name__, file=sys.stderr)
    print("kandidat file GLD:", cands, file=sys.stderr)
    errs = []
    for url in cands:
        try:
            r = _get(url)
            ct = (r.headers.get("content-type") or "").lower()
            if r.content[:4] == b"PK\x03\x04" or "sheet" in ct or "excel" in ct:
                xl = pd.read_excel(io.BytesIO(r.content), sheet_name=None, header=None)
                for df in xl.values():
                    try:
                        return _tonnes_from_table(df)
                    except Exception:  # noqa: BLE001
                        continue
                raise ValueError("tidak ada sheet tonnes")
            if r.content[:5] == b"%PDF-" or "<html" in r.text[:500].lower():
                raise ValueError(f"bukan data ({ct})")
            return _tonnes_from_table(pd.read_csv(io.StringIO(r.text), header=None, names=range(40),
                                                  skipinitialspace=True, engine="python"))
        except Exception as e:  # noqa: BLE001
            errs.append(f"{url.rsplit('/', 1)[-1]}: {e}")
    raise ValueError("; ".join(errs)[:300])


MACRO_Q = "(gold+OR+Fed+OR+Powell+OR+inflation+OR+CPI+OR+payrolls+OR+Treasury+OR+yields+OR+dollar)"
GN = "https://news.google.com/rss/search?hl=en-US&gl=US&ceid=US:en&q="
# (url, mode, sumber default). mode "gold" = hanya headline emas; "macro" = emas + makro (Fed, CPI, yield, dolar)
NEWS_FEEDS = [
    (GN + "gold+price+OR+XAUUSD+when:7d", "gold", None),
    (GN + "site:bloomberg.com+" + MACRO_Q + "+when:7d", "macro", "Bloomberg"),
    (GN + "site:reuters.com+" + MACRO_Q + "+when:7d", "macro", "Reuters"),
    ("https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=20910258", "macro", "CNBC"),
    ("https://www.bing.com/news/search?q=gold+price&format=rss", "gold", None),
    ("https://feeds.finance.yahoo.com/rss/2.0/headline?s=GC=F,GLD&region=US&lang=en-US", "gold", "Yahoo Finance"),
    ("https://www.investing.com/rss/news_11.rss", "gold", "Investing.com"),
    ("https://www.fxstreet.com/rss/news", "macro", "FXStreet"),
]
GDELT = ("https://api.gdeltproject.org/api/v2/doc/doc?query=%22gold%20price%22%20sourcelang:english"
         "&mode=artlist&format=json&maxrecords=75&timespan=7d&sort=datedesc")
RELEVANT = ("gold", "xau", "bullion")
MACRO_KW = ("fed", "powell", "fomc", "inflation", "cpi", "pce", "payroll", "jobs", "unemployment", "treasur", "yield",
            "dollar", "rate", "central bank", "gdp", "recession", "tariff")
BROWSER_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/126.0 Safari/537.36", "Accept": "application/rss+xml,application/xml,text/xml,*/*"}


def _get(url: str) -> requests.Response:
    last = None
    for attempt in range(2):
        try:
            r = requests.get(url, headers=BROWSER_UA, timeout=30)
            if r.status_code == 429 and attempt == 0:
                import time
                time.sleep(4)
                continue
            r.raise_for_status()
            return r
        except Exception as e:  # noqa: BLE001
            last = e
    raise last or RuntimeError("gagal")


def fetch_news() -> list[dict]:
    items, seen = [], set()

    def add(title, link, ts, src=None, mode="gold"):
        low = title.lower()
        key = re.sub(r"\W+", " ", low).strip()[:80]
        is_gold = any(k in low for k in RELEVANT)
        is_macro = any(re.search(r"\b" + k, low) for k in MACRO_KW)
        # buang berita saham tambang / perusahaan (bukan soal harga emas)
        if re.search(r"\((tsx|tsxv|nyse|nasdaq|asx|lse|cse|otc)[:)\s]|drill|stock a bargain|claims|mine\b|mining|royalt|sell rating|buy rating", low) \
                or re.search(r"\((?!GLD\)|IAU\)|XAU\)|CPI\)|PCE\)|FOMC\)|ETF\))[A-Z]{1,5}\)", title):  # ticker saham, mis. "(NEM)"
            return
        if not title or key in seen or not (is_gold or (mode == "macro" and is_macro)):
            return
        seen.add(key)
        items.append({"title": title, "link": link, "ts": ts.astimezone(timezone.utc), "src": src or "",
                      "cat": "emas" if is_gold else "makro"})

    for url, mode, src0 in NEWS_FEEDS:
        host = url.split("/")[2] if not src0 else src0
        try:
            root = ET.fromstring(_get(url).content)
        except Exception as e:  # noqa: BLE001
            print("news feed gagal:", host, type(e).__name__, str(e)[:80], file=sys.stderr)
            continue
        n0 = len(items)
        for it in root.iter("item"):
            try:
                ts = parsedate_to_datetime(it.findtext("pubDate"))
            except Exception:  # noqa: BLE001
                continue
            raw = (it.findtext("title") or "").strip()
            m = re.search(r"\s+-\s+([^-]{2,40})$", raw)  # Google News: "Judul - Sumber"
            src = (it.findtext("source") or (m.group(1) if m else "") or src0 or "").strip()
            title = raw[: m.start()] if m else raw
            add(title, it.findtext("link"), ts, src0 if src0 in ("Bloomberg", "Reuters") else src, mode)
        print("news feed ok:", host, len(items) - n0, file=sys.stderr)
    try:
        arts = _get(GDELT).json().get("articles", [])
        n0 = len(items)
        for a in arts:
            ts = datetime.strptime(a["seendate"], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            add(a.get("title", "").strip(), a.get("url"), ts, a.get("domain", ""))
        print("news gdelt ok:", len(items) - n0, file=sys.stderr)
    except Exception as e:  # noqa: BLE001
        print("news gdelt gagal:", type(e).__name__, str(e)[:80], file=sys.stderr)
    return items


# ---------------------------------------------------------------- indicators
def ema(s, n):
    return s.ewm(span=n, adjust=False).mean()


def rsi(s, n=14):
    d = s.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + up / dn)


def atr(df, n=14):
    pc = df["close"].shift()
    tr = pd.concat([df["high"] - df["low"], (df["high"] - pc).abs(), (df["low"] - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False).mean()


def swings(df, k=3):
    """Swing high/low sederhana (fractal k bar kiri/kanan)."""
    hs, ls = [], []
    h, l = df["high"].values, df["low"].values
    for i in range(k, len(df) - k):
        if h[i] == max(h[i - k : i + k + 1]):
            hs.append(h[i])
        if l[i] == min(l[i - k : i + k + 1]):
            ls.append(l[i])
    return hs, ls


def swings_ts(df, k=3):
    """Swing (fractal) beserta waktunya: [(harga, ts, 'H'|'L')]."""
    out = []
    h, l = df["high"].values, df["low"].values
    for i in range(k, len(df) - k):
        if h[i] == max(h[i - k : i + k + 1]):
            out.append((float(h[i]), df.index[i], "H"))
        if l[i] == min(l[i - k : i + k + 1]):
            out.append((float(l[i]), df.index[i], "L"))
    return out


SESSION_WIN = [("Asia", 0, 7), ("London", 7, 13), ("New York", 13, 21)]  # jam UTC


def session_ranges(m30: pd.DataFrame, now: datetime, n: int = 3) -> list[dict]:
    """High/low sesi berjalan + sesi-sesi terakhir yang sudah selesai (total n)."""
    out = []
    for back in range(0, 4):
        day = (now - timedelta(days=back)).date()
        for name, a, b in reversed(SESSION_WIN):
            start = datetime(day.year, day.month, day.day, a, tzinfo=timezone.utc)
            end = datetime(day.year, day.month, day.day, b, tzinfo=timezone.utc)
            running = start <= now < end
            if end > now and not running:
                continue
            seg = m30[(m30.index >= start) & (m30.index < end)]
            if len(seg) < (2 if running else 4):
                continue
            out.append({"name": name + (" (berjalan)" if running else ""), "date": str(day), "high": float(seg["high"].max()), "low": float(seg["low"].min())})
            if len(out) >= n:
                return out
    return out


def intraday_levels(price: float, h1: pd.DataFrame, m30: pd.DataFrame | None, now: datetime, atr_d1: float) -> list[dict]:
    """Tangga level: swing terdekat H1 & M30 (2 atas, 2 bawah) + high/low sesi sebelumnya."""
    lv = []
    for tf, df in (("H1", h1.tail(120)), ("M30", m30.tail(120) if m30 is not None else None)):
        if df is None or len(df) < 10:
            continue
        sw = swings_ts(df)
        above = sorted({round(p, 2) for p, _, k in sw if k == "H" and p > price})[:2]
        below = sorted({round(p, 2) for p, _, k in sw if k == "L" and p < price}, reverse=True)[:2]
        lv += [{"price": p, "label": f"Swing high {tf}", "tf": tf, "kind": "R"} for p in above]
        lv += [{"price": p, "label": f"Swing low {tf}", "tf": tf, "kind": "S"} for p in below]
    if m30 is not None:
        for r in session_ranges(m30, now):
            for side, key in (("High", "high"), ("Low", "low")):
                p = round(r[key], 2)
                lv.append({"price": p, "label": f"{side} sesi {r['name']}", "tf": "Sesi", "kind": "R" if p > price else "S"})
    # buang level yang terlalu berdekatan (< 5% ATR harian), utamakan level sesi lalu H1
    rank = {"Sesi": 0, "H1": 1, "M30": 2}
    tol = max(atr_d1 * 0.05, 0.5)
    kept = []
    for x in sorted(lv, key=lambda x: rank.get(x["tf"], 3)):
        if all(abs(x["price"] - k["price"]) >= tol for k in kept):
            kept.append(x)
    return sorted(kept, key=lambda x: -x["price"])


def zone_info(level: dict, price: float, h1: pd.DataFrame, ladder: list[dict], atr_d1: float) -> dict:
    """Ubah level terdekat jadi zona + kekuatan + jarak pip (1 pip emas = 0,10)."""
    L, tol = level["price"], max(atr_d1 * 0.06, 1.0)
    # gabungkan level lain di ladder yang berdekatan jadi satu zona
    near = [x["price"] for x in ladder if abs(x["price"] - L) <= tol * 1.5] or [L]
    lo, hi = min(near) - tol / 3, max(near) + tol / 3
    df = h1.tail(150)
    touches = int(((df["low"] <= hi) & (df["high"] >= lo)).sum())
    c = df["close"].values
    is_sup = L < price
    flipped = False
    if is_sup:  # dulu di bawah zona (zona = resisten), sekarang di atas
        below = [i for i, v in enumerate(c) if v < lo]
        flipped = bool(below) and all(v > lo for v in c[below[-1] + 1 :]) and below[-1] < len(c) - 2
    else:
        above = [i for i, v in enumerate(c) if v > hi]
        flipped = bool(above) and all(v < hi for v in c[above[-1] + 1 :]) and above[-1] < len(c) - 2
    if flipped:
        strength = "Kuat (bekas resisten)" if is_sup else "Kuat (bekas support)"
    elif touches >= 6:
        strength = f"Kuat ({touches} candle H1 menyentuh)"
    elif touches >= 3:
        strength = f"Sedang ({touches} candle H1 menyentuh)"
    else:
        strength = "Lemah (jarang diuji)"
    dist = (price - hi) if is_sup else (lo - price)
    return {"type": "Support" if is_sup else "Resisten", "low": round(lo, 2), "high": round(hi, 2),
            "source": level["label"], "strength": strength, "flipped": flipped,
            "pips": int(round(dist / 0.1)), "touches": touches}


def trend_matrix(frames: dict) -> list[dict]:
    """Arah & struktur per timeframe. frames: {"M30": df, "H1": df, ...}"""
    out = []
    for tf, df in frames.items():
        if df is None or len(df) < 60:
            out.append({"tf": tf, "dir": "n/a"})
            continue
        c = df["close"]
        e20, e50 = float(ema(c, 20).iloc[-1]), float(ema(c, 50).iloc[-1])
        last = float(c.iloc[-1])
        d = "Naik" if e20 > e50 and last > e20 else "Turun" if e20 < e50 and last < e20 else "Datar"
        sw = swings_ts(df.tail(150))
        hs = [p for p, _, k in sw if k == "H"][-2:]
        ls = [p for p, _, k in sw if k == "L"][-2:]
        if len(hs) == 2 and len(ls) == 2:
            st = "HH-HL" if hs[1] > hs[0] and ls[1] > ls[0] else "LH-LL" if hs[1] < hs[0] and ls[1] < ls[0] else "Campuran"
        else:
            st = "–"
        out.append({"tf": tf, "dir": d, "structure": st, "rsi": round(float(rsi(c).iloc[-1]), 0),
                    "ema20": round(e20, 2), "ema50": round(e50, 2)})
    return out


def next_update(now: datetime) -> str:
    for add in range(0, 8):
        day = now + timedelta(days=add)
        if day.weekday() >= 5:
            continue
        for h in (0, 7, 13):
            t = day.replace(hour=h, minute=5, second=0, microsecond=0)
            if t > now:
                return t.isoformat(timespec="minutes")
    return ""


def strength_label(score: float) -> str:
    if score >= 50:
        return "Bullish kuat"
    if score >= SIDEWAYS_BAND:
        return "Bullish lemah"
    if score <= -50:
        return "Bearish kuat"
    if score <= -SIDEWAYS_BAND:
        return "Bearish lemah"
    return "Netral"


def summary_text(bias: str, factors: dict) -> str:
    pos = [FNAME[k] for k, f in factors.items() if f.get("score") is not None and f["score"] * WEIGHTS[k] >= 3]
    neg = [FNAME[k] for k, f in factors.items() if f.get("score") is not None and f["score"] * WEIGHTS[k] <= -3]
    j = lambda xs: ", ".join(xs[:-1]) + " dan " + xs[-1] if len(xs) > 1 else (xs[0] if xs else "")
    if bias == "BEARISH":
        t = f"Sebagian besar tanda menekan emas turun ({j(neg)})."
        return t + (f" Yang menahan: {j(pos)}." if pos else "")
    if bias == "BULLISH":
        t = f"Sebagian besar tanda mendorong emas naik ({j(pos)})."
        return t + (f" Yang menahan: {j(neg)}." if neg else "")
    return "Tanda-tanda saling bertabrakan, belum ada arah dominan" + (
        f": {j(pos)} mendorong naik, {j(neg)} menekan turun." if pos and neg else ".")


def bias_since(bias: str, now_iso: str) -> str:
    path = os.path.join(DATA, "history.csv")
    since = now_iso
    if os.path.exists(path):
        with open(path) as f:
            rows = list(csv.DictReader(f))
        for r in reversed(rows):
            if r["bias"] != bias:
                break
            since = r["ts"]
    return since


# ---------------------------------------------------------------- factors
def f_technical(d1: pd.DataFrame, h1: pd.DataFrame) -> dict:
    c = d1["close"]
    last = float(h1["close"].iloc[-1])
    e50, e200 = float(ema(c, 50).iloc[-1]), float(ema(c, 200).iloc[-1])
    hc = h1["close"]
    h20, h50 = float(ema(hc, 20).iloc[-1]), float(ema(hc, 50).iloc[-1])
    r = float(rsi(hc).iloc[-1])
    macd = ema(hc, 12) - ema(hc, 26)
    hist = float((macd - ema(macd, 9)).iloc[-1])
    hs, ls = swings(h1.tail(120))
    if len(hs) >= 2 and len(ls) >= 2:
        structure = 1 if (hs[-1] > hs[-2] and ls[-1] > ls[-2]) else -1 if (hs[-1] < hs[-2] and ls[-1] < ls[-2]) else 0
    else:
        structure = 0

    parts = [
        ("D1 trend (EMA50 vs EMA200)", 1 if e50 > e200 else -1, 0.25),
        ("Harga vs EMA50 D1", 1 if last > e50 else -1, 0.15),
        ("H1 EMA20 vs EMA50", 1 if h20 > h50 else -1, 0.2),
        ("RSI14 H1", clip((r - 50) / 20), 0.15),
        ("MACD hist H1", 1 if hist > 0 else -1, 0.1),
        ("Struktur H1 (HH/HL vs LH/LL)", structure, 0.15),
    ]
    score = sum(v * w for _, v, w in parts)

    # level kunci: pivot klasik dari candle D1 kemarin + swing terdekat
    y = d1.iloc[-2]
    p = (y.high + y.low + y.close) / 3
    a = float(atr(d1).iloc[-1])
    levels = {
        "pivot": round(p, 2),
        "r1": round(2 * p - y.low, 2),
        "s1": round(2 * p - y.high, 2),
        "r2": round(p + (y.high - y.low), 2),
        "s2": round(p - (y.high - y.low), 2),
        "atr_d1": round(a, 2),
    }
    reason = "; ".join(f"{n}: {'+' if v > 0 else '-' if v < 0 else '0'}" for n, v, _ in parts)
    return {
        "score": clip(score),
        "reason": f"RSI {r:.0f}. {reason}",
        "detail": {"price": round(last, 2), "ema50_d1": round(e50, 2), "ema200_d1": round(e200, 2), "rsi_h1": round(r, 1)},
        "levels": levels,
        "range_compressed": a < float(atr(d1).rolling(50).mean().iloc[-1]) * 0.75,
    }


def f_real_yield(s: pd.Series) -> dict:
    last, prev = float(s.iloc[-1]), float(s.iloc[-6])
    chg_bp = (last - prev) * 100
    # yield riil naik = biaya peluang emas naik = bearish
    return {"score": clip(-chg_bp / 15), "reason": f"10Y TIPS {last:.2f}% ({chg_bp:+.0f} bp / 5 hari)", "value": last}


def f_usd(dxy: pd.DataFrame) -> dict:
    c = dxy["close"]
    chg = (float(c.iloc[-1]) / float(c.iloc[-6]) - 1) * 100
    return {"score": clip(-chg / 1.0), "reason": f"DXY {c.iloc[-1]:.2f} ({chg:+.2f}% / 5 hari)", "value": float(c.iloc[-1])}


def f_etf(t: pd.Series) -> dict:
    chg = float(t.iloc[-1] - t.iloc[-6])
    return {"score": clip(chg / 15), "reason": f"GLD {t.iloc[-1]:.1f} ton ({chg:+.1f} t / 5 hari)", "value": float(t.iloc[-1])}


def f_rrp(s: pd.Series) -> dict:
    last, prev = float(s.iloc[-1]), float(s.iloc[-6])
    chg = last - prev
    # RRP naik = likuiditas tersedot = sedikit bearish. Relevansi lemah sejak RRP ~0.
    return {"score": clip(-chg / 50), "reason": f"RRP ${last:.0f} miliar ({chg:+.0f} miliar / 5 hari)", "value": last}


BULL = ["safe haven", "safe-haven", "rate cut", "cuts rates", "dovish", "geopolitic", "tension", "war", "conflict",
        "weaker dollar", "dollar falls", "dollar slips", "dollar weakens", "inflow", "record high", "rall", "jump",
        "surge", "soar", "climb", "gain", "rise", "central bank buying", "central banks buy", "recession", "uncertainty",
        "buys", "buying", "support holds", "recover", "rebound", "weekly gain", "soft dollar", "rate-cut"]
BEAR = ["hawkish", "rate hike", "raises rates", "hike", "strong dollar", "dollar rises", "dollar gains", "dollar strengthens",
        "yields rise", "yields climb", "outflow", "fall", "drop", "slide", "slump", "retreat", "sell-off", "selloff",
        "profit-taking", "profit taking", "tumble", "plunge", "lower", "pressure", "risk-on",
        "weekly loss", "firm dollar", "tightening", "dive", "rate-hike", "hike bets", "weigh", "decline", "loses", "sinks"]


# Untuk headline makro, kata umum seperti "rise" ambigu ("yields rise" = bearish emas), jadi pakai kamus khusus.
MACRO_BULL = ["dovish", "rate cut", "cut rates", "cuts rates", "easing", "pause", "weak jobs", "jobs miss", "unemployment rises",
              "unemployment rate rises", "slowdown", "recession", "cools", "cooling inflation", "inflation eases", "inflation slows",
              "yields fall", "yields drop", "yields slide", "yields ease", "dollar falls", "dollar slips", "dollar weakens",
              "dollar drops", "weaker dollar", "tariff", "shutdown", "geopolitic", "war", "tension", "safe haven", "risk-off"]
MACRO_BEAR = ["hawkish", "rate hike", "raises rates", "hikes", "higher for longer", "strong jobs", "jobs beat", "hot inflation",
              "inflation hotter", "inflation accelerates", "inflation rises", "sticky inflation", "yields rise", "yields climb",
              "yields jump", "yields surge", "dollar rises", "dollar gains", "dollar strengthens", "dollar jumps",
              "stronger dollar", "risk-on", "robust growth", "tightening", "rate-hike", "hike bets", "firm dollar",
              "lifting bonds and dollar", "dollar tests"]


def headline_score(t: str, cat: str = "emas") -> int:
    low = t.lower()
    bull, bear = (BULL, BEAR) if cat == "emas" else (MACRO_BULL, MACRO_BEAR)
    b = sum(1 for k in bull if k in low)
    s = sum(1 for k in bear if k in low)
    return (b > s) - (s > b)


_FINBERT = None


def finbert_scores(titles: list[str]) -> list[float] | None:
    """Skor -1..+1 per judul (prob positif - prob negatif) dari ProsusAI/finbert. None kalau tidak tersedia."""
    global _FINBERT
    if not titles or os.environ.get("NO_FINBERT"):
        return None
    try:
        if _FINBERT is None:
            from transformers import pipeline  # noqa: PLC0415
            _FINBERT = pipeline("text-classification", model="ProsusAI/finbert", top_k=None, truncation=True)
        out = []
        for res in _FINBERT(titles, batch_size=32):
            p = {r["label"].lower(): r["score"] for r in res}
            out.append(p.get("positive", 0) - p.get("negative", 0))
        return out
    except Exception as e:  # noqa: BLE001
        print("[finbert] gagal, pakai kata kunci:", type(e).__name__, str(e)[:120], file=sys.stderr)
        return None


def f_news(items: list[dict], now: datetime) -> dict:
    buckets = {"hari_ini": [], "kemarin": [], "minggu_ini": []}
    items = [i for i in items if now - i["ts"] <= timedelta(days=7)]
    gold = [i for i in items if i.get("cat") == "emas"]
    fb = finbert_scores([i["title"] for i in gold])
    for i, v in zip(gold, fb or []):
        i["fb"] = round(v, 2)
    for it in items:
        age = now - it["ts"]
        it["sent_kw"] = headline_score(it["title"], it.get("cat", "emas"))
        if "fb" in it:  # emas: FinBERT (yakin > 0,3), makro: kamus khusus
            # FinBERT ragu (|skor| <= 0,3) -> pakai kata kunci sebagai cadangan
            it["sent"] = 1 if it["fb"] > 0.3 else -1 if it["fb"] < -0.3 else it["sent_kw"]
        else:
            it["sent"] = it["sent_kw"]
        if it["ts"].date() == now.date():
            buckets["hari_ini"].append(it)
        elif it["ts"].date() == (now - timedelta(days=1)).date():
            buckets["kemarin"].append(it)
        elif age <= timedelta(days=7):
            buckets["minggu_ini"].append(it)
    w = {"hari_ini": 0.5, "kemarin": 0.3, "minggu_ini": 0.2}

    def agg(key):
        score, used, avg = 0.0, 0.0, {}
        for k, lst in buckets.items():
            if lst:
                ww = [1.0 if i.get("cat") == "emas" else 0.5 for i in lst]  # makro dibobot setengah
                a = sum(i[key] * x for i, x in zip(lst, ww)) / sum(ww)
                avg[k] = round(a, 2)
                score += a * w[k]
                used += w[k]
        if not used:
            raise ValueError("tidak ada headline")
        return score / used, avg

    score, avg = agg("sent")
    score_kw, _ = agg("sent_kw")
    method = "FinBERT (emas) + kamus makro" if fb is not None else "kata kunci"
    def pick(v):  # utamakan headline yang punya sentimen, campur emas & makro
        v = sorted(v, key=lambda x: x["ts"], reverse=True)
        g = [i for i in v if i.get("cat") == "emas"][:10]
        m = [i for i in v if i.get("cat") != "emas"][:8]
        return sorted(g + m, key=lambda x: x["ts"], reverse=True)
    out = {k: [{"title": i["title"], "link": i["link"], "sent": i["sent"], "ts": i["ts"].isoformat(),
                "src": i.get("src", ""), "cat": i.get("cat", "emas"), "fb": i.get("fb")} for i in pick(v)] for k, v in buckets.items()}
    n = sum(len(v) for v in buckets.values())
    ng = sum(1 for v in buckets.values() for i in v if i.get("cat") == "emas")
    srcs = sorted({i.get("src") for v in buckets.values() for i in v if i.get("src") in ("Bloomberg", "Reuters", "CNBC")})
    return {"score": clip(score * 2), "score_kw": round(clip(score_kw * 2), 2), "method": method,
            "reason": f"[{method}] {n} headline ({ng} emas, {n - ng} makro{', termasuk ' + '/'.join(srcs) if srcs else ''}); "
                      f"sentimen hari ini {avg.get('hari_ini', '–')}, kemarin {avg.get('kemarin', '–')}, minggu ini {avg.get('minggu_ini', '–')}",
            "headlines": out}


# ---------------------------------------------------------------- combine
def combine(factors: dict, compressed: bool) -> dict:
    avail = {k: v for k, v in factors.items() if v.get("score") is not None}
    wsum = sum(WEIGHTS[k] for k in avail)
    total = sum(v["score"] * WEIGHTS[k] for k, v in avail.items()) / wsum * 100 if wsum else 0
    band = SIDEWAYS_BAND * (1.5 if compressed else 1)
    bias = "BULLISH" if total >= band else "BEARISH" if total <= -band else "SIDEWAYS"
    signs = [math.copysign(1, v["score"]) for v in avail.values() if abs(v["score"]) > 0.1]
    agree = abs(sum(signs)) / len(signs) if signs else 0
    conf = "Tinggi" if agree >= 0.7 and abs(total) >= 30 else "Sedang" if agree >= 0.4 else "Rendah"
    return {"score": round(total, 1), "bias": bias, "confidence": conf, "coverage": f"{len(avail)}/{len(factors)} faktor"}


def safe(name, fn, *a):
    try:
        return fn(*a)
    except Exception as e:  # noqa: BLE001
        print(f"[{name}] gagal: {type(e).__name__}: {e}", file=sys.stderr)
        return {"score": None, "reason": f"data tidak tersedia ({type(e).__name__})"}


# ---------------------------------------------------------------- history / accuracy
FACTOR_KEYS = ["technical", "real_yield", "news", "usd", "etf", "rrp"]
HIST_COLS = ["ts", "session", "price", "score", "bias", "next_price", "hit", "realized", "news_fb", "news_kw",
             "atr_d1"] + [f"f_{k}" for k in FACTOR_KEYS] + ["range_low", "range_high", "price_24h", "in_range"]  # skor tiap faktor disimpan untuk kalibrasi bobot nanti
MANUAL = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"  # run manual = uji, jangan masuk statistik


def valid_atr(r: dict) -> float | None:
    """ATR baris ini, atau None bila kosong/rusak (> 5% harga tidak wajar untuk emas)."""
    try:
        a = float(r.get("atr_d1") or 0)
    except ValueError:
        return None
    return a if 0 < a <= 0.05 * float(r["price"]) else None


def settle(r: dict, next_price: float, atr_d1: float | None) -> None:
    """Isi hasil satu sinyal. Ambang "Sideways" ikut volatilitas: 25% ATR harian (min 0,15%)."""
    price = float(r["price"])
    move = (next_price - price) / price * 100
    band = max(0.15, 0.25 * (atr_d1 or 0) / price * 100)
    r["realized"] = "BULLISH" if move > band else "BEARISH" if move < -band else "SIDEWAYS"
    r["next_price"] = next_price
    r["hit"] = int(r["realized"] == r["bias"])


def expected_range(price: float, atr_d1: float) -> dict:
    """Kisaran wajar harga setelah 24 jam trading (3 sesi, akhir pekan dan libur dilompati)."""
    m = RANGE_K * atr_d1
    return {"low": round(price - m, 2), "high": round(price + m, 2), "pct": round(m / price * 100, 2)}


def volatility(d1: pd.DataFrame, price: float) -> dict:
    """ATR sekarang dibanding 90 hari terakhir."""
    a = atr(d1).tail(90)
    last = float(a.iloc[-1])
    pc = round(float((a < last).mean()) * 100)
    return {"label": "Tenang" if pc < 25 else "Ramai" if pc >= 75 else "Normal", "atr": round(last, 2),
            "pct": round(last / price * 100, 2), "percentile": pc}


def settle_ranges(rows: list[dict]) -> None:
    """Isi harga 24 jam trading kemudian. Dilewati bila ada sesi yang bolong sehingga jaraknya bukan 24 jam."""
    live = [r for i, r in enumerate(rows) if not is_frozen(rows, i)]
    for r, later in zip(live, live[3:]):
        if r.get("range_low") and not r.get("price_24h") and later["session"] == r["session"]:
            x = float(later["price"])
            r["price_24h"], r["in_range"] = x, int(float(r["range_low"]) <= x <= float(r["range_high"]))


def is_frozen(rows: list[dict], i: int) -> bool:
    """Sinyal saat pasar libur: harga sama persis dengan sinyal sebelum atau sesudahnya."""
    p = float(rows[i]["price"])
    nxt = rows[i].get("next_price")
    return (nxt not in ("", None) and float(nxt) == p) or (i > 0 and float(rows[i - 1]["price"]) == p)


def update_history(row: dict) -> dict:
    path = os.path.join(DATA, "history.csv")
    rows = []
    if os.path.exists(path):
        with open(path) as f:
            rows = list(csv.DictReader(f))
    if MANUAL:  # baca saja
        pass
    elif rows and not rows[-1].get("next_price"):
        settle(rows[-1], row["price"], valid_atr(rows[-1]) or next(filter(None, map(valid_atr, reversed(rows))), None))
    # nilai ulang sinyal lama yang ATR-nya rusak, pakai ATR wajar terakhir sebelumnya
    last_atr = None
    for r in rows:
        a = valid_atr(r)
        if a is None and last_atr and r.get("atr_d1") and r.get("next_price"):
            settle(r, float(r["next_price"]), last_atr)
        last_atr = a or last_atr
    if not MANUAL:
        rows.append({k: row.get(k, "") for k in HIST_COLS})
        settle_ranges(rows)
        with open(path, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=HIST_COLS, restval="")
            w.writeheader()
            w.writerows(rows)
    done = [r for i, r in enumerate(rows) if r.get("hit") not in ("", None) and not is_frozen(rows, i)][-60:]
    hits = sum(int(r["hit"]) for r in done)
    rng = [r for r in rows if r.get("in_range") not in ("", None)][-100:]
    dirs = [r for r in done if r["bias"] != "SIDEWAYS"]
    right = sum((float(r["next_price"]) > float(r["price"])) == (r["bias"] == "BULLISH") for r in dirs)
    pc = lambda a, b: round(a / b * 100, 1) if b else None
    # bandingkan arah skor berita (FinBERT vs kata kunci) dengan arah harga sesudahnya
    def news_hit(col):
        xs = [(float(r[col]), r["realized"]) for r in done if r.get(col) not in ("", None) and r.get("realized") in ("BULLISH", "BEARISH")]
        xs = [(v, re) for v, re in xs if abs(v) >= 0.1]
        if not xs:
            return None
        return {"n": len(xs), "hit_rate": round(sum((v > 0) == (re == "BULLISH") for v, re in xs) / len(xs) * 100, 1)}
    return {"n": len(done), "hit_rate": pc(hits, len(done)),
            "side_rate": pc(sum(r["realized"] == "SIDEWAYS" for r in done), len(done)),
            "dir_n": len(dirs), "dir_rate": pc(right, len(dirs)),
            "range_n": len(rng), "range_rate": pc(sum(int(r["in_range"]) for r in rng), len(rng)),
            "news_finbert": news_hit("news_fb"), "news_keyword": news_hit("news_kw"),
            "recent": [{k: r.get(k, "") for k in ("ts", "session", "price", "score", "bias", "next_price", "hit", "realized",
                                                "range_low", "range_high", "price_24h", "in_range")}
                       for r in rows[-300:]]}


LABEL = {"BULLISH": "Bullish", "BEARISH": "Bearish", "SIDEWAYS": "Sideways"}
FNAME = {"technical": "Teknikal", "real_yield": "Real yield", "news": "Berita", "usd": "Dolar (DXY)", "etf": "ETF emas", "rrp": "RRP"}


def _id(x: float, d: int = 2) -> str:
    """Format angka gaya Indonesia: 3.682,56"""
    return f"{x:,.{d}f}".replace(",", "_").replace(".", ",").replace("_", ".")


def _h(t) -> str:
    return str(t).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def telegram_text(out: dict, prev_bias: str | None) -> str:
    """Pesan Telegram (HTML). Urutannya sama dengan halaman web: kisaran dulu, arah sebagai konteks."""
    head = {"Tenang": "lebih tenang dari biasanya", "Normal": "normal", "Ramai": "lebih ramai dari biasanya"}
    word = {"BULLISH": "condong bullish", "BEARISH": "condong bearish", "SIDEWAYS": "belum ada arah"}
    r, v, chg = out["range_24h"], out["volatility"], out.get("change_pct")
    L = [f"<b>XAUUSD · Sesi {_h(out['session'])}</b>",
         f"💰 Harga <b>{_id(out['price'])}</b>" + (f" ({'+' if chg > 0 else ''}{_id(chg)}% vs close kemarin)" if chg is not None else ""),
         "", "📏 <b>Kisaran wajar 24 jam trading</b>",
         f"<b>{_id(r['low'], 0)} – {_id(r['high'], 0)}</b> (±{_id(r['pct'], 1)}%)",
         f"Gerak harian {head[v['label']]}, rata-rata high-low {_id(v['atr'], 0)}"]
    flip = f" 🔄 berubah, tadinya {word.get(prev_bias, prev_bias)}" if prev_bias and prev_bias != out["bias"] else ""
    L += ["", f"🧭 Konteks arah: {word[out['bias']]}, skor {out['score']:+.0f}.{flip}"]

    tr = [t for t in out.get("trends") or [] if t.get("dir") not in (None, "n/a")]
    if tr:
        ar = {"Naik": "↑", "Turun": "↓", "Datar": "→"}
        L += ["", "📊 <b>Tren</b>  " + "   ".join(f"{t['tf']} {ar.get(t['dir'], '?')}" for t in tr)]

    z = out.get("zones") or {}
    if z:
        L += ["", "🎯 <b>Level terdekat</b>"]
        if "resistance" in z:
            r = z["resistance"]
            L.append(f"<code>R  {_id(r['low'], 1)} – {_id(r['high'], 1)}</code>  {_h(r['strength'].split(' (')[0])} · "
                     + ("harga sudah di zona" if r["pips"] <= 5 else f"{r['pips']} pip"))
        L.append(f"<code>▶  {_id(out['price'], 1)}</code>  harga sekarang")
        if "support" in z:
            sp = z["support"]
            L.append(f"<code>S  {_id(sp['low'], 1)} – {_id(sp['high'], 1)}</code>  {_h(sp['strength'].split(' (')[0])} · "
                     + ("harga sudah di zona" if sp["pips"] <= 5 else f"{sp['pips']} pip"))
        flips = [("support" if v["type"] == "Support" else "resisten") for v in z.values() if v.get("flipped")]
        if flips:
            L.append(f"<i>Zona {' & '.join(flips)} adalah level yang berbalik fungsi, cenderung kuat.</i>")

    rows = sorted(((k, f["score"] * WEIGHTS[k]) for k, f in out["factors"].items()
                   if f.get("score") is not None and abs(f["score"] * WEIGHTS[k]) >= 0.5),
                  key=lambda x: -abs(x[1]))
    if rows:
        L += ["", "⚖️ <b>Faktor</b> (+ dorong naik, − tekan turun)"]
        for k, pts in rows:
            n = min(5, round(abs(pts) / 7))
            bar = ("▓" * n).ljust(5, "░")
            L.append(f"<code>{FNAME.get(k, k)[:11]:<11} {pts:+4.0f} {bar}</code>")
        na = [FNAME[k] for k, f in out["factors"].items() if f.get("score") is None]
        if na:
            L.append(f"<i>Tidak tersedia: {', '.join(na)}</i>")

    acc = out.get("accuracy", {})
    if acc.get("range_n", 0) >= 20:
        L += ["", f"Kisaran tepat {_id(acc['range_rate'], 0)}% dari {acc['range_n']} kisaran terakhir"]
    url = os.environ.get("SITE_URL")
    L += [""] + ([f"🔗 <a href=\"{_h(url)}\">Lihat detail di web</a>"] if url else []) + ["<i>Skor arah belum terbukti akurat. Bukan saran keuangan.</i>"]
    return "\n".join(L)


def send_telegram(text: str) -> None:
    if MANUAL and not os.environ.get("FORCE_TELEGRAM"):
        print("Run manual: Telegram tidak dikirim.", file=sys.stderr)
        return
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("Telegram tidak diset, lewati.", file=sys.stderr)
        return
    try:
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          json={"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}, timeout=30)
        r.raise_for_status()
    except Exception as e:  # noqa: BLE001
        print("Telegram gagal:", type(e).__name__, file=sys.stderr)


def main():
    now = datetime.now(timezone.utc)
    session = os.environ.get("SESSION") or current_session(now)
    if now.weekday() >= 5 and not MANUAL:
        print("Akhir pekan, pasar tutup. Lewati.", file=sys.stderr)
        return
    # Jadwal bisa datang dari 2 pemicu (GitHub cron + cron-job.org). Jalankan sekali saja per sesi.
    hp0 = os.path.join(DATA, "history.csv")
    if not MANUAL and os.path.exists(hp0):
        with open(hp0) as f:
            last = (list(csv.DictReader(f)) or [{}])[-1]
        if last.get("session") == session and str(last.get("ts", ""))[:10] == now.date().isoformat():
            print(f"Sesi {session} hari ini sudah diproses, lewati.", file=sys.stderr)
            return

    d1 = safe("d1", yahoo, "GC=F", "1d", "2y")
    h1 = safe("h1", yahoo, "GC=F", "1h", "1mo")
    if isinstance(d1, dict) or isinstance(h1, dict):
        print("Data harga gagal, batal update.", file=sys.stderr)
        sys.exit(1)

    if not MANUAL and market_closed(h1, now):
        print(f"Pasar tutup (candle terakhir {h1.index[-1]}). Lewati.", file=sys.stderr)
        return

    m30 = safe("m30", yahoo, "GC=F", "30m", "10d")
    m30 = None if isinstance(m30, dict) else m30
    # Futures GC=F biasanya lebih mahal dari spot (contango). Geser semua OHLC ke harga spot.
    basis, price_src = 0.0, "COMEX GC=F (futures, belum disesuaikan)"
    try:
        sp, src = spot_price()
        b = float(h1["close"].iloc[-1]) - sp
        if abs(b) < 150:
            basis, price_src = b, f"spot via {src} (futures GC=F digeser {b:+.2f})"
        else:
            print(f"basis aneh {b:.2f}, abaikan", file=sys.stderr)
    except Exception as e:  # noqa: BLE001
        print("[spot] gagal:", e, file=sys.stderr)
    print("sumber harga:", price_src, file=sys.stderr)
    cols = ["open", "high", "low", "close"]
    for df in (d1, h1, m30):
        if df is not None:
            df[cols] = df[cols] - basis
    tech = safe("technical", f_technical, d1, h1)
    try:
        ladder = intraday_levels(float(h1["close"].iloc[-1]), h1, m30, now,
                                 float(tech.get("levels", {}).get("atr_d1") or 20))
    except Exception as e:  # noqa: BLE001
        print("[ladder] gagal:", type(e).__name__, e, file=sys.stderr)
        ladder = []
    news = safe("news", lambda: f_news(fetch_news(), now))
    factors = {
        "technical": tech,
        "real_yield": safe("real_yield", lambda: f_real_yield(fred("DFII10"))),
        "news": news,
        "usd": safe("usd", lambda: f_usd(yahoo("DX-Y.NYB", "1d", "3mo"))),
        "etf": safe("etf", lambda: f_etf(gld_tonnes())),
        "rrp": safe("rrp", lambda: f_rrp(fred("RRPONTSYD"))),
    }
    result = combine(factors, tech.get("range_compressed", False))
    price = float(h1["close"].iloc[-1])
    # "close kemarin" ala broker MT5: candle harian berganti jam 22:00 UTC (00:00 waktu server GMT+2)
    boundary = now.replace(hour=22, minute=0, second=0, microsecond=0)
    if boundary > now:
        boundary -= timedelta(days=1)
    before = h1[h1.index < boundary]
    prev_close = float(before["close"].iloc[-1]) if len(before) else float(d1["close"].iloc[-2])
    since = bias_since(result["bias"], now.isoformat(timespec="minutes"))
    atr_d1 = float(tech.get("levels", {}).get("atr_d1") or 20)
    zones = {}
    for side, pick in (("support", [x for x in ladder if x["price"] < price][:1]),
                       ("resistance", [x for x in ladder if x["price"] > price][-1:])):
        if pick:
            try:
                zones[side] = zone_info(pick[0], price, h1, ladder, atr_d1)
            except Exception as e:  # noqa: BLE001
                print("[zone] gagal:", e, file=sys.stderr)
    h4 = h1.resample("4h", origin="epoch").agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
    try:
        trends = trend_matrix({"M30": m30, "H1": h1, "H4": h4, "D1": d1})
    except Exception as e:  # noqa: BLE001
        print("[trend] gagal:", e, file=sys.stderr)
        trends = []
    rng24, vol = expected_range(price, atr_d1), volatility(d1, price)
    status = {
        "next_update": next_update(now),
        "price_source": price_src,
        "failed": [FNAME[k] for k, f in factors.items() if f.get("score") is None],
        "news_method": news.get("method", ""),
        "manual_run": MANUAL,
    }
    prev_bias = None
    hp = os.path.join(DATA, "history.csv")
    if os.path.exists(hp):
        with open(hp) as f:
            prev = list(csv.DictReader(f))
        prev_bias = prev[-1]["bias"] if prev else None
    acc = update_history({"ts": now.isoformat(timespec="minutes"), "session": session, "price": round(price, 2),
                          "score": result["score"], "bias": result["bias"],
                          "news_fb": (round(news["score"], 2) if news.get("score") is not None
                                      and news.get("method", "").startswith("FinBERT") else ""),
                          "news_kw": news.get("score_kw", ""),
                          "atr_d1": tech.get("levels", {}).get("atr_d1", ""),
                          **{f"f_{k}": ("" if factors[k].get("score") is None else round(factors[k]["score"], 3))
                             for k in FACTOR_KEYS},
                          "range_low": rng24["low"], "range_high": rng24["high"]})

    events = econ_calendar.upcoming(now)
    if len(events) < 3:
        status["failed"].append("Kalender (isi jadwal tahun baru)")
    out = {
        "generated_at": now.isoformat(timespec="minutes"),
        "session": session,
        "symbol": "XAUUSD",
        "price_source": price_src,
        "price": round(price, 2),
        "range_24h": rng24,
        "volatility": vol,
        "backtest": BACKTEST,
        **result,
        "prev_close": round(prev_close, 2),
        "change_pct": round((price / prev_close - 1) * 100, 2),
        "strength": strength_label(result["score"]),
        "bias_since": since,
        "summary": summary_text(result["bias"], factors),
        "zones": zones,
        "trends": trends,
        "status": status,
        "events": events,
        "weights": WEIGHTS,
        "factors": {k: {kk: (round(vv, 2) if kk == "score" and vv is not None else vv) for kk, vv in v.items()
                        if kk not in ("headlines", "levels", "range_compressed")} for k, v in factors.items()},
        "headlines": news.get("headlines", {}),
        "levels": tech.get("levels", {}),
        "ladder": ladder,
        "accuracy": acc,
        "demo": False,
    }
    with open(os.path.join(DATA, "latest.json"), "w") as f:
        json.dump(out, f, indent=2, default=str)
    print(json.dumps({k: out[k] for k in ("session", "price", "score", "bias", "confidence", "coverage")}))
    send_telegram(telegram_text(out, prev_bias))


if __name__ == "__main__":
    main()

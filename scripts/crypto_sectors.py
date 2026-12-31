"""Peringkat volume per sektor crypto.

- Isi sektor: kategori CoinGecko, disegarkan seminggu sekali (sector_map.json) karena API gratisnya dibatasi.
- Volume & harga 24 jam: CoinGecko (semua bursa).
- "Bertambah": volume 24 jam di Binance dibanding rata-rata 30 hari sebelumnya, hanya koin yang ada di Binance.
- Satu koin hanya masuk satu sektor, supaya volume tidak dihitung dua kali.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from update import BROWSER_UA, _get

import requests

CG = "https://api.coingecko.com/api/v3/coins/markets?vs_currency=usd&price_change_percentage=24h,7d&"
# urutan = prioritas: koin yang ada di beberapa kategori masuk ke yang pertama cocok
SECTORS = [
    ("meme-token", "Meme"),
    ("privacy-coins", "Privacy"),
    ("centralized-exchange-token-cex", "Token bursa"),
    ("layer-2", "Layer 2"),
    ("gaming", "Gaming"),
    ("oracle", "Oracle"),
    ("depin", "DePIN & storage"),
    ("artificial-intelligence", "AI"),
    ("decentralized-perpetuals", "DEX perpetual"),
    ("rwa-protocol", "RWA"),  # hanya token protokol; saham/obligasi tokenisasi bukan minat ke sektor
    ("decentralized-finance-defi", "DeFi"),
    ("layer-1", "Layer 1 (altcoin)"),
]
MAJORS = "BTC & ETH"
PIN = {"bitcoin": MAJORS, "ethereum": MAJORS, "binancecoin": "Token bursa", "chainlink": "Oracle",
       "bittensor": "AI", "arkham": "AI", "render-token": "AI",
       **{k: "Layer 1 (altcoin)" for k in ("solana", "ripple", "near", "cardano", "tron", "avalanche-2", "sui", "stellar",
                                            "internet-computer", "hedera-hashgraph", "litecoin", "bitcoin-cash", "aptos", "polkadot", "algorand")}}
SKIP = re.compile(r"\b(wrapped|staked|bridged|restaked|usd|dollar|stablecoin|liquid staking|treasury|tether|dai)\b", re.I)
PAUSE = 13  # detik antar panggilan CoinGecko (gratis: ±5 per menit)


def cg(query: str) -> list[dict]:
    for wait in (0, 62, 62):
        time.sleep(wait)
        r = requests.get(CG + query, headers=BROWSER_UA, timeout=30)
        if r.status_code != 429:
            r.raise_for_status()
            return r.json()
    raise RuntimeError("CoinGecko membatasi (429)")


def is_real(c: dict) -> bool:
    """Buang stablecoin, token bungkusan/staking (volumenya bukan minat ke sektor)."""
    px, chg = c.get("current_price") or 0, abs(c.get("price_change_percentage_24h") or 0)
    return px > 0 and not SKIP.search(c["name"]) and "usd" not in c["symbol"].lower() and not (0.97 < px < 1.03 and chg < 0.3)


def assign(raw: dict[str, list[str]]) -> dict[str, str]:
    """{sektor: [id koin]} -> {id koin: sektor}, satu sektor per koin."""
    out = {}
    for _, name in SECTORS:
        for cid in raw.get(name, []):
            out.setdefault(cid, name)
    out.update(PIN)
    return out


def fresh(old: dict, now: datetime) -> bool:
    """Peta masih baru dan berisi persis kategori yang dipakai sekarang."""
    return (now - datetime.fromisoformat(old["updated"]) < timedelta(days=7)
            and old.get("cats") == [c for c, _ in SECTORS])


def membership(path: str, now: datetime) -> dict[str, str]:
    old = {}
    if os.path.exists(path):
        with open(path) as f:
            old = json.load(f)
        if fresh(old, now):
            return assign(old["raw"])
    raw = dict(old.get("raw", {}))
    fails = 0
    for i, (cid, name) in enumerate(SECTORS):
        if i:
            time.sleep(PAUSE)
        try:
            raw[name] = [c["id"] for c in cg(f"category={cid}&order=volume_desc&per_page=40&page=1") if is_real(c)]
        except Exception as e:  # noqa: BLE001
            fails += 1
            print("[sektor] kategori gagal:", cid, type(e).__name__, str(e)[:80], file=sys.stderr)
    if len(raw) < len(SECTORS):
        raise RuntimeError(f"baru {len(raw)}/{len(SECTORS)} kategori terambil")
    if not fails:  # kalau ada yang gagal, coba lagi di run berikutnya
        with open(path, "w") as f:
            json.dump({"updated": now.isoformat(timespec="minutes"), "cats": [c for c, _ in SECTORS], "raw": raw}, f, indent=1)
    time.sleep(PAUSE)
    return assign(raw)


def binance_volumes(coins: list[dict]) -> dict[str, tuple[float, float]]:
    """{id: (volume 24 jam, rata-rata harian 30 hari sebelumnya)} dalam USDT."""
    tick = {t["symbol"]: t for t in _get("https://data-api.binance.vision/api/v3/ticker/24hr?type=MINI").json()}

    def one(c):
        s = c["symbol"].upper() + "USDT"
        t = tick.get(s)
        # simbol sama belum tentu koin sama: cocokkan juga harganya
        if not t or not s.isascii() or not s.isalnum() or abs(float(t["lastPrice"]) / c["current_price"] - 1) > 0.05:
            return None
        try:
            k = _get(f"https://data-api.binance.vision/api/v3/klines?symbol={s}&interval=1d&limit=32").json()[:-2]
        except Exception:  # noqa: BLE001
            return None
        return (c["id"], (float(t["quoteVolume"]), sum(float(x[7]) for x in k) / len(k))) if len(k) >= 20 else None

    with ThreadPoolExecutor(8) as ex:
        return dict(x for x in ex.map(one, coins) if x)


def weighted(cs: list[dict], key: str) -> float | None:
    """Rata-rata perubahan harga, dibobot kapitalisasi."""
    cap = sum(c["mcap"] for c in cs)
    return round(sum(c[key] * c["mcap"] for c in cs) / cap, 2) if cap else None


def label(sectors: list[dict], btc_24h: float, market_ratio: float | None) -> list[dict]:
    """Status sektor = kuat/lemah terhadap BTC x volume di atas/di bawah kebiasaannya (relatif ke seluruh pasar)."""
    for s in sectors:
        s["vs_btc"] = round(s["change_24h"] - btc_24h, 2) if s["change_24h"] is not None else None
        # dibagi rasio pasar: di hari libur semua volume turun, yang dicari sektor yang porsinya membesar
        s["rel_ratio"] = round(s["ratio"] / market_ratio, 2) if s["ratio"] and market_ratio else None
        if s["name"] == MAJORS or s["vs_btc"] is None or s["rel_ratio"] is None:
            s["state"] = None
        else:
            busy = s["rel_ratio"] >= 1.1
            # kalau tanpa satu koin sektor ini tidak ramai lagi, sebut koinnya: itu bukan rotasi sektor
            ex = s["ratio_ex"]
            s["driver"] = s["spike"] if busy and (ex is None or ex / market_ratio < 1.1) else None
            up = s["change_24h"] > 0
            if s["vs_btc"] > 0:
                s["state"] = "tahan" if not up else "masuk" if busy else "rapuh"
            else:
                s["state"] = "sepi" if not busy else "tinggal" if up else "jual"
    return sectors


def aggregate(coins: list[dict], where: dict[str, str], bn: dict[str, tuple[float, float]]) -> list[dict]:
    groups: dict[str, list[dict]] = {}
    for c in coins:
        vol, cap = c.get("total_volume") or 0, c.get("market_cap") or 0
        if c["id"] not in where or vol < 1e6 or not is_real(c):
            continue
        now_v, avg = bn.get(c["id"], (0, 0))
        groups.setdefault(where[c["id"]], []).append({
            "id": c["id"], "symbol": c["symbol"].upper(), "name": c["name"], "price": c["current_price"], "volume": round(vol),
            "mcap": round(cap), "change_24h": round(c.get("price_change_percentage_24h") or 0, 2),
            "change_7d": round(c.get("price_change_percentage_7d_in_currency") or 0, 2),
            "ratio": round(now_v / avg, 2) if avg else None,
            "odd": bool(cap and vol > 3 * cap),  # volume > 3x kapitalisasi: kemungkinan volume semu
            "_n": now_v, "_a": avg})
    out = []
    for name, cs in groups.items():
        cs.sort(key=lambda c: -c["volume"])
        good = [c for c in cs if not c["odd"]]
        tot = sum(c["volume"] for c in good)
        if not tot:
            continue
        avg = sum(c["_a"] for c in good)
        spike = max(good, key=lambda c: c["_n"] - c["_a"])  # koin dengan lonjakan volume terbesar
        rest = avg - spike["_a"]
        out.append({
            "name": name, "volume": tot, "ratio": round(sum(c["_n"] for c in good) / avg, 2) if avg else None,
            "change_24h": weighted(good, "change_24h"), "change_7d": weighted(good, "change_7d"),
            "up": sum(c["change_24h"] > 0 for c in good), "n": len(good),
            "top_share": round(good[0]["volume"] / tot * 100), "top": good[0]["symbol"],
            "spike": spike["symbol"], "ratio_ex": round((sum(c["_n"] for c in good) - spike["_n"]) / rest, 2) if rest > 0 else None,
            "ratio_cover": round(sum(c["volume"] for c in good if c["_a"]) / tot * 100),
            "coins": [{k: v for k, v in c.items() if k[0] != "_"} for c in cs[:25]]})
    return sorted(out, key=lambda s: -s["volume"])


def build(map_path: str, now: datetime) -> dict:
    where = membership(map_path, now)
    ids, coins = sorted(where), []
    for i in range(0, len(ids), 200):
        if i:
            time.sleep(PAUSE)
        coins += cg(f"ids={','.join(ids[i:i + 200])}&order=volume_desc&per_page=250&page=1")
    real = [c for c in coins if is_real(c) and (c.get("total_volume") or 0) >= 1e6]
    bn = binance_volumes(real)
    lst = aggregate(coins, where, bn)
    if len(lst) < 5:
        raise RuntimeError("sektor terlalu sedikit")
    a = sum(v[1] for v in bn.values())
    ratio = round(sum(v[0] for v in bn.values()) / a, 2) if a else None
    btc = next(c for c in coins if c["id"] == "bitcoin")["price_change_percentage_24h"] or 0
    return {"updated": now.isoformat(timespec="minutes"), "market_ratio": ratio, "btc_24h": round(btc, 2), "list": label(lst, btc, ratio)}

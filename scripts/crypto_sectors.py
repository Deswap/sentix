"""Peringkat volume per sektor crypto.

- Isi sektor: kategori CoinGecko, disegarkan seminggu sekali (sector_map.json) karena API gratisnya dibatasi.
- Volume & harga 24 jam: CoinGecko (semua bursa).
- "Bertambah": volume 24 jam di Binance dibanding rata-rata 30 hari sebelumnya, hanya koin yang ada di Binance.
- Aliran 7 hari: porsi volume Binance tiap sektor dan harga koin tengahnya, per minggu ke belakang. Dicatat harian di rotation.csv.
- Satu koin hanya masuk satu sektor, supaya volume tidak dihitung dua kali.
"""
from __future__ import annotations

import csv
import json
import math
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from statistics import median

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
WEEKS = 5  # jumlah jendela 7 hari di jejak aliran
DAYS = 7 * WEEKS + 30 + 2  # candle harian yang dibutuhkan: jejak + 30 hari pembanding + hari ini
ROT_COLS = ["date", "sector", "share", "shift", "rel", "vs_btc", "ret_1d", "n", "state"]
FORWARD_FROM = "2027-01-01"  # hari pertama forward test; pola yang diuji dikunci di backtest.json (rotation.candidates)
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


def binance_volumes(coins: list[dict]) -> tuple[dict[str, tuple[float, float]], dict[str, dict]]:
    """({id: (volume 24 jam, rata-rata harian 30 hari sebelumnya)}, {id: {tanggal: (harga tutup, volume)}}) dalam USDT."""
    tick = {t["symbol"]: t for t in _get("https://data-api.binance.vision/api/v3/ticker/24hr?type=MINI").json()}

    def one(c):
        s = c["symbol"].upper() + "USDT"
        t = tick.get(s)
        # simbol sama belum tentu koin sama: cocokkan juga harganya
        if not t or not s.isascii() or not s.isalnum() or abs(float(t["lastPrice"]) / c["current_price"] - 1) > 0.05:
            return None
        try:
            k = _get(f"https://data-api.binance.vision/api/v3/klines?symbol={s}&interval=1d&limit={DAYS}").json()
        except Exception:  # noqa: BLE001
            return None
        prior = k[-32:-2]
        if len(prior) < 20:
            return None
        days = {datetime.fromtimestamp(x[0] / 1000, timezone.utc).date(): (float(x[4]), float(x[7])) for x in k[:-1]}  # hari ini belum tutup
        return c["id"], (float(t["quoteVolume"]), sum(float(x[7]) for x in prior) / len(prior)), days

    with ThreadPoolExecutor(8) as ex:
        got = [x for x in ex.map(one, coins) if x]
    return {i: v for i, v, _ in got}, {i: d for i, _, d in got}


def flow_state(rel: float, vs: float) -> str | None:
    """Arah aliran = porsi volume membesar/mengecil x harga koin tengah terhadap BTC. Ambang sama dengan uji historisnya."""
    if rel >= 1.1:
        return "masuk" if vs > 0 else "jual"
    return "keluar" if rel <= 0.9 and vs < 0 else None


def flow(days: dict[str, dict], where: dict[str, str], end) -> dict[str, dict]:
    """Aliran per sektor untuk 7 hari yang berakhir di `end`, dibanding 30 hari sebelum jendela itu."""
    win = [end - timedelta(days=i) for i in range(7)]
    prior = [end - timedelta(days=i) for i in range(7, 37)]
    g: dict[str, list] = {}
    for cid, d in days.items():
        old = [d[t][1] for t in prior if t in d]
        if cid in where and len(old) >= 20 and all(t in d for t in win + prior[:1]):  # koin baru listing tidak dianggap aliran
            g.setdefault(where[cid], []).append((cid, sum(d[t][1] for t in win) / 7, sum(old) / len(old), (d[end][0] / d[prior[0]][0] - 1) * 100))
    now_all, old_all = (sum(c[i] for cs in g.values() for c in cs) for i in (1, 2))
    btc = next((c[3] for c in g.get(MAJORS, []) if c[0] == "bitcoin"), None)
    if btc is None or not old_all or not now_all:
        return {}
    out = {}
    for name, cs in g.items():
        now_s, old_s = sum(c[1] for c in cs) / now_all, sum(c[2] for c in cs) / old_all
        vs = median(c[3] for c in cs) - btc
        yday = end - timedelta(days=1)
        day = [days[c[0]][end][0] / days[c[0]][yday][0] - 1 for c in cs]
        out[name] = {"share": round(now_s * 100, 2), "shift": round((now_s - old_s) * 100, 2), "rel": round(now_s / old_s, 2),
                     "vs_btc": round(vs, 2), "ret_1d": round(sum(day) / len(day) * 100, 3), "n": len(cs), "state": None if name == MAJORS else flow_state(now_s / old_s, vs)}
    return out


def rotation(days: dict[str, dict], where: dict[str, str]) -> dict | None:
    """Jejak aliran: WEEKS jendela 7 hari, terlama dulu."""
    if not days.get("bitcoin"):
        return None
    last = max(days["bitcoin"])
    weeks = [(last - timedelta(days=7 * i), flow(days, where, last - timedelta(days=7 * i))) for i in reversed(range(WEEKS))]
    if not weeks[-1][1]:
        return None
    return {"weeks": [{"from": (e - timedelta(days=6)).isoformat(), "to": e.isoformat(), "sectors": f} for e, f in weeks if f]}


def log_rotation(path: str, days: dict[str, dict], where: dict[str, str]) -> list[dict]:
    """Satu baris per sektor per hari sejak FORWARD_FROM, dengan isi sektor yang berlaku saat dicatat. Hari yang terlewat diisi."""
    rows = []
    if os.path.exists(path):
        with open(path) as f:
            rows = list(csv.DictReader(f))
    have, last = {r["date"] for r in rows}, max(days["bitcoin"])
    for i in reversed(range(20)):
        d = last - timedelta(days=i)
        if d.isoformat() >= FORWARD_FROM and d.isoformat() not in have:
            rows += [{"date": d.isoformat(), "sector": k, **{c: v[c] for c in ROT_COLS[2:-1]}, "state": v["state"] or ""}
                     for k, v in sorted(flow(days, where, d).items())]
    rows.sort(key=lambda r: (r["date"], r["sector"]))
    if rows:
        with open(path, "w", newline="") as f:
            wr = csv.DictWriter(f, fieldnames=ROT_COLS)
            wr.writeheader()
            wr.writerows(rows)
    return rows


def forward(rows: list[dict], pairs: list[dict]) -> dict:
    """Pola A -> B yang dikunci: dari hari A 'masuk', seberapa sering B mengalahkan rata-rata sektor h hari kemudian."""
    ret: dict[str, dict[str, float]] = {}
    state = {}
    for r in rows:
        if r["sector"] != MAJORS:
            state[r["date"], r["sector"]] = r["state"]
            day = ret.setdefault(r["date"], {})
            if int(r["n"]) >= 3:  # sama dengan uji historis: sektor berisi < 3 koin tidak ikut rata-rata
                day[r["sector"]] = float(r["ret_1d"]) / 100
    out = []
    for p in pairs:
        n = hit = 0
        for d in ret:
            if state.get((d, p["a"])) != "masuk":
                continue
            nxt = [(date.fromisoformat(d) + timedelta(days=i)).isoformat() for i in range(1, p["h"] + 1)]
            if any(p["b"] not in ret.get(x, {}) for x in nxt):  # belum selesai
                continue
            tot = {k: math.prod(1 + ret[x][k] for x in nxt) for k in ret[nxt[0]] if all(k in ret[x] for x in nxt)}
            n += 1
            hit += tot[p["b"]] > sum(tot.values()) / len(tot)
        out.append({"a": p["a"], "b": p["b"], "h": p["h"], "n": n, "hit": hit})
    return {"from": FORWARD_FROM, "days": len(ret), "pairs": out}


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


def is_odd(vol: float, cap: float) -> bool:
    return bool(cap and vol > 3 * cap)  # volume > 3x kapitalisasi: kemungkinan volume semu


def odd(coins: list[dict]) -> set[str]:
    return {c["id"] for c in coins if is_odd(c.get("total_volume") or 0, c.get("market_cap") or 0)}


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
            "odd": is_odd(vol, cap),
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
    bn, days = binance_volumes(real)
    lst = aggregate(coins, where, bn)
    if len(lst) < 5:
        raise RuntimeError("sektor terlalu sedikit")
    a = sum(v[1] for v in bn.values())
    ratio = round(sum(v[0] for v in bn.values()) / a, 2) if a else None
    btc = next(c for c in coins if c["id"] == "bitcoin")["price_change_percentage_24h"] or 0
    rot = None
    try:
        base = os.path.dirname(map_path)
        skip = odd(coins)
        days = {i: d for i, d in days.items() if i not in skip}
        rot = rotation(days, where)
        if rot:
            rows = log_rotation(os.path.join(base, "rotation.csv"), days, where)
            with open(os.path.join(base, "backtest.json")) as f:
                rot["forward"] = forward(rows, json.load(f)["rotation"]["candidates"])
    except Exception as e:  # noqa: BLE001  # peringkat sektor tetap tampil walau jejaknya gagal
        print("[sektor] rotasi gagal:", type(e).__name__, str(e)[:200], file=sys.stderr)
    return {"updated": now.isoformat(timespec="minutes"), "rotation": rot, "market_ratio": ratio, "btc_24h": round(btc, 2), "list": label(lst, btc, ratio)}

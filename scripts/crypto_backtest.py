"""Uji historis bagian skor yang datanya tersedia (teknikal + funding) dan kisaran & besar gerak 24 jam.

Memakai fungsi yang sama dengan versi live. Arus ETF, berita, Nasdaq dan DXY TIDAK ikut diuji.
Jalankan: python scripts/crypto_backtest.py FOLDER   (FOLDER berisi zip klines 1h & fundingRate dari data.binance.vision)
Menulis crypto/data/backtest.json.
"""
import glob
import json
import os
import sys
from concurrent.futures import ProcessPoolExecutor

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import crypto  # noqa: E402
import update as xau  # noqa: E402

START, SPLIT = pd.Timestamp("2022-08-01", tz="UTC"), pd.Timestamp("2025-01-01", tz="UTC")


def load(folder, pair):
    fs = sorted(glob.glob(f"{folder}/{pair}-1h-*.zip"))
    k = pd.concat([pd.read_csv(f, header=None, usecols=range(5)) for f in fs]).astype(float)
    t = k[0].where(k[0] < 1e14, k[0] / 1000)  # sejak 2025 stempel waktunya mikrodetik
    k = k.set_index(pd.to_datetime(t, unit="ms", utc=True)).drop(columns=0).sort_index()
    k.columns = ["open", "high", "low", "close"]
    f = pd.concat([pd.read_csv(x) for x in glob.glob(f"{folder}/{pair}-fundingRate-*.zip")])
    fr = pd.Series(f["last_funding_rate"].values, index=pd.to_datetime(f["calc_time"], unit="ms", utc=True)).sort_index()
    return k[~k.index.duplicated()], fr


def run(args):
    folder, coin = args
    k, fr = load(folder, crypto.COINS[coin]["pair"])
    d_all = k.resample("1D").agg({"open": "first", "high": "max", "low": "min", "close": "last"})
    rows = []
    for t in k.index[(k.index >= START) & k.index.hour.isin([0, 7, 13])]:
        nxt, day = pd.Timestamp(crypto.next_session_start(t.to_pydatetime())), t + pd.Timedelta("24h")
        rates = fr[fr.index < t].iloc[-9:]
        if nxt not in k.index or day not in k.index or t - rates.index[-1] > pd.Timedelta("2D"):
            continue
        i = k.index.get_loc(t)
        h1 = k.iloc[max(0, i - 999): i]  # hanya candle yang sudah tutup
        today = k[(k.index >= t.normalize()) & (k.index < t)]
        d1 = d_all[d_all.index < t.normalize()].iloc[-729:]
        if len(today):
            d1 = pd.concat([d1, pd.DataFrame({"open": today.open.iloc[0], "high": today.high.max(), "low": today.low.min(),
                                              "close": today.close.iloc[-1]}, index=[t.normalize()])])
        f = {"technical": xau.f_technical(d1, h1), "funding": crypto.f_funding(list(rates))}
        move = crypto.expected_move(h1, t.to_pydatetime())
        p, nx = k.open[t], k.iloc[i: i + 24]
        rows.append((t, crypto.combine(f, crypto.WEIGHTS)["bias"], k.open[nxt] / p - 1, abs(k.open[day] / p - 1) / move,
                     crypto.activity(d1, move, t.to_pydatetime())["label"], (nx.high.max() - nx.low.min()) / p * 100))
    return coin, pd.DataFrame(rows, columns=["t", "bias", "ret", "z", "act", "hl"])


if __name__ == "__main__":
    with ProcessPoolExecutor() as ex:
        res = dict(ex.map(run, [(sys.argv[1], c) for c in crypto.COINS]))
    k80 = pd.concat([d[d.t < SPLIT].z for d in res.values()]).quantile(0.8)
    print("k (80%, periode latih):", round(k80, 3), "| dipakai:", crypto.RANGE_K)
    out = {"from": str(START.date()), "tested": ["technical", "funding"], "coins": {}}
    for c, d in res.items():
        s = d[d.bias != "SIDEWAYS"]
        ok = (s.ret > 0) == (s.bias == "BULLISH")
        test = d[d.t >= SPLIT]
        out["to"] = str(d.t.max().date())
        out["coins"][c] = {"n": len(s), "hit_rate": round(float(ok.mean()) * 100, 1), "hit_2025": round(ok[s.t >= SPLIT].mean() * 100, 1),
                           "avg_ret": round((s.ret * s.bias.map({"BULLISH": 1, "BEARISH": -1})).mean() * 100, 3),
                           "range_rate": round((test.z <= crypto.RANGE_K).mean() * 100, 1), "range_n": len(test),
                           # jarak high-low sebenarnya (median, %) menurut label perkiraan, data 2025 ke atas
                           "activity": {a: {"n": len(g), "hl": round(g.hl.median(), 2)} for a, g in test.groupby("act")}}
        print(c, out["coins"][c], "selalu bullish benar:", round((d.ret > 0).mean() * 100, 1))
        wk = test.t.dt.dayofweek.isin([5, 6])
        print("   kisaran akhir pekan / hari kerja:", [round((x.z <= crypto.RANGE_K).mean() * 100, 1) for x in (test[wk], test[~wk])])
    path = os.path.join(crypto.DATA, "backtest.json")
    if os.path.exists(path):
        with open(path) as f:
            old = json.load(f)
        out.update({k: old[k] for k in ("indicators", "etf") if k in old})  # hasil uji lain, diisi terpisah
    with open(path, "w") as f:
        json.dump(out, f, indent=1)

"""Jalankan: python tests/test_update.py"""
import csv
import os
import shutil
import sys
import tempfile
from datetime import datetime, timezone

import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import econ_calendar as cal  # noqa: E402
import update as u  # noqa: E402


def bars(n=40):
    ix = pd.date_range("2026-11-01", periods=n, freq="1D", tz="UTC")
    c = pd.Series([3500.0 + (i % 5) * 10 for i in range(n)], index=ix)
    return pd.DataFrame({"open": c - 5, "high": c + 40, "low": c - 40, "close": c})


def test_clean_bars():
    good = bars()
    assert u.clean_bars(good).equals(good)
    for pos in (-1, 20):
        bad = good.copy()
        bad.iloc[pos, bad.columns.get_loc("low")] = 0.0
        bad.iloc[pos, bad.columns.get_loc("open")] = 0.0
        assert u.atr(bad).iloc[-1] > 1.2 * u.atr(good).iloc[-1]
        assert abs(u.atr(u.clean_bars(bad)).iloc[-1] - u.atr(good).iloc[-1]) < 5
    bad = good.copy()
    bad.iloc[10] = 0.0
    assert len(u.clean_bars(bad)) == len(good) - 1


def test_market_closed():
    h1 = pd.DataFrame({"close": [1.0]}, index=pd.to_datetime(["2026-12-24T18:00Z"]))
    assert u.market_closed(h1, datetime(2026, 12, 25, 0, 6, tzinfo=timezone.utc))
    h1.index = pd.to_datetime(["2026-12-27T23:00Z"])  # buka lagi Minggu malam UTC
    assert not u.market_closed(h1, datetime(2026, 12, 28, 0, 6, tzinfo=timezone.utc))


def test_history():
    old = u.DATA, u.MANUAL
    u.DATA, u.MANUAL = tempfile.mkdtemp(), False
    try:
        base = {"score": -20, "bias": "BEARISH"}
        data = [("a", 3644.37, 97), ("b", 3636.39, 97), ("c", 3636.39, 97), ("d", 3636.39, 97),
                ("e", 3519.86, 342.15), ("f", 3568.7, 337.57), ("g", 3552.38, 91)]
        for ts, p, atr in data:
            acc = u.update_history({**base, "ts": ts, "session": "x", "price": p, "atr_d1": atr})
        with open(os.path.join(u.DATA, "history.csv")) as f:
            rows = {r["ts"]: r for r in csv.DictReader(f)}
        assert acc["n"] == 3  # b, c, d = pasar libur; g belum selesai
        assert rows["e"]["realized"] == "BULLISH" and rows["f"]["realized"] == "SIDEWAYS"
    finally:
        shutil.rmtree(u.DATA)
        u.DATA, u.MANUAL = old


def test_range():
    r = u.expected_range(3500, 100)
    assert (r["low"], r["high"]) == (3412, 3588)
    assert u.volatility(bars(), 3500)["label"] in ("Tenang", "Normal", "Ramai")
    s3 = ["Asia", "London", "New York"]
    mk = lambda i, p: {"session": s3[i % 3], "price": p, "next_price": "", "range_low": p - 88, "range_high": p + 88}
    rows = [mk(i, p) for i, p in enumerate([3500, 3510, 3520, 3560, 3700, 3530])]
    u.settle_ranges(rows)
    assert [r.get("in_range") for r in rows] == [1, 0, 1, None, None, None]
    gap = [mk(i, 3500 + i) for i in (0, 1, 3, 4)]  # sesi New York bolong
    u.settle_ranges(gap)
    assert "price_24h" not in gap[0]


def test_calendar():
    ev = cal.upcoming(datetime(2026, 12, 31, tzinfo=timezone.utc))
    assert [e["name"] for e in ev[:3]] == ["NFP", "CPI", "FOMC"]
    assert ev[0]["ts"] == "2027-01-08T13:30+00:00"  # 08.30 New York, musim dingin
    assert cal.upcoming(datetime(2027, 7, 10, tzinfo=timezone.utc))[0]["ts"] == "2027-07-14T12:30+00:00"  # musim panas
    assert cal.upcoming(datetime(2028, 1, 1, tzinfo=timezone.utc)) == []


if __name__ == "__main__":
    for k, f in list(globals().items()):
        if k.startswith("test_"):
            f()
            print("ok", k)

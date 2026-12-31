"""Jalankan: python tests/test_crypto.py"""
import os
import sys
from datetime import datetime, timezone

import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import crypto as c  # noqa: E402
import crypto_calendar as cal  # noqa: E402
import crypto_sectors as s  # noqa: E402

T = lambda d, h, m=0: datetime(2026, 12, d, h, m, tzinfo=timezone.utc)


def test_parse_flow():
    assert [c.parse_flow(x) for x in ("(36.4)", "1,234.5", "0.0", "-", "nan", "")] == [-36.4, 1234.5, 0.0, None, None, None]


def test_session_and_weekend():
    assert c.next_session_start(T(30, 0, 5)) == T(30, 7) and c.next_session_start(T(30, 23)) == T(31, 0)
    assert c.weights_for(T(26, 1))["etf"] == 10 and c.weights_for(T(28, 1))["etf"] == 20  # Sabtu vs Senin


def test_combine_redistributes_missing():
    f = {"technical": {"score": 1.0}, "etf": {"score": None}, "funding": {"score": -1.0}}
    r = c.combine(f, c.WEIGHTS)
    assert r["score"] == 50.0 and r["bias"] == "BULLISH" and r["coverage"] == "2/3 faktor"


def test_settle():
    ix = pd.date_range(T(29, 0), T(31, 0), freq="1h")
    h1 = pd.DataFrame({"open": [100 + i for i in range(len(ix))]}, index=ix)
    row = {"ts": T(30, 0, 7).isoformat(), "coin": "BTC", "price": "124", "bias": "BULLISH", "atr_d1": "8", "range_low": "110", "range_high": "130"}
    late = {**row, "ts": T(30, 21).isoformat()}
    c.settle([row, late], "BTC", h1, T(31, 0, 5))
    assert row["next_price"] == 131 and row["hit"] == 1 and row["price_24h"] == 148 and row["in_range"] == 0
    assert late["next_price"] == 148 and "price_24h" not in late  # 24 jamnya belum lewat


def test_with_moves():
    ix = pd.date_range(T(30, 0), T(30, 2), freq="30min")
    k = pd.DataFrame({"open": [100, 200, 300, 400, 500], "close": [200, 300, 400, 500, 550]}, index=ix)
    ts = lambda t: {"ts": t.isoformat()}
    out = c.with_moves([ts(T(30, 0, 45)), ts(T(30, 2, 10)), ts(T(29, 0))], k)
    assert [x["move"] for x in out] == [175.0, 10.0, None]  # candle 00:30, candle berjalan, sebelum data


def test_official():
    item = lambda t, d, l="https://x.gov/a": f"<item><title>{t}</title><link>{l}</link><pubDate>{d}</pubDate></item>"
    xml = "<rss><channel>" + item("SEC sues crypto firm", "Wed, 30 Dec 2026 10:00:00 -0500") + item("SEC names director", "Wed, 30 Dec 2026 10:00:00 -0500") \
        + item("Old bitcoin case", "Mon, 05 Oct 2026 10:00:00 -0400") + "</channel></rss>"

    class R:
        content = xml.encode()
        raise_for_status = staticmethod(lambda: None)

    real, c.requests.get = c.requests.get, lambda url, **k: R
    feeds, c.OFFICIAL = c.OFFICIAL, [f for f in c.OFFICIAL if f[1] == "SEC"]
    try:
        out = c.fetch_official(T(31, 0))
    finally:
        c.requests.get, c.OFFICIAL = real, feeds
    assert [(x["title"], x["ts"]) for x in out] == [("SEC sues crypto firm", "2026-12-30T15:00:00+00:00")]


def test_expected_move():
    ix = pd.date_range("2026-11-01", periods=1000, freq="1h", tz="UTC")
    h1 = pd.DataFrame({"close": [100 + i % 2 for i in range(1000)]}, index=ix)
    sat, wed = datetime(2026, 12, 5, tzinfo=timezone.utc), datetime(2026, 12, 9, tzinfo=timezone.utc)
    m_sat, m_wed = c.expected_move(h1, sat), c.expected_move(h1, wed)
    assert 0 < m_sat < m_wed  # akhir pekan lebih sepi
    spike = h1.copy()
    spike.loc[pd.Timestamp(wed), "close"] = 500  # candle yang belum tutup tidak boleh ikut
    assert c.expected_move(spike, wed) == m_wed
    d1 = pd.DataFrame({"open": 100.0, "high": 104.0, "low": 100.0}, index=pd.date_range("2026-08-01", "2026-12-09", tz="UTC"))
    assert [c.activity(d1, m, wed)["label"] for m in (0.03, 0.05)] == ["Tenang", "Ramai"]
    r = c.expected_range(100, 0.05, 0.8)
    assert (r["low"], r["high"], r["pct"]) == (96.0, 104.0, 4.0)


def test_calendar():
    ev = cal.upcoming(T(31, 0))
    assert [e["name"] for e in ev[:3]] == ["NFP", "CPI", "FOMC"]
    assert ev[0]["ts"] == "2027-01-08T13:30+00:00"  # 08.30 New York, musim dingin
    assert cal.upcoming(datetime(2027, 7, 10, tzinfo=timezone.utc))[0]["ts"] == "2027-07-14T12:30+00:00"  # musim panas
    assert cal.upcoming(datetime(2028, 1, 1, tzinfo=timezone.utc)) == []


def coin(i, sym, vol, cap, chg, name=None):
    return {"id": i, "symbol": sym, "name": name or i, "current_price": 5.0, "total_volume": vol, "market_cap": cap,
            "price_change_percentage_24h": chg, "price_change_percentage_7d_in_currency": 0}


def test_telegram_order():
    coin = {"price": 50000, "change_24h": 1.0, "bias": "BEARISH", "score": -20.0, "range_24h": {"low": 48000, "high": 52000},
            "activity": {"label": "Ramai", "pct": 4.9}}
    t = c.telegram_text({"session": "Asia", "coins": {"BTC": coin}}, {"BTC": "SIDEWAYS"})
    assert t.index("Berpotensi ramai") < t.index("48.000") < t.index("condong bearish") < t.index("tadinya belum ada arah")
    assert "tadinya" not in c.telegram_text({"session": "Asia", "coins": {"BTC": coin}}, {"BTC": "BEARISH"})


def test_sector_lines():
    mk = lambda name, state, rel, driver=None: {"name": name, "state": state, "rel_ratio": rel, "vs_btc": 1.0, "driver": driver}
    t = "\n".join(c.sector_lines([mk("A", "jual", 1.2), mk("B", "masuk", 1.6, "XYZ"), mk("C", "sepi", 0.9), mk("D", None, None)]))
    assert t.index("B: volume") < t.index("A: volume") and "karena XYZ saja" in t and "C: volume" not in t
    assert "besok:</b> B\n" in t + "\n"
    assert "Belum ada sektor" in "\n".join(c.sector_lines([mk("C", "sepi", 0.9)]))
    assert "Belum ada sektor" in "\n".join(c.sector_lines([]))


def test_sectors():
    where = s.assign({"Meme": ["doge"], "AI": ["near", "tao"], "Layer 1 (altcoin)": ["near", "doge"]})
    assert where["doge"] == "Meme" and where["near"] == "Layer 1 (altcoin)" and where["tao"] == "AI"
    coins = [coin("doge", "doge", 4e8, 1e9, 6), coin("tao", "tao", 2e8, 1e9, -3), coin("near", "near", 1e8, 1e9, 1),
             coin("bitcoin", "btc", 9e9, 1e12, 2), coin("fake", "fk", 9e9, 1e9, 50)]
    where["fake"] = "AI"
    out = {x["name"]: x for x in s.label(s.aggregate(coins, where, {"doge": (3e8, 1e8), "tao": (3e8, 1e8), "near": (1e8, 1e8)}), 2.0, 1.5)}
    assert out["Meme"]["state"] == "masuk" and out["AI"]["state"] == "jual" and out["Layer 1 (altcoin)"]["state"] == "sepi"
    assert out["AI"]["volume"] == 2e8  # volume tak wajar tidak dihitung
    rows = [{"name": "x", "change_24h": c, "ratio": r, "ratio_ex": r, "spike": "X"} for c, r in ((-1, 2), (1, 2), (5, 1))]
    assert [x["state"] for x in s.label(rows[:1], -3, 1)] == ["tahan"]  # turun, tapi tidak sedalam BTC
    assert [x["state"] for x in s.label(rows[1:], 3, 1)] == ["tinggal", "rapuh"]
    assert out["Meme"]["driver"] == "DOGE"  # hanya satu koin yang ramai
    assert out[s.MAJORS]["state"] is None
    assert not s.is_real(coin("x", "wsteth", 1e8, 1e9, 1, "Wrapped stETH"))


def test_rotation(tmp="/tmp/rot_test.csv"):
    import datetime as dt
    import os
    end = dt.date(2026, 12, 30)
    where = {"bitcoin": s.MAJORS, **{f"a{i}": "A" for i in range(3)}, **{f"b{i}": "B" for i in range(3)}, "new": "B"}
    mk = lambda up, vol, n=70: {end - dt.timedelta(i): (100 * (1 + up * max(0, 7 - i) / 7), vol if i < 7 else 10) for i in range(n)}
    days = {"bitcoin": mk(0.01, 10), **{f"a{i}": mk(0.1, 30) for i in range(3)}, **{f"b{i}": mk(-0.1, 5) for i in range(3)}, "new": mk(0.5, 9999, 10)}
    r = s.rotation(days, where)
    now = r["weeks"][-1]["sectors"]
    assert len(r["weeks"]) == s.WEEKS and r["weeks"][-1]["to"] == "2026-12-30"
    assert now["A"]["state"] == "masuk" and now["B"]["state"] == "keluar" and now["B"]["n"] == 3  # koin baru tidak ikut
    assert abs(sum(x["shift"] for x in now.values())) < 0.05  # yang keluar = yang masuk
    assert r["weeks"][0]["sectors"]["A"]["state"] is None
    assert s.flow_state(1.2, -1) == "jual" and s.rotation({}, where) is None
    if os.path.exists(tmp):
        os.remove(tmp)
    start, s.FORWARD_FROM = s.FORWARD_FROM, "2026-12-24"
    rows = s.log_rotation(tmp, days, where)
    assert len(rows) == 7 * 3 and s.log_rotation(tmp, days, where)[0]["date"] == "2026-12-24" and len(open(tmp).readlines()) == 22
    s.FORWARD_FROM = start
    f = s.forward(rows, [{"a": "A", "b": "A", "h": 1}, {"a": "A", "b": "B", "h": 3}, {"a": "B", "b": "A", "h": 1}])["pairs"]
    assert f[0]["n"] == f[0]["hit"] > 0 and f[1]["n"] == f[0]["n"] - 2 and f[1]["hit"] == 0 and f[2]["n"] == 0  # yang belum selesai tidak dihitung
    os.remove(tmp)


if __name__ == "__main__":
    for k, f in list(globals().items()):
        if k.startswith("test_"):
            f()
            print("ok", k)

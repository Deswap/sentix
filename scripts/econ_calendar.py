"""Jadwal rilis AS yang paling menggerakkan pasar: CPI, NFP, keputusan FOMC.

Disalin 31 Des 2026 dari jadwal resmi. Isi ulang tiap Desember, dan cek lagi kalau ada shutdown pemerintah AS.
CPI : https://www.bls.gov/schedule/news_release/cpi.htm
NFP : https://www.bls.gov/schedule/news_release/empsit.htm
FOMC: https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm
      (hari kedua rapat; rapat 26-27 Okt 2027 khusus strategi, tanpa keputusan suku bunga)
"""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
EVENTS = {  # nama: (jam New York, tanggal)
    "CPI": ("08:30", ["2027-01-13", "2027-02-11", "2027-03-10", "2027-04-13", "2027-05-12", "2027-06-10", "2027-07-14",
                      "2027-08-11", "2027-09-14", "2027-10-14", "2027-11-10", "2027-12-10"]),
    "NFP": ("08:30", ["2027-01-08", "2027-02-05", "2027-03-05", "2027-04-02", "2027-05-07", "2027-06-04", "2027-07-02",
                      "2027-08-06", "2027-09-03", "2027-10-08", "2027-11-05", "2027-12-03"]),
    "FOMC": ("14:00", ["2027-01-27", "2027-03-17", "2027-04-28", "2027-06-09", "2027-07-28", "2027-09-15", "2027-11-17"]),
}


def upcoming(now: datetime, n: int = 6) -> list[dict]:
    """n jadwal berikutnya, urut waktu, jam UTC."""
    ev = [{"name": k, "ts": datetime.fromisoformat(f"{d}T{h}").replace(tzinfo=NY).astimezone(timezone.utc).isoformat(timespec="minutes")}
          for k, (h, ds) in EVENTS.items() for d in ds]
    return sorted((e for e in ev if datetime.fromisoformat(e["ts"]) > now), key=lambda e: e["ts"])[:n]

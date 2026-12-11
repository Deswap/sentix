# SentiX — bias harian XAUUSD per sesi

Halaman statis (`index.html`) yang membaca `data/latest.json`.
GitHub Actions menjalankan `scripts/update.py` 3x sehari (Asia 07:05, London 14:05, NY 20:05 WIB, Senin–Jumat),
lalu commit hasilnya. Hosting: GitHub Pages (gratis).

## Faktor & bobot (ubah di `WEIGHTS` di update.py)
| Faktor | Bobot | Sumber |
|---|---|---|
| Teknikal (EMA, RSI, MACD, struktur H1/D1) | 35 | Yahoo Finance GC=F |
| Real yield 10Y TIPS (perubahan 5 hari) | 20 | FRED DFII10 |
| Berita (hari ini/kemarin/minggu ini, kata kunci) | 15 | Google News RSS, FXStreet RSS |
| Dolar AS (DXY) | 12 | Yahoo DX-Y.NYB |
| ETF emas (GLD ton, 5 hari) | 12 | SPDR Gold Shares CSV |
| RRP | 6 | FRED RRPONTSYD |

Skor −100..+100. |skor| < 15 = Sideways. Akurasi dicatat di `data/history.csv`.

## Setup
1. Settings → Pages → Deploy from branch `main` / root.
2. Actions → "Update bias XAUUSD" → Run workflow (sekali untuk data live pertama).

## Telegram
Repo → Settings → Secrets and variables → Actions:
- Secret `TELEGRAM_BOT_TOKEN` (dari @BotFather), Secret `TELEGRAM_CHAT_ID`
- Variable `SITE_URL` (link GitHub Pages, opsional)

Tiap sesi bot kirim ringkasan; kalau bias berubah arah, pesan diawali "BIAS BERUBAH".

Bukan saran keuangan.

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

Jadwal CPI, NFP, FOMC di halaman emas ada di `scripts/econ_calendar.py`. **Isi ulang tiap Desember.**

Bukan saran keuangan.

# SentiX Crypto (`/crypto/`)

Bias BTC & ETH per sesi (7 hari seminggu) + peringkat sektor. Terpisah dari data emas.

| File | Isi |
|---|---|
| `scripts/crypto.py` | Skor, kisaran 24 jam, Telegram. Koin di `COINS`, bobot di `WEIGHTS` |
| `scripts/crypto_sectors.py` | Sektor: performa vs BTC x volume vs rata-rata 30 hari. Daftar di `SECTORS` |
| `crypto/data/rotation.csv` | Catatan harian aliran antar sektor: porsi volume, harga vs BTC, status |
| `scripts/crypto_backtest.py` | Uji historis teknikal + funding + kisaran |
| `tests/test_crypto.py` | `python tests/test_crypto.py` |

Bobot: teknikal 30, arus ETF 20, Nasdaq 15, berita 15, funding 10, DXY 10 (masih dugaan, belum terbukti).
Uji historis 2022-2026: teknikal + funding menebak arah setara lempar koin; kisaran 24 jam memuat ±80%.
Uji arus ETF 2024-2026 (diketahui D+1 07:00 UTC): 51,4% BTC dan 51,6% ETH per sesi, tidak mengalahkan "selalu naik". Bobot 20 dipertahankan karena tanpa ETF skornya sedikit lebih buruk.
Karena itu halaman menonjolkan kisaran dan potensi gerak; arah ditampilkan sebagai konteks.

Potensi gerak 24 jam (Tenang/Normal/Ramai) dan kisaran memakai volatilitas 1, 7, 30 hari + efek akhir pekan (`expected_move`). Hanya besar gerak, bukan arah.
Indikator Quentrade (65 indikator + 5 strategi, 3 timeframe) sudah diuji Desember 2026: tidak ada yang mengalahkan kebetulan di data 2025-2026, jadi tidak masuk skor.

Berita: tiap headline punya umur dan % gerak harga sejak terbit (dari candle 30 menit). Rilis The Fed dan SEC hanya bacaan, tidak masuk skor.

Sektor di Telegram: ramai = volume relatif >= 1,1x. Uji 2025-2026 (12 sektor, 157 koin): sektor >= 1,5x masih ramai besok 78-79% (angka dasar 27-30%); sektor sepi yang akan ramai tidak bisa ditebak; ramai tidak membuat harga mengalahkan BTC (42-44%).

Jadwal: setelah workflow emas selesai, plus cron akhir pekan. Telegram: tiap sesi (3x sehari, termasuk akhir pekan).

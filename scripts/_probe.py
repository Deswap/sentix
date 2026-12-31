import requests,re
UA={"User-Agent":"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36"}
U="""https://data-api.binance.vision/api/v3/klines?symbol=BTCUSDT&interval=1h&limit=2
https://api.exchange.coinbase.com/products/BTC-USD/candles?granularity=3600
https://api.kraken.com/0/public/OHLC?pair=XBTUSD&interval=60
https://fapi.binance.com/fapi/v1/fundingRate?symbol=BTCUSDT&limit=2
https://www.okx.com/api/v5/public/funding-rate-history?instId=BTC-USDT-SWAP&limit=3
https://www.okx.com/api/v5/market/history-candles?instId=BTC-USDT&bar=1H&limit=2
https://www.okx.com/api/v5/rubik/stat/contracts/open-interest-volume?ccy=BTC&period=1H
https://futures.kraken.com/derivatives/api/v3/historicalfundingrates?symbol=PF_XBTUSD
https://api.alternative.me/fng/?limit=3
https://farside.co.uk/btc/
https://farside.co.uk/bitcoin-etf-flow-all-data/
https://farside.co.uk/eth/
https://api.llama.fi/etfs/flows
https://api.llama.fi/etfs/snapshot
https://www.ishares.com/us/products/333011/ishares-bitcoin-trust-etf
https://www.ishares.com/us/products/337614/ishares-ethereum-trust-etf
https://bitbo.io/treasuries/etf-flows/
https://www.theblock.co/api/charts/chart/crypto-markets/bitcoin-etf/spot-bitcoin-etf-flows
https://www.coindesk.com/arc/outboundfeeds/rss/
https://cointelegraph.com/rss
https://decrypt.co/feed
https://query1.finance.yahoo.com/v8/finance/chart/NQ=F?interval=1d&range=1mo
https://news.google.com/rss/search?hl=en-US&gl=US&ceid=US:en&q=bitcoin+when:2d""".split("\n")
for u in U:
    try:
        r=requests.get(u,headers=UA,timeout=20);t=r.text
        print("##",r.status_code,len(t),u);print("   ",re.sub(r"\s+"," ",t[:260]))
        if "llama" in u: print("    TAIL",t[-500:])
        if "ishares" in u:
            for m in list(re.finditer("(?i)shares outstanding",t))[:3]: print("    SO",re.sub(r"\s+"," ",re.sub("<[^>]+>"," ",t[m.start()-100:m.end()+400])))
        if "farside" in u or "bitbo" in u: print("    T",re.sub(r"\s+"," ",re.sub("<[^>]+>"," ",t))[-900:])
    except Exception as e: print("## ERR",u,type(e).__name__,str(e)[:150])

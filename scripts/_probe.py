import requests,re,io,time,pandas as pd
UA={"User-Agent":"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36"}
g=lambda u:requests.get(u,headers=UA,timeout=25)
r=g("https://api.coingecko.com/api/v3/coins/categories?order=market_cap_desc");print("CG",r.status_code)
if r.ok:
    for c in r.json()[:90]: print("C",c["id"],int((c["volume_24h"] or 0)/1e6),int((c["market_cap"] or 0)/1e6),c["market_cap_change_24h"])
for i,c in enumerate(["layer-1","layer-2","meme-token","artificial-intelligence","decentralized-finance-defi","real-world-assets-rwa","gaming","depin","privacy-coins","centralized-exchange-token-cex","oracle","liquid-staking-tokens","decentralized-perpetuals","storage"]):
    time.sleep(2.5);r=g(f"https://api.coingecko.com/api/v3/coins/markets?vs_currency=usd&category={c}&order=volume_desc&per_page=50&page=1&price_change_percentage=24h,7d")
    print("M",c,r.status_code,r.headers.get("retry-after"),[(x["symbol"],int((x["total_volume"] or 0)/1e6)) for x in r.json()][:9] if r.ok else r.text[:100])
r=g("https://data-api.binance.vision/api/v3/ticker/24hr?type=MINI");print("BN",r.status_code,len(r.json()),r.json()[0])
for u in ("https://farside.co.uk/btc/","https://farside.co.uk/eth/"):
    for t in pd.read_html(io.StringIO(g(u).text)): print("F",u,t.shape); print(t.tail(14).to_string()[:3500])

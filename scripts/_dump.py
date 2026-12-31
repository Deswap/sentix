import sys,os,requests
sys.path.insert(0,os.path.dirname(__file__))
import update as u
os.makedirs("dump",exist_ok=True)
def go(n,f):
    try:
        x=f(); x.to_csv(f"dump/{n}.csv"); print(n,len(x),x.index[0],x.index[-1])
    except Exception as e: print(n,"GAGAL",type(e).__name__,e)
go("gc_d1",lambda:u.yahoo("GC=F","1d","5y"))
go("gc_h1",lambda:u.yahoo("GC=F","1h","730d"))
go("dxy",lambda:u.yahoo("DX-Y.NYB","1d","5y"))
go("dfii10",lambda:u.fred("DFII10").to_frame("v").loc["2020":])
go("rrp",lambda:u.fred("RRPONTSYD").to_frame("v").loc["2020":])
go("gld",lambda:u.gld_tonnes().to_frame("v"))
clean=u.clean_bars; u.clean_bars=lambda d,*a:d
d=u.yahoo("GC=F","1d","2y"); d["rasio"]=(d.high-d.low)/d.close
print("D1 MENTAH"); print(d.tail(10).to_string()); print(d.sort_values("rasio").tail(5).to_string())
print("ATR mentah",u.atr(d).tail(5).round(1).tolist(),"bersih",u.atr(clean(d.drop(columns="rasio"))).tail(5).round(1).tolist())

#!/usr/bin/env python3
"""
options_gmail_pipeline.py
Dealer GEX/DEX/Vanna/Charm + RND (Breeden-Litzenberger) + Anti-Fakeout pipeline.
Free data only: CBOE delayed JSON, FRED CSV, FINRA Reg SHO. No API keys required
except optional Gemini (free tier) and Gmail App Password for delivery.
Spec: see SETUP_GUIDE.md / watchlist.json
"""
from __future__ import annotations
import csv, gzip, json, math, os, re, sys, urllib.request, urllib.error
from dataclasses import dataclass, field
from datetime import datetime, date, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
_trapz = getattr(np, "trapezoid", None) or np.trapz
try:
    from scipy.stats import norm
    from scipy.interpolate import UnivariateSpline
    _HAS_SCIPY = True
except Exception:  # pragma: no cover
    _HAS_SCIPY = False
    # Minimal norm fallback (Abramowitz-Stegun erf based)
    import math as _m
    class _Norm:
        @staticmethod
        def pdf(x): return np.exp(-0.5*np.asarray(x)**2)/_m.sqrt(2*_m.pi)
        @staticmethod
        def cdf(x):
            x=np.asarray(x,dtype=float)
            return 0.5*(1+np.array([_m.erf(v/_m.sqrt(2)) for v in x.ravel()]).reshape(x.shape))
    norm=_Norm()
    UnivariateSpline=None

BASE_DIR = Path(__file__).resolve().parent
try:
    RISK_FREE_RATE = float(os.environ.get("RISK_FREE_RATE") or "0.043")
except ValueError:
    RISK_FREE_RATE = 0.043
OCC_RE = re.compile(r"^([A-Z0-9]+?)(\d{6})([CP])(\d{8})$")
INDEX_TICKERS = {"SPX","VIX","NDX","RUT","DJX","XSP"}
SNAPSHOT_DIR = BASE_DIR / "data" / "snapshots"
LOG_DIR = BASE_DIR / "data" / "logs"
PREDICTIONS_CSV = LOG_DIR / "predictions.csv"

# ---------------- BS Greeks (formulas fixed by spec) ----------------
def bs_d1_d2(S,K,T,sigma,r=RISK_FREE_RATE):
    S=np.asarray(S,dtype=float); K=np.asarray(K,dtype=float)
    sigma=np.asarray(sigma,dtype=float); T=np.asarray(T,dtype=float)
    sqrtT=np.sqrt(np.maximum(T,1e-12))
    denom=sigma*sqrtT
    denom=np.where(denom==0,1e-12,denom)
    d1=(np.log(np.maximum(S,1e-12)/np.maximum(K,1e-12)) + (r+0.5*sigma**2)*T)/denom
    d2=d1-sigma*sqrtT
    return d1,d2

def bs_greeks(S,K,T,sigma,opt_type,r=RISK_FREE_RATE):
    """Return dict delta,gamma,vanna,charm (scalars or arrays)."""
    d1,d2=bs_d1_d2(S,K,T,sigma,r)
    sqrtT=np.sqrt(np.maximum(T,1e-12))
    phi=norm.pdf(d1)
    is_call=np.asarray(opt_type)=="C" if np.ndim(opt_type) else (opt_type=="C")
    # delta
    delta=np.where(is_call, norm.cdf(d1), norm.cdf(d1)-1) if np.ndim(d1) or np.ndim(is_call) else (norm.cdf(d1) if is_call else norm.cdf(d1)-1)
    gamma=phi/(np.asarray(S,dtype=float)*np.asarray(sigma,dtype=float)*sqrtT)
    vanna=-phi*d2/np.asarray(sigma,dtype=float)
    # Charm = -phi * (2*r*T - d2*sigma*sqrt(T)) / (2*T*sigma*sqrt(T))
    Tarr=np.asarray(T,dtype=float)
    charm=-phi*(2*r*Tarr - d2*np.asarray(sigma,dtype=float)*sqrtT)/(2*Tarr*np.asarray(sigma,dtype=float)*sqrtT)
    return {"d1":d1,"d2":d2,"delta":delta,"gamma":gamma,"vanna":vanna,"charm":charm}

def bs_call_price(S,K,T,sigma,r=RISK_FREE_RATE):
    d1,d2=bs_d1_d2(S,K,T,sigma,r)
    return S*norm.cdf(d1)-K*np.exp(-r*T)*norm.cdf(d2)

# ---------------- OCC parsing & cleansing ----------------
def parse_occ(symbol: str):
    m=OCC_RE.match(str(symbol).strip())
    if not m: return None
    _root, yymmdd, cp, strike8 = m.groups()
    try:
        exp=datetime.strptime(yymmdd,"%y%m%d").date()
    except ValueError:
        return None
    return {"exp":exp,"type":cp,"strike":int(strike8)/1000.0}

def cboe_ticker(ticker: str) -> str:
    t=ticker.strip().upper()
    return f"_{t}" if t in INDEX_TICKERS else t

BROWSER_HEADERS={
    "User-Agent":"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept":"application/json, text/plain, */*",
    "Accept-Language":"en-US,en;q=0.9",
    "Referer":"https://www.cboe.com/",
}

def fetch_json(url: str, timeout=30):
    req=urllib.request.Request(url, headers=BROWSER_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))

def fetch_text(url: str, timeout=30):
    req=urllib.request.Request(url, headers=BROWSER_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")

def fetch_cboe_chain(ticker: str):
    """Return (spot, contracts list). Raises on failure / missing data."""
    url=f"https://cdn-api.cboe.com/api/global/delayed_quotes/options/{cboe_ticker(ticker)}.json"
    payload=fetch_json(url)
    data=payload.get("data") or {}
    spot=data.get("current_price") or data.get("close")
    if spot is None: raise ValueError(f"CBOE: no spot for {ticker}")
    spot=float(spot)
    today=datetime.now(timezone.utc).date()
    contracts=[]
    for raw in data.get("options",[]) or []:
        parsed=parse_occ(raw.get("option",""))
        if not parsed: continue
        try:
            iv=float(raw.get("iv") or 0)
            bid=float(raw.get("bid") or 0); ask=float(raw.get("ask") or 0)
            last=float(raw.get("last_trade_price") or 0)
            oi=int(float(raw.get("open_interest") or 0)); vol=int(float(raw.get("volume") or 0))
        except (TypeError,ValueError):
            continue
        if iv<=0.01 or iv>=5.0:  # cleansing per spec
            continue
        mid=(bid+ask)/2.0 if (bid>0 and ask>0) else last
        dte=max((parsed["exp"]-today).days,1)
        contracts.append({
            "option":raw.get("option"),"exp":parsed["exp"].isoformat(),"type":parsed["type"],
            "strike":parsed["strike"],"iv":iv,"oi":oi,"vol":vol,"bid":bid,"ask":ask,
            "mid":mid,"last":last,"dte":dte,"T":dte/365.0,
            "delta_oi":None,"delta_iv":None,
        })
    if not contracts: raise ValueError(f"CBOE: no valid contracts for {ticker}")
    return spot, contracts

# ---------------- Snapshots ----------------
def snapshot_path(ticker, day: date) -> Path:
    return SNAPSHOT_DIR / f"{ticker}_{day.isoformat()}.csv.gz"

def save_snapshot(ticker, contracts, day: date=None):
    day=day or datetime.now(timezone.utc).date()
    SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    path=snapshot_path(ticker,day)
    cols=["option","exp","type","strike","iv","oi","vol","bid","ask","mid","last"]
    with gzip.open(path,"wt",newline="",encoding="utf-8") as f:
        w=csv.DictWriter(f,fieldnames=cols); w.writeheader()
        for c in contracts: w.writerow({k:c.get(k) for k in cols})
    prune_snapshots(ticker)
    return path

def prune_snapshots(ticker, keep_days=30):
    files=sorted(SNAPSHOT_DIR.glob(f"{ticker}_*.csv.gz"))
    # keep newest keep_days files (1 per day)
    if len(files)>keep_days:
        for old in files[:-keep_days]:
            try: old.unlink()
            except OSError: pass

def load_previous_snapshot(ticker, today: date=None):
    today=today or datetime.now(timezone.utc).date()
    files=sorted(SNAPSHOT_DIR.glob(f"{ticker}_*.csv.gz"))
    prev={}
    chosen=None
    for p in files:
        m=re.search(r"_(\d{4}-\d{2}-\d{2})\.csv\.gz$",p.name)
        if not m: continue
        d=date.fromisoformat(m.group(1))
        if d<today: chosen=p
    if chosen is None: return {}, False
    try:
        with gzip.open(chosen,"rt",encoding="utf-8") as f:
            for row in csv.DictReader(f):
                prev[row["option"]]={"oi":int(float(row["oi"])),"iv":float(row["iv"])}
    except Exception:
        return {}, False
    return prev, True

def merge_previous(contracts, prev: dict):
    has_prior=bool(prev)
    for c in contracts:
        p=prev.get(c["option"])
        if p is not None:
            c["delta_oi"]=c["oi"]-p["oi"]
            c["delta_iv"]=c["iv"]-p["iv"]
        else:
            c["delta_oi"]=None; c["delta_iv"]=None
    return has_prior

# ---------------- Macro: FRED HY OAS ----------------
def fetch_fred_hy_oas():
    out={"hy_oas":None,"hy_oas_5d_change_bps":None,"credit_stress_flag":False}
    try:
        text=fetch_text("https://fred.stlouisfed.org/graph/fredgraph.csv?id=BAMLH0A0HYM2")
        rows=[]
        for line in text.strip().splitlines()[1:]:
            parts=line.split(",")
            if len(parts)>=2 and parts[1] not in (".",""):
                try: rows.append((parts[0],float(parts[1])))
                except ValueError: pass
        if rows:
            latest=rows[-1][1]
            out["hy_oas"]=latest
            if len(rows)>=6:
                out["hy_oas_5d_change_bps"]=round((latest-rows[-6][1])*100,1)  # % -> bps
            chg=out["hy_oas_5d_change_bps"] or 0
            out["credit_stress_flag"]=bool(latest>=4.00 or chg>=30)
    except Exception as e:
        print(f"[WARN] FRED fetch failed: {e}", file=sys.stderr)
    return out

# ---------------- FINRA Reg SHO ----------------
def fetch_finra_short_ratio(tickers, today: date=None):
    today=today or datetime.now(timezone.utc).date()
    result={t:None for t in tickers}
    for back in range(0,7):  # today back up to 6 days, latest business day that loads
        d=today-timedelta(days=back)
        url=f"https://cdn.finra.org/equity/regsho/daily/CNMSshvol{d.strftime('%Y%m%d')}.txt"
        try:
            text=fetch_text(url, timeout=30)
        except Exception:
            continue
        found={}
        for line in text.splitlines():
            parts=line.split("|")
            if len(parts)>=5 and parts[1] in result:
                try:
                    sv=float(parts[2]); tv=float(parts[4])
                    if tv>0: found[parts[1]]=round(sv/tv*100,2)
                except ValueError: pass
        for t,v in found.items(): result[t]=v
        if found or back>0:
            # first file that loads is the latest available business day
            break
    return result

# ---------------- Layer A: Gamma Flip / buckets / walls ----------------
def compute_gamma_flip(spot, contracts):
    if not contracts: return None
    filt=[c for c in contracts if 0.6*spot<=c["strike"]<=1.4*spot and c["oi"]>0]
    if not filt: return None
    grid=np.linspace(spot*0.78, spot*1.22, 89)
    K=np.array([c["strike"] for c in filt]); iv=np.array([c["iv"] for c in filt])
    T=np.array([c["T"] for c in filt]); oi=np.array([c["oi"] for c in filt],dtype=float)
    sign=np.array([1.0 if c["type"]=="C" else -1.0 for c in filt])
    totals=[]
    for Sg in grid:
        g=bs_greeks(float(Sg),K,T,iv,np.array([c["type"] for c in filt]))["gamma"]
        gex=np.asarray(g)*oi*100*(float(Sg)**2)*0.01*sign
        totals.append(float(np.sum(gex)))
    totals=np.array(totals)
    crossings=[]
    for i in range(len(grid)-1):
        if totals[i]==0: crossings.append(float(grid[i]))
        elif totals[i]*totals[i+1]<0:
            # linear interpolation
            x=grid[i] + (grid[i+1]-grid[i])*(0-totals[i])/(totals[i+1]-totals[i])
            crossings.append(float(x))
    if not crossings: return None
    return float(min(crossings, key=lambda x: abs(x-spot)))

def _wall_from_grouped(grouped: dict):
    if not grouped: return None, None
    call_wall=max(grouped, key=lambda k: grouped[k])  # placeholder replaced below
    return call_wall, None

def bucket_analysis(contracts, all_gex_by_idx):
    buckets_def={
        "ultra_short_0_3d": lambda d: d<=3,
        "weekly_4_7d": lambda d: 4<=d<=7,
        "monthly_8_35d": lambda d: 8<=d<=35,
        "far_36d_plus": lambda d: d>=36,
    }
    out={}
    for name,pred in buckets_def.items():
        idx=[i for i,c in enumerate(contracts) if pred(c["dte"])]
        net=sum(all_gex_by_idx[i] for i in idx)
        by_strike={}
        by_exp={}
        for i in idx:
            c=contracts[i]
            by_strike[c["strike"]]=by_strike.get(c["strike"],0)+all_gex_by_idx[i]
            by_exp[c["exp"]]=by_exp.get(c["exp"],0)+abs(all_gex_by_idx[i])
        call_wall=max(by_strike, key=lambda k: by_strike[k]) if by_strike else None
        put_wall=min(by_strike, key=lambda k: by_strike[k]) if by_strike else None
        top_exp=max(by_exp, key=lambda k: by_exp[k]) if by_exp else None
        out[name]={"net_gex_m":round(net/1e6,3),"call_wall":call_wall,"put_wall":put_wall,"top_exp":top_exp}
    return out

def strike_walls(contracts, gex_list, max_dte=35):
    by_strike={}
    for c,g in zip(contracts,gex_list):
        if c["dte"]<=max_dte:
            by_strike[c["strike"]]=by_strike.get(c["strike"],0)+g
    if not by_strike: return None,None
    call_wall=max(by_strike, key=lambda k: by_strike[k])
    put_wall=min(by_strike, key=lambda k: by_strike[k])
    return call_wall, put_wall

# ---------------- Layer B: flow-adjusted GEX ----------------
def cust_buy_score(c):
    bid,ask,mid,last=c["bid"],c["ask"],c["mid"],c["last"]
    half=max(ask-bid,1e-4)/2.0
    denom=half if half!=0 else 1e-4
    pos=float(np.clip((last-mid)/denom,-1,1)) if mid else 0.0
    div=c.get("delta_iv")
    if div is None: iv_bias=0.0
    elif div>0.005: iv_bias=0.35
    elif div<-0.005: iv_bias=-0.35
    else: iv_bias=0.0
    return float(np.clip(0.65*pos+iv_bias,-1,1)), pos

# ---------------- Layer C: skew & term ----------------
def skew_and_term(spot, contracts, primary_exp):
    skew=None
    if primary_exp:
        cand=[c for c in contracts if c["exp"]==primary_exp]
        if cand:
            puts=[c for c in cand if c["type"]=="P"]; calls=[c for c in cand if c["type"]=="C"]
            def closest_25d(lst, target):
                best=None; bd=1e9
                for c in lst:
                    d=bs_greeks(spot,c["strike"],c["T"],c["iv"],c["type"])["delta"]
                    diff=abs(abs(float(d))-target)
                    if diff<bd: bd=diff; best=c
                return best
            p25=closest_25d(puts,0.25); c25=closest_25d(calls,0.25)
            if p25 and c25: skew=round((p25["iv"]-c25["iv"])*100,2)
    # term ratio: near ATM IV / far (30-60 DTE) ATM IV
    def atm_iv(dte_pred):
        cand=[c for c in contracts if dte_pred(c["dte"])]
        if not cand: return None
        by_exp={}
        for c in cand: by_exp.setdefault(c["exp"],[]).append(c)
        # use earliest expiry in group
        exp_sorted=sorted(by_exp, key=lambda e: min(x["dte"] for x in by_exp[e]))
        lst=by_exp[exp_sorted[0]]
        atm=min(lst, key=lambda c: abs(c["strike"]-spot))
        same=[c for c in lst if c["strike"]==atm["strike"]]
        return float(np.mean([c["iv"] for c in same]))
    near=atm_iv(lambda d: d<=14)
    far=atm_iv(lambda d: 30<=d<=60)
    term_ratio=round(near/far,3) if (near and far) else None
    return skew, term_ratio

# ---------------- Layer D: RND (Breeden-Litzenberger) ----------------
def compute_rnd(spot, contracts, primary_exp, put_wall, call_wall, r=RISK_FREE_RATE):
    fallback_needed=True
    result={"rnd_method":"LOGNORMAL_FALLBACK","rnd_p16":None,"rnd_median":None,"rnd_p84":None,
            "prob_below_put_wall_pct":None,"prob_in_range_pct":None,"prob_above_call_wall_pct":None,
            "prob_total_pct":None}
    if not primary_exp: return result
    cand=[c for c in contracts if c["exp"]==primary_exp and c["bid"]>0 and 0.65*spot<=c["strike"]<=1.35*spot
          and ((c["type"]=="P" and c["strike"]<=spot) or (c["type"]=="C" and c["strike"]>=spot))]
    by_strike={}
    for c in cand: by_strike.setdefault(c["strike"],[]).append(c["iv"])
    strikes=sorted(by_strike)
    T=None
    for c in cand:
        T=c["T"]; break
    if T is None: T=7/365.0
    atm_iv=None
    if cand:
        atm=min(cand, key=lambda c: abs(c["strike"]-spot)); atm_iv=atm["iv"]
    def fill_from_pdf(Kgrid, pdf):
        # trapezoidal normalisation
        area=_trapz(pdf, Kgrid)
        if area<=0 or not np.isfinite(area): return False
        pdf=pdf/area
        cdf=np.concatenate([[0], np.cumsum((pdf[1:]+pdf[:-1])/2*np.diff(Kgrid))])
        cdf=cdf/max(cdf[-1],1e-12)
        def quantile(q):
            return float(np.interp(q, cdf, Kgrid))
        result["rnd_p16"]=round(quantile(0.16),2); result["rnd_median"]=round(quantile(0.50),2); result["rnd_p84"]=round(quantile(0.84),2)
        def prob_below(x):
            return float(np.interp(x, Kgrid, cdf))*100 if x is not None else None
        def prob_above(x):
            return (1-float(np.interp(x, Kgrid, cdf)))*100 if x is not None else None
        pb=prob_below(put_wall); pa=prob_above(call_wall)
        result["prob_below_put_wall_pct"]=round(pb,2) if pb is not None else None
        result["prob_above_call_wall_pct"]=round(pa,2) if pa is not None else None
        if pb is not None and pa is not None: result["prob_in_range_pct"]=round(max(100-pb-pa,0),2)
        result["prob_total_pct"]=round(float(_trapz(pdf,Kgrid))*100,3)
        return True
    if len(strikes)>=6 and _HAS_SCIPY and UnivariateSpline is not None:
        try:
            Ks=np.array(strikes); IVs=np.array([float(np.mean(by_strike[k])) for k in strikes])
            k_spline=min(3, len(Ks)-1)
            spline=UnivariateSpline(Ks, IVs, k=k_spline, s=0.002)
            Kgrid=np.linspace(Ks.min(), Ks.max(), 250)
            iv_grid=np.clip(spline(Kgrid),0.01,4.99)
            C=bs_call_price(spot, Kgrid, T, iv_grid, r)
            dC=np.gradient(C, Kgrid)
            d2C=np.gradient(dC, Kgrid)
            pdf=np.maximum(np.exp(r*T)*d2C, 0)
            if _trapz(pdf, Kgrid)>0:
                if fill_from_pdf(Kgrid, pdf):
                    result["rnd_method"]="BL_SPLINE"; fallback_needed=False
        except Exception as e:
            print(f"[WARN] RND BL failed, fallback: {e}", file=sys.stderr)
    if fallback_needed:
        if atm_iv is None: return result
        Kgrid=np.linspace(spot*0.5, spot*1.6, 500)
        # lognormal pdf for terminal price
        mu=np.log(spot)+(r-0.5*atm_iv**2)*T; sigma=atm_iv*np.sqrt(T)
        pdf=(1/(Kgrid*sigma*np.sqrt(2*np.pi)))*np.exp(-(np.log(Kgrid)-mu)**2/(2*sigma**2))
        fill_from_pdf(Kgrid, pdf)
        result["rnd_method"]="LOGNORMAL_FALLBACK"
    return result

# ---------------- Layer E: Anti-fakeout scoring ----------------
def score_flow(c, contracts, has_prior):
    premium=c["vol"]*c["mid"]*100
    reasons=[]; score=65
    cbs,_pos=cust_buy_score(c)
    # box / arbitrage: same exp+strike, both sides vol>=500, min/max>=0.80
    same=[x for x in contracts if x["exp"]==c["exp"] and x["strike"]==c["strike"]]
    call_vol=sum(x["vol"] for x in same if x["type"]=="C"); put_vol=sum(x["vol"] for x in same if x["type"]=="P")
    is_box=False
    if call_vol>=500 and put_vol>=500:
        ratio=min(call_vol,put_vol)/max(call_vol,put_vol)
        if ratio>=0.80: is_box=True
    delta=bs_greeks(1,1,1,0.2,"C")  # placeholder to avoid unused warnings (real delta below)
    real_delta=float(bs_greeks(_spot_for(c,contracts), c["strike"], c["T"], c["iv"], c["type"])["delta"]) if _spot_for(c,contracts) else 0.0
    if premium>=3_000_000: score+=10; reasons.append("+10 大口")
    if abs(cbs)>=0.45: score+=10; reasons.append("+10 方向鮮明")
    d_oi=c.get("delta_oi")
    if has_prior and d_oi is not None and d_oi>0 and d_oi>=0.25*c["vol"]:
        score+=15; reasons.append("+15 翌日定着")
    if is_box: score-=40; reasons.append("-40 両建て/ボックス裁定疑")
    if has_prior and d_oi is not None and d_oi<=0:
        score-=25; reasons.append("-25 当日決済/クロス疑")
    if abs(real_delta)>=0.85: score-=20; reasons.append("-20 Deep ITM")
    spread=(c["ask"]-c["bid"])/c["mid"] if c["mid"] else 1.0
    if spread>0.20: score-=15; reasons.append("-15 スプレッド過大")
    if abs(cbs)<0.20: score-=10; reasons.append("-10 中値約定")
    if not has_prior: score-=5; reasons.append("-5 初回未検証")
    score=int(max(0,min(100,score)))
    return score, reasons, {"premium_usd":round(premium,2),"cust_buy_score":round(cbs,3),"delta":round(real_delta,3),"is_box":is_box}

_SPOT_CACHE={}
def _spot_for(c, contracts):
    return _SPOT_CACHE.get(id(contracts)) or _SPOT_CACHE.get("current")

def rank_from_score(s):
    if s>=85: return "S"
    if s>=70: return "A"
    if s>=50: return "B"
    return "C"

def analyse_flows(spot, contracts, has_prior):
    _SPOT_CACHE["current"]=spot; _SPOT_CACHE[id(contracts)]=spot
    candidates=[]
    for c in contracts:
        premium=c["vol"]*c["mid"]*100
        turnover=c["vol"]/max(c["oi"],1)
        if premium>=500_000 and (turnover>=1.2 or premium>=2_000_000):
            score,reasons,meta=score_flow(c,contracts,has_prior)
            candidates.append({"option":c["option"],"exp":c["exp"],"type":c["type"],"strike":c["strike"],
                               "vol":c["vol"],"oi":c["oi"],"score":score,"rank":rank_from_score(score),
                               "reasons":reasons, **meta})
    candidates.sort(key=lambda x: x["score"], reverse=True)
    return candidates

# ---------------- Per-ticker analysis ----------------
def analyse_ticker(ticker, spot, contracts, has_prior, short_ratio_pct=None):
    S = float(spot)
    gex_list = []; dex_list = []; vex_list = []; cex_list = []; adj_gex_list = []
    for c in contracts:
        g = bs_greeks(S, c["strike"], c["T"], c["iv"], c["type"])
        base_sign = 1.0 if c["type"] == "C" else -1.0
        gamma = float(g["gamma"]); delta = float(g["delta"]); vanna = float(g["vanna"]); charm = float(g["charm"])
        c.update({"delta": delta, "gamma": gamma, "vanna": vanna, "charm": charm})
        gex_list.append(gamma * c["oi"] * 100 * S**2 * 0.01 * base_sign)
        dex_list.append(delta * c["oi"] * 100 * S * base_sign)
        vex_list.append(vanna * c["oi"] * 100 * S * 0.01 * base_sign)
        cex_list.append(charm * c["oi"] * 100 * S / 365.0 * base_sign)
        cbs, _ = cust_buy_score(c)
        turnover_w = float(np.clip(c["vol"] / max(c["oi"], 1), 0, 1))
        flow_sign_adj = (1 - 0.5 * turnover_w) * base_sign + (0.5 * turnover_w) * (-cbs)
        adj_gex_list.append(gamma * c["oi"] * 100 * S**2 * 0.01 * flow_sign_adj)
    net_gex_m = sum(gex_list) / 1e6; adj_gex_m = sum(adj_gex_list) / 1e6
    divergence = bool(net_gex_m * adj_gex_m < 0)
    gamma_flip = compute_gamma_flip(S, contracts)
    if gamma_flip is None:
        regime = "UNKNOWN"
    elif S >= gamma_flip:
        regime = "POSITIVE_GEX"
    else:
        regime = "NEGATIVE_GEX"
    buckets = bucket_analysis(contracts, gex_list)
    swing_call_wall, swing_put_wall = strike_walls(contracts, gex_list, max_dte=35)
    by_exp = {}
    for c, g in zip(contracts, gex_list):
        if c["dte"] <= 21:
            by_exp[c["exp"]] = by_exp.get(c["exp"], 0) + abs(g)
    primary_exp = max(by_exp, key=lambda k: by_exp[k]) if by_exp else None
    skew, term_ratio = skew_and_term(S, contracts, primary_exp)
    rnd = compute_rnd(S, contracts, primary_exp, swing_put_wall, swing_call_wall)
    flows = analyse_flows(S, contracts, has_prior)
    top_score = flows[0]["score"] if flows else 50
    squeeze = bool(regime == "NEGATIVE_GEX" and short_ratio_pct is not None and short_ratio_pct >= 50)
    conviction = int(max(0, min(100, top_score + (-30 if divergence else 0) + (10 if squeeze else 0))))
    rank = rank_from_score(conviction)
    if rank == "C" or divergence:
        verdict = "見送り(ダマシ/乖離)"
    elif rank in ("S", "A") and regime == "POSITIVE_GEX":
        verdict = "押し目/レンジ攻め可"
    elif rank in ("S", "A") and regime == "NEGATIVE_GEX":
        verdict = "ブレイク/スクイーズ待ち"
    else:
        verdict = "様子見(小ロット)"
    direction = "上" if sum(dex_list) > 0 else "下"
    return {
        "ticker": ticker, "spot": round(S, 2),
        "gamma_flip": round(gamma_flip, 2) if gamma_flip else None,
        "regime": regime, "net_gex_m": round(net_gex_m, 3), "adj_gex_m": round(adj_gex_m, 3),
        "net_dex_m": round(sum(dex_list) / 1e6, 3), "net_vex_m": round(sum(vex_list) / 1e6, 3),
        "net_cex_m": round(sum(cex_list) / 1e6, 3),
        "gex_sign_divergence": divergence, "buckets": buckets,
        "swing_call_wall": swing_call_wall, "swing_put_wall": swing_put_wall,
        "primary_target_exp": primary_exp, "skew_25d_pct": skew, "term_ratio": term_ratio,
        "term_note": "イベント前・パニック警戒（バックワーデーション）" if (term_ratio and term_ratio > 1.05) else "通常",
        "short_vol_ratio_pct": short_ratio_pct, "squeeze_risk": squeeze,
        "flows": flows[:5], "ticker_conviction_score": conviction, "ticker_rank": rank,
        "verdict": verdict, "direction": direction, **rnd,
    }

# ---------------- Layer F: semiconductor mirror ----------------
def semiconductor_mirror(results_by_ticker):
    soxl = results_by_ticker.get("SOXL"); soxs = results_by_ticker.get("SOXS")
    if not soxl or not soxs:
        return "半導体鏡像: データ不足"
    a = soxl["regime"]; b = soxs["regime"]
    if a == "POSITIVE_GEX" and b == "NEGATIVE_GEX":
        return "半導体ブル優勢（SOXL正GEX × SOXS負GEX）"
    if a == "NEGATIVE_GEX" and b == "POSITIVE_GEX":
        return "半導体ベア警戒（SOXL負GEX × SOXS正GEX）"
    return "過熱または日和り（騙し・レンジ警戒）（同符号のねじれ）"

# ---------------- HTML report (fallback, built-in) ----------------
def _fmt(x, suffix=""):
    return "—" if x is None else f"{x}{suffix}"

def build_fallback_html(results, promoted, macro, mirror, edition=""):
    rows = ""
    for r in results:
        rows += (f"<tr><td><b>{r['ticker']}</b></td><td>${r['spot']}</td>"
                 f"<td>{r['ticker_conviction_score']}点 ({r['ticker_rank']})</td>"
                 f"<td>{r['direction']} / {r['regime']}</td>"
                 f"<td>上壁 ${_fmt(r['swing_call_wall'])} / 下壁 ${_fmt(r['swing_put_wall'])}<br>RND1σ ${_fmt(r['rnd_p16'])}-${_fmt(r['rnd_p84'])}</td>"
                 f"<td>{_fmt(r['primary_target_exp'])}</td><td>{r['verdict']}</td></tr>")
    promoted_html = ""
    if promoted:
        items = "、".join(f"<b>{r['ticker']}</b>（本物度{r['ticker_conviction_score']}点・{r['verdict']}）" for r in promoted)
        promoted_html = f"<h2>🔥 裏スキャン自動昇格</h2><p>{items}</p>"
    cards = ""
    for r in results:
        top = r["flows"][0] if r["flows"] else None
        if top:
            flow_txt = f"本物度{r['ticker_conviction_score']}点（ランク{r['ticker_rank']}）。主要フロー {top['option']} {top['score']}点 {' / '.join(top['reasons'])}"
        else:
            flow_txt = f"本物度{r['ticker_conviction_score']}点（ランク{r['ticker_rank']}）。主要フローなし"
        vanna_txt = "IV低下時の追い風" if r["net_vex_m"] > 0 else "IV低下時の向かい風"
        if r["direction"] == "上" and r["swing_put_wall"]:
            invalidation = f"${r['swing_put_wall']}を割れたらシナリオ崩壊＝即撤退"
        elif r["swing_call_wall"]:
            invalidation = f"${r['swing_call_wall']}を超えたらシナリオ崩壊＝即撤退"
        else:
            invalidation = "壁データなし"
        cards += (f"<div style='border:1px solid #ddd;border-radius:8px;padding:10px;margin:8px 0'>"
                  f"<h3>{r['ticker']} ${r['spot']}</h3>"
                  f"<p>【{_fmt(r['primary_target_exp'])}に向けて】{r['direction']}方向へ（上壁${_fmt(r['swing_call_wall'])} / 下防衛${_fmt(r['swing_put_wall'])}、RNDレンジ内確率{_fmt(r['prob_in_range_pct'], '%')}）</p>"
                  f"<p>{flow_txt}</p>"
                  f"<p>Vanna: {vanna_txt}（Net VEX ${r['net_vex_m']}M）・Charm: Net CEX ${r['net_cex_m']}M（SQ前のピン止め）・FINRA空売り比 {_fmt(r['short_vol_ratio_pct'], '%')}</p>"
                  f"<p>反証ライン: {invalidation}</p></div>")
    hy = macro or {}
    credit = f"HY OAS {_fmt(hy.get('hy_oas'), '%')}（5日 {_fmt(hy.get('hy_oas_5d_change_bps'), 'bps')}）" + (" ⚠信用ストレス" if hy.get("credit_stress_flag") else "")
    hyg = next((r for r in results if r["ticker"] == "HYG"), None)
    hyg_txt = f"HYG 上壁${_fmt(hyg['swing_call_wall'])} / 下壁${_fmt(hyg['swing_put_wall'])}" if hyg else "HYG データなし"
    return (f"<html><body style='font-family:sans-serif;max-width:720px'>"
            f"<h1>オプション需給レポート {edition}</h1>"
            f"<p>{mirror}<br>{credit} / {hyg_txt}</p>"
            f"<h2>結論サマリー</h2><table border='1' cellspacing='0' cellpadding='6' style='border-collapse:collapse;font-size:13px'>"
            f"<tr><th>銘柄</th><th>現在値</th><th>本物度</th><th>方向感</th><th>狙う壁＆RND1σ</th><th>集中満期日</th><th>判定</th></tr>{rows}</table>"
            f"{promoted_html}{cards}"
            f"<p style='color:#888;font-size:11px'>金額は全てUSD。データ: CBOE遅延(15分) / FRED / FINRA。投資助言ではありません。</p>"
            f"</body></html>")

def gemini_enhance_html(fallback_html, data_json):
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        return fallback_html
    try:
        prompt = ("以下のJSONデータだけを使い、数値を捏造せず、与えたHTMLレポートを読みやすく整形してHTMLのみ返してください。金額はUSDのみ。\n"
                  + json.dumps(data_json, ensure_ascii=False)[:12000])
        body = json.dumps({"contents": [{"parts": [{"text": prompt + "\n---HTML---\n" + fallback_html[:12000]}]}]}).encode()
        req = urllib.request.Request(
            f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={key}",
            data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            out = json.loads(resp.read().decode())
        text = out["candidates"][0]["content"]["parts"][0]["text"]
        return text if ("<html" in text.lower() or "<table" in text.lower()) else fallback_html
    except Exception as e:
        print(f"[WARN] Gemini failed, using fallback HTML: {e}", file=sys.stderr)
        return fallback_html

# ---------------- Gmail delivery ----------------
def send_via_resend(subject, html, to):
    key=os.environ.get("RESEND_API_KEY")
    if not key or not to: return False
    payload=json.dumps({"from":os.environ.get("RESEND_FROM","Options Report <onboarding@resend.dev>"),
                        "to":[to],"subject":subject,"html":html}).encode()
    req=urllib.request.Request("https://api.resend.com/emails", data=payload,
        headers={"Authorization":f"Bearer {key}","Content-Type":"application/json","User-Agent":"Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            print(f"[INFO] Sent via Resend to {to}: {resp.read().decode()[:120]}")
        return True
    except Exception as e:
        print(f"[WARN] Resend send failed: {e}", file=sys.stderr)
        return False

def send_gmail(subject, html):
    # Preferred path: Resend API (no Gmail app password needed)
    recipient=os.environ.get("RECIPIENT_EMAIL") or os.environ.get("GMAIL_ADDRESS")
    if os.environ.get("RESEND_API_KEY") and recipient:
        if send_via_resend(subject, html, recipient):
            return True
    import smtplib
    from email.mime.text import MIMEText
    from email.mime.multipart import MIMEMultipart
    user = os.environ.get("GMAIL_ADDRESS"); pw = os.environ.get("GMAIL_APP_PASSWORD")
    to = os.environ.get("RECIPIENT_EMAIL") or user
    if not user or not pw or not to:
        out = BASE_DIR / "latest_report.html"; out.write_text(html, encoding="utf-8")
        print(f"[INFO] Gmail secrets not set; saved report to {out}")
        return False
    msg = MIMEMultipart("alternative"); msg["Subject"] = subject; msg["From"] = user; msg["To"] = to
    msg.attach(MIMEText(html, "html", "utf-8"))
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(user, pw); s.sendmail(user, [to], msg.as_string())
    print(f"[INFO] Sent to {to}")
    return True

# ---------------- Prediction log ----------------
def append_predictions(results, edition_is_close=True):
    if not edition_is_close:
        return
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    exists = PREDICTIONS_CSV.exists()
    with open(PREDICTIONS_CSV, "a", newline="", encoding="utf-8") as f:
        cols = ["date", "ticker", "spot", "target_exp", "put_wall", "call_wall", "rnd_p16", "rnd_p84", "prob_in_range", "ticker_rank", "verdict"]
        w = csv.DictWriter(f, fieldnames=cols)
        if not exists:
            w.writeheader()
        today = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
        for r in results:
            w.writerow({"date": today, "ticker": r["ticker"], "spot": r["spot"], "target_exp": r["primary_target_exp"],
                        "put_wall": r["swing_put_wall"], "call_wall": r["swing_call_wall"], "rnd_p16": r["rnd_p16"],
                        "rnd_p84": r["rnd_p84"], "prob_in_range": r["prob_in_range_pct"], "ticker_rank": r["ticker_rank"], "verdict": r["verdict"]})

# ---------------- Time window (DST-proof) ----------------
def current_edition(manual=False):
    now_et = datetime.now(ZoneInfo("America/New_York"))
    hm = now_et.hour * 60 + now_et.minute
    if manual:
        return "手動実行版"
    if 9 * 60 + 45 <= hm <= 10 * 60 + 25:
        return "寄り後・初動版"
    if 17 * 60 + 15 <= hm <= 17 * 60 + 55:
        return "引け後確定・スイング版"
    return None

def is_close_edition(edition):
    return edition in ("引け後確定・スイング版", "手動実行版")

# ---------------- Main ----------------
def load_watchlist(path=None):
    p = Path(path) if path else BASE_DIR / "watchlist.json"
    return json.loads(p.read_text(encoding="utf-8"))

def run_pipeline(watchlist=None, manual=False, send=True):
    wl = watchlist or load_watchlist()
    core = wl.get("core", []); swing = wl.get("swing", []); scan = wl.get("scan", [])
    all_tickers = list(dict.fromkeys(core + swing + scan))
    macro = fetch_fred_hy_oas()
    short_ratios = fetch_finra_short_ratio(all_tickers)
    results_by = {}; errors = []
    for ticker in all_tickers:
        try:
            spot, contracts = fetch_cboe_chain(ticker)
            prev, _has = load_previous_snapshot(ticker)
            has_prior = merge_previous(contracts, prev)
            save_snapshot(ticker, contracts)
            res = analyse_ticker(ticker, spot, contracts, has_prior, short_ratios.get(ticker))
            results_by[ticker] = res
            print(f"[OK] {ticker} spot={spot} rank={res['ticker_rank']} score={res['ticker_conviction_score']}")
        except Exception as e:
            msg = f"{ticker}: 取得不可（未上場/ティッカー要確認）: {e}"
            errors.append(msg); print(f"[SKIP] {msg}", file=sys.stderr)
            continue
    main_results = [results_by[t] for t in core + swing if t in results_by]
    scan_candidates = [results_by[t] for t in scan if t in results_by and (results_by[t]["ticker_conviction_score"] >= 70 or results_by[t]["squeeze_risk"])]
    scan_candidates.sort(key=lambda r: r["ticker_conviction_score"], reverse=True)
    promoted = scan_candidates[:2]
    display = main_results + promoted
    mirror = semiconductor_mirror(results_by)
    edition = current_edition(manual=manual) or "手動実行版"
    html = build_fallback_html(display, promoted, macro, mirror, edition)
    html = gemini_enhance_html(html, {"results": display, "macro": macro, "mirror": mirror, "errors": errors})
    if send:
        send_gmail(f"[Options] {edition} {datetime.now(ZoneInfo('America/New_York')).date().isoformat()}", html)
    append_predictions(display, edition_is_close=is_close_edition(edition))
    summary = {"edition": edition, "results": display, "promoted": [r["ticker"] for r in promoted],
               "macro": macro, "mirror": mirror, "errors": errors}
    (BASE_DIR / "latest_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    return summary

def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    manual = ("--manual" in argv) or os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch" or os.environ.get("MANUAL_RUN") == "1"
    edition = current_edition(manual=manual)
    if edition is None:
        print("Outside ET delivery windows (09:45-10:25 / 17:15-17:55 ET). Exit 0.")
        return 0
    wl = None
    for a in argv:
        if a.startswith("--tickers="):
            lst = [x.strip().upper() for x in a.split("=", 1)[1].split(",") if x.strip()]
            wl = {"core": [], "swing": lst, "scan": []}
    run_pipeline(watchlist=wl, manual=manual, send=True)
    return 0

if __name__ == "__main__":
    raise SystemExit(main())

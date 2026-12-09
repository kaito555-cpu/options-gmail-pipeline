#!/usr/bin/env python3
"""Synthetic option-chain unit tests (spec section 5). No network."""
import sys
from datetime import date, timedelta
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import options_gmail_pipeline as P

SPOT = 100.0
TODAY = date.today()

def make_chain(spot=SPOT):
    contracts = []
    for dte in (7, 30, 45):
        exp = (TODAY + timedelta(days=dte)).isoformat()
        for strike in range(70, 135, 5):
            for typ in ("C", "P"):
                iv = 0.28 + abs(strike - spot) / spot * 0.35
                # simple mid via BS
                import math
                T = dte / 365.0
                price = float(P.bs_call_price(spot, strike, T, iv)) if typ == "C" else max(float(P.bs_call_price(spot, strike, T, iv)) - spot + strike * math.exp(-0.043 * T), 0.05)
                mid = max(price, 0.10)
                contracts.append({
                    "option": f"TEST{exp.replace('-','')[2:]}{typ}{int(strike*1000):08d}",
                    "exp": exp, "type": typ, "strike": float(strike), "iv": iv,
                    "oi": 5000, "vol": 100, "bid": round(mid * 0.98, 2), "ask": round(mid * 1.02, 2),
                    "mid": mid, "last": mid, "dte": dte, "T": T,
                    "delta_oi": None, "delta_iv": None,
                })
    return contracts

def test1_gamma_flip():
    contracts = make_chain()
    flip = P.compute_gamma_flip(SPOT, contracts)
    assert flip is not None, "gamma flip is None"
    assert SPOT * 0.78 <= flip <= SPOT * 1.22, f"flip out of grid range: {flip}"
    print(f"PASS 1 gamma_flip={flip:.2f} in [78,122]")

def genuine_contract():
    exp = (TODAY + timedelta(days=7)).isoformat()
    return {"option": "GOODC", "exp": exp, "type": "C", "strike": 110.0, "iv": 0.30,
            "oi": 2000, "vol": 5000, "bid": 9.8, "ask": 10.2, "mid": 10.0, "last": 10.2,
            "dte": 7, "T": 7/365.0, "delta_oi": 2000, "delta_iv": 0.01}

def test2_genuine_flow_S():
    contracts = make_chain() + [genuine_contract()]
    flows = P.analyse_flows(SPOT, contracts, has_prior=True)
    good = [f for f in flows if f["option"] == "GOODC"]
    assert good, "genuine flow not detected as candidate"
    assert good[0]["score"] >= 85 and good[0]["rank"] == "S", f"expected S, got {good[0]}"
    print(f"PASS 2 genuine flow score={good[0]['score']} rank=S reasons={good[0]['reasons']}")

def test3_fake_flow_C():
    exp = (TODAY + timedelta(days=7)).isoformat()
    fake_call = {"option": "FAKEC", "exp": exp, "type": "C", "strike": 70.0, "iv": 0.30,
                 "oi": 2000, "vol": 5000, "bid": 29.0, "ask": 31.0, "mid": 30.0, "last": 30.0,
                 "dte": 7, "T": 7/365.0, "delta_oi": 0, "delta_iv": 0.0}
    fake_put = {"option": "FAKEP", "exp": exp, "type": "P", "strike": 70.0, "iv": 0.30,
                "oi": 2000, "vol": 5000, "bid": 0.4, "ask": 0.6, "mid": 0.5, "last": 0.5,
                "dte": 7, "T": 7/365.0, "delta_oi": 0, "delta_iv": 0.0}
    contracts = [fake_call, fake_put]
    flows = P.analyse_flows(SPOT, contracts, has_prior=True)
    fake = [f for f in flows if f["option"] == "FAKEC"]
    assert fake, "fake flow not detected as candidate"
    assert fake[0]["score"] < 50 and fake[0]["rank"] == "C", f"expected C, got {fake[0]}"
    print(f"PASS 3 fake flow score={fake[0]['score']} rank=C reasons={fake[0]['reasons']}")

def test4_rnd_total():
    contracts = make_chain()
    primary = (TODAY + timedelta(days=7)).isoformat()
    rnd = P.compute_rnd(SPOT, contracts, primary, 90.0, 110.0)
    assert rnd["prob_total_pct"] is not None, "RND total missing"
    assert abs(rnd["prob_total_pct"] - 100.0) <= 0.5, f"RND total {rnd['prob_total_pct']}"
    assert rnd["rnd_p16"] < rnd["rnd_median"] < rnd["rnd_p84"], f"quantile order {rnd}"
    assert rnd["rnd_method"] in ("BL_SPLINE", "LOGNORMAL_FALLBACK")
    print(f"PASS 4 RND total={rnd['prob_total_pct']}% method={rnd['rnd_method']} p16={rnd['rnd_p16']} med={rnd['rnd_median']} p84={rnd['rnd_p84']} in_range={rnd['prob_in_range_pct']}%")

def test5_fake_ticker_resilience():
    real_fetch = P.fetch_cboe_chain
    def fake_fetch(ticker):
        if ticker == "FAKE_ANT":
            raise ValueError("no data / not listed")
        return SPOT, make_chain()
    P.fetch_cboe_chain = fake_fetch
    P.fetch_fred_hy_oas = lambda: {"hy_oas": 3.5, "hy_oas_5d_change_bps": 5.0, "credit_stress_flag": False}
    P.fetch_finra_short_ratio = lambda tickers: {t: 20.0 for t in tickers}
    try:
        summary = P.run_pipeline(watchlist={"core": [], "swing": ["NVDA", "FAKE_ANT"], "scan": ["SPY"]},
                                 manual=True, send=False)
    finally:
        P.fetch_cboe_chain = real_fetch
    tickers = [r["ticker"] for r in summary["results"]]
    assert "NVDA" in tickers, f"NVDA missing: {tickers}"
    assert any("FAKE_ANT" in e and "取得不可" in e for e in summary["errors"]), f"errors: {summary['errors']}"
    html = P.build_fallback_html(summary["results"], [], summary["macro"], summary["mirror"], "test")
    assert "<table" in html and "NVDA" in html, "HTML not generated correctly"
    print(f"PASS 5 fake ticker skipped, others completed, HTML OK. results={tickers} errors={summary['errors']}")

def test6_scan_promotion():
    real_fetch = P.fetch_cboe_chain
    def fake_fetch2(ticker):
        chain = make_chain()
        if ticker == "SPY":
            chain = chain + [genuine_contract()]
        return SPOT, chain
    P.fetch_cboe_chain = fake_fetch2
    P.fetch_fred_hy_oas = lambda: {"hy_oas": 3.5, "hy_oas_5d_change_bps": 5.0, "credit_stress_flag": False}
    P.fetch_finra_short_ratio = lambda tickers: {t: 20.0 for t in tickers}
    try:
        summary = P.run_pipeline(watchlist={"core": [], "swing": ["NVDA"], "scan": ["SPY"]}, manual=True, send=False)
    finally:
        P.fetch_cboe_chain = real_fetch
    assert "SPY" in summary["promoted"], f"promotion failed: {summary['promoted']}"
    print(f"PASS 6 scan promotion: SPY promoted (score>=70) promoted={summary['promoted']}")

if __name__ == "__main__":
    test1_gamma_flip(); test2_genuine_flow_S(); test3_fake_flow_C(); test4_rnd_total(); test5_fake_ticker_resilience(); test6_scan_promotion()
    print("ALL 6 TESTS PASSED")

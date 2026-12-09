#!/usr/bin/env python3
"""
evaluate_predictions.py
過去の予測ログ (data/logs/predictions.csv) と満期後の実株価を突合し、
1σレンジ的中率・Wall反発率・ランク別勝率差・Brier Score を算出する。

実株価の取得: CBOE遅延JSONの current_price を「現在価格」として使う簡易モードと、
--prices CSV (date,ticker,price / ticker,price) で満期時点価格を渡す正式モードに対応。
満期 (target_exp) を過ぎていない行は評価対象外 (pending) として数える。
"""
from __future__ import annotations
import argparse, csv, json, sys, urllib.request
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent
DEFAULT_LOG = BASE / "data" / "logs" / "predictions.csv"

def load_predictions(path):
    if not Path(path).exists():
        print(f"predictions.csv not found: {path}")
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))

def load_prices_csv(path):
    prices = {}
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            t = (row.get("ticker") or "").strip().upper()
            v = row.get("price") or row.get("close") or row.get("actual_price")
            if t and v:
                prices[t] = float(v)
    return prices

def fetch_spot_cboe(ticker):
    t = ticker.upper()
    if t in {"SPX","VIX","NDX","RUT"}:
        t = "_" + t
    url = f"https://cdn-api.cboe.com/api/global/delayed_quotes/options/{t}.json"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 evaluate/1.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode())["data"]
    return float(data.get("current_price") or data.get("close"))

def evaluate(rows, price_map, today=None):
    today = today or date.today()
    stats = {
        "total": len(rows), "evaluated": 0, "pending": 0, "no_price": 0,
        "in_range_hits": 0, "wall_bounce_hits": 0, "wall_checks": 0,
        "brier_sum": 0.0, "brier_n": 0,
    }
    by_rank = defaultdict(lambda: {"n": 0, "in_range": 0})
    for r in rows:
        try:
            exp = date.fromisoformat(r["target_exp"]) if r.get("target_exp") else None
        except ValueError:
            exp = None
        if exp and exp > today:
            stats["pending"] += 1
            continue
        ticker = (r.get("ticker") or "").upper()
        actual = price_map.get(ticker)
        if actual is None:
            stats["no_price"] += 1
            continue
        stats["evaluated"] += 1
        try:
            p16 = float(r["rnd_p16"]); p84 = float(r["rnd_p84"])
            prob = float(r["prob_in_range"]) / 100.0
        except (KeyError, TypeError, ValueError):
            continue
        in_range = p16 <= actual <= p84
        if in_range:
            stats["in_range_hits"] += 1
        # Brier Score for the binary event "price in 1-sigma range"
        stats["brier_sum"] += (prob - (1.0 if in_range else 0.0)) ** 2
        stats["brier_n"] += 1
        rank = r.get("ticker_rank") or "?"
        by_rank[rank]["n"] += 1
        by_rank[rank]["in_range"] += int(in_range)
        # Wall bounce: price stayed inside [put_wall, call_wall] when both exist
        try:
            pw = float(r["put_wall"]); cw = float(r["call_wall"])
            stats["wall_checks"] += 1
            if pw <= actual <= cw:
                stats["wall_bounce_hits"] += 1
        except (KeyError, TypeError, ValueError):
            pass
    ev = stats["evaluated"]
    out = {
        **stats,
        "range_hit_rate_pct": round(stats["in_range_hits"] / ev * 100, 2) if ev else None,
        "wall_bounce_rate_pct": round(stats["wall_bounce_hits"] / stats["wall_checks"] * 100, 2) if stats["wall_checks"] else None,
        "brier_score": round(stats["brier_sum"] / stats["brier_n"], 4) if stats["brier_n"] else None,
        "by_rank": {k: {"n": v["n"], "range_hit_rate_pct": round(v["in_range"] / v["n"] * 100, 2) if v["n"] else None}
                    for k, v in sorted(by_rank.items())},
    }
    # S/A vs C win-rate gap
    sa_n = sum(by_rank[r]["n"] for r in ("S", "A") if r in by_rank)
    sa_h = sum(by_rank[r]["in_range"] for r in ("S", "A") if r in by_rank)
    c_n = by_rank.get("C", {"n": 0, "in_range": 0})["n"]
    c_h = by_rank.get("C", {"n": 0, "in_range": 0})["in_range"]
    if sa_n and c_n:
        out["rank_SA_vs_C_gap_pct"] = round(sa_h / sa_n * 100 - c_h / c_n * 100, 2)
    return out

def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--log", default=str(DEFAULT_LOG))
    ap.add_argument("--prices", default=None, help="CSV with ticker,price (満期時点の実価格)")
    ap.add_argument("--fetch-live", action="store_true", help="CBOEから現在価格を取得して評価 (簡易)")
    args = ap.parse_args(argv)
    rows = load_predictions(args.log)
    if not rows:
        print("No predictions to evaluate yet.")
        return 0
    price_map = {}
    if args.prices:
        price_map = load_prices_csv(args.prices)
    elif args.fetch_live:
        for t in sorted({(r.get('ticker') or '').upper() for r in rows}):
            if not t:
                continue
            try:
                price_map[t] = fetch_spot_cboe(t)
            except Exception as e:
                print(f"[WARN] spot fetch failed {t}: {e}", file=sys.stderr)
    result = evaluate(rows, price_map)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0

if __name__ == "__main__":
    raise SystemExit(main())

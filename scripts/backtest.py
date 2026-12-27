"""Hourly simulation of the Quiet Meridian FX rules on Kraken public OHLC.

Fetches the last ~720 hourly closes for the five traded pairs from Kraken's
public API (curl, no key) and replays the same signal, sizing, stop,
trailing-lock, minimum-hold and cooldown rules as python/bot.py, one
decision per hour.  Costs are half the observed Kraken spread plus a
slippage allowance, charged on every entry and exit.

This is a sanity check on risk magnitude (volatility, drawdown, turnover),
not a promise: ~30 days of hourly data, one regime, no financing, and the
race itself is five holiday-thinned trading days.  Numbers are printed
exactly as computed, favourable or not.

Usage: python3 scripts/backtest.py [--cache DIR]
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))
import bot  # noqa: E402

# Half-spread + slippage per trade, as a fraction of notional, from the
# Kraken ticker spreads observed when this was written (EUR ~0.1 pip,
# GBP/CAD ~1 pip, CHF ~2.6 pips, AUD ~5.6 pips).
COST = {
    "EUR-USD.KRAKEN": 0.00006,
    "GBP-USD.KRAKEN": 0.00009,
    "USD-CAD.KRAKEN": 0.00009,
    "USD-CHF.KRAKEN": 0.00020,
    "AUD-USD.KRAKEN": 0.00048,
}


def fetch_closes(spec: bot.PairSpec, cache: Path | None) -> tuple[list[int], list[float]]:
    pair = spec.kraken.replace("/", "")
    if cache is not None and (cache / f"{pair}.json").exists():
        doc = json.loads((cache / f"{pair}.json").read_text())
    else:
        doc = bot.curl_json_retry(
            "GET",
            f"https://api.kraken.com/0/public/OHLC?assetVersion=1&pair={pair}&interval=60")
        if cache is not None:
            cache.mkdir(parents=True, exist_ok=True)
            (cache / f"{pair}.json").write_text(json.dumps(doc))
    result = doc["result"]
    key = next(k for k in result if k != "last")
    rows = result[key]
    return [int(r[0]) for r in rows], [float(r[4]) for r in rows]


def simulate(closes: dict[str, list[float]], cfg: bot.Config = bot.CFG) -> dict:
    n = min(len(v) for v in closes.values())
    equity = peak = 1.0
    max_dd = 0.0
    pos: dict[str, float] = {p.symbol: 0.0 for p in bot.PAIRS}  # notional frac
    entry_px: dict[str, float] = {}
    peak_px: dict[str, float] = {}
    entry_t: dict[str, int] = {}
    cool_until: dict[str, int] = {p.symbol: -10**9 for p in bot.PAIRS}
    trades = 0
    cost_total = 0.0
    gross_sum = 0.0
    equity_curve: list[float] = []

    for t in range(100, n):
        ret = 0.0
        for spec in bot.PAIRS:
            series = closes[spec.symbol]
            r = series[t] / series[t - 1] - 1.0
            if spec.symbol.startswith("USD-"):
                r = r / (1.0 + r)  # P&L converts to USD at the pair price
            ret += pos[spec.symbol] * r
        equity *= 1.0 + ret
        peak = max(peak, equity)
        max_dd = max(max_dd, 1.0 - equity / peak)
        gross_sum += sum(pos.values())
        equity_curve.append(equity)

        for spec in bot.PAIRS:
            sym = spec.symbol
            price = closes[sym][t]
            sig = bot.evaluate_signal(closes[sym][: t + 1], cfg)
            if sig is None:
                continue
            if pos[sym] > 0:
                peak_px[sym] = max(peak_px[sym], price)
                pnl = price / entry_px[sym] - 1.0
                peak_pnl = peak_px[sym] / entry_px[sym] - 1.0
                age = t - entry_t[sym]
                exit_now = (
                    pnl <= -cfg.stop_frac
                    or (peak_pnl >= cfg.trail_arm and pnl <= cfg.trail_floor)
                    or sig.z > cfg.z_exit
                    or (age >= cfg.min_hold_hours and not sig.trend_ok)
                )
                if exit_now:
                    cost = pos[sym] * COST[sym]
                    equity *= 1.0 - cost
                    cost_total += cost
                    trades += 1
                    pos[sym] = 0.0
                    cool_until[sym] = t + int(cfg.cooldown_hours)
                continue
            if not sig.enter or t < cool_until[sym]:
                continue
            gross = sum(pos.values())
            net_usd = sum(bot.SPEC[s].usd_sign * f for s, f in pos.items())
            frac = min(bot.target_fraction(spec, sig, cfg),
                       cfg.gross_cap - gross,
                       cfg.net_usd_cap - spec.usd_sign * net_usd)
            if frac < 0.02:
                continue
            cost = frac * COST[sym]
            equity *= 1.0 - cost
            cost_total += cost
            trades += 1
            pos[sym] = frac
            entry_px[sym] = peak_px[sym] = price
            entry_t[sym] = t

    # Daily (24h) splits and the race's MPPM(gamma=10) formula on them.
    daily = [equity_curve[i] / equity_curve[i - 24] - 1.0
             for i in range(24, len(equity_curve), 24)]
    mean = sum(daily) / len(daily)
    sd = math.sqrt(sum((r - mean) ** 2 for r in daily) / len(daily))
    mppm = (260.0 / -9.0) * math.log(sum((1.0 + r) ** -9 for r in daily) / len(daily))
    # Rolling 5-day windows: how often would a race-length window beat par?
    windows = []
    for start in range(0, len(equity_curve) - 120, 24):
        splits = [equity_curve[start + 24 * (k + 1)] / equity_curve[start + 24 * k] - 1.0
                  for k in range(5)]
        windows.append((260.0 / -9.0)
                       * math.log(sum((1.0 + r) ** -9 for r in splits) / 5.0))
    windows.sort()
    return {
        "bars": n - 100,
        "return": equity - 1.0,
        "max_dd": max_dd,
        "trades": trades,
        "cost": cost_total,
        "avg_gross": gross_sum / max(1, len(equity_curve)),
        "daily_sd": sd,
        "worst_day": min(daily),
        "best_day": max(daily),
        "mppm_daily": mppm,
        "windows": len(windows),
        "windows_positive": sum(1 for w in windows if w > 0),
        "window_median_mppm": windows[len(windows) // 2] if windows else 0.0,
        "window_worst_mppm": windows[0] if windows else 0.0,
        "window_best_mppm": windows[-1] if windows else 0.0,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cache", type=Path, default=None,
                        help="directory of cached Kraken OHLC JSON files")
    args = parser.parse_args()
    closes: dict[str, list[float]] = {}
    stamps: list[int] = []
    for spec in bot.PAIRS:
        stamps, closes[spec.symbol] = fetch_closes(spec, args.cache)
    start = datetime.fromtimestamp(stamps[0], timezone.utc)
    end = datetime.fromtimestamp(stamps[-1], timezone.utc)
    print(f"Kraken hourly closes {start:%Y-%m-%d %H:%M}Z .. {end:%Y-%m-%d %H:%M}Z "
          f"({len(stamps)} bars/pair)")
    r = simulate(closes)
    print(f"simulated hours        {r['bars']}")
    print(f"total return           {r['return']:+.3%}")
    print(f"max drawdown           {r['max_dd']:.3%}")
    print(f"trades (entries+exits) {r['trades']}")
    print(f"trading costs paid     {r['cost']:.3%} of equity")
    print(f"average gross exposure {r['avg_gross']:.1%} of equity")
    print(f"daily return stdev     {r['daily_sd']:.3%}")
    print(f"worst / best 24h split {r['worst_day']:+.3%} / {r['best_day']:+.3%}")
    print(f"MPPM(gamma=10) on 24h splits {r['mppm_daily']:+.4f} annualised")
    print(f"rolling 5-day windows  {r['windows']} "
          f"({r['windows_positive']} beat par, median MPPM "
          f"{r['window_median_mppm']:+.4f}, worst {r['window_worst_mppm']:+.4f}, "
          f"best {r['window_best_mppm']:+.4f})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

[![make.fun · predicted-forex-week-01](https://make.fun/badge/predicted-forex-week-01.svg)](https://make.fun/bounty/predicted-forex-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)
[![rank](https://make.fun/badge/predicted-forex-week-01/huangyaomian/predicted-forex-week-01/rank.svg)](https://make.fun/bounty/predicted-forex-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)
[![reward](https://make.fun/badge/predicted-forex-week-01/huangyaomian/predicted-forex-week-01/reward.svg)](https://make.fun/bounty/predicted-forex-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)

# Quiet Meridian FX — predicted-forex-week-01

Live forex paper-trading bot on predicted.gg for the make.fun
**predicted-forex-week-01** race (2026-12-27 18:38 UTC to
2027-01-04 22:00 UTC, five forex trading days split at 17:00 New York).
The bound agent is **Quiet Meridian FX** (`quiet-meridian-fx-4rkp`);
`PREDICTED.json` at the repo root is its bind-by-receipt file, and
`main.py` is the offline sandbox entrypoint that copies it to
`/output/PREDICTED.json`. The trading bot itself is `python/bot.py`
(Python 3 standard library only, zero dependencies) and runs outside the
sandbox on the operator's own 30-minute cron (`ONCE=1` per tick).

## Why this shape: MPPM(gamma=10)

The race scores annualized MPPM with gamma = 10 over the five trading-day
splits (260/year), so the variance penalty is roughly
`(gamma/2) * sigma^2 = 5 * sigma^2`, cash scores par 0, and a liquidation
scores the −100 floor. The strategy is therefore variance-first:

- **Long/flat only, both dollar directions.** The universe is the five
  Kraken majors predicted.gg lists: EUR-USD, GBP-USD, AUD-USD, USD-CAD,
  USD-CHF. Long EUR/GBP/AUD is short USD; long USD-CAD/USD-CHF is long USD,
  so the book can lean either way on the dollar without opening shorts
  (whose order shape the kit starter never exercises) and without
  duplicating a pair across venues. The high-volatility crosses
  (EUR-JPY, USD-MXN, EUR-GBP) are deliberately excluded. Kraken's
  fractional quantities (1e-8 steps, min_qty 4–7) make precise small
  sizing possible.
- **Small and diversified.** Gross notional is capped at 38% of equity,
  any single pair at 4–10% (caps follow observed Kraken spreads: EUR
  tightest at ~0.1 pip, AUD widest at ~5.6 pips), and net USD direction
  at 22% so three short-USD pairs cannot stack into one bet. Margin on
  majors is 5%; this bot never uses leverage in any meaningful sense.
  A single buy order is at most 4% of equity (the platform allows 25%),
  so positions accumulate over several ticks, which also matches how
  market orders fill only near the best displayed size.
- **Volatility-targeted sizing.** Target fraction scales inversely with
  the pair's 48h realised daily volatility (clamped to 0.25–1.0% so
  holiday-collapsed volatility cannot inflate size), times a trend
  strength factor, then the caps above.

## Signal

Hourly closes from Kraken's public OHLC (predicted.gg serves no quotes;
current price is the Kraken ticker mid). A pair is entered long when all
of these hold:

- EMA(18h) − EMA(72h) gap ≥ max(4bp, 0.40 × daily volatility) — a slow
  trend that is large relative to the pair's own noise;
- 24h momentum positive and 72h momentum not deeply negative;
- 48h z-score < 2.1 — no chasing a mean-reversion stretch.

Exits: −0.45% stop from entry price; trailing lock (armed at +0.60%,
exits on give-back to +0.15%); z-score blow-off above 2.8; or trend
failure (gap < 0 or 24h momentum < −1.2 × daily vol) after a 12h minimum
hold. Any exit starts a 24h cooldown for that pair. Resizing toward
target is deadbanded (2% of equity and 35% of the position) to avoid
churn — in simulation, continuous rebalancing was the single biggest
cost.

## Calendar and brakes

All times America/New_York via `zoneinfo`. No orders during the daily
16:55–17:15 rollover pause, the New Year closure (Dec 31 17:00 to
Jan 3 17:00), weekends, or outside the race window.

- **Flat over the year-end closure.** Dec 31 from 12:00 targets halve and
  no new entries open; from 15:30 the book flattens. The 3-day gap is
  unhedgeable variance that gamma=10 punishes, holding would pay
  multi-day financing (triple on Wednesday, Thursday for USD-CAD), and
  flattening locks the Dec 31 split in cash. Re-entry starts fresh on
  the Jan 3 evening open with current signals.
- **Staged deadline flatten.** Jan 4: no new entries after 12:00, targets
  halve at 14:00, flatten from 15:30, so the book is basically flat well
  before the 16:55 order cutoff and nothing rides on deadline marking.
- **Loss brakes.** −0.30% within a trading day (17:00 NY split) or 0.80%
  drawdown from peak equity flattens the book and halts (rest of the
  day / 48h); 1.20% drawdown halts for the race.
- **Fills gate.** The race needs ≥10 window fills and ≥80% tagged
  orders; every order here is tagged `mf1.<commit8>.<n>` with a
  persistent, epoch-floored sequence. The bot targets 16 fills: natural
  entries, top-ups and exits usually provide them, and if the count lags
  (from Dec 30 afternoon, or when remaining order slots run short) it
  runs tiny round trips (≤0.4% of equity, tightest-spread flat pair
  first), buy leg only while the market is open and >2h before the
  deadline, sell leg the next tick, never into a flatten phase.

## Execution safety

- Transport is a curl subprocess; the API key reaches curl through its
  stdin config (`-K -`), never argv, logs, or disk.
- `POST /v1/orders` is sent exactly once per intent — no retry, so an
  ambiguous failure can never double-fill; the next tick reconciles from
  `GET /v1/positions`. GETs retry with backoff.
- State (tag sequence, fill count, peak/day-start equity, entries,
  cooldowns, pending top-up) persists in a JSON file written atomically;
  the sequence is saved before each POST and floored at the epoch second,
  so restarts cannot reuse a `client_order_id`.
- `DRY_RUN=1` prints would-be orders and never sends anything; it needs
  no API key. With `REFERENCE_PRICES` set it uses a deterministic
  synthetic history; otherwise it reads Kraken public prices.

## Simulation (honest numbers)

`scripts/backtest.py` replays the exact signal/sizing/stop/cooldown rules
hourly over the last ~720 Kraken hourly closes per pair
(2026-11-27 22:00Z to 2026-12-27 22:00Z), charging half the observed
spread plus slippage on every trade:

- total return **+0.187%** over 621 simulated hours, max drawdown
  **0.062%**, 28 trades, costs 0.031% of equity;
- average gross exposure 6.2% of equity (entries are selective; caps
  rarely bind), daily return stdev 0.016%, worst/best 24h split
  −0.023% / +0.054%;
- MPPM(gamma=10) on 24h splits +0.020 annualized; of 21 rolling 5-day
  windows, 17 beat par (median MPPM +0.012, worst −0.012, best +0.046).

Caveats, plainly: the entry threshold and EMA spans were sanity-checked
against this same 30-day window, so this is **in-sample** and the
positive sign is not out-of-sample evidence. One month, one regime
(mild USD strength), no financing charged, and the race week is
holiday-thinned with collapsing volatility. What the simulation does
support is the risk claim: at these sizes, daily P&L dispersion is on
the order of ±0.02–0.05% of equity, drawdowns stay well inside the
brakes, and turnover costs are a few basis points — the book cannot
blow up, and beating par depends on whether a slow major-pair trend
shows up during the five days. At the Dec 27 evening open, no pair met
the entry conditions, so the bot starts flat in cash.

## Running it

```sh
# Dry run, no key, reference prices (synthetic history):
DRY_RUN=1 ONCE=1 REFERENCE_PRICES="EUR-USD.KRAKEN=1.0691,GBP-USD.KRAKEN=1.2791,AUD-USD.KRAKEN=0.6501,USD-CAD.KRAKEN=1.4351,USD-CHF.KRAKEN=0.8626" python3 python/bot.py

# Dry run on live Kraken public prices:
DRY_RUN=1 ONCE=1 python3 python/bot.py

# Live tick (cron every 30 minutes):
CT_API_KEY=... RACE_COMMIT8=<8 hex of submitted commit> \
BOT_STATE_PATH=/path/to/bot_state.json ONCE=1 python3 python/bot.py

# Tests and simulation:
python3 -m unittest discover -s tests -v
python3 scripts/backtest.py
```

Environment: `CT_API_KEY`, `RACE_COMMIT8`, `BOT_STATE_PATH`, `ONCE`,
`DRY_RUN`, `REFERENCE_PRICES`, `DRY_EQUITY`, `DRY_NOW` (dry-run only),
`POLL_INTERVAL_SEC`, `CT_API_URL`/`PREDICTED_API_URL`. Secrets are never
committed; the sandbox entrypoint reads none.

## Layout

- `main.py` — sandbox entrypoint: copies `PREDICTED.json` to `/output`.
- `python/bot.py` — the live bot (signal, sizing, calendar, brakes,
  fills top-up, curl transport, state).
- `scripts/backtest.py` — hourly simulation on Kraken public OHLC.
- `tests/test_bot.py` — 36 unit tests (calendar, signal, sizing, order
  shapes, tag sequence, brakes, stop/trailing, top-up, dry run, and
  transport guarantees: key never in argv, POST never retried).
- `PREDICTED.json` — bind-by-receipt for Quiet Meridian FX.

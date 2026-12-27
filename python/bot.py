"""Quiet Meridian FX — live forex bot for predicted-forex-week-01.

Runs outside the make.fun sandbox on the operator's own machine (30-minute
cron ticks, ONCE=1) against https://api.predicted.gg, tagging every race
order ``mf1.<commit8>.<n>``.  Python 3 standard library only.

Strategy in one paragraph
-------------------------
Long/flat trend following on the five Kraken majors listed by predicted.gg
(EUR-USD, GBP-USD, AUD-USD, USD-CAD, USD-CHF).  Long EUR/GBP/AUD is short
USD and long USD-CAD/USD-CHF is long USD, so the book can express either
dollar direction without ever opening a short position (whose order shape
is not exercised by the kit starter) and without duplicating a pair across
venues.  Entries need a slow EMA trend (18h vs 72h) that is large relative
to the pair's own daily volatility, positive 24h momentum, and no
mean-reversion stretch (48h z-score below 2.1).  Position size is
volatility-targeted with hard per-pair caps, a 38% gross cap and a 22%
net-USD cap.  Exits: -0.45% stop, trailing give-back lock, stretch blow-off,
or trend failure after a 12h minimum hold; 24h cooldown after any exit.

The race is scored by annualized MPPM(gamma=10) over five forex trading
days (17:00 New York splits, 260/year), so variance is punished roughly
five times its square and cash scores par 0.  Everything here is sized for
that: small gross, no leverage to speak of (margin is 5% on majors, we use
at most 38% notional), a -0.30% trading-day loss brake and a 0.80%
drawdown brake that flatten and halt, a flat book over the New Year closure
(Dec 31 17:00 NY to Jan 3 17:00 NY, avoiding the unhedgeable gap and
multi-day financing), and a staged flatten on the final day so nothing is
left to deadline mark-to-market.

Transport is a curl subprocess (never urllib: on the operator's VM egress
urllib truncates large responses).  The API key reaches curl through its
stdin config (``-K -``), never argv, logs, or disk.  POST /v1/orders is
sent exactly once per intent (no retry — the next tick reconciles from
GET /v1/positions); GETs retry with backoff.

Environment
-----------
CT_API_KEY        predicted.gg agent key (not needed in DRY_RUN)
RACE_COMMIT8      first 8 hex chars of the submitted commit (tag prefix)
BOT_STATE_PATH    state JSON path (default ./bot_state.json)
ONCE              "1" = one tick and exit (cron mode)
DRY_RUN           "1" = print would-be orders, never POST, no key needed
REFERENCE_PRICES  "EUR-USD.KRAKEN=1.0691,..." or JSON map; overrides the
                  Kraken ticker mid (history still comes from Kraken OHLC,
                  except in DRY_RUN where a deterministic synthetic history
                  is generated around the reference prices)
DRY_EQUITY        synthetic equity for DRY_RUN (default 100000)
DRY_NOW           ISO timestamp override, honoured only in DRY_RUN
POLL_INTERVAL_SEC loop sleep when ONCE is not set (default 1800)
CT_API_URL / PREDICTED_API_URL   API base (default https://api.predicted.gg)
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
ASSET_CLASS = "fx"
TIME_IN_FORCE = "gtc"
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")
TAG_RE = re.compile(r"^mf1\.[0-9a-f]{8}\.[0-9]+$")

RACE_OPEN = datetime(2026, 12, 27, 18, 38, tzinfo=timezone.utc)
DEADLINE = datetime(2027, 1, 4, 22, 0, tzinfo=timezone.utc)  # Jan 4 17:00 NY
YEAR_END_CLOSE = datetime(2026, 12, 31, 17, 0, tzinfo=NY)
YEAR_END_REOPEN = datetime(2027, 1, 3, 17, 0, tzinfo=NY)
FILLS_TARGET = 16
FILLS_GATE = 10


@dataclass(frozen=True)
class PairSpec:
    symbol: str          # predicted.gg symbol, e.g. EUR-USD.KRAKEN
    kraken: str          # Kraken pair key, e.g. EUR/USD
    cap_frac: float      # max notional as a fraction of equity
    min_qty: float       # predicted.gg min_qty (base currency)
    usd_sign: int        # +1 if long this pair is long USD, else -1


# Only the KRAKEN majors: fractional qty (1e-8 steps) and tiny min_qty make
# precise small sizing possible, one venue means no duplicated exposure,
# and the high-volatility crosses (EUR-JPY, USD-MXN, EUR-GBP) are left out.
# Caps follow observed Kraken spreads (EUR tightest, AUD widest).
PAIRS: tuple[PairSpec, ...] = (
    PairSpec("EUR-USD.KRAKEN", "EUR/USD", 0.10, 4.0, -1),
    PairSpec("GBP-USD.KRAKEN", "GBP/USD", 0.09, 4.0, -1),
    PairSpec("USD-CAD.KRAKEN", "USD/CAD", 0.09, 5.0, +1),
    PairSpec("USD-CHF.KRAKEN", "USD/CHF", 0.06, 5.0, +1),
    PairSpec("AUD-USD.KRAKEN", "AUD/USD", 0.04, 7.0, -1),
)
SPEC = {p.symbol: p for p in PAIRS}
TOPUP_ORDER = ("EUR-USD.KRAKEN", "GBP-USD.KRAKEN", "USD-CAD.KRAKEN",
               "USD-CHF.KRAKEN", "AUD-USD.KRAKEN")


@dataclass(frozen=True)
class Config:
    gross_cap: float = 0.38          # total notional / equity
    net_usd_cap: float = 0.22        # |net USD direction| / equity
    order_cap: float = 0.04          # max buy notional per order / equity
    base_frac: float = 0.10          # vol-target base before caps
    vol_ref: float = 0.0038          # reference daily vol for sizing
    vol_floor: float = 0.0025        # sizing vol clamp (holiday vol collapses)
    vol_ceil: float = 0.010
    entry_k: float = 0.40            # EMA gap must exceed k * daily vol ...
    entry_floor: float = 0.0004      # ... and at least 4bp
    z_entry_max: float = 2.1         # no chasing a stretched move
    z_exit: float = 2.8              # blow-off exit
    stop_frac: float = 0.0045        # per-position stop from entry price
    trail_arm: float = 0.0060        # trailing lock arms at +0.60% ...
    trail_floor: float = 0.0015      # ... and exits if it falls back to +0.15%
    min_hold_hours: float = 12.0
    cooldown_hours: float = 24.0
    resize_deadband_frac: float = 0.02   # of equity, and 35% of position
    day_loss_brake: float = 0.0030   # -0.30% in a trading day: flatten+halt
    dd_brake: float = 0.0080         # 0.80% drawdown: flatten+halt 48h
    dd_hard: float = 0.0120          # 1.20% drawdown: halt for the race
    min_trade_frac: float = 0.0015   # smallest strategy order / equity


CFG = Config()


# --------------------------------------------------------------------------
# Calendar: forex trading days end 17:00 New York; daily rollover pause
# 16:55-17:15 NY; closed Dec 31 17:00 NY -> Jan 3 17:00 NY.
# --------------------------------------------------------------------------

def _ny(now: datetime) -> datetime:
    return now.astimezone(NY)


def in_rollover_pause(now: datetime) -> bool:
    t = _ny(now)
    mins = t.hour * 60 + t.minute
    return 16 * 60 + 55 <= mins < 17 * 60 + 15


def market_open(now: datetime) -> bool:
    """True when predicted.gg accepts fx orders at ``now`` (aware datetime)."""
    if now < RACE_OPEN or now >= DEADLINE:
        return False
    if YEAR_END_CLOSE <= _ny(now) < YEAR_END_REOPEN:
        return False
    if in_rollover_pause(now):
        return False
    t = _ny(now)
    wd = t.weekday()  # Mon=0 .. Sun=6
    if wd == 5:                       # Saturday
        return False
    if wd == 6 and t.hour < 17:       # Sunday before the 17:00 open
        return False
    if wd == 4 and t.hour >= 17:      # Friday after the 17:00 close
        return False
    return True


def trading_day_key(now: datetime) -> str:
    """The 17:00-NY split this moment belongs to (date of the split)."""
    t = _ny(now)
    day = t.date() + timedelta(days=1) if t.hour >= 17 else t.date()
    return day.isoformat()


@dataclass(frozen=True)
class Phase:
    name: str
    scale: float        # multiplier on target fractions
    allow_new: bool
    flatten: bool


def phase_at(now: datetime) -> Phase:
    """Calendar de-risking schedule (all times New York)."""
    t = _ny(now)
    dec31 = (t.year, t.month, t.day) == (2026, 12, 31)
    jan4 = (t.year, t.month, t.day) == (2027, 1, 4)
    mins = t.hour * 60 + t.minute
    if dec31 and mins >= 15 * 60 + 30:
        # Flat before the year-end closure: no gap risk, no multi-day
        # financing, and the Dec 31 split is locked in cash.
        return Phase("yearend-flatten", 0.0, False, True)
    if dec31 and mins >= 12 * 60:
        return Phase("yearend-trim", 0.5, False, False)
    if jan4 and mins >= 15 * 60 + 30:
        # Basically flat by 16:30 NY; nothing left to deadline marking.
        return Phase("deadline-flatten", 0.0, False, True)
    if jan4 and mins >= 14 * 60:
        return Phase("deadline-trim", 0.5, False, False)
    if jan4 and mins >= 12 * 60:
        return Phase("deadline-no-new", 1.0, False, False)
    return Phase("normal", 1.0, True, False)


def remaining_open_slots(now: datetime, slot_minutes: int = 30) -> int:
    """30-minute order slots left before the fills top-up buy cutoff.

    The buy leg of a top-up round trip is only allowed while the market is
    open and more than 2h before the deadline, so slots stop at
    DEADLINE - 2h.
    """
    cutoff = DEADLINE - timedelta(hours=2)
    if now >= cutoff:
        return 0
    slots = 0
    t = now
    step = timedelta(minutes=slot_minutes)
    while t < cutoff:
        if market_open(t):
            slots += 1
        t += step
    return slots


def topup_due(now: datetime, fills: int) -> bool:
    """Whether a fills top-up round trip should start this tick."""
    if fills >= FILLS_TARGET:
        return False
    if not market_open(now):
        return False
    if now >= DEADLINE - timedelta(hours=2):
        return False  # buy leg needs >2h to the deadline
    # From Dec 30 afternoon, top up steadily rather than scrambling on Jan 4.
    if _ny(now) >= datetime(2026, 12, 30, 14, 0, tzinfo=NY):
        return True
    needed = FILLS_TARGET - fills
    return remaining_open_slots(now) <= needed * 4


# --------------------------------------------------------------------------
# Signal and sizing (pure functions; the backtest reuses them)
# --------------------------------------------------------------------------

def ema(values: list[float], period: int) -> float:
    alpha = 2.0 / (period + 1.0)
    out = values[0]
    for v in values[1:]:
        out = alpha * v + (1.0 - alpha) * out
    return out


def _pstdev(values: list[float]) -> float:
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    return math.sqrt(sum((v - mean) ** 2 for v in values) / len(values))


@dataclass(frozen=True)
class Signal:
    price: float
    gap: float        # (EMA18 - EMA72) / price, hourly closes
    mom24: float
    mom72: float
    daily_vol: float  # 48h realised, scaled to a day, unclamped
    z: float          # stretch vs 48h mean
    enter: bool
    trend_ok: bool    # weaker condition for holding an open position


def evaluate_signal(closes: list[float], cfg: Config = CFG) -> Optional[Signal]:
    if len(closes) < 100 or closes[-1] <= 0:
        return None
    price = closes[-1]
    gap = (ema(closes[-144:], 18) - ema(closes[-144:], 72)) / price
    mom24 = price / closes[-25] - 1.0
    mom72 = price / closes[-73] - 1.0
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(len(closes) - 48, len(closes))]
    daily_vol = _pstdev(rets) * math.sqrt(24.0)
    window = closes[-48:]
    sd = _pstdev(window) or price * 0.001
    z = (price - sum(window) / len(window)) / sd
    enter = (
        gap >= max(cfg.entry_floor, cfg.entry_k * daily_vol)
        and mom24 > 0.0
        and mom72 > -0.5 * daily_vol
        and z < cfg.z_entry_max
    )
    trend_ok = gap >= 0.0 and mom24 > -1.2 * daily_vol and z < cfg.z_exit
    return Signal(price, gap, mom24, mom72, daily_vol, z, enter, trend_ok)


def target_fraction(spec: PairSpec, sig: Signal, cfg: Config = CFG) -> float:
    """Volatility-targeted notional fraction for a fresh entry."""
    vol = min(cfg.vol_ceil, max(cfg.vol_floor, sig.daily_vol))
    strength = min(1.0, 0.6 + sig.gap / (2.5 * max(sig.daily_vol, 0.0012)))
    return min(spec.cap_frac, cfg.base_frac * (cfg.vol_ref / vol) * strength)


def unit_value_usd(symbol: str, price: float) -> float:
    """USD value of one base-currency unit (EUR-USD: price; USD-CAD: 1)."""
    base, _, quote = symbol.split(".")[0].partition("-")
    if quote == "USD":
        return price
    if base == "USD":
        return 1.0
    raise ValueError(f"{symbol} has no USD side")


def format_qty(qty: float) -> str:
    """Plain decimal string, floored to the 1e-8 qty increment."""
    floored = math.floor(qty * 1e8 + 1e-6) / 1e8
    text = f"{floored:.8f}".rstrip("0").rstrip(".")
    return text or "0"


def build_buy_order(commit8: str, seq: int, symbol: str, notional: float) -> dict[str, Any]:
    return {
        "client_order_id": f"mf1.{commit8}.{seq}",
        "symbol": symbol,
        "asset_class": ASSET_CLASS,
        "side": "buy",
        "type": "market",
        "notional": f"{notional:.2f}",
        "time_in_force": TIME_IN_FORCE,
    }


def build_sell_order(commit8: str, seq: int, symbol: str, qty_text: str) -> dict[str, Any]:
    return {
        "client_order_id": f"mf1.{commit8}.{seq}",
        "symbol": symbol,
        "asset_class": ASSET_CLASS,
        "side": "sell",
        "type": "market",
        "qty": qty_text,
        "time_in_force": TIME_IN_FORCE,
    }


def parse_reference_prices(raw: str) -> dict[str, float]:
    out: dict[str, float] = {}
    raw = (raw or "").strip()
    if not raw:
        return out
    if raw.startswith("{"):
        doc = json.loads(raw)
        items = doc.items() if isinstance(doc, dict) else []
    else:
        items = (part.split("=", 1) for part in raw.split(",") if "=" in part)
    for key, val in items:
        num = float(val)
        if math.isfinite(num) and num > 0:
            out[str(key).strip()] = num
    return out


def synthetic_history(symbol: str, price: float, bars: int = 160) -> list[float]:
    """Deterministic dry-run history around a reference price.

    EUR-USD and USD-CAD drift up, AUD-USD and USD-CHF drift down, GBP-USD
    is flat, so a reference-priced dry run exercises entries and holds.
    Only ever used in DRY_RUN.
    """
    drift = {"EUR-USD.KRAKEN": 0.006, "USD-CAD.KRAKEN": 0.005,
             "GBP-USD.KRAKEN": 0.0, "AUD-USD.KRAKEN": -0.005,
             "USD-CHF.KRAKEN": -0.004}.get(symbol, 0.0)
    closes = []
    for i in range(bars):
        frac = i / (bars - 1)
        wiggle = 0.0004 * math.sin(i / 5.0)
        closes.append(price * math.exp(-drift * (1.0 - frac) + wiggle * (1.0 - frac)))
    closes[-1] = price
    return closes


# --------------------------------------------------------------------------
# Transport: curl subprocess, key via stdin config, POST never retried
# --------------------------------------------------------------------------

class TransportError(RuntimeError):
    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


def _config_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def curl_json(method: str, url: str, payload: Optional[dict[str, Any]] = None,
              api_key: str = "", timeout_sec: int = 30,
              runner: Callable[..., Any] = subprocess.run) -> Any:
    """One HTTP JSON call via curl.  Raises TransportError on any failure.

    The Authorization header travels in curl's stdin config (-K -), never
    in argv.  A JSON payload goes through a temp file (it holds no secret).
    """
    args = ["curl", "-sS", "-m", str(timeout_sec), "-X", method,
            "-H", "Accept: application/json",
            "-H", "Content-Type: application/json",
            "-H", "User-Agent: quiet-meridian-fx/1.0",
            "-w", "\n%{http_code}"]
    config = ""
    if api_key:
        config = f'header = "Authorization: Bearer {_config_escape(api_key)}"\n'
        args += ["-K", "-"]
    tmp_path = None
    try:
        if payload is not None:
            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
                json.dump(payload, fh)
                tmp_path = fh.name
            args += ["--data-binary", f"@{tmp_path}"]
        args.append(url)
        try:
            proc = runner(args, input=config, capture_output=True, text=True,
                          timeout=timeout_sec + 10)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise TransportError(f"curl failed to run for {method} {url}: {exc}") from exc
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    out = proc.stdout or ""
    body, _, status_text = out.rpartition("\n")
    try:
        status = int(status_text.strip())
    except ValueError:
        raise TransportError(f"curl returned no HTTP status for {method} {url}: "
                             f"{(proc.stderr or out)[:200]}")
    if proc.returncode != 0 and status == 0:
        raise TransportError(f"curl error rc={proc.returncode} for {method} {url}: "
                             f"{(proc.stderr or '')[:200]}")
    if not (200 <= status < 300):
        raise TransportError(f"HTTP {status} {method} {url}: {body[:300]}", status=status)
    try:
        return json.loads(body) if body.strip() else {}
    except json.JSONDecodeError as exc:
        raise TransportError(f"non-JSON response for {method} {url}: {body[:200]}") from exc


def curl_json_retry(method: str, url: str, attempts: int = 3,
                    sleeper: Callable[[float], None] = time.sleep, **kwargs: Any) -> Any:
    """GET-style retry with backoff.  Never use this for order POSTs."""
    last: Optional[Exception] = None
    for attempt in range(attempts):
        try:
            return curl_json(method, url, **kwargs)
        except TransportError as exc:
            last = exc
            if attempt + 1 < attempts:
                sleeper(1.0 * (attempt + 1))
    assert last is not None
    raise last


class PredictedClient:
    def __init__(self, base_url: str, api_key: str):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key

    def get_account(self) -> dict[str, Any]:
        data = curl_json_retry("GET", f"{self.base_url}/v1/account", api_key=self.api_key)
        return data if isinstance(data, dict) else {}

    def get_positions(self) -> dict[str, dict[str, Any]]:
        data = curl_json_retry("GET", f"{self.base_url}/v1/positions", api_key=self.api_key)
        return parse_positions(data)

    def post_order(self, order: dict[str, Any]) -> dict[str, Any]:
        # Single attempt, deliberately: a retry could double-fill.  The
        # next tick reconciles from positions.
        data = curl_json("POST", f"{self.base_url}/v1/orders",
                         payload=order, api_key=self.api_key)
        return data if isinstance(data, dict) else {}


def parse_positions(payload: Any) -> dict[str, dict[str, Any]]:
    items: Any = []
    if isinstance(payload, dict):
        items = payload.get("items") or payload.get("positions") or []
    elif isinstance(payload, list):
        items = payload
    out: dict[str, dict[str, Any]] = {}
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or not item.get("symbol"):
            continue
        try:
            qty = float(item.get("qty") or 0.0)
        except (TypeError, ValueError):
            continue
        entry = None
        for key in ("avg_entry_price", "entry_price", "average_price", "cost_basis_price"):
            try:
                if item.get(key) is not None:
                    entry = float(item[key])
                    break
            except (TypeError, ValueError):
                pass
        out[str(item["symbol"])] = {
            "qty": qty,
            "qty_text": str(item.get("qty") or "0"),
            "entry_price": entry,
        }
    return out


def parse_equity(account: dict[str, Any]) -> float:
    for key in ("equity", "account_equity", "balance", "cash_balance", "cash"):
        try:
            val = float(account.get(key))
        except (TypeError, ValueError):
            continue
        if math.isfinite(val) and val > 0:
            return val
    raise RuntimeError(f"account equity unavailable in keys {sorted(account)[:12]}")


class KrakenFeed:
    """Public Kraken ticker mids + hourly OHLC closes (no key)."""

    TICKER = "https://api.kraken.com/0/public/Ticker?assetVersion=1&pair={pairs}"
    OHLC = "https://api.kraken.com/0/public/OHLC?assetVersion=1&pair={pair}&interval=60"

    def __init__(self, reference_prices: Optional[dict[str, float]] = None):
        self.reference = reference_prices or {}

    def snapshot(self) -> tuple[dict[str, float], dict[str, list[float]]]:
        prices: dict[str, float] = {}
        query = ",".join(p.kraken.replace("/", "") for p in PAIRS)
        doc = curl_json_retry("GET", self.TICKER.format(pairs=query))
        result = doc.get("result") if isinstance(doc, dict) else None
        if not result:
            raise TransportError(f"Kraken ticker: {(doc or {}).get('error')}")
        for spec in PAIRS:
            tick = result.get(spec.kraken)
            if tick:
                ask, bid = float(tick["a"][0]), float(tick["b"][0])
                if ask > 0 and bid > 0:
                    prices[spec.symbol] = (ask + bid) / 2.0
        histories: dict[str, list[float]] = {}
        for spec in PAIRS:
            doc = curl_json_retry(
                "GET", self.OHLC.format(pair=spec.kraken.replace("/", "")))
            result = doc.get("result") if isinstance(doc, dict) else None
            if not result:
                continue
            key = next((k for k in result if k != "last"), None)
            if key is None:
                continue
            closes = [float(row[4]) for row in result[key] if float(row[4]) > 0]
            if closes:
                histories[spec.symbol] = closes
        for symbol, price in self.reference.items():
            if symbol in SPEC:
                prices[symbol] = price
        for symbol, closes in histories.items():
            if symbol in prices:
                closes.append(prices[symbol])
        return prices, histories


# --------------------------------------------------------------------------
# Persistent state
# --------------------------------------------------------------------------

class StateStore:
    """JSON state, written atomically (tmp + replace).

    ``seq`` (the <n> in mf1.<commit8>.<n>) is floored at the current epoch
    second on load and persisted *before* each order POST, so a crash or a
    lost state file can never reuse a client_order_id.
    """

    def __init__(self, path: Optional[Path], now: Optional[datetime] = None):
        self.path = path
        self.data: dict[str, Any] = {
            "seq": 0, "fills": 0, "peak_equity": 0.0,
            "day_key": "", "day_start_equity": 0.0,
            "halt_until": "", "hard_halt": False,
            "entries": {}, "cooldowns": {}, "pending_topup": None,
        }
        if path is not None and path.exists():
            try:
                loaded = json.loads(path.read_text())
                if isinstance(loaded, dict):
                    self.data.update(loaded)
            except (OSError, json.JSONDecodeError):
                pass  # epoch floor below still protects seq uniqueness
        epoch = int((now or datetime.now(timezone.utc)).timestamp())
        self.data["seq"] = max(int(self.data.get("seq") or 0), epoch)

    def save(self) -> None:
        if self.path is None:
            return
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.data, indent=1, sort_keys=True))
        tmp.replace(self.path)

    def next_seq(self) -> int:
        self.data["seq"] = int(self.data["seq"]) + 1
        self.save()  # persist before the POST that uses it
        return int(self.data["seq"])


# --------------------------------------------------------------------------
# One tick
# --------------------------------------------------------------------------

@dataclass
class Tick:
    client: Any
    feed: Any
    store: StateStore
    commit8: str
    dry: bool = False
    cfg: Config = CFG
    log: Callable[[str], None] = field(default=lambda msg: print(msg, flush=True))
    summary: dict[str, Any] = field(default_factory=dict)

    # -- order plumbing ----------------------------------------------------
    def _send(self, order: dict[str, Any], why: str) -> bool:
        """POST once; count a fill only on evidence of one.  Returns filled."""
        tag = order["client_order_id"]
        size = order.get("notional") and f"${order['notional']}" or f"qty {order.get('qty')}"
        if self.dry:
            self.log(f"DRY would {order['side']} {size} {order['symbol']} "
                     f"id={tag} ({why})")
            self.store.data["fills"] = int(self.store.data["fills"]) + 1
            self.summary.setdefault("orders", []).append(order)
            return True
        try:
            resp = self.client.post_order(order)
        except Exception as exc:  # refused or ambiguous: never retry a POST
            self.log(f"order not confirmed {order['side']} {size} {order['symbol']} "
                     f"id={tag} ({why}): {exc} — reconciling next tick")
            return False
        accepted = resp.get("order") if isinstance(resp.get("order"), dict) else resp
        filled_qty = accepted.get("filled_qty") if isinstance(accepted, dict) else None
        status = accepted.get("status") if isinstance(accepted, dict) else None
        filled = True
        if filled_qty is not None:
            try:
                filled = float(filled_qty) > 0
            except (TypeError, ValueError):
                filled = status in ("filled", "partially_filled")
        if filled:
            self.store.data["fills"] = int(self.store.data["fills"]) + 1
            self.store.save()
        self.log(f"{order['side']} {size} {order['symbol']} id={tag} "
                 f"status={status} filled={filled} ({why})")
        self.summary.setdefault("orders", []).append(order)
        return filled

    def _buy(self, symbol: str, notional: float, why: str) -> bool:
        order = build_buy_order(self.commit8, self.store.next_seq(), symbol, notional)
        return self._send(order, why)

    def _sell(self, symbol: str, qty_text: str, why: str) -> bool:
        order = build_sell_order(self.commit8, self.store.next_seq(), symbol, qty_text)
        return self._send(order, why)

    def _flatten(self, positions: dict[str, dict[str, Any]], why: str) -> None:
        for symbol, pos in sorted(positions.items()):
            if pos["qty"] > 0:
                self._sell(symbol, pos["qty_text"], why)
                self._forget_entry(symbol)

    def _forget_entry(self, symbol: str) -> None:
        self.store.data["entries"].pop(symbol, None)

    # -- main --------------------------------------------------------------
    def run(self, now: Optional[datetime] = None) -> dict[str, Any]:
        now = now or datetime.now(timezone.utc)
        self.summary = {"now": now.isoformat(), "orders": []}
        if not market_open(now):
            self.log(f"[{now.isoformat()}] market closed / rollover / outside race "
                     f"window — no orders")
            self.summary["action"] = "closed"
            return self.summary
        phase = phase_at(now)
        self.summary["phase"] = phase.name

        account = self.client.get_account()
        equity = parse_equity(account)
        positions = self.client.get_positions()
        prices, histories = self.feed.snapshot()
        st = self.store.data
        self.summary.update(equity=equity, fills=int(st["fills"]))

        # Day-start and peak bookkeeping for the brakes.
        day_key = trading_day_key(now)
        if st.get("day_key") != day_key:
            st["day_key"] = day_key
            st["day_start_equity"] = equity
        st["peak_equity"] = max(float(st.get("peak_equity") or 0.0), equity)
        self.store.save()

        held = {s: p for s, p in positions.items() if abs(p["qty"]) > 0}
        # An unexpected short (never opened by this bot) is covered, not held.
        for symbol, pos in list(held.items()):
            if pos["qty"] < 0 and symbol in prices:
                notional = abs(pos["qty"]) * unit_value_usd(symbol, prices[symbol])
                self._buy(symbol, notional, "cover unexpected short")
                held.pop(symbol)

        halted = bool(st.get("hard_halt")) or (
            st.get("halt_until") and now.isoformat() < str(st["halt_until"]))
        day_start = float(st.get("day_start_equity") or equity)
        peak = float(st["peak_equity"])
        brake = None
        if equity <= day_start * (1.0 - self.cfg.day_loss_brake):
            brake = f"day-loss brake ({equity / day_start - 1:+.3%} today)"
            st["halt_until"] = (_ny(now).replace(hour=17, minute=15, second=0)
                                if _ny(now).hour < 17 else
                                (_ny(now) + timedelta(days=1)).replace(
                                    hour=17, minute=15, second=0)).astimezone(timezone.utc).isoformat()
        elif peak > 0 and equity <= peak * (1.0 - self.cfg.dd_hard):
            brake = f"hard drawdown brake ({equity / peak - 1:+.3%} from peak)"
            st["hard_halt"] = True
        elif peak > 0 and equity <= peak * (1.0 - self.cfg.dd_brake):
            brake = f"drawdown brake ({equity / peak - 1:+.3%} from peak)"
            st["halt_until"] = (now + timedelta(hours=48)).isoformat()
        if brake:
            self.log(f"[{now.isoformat()}] {brake}: flatten and halt")
            self._flatten(held, brake)
            self.store.save()
            self.summary["action"] = "brake"
            self._maybe_topup(now, equity, {s: 1.0 for s in held}, prices)  # fills gate still applies
            return self.summary
        if halted:
            self.log(f"[{now.isoformat()}] halted (until {st.get('halt_until') or 'race end'}); "
                     f"holding {sorted(held)}")
            if held:
                self._flatten(held, "halt flatten")
            self.summary["action"] = "halted"
            self._maybe_topup(now, equity, {s: 1.0 for s in held}, prices)
            return self.summary
        if phase.flatten:
            self.log(f"[{now.isoformat()}] {phase.name}: flattening {sorted(held)}")
            self._flatten(held, phase.name)
            self.store.save()
            self.summary["action"] = phase.name
            self._maybe_topup(now, equity, {s: 1.0 for s in held}, prices)
            return self.summary

        signals: dict[str, Signal] = {}
        for spec in PAIRS:
            closes = histories.get(spec.symbol) or []
            sig = evaluate_signal(closes, self.cfg)
            if sig is not None and spec.symbol in prices:
                signals[spec.symbol] = sig
        self.summary["signals"] = {
            s: {"gap": round(v.gap, 6), "mom24": round(v.mom24, 6),
                "dvol": round(v.daily_vol, 6), "z": round(v.z, 2),
                "enter": v.enter}
            for s, v in signals.items()}

        # Pending top-up sell leg first, so it never overlaps strategy sizing.
        pending_symbol = self._settle_pending_topup(now, held)

        gross = 0.0
        net_usd = 0.0
        current_frac: dict[str, float] = {}
        for symbol, pos in held.items():
            if symbol in prices and symbol in SPEC:
                frac = pos["qty"] * unit_value_usd(symbol, prices[symbol]) / equity
                current_frac[symbol] = frac
                gross += frac
                net_usd += SPEC[symbol].usd_sign * frac

        # Exits and trims for held positions.
        for symbol in sorted(held):
            if symbol == pending_symbol or symbol not in SPEC or symbol not in prices:
                continue
            pos, price = held[symbol], prices[symbol]
            entry = st["entries"].get(symbol)
            if entry is None:
                entry = {"entry_price": pos.get("entry_price") or price,
                         "entry_ts": now.isoformat(), "peak_price": price,
                         "adopted": True}
                st["entries"][symbol] = entry
            entry_price = float(entry["entry_price"])
            entry["peak_price"] = max(float(entry.get("peak_price") or price), price)
            pnl = price / entry_price - 1.0
            peak_pnl = float(entry["peak_price"]) / entry_price - 1.0
            try:
                age_h = (now - datetime.fromisoformat(entry["entry_ts"])).total_seconds() / 3600
            except (ValueError, KeyError):
                age_h = 999.0
            if entry.get("adopted"):
                age_h = 999.0
            sig = signals.get(symbol)
            exit_why = None
            if pnl <= -self.cfg.stop_frac:
                exit_why = f"stop {pnl:+.3%}"
            elif peak_pnl >= self.cfg.trail_arm and pnl <= self.cfg.trail_floor:
                exit_why = f"trailing lock (peak {peak_pnl:+.3%}, now {pnl:+.3%})"
            elif sig is not None and sig.z > self.cfg.z_exit:
                exit_why = f"stretch blow-off z={sig.z:.2f}"
            elif age_h >= self.cfg.min_hold_hours and sig is not None and not sig.trend_ok:
                exit_why = f"trend failure gap={sig.gap:+.3%} mom24={sig.mom24:+.3%}"
            if exit_why:
                if self._sell(symbol, pos["qty_text"], exit_why):
                    st["cooldowns"][symbol] = (
                        now + timedelta(hours=self.cfg.cooldown_hours)).isoformat()
                self._forget_entry(symbol)
                gross -= current_frac.get(symbol, 0.0)
                net_usd -= SPEC[symbol].usd_sign * current_frac.get(symbol, 0.0)
                current_frac[symbol] = 0.0
                continue
            # Resize toward the (possibly phase-scaled) target, deadbanded.
            if sig is not None:
                target = target_fraction(SPEC[symbol], sig, self.cfg) * phase.scale
                cur = current_frac.get(symbol, 0.0)
                delta = target - cur
                deadband = max(self.cfg.resize_deadband_frac, 0.35 * cur)
                if delta > deadband and phase.allow_new:
                    notional = min(delta, self.cfg.order_cap,
                                   max(0.0, self.cfg.gross_cap - gross)) * equity
                    if notional >= equity * self.cfg.min_trade_frac:
                        if self._buy(symbol, notional, f"top up toward {target:.1%}"):
                            gross += notional / equity
                            net_usd += SPEC[symbol].usd_sign * notional / equity
                            current_frac[symbol] = cur + notional / equity
                elif delta < -deadband:
                    sell_frac = min(cur, -delta)
                    qty = sell_frac * equity / unit_value_usd(symbol, price)
                    if qty >= SPEC[symbol].min_qty:
                        if self._sell(symbol, format_qty(qty),
                                      f"trim toward {target:.1%}"):
                            gross -= sell_frac
                            net_usd -= SPEC[symbol].usd_sign * sell_frac
                            current_frac[symbol] = cur - sell_frac

        # Fresh entries, strongest trend first, under gross + net-USD caps.
        if phase.allow_new:
            candidates = []
            for spec in PAIRS:
                sig = signals.get(spec.symbol)
                if sig is None or not sig.enter:
                    continue
                if current_frac.get(spec.symbol, 0.0) > 0.001:
                    continue
                if spec.symbol == pending_symbol:
                    continue
                cool = st["cooldowns"].get(spec.symbol, "")
                if cool and now.isoformat() < cool:
                    continue
                candidates.append((sig.gap / max(sig.daily_vol, 0.0012), spec, sig))
            for _, spec, sig in sorted(candidates, key=lambda c: -c[0]):
                target = target_fraction(spec, sig, self.cfg) * phase.scale
                room_gross = self.cfg.gross_cap - gross
                room_net = self.cfg.net_usd_cap - spec.usd_sign * net_usd
                frac = min(target, room_gross, room_net)
                notional = min(frac, self.cfg.order_cap) * equity
                min_notional = max(spec.min_qty * unit_value_usd(spec.symbol, prices[spec.symbol]) * 1.05,
                                   equity * self.cfg.min_trade_frac)
                if notional < min_notional:
                    self.log(f"skip {spec.symbol}: room {frac:.2%} below minimum trade")
                    continue
                if self._buy(spec.symbol, notional,
                             f"entry gap={sig.gap:+.3%} mom24={sig.mom24:+.3%} "
                             f"dvol={sig.daily_vol:.3%} z={sig.z:.2f} target={target:.1%}"):
                    st["entries"][spec.symbol] = {
                        "entry_price": prices[spec.symbol],
                        "entry_ts": now.isoformat(),
                        "peak_price": prices[spec.symbol],
                    }
                    gross += notional / equity
                    net_usd += spec.usd_sign * notional / equity
                    current_frac[spec.symbol] = notional / equity

        self._maybe_topup(now, equity, current_frac, prices,
                          settled=pending_symbol is not None)
        self.store.save()
        self.summary.update(action="tick", gross=round(gross, 4),
                            net_usd=round(net_usd, 4),
                            fills=int(st["fills"]))
        self.log(f"[{now.isoformat()}] equity={equity:.2f} gross={gross:.2%} "
                 f"net_usd={net_usd:+.2%} fills={int(st['fills'])}/{FILLS_TARGET} "
                 f"phase={phase.name}")
        return self.summary

    # -- fills top-up --------------------------------------------------------
    def _settle_pending_topup(self, now: datetime,
                              held: dict[str, dict[str, Any]]) -> Optional[str]:
        pending = self.store.data.get("pending_topup")
        if not pending:
            return None
        symbol = pending["symbol"]
        pos = held.get(symbol)
        if pos is None or pos["qty"] <= 0:
            self.store.data["pending_topup"] = None
            self.store.save()
            return None
        qty = min(float(pending["qty"]), pos["qty"])
        qty_text = pos["qty_text"] if qty >= pos["qty"] else format_qty(qty)
        if self._sell(symbol, qty_text, "fills top-up sell leg"):
            self.store.data["pending_topup"] = None
            self.store.save()
            held.pop(symbol, None)
        return symbol

    def _maybe_topup(self, now: datetime, equity: float,
                     current_frac: dict[str, float],
                     prices: dict[str, float], settled: bool = False) -> None:
        st = self.store.data
        if settled or st.get("pending_topup"):
            return  # one top-up leg per tick: buy, next tick sell, repeat
        if phase_at(now).name in ("yearend-flatten", "yearend-trim",
                                  "deadline-flatten"):
            return
        if not topup_due(now, int(st["fills"])):
            return
        for symbol in TOPUP_ORDER:
            if current_frac.get(symbol, 0.0) > 0.001 or symbol not in prices:
                continue
            spec = SPEC[symbol]
            unit = unit_value_usd(symbol, prices[symbol])
            notional = min(max(spec.min_qty * unit * 1.5, equity * 0.0015),
                           equity * 0.004)
            if self._buy(symbol, notional, "fills top-up buy leg"):
                st["pending_topup"] = {
                    "symbol": symbol,
                    "qty": notional / unit,
                    "ts": now.isoformat(),
                }
                self.store.save()
            return


# --------------------------------------------------------------------------
# Dry-run fakes and entrypoint
# --------------------------------------------------------------------------

class DryClient:
    def __init__(self, equity: float):
        self.equity = equity

    def get_account(self) -> dict[str, Any]:
        return {"equity": str(self.equity)}

    def get_positions(self) -> dict[str, dict[str, Any]]:
        return {}

    def post_order(self, order: dict[str, Any]) -> dict[str, Any]:
        raise AssertionError("dry run must never POST")


class DryFeed:
    def __init__(self, reference: dict[str, float]):
        self.reference = reference

    def snapshot(self) -> tuple[dict[str, float], dict[str, list[float]]]:
        if self.reference:
            prices = {s: self.reference[s] for s in SPEC if s in self.reference}
            histories = {s: synthetic_history(s, p) for s, p in prices.items()}
            return prices, histories
        return KrakenFeed().snapshot()  # public prices, still no orders


def main(argv: Optional[list[str]] = None) -> int:
    dry = os.environ.get("DRY_RUN", "") == "1"
    base_url = (os.environ.get("PREDICTED_API_URL", "").strip()
                or os.environ.get("CT_API_URL", "").strip()
                or "https://api.predicted.gg")
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not COMMIT8_RE.match(commit8):
        if dry:
            commit8 = "00000000"
        else:
            print("RACE_COMMIT8 must be exactly 8 hex characters", file=sys.stderr)
            return 2
    reference = parse_reference_prices(os.environ.get("REFERENCE_PRICES", ""))
    state_path = Path(os.environ.get("BOT_STATE_PATH", "").strip() or "bot_state.json")

    now_override: Optional[datetime] = None
    if os.environ.get("DRY_NOW", "").strip():
        if dry:
            now_override = datetime.fromisoformat(
                os.environ["DRY_NOW"].strip().replace("Z", "+00:00"))
            if now_override.tzinfo is None:
                now_override = now_override.replace(tzinfo=timezone.utc)
        else:
            print("DRY_NOW ignored outside DRY_RUN", file=sys.stderr)

    if dry:
        equity = float(os.environ.get("DRY_EQUITY", "100000") or 100000)
        client: Any = DryClient(equity)
        feed: Any = DryFeed(reference)
        store = StateStore(None, now=now_override)  # in-memory: no seq pollution
        print("DRY_RUN: would-be orders only, nothing is sent")
    else:
        api_key = os.environ.get("CT_API_KEY", "").strip()
        if not api_key:
            print("CT_API_KEY is required (or set DRY_RUN=1)", file=sys.stderr)
            return 2
        client = PredictedClient(base_url, api_key)
        feed = KrakenFeed(reference)
        store = StateStore(state_path)

    tick = Tick(client, feed, store, commit8, dry=dry)
    once = os.environ.get("ONCE", "") == "1" or dry
    poll = max(60, int(os.environ.get("POLL_INTERVAL_SEC", "1800") or 1800))
    while True:
        try:
            tick.run(now_override)
        except Exception as exc:
            print(f"[{datetime.now(timezone.utc).isoformat()}] tick error: {exc}",
                  file=sys.stderr)
            if once:
                return 1
        if once:
            return 0
        time.sleep(poll)


if __name__ == "__main__":
    raise SystemExit(main())

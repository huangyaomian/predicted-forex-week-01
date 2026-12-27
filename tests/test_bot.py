"""Tests for Quiet Meridian FX (python/bot.py).  Stdlib unittest only.

Run: python3 -m pytest tests/ -q   or   python3 -m unittest discover tests
"""

from __future__ import annotations

import json
import math
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))
import bot  # noqa: E402

NY = ZoneInfo("America/New_York")
UTC = timezone.utc


def ny(y, mo, d, h=0, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=NY).astimezone(UTC)


def trending_closes(price=1.07, drift=0.006, bars=160, wiggle=0.0004):
    closes = []
    for i in range(bars):
        frac = i / (bars - 1)
        closes.append(price * math.exp(-drift * (1 - frac)
                                       + wiggle * math.sin(i / 5.0) * (1 - frac)))
    closes[-1] = price
    return closes


class FakeClient:
    def __init__(self, equity=100_000.0, positions=None, fail_posts=False):
        self.equity = equity
        self.positions = positions or {}
        self.orders = []
        self.fail_posts = fail_posts

    def get_account(self):
        return {"equity": str(self.equity)}

    def get_positions(self):
        return dict(self.positions)

    def post_order(self, order):
        self.orders.append(order)
        if self.fail_posts:
            raise bot.TransportError("HTTP 500 simulated", status=500)
        return {"order": {"status": "filled", "filled_qty": "10"}}


class FakeFeed:
    def __init__(self, prices=None, histories=None):
        self.prices = prices or {p.symbol: 1.07 for p in bot.PAIRS}
        self.histories = histories or {
            s: trending_closes(p, drift=0.0) for s, p in self.prices.items()}

    def snapshot(self):
        return dict(self.prices), {k: list(v) for k, v in self.histories.items()}


def make_tick(client=None, feed=None, store=None, dry=False):
    logs = []
    tick = bot.Tick(client or FakeClient(), feed or FakeFeed(),
                    store or bot.StateStore(None, now=ny(2026, 12, 28, 10)),
                    "abcd1234", dry=dry, log=logs.append)
    tick.logs = logs
    return tick


class CalendarTests(unittest.TestCase):
    def test_open_monday_morning_ny(self):
        self.assertTrue(bot.market_open(ny(2026, 12, 28, 10)))

    def test_rollover_pause_closed(self):
        self.assertFalse(bot.market_open(ny(2026, 12, 28, 16, 57)))
        self.assertFalse(bot.market_open(ny(2026, 12, 28, 17, 10)))
        self.assertTrue(bot.market_open(ny(2026, 12, 28, 17, 16)))

    def test_year_end_closure(self):
        self.assertTrue(bot.market_open(ny(2026, 12, 31, 16, 0)))
        self.assertFalse(bot.market_open(ny(2026, 12, 31, 18, 0)))
        self.assertFalse(bot.market_open(ny(2027, 1, 1, 12, 0)))
        self.assertFalse(bot.market_open(ny(2027, 1, 3, 16, 0)))
        self.assertTrue(bot.market_open(ny(2027, 1, 3, 18, 0)))

    def test_before_open_and_after_deadline(self):
        self.assertFalse(bot.market_open(datetime(2026, 12, 27, 18, 0, tzinfo=UTC)))
        self.assertFalse(bot.market_open(ny(2027, 1, 4, 17, 30)))
        self.assertTrue(bot.market_open(ny(2027, 1, 4, 16, 0)))

    def test_trading_day_key_splits_at_1700_ny(self):
        self.assertEqual(bot.trading_day_key(ny(2026, 12, 28, 16, 0)), "2026-12-28")
        self.assertEqual(bot.trading_day_key(ny(2026, 12, 28, 18, 0)), "2026-12-29")
        self.assertEqual(bot.trading_day_key(ny(2027, 1, 3, 18, 0)), "2027-01-04")

    def test_phase_schedule(self):
        self.assertEqual(bot.phase_at(ny(2026, 12, 29, 10)).name, "normal")
        self.assertEqual(bot.phase_at(ny(2026, 12, 31, 13)).name, "yearend-trim")
        self.assertTrue(bot.phase_at(ny(2026, 12, 31, 16)).flatten)
        self.assertEqual(bot.phase_at(ny(2027, 1, 4, 12, 30)).name, "deadline-no-new")
        self.assertEqual(bot.phase_at(ny(2027, 1, 4, 14, 30)).scale, 0.5)
        self.assertTrue(bot.phase_at(ny(2027, 1, 4, 15, 45)).flatten)


class SignalTests(unittest.TestCase):
    def test_uptrend_enters(self):
        sig = bot.evaluate_signal(trending_closes(drift=0.008))
        self.assertIsNotNone(sig)
        self.assertTrue(sig.enter, sig)
        self.assertGreater(sig.gap, 0)

    def test_downtrend_does_not_enter(self):
        sig = bot.evaluate_signal(trending_closes(drift=-0.008))
        self.assertFalse(sig.enter)
        self.assertFalse(sig.trend_ok)

    def test_flat_market_does_not_enter(self):
        sig = bot.evaluate_signal(trending_closes(drift=0.0, wiggle=0.0001))
        self.assertFalse(sig.enter)

    def test_short_history_returns_none(self):
        self.assertIsNone(bot.evaluate_signal([1.07] * 50))

    def test_stretched_move_blocked_by_z(self):
        closes = trending_closes(drift=0.002)
        closes[-1] = closes[-2] * 1.01  # vertical spike: z blows out
        sig = bot.evaluate_signal(closes)
        self.assertGreater(sig.z, bot.CFG.z_entry_max)
        self.assertFalse(sig.enter)

    def test_target_fraction_respects_pair_cap(self):
        sig = bot.evaluate_signal(trending_closes(drift=0.02, wiggle=0.00005))
        for spec in bot.PAIRS:
            self.assertLessEqual(bot.target_fraction(spec, sig), spec.cap_frac)

    def test_target_fraction_shrinks_with_volatility(self):
        spec = bot.SPEC["EUR-USD.KRAKEN"]
        calm = bot.Signal(1.07, 0.002, 0.002, 0.003, 0.003, 0.5, True, True)
        wild = bot.Signal(1.07, 0.002, 0.002, 0.003, 0.009, 0.5, True, True)
        self.assertGreater(bot.target_fraction(spec, calm),
                           bot.target_fraction(spec, wild))

    def test_unit_value_usd(self):
        self.assertEqual(bot.unit_value_usd("EUR-USD.KRAKEN", 1.07), 1.07)
        self.assertEqual(bot.unit_value_usd("USD-CAD.KRAKEN", 1.43), 1.0)
        with self.assertRaises(ValueError):
            bot.unit_value_usd("EUR-GBP.MASSIVE_FX", 0.85)


class OrderAndStateTests(unittest.TestCase):
    def test_order_shapes_and_tag_format(self):
        buy = bot.build_buy_order("abcd1234", 42, "EUR-USD.KRAKEN", 1234.5)
        self.assertRegex(buy["client_order_id"], bot.TAG_RE)
        self.assertEqual(buy["asset_class"], "fx")
        self.assertEqual(buy["notional"], "1234.50")
        self.assertEqual(buy["time_in_force"], "gtc")
        sell = bot.build_sell_order("abcd1234", 43, "USD-CAD.KRAKEN", "100")
        self.assertRegex(sell["client_order_id"], bot.TAG_RE)
        self.assertEqual(sell["qty"], "100")
        self.assertNotIn("notional", sell)

    def test_format_qty_floors_to_increment(self):
        self.assertEqual(bot.format_qty(1.234567891), "1.23456789")
        self.assertEqual(bot.format_qty(100.0), "100")
        self.assertEqual(bot.format_qty(0.000000001), "0")

    def test_seq_epoch_floor_and_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            now = ny(2026, 12, 28, 10)
            store = bot.StateStore(path, now=now)
            first = store.next_seq()
            self.assertGreater(first, int(now.timestamp()))
            reloaded = bot.StateStore(path, now=now)
            self.assertGreater(reloaded.next_seq(), first)
            # A lost/corrupt state file still cannot reuse an old seq.
            path.write_text("not json")
            later = bot.StateStore(path, now=now + timedelta(days=1))
            self.assertGreater(later.next_seq(), first)

    def test_parse_reference_prices(self):
        self.assertEqual(bot.parse_reference_prices("EUR-USD.KRAKEN=1.07,USD-CAD.KRAKEN=1.43"),
                         {"EUR-USD.KRAKEN": 1.07, "USD-CAD.KRAKEN": 1.43})
        self.assertEqual(bot.parse_reference_prices('{"EUR-USD.KRAKEN": 1.07}'),
                         {"EUR-USD.KRAKEN": 1.07})
        self.assertEqual(bot.parse_reference_prices(""), {})

    def test_parse_positions_and_equity(self):
        positions = bot.parse_positions({"items": [
            {"symbol": "EUR-USD.KRAKEN", "qty": "100.5", "avg_entry_price": "1.06"},
            {"symbol": "USD-CAD.KRAKEN", "qty": "-5"},
            {"junk": True}]})
        self.assertEqual(positions["EUR-USD.KRAKEN"]["qty"], 100.5)
        self.assertEqual(positions["EUR-USD.KRAKEN"]["entry_price"], 1.06)
        self.assertEqual(bot.parse_equity({"equity": "12345.6"}), 12345.6)
        with self.assertRaises(RuntimeError):
            bot.parse_equity({"nope": 1})

    def test_curl_key_never_in_argv(self):
        captured = {}

        class Proc:
            returncode = 0
            stdout = '{"ok": true}\n200'
            stderr = ""

        def fake_runner(args, input=None, **kwargs):
            captured["args"] = args
            captured["input"] = input
            return Proc()

        out = bot.curl_json("POST", "https://api.predicted.gg/v1/orders",
                            payload={"x": 1}, api_key="SECRET-KEY-123",
                            runner=fake_runner)
        self.assertEqual(out, {"ok": True})
        self.assertNotIn("SECRET-KEY-123", " ".join(captured["args"]))
        self.assertIn("SECRET-KEY-123", captured["input"])
        self.assertIn("-K", captured["args"])

    def test_get_retries_but_post_does_not(self):
        calls = {"n": 0}

        def flaky(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] < 3:
                raise bot.TransportError("boom")
            return {"ok": True}

        original = bot.curl_json
        bot.curl_json = flaky
        try:
            out = bot.curl_json_retry("GET", "https://example.invalid",
                                      sleeper=lambda s: None)
            self.assertEqual(out, {"ok": True})
            self.assertEqual(calls["n"], 3)
            client = bot.PredictedClient("https://api.predicted.gg", "k")
            calls["n"] = 0
            with self.assertRaises(bot.TransportError):
                client.post_order({"x": 1})
            self.assertEqual(calls["n"], 1)  # exactly one POST attempt
        finally:
            bot.curl_json = original


class TickTests(unittest.TestCase):
    def test_closed_market_sends_nothing(self):
        client = FakeClient()
        tick = make_tick(client)
        summary = tick.run(ny(2027, 1, 1, 12))
        self.assertEqual(summary["action"], "closed")
        self.assertEqual(client.orders, [])

    def test_entry_order_capped_and_tagged(self):
        prices = {p.symbol: 1.07 for p in bot.PAIRS}
        histories = {s: trending_closes(1.07, drift=0.008) for s in prices}
        client = FakeClient()
        tick = make_tick(client, FakeFeed(prices, histories))
        tick.run(ny(2026, 12, 28, 10))
        buys = [o for o in client.orders if o["side"] == "buy"]
        self.assertTrue(buys)
        for order in buys:
            self.assertRegex(order["client_order_id"], bot.TAG_RE)
            self.assertLessEqual(float(order["notional"]),
                                 100_000 * bot.CFG.order_cap + 0.01)
        gross = sum(float(o["notional"]) for o in buys) / 100_000
        self.assertLessEqual(gross, bot.CFG.gross_cap)

    def test_net_usd_cap_blocks_stacking_one_direction(self):
        # All three short-USD pairs trending up: net USD cap must bind.
        prices = {"EUR-USD.KRAKEN": 1.07, "GBP-USD.KRAKEN": 1.28,
                  "AUD-USD.KRAKEN": 0.65, "USD-CAD.KRAKEN": 1.43,
                  "USD-CHF.KRAKEN": 0.86}
        histories = {}
        for symbol, price in prices.items():
            drift = 0.01 if bot.SPEC[symbol].usd_sign < 0 else -0.01
            histories[symbol] = trending_closes(price, drift=drift)
        client = FakeClient()
        tick = make_tick(client, FakeFeed(prices, histories))
        summary = tick.run(ny(2026, 12, 28, 10))
        self.assertGreaterEqual(summary["net_usd"], -bot.CFG.net_usd_cap - 1e-9)

    def test_stop_loss_exits_and_sets_cooldown(self):
        positions = {"EUR-USD.KRAKEN": {"qty": 5000.0, "qty_text": "5000",
                                        "entry_price": 1.10}}
        prices = {p.symbol: 1.07 for p in bot.PAIRS}
        prices["EUR-USD.KRAKEN"] = 1.09  # -0.9% from entry: through the stop
        histories = {s: trending_closes(prices[s], drift=0.0) for s in prices}
        client = FakeClient(positions=positions)
        tick = make_tick(client, FakeFeed(prices, histories))
        tick.run(ny(2026, 12, 28, 10))
        sells = [o for o in client.orders if o["side"] == "sell"]
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0]["qty"], "5000")
        self.assertIn("EUR-USD.KRAKEN", tick.store.data["cooldowns"])

    def test_trailing_lock_exits(self):
        store = bot.StateStore(None, now=ny(2026, 12, 28, 10))
        store.data["entries"]["EUR-USD.KRAKEN"] = {
            "entry_price": 1.07, "peak_price": 1.078,
            "entry_ts": ny(2026, 12, 27, 10).isoformat()}
        positions = {"EUR-USD.KRAKEN": {"qty": 5000.0, "qty_text": "5000",
                                        "entry_price": 1.07}}
        prices = {p.symbol: 1.071 for p in bot.PAIRS}  # peak +0.75%, now +0.09%
        histories = {s: trending_closes(1.071, drift=0.004) for s in prices}
        client = FakeClient(positions=positions)
        tick = make_tick(client, FakeFeed(prices, histories), store)
        tick.run(ny(2026, 12, 28, 10))
        self.assertTrue(any(o["side"] == "sell" for o in client.orders))

    def test_day_loss_brake_flattens_and_halts(self):
        store = bot.StateStore(None, now=ny(2026, 12, 28, 10))
        store.data["day_key"] = "2026-12-28"
        store.data["day_start_equity"] = 100_000.0
        store.data["peak_equity"] = 100_000.0
        store.data["fills"] = 20  # no top-up noise
        positions = {"EUR-USD.KRAKEN": {"qty": 5000.0, "qty_text": "5000",
                                        "entry_price": 1.07}}
        client = FakeClient(equity=99_600.0, positions=positions)  # -0.40%
        tick = make_tick(client, store=store)
        summary = tick.run(ny(2026, 12, 28, 10))
        self.assertEqual(summary["action"], "brake")
        self.assertTrue(any(o["side"] == "sell" for o in client.orders))
        self.assertTrue(store.data["halt_until"])

    def test_drawdown_brake(self):
        store = bot.StateStore(None, now=ny(2026, 12, 28, 10))
        store.data["peak_equity"] = 101_000.0
        store.data["fills"] = 20
        client = FakeClient(equity=100_000.0)  # -0.99% from peak
        tick = make_tick(client, store=store)
        summary = tick.run(ny(2026, 12, 28, 10))
        self.assertEqual(summary["action"], "brake")

    def test_yearend_flatten_phase(self):
        store = bot.StateStore(None, now=ny(2026, 12, 31, 16))
        store.data["fills"] = 20
        positions = {"GBP-USD.KRAKEN": {"qty": 3000.0, "qty_text": "3000",
                                        "entry_price": 1.28}}
        client = FakeClient(positions=positions)
        tick = make_tick(client, store=store)
        summary = tick.run(ny(2026, 12, 31, 16))
        self.assertEqual(summary["action"], "yearend-flatten")
        self.assertEqual([o["side"] for o in client.orders], ["sell"])

    def test_deadline_no_new_entries(self):
        prices = {p.symbol: 1.07 for p in bot.PAIRS}
        histories = {s: trending_closes(1.07, drift=0.01) for s in prices}
        client = FakeClient()
        store = bot.StateStore(None, now=ny(2027, 1, 4, 13))
        store.data["fills"] = 20  # isolate from the fills top-up
        tick = make_tick(client, FakeFeed(prices, histories), store)
        tick.run(ny(2027, 1, 4, 13))
        self.assertEqual([o for o in client.orders if o["side"] == "buy"], [])

    def test_failed_post_not_retried_and_tick_continues(self):
        prices = {p.symbol: 1.07 for p in bot.PAIRS}
        histories = {s: trending_closes(1.07, drift=0.01) for s in prices}
        client = FakeClient(fail_posts=True)
        tick = make_tick(client, FakeFeed(prices, histories))
        tick.run(ny(2026, 12, 28, 10))  # must not raise
        self.assertTrue(client.orders)
        self.assertEqual(tick.store.data["fills"], 0)


class TopupTests(unittest.TestCase):
    def test_topup_due_rules(self):
        self.assertFalse(bot.topup_due(ny(2026, 12, 28, 10), 0))     # early, plenty of slots
        self.assertTrue(bot.topup_due(ny(2026, 12, 30, 15), 3))      # Dec 30 afternoon
        self.assertFalse(bot.topup_due(ny(2026, 12, 30, 15), 16))    # target met
        self.assertFalse(bot.topup_due(ny(2027, 1, 4, 15, 30), 3))   # <2h to deadline
        self.assertFalse(bot.topup_due(ny(2027, 1, 1, 12), 3))       # market closed

    def test_topup_round_trip(self):
        store = bot.StateStore(None, now=ny(2026, 12, 30, 15))
        client = FakeClient()
        tick = make_tick(client, store=store)
        tick.run(ny(2026, 12, 30, 15))
        buys = [o for o in client.orders if o["side"] == "buy"]
        self.assertEqual(len(buys), 1)
        self.assertEqual(buys[0]["symbol"], "EUR-USD.KRAKEN")
        self.assertLessEqual(float(buys[0]["notional"]), 100_000 * 0.004)
        pending = store.data["pending_topup"]
        self.assertIsNotNone(pending)
        # Next tick: position shows up, sell leg settles it.
        qty = pending["qty"]
        client.positions = {"EUR-USD.KRAKEN": {"qty": qty, "qty_text": str(qty),
                                               "entry_price": 1.07}}
        tick.run(ny(2026, 12, 30, 15, 30))
        sells = [o for o in client.orders if o["side"] == "sell"]
        self.assertEqual(len(sells), 1)
        self.assertIsNone(store.data["pending_topup"])
        self.assertEqual(store.data["fills"], 2)

    def test_no_topup_buy_into_yearend_flatten(self):
        store = bot.StateStore(None, now=ny(2026, 12, 31, 16))
        client = FakeClient()
        tick = make_tick(client, store=store)
        tick.run(ny(2026, 12, 31, 16))
        self.assertEqual(client.orders, [])


class DryRunTests(unittest.TestCase):
    def test_dry_tick_prints_orders_without_posting(self):
        reference = {"EUR-USD.KRAKEN": 1.0691, "GBP-USD.KRAKEN": 1.2791,
                     "AUD-USD.KRAKEN": 0.6501, "USD-CAD.KRAKEN": 1.4351,
                     "USD-CHF.KRAKEN": 0.8626}
        client = bot.DryClient(100_000.0)  # post_order raises if touched
        tick = make_tick(client, bot.DryFeed(reference), dry=True)
        summary = tick.run(ny(2026, 12, 28, 10))
        self.assertTrue(summary["orders"])
        self.assertTrue(any("DRY would buy" in line for line in tick.logs))
        for order in summary["orders"]:
            self.assertRegex(order["client_order_id"], bot.TAG_RE)

    def test_synthetic_history_shape(self):
        closes = bot.synthetic_history("EUR-USD.KRAKEN", 1.07)
        self.assertEqual(len(closes), 160)
        self.assertEqual(closes[-1], 1.07)
        self.assertLess(closes[0], closes[-1])  # EUR drifts up in dry mode


if __name__ == "__main__":
    unittest.main()

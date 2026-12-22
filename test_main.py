"""Unit tests for the vol-target trend-filter bot (stdlib unittest only).

Run: python3 -m unittest -v
"""

import math
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import main  # noqa: E402
import makefun_bars  # noqa: E402

SYMBOLS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]
CAPITAL = 10_000_000_000  # $10,000 at 6 decimals
DEEP = [10_000_000_000_000]  # pool depth so deep impact is ~0


def hello(warmup=0):
    return {
        "type": "hello",
        "protocol": "agent-fun/bars-replay/v1",
        "capital": {"quote": "USDC", "quote_scale": 6,
                    "quote_units": str(CAPITAL)},
        "symbols": [{"symbol": s, "qty_scale": 6, "price_scale": 6}
                    for s in SYMBOLS],
        "caps": {"max_open_positions": 10, "max_orders_per_bar": 16,
                 "max_weight_bps": 2500},
        "fees": {"fee_bps": 10, "slippage_bps": 5,
                 "min_notional_quote_units": "1000000"},
        "warmup_bars": warmup,
        "seed": "7",
    }


class Harness:
    """Feeds crafted bars through a real BarsState into a fresh bot."""

    def __init__(self, warmup=0):
        self.state = makefun_bars.BarsState(hello(warmup))
        self.bot = main.VolTargetTrendBot()
        self.seq = -1
        self.cash = CAPITAL
        self.positions = {}  # symbol -> (qty, cost)

    def bar(self, prices, fills=None, depth=None, equity=None):
        self.seq += 1
        bars = []
        for symbol in sorted(prices):
            price = int(round(prices[symbol] * 1_000_000))
            bars.append({"symbol": symbol, "o": str(price), "h": str(price),
                         "l": str(price), "c": str(price),
                         "o_depth": depth or DEEP, "c_depth": depth or DEEP})
        pos = [{"symbol": s, "qty": str(q), "cost_quote_units": str(c)}
               for s, (q, c) in sorted(self.positions.items()) if q > 0]
        if equity is None:
            equity = self.cash + sum(
                q * int(round(prices[s] * 1_000_000)) // 1_000_000
                for s, (q, _c) in self.positions.items() if s in prices)
        batch = {"type": "batch", "seq": self.seq, "t": self.seq * 3600,
                 "bars": bars, "fills": fills or [],
                 "account": {"cash_quote_units": str(self.cash),
                             "equity_quote_units": str(equity),
                             "positions": pos}}
        self.state.apply_batch(batch)
        return self.bot.on_batch(self.state, batch)

    def feed(self, series):
        """series: list of {symbol: price} dicts; returns last orders."""
        orders = []
        for prices in series:
            orders = self.bar(prices)
        return orders


def trend_series(bars, drifts, start=100.0, wiggle=0.0):
    """Deterministic geometric paths; drifts: symbol -> hourly return."""
    prices = {s: start for s in drifts}
    series = []
    for i in range(bars):
        if i:
            for s in prices:
                prices[s] *= (1.0 + drifts[s]
                              + (wiggle if i % 2 else -wiggle))
        series.append(dict(prices))
    return series


ALL = {s: 0.0 for s in SYMBOLS}


class TestTrendFilter(unittest.TestCase):
    def test_downtrend_rejected_no_buys(self):
        h = Harness()
        drifts = {s: -0.01 - 0.001 * i for i, s in enumerate(SYMBOLS)}
        main_buys = []
        for prices in trend_series(20, drifts):
            main_buys += [o for o in h.bar(prices) if o["side"] == "buy"
                          and not o["client_id"].startswith("i")]
        self.assertEqual(main_buys, [])

    def test_uptrend_buys_top_book_within_cap(self):
        h = Harness()
        drifts = {s: 0.004 + 0.001 * i for i, s in enumerate(SYMBOLS)}
        buys = []
        for prices in trend_series(16, drifts):
            buys = [o for o in h.bar(prices) if o["side"] == "buy"]
            if buys:
                break
        self.assertTrue(1 <= len(buys) <= 4)
        for o in buys:
            self.assertLessEqual(o["notional_quote_units"], CAPITAL // 4)
            self.assertGreaterEqual(o["notional_quote_units"], 1_000_000)
            self.assertGreaterEqual(o["max_slippage_bps"], 40)


class TestInverseVolSizing(unittest.TestCase):
    def test_high_vol_gets_smaller_position(self):
        h = Harness()
        # SOL: smooth +0.6%/h.  WIF: same drift, +-4% chop on top.
        series = []
        sol, wif = 100.0, 100.0
        for i in range(18):
            if i:
                sol *= 1.006
                wif *= 1.006 * (1.04 if i % 2 else 0.962)
            prices = {s: 50.0 for s in SYMBOLS}
            prices["SOL"] = sol
            prices["WIF"] = wif
            series.append(prices)
        buys = {}
        for prices in series:
            orders = h.bar(prices)
            found = {o["symbol"]: o["notional_quote_units"]
                     for o in orders if o["side"] == "buy"}
            if "SOL" in found and "WIF" in found:
                buys = found
                break
        self.assertIn("SOL", buys)
        self.assertIn("WIF", buys)
        self.assertGreater(buys["SOL"], buys["WIF"])


class TestRotationAndExits(unittest.TestCase):
    def test_rank_collapse_exits_holding(self):
        h = Harness()
        # Everyone rises; RAY held, then RAY stalls while others keep rising.
        drifts = {s: 0.006 for s in SYMBOLS}
        h.feed(trend_series(14, drifts))
        h.positions["RAY"] = (20_000_000, 2_000_000_000)  # 20 units @ $100 cost
        h.cash = CAPITAL - 2_000_000_000
        base = trend_series(14, drifts)[-1]
        orders = []
        prices = dict(base)
        for _ in range(8):
            for s in prices:
                prices[s] *= 1.001 if s == "RAY" else 1.012
            orders = h.bar(dict(prices))
            if any(o["side"] == "sell" and o["symbol"] == "RAY" for o in orders):
                break
        self.assertTrue(any(o["side"] == "sell" and o["symbol"] == "RAY"
                            for o in orders))

    def test_rejected_exit_is_retried(self):
        h = Harness()
        drifts = {s: 0.006 for s in SYMBOLS}
        series = trend_series(14, drifts)
        h.feed(series)
        h.positions["SOL"] = (20_000_000, 2_000_000_000)
        h.cash = CAPITAL - 2_000_000_000
        prices = dict(series[-1])
        # Crash SOL 12% in one bar: trailing/stop exit must fire.
        prices["SOL"] *= 0.88
        orders = h.bar(dict(prices))
        sells = [o for o in orders if o["side"] == "sell" and o["symbol"] == "SOL"]
        self.assertTrue(sells)
        # The exit is rejected; price fully recovers next bar, yet the bot
        # must retry the exit rather than forget it.
        prices["SOL"] /= 0.88
        fills = [{"client_id": sells[0]["client_id"], "side": "sell",
                  "symbol": "SOL", "status": "rejected",
                  "reason": "max_slippage"}]
        orders = h.bar(dict(prices), fills=fills)
        retry = [o for o in orders if o["side"] == "sell" and o["symbol"] == "SOL"]
        self.assertTrue(retry)
        self.assertGreater(retry[0]["max_slippage_bps"],
                           sells[0]["max_slippage_bps"])


class TestPendingAndInsurance(unittest.TestCase):
    def test_pending_buy_blocks_duplicate(self):
        h = Harness()
        drifts = {s: 0.005 + 0.0008 * i for i, s in enumerate(SYMBOLS)}
        series = trend_series(20, drifts)
        orders = h.feed(series[:14])
        bought = {o["symbol"] for o in orders if o["side"] == "buy"}
        self.assertTrue(bought)
        # Next bar, no fills reported yet: no second buy of a pending symbol.
        orders = h.bar(series[14])
        again = {o["symbol"] for o in orders if o["side"] == "buy"}
        self.assertEqual(bought & again, set())

    def test_min_trade_insurance_fires_in_dead_market(self):
        h = Harness()
        drifts = {s: -0.002 for s in SYMBOLS}  # nothing passes the filter
        series = trend_series(40, drifts)
        insurance = []
        for prices in series:
            orders = h.bar(prices)
            insurance += [o for o in orders
                          if o["client_id"].startswith("i")]
        self.assertTrue(insurance, "insurance trade should fire by bar ~23")
        for o in insurance:
            if o["side"] == "buy":
                self.assertLessEqual(o["notional_quote_units"],
                                     CAPITAL // 100)  # tiny by design

    def test_warmup_builds_history_without_orders(self):
        h = Harness(warmup=10)
        drifts = {s: 0.006 for s in SYMBOLS}
        series = trend_series(16, drifts)
        for prices in series[:10]:
            self.assertEqual(h.bar(prices), [])
        orders = h.bar(series[10])  # first scored bar: history already warm
        self.assertTrue(any(o["side"] == "buy" for o in orders))


class TestRiskAndDeterminism(unittest.TestCase):
    def test_drawdown_brake_stops_new_buys(self):
        h = Harness()
        drifts = {s: 0.006 for s in SYMBOLS}
        series = trend_series(14, drifts)
        h.feed(series)  # peak equity = capital
        # Equity now 21% below peak: emergency brake, no new buys.
        orders = h.bar(series[-1], equity=int(CAPITAL * 0.79))
        self.assertEqual([o for o in orders if o["side"] == "buy"
                          and not o["client_id"].startswith("i")], [])

    def test_shallow_pool_shrinks_buy(self):
        shallow = [200_000_000_000]  # $200k depth: $2.5k buy impacts ~125bps
        h = Harness()
        drifts = {s: 0.006 for s in SYMBOLS}
        orders = []
        for prices in trend_series(14, drifts):
            orders = h.bar(prices, depth=shallow)
        buys = [o for o in orders if o["side"] == "buy"]
        self.assertTrue(buys)
        for o in buys:
            impact = h.state.impact_bps(o["symbol"],
                                        o["notional_quote_units"])
            self.assertLessEqual(impact, main.IMPACT_BUDGET_BPS + 2)
            self.assertGreaterEqual(o["max_slippage_bps"], impact)

    def test_deterministic_replay(self):
        drifts = {s: 0.003 + 0.001 * math.sin(i) for i, s in enumerate(SYMBOLS)}
        series = trend_series(30, drifts, wiggle=0.004)
        runs = []
        for _ in range(2):
            h = Harness()
            runs.append([h.bar(p) for p in series])
        self.assertEqual(runs[0], runs[1])


if __name__ == "__main__":
    unittest.main()

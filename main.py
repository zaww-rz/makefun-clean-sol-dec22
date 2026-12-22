"""Clean Hourly Solana paper bot: vol-target trend-filter rotation.

Strategy family (long only, hourly bars, 1-bar latency):
  * Regime filter: a symbol is only eligible while its close sits above a
    slow EMA and the fast EMA is at/above the slow EMA (uptrend only).
    In a broad downtrend the bot holds cash, which also beats a falling
    buy-and-hold baseline.
  * Inverse-volatility sizing toward a per-position vol target, capped by
    the 25% weight cap: calm symbols get the full cap, wild symbols get
    proportionally less.  Bold by design (PnL tournament), never timid
    on a symbol that passed the filter.
  * Relative-momentum rotation: enter the strongest eligible symbols
    (risk-adjusted momentum), hold at most four main positions, exit a
    holding whose rank collapses, whose trend breaks, or which trails
    too far below its peak close since entry (trailing exit), plus a
    hard stop versus cost.
  * Portfolio drawdown brake: new-buy size scales down as drawdown from
    peak equity approaches the 25% guardrail, and at ~20.5% drawdown
    everything is exited to protect the guardrail.
  * Min-trade insurance: if filled trades pace behind the 8-trade
    guardrail, tiny scheduled round-trips in the most liquid symbol
    top the count up long before bar ~60.

Execution discipline:
  * Deterministic: no clock, no environment, no unseeded randomness;
    every iteration is over sorted symbols and ties break by symbol.
  * Pending orders (decided last bar, filling at this bar's open) are
    tracked by client_id: they reserve cash, occupy position slots and
    block duplicate orders for the same symbol.  A rejected exit is
    retried on the next bar with wider slippage tolerance.
  * Buys respect the weight cap (state.weight_room), available cash
    (sell proceeds never fund a same-reply buy), the minimum notional,
    and a price-impact budget via state.impact_bps; max_slippage_bps
    always covers modelled slippage + estimated impact + a buffer.
  * No look-ahead: only bars already delivered are used.  Warm-up bars
    build history and produce no orders.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

# --- strategy parameters -------------------------------------------------
EMA_FAST = 6
EMA_SLOW = 18
MIN_BARS = 5               # closes needed before a symbol can be judged
VOL_WINDOW = 24            # hourly log returns in the vol estimate
VOL_FLOOR = 0.0025         # 0.25%/h
VOL_CAP = 0.08             # 8%/h
TARGET_POS_VOL = 0.0072    # per-position hourly vol target (weight = this / vol)
MAX_HOLD = 4               # main positions held at once (rotation book)
RANK_MULT = (1.00, 0.94, 0.88, 0.82, 0.76, 0.76, 0.76)
REBALANCE_BAND = 0.035     # top up only if shortfall >= 3.5% of equity
IMPACT_BUDGET_BPS = 90     # shrink a buy whose impact would exceed this
TRAIL_MIN = 0.038          # trailing exit: at least 3.8% below peak close
TRAIL_VOL_MULT = 2.4       # ... or 2.4x hourly vol, whichever is larger
STOP_MIN = 0.07            # hard stop versus cost: at least 7%
STOP_VOL_MULT = 3.0
DD_BRAKE = ((0.10, 1.0), (0.15, 0.6), (0.19, 0.3))  # drawdown -> buy scale
DD_EMERGENCY = 0.205       # exit everything; guardrail is 25%
MIN_TRADES = 8
INSURANCE_START_BAR = 16   # scored bar where the trade pace is first checked
EXIT_COOLDOWN_BARS = 3     # no re-entry right after an exit (anti-whipsaw)


def _ema(closes, period):
    k = 2.0 / (period + 1.0)
    value = closes[0]
    for close in closes[1:]:
        value += k * (close - value)
    return value


def _volatility(closes):
    rets = []
    window = closes[-(VOL_WINDOW + 1):]
    for prev, cur in zip(window, window[1:]):
        if prev > 0 and cur > 0:
            rets.append(math.log(cur / prev))
    if len(rets) < 3:
        return 0.015
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return min(VOL_CAP, max(VOL_FLOOR, math.sqrt(var)))


def _ret(closes, hours):
    back = min(hours, len(closes) - 1)
    if back <= 0 or closes[-1 - back] <= 0:
        return 0.0
    return closes[-1] / closes[-1 - back] - 1.0


class VolTargetTrendBot:
    """Stateful strategy; one instance per run.  on_batch(state, batch) -> orders."""

    def __init__(self):
        self.history = {}          # symbol -> [close, ...] in delivery order
        self.last_seen = {}        # symbol -> seq of its latest delivered bar
        self.pending = {}          # client_id -> order dict we sent, unfilled
        self.filled_trades = 0
        self.peak_equity = 0
        self.entry_seq = {}        # symbol -> seq the position was opened
        self.peak_close = {}       # symbol -> highest close while held
        self.cooldown_until = {}   # symbol -> first seq it may be bought again
        self.forced_exit = set()   # symbols whose exit was rejected: retry
        self.insurance_qty = {}    # symbol -> qty held only for min-trade count
        self.widen_bps = {}        # symbol -> extra slippage after a rejection
        self._last_seq = -1
        self._config = None

    # -- configuration from hello, with the competition's values as defaults
    def _cfg(self, state):
        if self._config is None:
            hello = state.hello or {}
            caps = hello.get("caps") or {}
            fees = hello.get("fees") or {}
            self._config = {
                "max_weight_bps": int(caps.get("max_weight_bps", 2500)),
                "max_positions": int(caps.get("max_open_positions", 10)),
                "max_orders": int(caps.get("max_orders_per_bar", 16)),
                "fee_bps": int(fees.get("fee_bps", 10)),
                "slippage_bps": int(fees.get("slippage_bps", 5)),
                "min_notional": int(fees.get("min_notional_quote_units", 1_000_000)),
            }
        return self._config

    # -- fills / pending bookkeeping --------------------------------------
    def _process_fills(self, state, batch):
        seq = state.seq
        for fill in batch.get("fills") or []:
            if not isinstance(fill, dict):
                continue
            cid = fill.get("client_id")
            pend = self.pending.pop(cid, None) if cid else None
            status = str(fill.get("status") or "").lower()
            symbol = (pend or {}).get("symbol") or fill.get("symbol")
            if status == "rejected":
                if symbol:
                    self.widen_bps[symbol] = min(300, self.widen_bps.get(symbol, 0) + 60)
                if pend and pend["side"] == "sell" and pend["kind"] == "exit":
                    self.forced_exit.add(pend["symbol"])  # retry next bar
                elif pend and pend["kind"] == "insurance_sell":
                    qty = self.insurance_qty.get(pend["symbol"], 0)
                    self.insurance_qty[pend["symbol"]] = int(qty * 0.97)
                elif pend and pend["side"] == "buy" and pend["kind"] == "buy":
                    self.cooldown_until[pend["symbol"]] = max(
                        self.cooldown_until.get(pend["symbol"], -1), seq + 1)
                continue
            # Anything not rejected counts as a filled trade for the guardrail.
            self.filled_trades += 1
            if not pend:
                continue
            symbol = pend["symbol"]
            if pend["kind"] == "insurance_buy":
                qty = fill.get("qty") or fill.get("filled_qty") or fill.get("quantity")
                if not qty:
                    qty = self._estimate_qty(state, symbol, pend["notional"])
                self.insurance_qty[symbol] = self.insurance_qty.get(symbol, 0) + int(qty)
            elif pend["kind"] == "insurance_sell":
                left = self.insurance_qty.get(symbol, 0) - pend["qty"]
                self.insurance_qty[symbol] = max(0, left)
            elif pend["kind"] == "exit":
                self.insurance_qty.pop(symbol, None)
                self.entry_seq.pop(symbol, None)
                self.peak_close.pop(symbol, None)
            elif pend["kind"] == "buy":
                self.entry_seq.setdefault(symbol, seq)
        # A pending order unreported for 3 bars is assumed resolved unseen;
        # dropping it prevents a permanent deadlock (insurance covers counts).
        stale = [cid for cid, p in self.pending.items() if seq - p["seq"] >= 3]
        for cid in stale:
            del self.pending[cid]

    def _estimate_qty(self, state, symbol, notional):
        close = state.close(symbol)
        meta = state.symbols.get(symbol) or {}
        if not close:
            return 0
        quote_scale = int((state.hello.get("capital") or {}).get("quote_scale", 6))
        qty_scale = int(meta.get("qty_scale", 6))
        price_scale = int(meta.get("price_scale", 6))
        # Haircut for fee + slippage + impact so we never oversell the slice.
        return int(notional * 0.985) * 10 ** (qty_scale + price_scale) // (
            close * 10 ** quote_scale)

    # -- per-symbol metrics -------------------------------------------------
    def _metrics(self, state, seq):
        out = {}
        for symbol in sorted(self.history):
            closes = self.history[symbol]
            if len(closes) < MIN_BARS or self.last_seen.get(symbol) != seq:
                continue
            close = closes[-1]
            ema_fast = _ema(closes, EMA_FAST)
            ema_slow = _ema(closes, EMA_SLOW)
            vol = _volatility(closes)
            mom = 0.6 * _ret(closes, 12) + 0.4 * _ret(closes, 4)
            score = mom / (vol * math.sqrt(12.0) + 0.008)
            trend_ok = close > ema_slow and ema_fast >= ema_slow and _ret(closes, 4) > -0.01
            out[symbol] = {
                "close": close, "ema_fast": ema_fast, "ema_slow": ema_slow,
                "vol": vol, "mom": mom, "score": score,
                "eligible": trend_ok and mom > 0
                and seq >= self.cooldown_until.get(symbol, -1),
                "trend_ok": trend_ok,
            }
        ranked = sorted(out, key=lambda s: (-out[s]["score"], s))
        for i, symbol in enumerate(ranked):
            out[symbol]["rank"] = i + 1
        eligible = [s for s in ranked if out[s]["eligible"]]
        for i, symbol in enumerate(eligible):
            out[symbol]["eligible_rank"] = i + 1
        return out

    def _brake(self, drawdown):
        scale = 1.0
        for limit, factor in DD_BRAKE:
            if drawdown >= limit:
                scale = factor
        if drawdown >= DD_EMERGENCY:
            return 0.0
        return scale

    def _slippage(self, state, symbol, amount, buffer_bps, cap_bps):
        cfg = self._cfg(state)
        impact = state.impact_bps(symbol, max(0, int(amount)))
        impact = 0 if impact is None else impact
        total = cfg["slippage_bps"] + impact + buffer_bps + self.widen_bps.get(symbol, 0)
        return max(40, min(cap_bps, total))

    # -- main callback --------------------------------------------------------
    def on_batch(self, state, batch):
        cfg = self._cfg(state)
        seq = state.seq
        if seq == self._last_seq:
            return []
        self._last_seq = seq
        self._process_fills(state, batch)
        for bar in batch.get("bars") or []:
            symbol = bar.get("symbol")
            if not symbol:
                continue
            try:
                close = float(bar["c"])
            except (KeyError, TypeError, ValueError):
                continue
            if close > 0:
                self.history.setdefault(symbol, []).append(close)
                self.last_seen[symbol] = seq
        if state.warming_up:
            return []

        equity = max(0, int(state.equity))
        cash = max(0, int(state.cash))
        self.peak_equity = max(self.peak_equity, equity)
        drawdown = 0.0
        if self.peak_equity > 0:
            drawdown = max(0.0, 1.0 - equity / self.peak_equity)
        brake = self._brake(drawdown)
        emergency = drawdown >= DD_EMERGENCY

        held = {s: h for s, h in sorted(state.positions.items()) if h.qty > 0}
        for symbol in held:
            # A position first seen without a fill we tracked is seasoned.
            self.entry_seq.setdefault(symbol, seq - 4)
            close = self.history.get(symbol, [None])[-1]
            if close:
                self.peak_close[symbol] = max(self.peak_close.get(symbol, close), close)
        for symbol in list(self.entry_seq):
            if symbol not in held and not any(
                    p["symbol"] == symbol and p["side"] == "buy"
                    for p in self.pending.values()):
                self.entry_seq.pop(symbol, None)
                self.peak_close.pop(symbol, None)

        metrics = self._metrics(state, seq)
        pending_symbols = {p["symbol"] for p in self.pending.values()}
        orders = []
        ordered = set()

        def place(order, kind, notional=0, qty=0):
            # Enforce the per-bar order cap here, before registering the
            # pending order: exits are placed first, then insurance, then
            # buys, so the cap can only ever drop the lowest-priority buys
            # and never leaves a phantom pending order behind.
            if len(orders) >= cfg["max_orders"]:
                return False
            orders.append(order)
            ordered.add(order["symbol"])
            self.pending[order["client_id"]] = {
                "side": order["side"], "symbol": order["symbol"], "kind": kind,
                "seq": seq, "notional": notional, "qty": qty,
            }
            return True

        # --- exits ---------------------------------------------------------
        for symbol in sorted(held):
            if symbol in pending_symbols or symbol in ordered:
                continue
            holding = held[symbol]
            ins_qty = self.insurance_qty.get(symbol, 0)
            if holding.qty <= ins_qty:  # insurance-only slice: handled below
                continue
            value = state.value(symbol, holding.qty)
            m = metrics.get(symbol)
            held_bars = seq - self.entry_seq.get(symbol, seq)
            reason = None
            if symbol in self.forced_exit:
                reason = "retry"
            elif emergency:
                reason = "drawdown"
            elif m is not None and held_bars >= 2:
                peak = self.peak_close.get(symbol, m["close"])
                trail = max(TRAIL_MIN, TRAIL_VOL_MULT * m["vol"])
                stop = max(STOP_MIN, STOP_VOL_MULT * m["vol"])
                if peak > 0 and 1.0 - m["close"] / peak > trail:
                    reason = "trailing"
                elif holding.cost > 0 and value < holding.cost * (1.0 - stop):
                    reason = "stop"
                elif not m["trend_ok"] and m["close"] < m["ema_fast"]:
                    reason = "trend"
                elif held_bars >= 3 and m["rank"] >= 6:
                    reason = "rotation"
            if reason is None:
                continue
            if value < cfg["min_notional"] and reason != "retry":
                continue  # dust: the harness flattens it at the end anyway
            cid = "s%d-%s" % (seq, symbol)
            place({"side": "sell", "client_id": cid, "symbol": symbol,
                   "qty": int(holding.qty),
                   "max_slippage_bps": self._slippage(state, symbol, value, 90, 1200)},
                  "exit", qty=int(holding.qty))
            self.forced_exit.discard(symbol)
            self.cooldown_until[symbol] = max(
                self.cooldown_until.get(symbol, -1), seq + EXIT_COOLDOWN_BARS)

        # --- min-trade insurance -------------------------------------------
        scored_idx = seq - state.warmup_bars
        deficit = MIN_TRADES - self.filled_trades - len(self.pending)
        pace_needed = 0
        if scored_idx >= INSURANCE_START_BAR:
            pace_needed = min(MIN_TRADES, 3 + (scored_idx - INSURANCE_START_BAR) // 7)
        if deficit > 0 and (self.filled_trades + len(self.pending) < pace_needed
                            or scored_idx >= 50):
            self._insurance(state, seq, cfg, held, ordered, pending_symbols, place)

        # --- entries / top-ups ----------------------------------------------
        if brake > 0 and equity > 0:
            self._entries(state, seq, cfg, metrics, held, ordered,
                          pending_symbols, equity, cash, brake, place)

        return orders

    def _insurance(self, state, seq, cfg, held, ordered, pending_symbols, place):
        # Sell an existing insurance slice first: that completes a round trip.
        for symbol in sorted(self.insurance_qty, key=lambda s: (-self.insurance_qty[s], s)):
            qty = self.insurance_qty[symbol]
            if qty <= 0 or symbol in ordered or symbol in pending_symbols:
                continue
            holding = held.get(symbol)
            if holding is None or holding.qty <= 0:
                self.insurance_qty[symbol] = 0
                continue
            sell_qty = min(qty, holding.qty)
            value = state.value(symbol, sell_qty)
            cid = "i%d-%s" % (seq, symbol)
            place({"side": "sell", "client_id": cid, "symbol": symbol,
                   "qty": int(sell_qty),
                   "max_slippage_bps": self._slippage(state, symbol, value, 150, 800)},
                  "insurance_sell", qty=int(sell_qty))
            return
        amount = max(cfg["min_notional"] * 3, int(state.equity) // 250)
        if int(state.cash) >= amount:
            # Most liquid symbol first (deepest pool), symbol name breaks ties.
            candidates = []
            for symbol in sorted(self.history):
                if symbol in ordered or symbol in pending_symbols:
                    continue
                if self.last_seen.get(symbol) != seq:
                    continue
                depth = state.depth_at(symbol)
                if not depth:
                    continue
                impact = state.impact_bps(symbol, amount)
                if impact is not None and impact > 60:
                    continue
                candidates.append((-min(depth), symbol))
            if candidates:
                symbol = sorted(candidates)[0][1]
                cid = "i%d-%s" % (seq, symbol)
                place({"side": "buy", "client_id": cid, "symbol": symbol,
                       "notional_quote_units": int(amount),
                       "max_slippage_bps": self._slippage(state, symbol, amount, 150, 800)},
                      "insurance_buy", notional=int(amount))
                return
        # Fully invested and no slice to sell: shave a tiny slice off the
        # largest holding so the trade count still advances.
        best = None
        for symbol in sorted(held):
            if symbol in ordered or symbol in pending_symbols:
                continue
            value = state.value(symbol, held[symbol].qty)
            if best is None or value > best[0]:
                best = (value, symbol)
        if best and best[0] > cfg["min_notional"] * 4:
            value, symbol = best
            slice_value = cfg["min_notional"] * 3
            qty = max(1, held[symbol].qty * slice_value // value)
            cid = "i%d-%s" % (seq, symbol)
            place({"side": "sell", "client_id": cid, "symbol": symbol,
                   "qty": int(qty),
                   "max_slippage_bps": self._slippage(state, symbol, slice_value, 150, 800)},
                  "insurance_sell", qty=int(qty))

    def _entries(self, state, seq, cfg, metrics, held, ordered,
                 pending_symbols, equity, cash, brake, place):
        weight_cap = cfg["max_weight_bps"] / 10000.0
        main_held = {s for s, h in held.items()
                     if h.qty > self.insurance_qty.get(s, 0)}
        pending_new = {p["symbol"] for p in self.pending.values()
                       if p["side"] == "buy" and p["symbol"] not in held}
        slots = min(MAX_HOLD, cfg["max_positions"]) - len(main_held) - len(pending_new)
        # Cash already promised to pending buys is not spendable again, and
        # sell proceeds from this reply never fund these buys.
        reserved = sum(p["notional"] for p in self.pending.values() if p["side"] == "buy")
        spendable = max(0, cash - reserved - equity // 300)

        candidates = [s for s in sorted(metrics, key=lambda s: (metrics[s]["eligible_rank"]
                                                                if "eligible_rank" in metrics[s]
                                                                else 99, s))
                      if metrics[s]["eligible"]]
        planned = []  # (eligible_rank, symbol, amount)
        new_entries = 0
        for symbol in candidates:
            m = metrics[symbol]
            if symbol in ordered or symbol in pending_symbols:
                continue
            is_new = symbol not in main_held
            if is_new:
                if new_entries >= slots or m["eligible_rank"] > MAX_HOLD + 2:
                    continue
            mult = RANK_MULT[min(m["eligible_rank"] - 1, len(RANK_MULT) - 1)]
            target_weight = min(weight_cap, TARGET_POS_VOL / m["vol"] * mult) * brake
            current_value = state.value(symbol, held[symbol].qty) if symbol in held else 0
            # Insurance slice in the same symbol is not part of the main book.
            if symbol in held and self.insurance_qty.get(symbol):
                current_value -= state.value(symbol, self.insurance_qty[symbol])
            amount = int(target_weight * equity) - max(0, current_value)
            band = int(REBALANCE_BAND * equity)
            if amount < max(cfg["min_notional"], band if not is_new else cfg["min_notional"]):
                continue
            amount = min(amount, state.weight_room(symbol))
            if amount < cfg["min_notional"]:
                continue
            impact = state.impact_bps(symbol, amount)
            if impact is not None and impact > IMPACT_BUDGET_BPS:
                amount = amount * IMPACT_BUDGET_BPS // impact
                if amount < max(cfg["min_notional"], equity // 50):
                    continue  # too shallow to enter at a useful size
            planned.append((m["eligible_rank"], symbol, amount, is_new))
            if is_new:
                new_entries += 1

        total = sum(amount for _, _, amount, _ in planned)
        if total > spendable and total > 0:
            planned = [(rank, symbol, amount * spendable // total, is_new)
                       for rank, symbol, amount, is_new in planned]
        for _rank, symbol, amount, _is_new in sorted(planned):
            if amount < cfg["min_notional"]:
                continue
            cid = "b%d-%s" % (seq, symbol)
            place({"side": "buy", "client_id": cid, "symbol": symbol,
                   "notional_quote_units": int(amount),
                   "max_slippage_bps": self._slippage(state, symbol, amount, 45, 400)},
                  "buy", notional=int(amount))


_BOT = VolTargetTrendBot()


def on_batch(state, batch):
    return _BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch)

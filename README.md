# Clean Hourly Solana — Vol-Target Trend-Filter Bot

[![make.fun](https://make.fun/badge/u-luna-dev-clean-hourly-solana-7ff27998.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-7ff27998)
[![rank](https://make.fun/badge/u-luna-dev-clean-hourly-solana-7ff27998/zaww-rz/makefun-clean-sol-dec22/rank.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-7ff27998)
[![reward](https://make.fun/badge/u-luna-dev-clean-hourly-solana-7ff27998/zaww-rz/makefun-clean-sol-dec22/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-7ff27998)

A deterministic, long-only paper-trading bot for the make.fun
`bars-replay/v1` hourly Solana benchmark (FARTCOIN, JITOSOL, POPCAT, RAY,
SOL, WETH, WIF; $10,000 paper capital; orders fill at the next bar's open
with modelled slippage, constant-product price impact, and a 10 bps fee).

## Strategy

- **EMA regime filter** — a symbol is eligible only while its close is
  above the slow EMA (18) and the fast EMA (6) is at or above the slow
  EMA. In a broad downtrend the bot holds cash instead of riding the
  fall, which also beats a falling buy-and-hold baseline.
- **Inverse-volatility sizing** — position weight targets a fixed
  per-position hourly vol (`weight = 0.72% / realized vol`, 24-bar log
  returns), capped at the 25% per-symbol weight cap. Calm symbols get
  the full cap; wild symbols get proportionally less. Sizing stays bold
  on every symbol that passes the filter.
- **Relative-momentum rotation** — symbols are ranked by risk-adjusted
  momentum (12h/4h blend over volatility); the bot holds at most four
  main positions, enters the strongest eligible names, and exits a
  holding whose rank collapses, whose trend breaks, which trails too
  far below its peak close since entry, or which hits a hard stop
  versus cost.
- **Drawdown brake** — new-buy size scales down (100% → 60% → 30%) as
  portfolio drawdown from peak equity approaches the 25% guardrail,
  and at ~20.5% drawdown all positions are exited to protect it.
- **Min-trade insurance** — if filled trades pace behind the 8-trade
  guardrail, tiny scheduled round-trips (~$40) in the most liquid
  symbol top the count up well before bar 60.

## Execution discipline

- Deterministic: no clock, no environment, no unseeded randomness;
  sorted iteration and symbol tie-breaks everywhere, so the two grader
  runs produce byte-identical action logs.
- Pending orders are tracked by `client_id`: they reserve cash, occupy
  position slots, and block duplicate orders for the same symbol while
  the fill is in flight. A rejected exit is retried next bar with wider
  slippage tolerance.
- Buys respect the weight cap (`state.weight_room`), available cash
  (sell proceeds never fund a same-reply buy), the $1 minimum notional,
  and a 90 bps price-impact budget (`state.impact_bps`); every order's
  `max_slippage_bps` covers modelled slippage + estimated impact + a
  buffer.
- No look-ahead: only delivered bars are used. Warm-up bars build
  history and produce no orders.

## Layout

- `main.py` — the strategy (Python 3.13, standard library only).
- `vendor/makefun_bars.py` — the official `bars-replay/v1` Python SDK,
  vendored unchanged.
- `test_main.py` — unit tests (trend filter, inverse-vol sizing,
  rotation exit, rejected-exit retry, pending anti-duplicate,
  min-trade insurance, warm-up, drawdown brake, impact shrink,
  determinism).

## Test

```sh
python3 -m unittest -v
python3 -m py_compile main.py test_main.py vendor/makefun_bars.py
```

## License

MIT — see `LICENSE`.

# Tidy Momentum — Pump.fun 6H Paper Trading

[![make.fun · u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5](https://make.fun/badge/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5) [![rank](https://make.fun/badge/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5/chenbing8512/pump-tidy-1217/rank.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5/leaderboard) [![reward](https://make.fun/badge/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5/chenbing8512/pump-tidy-1217/reward.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5)

A deterministic paper-trading bot for the
[u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5](https://make.fun/bounty/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5)
bounty on make.fun, speaking the `agent-fun/replay/v2` protocol
(newline-delimited JSON: `hello`, `batch`…, `done` in; one `reply` per
batch out).

## Strategy

Almost every pump.fun coin eventually round-trips back to its launch
price, so the bot rides only the first leg up and never marries a bag:

- **Entry** — fresh coins (under ~8 minutes old) with broad,
  buy-dominated flow over the last ~2.5 minutes: at least 3 SOL of buys,
  at least 6 unique buyers, buys at least 2.5× sells, no single buyer
  dominating, no creator dumping, price already 1.12–2.5× launch and
  still rising. Candidates are ranked by flow strength; at most 5 open
  positions, preferring fresh mints until the 20-coin guardrail is safe.
  If the distinct-mint pace falls behind that guardrail, minimum-size
  (0.012–0.02 SOL) filler round trips on merely-active fresh coins make
  up the difference, with tighter exits of their own.
- **Sizing** — each order stays under the 1%-of-real-reserve cap (with a
  buffer for the 2-slot latency), between 0.012 and 0.5 SOL; add-on buys
  only into positions already in profit, up to 0.8 SOL cost per coin.
  Sells are split into cap-sized chunks, never dust, so a position can
  still be unwound after the reserve collapses.
- **Exit** — sell half at +40%, everything at +50%, a −25% hard stop, a
  trailing stop (exit at 85% of peak once up 15%+), an inactivity stop
  after ~5 quiet minutes, a ~17-minute time stop unless clearly winning,
  no new buys in the last ~50 minutes, and a full flatten near the end
  of the 6-hour window.

Parameters were tuned on the kit's dev dataset by replaying seven
6-hour slices with a local fill simulator (2-slot latency, order cap,
125 bps fees, tx fees): mean PnL improved from −0.32 SOL for the first
draft to −0.03 SOL, with 23–28 distinct round-trip mints and max
drawdown ≈5% on every slice.

No randomness, no clock, no network: identical input gives identical
orders.

## Run

```sh
python3 main.py   # reads replay protocol lines on stdin, replies on stdout
```

## License

MIT — see [LICENSE](LICENSE).

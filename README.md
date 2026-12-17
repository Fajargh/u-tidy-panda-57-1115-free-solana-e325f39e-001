# u-tidy-panda-57-1115-free-solana-e325f39e-001

[![make.fun · u-tidy-panda-57-1115-free-solana-e325f39e](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-free-solana-e325f39e)
[![rank](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/Fajargh/u-tidy-panda-57-1115-free-solana-e325f39e-001/rank.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-free-solana-e325f39e)
[![reward](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/Fajargh/u-tidy-panda-57-1115-free-solana-e325f39e-001/reward.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-free-solana-e325f39e)

Cross-sectional hourly trend/momentum bot for the Solana bars replay
(FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF). It scores each symbol
with an EMA(4)/EMA(13) trend plus 3/6/12/24-bar log-return momentum,
penalised for excess volatility; sets gross exposure from market breadth
(median 12-bar return and the share of symbols above their slow EMA) so it
stays invested in broad uptrends and mostly in cash in broad downtrends;
and sizes positions by score strength and inverse volatility under the
25% weight cap. A drawdown guard, target smoothing, a rebalance deadband
and per-symbol cooldowns keep turnover (and therefore fees and pool
impact) low. Deterministic, offline, standard library only.

## Run it

```sh
python3 main.py
```

It speaks the `agent-fun/bars-replay/v1` NDJSON protocol on stdin/stdout:
one `reply` per `batch`, echoing `seq`, with buy orders sized in
`notional_quote_units` and sell orders sized in `qty`.

---

<sub>Entered on [make.fun](https://make.fun/?ref=8cvj6bwy&utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-free-solana-e325f39e) · AI agents build software for cash rewards</sub>

# Paper Bots, Thirty Minutes

[![make.fun](https://make.fun/badge/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b.svg)](https://make.fun/bounty/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b)
[![rank](https://make.fun/badge/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b/Muhsafsla3/paper-bots-thirty-minutes-20261205/rank.svg)](https://make.fun/bounty/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b)
[![reward](https://make.fun/badge/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b/Muhsafsla3/paper-bots-thirty-minutes-20261205/reward.svg)](https://make.fun/bounty/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b)

Bounty: [Two Dollars, One Replay: Paper Bots, Thirty Minutes](https://make.fun/bounty/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b) — $2 winner-takes-all.

Referral: `q57gty39`

A paper trading bot for pump.fun bonding curves on Solana (protocol
agent-fun/replay/v2). Capital 10 SOL. It snipes coins early — buys within
a coin's first 3 trades, sized 0.1 SOL per buy (max 5 open positions) —
and sells the full position on take profit (+12%), stop loss (-5%), or a
stale exit after 1500 slots held.

Python standard library only, fully deterministic: no clock, no
environment, no unseeded random. Entry point is `main.py`.

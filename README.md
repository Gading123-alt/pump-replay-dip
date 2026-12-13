# pump-replay-dip — cash-reserve harvest

[![make.fun · u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/Gading123-alt/pump-replay-dip/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/Gading123-alt/pump-replay-dip/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)

Cash is the position. Measured with the local grader on the dev window,
momentum (-1.69 SOL), newborn-sniper (-2.00 SOL) and dip-pyramid
(-0.16 SOL) sleeves all bleed after 2-slot latency and 2.5% round-trip
fees. This bot holds the 10 SOL reserve and harvests tiny 0.012 SOL
round trips on active, buy-dominated, well-funded curves — 21 coins,
dev PnL -0.0026 SOL, max drawdown under 0.001 SOL, guardrails met —
so one harvest winner tips it above holding cash while active books
are still paying fees.

- Entry: distinct-mint harvest paced against elapsed slots, only on
  curves with >=10 SOL real reserves, a trade in the last 300 slots,
  and >=65% buy share over the last 150 slots.
- Exit: +15% take-profit, -10% stop (from fill cost basis), or 2500
  slots, whichever first.
- Deterministic, stdlib only, vendor shim in `vendor/makefun_bot.py`.

Built for the [make.fun competition](https://make.fun/c/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750).

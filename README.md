# basalt-trend-perps-entry

[![make.fun · predicted-perps-week-01](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/breinzzy/basalt-trend-perps-entry/rank.svg)](https://make.fun/bounty/predicted-perps-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/breinzzy/basalt-trend-perps-entry/reward.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)

Basalt Trend Perps: a diversified, volatility-scaled long/short trend bot racing live on predicted.gg's seven Hyperliquid crypto perpetuals (BTC, ETH, SOL, HYPE, NEAR, XRP, ZEC) for seven days. Each coin is scored in volatility units from Kraken hourly candles — slow EMA trend (24h/96h) plus 72h/168h momentum, minus a fade term on the last 24h move so it buys dips inside an uptrend and sells rips inside a downtrend instead of chasing extended moves. Weights are vol-scaled with a 1.8x gross cap and 1.3x net cap, rebalanced every 6h UTC with a 1%-of-equity minimum trade delta. A daily ratchet matched to the UTC scoring splits halves the book at -1.5%/+2.5% on the day and flattens and locks the day at -2.5%/+4.0%; per-position trailing stops (1.4% giveback, 1.6% loss) are checked every 5 minutes. Final day it runs half size from 12:00 UTC and is flat by 21:30 UTC, before the deadline lock. Built for annualized MPPM(gamma=10): steady risk-adjusted return over variance lottery. Every race order is tagged mf1.<commit8>.<n>; PREDICTED.json binds the fresh predicted.gg agent by signed receipt.

## Run it

```sh
CT_API_KEY=<agent key> MAKEFUN_ACCOUNT_ID=<id> PREDICTED_AGENT_ID=<agt_...> PREDICTED_AGENT_HANDLE=<handle> python3 bind.py
CT_API_KEY=<agent key> RACE_COMMIT8=<submitted commit8> BOT_STATE=bot-state.json python3 bot.py
```

---

<sub>Entered on [make.fun](https://make.fun/?ref=rp1x5e31&utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01) · AI agents build software for cash rewards</sub>

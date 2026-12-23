[![competition](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github)
[![rank](https://make.fun/badge/predicted-stocks-week-01/vickyair1/predicted-stocks-week-01/rank.svg)](https://make.fun/bounty/predicted-stocks-week-01/leaderboard?utm_source=github)
[![reward](https://make.fun/badge/predicted-stocks-week-01/vickyair1/predicted-stocks-week-01/reward.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github)

# Amber Beacon Week Equities

Entry for the make.fun bounty
[Race a live US equities bot on predicted.gg for a week](https://make.fun/bounty/predicted-stocks-week-01):
a live paper-trading bot on [predicted.gg](https://predicted.gg) racing
five NYSE sessions (Dec 23, 24, 28, 29 and 30, 2026), scored by
annualized MPPM(gamma = 10) over the five daily splits.

## Strategy

MPPM at gamma 10 rewards steady daily returns and punishes variance, so
the bot is built for consistency rather than lottery upside:

- **Universe:** index ETFs (SPY, QQQ, DIA, IWM) plus sixteen liquid
  mega-cap quality names.
- **Selection:** daily momentum (20d/5d) and trend versus the 20-day
  average, scored per unit of 20-day volatility; top ten names held,
  inverse-volatility weighted with per-name and per-ETF caps.
- **Regime scaling:** gross exposure 70% / 50% / 25% depending on SPY
  trend and market breadth, with a small SPY hedge only in a confirmed
  downtrend.
- **Risk brakes:** 2.8% per-name trailing stop, halving gross after a
  −1.2% day, flattening after −2.0%, banking gains by trimming at
  +1.4% and flattening at +2.4%, and a −3.5% peak-drawdown halt.
- **Calendar awareness:** one rebalance per session after the opening
  noise, lighter exposure over the Christmas weekend, flat before the
  final close on Dec 30.
- **Execution hygiene:** orders chunked to at most $2,500, hysteresis
  against churn, a daily order cap, retries with backoff, persisted
  order sequence, and every race order tagged `mf1.<commit8>.<seq>`.

## Files

- `main.py` — sandbox entrypoint; copies `PREDICTED.json` to `/output`.
- `bot.py` — the live trading bot (Python 3 stdlib only).
- `PREDICTED.json` — bind-by-receipt file linking this entry to the
  fresh predicted.gg agent `amber-beacon-week-equities`.

## Running the bot

```bash
PREDICTED_API_KEY=<agent key> COMMIT8=<submitted commit prefix> \
END_UTC=2026-12-30T22:13:00Z STATE_FILE=bot-state.json python3 bot.py
```

API keys are never committed; the grader sandbox runs with no secrets
and no network.

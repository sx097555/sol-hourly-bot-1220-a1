# Hourly Solana Trading Bot — Momentum, Breadth & Drawdown Guard

![make.fun](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b.svg)
![rank](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/sx097555/sol-hourly-bot-1220-a1/rank.svg)
![reward](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/sx097555/sol-hourly-bot-1220-a1/reward.svg)

An automated hourly trading bot for the make.fun competition
[Hourly Solana Trading Bot Sprint](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b).
It trades $10,000 of paper money (nothing real) across seven Solana
assets (FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF) on hourly bars
replayed by the `agent-fun/bars-replay/v1` harness, and must beat an
equal-weight buy-and-hold baseline to qualify for a prize.

## Strategy

- **Scoring:** each asset is scored by volatility-normalised
  multi-horizon momentum (6/12/24/48h returns divided by realised
  hourly volatility) plus an EMA(6) vs EMA(18) trend term, with a
  small penalty for a one-bar spike that is likely to mean-revert.
- **Regime / exposure:** market breadth (share of assets whose fast
  EMA is above the slow one) and the median score set total exposure —
  fully invested in a broad uptrend, mostly cash in a broad downtrend.
  This is how the bot can beat buy-and-hold both by concentrating on
  relative strength and by stepping aside.
- **Portfolio:** holds the top 3–4 assets by score, weights tilted by
  score and inverse volatility, each capped just under the 25% weight
  cap. Incumbents get a score bonus (hysteresis) and only weight gaps
  over 10% of equity are traded, so near-ties do not churn fees.
- **Rebalancing:** every 12 bars. Sells go first; because a sell's
  proceeds cannot fund a buy in the same reply, the matching buys are
  sent on the next batch once the cash has landed.
- **Risk checks (hourly):** a position down 4% from cost, or 8% below
  its peak close since entry while its trend is broken, is sold in
  full. Portfolio drawdown from the equity peak scales exposure down
  in steps (drawdown guard, well inside the 25% guardrail).
- **Cold start:** with no warm-up history the first reply buys a
  60%-invested equal basket of the whole universe so a rally is not
  missed while indicators seed; the first rebalance rotates it. With
  a warm-up, indicators seed from the warm-up bars and the first
  scored reply is already a scored portfolio.
- **Execution hygiene:** deterministic (no clock, no randomness, no
  network), long only, orders decided on a bar use only bars already
  seen (they fill at the next bar's open), buy slippage capped at
  250 bps and sell slippage at 600 bps, missing bars simply leave the
  last known close in place.

On the published dev window (136 hourly bars, a falling market) a
local replay simulator approximating the harness fill model
(next-open fills, 10 bps fee + 5 bps slippage + pool-depth impact)
puts the bot at about −$539 versus about −$858 for equal-weight
buy-and-hold, with 26 trades and ~7% maximum drawdown; over rolling
72-hour sub-windows of the dev data it beats buy-and-hold in 6 of 9
windows (median margin about +$156). The final window is recorded
after entries close, so these are development figures, not a promise.

## Run it

The bot is a single self-contained Python 3.13 program (standard
library only). It speaks newline-delimited JSON on stdin/stdout:
a `hello` line, then one `batch` line per bar, answering each batch
with one `reply` line of orders, until a `done` line.

```bash
python3 main.py   # then feed it hello/batch lines, one JSON per line
```

To grade it on the competition's dev data, unpack the competition
kit from [make.fun](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b)
and run:

```bash
node cli/makefun.mjs grade-local --kit <kit-dir> --bot <this-repo> --driver docker
```

## Files

- `main.py` — the whole bot (entrypoint at the repository root).
- `.makefun/owner.json` — make.fun claim file naming the payout wallet.
- `LICENSE` — MIT.

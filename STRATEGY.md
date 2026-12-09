# STRATEGY.md — BTC Ledger bot

## The game
The bot starts with 1.0 BTC of paper money and answers one decision per
15-minute candle line (ETH, SOL, RAY, each quoted in BTC). Score =
final BTC × (1 − worst drawdown), with a 0.3% fee on every trade, fills at
the next candle's open, minimum size 20% of total holdings. The grading
candles are recorded after entries close, so nothing here is tuned to them:
every threshold is computed from the candles the bot has already seen.

## Core idea: BTC by default
Holding BTC scores exactly 1.0 with zero drawdown. Every alt trade must
beat BTC net of the 0.6% round-trip fee *and* survive the drawdown
multiplier. So the bot sits in BTC unless a trend is confirmed, trades
rarely, and exits fast. Churn is what loses on 15-minute candles: the
first version of this bot (fast EMA 8/32, 1.5% stop, no guard reset) made
16 round trips on the practice window and scored 0.921 — below holding.
The shipped version makes 5 trades there and scores 1.009.

## Entry (per asset, independent)
- Warmup: 64 candles of history before any entry.
- Trend: fast EMA(16) above slow EMA(64) by a band B =
  max(1.0%, 3 × trailing mean |15-min return| over 24 candles). The band
  adapts to each asset's own noise (RAY is noisier than ETH, so its band
  is wider automatically) and is always wider than the round-trip fee.
- Confirmation: the trend must hold on 4 consecutive lines — a one-candle
  EMA flicker is noise, not a trend worth paying for.
- Size: 20% of total holdings (the minimum). No pyramiding. Max deployed
  60% if all three assets fire.
- Cooldown: 24 candles after an exit before re-entering the same asset.
- No new entries in the last 24 steps (6 hours): too little time left
  for a trend to pay its fee.

## Exit (per asset)
- Trend break: fast EMA crosses back below slow EMA.
- Trailing stop: close more than max(4.0%, 6 × recent noise) below the
  highest close since entry.
- Equity drawdown guard: if total equity (tracked in the bot's own mirror
  of the harness ledger, same fill rules) falls 2% below its peak, every
  position is liquidated to BTC. The peak resets while the bot is fully
  flat, so one bad deployment can never arm the guard forever.

## Eligibility insurance
An entry with no filled trade ranks below every entry that traded and
takes no prize, even with the top score. If nothing has filled by step
120, the bot buys the minimum size (20%) in the asset with the best
64-candle momentum and exits under the normal rules — usually within a
candle or two, costing about one round-trip fee on 20% of holdings
(~0.13% of equity) in a falling market. Retried once per step until a
fill lands (steps 120–200).

## Determinism
Pure function of the candles seen so far. No clock, no randomness, no
network, no environment reads. Money math is exact integer pBTC; floats
appear only inside indicator ratios, computed in fixed order. Two runs
on the same candles give byte-identical decisions (verified by the kit's
grade-local: L1 regrade reproduced byte for byte).

## Backtest honesty
- Practice window (Dec 1–4, kit dataset): score 1.0086 BTC, final
  1.0209 BTC, worst drawdown 1.21%, 5 trades. Provisional only — the
  practice window was a strong alt uptrend (+7–10% vs BTC) and flatters
  any long-alts bot.
- Synthetic regimes (seeded random walks, 3 seeds each): up 1.002–1.011,
  down 0.994–0.998 (insurance trade only), chop 0.975–1.009, up-then-down
  0.968–0.991, down-then-up 1.011–1.018, crash 0.975–0.999. Mean 0.996,
  worst 0.968, every regime prize-eligible (≥1 filled trade). The bot
  gives back gains slowly in reversals — that is its known weak spot —
  but no regime is catastrophic, which is the point: the final window is
  unseen, so survival across regimes matters more than the practice
  number.

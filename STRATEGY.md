# Frost Ledger — strategy

A conservative trend bot for the BTC Ledger replay (ETH, SOL, RAY quoted in
BTC, 15-minute candles, 288 steps). The score is final BTC × (1 − worst
drawdown), so drawdown costs exactly as much as lost profit: this bot's first
job is to keep BTC, its second is to add a little when the market makes it
easy.

## How it decides

The bot mirrors the ledger's arithmetic in integers (BTC balance, quantities,
next-open fills, the 0.3% fee) so its view of equity, entry prices and stops
matches the replay. A pending order is applied when that asset's next line
arrives, only if it is the very next step; a later line means the order was
rejected and nothing changed.

**Entries** — buy 20% of equity (the minimum size) only when *all* of these
hold for the asset's BTC-quoted ratio:

- close above the slow EMA (64 steps) and fast EMA (32) above the slow EMA;
- 8-hour momentum (32 steps) ≥ +1.5% with an efficiency ratio ≥ 0.25
  (net move ÷ path length — the move must be a trend, not chop);
- 2-hour momentum (8 steps) not negative;
- price not overextended: close ≤ slow EMA × 1.04;
- breadth: at least 2 of the 3 assets are in an uptrend (close above slow
  EMA and positive 8-hour momentum).

At most two positions at once (≤ 40% exposure). No new entries in the last
8 steps.

**Exits** — sell the whole position on the first of:

- −3% stop from the fill price;
- 2% trailing stop once the position has been up 2%;
- close below the fast EMA (trend break);
- a 3-hour "scratch" exit if the trade is still below +0.3% after 12 steps
  (dead trades pay fees and tie up risk for nothing);
- an 18-hour time stop (72 steps).

**Risk controls**

- Cooldowns: 8 steps after any exit on that asset, 24 after a losing exit;
  two consecutive losing exits pause all entries for 32 steps.
- Kill switch: if equity drawdown from its peak reaches 2%, flatten every
  position and stop trading for the rest of the run.
- Eligibility: an entry needs a filled trade of its own. If nothing has
  filled by step 176, the bot takes one bounded trade (20% in the asset with
  the strongest 8-hour momentum; −2% stop, +2% take-profit, 8-hour time
  stop), with a hard fallback at step 260. Worst case it costs about half a
  percent of equity; in a perfectly flat window it costs only fees.

## Why so selective

The practice window (1–4 Dec) is flat for its first three quarters and rips
+9–12% in the last. Strategies tuned to trade often (the kit's momentum
baseline scores 0.62 there) bleed fees and drawdown in the flat part. The
final window (11–14 Dec) is unseen, so the design target is regime
robustness, not practice-window fit: few parameters, round numbers, entries
only on broad, efficient trends, exits that cut losers at 20% size before
they can hurt the drawdown term.

## Validation

Backtested with an exact replica of the ledger engine, and confirmed with
the kit's `grade-local` (score 1,012,243,016,064 pBTC, 9 trades, 0 rejected
decisions, L1 regrade reproduced byte for byte). Practice window:

| window | final BTC | worst DD | score | trades |
|---|---|---|---|---|
| full 288 steps | 1.020917 | 0.850% | **1.012243** | 9 |
| first half (0–143) | 0.999296 | 0.388% | 0.995419 | 2 |
| second half (144–287) | 1.021860 | 0.848% | 1.013193 | 6 |
| do-nothing (ineligible) | 1.000000 | 0% | 1.000000 | 0 |

Robustness checks on transformed practice data (same bot, same replica):
mirrored prices (uptrends become downtrends) score 0.9894; three
return-shuffled variants score 0.9945–0.9977; a steady +0.05%/step drift
scores 1.0454 and −0.05%/step scores 0.9886; a perfectly flat window scores
0.9976 with the eligibility trade costing only fees; dropping some candles
(gaps) leaves the score at 1.0130. Perturbing each key parameter ±25%
keeps the full-window score between 1.0007 and 1.0163 — no knife-edge
parameter. Two runs over the practice lines produce byte-identical output.

Quarter splits are not reported as evidence: a 72-step quarter starting
flat leaves only ~8 steps after the 64-step EMA warmup, so they measure
warmup, not strategy.

## Limits

- One position is held to the end of the practice window and closed by the
  end-of-window sale; that is by design (the sale pays the same 0.3% fee).
- The bot cannot see other assets' same-step opens before answering the
  first line of a step, so its intra-step equity estimate can differ from
  the ledger's by at most one fill's fee (~0.06% of a 20% spend). Decisions
  are sized by the ledger, not the bot, so this only nudges its kill-switch
  sampling, never an order size.
- Deterministic, standard library only, no network, no clock.

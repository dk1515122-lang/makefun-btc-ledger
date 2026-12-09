#!/usr/bin/env python3
"""BTC Ledger bot — trend follower with a drawdown guard.

Reads one candle line per asset on stdin (agent-fun/btc-ledger/v1) and
answers each line with exactly one decision: hold, buy or sell with a
whole-number percent of total holdings (20-100).

Strategy (see STRATEGY.md for the full write-up):
  * BTC is the default. The bot only leaves BTC when a per-asset trend is
    confirmed: fast EMA(16) above slow EMA(64) by a band wider than the
    round-trip fee, where the band adapts to the asset's own recent noise,
    confirmed on 4 consecutive lines.
  * It exits fast: fast EMA crossing below slow EMA, or a trailing stop
    below the peak since entry, or a 2% equity drawdown guard that
    liquidates everything to BTC.
  * One entry per asset at 20% of total holdings (the minimum size),
    no pyramiding, 24-candle cooldown after an exit, no new entries in
    the last 24 steps. Slow signals and small size are deliberate: on
    15-minute candles the round-trip fee is 0.6%, so churn is what loses.
  * Eligibility insurance: an entry with no filled trade takes no prize
    even with the top score, so if nothing has filled by step 120 the bot
    buys the minimum size in the least-bad asset once, exiting under the
    normal rules.
  * Deterministic: a pure function of the candles seen so far. No clock,
    no randomness, no network. Money math is exact integer pBTC; floats
    are used only inside indicator ratios, computed in fixed order.

The bot mirrors the harness ledger (same fill rules: orders fill at the
next candle's open with a 0.3% fee) so it can track its own equity and
run the drawdown guard. It never needs to know the final window: every
threshold is computed from the candles it has already seen.
"""

import json
import sys

ASSETS = ["ETH", "SOL", "RAY"]

PBTC = 10 ** 12            # pBTC per whole BTC
START_BTC = 10 ** 12       # 1.0 BTC of paper money, in pBTC
FEE_NUM = 9970             # after-fee multiplier: x * 9970 // 10000
FEE_DEN = 10000

FAST_SPAN = 16             # fast EMA span, in candles (4 hours)
SLOW_SPAN = 64             # slow EMA span, in candles (16 hours)
NOISE_WIN = 24             # candles used for the trailing noise estimate
WARMUP = 64                # candles of history before any entry
ENTRY_PCT = 20             # percent of total holdings per entry
COOLDOWN = 24              # candles after an exit before re-entering
INSURANCE_FROM_STEP = 120  # earliest step for the eligibility trade
INSURANCE_TO_STEP = 200    # latest step for the eligibility trade
DD_GUARD = 0.02            # equity drawdown that liquidates everything
STOP_MIN = 0.04            # trailing-stop floor: 4.0% below entry peak
STOP_NOISE_MULT = 6.0      # trailing stop also >= 6x recent noise
ENTRY_STREAK = 4           # trend must confirm on 4 consecutive lines
BAND_MIN = 0.01           # entry-band floor: 1.0% (round trip is 0.6%)
BAND_NOISE_MULT = 3.0      # entry band also >= 3x recent noise
NO_ENTRY_AFTER_STEP = 264  # no new entries in the last 24 steps (6 hours)


def ema_alpha(span):
    return 2.0 / (span + 1.0)


class AssetState:
    """Per-asset history, indicators and position, all from seen candles."""

    def __init__(self):
        self.closes = []          # close prices in pBTC, in order seen
        self.fast = None          # fast EMA of closes (float pBTC)
        self.slow = None          # slow EMA of closes (float pBTC)
        self.qty = 0              # units held, in 10^-12 units
        self.peak = 0             # highest close seen while in position
        self.cooldown_until = -1  # step index before which no re-entry
        self.pending = None       # ('buy', spend_pbtc) or ('sell', qty)
        self.trend_streak = 0     # consecutive lines with a confirmed trend

    def observe(self, close):
        self.closes.append(close)
        if self.fast is None:
            self.fast = float(close)
            self.slow = float(close)
        else:
            a_fast = ema_alpha(FAST_SPAN)
            a_slow = ema_alpha(SLOW_SPAN)
            self.fast = a_fast * close + (1.0 - a_fast) * self.fast
            self.slow = a_slow * close + (1.0 - a_slow) * self.slow
        if self.qty > 0 and close > self.peak:
            self.peak = close
        # A trend only counts once it has confirmed on consecutive lines:
        # a one-candle EMA flicker is noise, not a trend worth paying for.
        if self.trend_up():
            self.trend_streak += 1
        else:
            self.trend_streak = 0

    def noise(self):
        """Mean absolute 15-minute return over the trailing window."""
        n = len(self.closes)
        if n < 2:
            return 0.0
        start = max(1, n - NOISE_WIN)
        total = 0.0
        count = 0
        for i in range(start, n):
            prev = self.closes[i - 1]
            if prev > 0:
                total += abs(self.closes[i] / prev - 1.0)
                count += 1
        if count == 0:
            return 0.0
        return total / count

    def entry_band(self):
        return max(BAND_MIN, BAND_NOISE_MULT * self.noise())

    def stop_distance(self):
        return max(STOP_MIN, STOP_NOISE_MULT * self.noise())

    def momentum(self):
        """Return over the slow-EMA horizon: close vs 64 candles ago."""
        n = len(self.closes)
        if n < 2:
            return 0.0
        ref = self.closes[max(0, n - 1 - SLOW_SPAN)]
        if ref <= 0:
            return 0.0
        return self.closes[-1] / ref - 1.0

    def trend_up(self):
        """Confirmed uptrend: fast EMA above slow EMA by the entry band."""
        if self.fast is None or self.slow is None or self.slow <= 0:
            return False
        return self.fast > self.slow * (1.0 + self.entry_band())

    def trend_down(self):
        """Trend broken: fast EMA back below slow EMA."""
        if self.fast is None or self.slow is None:
            return False
        return self.fast < self.slow

    def stopped_out(self, close):
        """Trailing stop: close fell far enough below the peak since entry."""
        if self.qty <= 0 or self.peak <= 0:
            return False
        return close < self.peak * (1.0 - self.stop_distance())


class Ledger:
    """Mirror of the harness ledger: BTC balance, positions, pending fills."""

    def __init__(self):
        self.btc = START_BTC
        self.latest_close = {}
        self.peak_equity = START_BTC
        self.fills = 0            # filled orders of our own (must reach >= 1)
        self.insurance_step = -1  # step an eligibility buy was decided on

    def equity(self, states):
        total = self.btc
        for asset in ASSETS:
            qty = states[asset].qty
            close = self.latest_close.get(asset)
            if qty > 0 and close:
                total += (qty * close) // PBTC
        return total

    def pending_spend(self, states):
        spend = 0
        for asset in ASSETS:
            pending = states[asset].pending
            if pending is not None and pending[0] == "buy":
                spend += pending[1]
        return spend

    def fill_pending(self, asset, open_price, state):
        """Fill the asset's pending order at this candle's open, per rules."""
        pending = state.pending
        state.pending = None
        if pending is None:
            return
        if pending[0] == "buy":
            spend = pending[1]
            after_fee = (spend * FEE_NUM) // FEE_DEN
            qty = (after_fee * PBTC) // open_price if open_price > 0 else 0
            if qty <= 0:
                return  # rejected at the fill: takes no BTC
            self.btc -= spend
            state.qty += qty
            state.peak = open_price
            self.fills += 1
        else:  # sell
            qty = pending[1]
            if qty <= 0 or state.qty <= 0:
                return
            qty = min(qty, state.qty)
            proceeds = ((qty * open_price) // PBTC * FEE_NUM) // FEE_DEN
            self.btc += proceeds
            state.qty -= qty
            self.fills += 1
            if state.qty == 0:
                state.peak = 0


def decide(asset, close, step, ledger, states):
    """One decision for one candle line. Returns a dict to print as JSON."""
    state = states[asset]

    # Equity drawdown guard: liquidate everything once equity is 2% under
    # its peak. Each asset's line triggers its own sell; the guard stays
    # armed until every position is gone. The peak resets while the bot is
    # fully flat, so one bad deployment can never arm the guard forever:
    # without the reset, an early 2% loss would force an immediate exit
    # after every later entry, and the bot could never trade again.
    equity = ledger.equity(states)
    flat = all(states[a].qty == 0 and states[a].pending is None
               for a in ASSETS)
    if flat:
        ledger.peak_equity = equity
        guard = False
    else:
        if equity > ledger.peak_equity:
            ledger.peak_equity = equity
        guard = equity < ledger.peak_equity * (1.0 - DD_GUARD)

    if state.qty > 0:
        if guard or state.trend_down() or state.stopped_out(close):
            qty = state.qty
            state.pending = ("sell", qty)
            state.cooldown_until = step + COOLDOWN
            return {"action": "sell", "pct": 100}
        return {"action": "hold"}

    # Flat in this asset: only enter on a confirmed trend, after warmup,
    # after the cooldown, never while the drawdown guard is armed, and
    # never in the last stretch of the window.
    if step < WARMUP:
        return {"action": "hold"}
    if step <= state.cooldown_until:
        return {"action": "hold"}
    if step > NO_ENTRY_AFTER_STEP:
        return {"action": "hold"}
    if guard:
        return {"action": "hold"}
    if state.trend_streak >= ENTRY_STREAK:
        pass  # confirmed trend: normal entry below
    elif insurance_applies(asset, step, ledger, states):
        pass  # eligibility trade: same sizing below
    else:
        return {"action": "hold"}

    # Size the entry: ENTRY_PCT percent of total holdings, and only spend
    # BTC we actually hold after reserving pending buys.
    spend = (equity * ENTRY_PCT) // 100
    available = ledger.btc - ledger.pending_spend(states)
    if spend <= 0 or spend > available:
        return {"action": "hold"}
    state.pending = ("buy", spend)
    return {"action": "buy", "pct": ENTRY_PCT}


def insurance_applies(asset, step, ledger, states):
    """Eligibility trade: an entry with no filled trade of its own ranks
    below every entry that traded and takes no prize, even with the top
    score. If nothing has filled by step 120, buy the minimum size in
    the least-bad asset (best 64-candle momentum) so the entry stays
    prize-eligible. It exits under the normal rules, usually within a
    candle or two, so the insurance costs about one round-trip fee on
    20% of holdings (~0.13% of equity) in a falling market. One attempt
    per step at most; retried until a fill lands.
    """
    if ledger.fills > 0:
        return False
    if step < INSURANCE_FROM_STEP or step > INSURANCE_TO_STEP:
        return False
    if ledger.insurance_step == step:
        return False
    best = None
    best_momentum = None
    for candidate in ASSETS:
        momentum = states[candidate].momentum()
        if best_momentum is None or momentum > best_momentum:
            best = candidate
            best_momentum = momentum
    if best != asset:
        return False
    ledger.insurance_step = step
    return True


def main():
    states = {asset: AssetState() for asset in ASSETS}
    ledger = Ledger()
    step = -1
    last_t = None

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
            asset = msg["asset"]
            close = int(msg["close"])
            open_price = int(msg["open"])
            t = int(msg["t"])
        except (ValueError, KeyError, TypeError):
            print(json.dumps({"action": "hold"}), flush=True)
            continue
        if asset not in states:
            print(json.dumps({"action": "hold"}), flush=True)
            continue

        if last_t is None or t != last_t:
            step += 1
            last_t = t

        state = states[asset]
        # Orders decided on the previous step fill at this candle's open,
        # before this line is answered — exactly as the harness does it.
        ledger.fill_pending(asset, open_price, state)
        ledger.latest_close[asset] = close
        state.observe(close)

        decision = decide(asset, close, step, ledger, states)
        print(json.dumps(decision, separators=(",", ":")), flush=True)


if __name__ == "__main__":
    main()

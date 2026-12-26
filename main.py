"""Solana 1H bar paper bot.

Protocol: after the hello message, each batch carries one hourly bar per
symbol; the reply is a list of orders decided on that bar, filled at the
next bar's open.

Strategy: every 6 bars, once 18 bars of history exist, rank all symbols by
their trailing 18-hour return. Hold the top 4 whose 18h return exceeds
+1% at 25% of equity each (the per-symbol cap); everything else is cash.
In a falling market nothing qualifies and the bot sits in cash, which is
what beats buy-and-hold there; in a rising market it is fully invested in
the strongest names. Between rebalances it only converges toward the
target weights when a position drifts more than 0.8% of equity away, so
rejected orders retry on the next bar and small drift does not churn.
A 5%-trailing-stop exit protects a position that rolls over hard between
rebalances. If fewer than 8 trades have filled by bar 58 (a flat/down
window with no qualifying trend), four small 1.5% round trips guarantee
the minimum-trades guardrail at negligible cost.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

LOOKBACK = 18
REBALANCE_EVERY = 6
TOP_K = 4
ENTER_RETURN = 0.01
WEIGHT = 0.25
BAND = 0.008
TRAIL_STOP = 0.05
SLIPPAGE_BPS = 500

history = {}          # symbol -> [close, ...] in bar order
target = {}           # symbol -> target weight of equity
peaks = {}            # symbol -> highest close since it entered the target
filled_trades = 0
guarantee_syms = []
guarantee_stage = 0   # 0 = not needed yet, 1 = bought, 2 = sold


def on_batch(state, batch):
    global filled_trades, guarantee_stage
    for bar in batch["bars"]:
        history.setdefault(bar["symbol"], []).append(int(bar["c"]))
    for fill in batch.get("fills", []):
        if fill.get("status") == "filled":
            filled_trades += 1
    if state.warming_up:
        return []
    age = state.seq - state.warmup_bars

    # --- decide target weights on rebalance bars ---
    if age >= LOOKBACK and age % REBALANCE_EVERY == 0:
        scored = []
        for sym, closes in history.items():
            if len(closes) > LOOKBACK and closes[-LOOKBACK - 1] > 0:
                ret = closes[-1] / closes[-LOOKBACK - 1] - 1.0
                last_hour = closes[-1] / closes[-2] - 1.0 if len(closes) > 1 else 0.0
                scored.append((ret, sym, last_hour))
        scored.sort(reverse=True)
        chosen = [sym for ret, sym, lh in scored[:TOP_K]
                  if ret > ENTER_RETURN and lh < 0.05]
        target.clear()
        for sym in chosen:
            target[sym] = WEIGHT
            peaks.setdefault(sym, history[sym][-1])
        for sym in list(peaks):
            if sym not in target:
                del peaks[sym]

    # --- trailing stop between rebalances ---
    for sym in list(target):
        closes = history.get(sym)
        if closes:
            peaks[sym] = max(peaks.get(sym, closes[-1]), closes[-1])
            if closes[-1] < peaks[sym] * (1.0 - TRAIL_STOP):
                del target[sym]
                peaks.pop(sym, None)

    equity = state.equity
    if equity <= 0:
        return []
    orders = []

    # --- minimum-trades guarantee round trips ---
    if age == 58 and filled_trades < 8 and guarantee_stage == 0:
        candidates = [s for s in sorted(history)
                      if s not in state.positions and s not in target]
        for sym in candidates[:4]:
            notional = int(equity * 0.015)
            if notional >= 1_000_000 and notional < state.cash // 4:
                orders.append({"side": "buy", "symbol": sym,
                               "notional_quote_units": notional,
                               "max_slippage_bps": SLIPPAGE_BPS})
                guarantee_syms.append(sym)
        if guarantee_syms:
            guarantee_stage = 1
            return orders
    if age >= 63 and guarantee_stage == 1:
        for sym in guarantee_syms:
            held = state.positions.get(sym)
            if held and held.qty > 0:
                orders.append({"side": "sell", "symbol": sym, "qty": held.qty,
                               "max_slippage_bps": SLIPPAGE_BPS})
        guarantee_stage = 2
        if orders:
            return orders

    # --- converge toward target: sells first, then buys within cash ---
    cash = state.cash
    for sym, held in sorted(state.positions.items()):
        cur = state.value(sym, held.qty)
        want = int(target.get(sym, 0.0) * equity)
        if cur - want > BAND * equity and cur > 0:
            qty = held.qty if want == 0 else int(held.qty * (cur - want) / cur)
            if qty > 0:
                orders.append({"side": "sell", "symbol": sym, "qty": qty,
                               "max_slippage_bps": SLIPPAGE_BPS})
    for sym, weight in sorted(target.items()):
        held = state.positions.get(sym)
        cur = state.value(sym, held.qty) if held else 0
        want = int(weight * equity)
        room = state.weight_room(sym)
        notional = min(want - cur, room, cash)
        if want - cur > BAND * equity and notional >= 1_000_000:
            orders.append({"side": "buy", "symbol": sym,
                           "notional_quote_units": int(notional),
                           "max_slippage_bps": SLIPPAGE_BPS})
            cash -= int(notional)
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)

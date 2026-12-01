"""BTC scalp race bot: mean-reversion grid on 1-minute cbBTC/USDC bars.

Strategy (long only, $1,000 paper start):
  * Bar 0 buys a $500 core position, leaving $500 of dry powder.
  * A ratcheting reference price tracks the last grid fill's close. Every
    time the close moves one grid step away from the reference, one
    $100 tranche trades back toward it: buy the dip (12 bps step), sell
    the rip (15 bps in chop, regime-dependent -- see below). A single
    bar that jumps several steps fills one tranche per step.
  * $100 is the minimum notional and also the cheapest size: at the dev
    window's mean pool depth a $100 round trip costs ~14.5 bps, against
    ~37 bps for a $1,000 block, so the bot never trades in larger blocks.
  * Trade-count guard: if fewer than 8 trades are filled by bar 60 the
    step tightens to 10 bps; fewer than 14 by bar 120, to 8 bps; fewer
    than 20 by bar 180, to 6 bps. The guard fires regardless of PnL --
    an earlier version gated it on the book being no worse than -$2,
    which disabled it exactly in the down-drift windows where the count
    is at risk. The count is binary (fail it and the prize is $0), and
    a 6-8 bps leg is nearly break-even, so late tightening costs cents.
  * Emergency count mode: from bar 120, while fewer than 20 trades are
    filled and the grid placed no order on the bar, the bot sells one
    $100 tranche on bars divisible by 10 and buys one back 5 bars later.
    This is the only rule that can trade a perfectly flat window, where
    no price-triggered rule can ever fire; it never overrides a real
    signal and stops the moment the count reaches 20.
  * Around the ADP print (bars 175-205) the step tightens to 10 bps to
    harvest the volatility spike in either direction.
  * Asymmetric, regime-adaptive steps. The buy step is 12 bps, always:
    tightening buys spends the cash too fast in a down-drift and strands
    the bot all-in. The sell step is 15 bps in chop, 25 bps when the
    60-bar return is +40 bps or more (ride the rally instead of selling
    out of it -- a symmetric grid captures only ~15% of an up-window's
    drift), and 10 bps when the 60-bar return is -40 bps or worse
    (recycle cash fast on small bounces in a falling market). In an
    uptrend, when the position has shrunk below $300, the bot reloads
    $100 on a new 20-bar high instead of sitting out the rest of the
    rally. The late trade-count guard caps the sell step (10/8/6 bps)
    on top of the regime step, so it can still manufacture trades in a
    rally when the count is short.
  * Recycle rule: stuck long with no cash and no fill for 15 bars, the
    bot sells one $100 tranche on a bounce of 10 bps off the recent low,
    freeing cash for the next dip; stuck flat with cash, it buys one
    tranche on a dip of 10 bps off the recent high. A slow grind that
    never reaches the grid step from the last fill would otherwise strand
    the bot for 100+ bars with zero trades. (Calibrated on the dev tape:
    stall bounces in a grind reach 10-18 bps, never 20.)
  * If the position is ever fully sold, it re-enters with $100 on a dip
    below the reference or on a new 20-bar high -- it never sits in cash
    while the window runs.
  * Missing bar: a batch carrying no new CBBTC bar places no order --
    the cached close is stale and must not be traded on. Fills reported
    in such a batch are still processed.
  * No stop-loss: the drawdown guardrail (25%) is far above anything this
    design produces, and a hard stop would only lock in drift losses.

Determinism: pure integer arithmetic on the bars seen, no wall clock, no
network, no randomness. The same bars always produce the same orders.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars

SYMBOL = "CBBTC"

CORE_NOTIONAL = 500_000_000      # $500 core buy at bar 0, micro-USDC
TRANCHE = 100_000_000            # $100 per grid leg, micro-USDC
BUY_BASE_BPS = 12
SELL_BASE_BPS = 15
SELL_UP_BPS = 25                 # sell step in an uptrend: ride the rally
SELL_DOWN_BPS = 10               # sell step in a downtrend: recycle fast
TREND_BARS = 60
TREND_BPS = 40
RELOAD_MAX_VALUE = 300_000_000   # reload while the position is under $300
ADP_STEP_BPS = 10
ADP_START = 175
ADP_END = 205
# Trade-count guard, firing earlier and harder than the first draft: the
# count is the binding constraint, and a 6-8 bps leg is nearly break-even
# (~14.5 bps round-trip cost vs 12-16 bps captured), so late tightening
# costs cents while buying the 20-trade bar.
GUARD_BAR_1 = 60
GUARD_TRADES_1 = 8
GUARD_STEP_1 = 10
GUARD_BAR_2 = 120
GUARD_TRADES_2 = 14
GUARD_STEP_2 = 8
GUARD_BAR_3 = 180
GUARD_TRADES_3 = 20
GUARD_STEP_3 = 6
# Guard equity gate REMOVED (fixer): the gate fired only while the book
# was >= -$2, i.e. never in the down-drift windows where the count is
# at risk. The count is binary; churn cost (~$0.15/round trip) is cheap.
MAX_SLIPPAGE_BPS = 200
REENTRY_LOOKBACK = 20
RECYCLE_STALL = 15               # bars without a fill before recycling
RECYCLE_BOUNCE_BPS = 10          # bounce off the 20-bar extreme that frees a leg
PRICE_SCALE = 5
QTY_SCALE = 8
QUOTE_SCALE = 6

# Mutable run state: closes seen, grid reference, filled-trade count,
# closes by bar time (to map a fill back to its decision bar's close),
# and the bar of the most recent fill (for the recycle rule).
closes = []
closes_by_t = {}
reference = None
trades = 0
last_fill_seq = -1


def _qty_for_notional(notional, price):
    """Smallest qty worth at least `notional` micro-USDC at `price` (ceil)."""
    num = notional * 10 ** (QTY_SCALE + PRICE_SCALE)
    den = price * 10 ** QUOTE_SCALE
    return (num + den - 1) // den


def _steps_for(seq, filled_trades, closes):
    """(buy_step, sell_step, uptrend) for this bar.

    Buys always use the 12 bps base step: tightening buys spends the cash
    too fast in a down-drift and strands the bot all-in. Sells use a
    regime base (15 bps chop, 25 bps uptrend so the bot rides rallies
    instead of selling out of them, 10 bps downtrend to recycle cash fast
    on small bounces), tightened late by the ADP window and by the
    trade-count guard. The guard cap applies on top of the regime step --
    in a rally the count is made by selling, so the guard must be able to
    tighten sells there too. The guard fires regardless of PnL: gating it
    on the book disabled it exactly in the down-drift windows where the
    count is at risk.
    """
    sell_cap = None
    if ADP_START <= seq <= ADP_END:
        sell_cap = ADP_STEP_BPS
    if True:  # guard fires regardless of PnL (gate removed)
        if seq >= GUARD_BAR_3 and filled_trades < GUARD_TRADES_3:
            sell_cap = GUARD_STEP_3 if sell_cap is None else min(sell_cap, GUARD_STEP_3)
        elif seq >= GUARD_BAR_2 and filled_trades < GUARD_TRADES_2:
            sell_cap = GUARD_STEP_2 if sell_cap is None else min(sell_cap, GUARD_STEP_2)
        elif seq >= GUARD_BAR_1 and filled_trades < GUARD_TRADES_1:
            sell_cap = GUARD_STEP_1 if sell_cap is None else min(sell_cap, GUARD_STEP_1)
    buy_step = BUY_BASE_BPS
    trend = 0
    if len(closes) > TREND_BARS:
        trend = (closes[-1] - closes[-TREND_BARS - 1]) * 10000 // closes[-TREND_BARS - 1]
    if trend >= TREND_BPS:
        sell_step = SELL_UP_BPS
        uptrend = True
    elif trend <= -TREND_BPS:
        sell_step = SELL_DOWN_BPS
        uptrend = False
    else:
        sell_step = SELL_BASE_BPS
        uptrend = False
    if sell_cap is not None:
        sell_step = min(sell_step, sell_cap)
    return buy_step, sell_step, uptrend


def on_batch(state, batch):
    global reference, trades, last_fill_seq
    if state.warming_up:
        return []
    close = state.close(SYMBOL)
    if close is None:
        return []
    for fill in batch.get("fills", []):
        if fill.get("status") == "filled" and not str(fill.get("client_id", "")).startswith("_"):
            trades += 1
            last_fill_seq = state.seq
            # The reference is the close of the bar the filled order was
            # decided on: a rejected order must never move it, and a fill's
            # own price is only known a bar later.
            decided = fill.get("decided_bar")
            if decided in closes_by_t:
                reference = closes_by_t[decided]
    # Fresh-bar check (fixer): a batch carrying no new CBBTC bar must not
    # trade on the stale cached close (fills above were still processed).
    if not any(b.get("symbol") == SYMBOL for b in batch.get("bars", [])):
        return []
    closes.append(close)
    closes_by_t[state.t] = close
    seq = state.seq

    held = state.positions.get(SYMBOL)
    held_qty = held.qty if held is not None else 0
    cash = state.cash

    # Bar 0: buy the core. The reference is set when its fill lands (the
    # next batch), from the fill's decided bar -- never from an order that
    # may have been rejected.
    if seq == 0 and held_qty == 0:
        if cash >= CORE_NOTIONAL:
            return [{"side": "buy", "symbol": SYMBOL,
                     "notional_quote_units": CORE_NOTIONAL,
                     "max_slippage_bps": MAX_SLIPPAGE_BPS}]
        return []
    if reference is None:
        reference = close

    buy_step, sell_step, uptrend = _steps_for(seq, trades, closes)
    move_bps = (close - reference) * 10000 // reference
    orders = []

    if held_qty > 0 and move_bps >= sell_step:
        # Price ripped up from the reference: sell $100 tranches.
        legs = move_bps // sell_step
        remaining_qty = held_qty
        for _ in range(legs):
            if len(orders) >= 16:
                break
            remaining_value = state.value(SYMBOL, remaining_qty)
            if remaining_value <= 0:
                break
            if remaining_value < 2 * TRANCHE:
                # Sell everything left; emptying is exempt from min notional.
                orders.append({"side": "sell", "symbol": SYMBOL,
                               "qty": remaining_qty,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                remaining_qty = 0
                break
            qty = _qty_for_notional(TRANCHE, close)
            if qty >= remaining_qty:
                orders.append({"side": "sell", "symbol": SYMBOL,
                               "qty": remaining_qty,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                remaining_qty = 0
                break
            orders.append({"side": "sell", "symbol": SYMBOL,
                           "qty": qty,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            remaining_qty -= qty
        if orders:
            return orders
        # No sell was placed: fall through to the recycle rule below.

    if move_bps <= -buy_step:
        # Price dipped below the reference: buy $100 tranches.
        legs = min((-move_bps) // buy_step, cash // TRANCHE, 16)
        for _ in range(legs):
            orders.append({"side": "buy", "symbol": SYMBOL,
                           "notional_quote_units": TRANCHE,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
        if orders:
            return orders
        # No buy was placed (no cash): fall through to the recycle rule.

    if len(closes) > REENTRY_LOOKBACK:
        prior_high = max(closes[-REENTRY_LOOKBACK - 1:-1])
        if close >= prior_high and cash >= TRANCHE:
            if held_qty == 0:
                # Flat: re-enter on a new 20-bar high.
                return [{"side": "buy", "symbol": SYMBOL,
                         "notional_quote_units": TRANCHE,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]
            pos_value = state.value(SYMBOL, held_qty)
            if uptrend and pos_value < RELOAD_MAX_VALUE:
                # Lightly invested in a rising market: reload on the high
                # instead of sitting out the rest of the rally.
                return [{"side": "buy", "symbol": SYMBOL,
                         "notional_quote_units": TRANCHE,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]

    # Emergency count mode (DeepSeek F3): from bar 120 while the count is
    # short of 20, manufacture trades on a fixed 5-bar cadence -- sell one
    # $100 tranche on bars divisible by 10, buy one back 5 bars later --
    # until the count reaches 20. Only fires when no other order was placed
    # this bar, and never overrides a real signal. Each leg costs ~$0.15 in
    # fees/slippage; it is the only rule that can trade a perfectly flat
    # window, where no price-triggered rule can ever fire.
    if seq >= 120 and trades < 20 and not orders:
        if seq % 10 == 0 and held_qty > 0 and state.value(SYMBOL, held_qty) >= 2 * TRANCHE:
            qty = _qty_for_notional(TRANCHE, close)
            if qty < held_qty:
                return [{"side": "sell", "symbol": SYMBOL, "qty": qty,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]
        if seq % 10 == 5 and cash >= TRANCHE:
            return [{"side": "buy", "symbol": SYMBOL,
                     "notional_quote_units": TRANCHE,
                     "max_slippage_bps": MAX_SLIPPAGE_BPS}]
    # Recycle: stuck with no fill for a while and nothing the normal rules
    # can trade. Long with no cash: sell one tranche on a bounce off the
    # recent low, freeing cash for the next dip. Flat with cash: buy one
    # tranche on a dip off the recent high. Each recycle leg costs the
    # usual ~14.5 bps round trip once it is bought back, and it is the
    # only way to keep trading through a slow grind that never reaches
    # the grid step from the last fill.
    if seq - last_fill_seq >= RECYCLE_STALL and len(closes) > REENTRY_LOOKBACK:
        if held_qty > 0 and cash < TRANCHE:
            pos_value = state.value(SYMBOL, held_qty)
            low = min(closes[-REENTRY_LOOKBACK:])
            if pos_value >= 2 * TRANCHE and close * 10000 >= low * (10000 + RECYCLE_BOUNCE_BPS):
                qty = _qty_for_notional(TRANCHE, close)
                if qty >= held_qty:
                    qty = held_qty
                return [{"side": "sell", "symbol": SYMBOL, "qty": qty,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]
        if held_qty == 0 and cash >= TRANCHE:
            high = max(closes[-REENTRY_LOOKBACK - 1:-1])
            if close * 10000 <= high * (10000 - RECYCLE_BOUNCE_BPS):
                return [{"side": "buy", "symbol": SYMBOL,
                         "notional_quote_units": TRANCHE,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]
    return orders


makefun_bars.run(on_batch)

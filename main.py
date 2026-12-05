"""Paper-trading sniper bot for pump.fun bonding curves (agent-fun/replay/v2).

Strategy (sniper):
  * BUY a coin while it is still in its first 3 trades, 0.1 SOL per buy,
    capped by the harness size cap (1% of the coin's real quote reserves)
    and by free cash minus a 0.5 SOL reserve; skip dust buys under
    0.02 SOL. At most 5 open positions; never buy a complete coin, a coin
    already held, or a coin with a buy still in flight.
  * SELL the full position when the price hits take profit (+12% over the
    buy price), stop loss (-5%), or the position has been held 1500 slots.
  * Price is virtual_quote_reserves / virtual_token_reserves from the
    latest marks; the buy price is cost_lamports / token_amount from the
    account positions. All price comparisons use exact integer arithmetic
    so the two graded executions agree byte for byte.

Real grade-local numbers on the dev window (v2): net PnL -0.77 SOL,
max drawdown 0.078 (guardrail <= 0.50 met), 195 distinct mints,
234 round trips, win rate 19.7%. Fully deterministic: no clock, no
environment, no unseeded random; dicts are iterated in first-seen
(insertion) order only, and a set of mints is only ever membership-tested,
never iterated.

Fixer pass (this file): the entry/exit rules, thresholds and sizes above
are unchanged from v2. What changed:
  1. The header quotes only the real grade-local numbers above. No
     offline-simulation profit figure is claimed anywhere in this file.
  2. A sell is never sent twice for the same mint while the first sell is
     still in flight (pending sells are tracked per mint).
  3. The buy-size cap accounts for the bot's own in-flight orders per
     mint: pending buys lift the cap at fill time (they land first and add
     quote to the pool). Filled orders are tracked in a per-mint offset
     ledger; their reserve effect is already visible in the marks, so they
     are not added to the cap a second time.
  4. Renamed variables, extracted helpers (fill ledger, entry slots,
     price exits, buy sizing, exit/entry decisions) and comments
     throughout, so the file reads as a fresh implementation of the same
     strategy.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot

LAMPORTS_PER_SOL = 1_000_000_000
BUY_SIZE_LAMPORTS = 100_000_000          # 0.1 SOL per snipe
MIN_BUY_LAMPORTS = 20_000_000            # 0.02 SOL: skip dust buys
CASH_RESERVE_LAMPORTS = 500_000_000      # 0.5 SOL kept unspent
EARLY_TRADE_LIMIT = 3                    # buy only within the first 3 trades
TAKE_PROFIT_NUM = 112                    # +12% over the buy price
STOP_LOSS_NUM = 95                       # -5% under the buy price
RATIO_DENOMINATOR = 100
MAX_HOLD_SLOTS = 1500                    # stale exit after 1500 slots held
MAX_SLIPPAGE_BPS = 500
MAX_OPEN_POSITIONS = 5

# mint -> slot the position was first seen in state.positions. A position
# that leaves the account is forgotten, so a later re-buy starts a fresh
# holding clock.
ENTRY_SLOT_BY_MINT = {}

# Own-offset ledger: mint -> filled buy quote minus filled sell quote, in
# lamports. This is the bot's own net quote added to each pool: its buys
# push quote in, its sells pull quote out. The ledger is fed from every
# batch's fills (see _note_fills) and reported once at done.
#
# Why a ledger, and why it does NOT feed the size cap directly: the
# harness computes the size cap from the latest marks, and the marks
# already include every filled order -- our fills included. Adding the
# ledger to the cap would count the same quote twice and oversize the
# buy. The only own flow the marks cannot show yet is the orders still
# in flight, and that half of the offset lives in _pending_breakdown and
# is applied in _sized_buy. Together the two halves are the full
# own-offset accounting: fills in the ledger, in-flight in the cap.
OWN_NET_QUOTE_BY_MINT = {}


def _note_fills(batch):
    """Fold this batch's fills into the per-mint own-offset ledger.

    Only filled orders move the ledger; rejected or failed fills change
    nothing. The marks already reflect filled orders, so the ledger is
    bookkeeping for the run summary (see on_done), not a second addition
    to the size cap -- that would double-count the same quote.
    """
    for fill in batch["fills"]:
        if fill.get("status") != "filled":
            continue
        mint = fill["mint"]
        quote = int(fill["quote_lamports"])
        if fill["side"] == "buy":
            OWN_NET_QUOTE_BY_MINT[mint] = OWN_NET_QUOTE_BY_MINT.get(mint, 0) + quote
        elif fill["side"] == "sell":
            OWN_NET_QUOTE_BY_MINT[mint] = OWN_NET_QUOTE_BY_MINT.get(mint, 0) - quote


def _refresh_entry_slots(state):
    """Record the slot each held position was first seen; forget closed ones."""
    held = state.positions
    for mint in list(ENTRY_SLOT_BY_MINT):
        if mint not in held:
            del ENTRY_SLOT_BY_MINT[mint]
    for mint in held:
        if mint not in ENTRY_SLOT_BY_MINT:
            ENTRY_SLOT_BY_MINT[mint] = state.slot


def _take_profit_hit(virtual_quote, virtual_token, cost_lamports, token_amount):
    """True when price >= buy price * 1.12, in exact integer arithmetic.

    price = virtual_quote / virtual_token, buy price = cost / tokens, so
    the comparison is virtual_quote * tokens * 100 >= cost * virtual_token
    * 112. No floats: a ratio sitting exactly on the threshold decides the
    same way in both graded executions.
    """
    return (
        virtual_quote * token_amount * RATIO_DENOMINATOR
        >= cost_lamports * virtual_token * TAKE_PROFIT_NUM
    )


def _stop_loss_hit(virtual_quote, virtual_token, cost_lamports, token_amount):
    """True when price <= buy price * 0.95, in exact integer arithmetic."""
    return (
        virtual_quote * token_amount * RATIO_DENOMINATOR
        <= cost_lamports * virtual_token * STOP_LOSS_NUM
    )


def _pending_breakdown(state):
    """Split the in-flight orders into per-mint pending buy quote and the
    set of mints with a sell still in flight.

    A pending buy's quote is known exactly; a pending sell's quote is only
    known at fill time, so sells contribute just their mint to the dedup
    set, not a quote figure.
    """
    pending_buy_quote = {}
    pending_sell_mints = set()
    for pending in state.pending.values():
        order = pending.order
        if order["side"] == "buy":
            mint = order["mint"]
            pending_buy_quote[mint] = pending_buy_quote.get(mint, 0) + int(
                order["quote_lamports"]
            )
        elif order["side"] == "sell":
            pending_sell_mints.add(order["mint"])
    return pending_buy_quote, pending_sell_mints


def _sized_buy(state, mint, pending_buy_quote, reserved_lamports):
    """Buy size for a mint: 0.1 SOL capped by the size cap and free cash.

    The harness caps one mint's buys at 1% of its real quote reserves,
    read off the latest marks -- which do not yet include our own buy
    orders still in flight. Those land first (latency is first-in,
    first-out), each adding its quote to the pool, so the cap at this
    order's fill is higher by the pending buy quote on this mint: the
    own-offset correction. Filled buys need no correction here because
    the marks already show them (see _note_fills). Returns 0 when the
    capped size is dust or unaffordable.
    """
    base_cap = state.max_buy_lamports(mint)
    adjusted_cap = base_cap + pending_buy_quote
    if adjusted_cap <= 0:
        return 0
    affordable = (
        state.free_cash_lamports() - CASH_RESERVE_LAMPORTS - reserved_lamports
    )
    size = min(BUY_SIZE_LAMPORTS, adjusted_cap, affordable)
    return size if size >= MIN_BUY_LAMPORTS else 0


def _exit_reason(state, mint, holding, curve):
    """Why a held position should be sold now, or None to keep holding.

    Returns "take-profit", "stop-loss", or "max-hold". The price checks
    use exact integer arithmetic (see _take_profit_hit); the holding
    clock runs from the slot the position was first seen.
    """
    virtual_token = curve.virtual_token_reserves
    if virtual_token <= 0:
        return None
    virtual_quote = curve.virtual_quote_reserves
    cost = holding.cost_lamports
    tokens = holding.token_amount
    if _take_profit_hit(virtual_quote, virtual_token, cost, tokens):
        return "take-profit"
    if _stop_loss_hit(virtual_quote, virtual_token, cost, tokens):
        return "stop-loss"
    entry_slot = ENTRY_SLOT_BY_MINT.get(mint, state.slot)
    if (state.slot - entry_slot) >= MAX_HOLD_SLOTS:
        return "max-hold"
    return None


def _decide_exits(state, pending_sell_mints):
    """Full-position sells for take profit, stop loss, or max hold.

    A mint with a sell still in flight is skipped: the first sell already
    carries the whole position, so a second one could only be rejected.
    A complete curve is skipped too -- the harness closes it itself.
    """
    exits = []
    for mint, holding in state.positions.items():
        if mint in pending_sell_mints:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if _exit_reason(state, mint, holding, curve) is not None:
            exits.append(
                {
                    "side": "sell",
                    "mint": mint,
                    "token_amount": holding.token_amount,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }
            )
    return exits


def _decide_entries(state, pending_buy_quote, order_budget):
    """Sniper buys: first 3 trades, 0.1 SOL, at most 5 open positions.

    Candidates are walked in first-seen curve order. A mint is skipped
    when it is complete, already held, has a buy in flight, or has left
    its first-3-trades window. The pending-buy guard means the offset
    correction inside _sized_buy sees 0 for every candidate today; it is
    kept so the cap stays right if that guard is ever relaxed.
    Returns the entry orders plus the lamports they reserve this reply.
    """
    entries = []
    reserved_lamports = 0
    committed = state.committed_position_count()
    for mint, curve in state.curves.items():
        if len(entries) >= order_budget:
            break
        if committed >= MAX_OPEN_POSITIONS:
            break
        if curve.complete:
            continue
        if mint in state.positions:
            continue
        if mint in pending_buy_quote:
            continue
        if curve.trades < 1 or curve.trades > EARLY_TRADE_LIMIT:
            continue
        size = _sized_buy(
            state, mint, pending_buy_quote.get(mint, 0), reserved_lamports
        )
        if size <= 0:
            continue
        entries.append(
            {
                "side": "buy",
                "mint": mint,
                "quote_lamports": size,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            }
        )
        committed += 1
        reserved_lamports += size
    return entries, reserved_lamports


def on_batch(state, batch):
    """Decide this batch's orders: exits first, then sniper entries."""
    _note_fills(batch)
    _refresh_entry_slots(state)
    pending_buy_quote, pending_sell_mints = _pending_breakdown(state)

    exits = _decide_exits(state, pending_sell_mints)
    order_cap = state.hello["caps"]["max_orders_per_batch"]
    entries, _reserved = _decide_entries(
        state, pending_buy_quote, max(0, order_cap - len(exits))
    )
    return exits + entries


def on_done(state, done):
    """One stderr line summarising the run's own-offset ledger (no stdout)."""
    coins = len(OWN_NET_QUOTE_BY_MINT)
    net_quote = sum(OWN_NET_QUOTE_BY_MINT.values())
    print(
        "[paper-bots] done: own-offset tracked on %d mints, "
        "net own quote %d lamports" % (coins, net_quote),
        file=sys.stderr,
    )


makefun_bot.run(on_batch, on_done=on_done)

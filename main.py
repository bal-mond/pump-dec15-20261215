"""Pump.fun 6H Paper Sprint (Dec 15) -- deep-dip reversion, tightened.

Protocol: agent-fun/replay/v2. The grader runs ``python3 -P -s main.py``; the
vendored SDK shim (vendor/makefun_bot.py, copied from the kit as its docs
instruct) owns the wire: one JSON hello, then one batch per slot (fills,
account, marks, events), one reply of orders per batch. This file is the
strategy: ``on_batch(state, batch) -> [orders]``, a pure deterministic
function of the batch stream (no clock, no randomness, no I/O), so the two
graded executions produce byte-identical action logs. Paper money only.

Competition facts (kit competition.yaml): 10 SOL paper capital, at most 5
open positions, each reply's buys on one coin capped at 1% of its real SOL
reserve, at most 16 orders per batch, 2-slot latency, curve fees 95 bps
protocol + 30 bps creator = 125 bps per side, tx fee 5_000 + 100_000
lamports per order sent. Guardrails: a round trip of at least 0.01 SOL on
each of at least 20 coins and max drawdown <= 50%; only a net PnL above 0
(after every fee) can take a paid place. Ranked by net_pnl on a fresh
6-hour final window.

What changed from the Dec 14 entry, and why: that bot's offline replay on
the published dev window was +0.098 SOL over 24h, but its four disjoint 6h
slices were +0.087, -0.025, -0.126, +0.113 SOL -- the edge lived in a few
strong bounces while marginal entries bled fees in the quiet slices. A
single fresh 6h window is one slice, so this entry trades selectivity for
variance: fewer, better-confirmed entries, profits banked sooner, losers
cut sooner. Concretely, versus Dec 14:

  * liquidity floor 30 -> 40 SOL real reserve (exit depth matters more
    than entry count when only one window counts);
  * dip band 45-65% -> 50-62% below the trailing 2500-slot high (the
    shallow end was mostly noise pullbacks, the deep end mostly rugs);
  * dip confirmation 3-of-6 buys -> 4-of-6 buys with non-negative net
    flow over both the last 6 trades and the last 30 slots;
  * first tranche 0.35 -> 0.30 SOL, confirmation add 0.15 -> 0.20 SOL
    but only into stronger proof (liquidation value >= cost+6%, price
    >= entry+4%), max 0.60 SOL per coin, 2.0 SOL total exposure;
  * take-profit +12% -> +10% (bounces on these curves decay fast; +10%
    still clears the ~2.6% round-trip fee hurdle by ~4x), hard stop
    -6% -> -5%, trailing stop arms at +6% and trails 6%;
  * flow-fade exit -3 -> -2 SOL of 15-slot net flow, time stop
    300/600 -> 240/480 slots, re-entry cooldown 300 -> 400 slots.

  GUARDRAIL probes are unchanged in shape: tiny 0.011 SOL probes paced to
  reach 24 distinct coins by hour 5 (bar is 20), preferring the same dip
  shape at smaller scale (reserve >= 15 SOL, >= 25% below the high, last
  trade a buy), held with +6% / -6% / 240-slot exits; only if the pace
  falls behind late does a probe become an immediate round trip on the
  most liquid recent curve. Expected probe cost is ~0.0005 SOL each even
  if every one is an instant round trip, so the main book never churns
  for the bar.

Honest expectation: this is a small, variance-heavy edge, not a promise.
Hold-cash scores exactly 0 and cannot take a prize; equal-weight eats the
full dump distribution plus fees. The tightened book should lose less in a
quiet window than Dec 14's did and keep most of the upside in a window
with real washed-out bounces, at the cost of occasionally taking no main
trade at all -- which, against a 125 bps-per-side fee hurdle, is the
right failure mode.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = 1_000_000_000
FEE_BPS = 125  # 95 protocol + 30 creator, per side

# --- main-book parameters -------------------------------------------------
MIN_REAL_SOL = 40 * SOL          # proven-demand / liquidity floor
DD_MIN, DD_MAX = 0.50, 0.62      # dip depth below trailing high
HIGH_WINDOW = 2500               # slots for the trailing high
INITIAL_LAMPORTS = 300_000_000   # 0.30 SOL first tranche
ADD_LAMPORTS = 200_000_000       # 0.20 SOL confirmation add
MAX_POSITION_LAMPORTS = 600_000_000
MAX_EXPOSURE_LAMPORTS = 2_000_000_000
MIN_BUY_LAMPORTS = 10_000_000    # guardrail round-trip floor (0.01 SOL)
BUY_SLIPPAGE_BPS = 600
SELL_SLIPPAGE_BPS = 10_000       # exits must fill; latency moves price
TAKE_PROFIT = 0.10
STOP_LOSS = 0.05
TRAIL_ARM, TRAIL = 0.06, 0.06
FADE_NET_LAMPORTS = -2 * SOL     # 15-slot net flow exit
MAX_HOLD_SLOTS = 240
MAX_HOLD_EXTENDED = 480
STALE_SLOTS = 400
COOLDOWN_SLOTS = 400
MAX_ENTRIES_PER_MINT = 2
ADD_DELAY_SLOTS = 20

# --- guardrail probe parameters -------------------------------------------
PROBE_LAMPORTS = 11_000_000      # just above the 0.01 SOL round-trip floor
PROBE_TARGET_COINS = 24          # bar is 20; keep a margin for rejects
PROBE_PACE_SECONDS = 18_000      # reach the target by hour 5 of 6
PROBE_MIN_REAL_SOL = 15 * SOL
PROBE_DD_MIN = 0.25
PROBE_TAKE_PROFIT = 0.06
PROBE_STOP_LOSS = 0.06
PROBE_MAX_HOLD_SLOTS = 240
WINDOW_SECONDS = 21_600          # 6h final window
NO_NEW_MAIN_AFTER = 20_400       # seconds elapsed; let exits finish


class Book:
    """Per-coin tape and position metadata the strategy keeps itself."""

    __slots__ = ("created_slot", "creator", "creator_sold", "last_slot",
                 "tape", "highs", "entries", "cool_until", "mode",
                 "entry_slot", "entry_price", "peak_value", "last_add_slot",
                 "committed", "instant_probe")

    def __init__(self):
        self.created_slot = None
        self.creator = None
        self.creator_sold = False
        self.last_slot = -1
        self.tape = deque(maxlen=64)       # (slot, net_lamports, is_buy)
        self.highs = deque()               # (slot, price) inside HIGH_WINDOW
        self.entries = 0
        self.cool_until = -1
        self.mode = None                   # None | "main" | "probe"
        self.entry_slot = -1
        self.entry_price = 0.0
        self.peak_value = 0
        self.last_add_slot = -10 ** 9
        self.committed = 0                 # lamports sent to buys, this position
        self.instant_probe = False


books = {}
traded_mints = set()      # mints with a filled buy >= MIN_BUY_LAMPORTS
first_block_time = None
last_block_time = None
first_slot = None


def book_for(mint):
    b = books.get(mint)
    if b is None:
        b = books[mint] = Book()
    return b


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def liquidation_value(curve, tokens):
    """What selling `tokens` would pay now, curve fees deducted."""
    if curve is None or tokens <= 0:
        return 0
    vt = curve.virtual_token_reserves
    if vt + tokens <= 0:
        return 0
    gross = tokens * curve.virtual_quote_reserves // (vt + tokens)
    if gross > curve.real_quote_reserves:
        gross = curve.real_quote_reserves
    return gross - gross * FEE_BPS // 10_000


def trailing_high(book, slot):
    highs = book.highs
    while highs and slot - highs[0][0] > HIGH_WINDOW:
        highs.popleft()
    best = 0.0
    for _, p in highs:
        if p > best:
            best = p
    return best


def net_flow(book, slot, window):
    return sum(net for s, net, _ in book.tape if slot - s <= window)


def dip_is_being_bought(book):
    """Last trade a buy, >=4 buys in the last 6, net flow over them >= 0."""
    tape = list(book.tape)
    if len(tape) < 4 or not tape[-1][2]:
        return False
    last6 = tape[-6:]
    if sum(1 for _, _, is_buy in last6 if is_buy) < 4:
        return False
    return sum(net for _, net, _ in last6) >= 0


def observe(state, batch):
    """Fold fills and events into the strategy's own books."""
    global first_block_time, last_block_time, first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    for f in batch["fills"]:
        if f.get("side") != "buy" or f.get("status") == "rejected":
            continue
        try:
            quote = int(f.get("quote_lamports") or 0)
        except (TypeError, ValueError):
            quote = 0
        if quote >= MIN_BUY_LAMPORTS:
            traded_mints.add(f["mint"])
        b = books.get(f["mint"])
        if b is not None and b.mode is not None and b.entry_slot < 0:
            b.entry_slot = slot
    for e in batch["events"]:
        bt = e.get("block_time")
        if bt is None:
            try:
                bt = int(e.get("timestamp"))
            except (TypeError, ValueError):
                bt = None
        if bt is not None:
            if first_block_time is None:
                first_block_time = bt
            if last_block_time is None or bt > last_block_time:
                last_block_time = bt
        mint = e["mint"]
        b = book_for(mint)
        kind = e["event"]
        if kind == "CreateEvent":
            b.created_slot = e["slot"]
            b.creator = e.get("creator")
            b.last_slot = e["slot"]
        elif kind == "TradeEvent":
            try:
                sol = int(e.get("quote_amount") or e.get("sol_amount") or 0)
            except (TypeError, ValueError):
                sol = 0
            is_buy = bool(e.get("is_buy"))
            b.tape.append((e["slot"], sol if is_buy else -sol, is_buy))
            b.last_slot = e["slot"]
            if b.creator is not None and e.get("user") == b.creator and not is_buy:
                b.creator_sold = True
            p = price_of(state.curves.get(mint))
            if p > 0:
                b.highs.append((e["slot"], p))
                while b.highs and e["slot"] - b.highs[0][0] > HIGH_WINDOW:
                    b.highs.popleft()


def elapsed_seconds(slot):
    if first_block_time is not None and last_block_time is not None:
        return max(0, last_block_time - first_block_time)
    if first_slot is not None:  # ~0.4s per slot fallback
        return max(0, int((slot - first_slot) * 0.4))
    return 0


def exit_reason(book, curve, value, cost, slot):
    if cost <= 0:
        return None
    age = slot - book.entry_slot if book.entry_slot >= 0 else 0
    if book.mode == "probe":
        if book.instant_probe:
            return "probe-instant"
        if value >= cost * (1 + PROBE_TAKE_PROFIT):
            return "probe-tp"
        if value <= cost * (1 - PROBE_STOP_LOSS):
            return "probe-sl"
        if age >= PROBE_MAX_HOLD_SLOTS:
            return "probe-time"
        return None
    if value <= cost * (1 - STOP_LOSS):
        return "stop-loss"
    if value >= cost * (1 + TAKE_PROFIT):
        return "take-profit"
    if book.peak_value >= cost * (1 + TRAIL_ARM) and value <= book.peak_value * (1 - TRAIL):
        return "trailing-stop"
    if age > 20 and net_flow(book, slot, 15) < FADE_NET_LAMPORTS:
        return "flow-fade"
    if book.creator_sold and value < cost * 1.02:
        return "creator-sold"
    if slot - book.last_slot > STALE_SLOTS:
        return "stale-tape"
    hold_limit = MAX_HOLD_EXTENDED if value > cost * 1.05 else MAX_HOLD_SLOTS
    if age >= hold_limit:
        return "time-stop"
    return None


def on_batch(state, batch):
    slot = batch["slot"]
    observe(state, batch)
    caps = state.hello["caps"]
    max_orders = caps["max_orders_per_batch"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    pending_mints = {p.order["mint"] for p in state.pending.values()}
    orders = []

    # --- exits first: freeing a slot matters more than any new entry ---
    for mint in list(state.positions):
        if mint in pending_mints or len(orders) >= max_orders:
            continue
        book = books.get(mint)
        if book is None or book.mode is None:
            continue
        holding = state.positions[mint]
        curve = state.curves.get(mint)
        value = liquidation_value(curve, holding.token_amount)
        if value > book.peak_value:
            book.peak_value = value
        if exit_reason(book, curve, value, holding.cost_lamports, slot):
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            pending_mints.add(mint)
            book.mode = None
            book.committed = 0
            book.peak_value = 0
            book.entry_slot = -1
            book.cool_until = slot + COOLDOWN_SLOTS
            free -= tx

    committed_count = state.committed_position_count()
    exposure = sum(b.committed for b in books.values() if b.mode == "main")
    elapsed = elapsed_seconds(slot)

    # --- confirmation adds: only into a bounce that is already working ---
    for mint in list(state.positions):
        if mint in pending_mints or len(orders) >= max_orders:
            continue
        book = books.get(mint)
        if book is None or book.mode != "main":
            continue
        if slot - book.last_add_slot < ADD_DELAY_SLOTS:
            continue
        if book.committed >= MAX_POSITION_LAMPORTS or exposure >= MAX_EXPOSURE_LAMPORTS:
            continue
        holding = state.positions[mint]
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        value = liquidation_value(curve, holding.token_amount)
        if value < holding.cost_lamports * 1.06:
            continue
        if price_of(curve) < book.entry_price * 1.04:
            continue
        if net_flow(book, slot, 30) < 0:
            continue
        cap = state.max_buy_lamports(mint) * 97 // 100
        amount = min(cap, ADD_LAMPORTS, MAX_POSITION_LAMPORTS - book.committed)
        if amount < MIN_BUY_LAMPORTS or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        pending_mints.add(mint)
        book.committed += amount
        book.last_add_slot = slot
        exposure += amount
        free -= amount + tx

    # --- main entries: deep dip, proven reserve, dip being bought ---
    if elapsed < NO_NEW_MAIN_AFTER and committed_count < caps["max_open_positions"]:
        candidates = []
        for mint, book in books.items():
            if book.mode is not None or mint in pending_mints or mint in state.positions:
                continue
            if book.entries >= MAX_ENTRIES_PER_MINT or slot < book.cool_until:
                continue
            if slot - book.last_slot > 40 or book.creator_sold:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if curve.real_quote_reserves < MIN_REAL_SOL:
                continue
            price = price_of(curve)
            high = trailing_high(book, slot)
            if price <= 0 or high <= 0:
                continue
            drawdown = 1.0 - price / high
            if not DD_MIN <= drawdown <= DD_MAX:
                continue
            if not dip_is_being_bought(book):
                continue
            if net_flow(book, slot, 30) < 0:
                continue
            score = drawdown + curve.real_quote_reserves / (100 * SOL)
            candidates.append((-score, mint))
        candidates.sort()
        for _, mint in candidates:
            if committed_count >= caps["max_open_positions"] or len(orders) >= max_orders:
                break
            if exposure >= MAX_EXPOSURE_LAMPORTS:
                break
            cap = state.max_buy_lamports(mint) * 97 // 100
            amount = min(cap, INITIAL_LAMPORTS)
            if amount < MIN_BUY_LAMPORTS or free < amount + tx:
                continue
            book = books[mint]
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            pending_mints.add(mint)
            book.mode = "main"
            book.entries += 1
            book.committed = amount
            book.entry_slot = -1
            book.entry_price = price_of(state.curves.get(mint))
            book.peak_value = 0
            book.last_add_slot = slot
            book.instant_probe = False
            committed_count += 1
            exposure += amount
            free -= amount + tx

    # --- guardrail probes, paced so the main book never churns for the bar ---
    pending_new = {p.order["mint"] for p in state.pending.values()
                   if p.order["side"] == "buy"} - traded_mints
    distinct = len(traded_mints) + len(pending_new)
    if elapsed >= PROBE_PACE_SECONDS:
        want = PROBE_TARGET_COINS
    else:
        want = 1 + PROBE_TARGET_COINS * elapsed // PROBE_PACE_SECONDS
    urgent = elapsed > 15_000
    room = committed_count < caps["max_open_positions"] - (0 if urgent else 1)
    if distinct < want and room and len(orders) < max_orders and free >= PROBE_LAMPORTS + tx:
        best = None       # (score, mint, instant)
        for mint, book in books.items():
            if mint in traded_mints or mint in pending_mints or mint in state.positions:
                continue
            if book.mode is not None or slot - book.last_slot > 30:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if curve.real_quote_reserves < PROBE_MIN_REAL_SOL:
                continue
            price = price_of(curve)
            high = trailing_high(book, slot)
            drawdown = 1.0 - price / high if price > 0 and high > 0 else 0.0
            # probes keep the looser Dec 14 confirmation (last trade a buy):
            # they exist to clear the 20-coin bar cheaply, not to express
            # the main book's tightened selectivity. But a probe must never
            # grab a main-quality mint first and block the real entry while
            # its stricter confirmation is still forming.
            main_quality = (curve.real_quote_reserves >= MIN_REAL_SOL
                            and DD_MIN <= drawdown <= DD_MAX)
            if (drawdown >= PROBE_DD_MIN and not main_quality
                    and book.tape and book.tape[-1][2]):
                cand = (2.0 + drawdown, mint, False)
            elif urgent and curve.real_quote_reserves >= 10 * SOL:
                cand = (curve.real_quote_reserves / (100 * SOL), mint, True)
            else:
                continue
            if best is None or cand[0] > best[0]:
                best = cand
        if best is not None:
            _, mint, instant = best
            cap = state.max_buy_lamports(mint) * 97 // 100
            if cap >= PROBE_LAMPORTS:
                book = books[mint]
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": PROBE_LAMPORTS,
                               "max_slippage_bps": 3000})
                book.mode = "probe"
                book.committed = PROBE_LAMPORTS
                book.entry_slot = -1
                book.entry_price = price_of(state.curves.get(mint))
                book.peak_value = 0
                book.instant_probe = instant

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)

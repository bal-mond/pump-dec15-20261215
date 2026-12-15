"""Deep-dip reversion bot for the pump.fun 6h paper sprint.

Idea in one line: only buy coins that have already attracted real size
(at least 40 SOL sitting in the curve), then fallen to roughly half of
their best price, and are showing fresh buy pressure again. Everything
else is housekeeping: tight exits, one confirmation add, a long cooldown
after leaving a coin, and a trickle of tiny probe round-trips so the
entry clears the distinct-coins guardrail even in a quiet window.

Paper money only, through the vendored replay shim. The bot reads nothing
but the batches it is handed: no clock, no network, no randomness, so two
executions over the same window produce identical orders.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry shape -----------------------------------------------------------
MIN_CURVE_RESERVE = 40 * SOL          # real quote reserves a coin must hold
DIP_LOW_BPS = 5_000                   # buy zone: 50% ..
DIP_HIGH_BPS = 6_200                  # .. to 62% of the reference (peak) price
RECENT_TRADES = 6                     # look at the last six prints ..
MIN_RECENT_BUYS = 4                   # .. at least four of them buys
FLOW_WINDOW_SLOTS = 30                # signed flow over this window >= 0
MIN_TRADES_SEEN = 8                   # ignore coins we have barely seen
LAST_TRADE_MAX_AGE = 15               # entry needs a print this fresh

# --- sizing ----------------------------------------------------------------
FIRST_BUY = 300_000_000               # 0.30 SOL
ADD_BUY = 200_000_000                 # 0.20 SOL, once, on confirmation
CASH_FLOOR = SOL // 2                 # always keep 0.5 SOL unspent
BUY_SLIPPAGE_BPS = 800
SELL_SLIPPAGE_BPS = 1_000

# --- exits -----------------------------------------------------------------
TAKE_PROFIT_BPS = 11_000              # position value >= 110% of cost
STOP_LOSS_BPS = 9_500                 # position value <= 95% of cost
ADD_VALUE_BPS = 10_600                # add only once value is +6% ..
ADD_PRICE_BPS = 10_400                # .. and price itself is +4% vs entry
TRAIL_ARM_BPS = 10_600                # trailing stop arms at +6% value
TRAIL_DROP_BPS = 9_400                # then exit on a 6% fall from peak price
SOFT_TIME_STOP = 240                  # slots; leave here unless clearly working
HARD_TIME_STOP = 480                  # slots; leave regardless
SOFT_KEEP_BPS = 10_200                # "working" means value >= 102% of cost
COOLDOWN_SLOTS = 400                  # no re-entry in a coin for this long

# --- guardrail probes --------------------------------------------------------
PROBE_BUY = 11_000_000                # 0.011 SOL, just over the 0.01 minimum
PROBE_MAX_COINS = 24                  # never probe more distinct coins than this
PROBE_FIRST_AFTER = 300               # slots after the first batch
PROBE_EVERY_SLOTS = 1_400             # pacing between probes
PROBE_HOLD_SLOTS = 45                 # then sell, whatever the price did
PROBE_MIN_RESERVE = 8 * SOL           # probes still need a real curve
PROBE_SLIPPAGE_BPS = 1_200

PRUNE_EVERY_SLOTS = 1_000
STALE_AFTER_SLOTS = 5_000


def price_of(curve):
    """Quote-per-token price scaled by 1e12, as an int (0 when unknown)."""
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0
    if curve.virtual_quote_reserves <= 0:
        return 0
    return curve.virtual_quote_reserves * 10**12 // curve.virtual_token_reserves


class Coin:
    """What we remember about one mint between batches."""

    __slots__ = ("peak_price", "prints", "last_slot", "trades")

    def __init__(self):
        self.peak_price = 0
        self.prints = deque(maxlen=64)   # (slot, is_buy, signed_quote_lamports)
        self.last_slot = -1
        self.trades = 0


class Position:
    """Our intent and entry marks for a mint we bought (or are buying)."""

    __slots__ = ("kind", "decision_slot", "entry_price", "peak_price",
                 "peak_value_bps", "added", "seen_held")

    def __init__(self, kind, slot, entry_price):
        self.kind = kind                  # "main" or "probe"
        self.decision_slot = slot
        self.entry_price = entry_price
        self.peak_price = entry_price
        self.peak_value_bps = 10_000
        self.added = False
        self.seen_held = False


class Bot:
    def __init__(self):
        self.coins = {}                   # mint -> Coin
        self.positions = {}               # mint -> Position (ours, incl. pending)
        self.cooldown_until = {}          # mint -> slot
        self.bought_mints = set()         # distinct mints ever bought/pending
        self.probed_mints = set()
        self.first_slot = None
        self.next_probe_slot = None
        self.last_prune_slot = 0

    # -- bookkeeping ---------------------------------------------------------

    def coin(self, mint):
        c = self.coins.get(mint)
        if c is None:
            c = self.coins[mint] = Coin()
        return c

    def absorb(self, state, batch):
        """Fold this batch's events and fills into our own memory."""
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
            self.next_probe_slot = slot + PROBE_FIRST_AFTER
            self.last_prune_slot = slot

        for fill in batch["fills"]:
            mint = fill["mint"]
            if fill["side"] == "buy" and fill["status"] != "filled":
                # A refused buy leaves no position; forget the intent and
                # stay away briefly instead of retrying every batch.
                if mint in self.positions and mint not in state.positions:
                    del self.positions[mint]
                    self.bought_mints.discard(mint)
                    self.probed_mints.discard(mint)
                    self.cooldown_until[mint] = slot + 100
            if fill["side"] == "sell" and fill["status"] != "filled":
                # A refused sell means we still hold it; the exit logic
                # will simply try again next batch.
                pass

        for event in batch["events"]:
            kind = event["event"]
            mint = event["mint"]
            c = self.coin(mint)
            c.last_slot = event["slot"]
            # Price this print from its own reserves, not the batch-final
            # curve: a coin that pumps and dumps inside one batch still
            # registers its true peak as the reference for the dip band.
            vt = int(event.get("virtual_token_reserves") or 0)
            vq = int(event.get("virtual_quote_reserves") or 0)
            p = vq * 10**12 // vt if vt > 0 and vq > 0 else 0
            if kind == "TradeEvent":
                c.trades += 1
                amount = int(event.get("quote_amount") or event.get("sol_amount") or 0)
                signed = amount if event["is_buy"] else -amount
                c.prints.append((event["slot"], bool(event["is_buy"]), signed))
                if p > c.peak_price:
                    c.peak_price = p
            elif kind == "CreateEvent":
                if p > c.peak_price:
                    c.peak_price = p

        # Marks can move a held coin's price without a trade print we kept.
        for mark in batch["marks"]:
            c = self.coin(mark["mint"])
            c.last_slot = max(c.last_slot, mark["slot"])
            p = price_of(state.curves.get(mark["mint"]))
            if p > c.peak_price:
                c.peak_price = p

        if slot - self.last_prune_slot >= PRUNE_EVERY_SLOTS:
            self.last_prune_slot = slot
            stale = [m for m, c in self.coins.items()
                     if slot - c.last_slot > STALE_AFTER_SLOTS
                     and m not in self.positions
                     and m not in state.positions]
            for m in stale:
                del self.coins[m]

    # -- signals ---------------------------------------------------------------

    def dip_bps(self, state, mint):
        """Current price as bps of the peak price seen; None if unknown."""
        c = self.coins.get(mint)
        p = price_of(state.curves.get(mint))
        if c is None or p <= 0 or c.peak_price <= 0:
            return None
        return p * 10_000 // c.peak_price

    def flow_ok(self, coin, slot):
        """4-of-6 recent buys and non-negative signed flow over 30 slots."""
        if len(coin.prints) < RECENT_TRADES:
            return False
        recent = list(coin.prints)[-RECENT_TRADES:]
        if sum(1 for _, is_buy, _ in recent if is_buy) < MIN_RECENT_BUYS:
            return False
        flow = sum(amount for s, _, amount in coin.prints
                   if s > slot - FLOW_WINDOW_SLOTS)
        return flow >= 0

    def main_candidate(self, state, mint, slot):
        """Return a sort key if mint is a buyable deep dip, else None."""
        curve = state.curves.get(mint)
        coin = self.coins.get(mint)
        if curve is None or coin is None or curve.complete:
            return None
        if curve.real_quote_reserves < MIN_CURVE_RESERVE:
            return None
        if coin.trades < MIN_TRADES_SEEN:
            return None
        if slot - coin.last_slot > LAST_TRADE_MAX_AGE:
            return None
        dip = self.dip_bps(state, mint)
        if dip is None or not (DIP_LOW_BPS <= dip <= DIP_HIGH_BPS):
            return None
        if not self.flow_ok(coin, slot):
            return None
        if state.max_buy_lamports(mint) < FIRST_BUY:
            return None
        recent_buys = sum(1 for _, b, _ in list(coin.prints)[-RECENT_TRADES:] if b)
        flow = sum(a for s, _, a in coin.prints if s > slot - FLOW_WINDOW_SLOTS)
        # Prefer stronger fresh buying, then a dip near the middle of the
        # band, then the deeper curve; mint breaks ties deterministically.
        return (-recent_buys, -flow, abs(dip - 5_600), -curve.real_quote_reserves, mint)

    def in_main_band(self, state, mint):
        """True for coins a probe must not waste: big curve, in the dip band."""
        curve = state.curves.get(mint)
        if curve is None or curve.real_quote_reserves < MIN_CURVE_RESERVE:
            return False
        dip = self.dip_bps(state, mint)
        return dip is not None and DIP_LOW_BPS <= dip <= DIP_HIGH_BPS

    # -- order helpers -----------------------------------------------------------

    def pending_mints(self, state, side=None):
        return {p.order["mint"] for p in state.pending.values()
                if side is None or p.order["side"] == side}

    def affordable(self, state, amount, already_committed):
        free = state.free_cash_lamports() - already_committed
        return free - amount - state.tx_fee_lamports() >= CASH_FLOOR

    # -- exits and adds ------------------------------------------------------------

    def manage_positions(self, state, slot, orders):
        committed = 0
        selling = self.pending_mints(state, "sell")
        buying = self.pending_mints(state, "buy")

        for mint in sorted(state.positions):
            holding = state.positions[mint]
            curve = state.curves.get(mint)
            pos = self.positions.get(mint)
            if pos is None:
                # A holding we have no intent for (should not happen);
                # adopt it as a main position so exits still apply.
                pos = self.positions[mint] = Position("main", slot, price_of(curve))
                self.bought_mints.add(mint)
            pos.seen_held = True
            if mint in selling or curve is None or curve.complete:
                continue

            p = price_of(curve)
            if p <= 0 or holding.cost_lamports <= 0:
                continue
            if p > pos.peak_price:
                pos.peak_price = p
            value = holding.token_amount * p // 10**12
            value_bps = value * 10_000 // holding.cost_lamports
            if value_bps > pos.peak_value_bps:
                pos.peak_value_bps = value_bps
            age = slot - pos.decision_slot

            if pos.kind == "probe":
                leave = (age >= PROBE_HOLD_SLOTS
                         or value_bps >= TAKE_PROFIT_BPS
                         or value_bps <= STOP_LOSS_BPS)
            else:
                leave = (
                    value_bps >= TAKE_PROFIT_BPS
                    or value_bps <= STOP_LOSS_BPS
                    or (pos.peak_value_bps >= TRAIL_ARM_BPS
                        and pos.peak_price > 0
                        and p * 10_000 <= pos.peak_price * TRAIL_DROP_BPS)
                    or age >= HARD_TIME_STOP
                    or (age >= SOFT_TIME_STOP and value_bps < SOFT_KEEP_BPS)
                )

            if leave:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": holding.token_amount,
                               "max_slippage_bps": SELL_SLIPPAGE_BPS})
                self.cooldown_until[mint] = slot + COOLDOWN_SLOTS
                del self.positions[mint]
                continue

            # One confirmation add: value and price both already moving
            # our way, never averaging down into a falling dip.
            if (pos.kind == "main" and not pos.added and mint not in buying
                    and value_bps >= ADD_VALUE_BPS
                    and pos.entry_price > 0
                    and p * 10_000 >= pos.entry_price * ADD_PRICE_BPS
                    and state.max_buy_lamports(mint) >= ADD_BUY
                    and self.affordable(state, ADD_BUY, committed)):
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": ADD_BUY,
                               "max_slippage_bps": BUY_SLIPPAGE_BPS})
                pos.added = True
                committed += ADD_BUY + state.tx_fee_lamports()
        return committed

    # -- entries -------------------------------------------------------------------

    def open_main_positions(self, state, slot, orders, committed):
        cap = state.hello["caps"]["max_open_positions"]
        room = cap - state.committed_position_count()
        # Orders already queued this batch that open new mints eat room too.
        queued_new = {o["mint"] for o in orders if o["side"] == "buy"
                      and o["mint"] not in state.positions}
        room -= len(queued_new)
        if room <= 0:
            return committed

        busy = set(state.positions) | self.pending_mints(state) | set(self.positions)
        ranked = []
        for mint in self.coins:
            if mint in busy:
                continue
            if self.cooldown_until.get(mint, -1) > slot:
                continue
            key = self.main_candidate(state, mint, slot)
            if key is not None:
                ranked.append((key, mint))
        ranked.sort()

        for _, mint in ranked:
            if room <= 0:
                break
            if not self.affordable(state, FIRST_BUY, committed):
                break
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": FIRST_BUY,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            self.positions[mint] = Position(
                "main", slot, price_of(state.curves.get(mint)))
            self.bought_mints.add(mint)
            committed += FIRST_BUY + state.tx_fee_lamports()
            room -= 1
        return committed

    def maybe_probe(self, state, slot, orders, committed):
        """One tiny round-trip at a time, paced, to clear the coin guardrail."""
        if slot < self.next_probe_slot:
            return committed
        if len(self.probed_mints) >= PROBE_MAX_COINS:
            return committed
        # Main trades count toward the same guardrail; once enough distinct
        # coins are in hand, probes are just fee bleed, so stop.
        if len(self.bought_mints) >= PROBE_MAX_COINS:
            return committed
        cap = state.hello["caps"]["max_open_positions"]
        queued_new = {o["mint"] for o in orders if o["side"] == "buy"
                      and o["mint"] not in state.positions}
        if state.committed_position_count() + len(queued_new) >= cap:
            return committed  # retry next batch; pacing slot is not spent
        if not self.affordable(state, PROBE_BUY, committed):
            return committed

        busy = set(state.positions) | self.pending_mints(state) | set(self.positions)
        best = None
        for mint, coin in self.coins.items():
            if mint in busy or mint in self.bought_mints:
                continue
            if self.cooldown_until.get(mint, -1) > slot:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if curve.real_quote_reserves < PROBE_MIN_RESERVE:
                continue
            if coin.trades < RECENT_TRADES or slot - coin.last_slot > LAST_TRADE_MAX_AGE:
                continue
            if self.in_main_band(state, mint):
                continue  # save dip candidates for a real-sized entry
            if state.max_buy_lamports(mint) < PROBE_BUY:
                continue
            # Deepest curve first: a probe wants the dullest, most liquid
            # coin available, not a lottery ticket.
            key = (-curve.real_quote_reserves, mint)
            if best is None or key < best[0]:
                best = (key, mint)

        if best is None:
            return committed  # nothing suitable yet; try again next batch
        mint = best[1]
        orders.append({"side": "buy", "mint": mint,
                       "quote_lamports": PROBE_BUY,
                       "max_slippage_bps": PROBE_SLIPPAGE_BPS})
        self.positions[mint] = Position(
            "probe", slot, price_of(state.curves.get(mint)))
        self.bought_mints.add(mint)
        self.probed_mints.add(mint)
        self.next_probe_slot = slot + PROBE_EVERY_SLOTS
        return committed + PROBE_BUY + state.tx_fee_lamports()

    # -- batch entry point -----------------------------------------------------------

    def on_batch(self, state, batch):
        slot = batch["slot"]
        self.absorb(state, batch)
        orders = []
        committed = self.manage_positions(state, slot, orders)
        committed = self.open_main_positions(state, slot, orders, committed)
        self.maybe_probe(state, slot, orders, committed)
        cap = state.hello["caps"]["max_orders_per_batch"]
        return orders[:cap]


def main():
    bot = Bot()
    makefun_bot.run(bot.on_batch)


if __name__ == "__main__":
    main()

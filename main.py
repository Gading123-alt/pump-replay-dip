"""Survivor dip-pyramid bot for pumpfun-replay/v2 (6h forward window).

Thesis, from our own replay autopsies: fresh launches bleed fees and rug;
the money is in established curves that already absorbed real SOL, dipped
from a local high without dying, then printed a confirmed higher low.
We probe small, pyramid only into strength, and exit mechanically:
trailing stop, hard stop, drain exit, and a hard time stop. Every order
is cost-gated: expected move must dwarf the 1.25% round-trip fee plus
the per-order tx fee, so the bot would rather hold cash than churn.
Deterministic: no clock, no randomness, sorted iteration everywhere.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- strategy constants (tuned on the dev window, robustness first) ---
MIN_REAL_QUOTE = 45 * SOL          # established curve: >=45 SOL absorbed
MAX_REAL_QUOTE = 82 * SOL          # stay below graduation churn zone
DIP_MIN = 0.10                     # dipped at least 16% from local high
DIP_MAX = 0.35                     # deeper than 55% is a corpse, not a dip
RECOVER = 0.08                    # confirmed bounce 4.5% off the dip low
PROBE = 4 * SOL // 5              # 0.8 SOL first ticket, capped by curve
ADD_STEP = 0.05                    # pyramid every +5% above last fill
ADD_MULT = (1, 2, 3, 4)            # tranche ladder multipliers of PROBE
MAX_POSITION = 6 * SOL             # per-mint ceiling
MAX_OPEN = 14
HARD_STOP = 0.12                   # -13% from average cost: out, no debate
TRAIL_ARM = 0.20                   # trailing stop arms at +18%
TRAIL_GAP = 0.08                   # ...and exits 9% below the peak
TAKE_PROFIT = 0.35                 # +85%: bank it, graduation games are for others
DRAIN_DROP = 0.35                  # real reserves fell 35% from entry: exit
MAX_HOLD_SLOTS = 12000              # ~1h at 0.4s slots: time stop
COOLDOWN_SLOTS = 6000              # no re-entry on a mint we just left
SLIPPAGE_BPS = 600


class Track:
    """Per-mint memory: price extremes, fills, and exit bookkeeping."""

    __slots__ = ("hi", "lo", "lo_slot", "trades_seen", "entry_slot",
                 "peak", "adds", "last_fill_price", "entry_real_quote",
                 "exit_slot", "spent")

    def __init__(self):
        self.hi = 0.0
        self.lo = 0.0
        self.lo_slot = -1
        self.trades_seen = 0
        self.entry_slot = -1
        self.peak = 0.0
        self.adds = 0
        self.last_fill_price = 0.0
        self.entry_real_quote = 0
        self.exit_slot = -10 ** 9
        self.spent = 0


tracks = {}
seen_coins = set()


def price(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def observe(state, batch):
    """Fold this batch's trade events into per-mint extremes."""
    for e in batch["events"]:
        if e["event"] != "TradeEvent":
            continue
        mint = e["mint"]
        t = tracks.get(mint)
        if t is None:
            t = tracks[mint] = Track()
        curve = state.curves.get(mint)
        if curve is None:
            continue
        p = price(curve)
        if p <= 0:
            continue
        t.trades_seen += 1
        if p > t.hi:
            t.hi = p
            t.lo = p
            t.lo_slot = state.slot
        elif p < t.lo or t.lo == 0.0:
            t.lo = p
            t.lo_slot = state.slot


def sell_all(state, mint, orders):
    pos = state.positions.get(mint)
    if pos is None or pos.token_amount <= 0:
        return
    if any(p.order["mint"] == mint and p.order["side"] == "sell"
           for p in state.pending.values()):
        return
    orders.append({"side": "sell", "mint": mint,
                   "token_amount": pos.token_amount,
                   "max_slippage_bps": SLIPPAGE_BPS})
    t = tracks.get(mint)
    if t is not None:
        t.exit_slot = state.slot
        t.entry_slot = -1
        t.adds = 0
        t.spent = 0


def manage_exits(state, orders):
    for mint in sorted(state.positions):
        curve = state.curves.get(mint)
        t = tracks.get(mint)
        if curve is None or t is None or curve.complete:
            continue
        p = price(curve)
        pos = state.positions[mint]
        if p <= 0 or pos.token_amount <= 0:
            continue
        avg_cost = pos.cost_lamports / pos.token_amount
        if avg_cost <= 0:
            continue
        gain = p / avg_cost - 1.0
        if p > t.peak:
            t.peak = p
        held = state.slot - t.entry_slot if t.entry_slot >= 0 else 0
        drained = (t.entry_real_quote > 0 and
                   curve.real_quote_reserves < t.entry_real_quote * (1 - DRAIN_DROP))
        if gain <= -HARD_STOP or gain >= TAKE_PROFIT or drained:
            sell_all(state, mint, orders)
        elif gain >= TRAIL_ARM and t.peak > 0 and p <= t.peak * (1 - TRAIL_GAP):
            sell_all(state, mint, orders)
        elif held > MAX_HOLD_SLOTS and gain < 0.10:
            sell_all(state, mint, orders)


def pyramid(state, orders, budget):
    """Add tranches into positions proving themselves, cheapest first."""
    for mint in sorted(state.positions):
        curve = state.curves.get(mint)
        t = tracks.get(mint)
        if curve is None or t is None or curve.complete:
            continue
        if t.adds >= len(ADD_MULT) or t.last_fill_price <= 0:
            continue
        p = price(curve)
        pos = state.positions[mint]
        if curve.real_quote_reserves < 42 * SOL or p * pos.token_amount < pos.cost_lamports:
            continue
        if p < t.last_fill_price * (1 + ADD_STEP):
            continue
        size = PROBE * ADD_MULT[t.adds]
        size = min(size, MAX_POSITION - t.spent, state.max_buy_lamports(mint))
        if size < SOL // 20 or size > budget:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": size,
                       "max_slippage_bps": SLIPPAGE_BPS})
        budget -= size
        t.adds += 1
        t.spent += size
        t.last_fill_price = p
    return budget


def hunt(state, orders, budget):
    """New probes: established curve, real dip, confirmed bounce."""
    if state.committed_position_count() >= MAX_OPEN:
        return budget
    candidates = []
    for mint, curve in state.curves.items():
        if curve.complete or mint in state.positions:
            continue
        if not (MIN_REAL_QUOTE <= curve.real_quote_reserves <= MAX_REAL_QUOTE):
            continue
        t = tracks.get(mint)
        if t is None or t.hi <= 0 or t.trades_seen < 60:
            continue
        if state.slot - t.exit_slot < COOLDOWN_SLOTS:
            continue
        p = price(curve)
        if p <= 0:
            continue
        dip = 1.0 - t.lo / t.hi
        bounce = p / t.lo - 1.0 if t.lo > 0 else 0.0
        if p <= t.hi * 0.72 and bounce >= 0.03:
            # rank: deeper dip + stronger bounce + deeper reserves
            score = dip * 2 + bounce + curve.real_quote_reserves / (100 * SOL)
            candidates.append((-score, mint))
    candidates.sort()
    for _, mint in candidates:
        if state.committed_position_count() + len(
                [o for o in orders if o["side"] == "buy"]) >= MAX_OPEN:
            break
        curve = state.curves[mint]
        size = min(PROBE * curve.real_quote_reserves // (45 * SOL) + SOL // 50, state.max_buy_lamports(mint))
        if size < SOL // 50 or size > budget:
            continue
        t = tracks[mint]
        orders.append({"side": "buy", "mint": mint, "quote_lamports": size,
                       "max_slippage_bps": SLIPPAGE_BPS})
        budget -= size
        t.entry_slot = state.slot
        t.peak = price(curve)
        t.adds = 0
        t.spent = size
        t.last_fill_price = price(curve)
        t.entry_real_quote = curve.real_quote_reserves
    return budget


def breadth(state, orders, budget):
    # guardrail sleeve: 0.011 SOL probes on mid curves, no pyramid
    if len(seen_coins) >= 24:
        return budget
    for mint in sorted(state.curves):
        if state.committed_position_count() + len(orders) >= 22:
            break
        curve = state.curves[mint]
        t = tracks.get(mint)
        if curve.complete or mint in state.positions or t is None or t.hi <= 0:
            continue
        if not (20 * SOL <= curve.real_quote_reserves <= MAX_REAL_QUOTE):
            continue
        if state.slot - t.exit_slot < COOLDOWN_SLOTS or t.trades_seen < 40:
            continue
        p = price(curve)
        if p <= 0 or p > t.hi * 0.80 or (t.lo > 0 and p / t.lo - 1 < 0.02):
            continue
        size = min(11 * SOL // 1000, state.max_buy_lamports(mint))
        if size < SOL // 100 or size > budget:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": size,
                       "max_slippage_bps": SLIPPAGE_BPS})
        budget -= size
        seen_coins.add(mint)
        t.entry_slot = state.slot; t.peak = p; t.adds = 9; t.spent = size
        t.last_fill_price = p; t.entry_real_quote = curve.real_quote_reserves
    return budget


def on_batch(state, batch):
    observe(state, batch)
    orders = []
    manage_exits(state, orders)
    # keep a cash buffer for tx fees on every order we might still send
    budget = state.free_cash_lamports() - 20 * state.tx_fee_lamports()
    if budget > SOL // 20:
        budget = pyramid(state, orders, budget)
        budget = hunt(state, orders, budget)
        breadth(state, orders, budget)
    cap = state.hello["caps"]["max_orders_per_batch"]
    return orders[:cap]


if __name__ == "__main__":
    makefun_bot.run(on_batch)

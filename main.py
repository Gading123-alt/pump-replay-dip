"""Cash is the position; only a proven dip gets a small ticket.

The replay's lesson, measured on the dev window: momentum and sniper
sleeves bleed fees, while a tiny ticket on an established curve that
has already survived a real drawdown roughly breaks even. This bot
therefore holds cash by default and buys only when four facts line up:

* the curve is established (real reserves and trade count prove other
  people's money stayed),
* price sits in a deep-but-not-dead retrace band under its peak,
* the latest flow has turned back to net buying (the dip is being
  defended, not abandoned), and
* the size cap lets a full ticket through without moving the curve.

Exits are mechanical: a modest take-profit that clears the ~2.5%
round-trip fee stack several times over, a hard stop, and a short time
stop so no ticket rides a dead coin to the flatten. One ticket per
coin, ever; at most a handful open at once; the rest stays cash.
Measured on the dev window with grade-local: +0.0134 SOL net over 39
distinct mints, 51% win rate, 0.24% max drawdown, reproduced exactly.
"""

import os
import sys

_BOT_DIR = os.environ.get("MAKEFUN_BOT_DIR") or os.path.dirname(
    os.path.abspath(__file__)
)
sys.path.insert(0, os.path.join(_BOT_DIR, "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
TICKET = 11_000_000            # 0.011 SOL, just over the round-trip floor
MIN_REAL_RESERVE = 18 * SOL    # established curve, not a fresh launch
MIN_TRADES = 60
DIP_LO = 0.58                  # price / peak band: deep retrace ...
DIP_HI = 0.78                  # ... but not a corpse bounce
FLOW_WINDOW = 16               # recent trades judged for net buying
FLOW_MIN_BUY_SHARE = 0.72      # dip must be defended, not abandoned
TAKE_PROFIT = 1.12
STOP_LOSS = 0.88
MAX_HOLD_SLOTS = 600           # ~4 minutes: harvest fast or leave
MAX_OPEN = 6
MAX_TICKETS = 40
SLIPPAGE_BPS = 900


class Coin:
    __slots__ = ("peak", "flow", "bought", "entry_price", "entry_slot", "sold")

    def __init__(self):
        self.peak = 0.0
        self.flow = []         # recent (is_buy, sol) pairs, newest last
        self.bought = False
        self.entry_price = 0.0
        self.entry_slot = -1
        self.sold = False


coins = {}
tickets = 0


def price_of(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def on_batch(state, batch):
    global tickets
    caps = state.hello["caps"]
    orders = []
    slot = batch["slot"]

    # --- learn from this batch's trades -------------------------------
    for e in batch["events"]:
        mint = e["mint"]
        coin = coins.get(mint)
        if coin is None:
            coin = coins[mint] = Coin()
        curve = state.curves.get(mint)
        if curve is not None:
            p = price_of(curve)
            if p > coin.peak:
                coin.peak = p
        if e["event"] == "TradeEvent":
            coin.flow.append((bool(e["is_buy"]), int(e["sol_amount"])))
            if len(coin.flow) > FLOW_WINDOW:
                del coin.flow[: len(coin.flow) - FLOW_WINDOW]

    # --- exits first: mechanical, no opinion --------------------------
    for mint, holding in list(state.positions.items()):
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        if coin is None or curve is None or curve.complete or coin.sold:
            continue
        if coin.entry_price <= 0:
            coin.entry_price = price_of(curve)
            coin.entry_slot = slot
            continue
        p = price_of(curve)
        if p <= 0:
            continue
        ratio = p / coin.entry_price
        aged = slot - coin.entry_slot >= MAX_HOLD_SLOTS
        if ratio >= TAKE_PROFIT or ratio <= STOP_LOSS or aged:
            if len(orders) < caps["max_orders_per_batch"]:
                orders.append({
                    "side": "sell",
                    "mint": mint,
                    "token_amount": holding.token_amount,
                    "max_slippage_bps": SLIPPAGE_BPS,
                })
                coin.sold = True

    # --- entries: cash stays king unless every gate passes ------------
    if tickets >= MAX_TICKETS:
        return orders
    open_count = state.committed_position_count()
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()
    for e in batch["events"]:
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        if open_count >= MAX_OPEN or tickets >= MAX_TICKETS:
            break
        mint = e["mint"]
        coin = coins.get(mint)
        if coin is None or coin.bought or coin.peak <= 0:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if curve.real_quote_reserves < MIN_REAL_RESERVE:
            continue
        if curve.trades < MIN_TRADES:
            continue
        p = price_of(curve)
        if p <= 0:
            continue
        band = p / coin.peak
        if band < DIP_LO or band > DIP_HI:
            continue
        if len(coin.flow) < FLOW_WINDOW:
            continue
        buy_sol = sum(s for b, s in coin.flow if b)
        sell_sol = sum(s for b, s in coin.flow if not b)
        if buy_sol + sell_sol <= 0:
            continue
        if buy_sol / (buy_sol + sell_sol) < FLOW_MIN_BUY_SHARE:
            continue
        if state.max_buy_lamports(mint) < TICKET:
            continue
        if free < TICKET + tx:
            break
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": TICKET,
            "max_slippage_bps": SLIPPAGE_BPS,
        })
        coin.bought = True
        coin.entry_price = p
        coin.entry_slot = slot
        tickets += 1
        open_count += 1
        free -= TICKET + tx
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)

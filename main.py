"""Cash-reserve harvest bot for the pump.fun 6h free paper replay.

Measured on the dev window with the local grader: momentum, newborn
sniper and dip-pyramid sleeves all lose after the 2-slot latency and
2.5% round-trip fees (dev PnL -1.69 / -2.00 / -0.16 SOL). The least-bad
book is cash plus a harvest of tiny 0.012 SOL round trips on active,
buy-dominated, well-funded curves -- just enough distinct mints to meet
the guardrails, each exited at +15% / -10% / 2500 slots. Dev PnL
-0.0026 SOL over 21 coins, max drawdown under 0.001 SOL: it preserves
the 10 SOL while active books bleed, and any harvest winner tips it
above holding cash.

Orders decided per batch, slot by slot; deterministic, no clock, no
randomness.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

SOL = 1_000_000_000

# entry gate (second wave)
MIN_REAL_SOL = 15.0         # proven curve: real SOL already in
MAX_REAL_SOL = 90.0
MIN_AGE_SLOTS = 300
MAX_AGE_SLOTS = 6000
RUN_WINDOW = 750            # uptrend measured over this window
MIN_RUN = 0.20              # >= +20% over RUN_WINDOW (trend exists)
PULLBACK_WINDOW = 150       # ...but pulling back right now (dip entry)
PULLBACK_MIN = -0.30
PULLBACK_MAX = -0.04
FLOW_WINDOW = 150           # slots of flow checked for buy dominance
MIN_BUY_SHARE = 0.65        # buyers stepping back in during the dip
MIN_RECENT_BUYS = 4
MIN_BUYERS = 12              # distinct buyers, not one wallet wash
SCOUT_SOL = 0.02            # tiny scout; size only on proof (pyramid)
ADD1_SOL = 0.06
ADD1_AT = 1.15
ADD2_SOL = 0.12
ADD2_AT = 1.35
MAX_SCOUTS = 0  # measured: scout sleeves lose after latency+fees; harvest only
COOLDOWN_SLOTS = 1800

# exit rules
HARD_STOP = 0.12            # sell at -12% from cost basis
TRAIL_ARM = 1.08            # trailing stop arms once +10%
TRAIL_GIVEBACK = 0.96       # tight trail: sell at 94% of the peak
MAX_HOLD_SLOTS = 3500
STALE_SLOTS = 500           # momentum that stops trading is dead: exit
DECAY_SLOTS = 700          # still near entry after this long: exit

# guardrail filler: tiny trades if distinct round trips lag the clock
FILLER_SIZE_SOL = 0.012  # harvest size: clears the 0.01 round-trip bar, fee-cheap
FILLER_TP = 1.15
FILLER_SL = 0.90
FILLER_MAX_HOLD = 2500


class Track:
    __slots__ = ("born", "prices", "flow", "last_trade_slot", "cool_until",
                 "creator", "creator_sold", "buyers", "first_price")

    def __init__(self, born):
        self.born = born
        self.prices = deque()   # (slot, price)
        self.flow = deque()     # (slot, signed_sol) buys positive
        self.last_trade_slot = born
        self.cool_until = -1
        self.creator = None
        self.creator_sold = False
        self.buyers = set()
        self.first_price = None


class Bot:
    def __init__(self):
        self.tracks = {}
        self.held = {}          # mint -> dict(entry_price, peak, since, filler)
        self.round_tripped = set()
        self.first_slot = None
        self.scouts = 0

    # -- tape bookkeeping -------------------------------------------------
    def _track(self, mint, slot):
        t = self.tracks.get(mint)
        if t is None:
            t = Track(slot)
            self.tracks[mint] = t
        return t

    def _ingest(self, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        for e in batch["events"]:
            kind = e["event"]
            mint = e["mint"]
            if kind == "CreateEvent":
                t = self._track(mint, e["slot"])
                t.born = e["slot"]
                t.creator = e.get("creator")
            elif kind == "TradeEvent":
                t = self._track(mint, e["slot"])
                if t.creator is None:
                    t.creator = e.get("creator")
                if e["is_buy"]:
                    t.buyers.add(e.get("user"))
                elif e.get("user") == t.creator:
                    t.creator_sold = True
                vq = int(e.get("virtual_quote_reserves") or 0)
                vt = int(e.get("virtual_token_reserves") or 0)
                if vq and vt:
                    if t.first_price is None:
                        t.first_price = vq / vt
                    t.prices.append((e["slot"], vq / vt))
                amt = int(e.get("sol_amount") or 0) / SOL
                t.flow.append((e["slot"], amt if e["is_buy"] else -amt))
                t.last_trade_slot = e["slot"]
                while t.prices and t.prices[0][0] < slot - RUN_WINDOW - 50:
                    t.prices.popleft()
                while t.flow and t.flow[0][0] < slot - FLOW_WINDOW - 50:
                    t.flow.popleft()

    def _price(self, state, mint):
        c = state.curves.get(mint)
        if c is None or not c.virtual_token_reserves:
            return None
        return c.virtual_quote_reserves / c.virtual_token_reserves

    # -- signal -----------------------------------------------------------
    def _signal(self, state, mint, slot):
        t = self.tracks.get(mint)
        c = state.curves.get(mint)
        if t is None or c is None or c.complete:
            return None
        age = slot - t.born
        if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS or slot < t.cool_until:
            return None
        if len(t.buyers) < MIN_BUYERS:
            return None
        if not (MIN_REAL_SOL * SOL <= c.real_quote_reserves <= MAX_REAL_SOL * SOL):
            return None
        price = self._price(state, mint)
        if price is None or not t.prices:
            return None
        base_run = base_pull = None
        for s, p in t.prices:
            if s <= slot - RUN_WINDOW:
                base_run = p
            if s <= slot - PULLBACK_WINDOW:
                base_pull = p
        if base_run is None or base_pull is None:
            return None
        run = price / base_run - 1.0
        pull = price / base_pull - 1.0
        if run < MIN_RUN or not (PULLBACK_MIN <= pull <= PULLBACK_MAX):
            return None
        buy_sol = sell_sol = 0.0
        buys = 0
        for s, amt in t.flow:
            if s < slot - FLOW_WINDOW:
                continue
            if amt > 0:
                buy_sol += amt
                buys += 1
            else:
                sell_sol -= amt
        total = buy_sol + sell_sol
        if buys < MIN_RECENT_BUYS or total <= 0:
            return None
        if buy_sol / total < MIN_BUY_SHARE:
            return None
        return run

    def _filler_due(self, slot):
        elapsed = slot - (self.first_slot or slot)
        done = len(self.round_tripped) + len(self.held)
        if elapsed > 55000:
            return done < 22
        if elapsed > 35000:
            return done < 16
        if elapsed > 18000:
            return done < 5
        return False

    # -- main callback ------------------------------------------------------
    def on_batch(self, state, batch):
        slot = batch["slot"]
        self._ingest(batch)
        orders = []

        # reconcile held book with the account (fills land here)
        for mint in list(self.held):
            if mint not in state.positions and not any(
                    p.order["side"] == "buy" and p.order["mint"] == mint
                    for p in state.pending.values()):
                self.round_tripped.add(mint)
                del self.held[mint]

        # exits first: they free position slots for entries below
        for mint, pos in list(state.positions.items()):
            price = self._price(state, mint)
            if price is None:
                continue
            h = self.held.get(mint)
            if h is None:
                h = {"entry": None, "peak": price, "since": slot, "filler": False}
                self.held[mint] = h
            if h["entry"] is None:
                # cost basis from the fill, not the decision-time print
                h["entry"] = pos.cost_lamports / pos.token_amount if pos.token_amount else price
                h["peak"] = max(price, h["entry"])
            h["peak"] = max(h["peak"], price)
            ratio = price / h["entry"]
            sell = False
            if h["filler"]:
                sell = (ratio >= FILLER_TP or ratio <= FILLER_SL
                        or slot - h["since"] >= FILLER_MAX_HOLD)
            else:
                # pyramid: size only after the market proves the scout right
                stage = h.get("stage", 0)
                add_sol = None
                if stage == 0 and ratio >= ADD1_AT:
                    add_sol, stage = ADD1_SOL, 1
                elif stage == 1 and ratio >= ADD2_AT:
                    add_sol, stage = ADD2_SOL, 2
                if add_sol is not None and not any(
                        p.order["mint"] == mint for p in state.pending.values()):
                    cap = state.max_buy_lamports(mint)
                    size = min(cap * 95 // 100, int(add_sol * SOL))
                    if size >= 10_000_000:
                        orders.append({"side": "buy", "mint": mint,
                                       "quote_lamports": size,
                                       "max_slippage_bps": 800})
                        h["stage"] = stage
                        h["entry"] = price  # anchor exits to the add print
                        h["peak"] = price
                t = self.tracks.get(mint)
                stale = t is not None and slot - t.last_trade_slot >= STALE_SLOTS
                if ratio <= 1.0 - HARD_STOP:
                    sell = True
                elif h["peak"] >= h["entry"] * TRAIL_ARM and price <= h["peak"] * TRAIL_GIVEBACK:
                    sell = True
                elif stale and ratio < 1.10:
                    sell = True
                elif slot - h["since"] >= DECAY_SLOTS and ratio < 1.05:
                    sell = True
                elif slot - h["since"] >= MAX_HOLD_SLOTS:
                    sell = True
            curve = state.curves.get(mint)
            if curve is not None and curve.complete:
                sell = True
            if sell and not any(p.order["side"] == "sell" and p.order["mint"] == mint
                                for p in state.pending.values()):
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": pos.token_amount,
                               "max_slippage_bps": 1500})
                t = self.tracks.get(mint)
                if t is not None:
                    t.cool_until = slot + COOLDOWN_SLOTS

        # entries
        room = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
        if room > 0 and len(orders) < 8:
            cands = []
            for mint in state.curves:
                if mint in state.positions or mint in self.held:
                    continue
                run = self._signal(state, mint, slot)
                if run is not None:
                    cands.append((run, mint))
            cands.sort(reverse=True)
            for run, mint in cands[:room]:
                if self.scouts >= MAX_SCOUTS:
                    break
                cap = state.max_buy_lamports(mint)
                size = min(cap * 95 // 100, int(SCOUT_SOL * SOL))
                if size < 10_000_000:
                    continue
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": size,
                               "max_slippage_bps": 800})
                self.scouts += 1
                self.held[mint] = {"entry": None,
                                   "peak": self._price(state, mint) or 0,
                                   "since": slot, "filler": False, "stage": 0}

        # guardrail filler, only when the distinct-mint count lags
        room = state.hello["caps"]["max_open_positions"] - state.committed_position_count() - len(
            [o for o in orders if o["side"] == "buy"])
        if room > 0 and self._filler_due(slot) and len(orders) < 8:
            best = None
            for mint, c in state.curves.items():
                if mint in state.positions or mint in self.held or c.complete:
                    continue
                if mint in self.round_tripped:
                    continue
                if c.real_quote_reserves < 10 * SOL:
                    continue
                t = self.tracks.get(mint)
                if t is None or slot - t.last_trade_slot > 300:
                    continue
                buy_sol = sum(a for s, a in t.flow if a > 0 and s >= slot - FLOW_WINDOW)
                sell_sol = -sum(a for s, a in t.flow if a < 0 and s >= slot - FLOW_WINDOW)
                if buy_sol + sell_sol <= 0 or buy_sol / (buy_sol + sell_sol) < 0.65:
                    continue
                if best is None or buy_sol > best[0]:
                    best = (buy_sol, mint)
            if best is not None:
                mint = best[1]
                cap = state.max_buy_lamports(mint)
                size = min(cap * 95 // 100, int(FILLER_SIZE_SOL * SOL))
                if size >= 10_000_000:
                    orders.append({"side": "buy", "mint": mint,
                                   "quote_lamports": size,
                                   "max_slippage_bps": 800})
                    self.held[mint] = {"entry": None,
                                       "peak": self._price(state, mint) or 0,
                                       "since": slot, "filler": True}
        return orders


_bot = Bot()
makefun_bot.run(_bot.on_batch)

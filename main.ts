// Pump.fun 6h paper replay bot: "Buys the Dip, Audits the Corpse".
// Protocol: hello, then batch messages (seq, slot, events, marks,
// fills, account); we answer every batch with orders echoing its seq.
//
// Idea: a coin that already pulled real SOL into its curve proved
// demand. When its price later falls well below the peak it printed,
// we buy the dip small, take profit into the bounce, cut the corpses
// that keep falling, and never hold long. A pacing filler keeps the
// 20-coin round-trip guardrail fed with tiny audited trades.
import * as readline from "node:readline";

const SOL = 1_000_000_000;

// Strategy knobs (tuned on the dev window, kept conservative for the
// unseen forward window).
const P = {
  minRealSol: 20,       // curve must hold this much real SOL: proven
  dipRatio: 0.45,       // buy at <=45% of the printed peak
  minTrades: 80,        // enough prints to trust the peak
  minBuyers: 25,        // distinct buyers, not one wallet painting
  minAgeSlots: 600,     // let the launch frenzy pass
  sizeSol: 0.04,        // dip position size
  takeProfit: 1.45,     // sell at +45% over entry price
  stopLoss: 0.72,       // sell at -28%
  trailArm: 1.25,       // trailing stop arms at +25%
  trailGap: 0.86,       // ...and exits 14% under the best print
  maxHoldSlots: 2000,   // ~13 minutes, then leave regardless
  maxOpen: 6,
  fillerSol: 0.0105,    // guardrail pacing trade size
  fillerHoldSlots: 300,
  windowSlots: 54000,   // 6 hours of slots
};

type Coin = {
  peak: number;
  low: number;   // lowest print since the peak: the corpse audit
  price: number;
  realSol: number;
  trades: number;
  buyers: Set<string>;
  bornSlot: number;
  lastSlot: number;
  bought: boolean;
};
type Pos = {
  entryPrice: number;
  entrySlot: number;
  best: number;
  filler: boolean;
  sniper: boolean;
  tokens: string;
  selling: boolean;
};

const coins = new Map<string, Coin>();
const positions = new Map<string, Pos>();
const pendingBuy = new Map<string, { mint: string; filler: boolean; sniper: boolean }>();
let firstSlot = -1;
let cash = 10 * SOL;
let roundTrips = 0;
let orderSeq = 0;

function notePrice(mint: string, vQuote: string, vToken: string, realQuote: string, slot: number) {
  const vt = Number(vToken);
  if (!(vt > 0)) return;
  const price = Number(vQuote) / vt;
  let c = coins.get(mint);
  if (!c) {
    c = { peak: price, low: price, price, realSol: 0, trades: 0, buyers: new Set(), bornSlot: slot, lastSlot: slot, bought: false };
    coins.set(mint, c);
  }
  c.price = price;
  if (price > c.peak) { c.peak = price; c.low = price; }
  else if (c.low === 0 || price < c.low) c.low = price;
  c.realSol = Number(realQuote) / SOL;
  c.lastSlot = slot;
}

function handleBatch(msg: any): any[] {
  const slot: number = msg.slot;
  if (firstSlot < 0) firstSlot = slot;
  for (const ev of msg.events ?? []) {
    if (ev.event === "TradeEvent") {
      notePrice(ev.mint, ev.virtual_quote_reserves ?? ev.virtual_sol_reserves,
        ev.virtual_token_reserves, ev.real_quote_reserves ?? ev.real_sol_reserves, slot);
      const c = coins.get(ev.mint);
      if (c) {
        c.trades++;
        if (ev.is_buy && ev.user) c.buyers.add(ev.user);
      }
    } else if (ev.event === "CreateEvent") {
      if (!coins.has(ev.mint)) {
        coins.set(ev.mint, { peak: 0, low: 0, price: 0, realSol: 0, trades: 0, buyers: new Set(), bornSlot: slot, lastSlot: slot, bought: false });
      }
    }
  }
  for (const m of msg.marks ?? []) {
    notePrice(m.mint, m.virtual_quote_reserves, m.virtual_token_reserves, m.real_quote_reserves, slot);
  }
  if (msg.account) {
    cash = Number(msg.account.cash_lamports);
    for (const p of msg.account.positions ?? []) {
      const pos = positions.get(p.mint);
      if (pos) pos.tokens = p.token_amount;
    }
  }
  for (const f of msg.fills ?? []) {
    if (f.status !== "filled") {
      const pend = pendingBuy.get(f.client_id);
      if (pend) {
        const c = coins.get(pend.mint);
        if (c) c.bought = false;
        pendingBuy.delete(f.client_id);
      }
      const pos = positions.get(f.mint);
      if (pos && f.side === "sell") pos.selling = false;
      continue;
    }
    if (f.side === "buy") {
      const pend = pendingBuy.get(f.client_id);
      const c = coins.get(f.mint);
      positions.set(f.mint, {
        entryPrice: c && c.price > 0 ? c.price : 0,
        entrySlot: slot,
        best: c ? c.price : 0,
        filler: pend ? pend.filler : false,
        sniper: pend ? pend.sniper : false,
        tokens: f.token_amount,
        selling: false,
      });
      pendingBuy.delete(f.client_id);
    } else {
      if (positions.delete(f.mint)) roundTrips++;
    }
  }

  const orders: any[] = [];
  // Exits first: profit, stop, trail, or time.
  for (const [mint, pos] of positions) {
    const c = coins.get(mint);
    if (!c || pos.selling || !(pos.entryPrice > 0)) continue;
    if (c.price > pos.best) pos.best = c.price;
    const ratio = c.price / pos.entryPrice;
    const held = slot - pos.entrySlot;
    const exit = pos.sniper
      ? ratio >= 2.2 || ratio <= 0.55 || held >= 700 ||
        (pos.best >= 1.6 * pos.entryPrice && c.price <= 0.75 * pos.best)
      : ratio >= P.takeProfit ||
        ratio <= P.stopLoss ||
        (pos.best >= P.trailArm * pos.entryPrice && c.price <= P.trailGap * pos.best) ||
        held >= (pos.filler ? P.fillerHoldSlots : P.maxHoldSlots) ||
        (pos.filler && (ratio >= 1.06 || ratio <= 0.94));
    if (exit && BigInt(pos.tokens) > 0n) {
      pos.selling = true;
      orders.push({ side: "sell", client_id: `s${orderSeq++}`, mint, token_amount: pos.tokens, max_slippage_bps: 1500 });
    }
  }

  const openCount = positions.size + pendingBuy.size;
  // Dip entries, best discount first.
  if (openCount < P.maxOpen) {
    const cands: [number, string][] = [];
    for (const [mint, c] of coins) {
      if (c.bought || positions.has(mint)) continue;
      if (c.realSol < P.minRealSol || c.trades < P.minTrades) continue;
      if (c.buyers.size < P.minBuyers) continue;
      if (slot - c.bornSlot < P.minAgeSlots) continue;
      if (slot - c.lastSlot > 400) continue; // corpse: no prints lately
      if (!(c.peak > 0) || c.price > P.dipRatio * c.peak) continue;
      if (c.price < 1.18 * c.low) continue; // still falling: no bounce yet
      cands.push([c.price / c.peak, mint]);
    }
    cands.sort((a, b) => a[0] - b[0]);
    for (const [, mint] of cands) {
      if (positions.size + pendingBuy.size >= P.maxOpen) break;
      const lamports = Math.floor(P.sizeSol * SOL);
      if (cash < lamports * 2) break;
      const c = coins.get(mint)!;
      c.bought = true;
      const id = `b${orderSeq++}`;
      pendingBuy.set(id, { mint, filler: false, sniper: false });
      orders.push({ side: "buy", client_id: id, mint, quote_lamports: String(lamports), max_slippage_bps: 1200 });
    }
  }

  // (A sniper sleeve for brand-new coins was tested on the dev
  // window and lost heavily: early demand is mostly exit liquidity.
  // It stays out; only audited dips and pacing trades run.)

  // Guardrail pacing: 20 round trips of >=0.01 SOL. Stay ahead of
  // the clock with tiny trades on the most alive proven coin.
  const elapsed = slot - firstSlot;
  const need = Math.min(22, Math.floor((elapsed / P.windowSlots) * 26) + 1);
  if (roundTrips + positions.size + pendingBuy.size < need && elapsed > 600) {
    let bestMint = "";
    let bestScore = 0;
    for (const [mint, c] of coins) {
      if (c.bought || positions.has(mint)) continue;
      if (c.realSol < 3 || slot - c.lastSlot > 120) continue;
      if (!(c.peak > 0) || c.price > 0.7 * c.peak) continue;
      if (c.price < 1.05 * c.low) continue;
      const score = c.trades * Math.min(c.realSol, 20);
      if (score > bestScore) { bestScore = score; bestMint = mint; }
    }
    if (bestMint && cash > P.fillerSol * SOL * 4) {
      const c = coins.get(bestMint)!;
      c.bought = true;
      const id = `f${orderSeq++}`;
      pendingBuy.set(id, { mint: bestMint, filler: true, sniper: false });
      orders.push({ side: "buy", client_id: id, mint: bestMint, quote_lamports: String(Math.floor(P.fillerSol * SOL)), max_slippage_bps: 1200 });
    }
  }
  return orders;
}

const rl = readline.createInterface({ input: process.stdin });
rl.on("line", (line) => {
  let msg: any;
  try { msg = JSON.parse(line); } catch { return; }
  if (msg.type === "hello") {
    cash = Number(msg.capital?.lamports ?? cash);
    return;
  }
  if (msg.type === "batch") {
    const orders = handleBatch(msg);
    process.stdout.write(JSON.stringify({ type: "reply", seq: msg.seq, orders }) + "\n");
  }
  // "done" expects no reply: answering it breaks lockstep.
});

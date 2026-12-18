"""Pump.fun 6H Paper Sprint bot (Dec 17 field).

Strategy: follow early, broad-based momentum on freshly created coins and
leave quickly. A coin only becomes a candidate once strangers (not just the
creator) are buying it, buy volume clearly dominates sell volume, and the
curve has already taken in real SOL -- that filters out the stillborn launches
and the one-wallet pumps that dominate the tape. Positions are sized by the
curve's own size cap, take profit into strength, cut losers fast, and trail a
winner so a runner can pay for several scratches. A late-window loosening
guarantees the guardrail of 20 round trips of at least 0.01 SOL.
Deterministic: no clock, no randomness, sorted iteration everywhere.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
MIN_BUY = SOL // 50            # 0.02 SOL, safely over the 0.01 round-trip bar
MAX_BUY = SOL * 10 // 100      # 0.10 SOL per coin: exits move thin curves
TAKE_PROFIT = 2.2              # sell into +120%
STOP_LOSS = 0.80               # cut at -20%; dev-window losers rarely recover
TRAIL_ARM = 1.4                # trailing stop arms after +40%
TRAIL_DROP = 0.72              # exit if price falls to 72% of its peak
MAX_HOLD_SLOTS = 4500          # ~30 minutes at 400ms slots
STALE_SLOTS = 900              # no trade for ~6 minutes: leave
WINDOW_SLOTS = 54000           # 6 hours of slots, roughly


class Coin:
    __slots__ = ("created", "creator", "trades", "buys", "sells", "buyers",
                 "first_price", "last_trade_slot", "real_quote_hist")

    def __init__(self, slot, creator):
        self.created = slot
        self.creator = creator
        self.trades = 0
        self.buys = 0
        self.sells = 0
        self.buyers = set()
        self.first_price = None
        self.last_trade_slot = slot
        self.real_quote_hist = []  # (slot, real_quote_reserves), pruned


coins = {}
bought = set()        # mints ever bought (round-trip guardrail + no re-entry)
selling = set()       # mints with a sell already in flight
entry_slot = {}       # mint -> slot our buy was decided
peak_price = {}       # mint -> best price seen while held
first_slot = None


def price_of(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def track(state, batch):
    slot = batch["slot"]
    for e in batch["events"]:
        mint = e["mint"]
        if e["event"] == "CreateEvent":
            if mint not in coins:
                coins[mint] = Coin(slot, e.get("creator"))
            continue
        coin = coins.get(mint)
        if coin is None:
            coin = coins[mint] = Coin(slot, e.get("creator"))
        if e["event"] != "TradeEvent":
            continue
        coin.trades += 1
        coin.last_trade_slot = slot
        amount = int(e.get("sol_amount") or e.get("quote_amount") or 0)
        if e.get("is_buy"):
            coin.buys += amount
            if e.get("user") and e["user"] != coin.creator:
                coin.buyers.add(e["user"])
        else:
            coin.sells += amount
        curve = state.curves.get(mint)
        if curve is not None:
            p = price_of(curve)
            if coin.first_price is None and p > 0:
                coin.first_price = p
            hist = coin.real_quote_hist
            if not hist or hist[-1][0] != slot:
                hist.append((slot, curve.real_quote_reserves))
            while hist and hist[0][0] < slot - 400:
                hist.pop(0)


def momentum(coin, slot):
    """Real-quote growth over roughly the last 120 slots, as a ratio."""
    hist = coin.real_quote_hist
    if len(hist) < 2:
        return 1.0
    now = hist[-1][1]
    then = hist[0][1]
    for s, v in hist:
        if s <= slot - 120:
            then = v
        else:
            break
    return (now + SOL // 10) / (then + SOL // 10)


def exits(state, batch):
    orders = []
    slot = batch["slot"]
    for mint in sorted(state.positions):
        if mint in selling:
            continue
        curve = state.curves.get(mint)
        holding = state.positions[mint]
        if curve is None or curve.complete or holding.token_amount <= 0:
            continue
        p = price_of(curve)
        if p <= 0:
            continue
        peak_price[mint] = max(peak_price.get(mint, p), p)
        avg = holding.cost_lamports / holding.token_amount
        ratio = p / avg if avg > 0 else 1.0
        coin = coins.get(mint)
        held = slot - entry_slot.get(mint, slot)
        reason = (
            ratio >= TAKE_PROFIT
            or ratio <= STOP_LOSS
            or (ratio >= TRAIL_ARM and p <= peak_price[mint] * TRAIL_DROP)
            or held >= MAX_HOLD_SLOTS
            or (coin is not None and slot - coin.last_trade_slot >= STALE_SLOTS
                and held >= 300)
        )
        if reason:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": 5000})
            selling.add(mint)
    # A mint no longer held is done; forget its sell marker.
    for mint in list(selling):
        if mint not in state.positions and not any(
                o["order"].get("mint") == mint for o in state.pending.values()):
            selling.discard(mint)
    return orders


def entries(state, batch, order_budget):
    slot = batch["slot"]
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    slots = caps["max_open_positions"] - state.committed_position_count()
    if slots <= 0 or order_budget <= 0:
        return []
    elapsed = slot - (first_slot if first_slot is not None else slot)
    # Loosen late if the 20-coin guardrail is at risk.
    desperate = len(bought) < 24 and elapsed > WINDOW_SLOTS * 55 // 100
    min_trades = 4 if desperate else 9
    min_buyers = 2 if desperate else 5
    min_real = SOL * 6 // 10 if desperate else SOL * 3 // 2
    scored = []
    for mint, coin in coins.items():
        if mint in bought or mint in state.positions:
            continue
        age = slot - coin.created
        if age < 6 or age > (9000 if desperate else 3600):
            continue
        if coin.trades < min_trades or len(coin.buyers) < min_buyers:
            continue
        total = coin.buys + coin.sells
        if total <= 0 or coin.buys / total < (0.55 if desperate else 0.63):
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if curve.real_quote_reserves < min_real:
            continue
        p = price_of(curve)
        if coin.first_price and not (1.08 <= p / coin.first_price <= 5.0):
            continue
        mom = momentum(coin, slot)
        if mom < (0.98 if desperate else 1.05):
            continue
        cap = state.max_buy_lamports(mint)
        if cap < MIN_BUY:
            continue
        score = mom * (0.7 + 0.3 * min(len(coin.buyers), 20) / 20) \
            * (coin.buys / total)
        scored.append((-score, mint, cap))
    scored.sort()
    orders = []
    for _neg, mint, cap in scored:
        if len(orders) >= min(order_budget, slots):
            break
        amount = min(cap, MAX_BUY)
        if amount < MIN_BUY or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": 2500})
        bought.add(mint)
        entry_slot[mint] = slot
        free -= amount + tx
    return orders


def on_batch(state, batch):
    global first_slot
    if first_slot is None:
        first_slot = batch["slot"]
    track(state, batch)
    # Prune dead candidates so memory stays flat over six hours.
    if batch["seq"] % 500 == 499:
        cutoff = batch["slot"] - 12000
        for mint in [m for m, c in coins.items()
                     if c.last_trade_slot < cutoff and m not in state.positions]:
            del coins[mint]
    cap_orders = state.hello["caps"]["max_orders_per_batch"]
    orders = exits(state, batch)
    orders += entries(state, batch, cap_orders - len(orders))
    return orders[:cap_orders]


if __name__ == "__main__":
    makefun_bot.run(on_batch)

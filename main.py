"""Choir Relay: a pump.fun paper bot that only joins a chorus.

Idea: a lone buyer is a soloist and usually exits on whoever follows.
This bot waits until several distinct wallets are singing the same young
coin, buy flow dominates sell flow, and the curve already holds a few
SOL, then takes a small seat (about 0.04-0.06 SOL). It leaves early:
a modest take-profit, a tight stop, a trailing exit once the song has
risen, a time stop, or an exit when sell flow suddenly takes the lead.
Late in the window it relaxes the chorus size so the round-trip
guardrail (20 coins) is met with small filler seats instead of forcing
large late bets. Deterministic: no clock, no randomness, sorted exits.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
STRONG_STAKE = 150_000_000          # 0.15 SOL
NORMAL_STAKE = 100_000_000          # 0.10 SOL
FILLER_STAKE = 20_000_000          # 0.02 SOL, still above the 0.01 round-trip floor
MIN_STAKE = 15_000_000
SLIPPAGE_BPS = 1200

# Per-mint chorus bookkeeping, built only from events this run has seen.
buyers = {}        # mint -> set of buyer wallets
sellers = {}       # mint -> set of seller wallets
buy_flow = {}      # mint -> lamports bought by others
sell_flow = {}     # mint -> lamports sold by others
first_slot = {}    # mint -> slot first seen
last_trade_slot = {}
entered = set()    # mints already bought (never re-enter: distinct-coin count)
entry_slot = {}    # held mint -> slot its position was first noticed
peak_ratio = {}    # held mint -> best value/cost ratio seen
start_slot = [None]
round_trips = [0]  # positions noticed then gone


def _note_event(e):
    mint = e.get("mint")
    if not mint:
        return
    slot = int(e.get("slot") or 0)
    if mint not in first_slot:
        first_slot[mint] = slot
        buyers[mint] = set()
        sellers[mint] = set()
        buy_flow[mint] = 0
        sell_flow[mint] = 0
    if e.get("event") != "TradeEvent":
        return
    last_trade_slot[mint] = slot
    amount = int(e.get("quote_amount") or e.get("sol_amount") or 0)
    user = e.get("user") or ""
    if e.get("is_buy"):
        if user:
            buyers[mint].add(user)
        buy_flow[mint] += amount
    else:
        if user:
            sellers[mint].add(user)
        sell_flow[mint] += amount


def _value_ratio(state, mint, holding):
    curve = state.curves.get(mint)
    if curve is None or curve.virtual_token_reserves <= 0 or holding.cost_lamports <= 0:
        return 1.0
    value = holding.token_amount * curve.virtual_quote_reserves // curve.virtual_token_reserves
    return value / holding.cost_lamports


def _exit_orders(state, orders, budget):
    """Append sells for held positions whose exit rule fired. Returns budget left."""
    held = sorted(state.positions.items())
    # Notice round trips: a mint we held that is no longer held.
    for mint in list(entry_slot):
        if mint not in state.positions:
            del entry_slot[mint]
            peak_ratio.pop(mint, None)
            round_trips[0] += 1
    for mint, holding in held:
        if mint not in entry_slot:
            entry_slot[mint] = state.slot
            peak_ratio[mint] = 1.0
        ratio = _value_ratio(state, mint, holding)
        if ratio > peak_ratio.get(mint, 1.0):
            peak_ratio[mint] = ratio
        held_slots = state.slot - entry_slot[mint]
        quiet = state.slot - last_trade_slot.get(mint, state.slot)
        sell_led = sell_flow.get(mint, 0) > buy_flow.get(mint, 0) * 0.55
        reason = (
            ratio >= 1.55
            or ratio <= 0.92
            or (peak_ratio[mint] >= 1.15 and ratio <= peak_ratio[mint] * 0.95)
            or held_slots >= 2600
            or (held_slots >= 250 and quiet >= 250)
            or (held_slots >= 120 and sell_led and ratio < 1.03)
        )
        curve = state.curves.get(mint)
        if reason and curve is not None and not curve.complete and budget > 0:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            budget -= 1
    return budget


def _chorus_score(mint):
    b = len(buyers.get(mint, ()))
    s = len(sellers.get(mint, ()))
    bf = buy_flow.get(mint, 0)
    sf = sell_flow.get(mint, 0)
    share = bf / (bf + sf) if bf + sf > 0 else 0.0
    return b, s, share


def on_batch(state, batch):
    if start_slot[0] is None:
        start_slot[0] = state.slot
    elapsed = state.slot - start_slot[0]
    for e in batch["events"]:
        _note_event(e)

    caps = state.hello["caps"]
    budget = caps["max_orders_per_batch"]
    orders = []
    budget = _exit_orders(state, orders, budget)

    # Late-window relaxation, only to satisfy the distinct-coin guardrail.
    need = 26 - (round_trips[0] + len(state.positions) + len(entered - set(state.positions)))
    late = elapsed > 22000 and need > 0
    very_late = elapsed > 40000 and need > 0
    min_buyers = 5 if very_late else 7 if late else 11
    min_share = 0.60 if very_late else 0.70 if late else 0.84
    max_age = 6000 if very_late else 3500 if late else 900

    slots = caps["max_open_positions"] - state.committed_position_count()
    # Sells sent this batch free a seat next batch, not this one; stay conservative.
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()

    # Rank candidates by chorus size, then buy share, then mint for determinism.
    candidates = []
    seen_this_batch = []
    for e in batch["events"]:
        mint = e.get("mint")
        if mint and mint not in seen_this_batch:
            seen_this_batch.append(mint)
    for mint in seen_this_batch:
        if mint in entered or mint in state.positions:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete or curve.created_slot is None:
            continue
        age = state.slot - curve.created_slot
        if age < 0 or age > max_age:
            continue
        real = curve.real_quote_reserves
        if real < 5 * SOL or real > 35 * SOL:
            continue
        b, s, share = _chorus_score(mint)
        if b < min_buyers or share < min_share or s > b:
            continue
        if curve.trades < 16:
            continue
        candidates.append((-b, -share, mint))
    candidates.sort()

    for _nb, _ns, mint in candidates:
        if len(entered) >= 36 and need <= 0:
            break
        if budget <= 0 or slots <= 0:
            break
        b, _s, share = _chorus_score(mint)
        stake = STRONG_STAKE if (b >= 14 and share >= 0.88) else NORMAL_STAKE
        if late or very_late:
            stake = min(stake, FILLER_STAKE) if b < 7 else stake
        cap = state.max_buy_lamports(mint)
        amount = min(cap, stake)
        if amount < MIN_STAKE or free < amount + tx:
            continue
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": SLIPPAGE_BPS,
        })
        entered.add(mint)
        free -= amount + tx
        slots -= 1
        budget -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)

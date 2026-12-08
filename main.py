# Survival-first momentum bot for the pump.fun 6H paper sprint.
# Enter only after the market proves itself: real reserve, distinct
# buyers, net buy flow and a healthy (not vertical) five-minute rise.
# Small fixed exposure, hard stop, staged take-profit, trailing runner,
# time stop. Deterministic: slot time only, stable candidate ordering.
import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = 1_000_000_000
SLOT_60S = 150          # ~0.4s per slot
SLOT_5M = 750
SLOT_10M = 1500
SLOT_45M = 6750
MIN_AGE = 1000           # 2 minutes: skip launch chaos
MAX_AGE = SLOT_45M
MIN_RESERVE = 8 * SOL
TARGET_SIZE = 5 * SOL // 100
MIN_SIZE = 2 * SOL // 100
STOP_RATIO = 0.85
TAKE_RATIO = 1.15
TRAIL_RATIO = 0.90

coins = {}       # mint -> stats dict
positions = {}   # mint -> dict(entry_slot, peak_ratio, tp_done, entries)
traded = set()
blacklist = set()
active = deque()  # (slot, mint) of recent trades, for candidate scans
first_slot = None


def price_of(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def stats_for(mint, slot):
    st = coins.get(mint)
    if st is None:
        st = {"born": slot, "creator": None, "launch_price": 0.0,
              "tape": deque(), "trades": 0, "prices": deque()}
        coins[mint] = st
    return st


def ingest(state, batch):
    slot = batch["slot"]
    for e in batch["events"]:
        mint = e["mint"]
        st = stats_for(mint, slot)
        if e["event"] == "CreateEvent":
            st["born"] = slot
            st["creator"] = e.get("creator")
            curve = state.curves.get(mint)
            if curve is not None:
                st["launch_price"] = price_of(curve)
        elif e["event"] == "TradeEvent":
            st["trades"] += 1
            active.append((slot, mint))
            sol = int(e.get("quote_amount") or e.get("sol_amount") or 0)
            st["tape"].append((slot, bool(e.get("is_buy")), sol, e.get("user")))
            if e.get("creator") and st["creator"] is None:
                st["creator"] = e["creator"]
            # Creator dumping hard blacklists the coin for good.
            if (not e.get("is_buy")) and e.get("user") == st["creator"] and sol >= SOL // 2:
                blacklist.add(mint)
    # Keep tapes and price history bounded, touching only mints that
    # traded in this batch (plus held positions) so ingest stays linear.
    touched = {e["mint"] for e in batch["events"]} | set(state.positions)
    for mint in touched:
        st = coins.get(mint)
        if st is None:
            continue
        while st["tape"] and st["tape"][0][0] < slot - SLOT_5M:
            st["tape"].popleft()
        curve = state.curves.get(mint)
        if curve is not None and not curve.complete:
            p = price_of(curve)
            if p > 0:
                if st["launch_price"] <= 0:
                    st["launch_price"] = p
                st["prices"].append((slot, p))
        while st["prices"] and st["prices"][0][0] < slot - SLOT_5M:
            st["prices"].popleft()


def flow_window(st, slot, span):
    buy_sol = sell_sol = 0
    buyers = set()
    for t, is_buy, sol, user in st["tape"]:
        if t < slot - span:
            continue
        if is_buy:
            buy_sol += sol
            if user:
                buyers.add(user)
        else:
            sell_sol += sol
    return buy_sol, sell_sol, buyers


def candidate_score(state, mint, slot, relaxed):
    curve = state.curves.get(mint)
    st = coins.get(mint)
    if curve is None or st is None or curve.complete or mint in blacklist:
        return None
    age = slot - st["born"]
    max_age = MAX_AGE * 2 if relaxed else MAX_AGE
    if age < MIN_AGE or age > max_age:
        return None
    reserve = curve.real_quote_reserves
    if reserve < (2 * SOL if relaxed else MIN_RESERVE):
        return None
    if st["trades"] < 40:
        return None
    buy60, sell60, buyers60 = flow_window(st, slot, SLOT_60S)
    if len(buyers60) < (4 if relaxed else 7):
        return None
    if buy60 <= sell60 or buy60 < 2.5 * max(sell60, 1):
        return None
    if not st["prices"]:
        return None
    now_price = st["prices"][-1][1]
    old_price = st["prices"][0][1]
    if old_price <= 0:
        return None
    rise5 = now_price / old_price - 1.0
    if rise5 < 0.35 or rise5 > 0.90:
        return None
    if st["launch_price"] > 0 and now_price > 4.0 * st["launch_price"]:
        return None
    if now_price < 0.95 * max(p for _t, p in st["prices"]):
        return None
    net60 = (buy60 - sell60) / SOL
    return net60 + 0.05 * len(buyers60) + min(rise5, 1.0)


def exit_orders(state, batch):
    slot = batch["slot"]
    orders = []
    big_sells = {}
    for e in batch["events"]:
        if e["event"] == "TradeEvent" and not e.get("is_buy"):
            sol = int(e.get("quote_amount") or e.get("sol_amount") or 0)
            big_sells[e["mint"]] = max(big_sells.get(e["mint"], 0), sol)
    for mint in sorted(state.positions):
        holding = state.positions[mint]
        curve = state.curves.get(mint)
        pos = positions.setdefault(
            mint, {"entry_slot": slot, "peak_ratio": 1.0, "tp_done": False, "entries": 1})
        if curve is None or holding.cost_lamports <= 0:
            continue
        value = holding.token_amount * price_of(curve)
        ratio = value / holding.cost_lamports
        pos["peak_ratio"] = max(pos["peak_ratio"], ratio)
        held = slot - pos["entry_slot"]
        reserve = max(curve.real_quote_reserves, 1)
        sell_all = None
        if mint in blacklist or big_sells.get(mint, 0) > reserve // 4:
            sell_all = "rug escape"
        elif ratio <= STOP_RATIO:
            sell_all = "stop loss"
        elif pos["tp_done"] and ratio <= TRAIL_RATIO * pos["peak_ratio"]:
            sell_all = "trailing stop"
        elif held >= SLOT_5M and ratio < 1.05 and not pos["tp_done"]:
            sell_all = "time stop"
        elif held >= SLOT_45M:
            sell_all = "max hold"
        if sell_all:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": 10000})
        elif ratio >= TAKE_RATIO and not pos["tp_done"]:
            pos["tp_done"] = True
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount // 2,
                           "max_slippage_bps": 10000})
    return orders


def on_batch(state, batch):
    global first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    ingest(state, batch)
    orders = exit_orders(state, batch)
    selling = {o["mint"] for o in orders}
    caps = state.hello["caps"]
    slots_free = caps["max_open_positions"] - state.committed_position_count()
    elapsed = slot - first_slot
    # Pace guardrail: after ~4h, if distinct coins lag, relax filters.
    relaxed = elapsed > 36000 and len(traded) < 16
    if slots_free > 0 and len(orders) < caps["max_orders_per_batch"]:
        while active and active[0][0] < slot - SLOT_60S:
            active.popleft()
        scored = []
        for mint in {m for _t, m in active}:
            if mint in state.positions or mint in selling:
                continue
            if mint in traded and positions.get(mint, {}).get("entries", 0) >= 2:
                continue
            score = candidate_score(state, mint, slot, relaxed)
            if score is not None:
                scored.append((-score, mint))
        scored.sort()
        for _neg, mint in scored[:slots_free]:
            curve = state.curves[mint]
            size = min(TARGET_SIZE, curve.real_quote_reserves * 9 // 1000)
            size = min(size, state.max_buy_lamports(mint))
            if size < MIN_SIZE:
                continue
            if state.free_cash_lamports() < size + state.tx_fee_lamports():
                break
            orders.append({"side": "buy", "mint": mint, "quote_lamports": size,
                           "max_slippage_bps": 1500})
            traded.add(mint)
            prev = positions.get(mint, {"entries": 0})
            positions[mint] = {"entry_slot": slot, "peak_ratio": 1.0,
                               "tp_done": False, "entries": prev["entries"] + 1}
            if len(orders) >= caps["max_orders_per_batch"]:
                break
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)

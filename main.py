# Two-tier survival bot for the pump.fun 6H paper sprint.
# Core tier: selective momentum entries only after the market proves
# itself (real reserve, distinct buyers, net buy flow, bounded rise,
# price still near launch). Filler tier: tiny pace entries, only when
# distinct-coin pace falls behind the guardrail schedule, so the
# 20-coin qualification never forces full-size churn. Hard stop,
# staged take-profit, trailing runner, time stop, circuit breaker
# and profit lock on the core tier. Deterministic: slot time only,
# stable candidate ordering, no re-entry on a traded coin.
import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = 1_000_000_000
P = {'min_age': 500, 'max_age': 3000, 'min_reserve': 8, 'size': 0.08, 'min_size': 0.015, 'min_trades': 100, 'min_buyers60': 8, 'flow_ratio': 1.5, 'rise_lo': 0.0, 'rise_hi': 0.5, 'launch_mult': 3, 'near_peak': 0.9, 'stop': 0.88, 'take': 1.25, 'take_frac': 0.34, 'sell_all_take': 0, 'trail': 0.96, 'time_stop_slots': 3000, 'time_stop_ratio': 1.03, 'max_hold': 3000, 'max_positions': 5, 'breaker_loss': 0.03, 'lock_profit': 0.05, 'flatten_slots': 0, 'score_net': 2, 'score_buyers': 0.1, 'score_rise': 0, 'creator_dump': 0.1, 'big_sell_frac': 0.1, 'min_buy60_sol': 0.5, 'rise_span': 750, 'flow_span': 300, 'active_span': 300, 'filler_size': 0.015, 'filler_target': 21, 'filler_after': 20000, 'filler_buffer': 3.0, 'f_reserve': 5, 'f_buyers': 6, 'f_ratio': 1.0, 'f_rise_lo': -0.1, 'f_rise_hi': 1.5, 'f_min_age': 250, 'f_max_age': 9000, 'f_trades': 10, 'f_launch_mult': 8, 'f_stop': 0.95, 'f_take': 1.08, 'f_time_stop': 750, 'f_max_positions': 3}
TOTAL_SLOTS = 120000  # ~6h at 0.4s/slot; pace schedule denominator

coins = {}
positions = {}   # mint -> dict(entry_slot, peak, tp_done, tier)
traded = set()
blacklist = set()
active = deque()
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
            if (not e.get("is_buy")) and e.get("user") == st["creator"] and sol >= P["creator_dump"] * SOL:
                blacklist.add(mint)
    touched = {e["mint"] for e in batch["events"]} | set(state.positions)
    keep = max(P["rise_span"], P["flow_span"])
    for mint in touched:
        st = coins.get(mint)
        if st is None:
            continue
        while st["tape"] and st["tape"][0][0] < slot - keep:
            st["tape"].popleft()
        curve = state.curves.get(mint)
        if curve is not None and not curve.complete:
            p = price_of(curve)
            if p > 0:
                if st["launch_price"] <= 0:
                    st["launch_price"] = p
                st["prices"].append((slot, p))
        while st["prices"] and st["prices"][0][0] < slot - P["rise_span"]:
            st["prices"].popleft()


def flow_window(st, slot):
    buy_sol = sell_sol = 0
    buyers = set()
    for t, is_buy, sol, user in reversed(st["tape"]):
        if t < slot - P["flow_span"]:
            break
        if is_buy:
            buy_sol += sol
            if user:
                buyers.add(user)
        else:
            sell_sol += sol
    return buy_sol, sell_sol, buyers


def rise_of(st):
    if not st["prices"]:
        return None, 0.0
    now_price = st["prices"][-1][1]
    old_price = st["prices"][0][1]
    if old_price <= 0:
        return None, now_price
    return now_price / old_price - 1.0, now_price


def core_score(state, mint, slot):
    curve = state.curves.get(mint)
    st = coins.get(mint)
    if curve is None or st is None or curve.complete or mint in blacklist:
        return None
    age = slot - st["born"]
    if age < P["min_age"] or age > P["max_age"]:
        return None
    if curve.real_quote_reserves < P["min_reserve"] * SOL:
        return None
    if st["trades"] < P["min_trades"]:
        return None
    buy, sell, buyers = flow_window(st, slot)
    if len(buyers) < P["min_buyers60"]:
        return None
    if buy <= sell or buy < P["flow_ratio"] * max(sell, 1):
        return None
    if buy < P["min_buy60_sol"] * SOL:
        return None
    rise, now_price = rise_of(st)
    if rise is None or rise < P["rise_lo"] or rise > P["rise_hi"]:
        return None
    if st["launch_price"] > 0 and now_price > P["launch_mult"] * st["launch_price"]:
        return None
    if now_price < P["near_peak"] * max(p for _t, p in st["prices"]):
        return None
    return (P["score_net"] * (buy - sell) / SOL
            + P["score_buyers"] * len(buyers)
            + P["score_rise"] * min(rise, 1.0))


def filler_score(state, mint, slot):
    curve = state.curves.get(mint)
    st = coins.get(mint)
    if curve is None or st is None or curve.complete or mint in blacklist:
        return None
    age = slot - st["born"]
    if age < P["f_min_age"] or age > P["f_max_age"]:
        return None
    if curve.real_quote_reserves < P["f_reserve"] * SOL:
        return None
    if st["trades"] < P["f_trades"]:
        return None
    buy, sell, buyers = flow_window(st, slot)
    if len(buyers) < P["f_buyers"]:
        return None
    if buy <= sell or buy < P["f_ratio"] * max(sell, 1):
        return None
    rise, now_price = rise_of(st)
    if rise is None or rise < P["f_rise_lo"] or rise > P["f_rise_hi"]:
        return None
    if st["launch_price"] > 0 and now_price > P["f_launch_mult"] * st["launch_price"]:
        return None
    return (buy - sell) / SOL + 0.05 * len(buyers)


def exit_orders(state, batch, elapsed):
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
            mint, {"entry_slot": slot, "peak": 1.0, "tp_done": False, "tier": 0})
        if curve is None or holding.cost_lamports <= 0:
            continue
        ratio = holding.token_amount * price_of(curve) / holding.cost_lamports
        pos["peak"] = max(pos["peak"], ratio)
        held = slot - pos["entry_slot"]
        tier = pos["tier"]
        e_stop = P["f_stop"] if tier else P["stop"]
        e_take = P["f_take"] if tier else P["take"]
        e_ts = P["f_time_stop"] if tier else P["time_stop_slots"]
        sell_all = False
        if mint in blacklist or big_sells.get(mint, 0) > P["big_sell_frac"] * max(curve.real_quote_reserves, 1):
            sell_all = True
        elif ratio <= e_stop and not pos["tp_done"]:
            sell_all = True
        elif pos["tp_done"] and ratio <= P["trail"] * pos["peak"]:
            sell_all = True
        elif held >= e_ts and ratio < P["time_stop_ratio"] and not pos["tp_done"]:
            sell_all = True
        elif held >= P["max_hold"]:
            sell_all = True
        elif P["flatten_slots"] and elapsed >= TOTAL_SLOTS - P["flatten_slots"]:
            sell_all = True
        if sell_all:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": 10000})
        elif ratio >= e_take and not pos["tp_done"]:
            if P["sell_all_take"] or tier:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": holding.token_amount,
                               "max_slippage_bps": 10000})
            else:
                pos["tp_done"] = True
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": int(holding.token_amount * P["take_frac"]),
                               "max_slippage_bps": 10000})
    return orders


def realized_est(state):
    open_cost = sum(h.cost_lamports for h in state.positions.values())
    return state.cash + open_cost - 10 * SOL


def on_batch(state, batch):
    global first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    elapsed = slot - first_slot
    ingest(state, batch)
    orders = exit_orders(state, batch, elapsed)
    selling = {o["mint"] for o in orders}
    caps = state.hello["caps"]
    pending_buys = {p.order["mint"] for p in state.pending.values() if p.order["side"] == "buy"}
    slots_free = min(P["max_positions"], caps["max_open_positions"]) - len(set(state.positions) | pending_buys)
    while active and active[0][0] < slot - P["active_span"]:
        active.popleft()
    realized = realized_est(state)
    core_open = realized > -P["breaker_loss"] * SOL and realized < P["lock_profit"] * SOL
    if slots_free > 0 and core_open:
        scored = []
        for mint in {m for _t, m in active}:
            if mint in state.positions or mint in selling or mint in pending_buys or mint in traded:
                continue
            score = core_score(state, mint, slot)
            if score is not None:
                scored.append((-score, mint))
        scored.sort()
        for _neg, mint in scored[:slots_free]:
            curve = state.curves[mint]
            size = min(int(P["size"] * SOL), curve.real_quote_reserves * 9 // 1000)
            size = min(size, state.max_buy_lamports(mint))
            if size < P["min_size"] * SOL:
                continue
            if state.free_cash_lamports() < size + state.tx_fee_lamports():
                break
            orders.append({"side": "buy", "mint": mint, "quote_lamports": size,
                           "max_slippage_bps": 1500})
            traded.add(mint)
            positions[mint] = {"entry_slot": slot, "peak": 1.0, "tp_done": False, "tier": 0}
            slots_free -= 1
            if slots_free <= 0 or len(orders) >= caps["max_orders_per_batch"]:
                break
    # Filler tier: pace guardrail only, tiny size, never re-entry.
    needed = P["filler_target"] * elapsed / TOTAL_SLOTS
    behind = len(traded) < needed - P["filler_buffer"]
    endgame = elapsed > 0.72 * TOTAL_SLOTS and len(traded) < P["filler_target"]
    filler_open = sum(1 for m, pos in positions.items() if pos["tier"] and m in state.positions)
    filler_open += sum(1 for m in pending_buys if positions.get(m, {}).get("tier"))
    if (slots_free > 0 and (behind or endgame) and elapsed > P["filler_after"]
            and filler_open < P["f_max_positions"] and len(traded) < P["filler_target"]):
        scored = []
        for mint in {m for _t, m in active}:
            if mint in state.positions or mint in selling or mint in pending_buys or mint in traded:
                continue
            score = filler_score(state, mint, slot)
            if score is not None:
                scored.append((-score, mint))
        scored.sort()
        for _neg, mint in scored[:min(slots_free, P["f_max_positions"] - filler_open)]:
            if len(traded) >= P["filler_target"]:
                break
            curve = state.curves[mint]
            size = min(int(P["filler_size"] * SOL), curve.real_quote_reserves * 9 // 1000)
            size = min(size, state.max_buy_lamports(mint))
            if size < 0.0105 * SOL:
                continue
            if state.free_cash_lamports() < size + state.tx_fee_lamports():
                break
            orders.append({"side": "buy", "mint": mint, "quote_lamports": size,
                           "max_slippage_bps": 1500})
            traded.add(mint)
            positions[mint] = {"entry_slot": slot, "peak": 1.0, "tp_done": False, "tier": 1}
            slots_free -= 1
            if slots_free <= 0 or len(orders) >= caps["max_orders_per_batch"]:
                break
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)

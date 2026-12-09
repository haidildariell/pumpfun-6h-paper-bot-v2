"""Pump.fun 6H Paper Sprint bot: fresh-coin sniper, one buy per coin.

Strategy (from recon: best dev-window variant, ~breakeven):
  * Entry: a coin is bought at most once, within 3 slots of its CreateEvent,
    0.1 SOL stake, only while the curve is young, liquid enough, the dev has
    not sold, the dev's own buy at creation is small, and at most 3 distinct
    non-dev buyers have traded it so far.
  * Exit: sell everything on TP +100%, SL -50%, max hold 100000 slots, or a
    dev sell after the position opened. No trailing stop, no adds, no TP1,
    no stale/flow exits.
  * Deterministic: stdlib only, integer lamports everywhere, no clock, no
    environment reads, no randomness, no network. Coins are scanned in
    first-seen order (dict insertion order).

Wire: the vendor shim owns the hello / batch / done protocol. It reads one
JSON line per batch from stdin, keeps state current (account, positions,
curves, pending orders), and we answer exactly one reply per batch with our
orders, echoing the batch seq. Orders fill two slots later (latency 2 slots).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

# --- Strategy constants (lamports unless noted) ---------------------------
STAKE_LAMPORTS = 100_000_000          # 0.1 SOL per coin
MIN_BUY_LAMPORTS = 5_000_000          # 0.005 SOL minimum buy
MAX_POSITIONS = 5                     # caps.max_open_positions
MAX_AGE_SLOTS = 3                     # buy only within 3 slots of create
MAX_SLIPPAGE_BPS = 10_000             # 100% slippage allowance
TP_BPS = 10_000                       # take profit +100%
SL_BPS = 5_000                        # stop loss -50%
MAX_HOLD_SLOTS = 100_000              # force exit after this many slots
RESERVE_MIN = 100_000_000             # real quote reserves lower bound
RESERVE_MAX = 3_000_000_000           # real quote reserves upper bound
MAX_DEV_BUY = 2_500_000_000           # dev buy at creation, upper bound
MAX_NON_DEV_BUYERS = 3                # distinct non-dev buyers allowed
FEE_BUFFER_TXS = 6                    # free-cash buffer in tx fees per buy
MAX_ORDERS_PER_BATCH = 16


def new_coin():
    """Per-coin tracking record, created on first sight of the mint."""
    return {
        "create_slot": None,      # slot of its CreateEvent
        "creator": None,          # dev wallet from CreateEvent
        "vq0": 0,                 # virtual quote reserves at create
        "vt0": 0,                 # virtual token reserves at create
        "dev_buy": 0,             # lamports the dev bought at creation
        "trades": 0,              # TradeEvents seen on this coin
        "buyers": set(),          # distinct non-dev buyer wallets
        "bought": 0,              # lamports we have spent buying it
        "sold_by_others": 0,      # lamports sold by non-dev traders
        "big_sell_bps": 0,        # largest single non-dev sell, bps of vq0
        "dev_sold": False,        # the dev has sold at least once
        "dev_sold_slot": None,    # slot of the dev's first sell
        "done": False,            # never touch this coin again
    }


# coins: mint -> record, in first-seen order.
coins = {}
# held: mint -> {"opened_slot", "tx_paid", "dev_sold_at_open"} for open positions.
held = {}


def _trade_quote_lamports(event):
    """Quote size of a TradeEvent in lamports (quote mint is SOL here)."""
    amount = event.get("quote_amount")
    if amount is None:
        amount = event.get("sol_amount")
    if amount is None:
        return 0
    return int(amount)


def process_fills(state, batch):
    """Fold this batch's fills into held / bought.

    A fill whose client_id starts with '_' is a harness close: drop the held
    record. A filled buy that opens a position records its slot and tx fee;
    any other non-rejected fill on a held mint adds its tx fee to tx_paid.
    """
    for fill in batch.get("fills", []):
        client_id = fill.get("client_id") or ""
        mint = fill.get("mint")
        if not mint:
            continue
        if client_id.startswith("_"):
            held.pop(mint, None)
            continue
        if fill.get("status") != "filled":
            continue
        fee = int(fill.get("tx_fee_lamports") or fill.get("fee_lamports") or 0)
        side = fill.get("side")
        if side == "buy":
            coin = coins.setdefault(mint, new_coin())
            coin["bought"] += int(fill.get("quote_lamports") or 0)
            record = held.get(mint)
            if record is None:
                held[mint] = {
                    "opened_slot": int(fill.get("slot") or state.slot),
                    "tx_paid": fee,
                    "dev_sold_at_open": coin["dev_sold"],
                }
            else:
                record["tx_paid"] += fee
        elif side == "sell":
            record = held.get(mint)
            if record is not None:
                record["tx_paid"] += fee


def process_events(state, batch):
    """Fold this batch's Create/Trade/Complete events into the coin table."""
    for event in batch.get("events", []):
        kind = event.get("event")
        mint = event.get("mint")
        if not mint:
            continue
        if kind == "CreateEvent":
            coin = coins.setdefault(mint, new_coin())
            coin["create_slot"] = int(event.get("slot") or state.slot)
            coin["creator"] = event.get("creator")
            coin["vq0"] = int(event.get("virtual_quote_reserves") or 0)
            coin["vt0"] = int(event.get("virtual_token_reserves") or 0)
        elif kind == "TradeEvent":
            coin = coins.setdefault(mint, new_coin())
            coin["trades"] += 1
            user = event.get("user")
            is_buy = bool(event.get("is_buy"))
            slot = int(event.get("slot") or state.slot)
            quote = _trade_quote_lamports(event)
            if user is not None and user == coin["creator"]:
                if is_buy:
                    if coin["create_slot"] is not None and slot == coin["create_slot"]:
                        coin["dev_buy"] += quote
                else:
                    if not coin["dev_sold"]:
                        coin["dev_sold"] = True
                        coin["dev_sold_slot"] = slot
            else:
                if is_buy:
                    if user is not None:
                        coin["buyers"].add(user)
                else:
                    coin["sold_by_others"] += quote
                    if coin["vq0"] > 0:
                        bps = quote * 10_000 // coin["vq0"]
                        if bps > coin["big_sell_bps"]:
                            coin["big_sell_bps"] = bps
        # CompleteEvent: the shim already marks the curve complete; nothing
        # extra to track here.


def prune_held(state):
    """Drop held records for mints with no position and no pending order."""
    pending_mints = {p.order["mint"] for p in state.pending.values()}
    for mint in list(held):
        if mint not in state.positions and mint not in pending_mints:
            del held[mint]


def sell_value_lamports(tokens, virtual_quote, virtual_tokens):
    """Quote lamports a sale of `tokens` returns at the given reserves."""
    denom = virtual_tokens + tokens
    if denom <= 0:
        return 0
    return tokens * virtual_quote // denom


def position_value_lamports(state, mint, holding, mark):
    """Current sale value of a position in lamports, net of one tx fee.

    Uses this batch's marks first and falls back to the curve's latest
    reserves. Returns None when no reserves are known at all.
    """
    if mark is not None:
        virtual_quote = int(mark["virtual_quote_reserves"])
        virtual_tokens = int(mark["virtual_token_reserves"])
    else:
        curve = state.curves.get(mint)
        if curve is None:
            return None
        virtual_quote = curve.virtual_quote_reserves
        virtual_tokens = curve.virtual_token_reserves
    return (
        sell_value_lamports(holding.token_amount, virtual_quote, virtual_tokens)
        - state.tx_fee_lamports()
    )


def exit_reason(state, mint, holding, mark):
    """Return a reason string when the position must exit, else None.

    Basis is the position cost plus the tx fees paid opening it.
    """
    record = held.get(mint)
    if record is None:
        record = {
            "opened_slot": state.slot,
            "tx_paid": 0,
            "dev_sold_at_open": False,
        }
        held[mint] = record
    value = position_value_lamports(state, mint, holding, mark)
    if value is None:
        return None
    basis = holding.cost_lamports + record["tx_paid"]
    if value * 10_000 >= basis * (10_000 + TP_BPS):
        return "tp"
    if value * 10_000 <= basis * (10_000 - SL_BPS):
        return "sl"
    if state.slot - record["opened_slot"] >= MAX_HOLD_SLOTS:
        return "max_hold"
    coin = coins.get(mint)
    if coin is not None and coin["dev_sold"] and not record["dev_sold_at_open"]:
        return "dev_sell"
    return None


def evaluate_exits(state, batch):
    """Sell every position whose exit condition is met. Runs before entries."""
    orders = []
    marks = {m["mint"]: m for m in batch.get("marks", [])}
    pending_sells = {
        p.order["mint"] for p in state.pending.values() if p.order["side"] == "sell"
    }
    for mint, holding in state.positions.items():
        if mint in pending_sells:
            continue
        reason = exit_reason(state, mint, holding, marks.get(mint))
        if reason is None:
            continue
        orders.append({
            "side": "sell",
            "mint": mint,
            "token_amount": holding.token_amount,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        })
        coin = coins.get(mint)
        if coin is not None:
            coin["done"] = True
    return orders


def entry_blocked(state, mint, coin, curve):
    """Return a reason string when the coin must not be bought, else None."""
    if coin["done"]:
        return "done"
    if mint in state.positions or mint in held:
        return "held"
    if coin["create_slot"] is None:
        return "no_create"
    age = state.slot - coin["create_slot"]
    if age < 0:
        # Create slot ahead of the current slot: data out of order, wait.
        return "not_created_yet"
    if age > MAX_AGE_SLOTS:
        coin["done"] = True
        return "too_old"
    if curve is None or curve.complete:
        return "no_curve"
    if coin["dev_sold"]:
        coin["done"] = True
        return "dev_sold"
    reserves = curve.real_quote_reserves
    if reserves < RESERVE_MIN or reserves > RESERVE_MAX:
        return "reserves"
    if coin["dev_buy"] > MAX_DEV_BUY:
        return "dev_buy"
    if len(coin["buyers"]) > MAX_NON_DEV_BUYERS:
        return "buyers"
    return None


def evaluate_entries(state, orders):
    """Buy fresh coins that pass every entry gate, in first-seen order."""
    tx_fee = state.tx_fee_lamports()
    committed = state.committed_position_count()
    free_cash = state.free_cash_lamports()
    pending_buys = {
        p.order["mint"] for p in state.pending.values() if p.order["side"] == "buy"
    }
    for mint, curve in state.curves.items():
        if len(orders) >= MAX_ORDERS_PER_BATCH:
            break
        if committed >= MAX_POSITIONS:
            break
        if mint in pending_buys:
            continue
        coin = coins.get(mint)
        if coin is None:
            continue
        if entry_blocked(state, mint, coin, curve) is not None:
            continue
        amount = min(STAKE_LAMPORTS - coin["bought"], state.max_buy_lamports(mint))
        if amount < MIN_BUY_LAMPORTS:
            continue
        if free_cash < amount + FEE_BUFFER_TXS * tx_fee:
            continue
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        })
        committed += 1
        free_cash -= amount + tx_fee
    return orders


def on_batch(state, batch):
    """One reply per batch: exits first, then fresh-coin entries."""
    process_fills(state, batch)
    process_events(state, batch)
    prune_held(state)
    orders = evaluate_exits(state, batch)
    orders = evaluate_entries(state, orders)
    return orders


makefun_bot.run(on_batch)

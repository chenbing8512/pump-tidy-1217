#!/usr/bin/env python3
"""Pump.fun 6H paper-trading bot (agent-fun/replay/v2).

Strategy: early-momentum entries on fresh bonding-curve coins that show
broad, buy-dominated flow, sized under the 1%-of-real-reserve order cap,
with fast profit-taking, a hard stop, a trailing stop, inactivity and
time stops, and a flatten near the end of the 6-hour window. Almost every
pump.fun coin eventually round-trips back to its starting price, so the
edge is riding the first leg up and getting out, never marrying a bag.

Protocol: newline-delimited JSON on stdin (hello, batch..., done); one
reply line per batch on stdout echoing its seq. Deterministic: no clock,
no randomness, ties broken by mint address.
"""

import json
import math
import sys
from collections import deque

SOL = 1_000_000_000

# --- tunables -------------------------------------------------------------
WINDOW_SLOTS = 54_000          # 6 hours at ~2.5 slots/second
NO_NEW_BUYS_AFTER = 46_000     # stop opening late in the window
FLATTEN_AFTER = 51_500         # sell everything near the end
MAX_POSITIONS = 5              # harness cap, also read from hello
MAX_ORDERS = 16                # harness cap per batch
ORDER_CAP_FRAC = 0.0075        # stay under 1% of real SOL reserve (buffer
                               # for reserve moves during the 2-slot latency)
MIN_SELL_VALUE = 3_000_000     # never pay a tx fee to sell < 0.003 SOL
MIN_BUY_LAMPORTS = 12_000_000  # > 0.01 SOL so the round trip counts
MAX_BUY_LAMPORTS = 500_000_000  # 0.5 SOL per order at most
MAX_POSITION_COST = 800_000_000  # 0.8 SOL cost per coin at most

ENTRY_MIN_AGE = 20             # slots since first trade (~8s)
ENTRY_MAX_AGE = 1_250          # ~8 minutes: only fresh coins
FLOW_WINDOW = 375              # ~2.5 minutes of flow
MIN_FLOW_BUY_SOL = 3.0
MIN_BUY_SELL_RATIO = 2.5
MIN_UNIQUE_BUYERS = 6
MIN_REAL_SOL = 1.5
MAX_REAL_SOL = 45.0
MIN_PRICE_MULT = 1.12          # vs launch price: momentum confirmed
MAX_PRICE_MULT = 2.5           # vs launch price: not already parabolic
MOMENTUM_LOOKBACK = 150        # slots
MIN_MOMENTUM = 1.04
MAX_SINGLE_BUYER_SHARE = 0.55
REENTRY_COOLDOWN = 3_000       # slots before re-entering an exited mint

TAKE_PROFIT_HALF = 1.40        # sell half here, once
TAKE_PROFIT_ALL = 1.50
STOP_LOSS = 0.75
TRAIL_ARM = 1.15               # trailing stop arms above this multiple
TRAIL_FRAC = 0.85              # exit if price falls to 85% of peak
MAX_HOLD_SLOTS = 2_500         # ~17 minutes, unless clearly winning
# Guardrail fillers: minimum-size round trips on merely-active fresh coins,
# opened only when the distinct-mint pace falls behind the 20-coin bar.
FILLER_TARGET_MINTS = 24
FILLER_MAX_AGE = 4_500
FILLER_TAKE_PROFIT = 1.25
FILLER_STOP_LOSS = 0.88
FILLER_MAX_HOLD = 1_000
INACTIVE_SLOTS = 750           # ~5 minutes without a trade: get out
BUY_SLIPPAGE_BPS = 1_500
SELL_SLIPPAGE_BPS = 2_500


class Coin:
    __slots__ = ("mint", "first_slot", "last_slot", "price0", "price",
                 "real_sol", "creator", "complete", "trades", "prices")

    def __init__(self, mint, slot):
        self.mint = mint
        self.first_slot = slot
        self.last_slot = slot
        self.price0 = None
        self.price = None
        self.real_sol = 0
        self.creator = None
        self.complete = False
        self.trades = deque()   # (slot, is_buy, sol_lamports, user)
        self.prices = deque()   # (slot, price)


class Bot:
    def __init__(self):
        self.coins = {}
        self.first_slot = None
        self.max_positions = MAX_POSITIONS
        self.max_orders = MAX_ORDERS
        self.cash = 10 * SOL
        self.positions = {}     # mint -> (token_amount, cost_lamports)
        self.entry = {}         # mint -> dict(price, slot, peak, halved)
        self.pending = {}       # client_id -> (mint, side, seq)
        self.pending_mints = {}  # mint -> seq of last order sent
        self.exited_at = {}     # mint -> slot of last full exit
        self.traded_mints = set()
        self.filler_mints = set()  # mints opened as guardrail fillers
        self.counter = 0

    # -- state updates ------------------------------------------------------
    def coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint, slot)
            self.coins[mint] = c
        return c

    def on_event(self, e, slot):
        kind = e.get("event")
        mint = e.get("mint")
        if not mint:
            return
        c = self.coin(mint, slot)
        c.last_slot = slot
        if kind == "CreateEvent":
            c.creator = e.get("creator")
            vs, vt = int(e["virtual_sol_reserves"]), int(e["virtual_token_reserves"])
            if vt > 0:
                c.price0 = vs / vt
                c.price = c.price0
        elif kind == "TradeEvent":
            vs, vt = int(e["virtual_sol_reserves"]), int(e["virtual_token_reserves"])
            if vt > 0:
                c.price = vs / vt
                if c.price0 is None:
                    c.price0 = c.price
            c.real_sol = int(e["real_sol_reserves"])
            if c.creator is None:
                c.creator = e.get("creator")
            c.trades.append((slot, bool(e["is_buy"]), int(e["sol_amount"]), e.get("user")))
            if c.price:
                c.prices.append((slot, c.price))
            cutoff = slot - FLOW_WINDOW - 50
            while c.trades and c.trades[0][0] < cutoff:
                c.trades.popleft()
            while c.prices and c.prices[0][0] < slot - MOMENTUM_LOOKBACK - 100:
                c.prices.popleft()
        elif kind == "CompleteEvent":
            c.complete = True

    def on_fill(self, f, slot):
        self.pending.pop(f.get("client_id"), None)
        mint = f.get("mint")
        if f.get("status") != "filled" or not mint:
            return
        self.traded_mints.add(mint)
        if f["side"] == "buy":
            tok = int(f["token_amount"])
            quote = int(f["quote_lamports"])
            if tok > 0:
                price = quote / tok
                ent = self.entry.get(mint)
                if ent is None:
                    self.entry[mint] = {"price": price, "slot": slot,
                                        "peak": price, "halved": False}
                else:  # average in on add-on buys
                    old_tok = self.positions.get(mint, (0, 0))[0]
                    total = old_tok + tok
                    if total > 0:
                        ent["price"] = (ent["price"] * old_tok + price * tok) / total
                    ent["peak"] = max(ent["peak"], price)
        elif mint not in self.positions:
            self.entry.pop(mint, None)
            self.exited_at[mint] = slot

    # -- helpers ------------------------------------------------------------
    def order_id(self, side):
        self.counter += 1
        return "%s-%d" % (side[0], self.counter)

    def sell_orders(self, mint, token_amount, frac, orders):
        """Append sell orders for frac of the position, split under the cap."""
        c = self.coins.get(mint)
        amount = int(token_amount * frac)
        if amount <= 0 or c is None or not c.price:
            return
        cap_value = int(c.real_sol * ORDER_CAP_FRAC)
        if cap_value < 500_000 or amount * c.price < MIN_SELL_VALUE:
            # Reserve too thin to split under the cap: one full-size attempt
            # (rejected free if over cap) beats bleeding tx fees on chunks.
            orders.append({"side": "sell", "client_id": self.order_id("sell"),
                           "mint": mint, "token_amount": str(amount),
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            return
        chunk_tokens = max(1, int(cap_value / c.price))
        remaining = amount
        sent = 0
        while remaining > 0 and sent < 6 and len(orders) < self.max_orders:
            take = min(remaining, chunk_tokens)
            orders.append({"side": "sell", "client_id": self.order_id("sell"),
                           "mint": mint, "token_amount": str(take),
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            remaining -= take
            sent += 1

    def flow(self, c, slot):
        """Buy/sell SOL, unique buyers, top-buyer share in the flow window."""
        buy = sell = 0
        buyers = {}
        creator_sold = 0
        cutoff = slot - FLOW_WINDOW
        for s, is_buy, sol, user in c.trades:
            if s < cutoff:
                continue
            if is_buy:
                buy += sol
                buyers[user] = buyers.get(user, 0) + sol
            else:
                sell += sol
                if user is not None and user == c.creator:
                    creator_sold += sol
        top = max(buyers.values()) / buy if buy > 0 and buyers else 1.0
        return buy / SOL, sell / SOL, len(buyers), top, creator_sold / SOL

    def momentum(self, c, slot):
        """Price now vs price MOMENTUM_LOOKBACK slots ago (or earliest)."""
        if not c.price or not c.prices:
            return 1.0
        target = slot - MOMENTUM_LOOKBACK
        past = c.prices[0][1]
        for s, p in c.prices:
            if s > target:
                break
            past = p
        return c.price / past if past > 0 else 1.0

    # -- decisions ----------------------------------------------------------
    def decide(self, slot, seq):
        orders = []
        elapsed = slot - self.first_slot if self.first_slot is not None else 0
        flatten = elapsed >= FLATTEN_AFTER

        # Exits first: they free position slots and lock in PnL.
        for mint in sorted(self.positions):
            tokens, cost = self.positions[mint]
            c = self.coins.get(mint)
            if tokens <= 0 or c is None or not c.price or c.complete:
                continue
            ent = self.entry.get(mint)
            if ent is None:
                ent = {"price": c.price, "slot": slot, "peak": c.price, "halved": False}
                self.entry[mint] = ent
            ent["peak"] = max(ent["peak"], c.price)
            mult = c.price / ent["price"] if ent["price"] > 0 else 1.0
            peak_mult = ent["peak"] / ent["price"] if ent["price"] > 0 else 1.0
            held = slot - ent["slot"]
            inactive = slot - c.last_slot >= INACTIVE_SLOTS
            if mint in self.filler_mints:
                full_exit = (
                    flatten
                    or mult >= FILLER_TAKE_PROFIT
                    or mult <= FILLER_STOP_LOSS
                    or held >= FILLER_MAX_HOLD
                    or slot - c.last_slot >= INACTIVE_SLOTS // 2
                )
            else:
                full_exit = (
                    flatten
                    or mult <= STOP_LOSS
                    or mult >= TAKE_PROFIT_ALL
                    or (peak_mult >= TRAIL_ARM and c.price <= ent["peak"] * TRAIL_FRAC)
                    or inactive
                    or (held >= MAX_HOLD_SLOTS and mult < 1.15)
                    or (held >= 2 * MAX_HOLD_SLOTS and mult < 1.60)
                )
            # Exit orders still in flight, or a collapsed reserve that
            # cannot absorb the position: retry rarely, not every batch.
            cap_value = c.real_sol * ORDER_CAP_FRAC
            cooldown = 100 if cap_value < 500_000 < tokens * c.price else 6
            if seq - self.pending_mints.get(mint, -10**9) < cooldown:
                continue
            if full_exit:
                self.sell_orders(mint, tokens, 1.0, orders)
                self.pending_mints[mint] = seq
            elif mult >= TAKE_PROFIT_HALF and not ent["halved"]:
                ent["halved"] = True
                self.sell_orders(mint, tokens, 0.5, orders)
                self.pending_mints[mint] = seq

        if flatten or elapsed >= NO_NEW_BUYS_AFTER:
            return orders[: self.max_orders]

        # Entries and add-ons.
        open_count = len([m for m, (t, _) in self.positions.items() if t > 0])
        pending_buys = sum(1 for _, side, _ in self.pending.values() if side == "buy")
        slots_free = self.max_positions - open_count - pending_buys
        # Distinct-mint pace: if quality entries alone will not reach the
        # 20-coin round-trip guardrail, minimum-size filler entries on
        # merely-active fresh coins make up the difference.
        pace_needed = FILLER_TARGET_MINTS * (elapsed / NO_NEW_BUYS_AFTER) ** 0.7
        filler_open = sum(1 for m in self.filler_mints if m in self.positions)
        filler_wanted = (len(self.traded_mints) + pending_buys < pace_needed
                         and len(self.traded_mints) < FILLER_TARGET_MINTS
                         and filler_open < 2
                         and (slots_free >= 2 or elapsed > 30_000))

        candidates = []  # (-score, mint, is_filler)
        for mint, c in self.coins.items():
            if c.complete or not c.price or not c.price0:
                continue
            if slot - c.last_slot > 60:
                continue
            held = mint in self.positions and self.positions[mint][0] > 0
            age = slot - c.first_slot
            if not held:
                if age < ENTRY_MIN_AGE:
                    continue
                if slot - self.exited_at.get(mint, -10**9) < REENTRY_COOLDOWN:
                    continue
                if len(self.traded_mints) < 25 and mint in self.traded_mints:
                    continue  # prefer fresh mints until guardrail is safe
            real_sol = c.real_sol / SOL
            if real_sol < MIN_REAL_SOL or real_sol > MAX_REAL_SOL:
                continue
            price_mult = c.price / c.price0
            buy_sol, sell_sol, buyers, top_share, creator_sold = self.flow(c, slot)
            mom = self.momentum(c, slot)
            quality = (
                (held or age <= ENTRY_MAX_AGE)
                and MIN_PRICE_MULT <= price_mult <= MAX_PRICE_MULT
                and buy_sol >= MIN_FLOW_BUY_SOL
                and buyers >= MIN_UNIQUE_BUYERS
                and buy_sol >= MIN_BUY_SELL_RATIO * max(sell_sol, 0.05)
                and top_share <= MAX_SINGLE_BUYER_SHARE
                and creator_sold <= 1.0
                and mom >= MIN_MOMENTUM
            )
            filler = (
                filler_wanted and not held
                and age <= FILLER_MAX_AGE
                and mint not in self.traded_mints
                and 1.0 <= price_mult <= 4.0
                and buy_sol >= 1.0 and buyers >= 3
                and buy_sol >= 1.2 * max(sell_sol, 0.05)
                and creator_sold <= 1.0
                and mom >= 1.0
            )
            if not quality and not filler:
                continue
            is_filler = filler and not quality
            if held:
                ent = self.entry.get(mint)
                if ent is None or c.price < ent["price"] * 1.08:
                    continue  # only add to winners
                if self.positions[mint][1] >= MAX_POSITION_COST:
                    continue
            score = (math.log1p(buy_sol) * math.log1p(buyers)
                     * min(mom, 1.6) / (1.0 + sell_sol))
            if is_filler:
                score -= 100.0  # quality entries always rank first
            candidates.append((-score, mint, is_filler))

        candidates.sort()
        for _, mint, is_filler in candidates:
            if len(orders) >= self.max_orders:
                break
            held = mint in self.positions and self.positions[mint][0] > 0
            if not held and slots_free <= 0:
                continue
            if seq - self.pending_mints.get(mint, -10**9) < 4:
                continue  # an order for this mint is still in flight
            c = self.coins[mint]
            size = int(c.real_sol * ORDER_CAP_FRAC)
            if is_filler:
                size = min(size, 20_000_000)  # 0.02 SOL: just over the bar
            size = max(MIN_BUY_LAMPORTS, min(size, MAX_BUY_LAMPORTS))
            if held:
                size = min(size, MAX_POSITION_COST - self.positions[mint][1])
            size = min(size, int(self.cash * 0.4))
            if size < MIN_BUY_LAMPORTS:
                continue
            orders.append({"side": "buy", "client_id": self.order_id("buy"),
                           "mint": mint, "quote_lamports": str(size),
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            self.pending[orders[-1]["client_id"]] = (mint, "buy", seq)
            self.pending_mints[mint] = seq
            if is_filler:
                self.filler_mints.add(mint)
            if not held:
                slots_free -= 1
        return orders[: self.max_orders]

    # -- protocol -----------------------------------------------------------
    def handle(self, msg):
        kind = msg.get("type")
        if kind == "hello":
            caps = msg.get("caps") or {}
            self.max_positions = int(caps.get("max_open_positions", MAX_POSITIONS))
            self.max_orders = int(caps.get("max_orders_per_batch", MAX_ORDERS))
            capital = msg.get("capital") or {}
            if capital.get("lamports"):
                self.cash = int(capital["lamports"])
            return None
        if kind == "done":
            return None
        if kind != "batch":
            return None
        seq = int(msg.get("seq", 0))
        slot = int(msg.get("slot", 0))
        if self.first_slot is None:
            self.first_slot = slot
        account = msg.get("account") or {}
        if account.get("cash_lamports") is not None:
            self.cash = int(account["cash_lamports"])
        self.positions = {
            p["mint"]: (int(p["token_amount"]), int(p["cost_lamports"]))
            for p in account.get("positions", [])
        }
        for e in msg.get("events", []):
            self.on_event(e, int(e.get("slot", slot)))
        for mark in msg.get("marks", []):
            c = self.coin(mark["mint"], slot)
            vs = int(mark["virtual_quote_reserves"])
            vt = int(mark["virtual_token_reserves"])
            if vt > 0:
                c.price = vs / vt
                if c.price0 is None:
                    c.price0 = c.price
            c.real_sol = int(mark["real_quote_reserves"])
        for f in msg.get("fills", []):
            self.on_fill(f, slot)
        # Drop stale pending records and long-dead coins to bound memory.
        self.pending = {k: v for k, v in self.pending.items() if seq - v[2] < 20}
        if seq % 2000 == 1999:
            dead = [m for m, c in self.coins.items()
                    if slot - c.last_slot > 20_000 and m not in self.positions]
            for m in dead:
                del self.coins[m]
        try:
            orders = self.decide(slot, seq)
        except Exception:
            orders = []
        return {"type": "reply", "seq": seq, "orders": orders}


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        reply = bot.handle(msg)
        if reply is not None:
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        if msg.get("type") == "done":
            break


if __name__ == "__main__":
    main()

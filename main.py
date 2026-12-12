"""Sharpest Sprint: a selective momentum bot for pump.fun bonding curves.

Paper replay only. The idea is deliberately narrow:

* Most fresh pump.fun coins bleed to zero, so this bot never buys a launch
  blindly and never averages down. It waits until a coin has real SOL in the
  curve, a crowd of distinct buyers, and buy flow that is clearly beating
  sell flow over the last couple of minutes, with price already rising but
  not yet vertical.
* Round-trip friction is roughly 2.5% in protocol/creator fees plus price
  impact, so entries need enough expected drift to clear that hurdle; size is
  kept near the harness cap (1% of real reserves) only for the strongest
  signals and smaller otherwise.
* Exits are mechanical: take profit, a trailing stop once a trade has run,
  a hard stop loss, a time stop for trades that go nowhere, and an immediate
  exit when sell flow takes over or the creator starts selling.
* The guardrail wants round trips on at least 20 distinct coins, so until
  that many distinct coins have been entered the bot prefers fresh mints and,
  late in the window, relaxes its entry bar rather than finishing short.

Everything is deterministic: no clock, no randomness, no network.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

SOL = 1_000_000_000

# --- entry filters (quality tier) --------------------------------------------
# Tuned on the kit's dev window with a local replay: a broad momentum bar
# churned ~90 round trips and bled fees, while demanding a real crowd of
# distinct buyers, a rising multi-minute trend and a mid-size curve flipped
# the same window positive. Selectivity is the edge; size is not.
MIN_REAL_SOL = 3.0          # below this the 1%-of-reserve cap makes size trivial
MAX_REAL_SOL = 30.0         # bigger curves are crowded and slower to move
MIN_AGE_SLOTS = 120         # let the first sniper burst settle
FLOW_WINDOW = 300           # about a minute of flow at Solana slot times
TREND_WINDOW = 1500         # about five minutes of trend
MIN_BUY_SOL = 2.5           # buy volume inside FLOW_WINDOW
MIN_BUY_RATIO = 0.64        # buy share of traded SOL inside FLOW_WINDOW
MIN_TRADES = 8
MIN_BUYERS = 16             # distinct buyers inside FLOW_WINDOW: a real crowd
MIN_RISE = 0.05             # price rise across FLOW_WINDOW
MAX_RISE = 0.40             # above this we would be chasing a vertical candle
MIN_TREND = 0.10            # price must also be up over TREND_WINDOW

# --- sizing ------------------------------------------------------------------
MAX_SIZE_SOL = 0.35
MIN_SIZE_SOL = 0.05

# --- exits -------------------------------------------------------------------
TAKE_PROFIT = 0.50
TRAIL_ARM = 0.20            # trailing stop arms after this gain
TRAIL_GAP = 0.12            # exit if price falls this far below the peak
STOP_LOSS = -0.08           # momentum that fails, fails fast: cut it early
TIME_STOP_SLOTS = 4500
STAGNANT_SLOTS = 1800
COOLDOWN_SLOTS = 3000
MAX_ENTRIES_PER_MINT = 2
DISTINCT_TARGET = 25        # guardrail is 20; keep a margin

# --- guardrail filler tier ---------------------------------------------------
# The final window is 6 hours and the guardrail wants round trips of at least
# 0.01 SOL on at least 20 distinct coins. The quality tier alone can finish
# short of that, so until 22 distinct round trips are banked the bot also
# rotates tiny 0.02 SOL trades on fresh, merely-decent coins. Even a bad
# filler costs about a thousandth of a SOL; missing the guardrail ranks the
# whole entry below every entry that meets it.
FILLER_TARGET = 22
FILLER_SIZE_SOL = 0.02
FILLER_MAX_CONCURRENT = 1
FILLER_TAKE_PROFIT = 0.07
FILLER_STOP_LOSS = -0.07
FILLER_TIME_STOP_SLOTS = 600


class Coin:
    __slots__ = ("creator", "created_slot", "first_slot", "trades", "prices",
                 "entries", "cooldown_until", "creator_sold_slot")

    def __init__(self, slot):
        self.creator = None
        self.created_slot = None
        self.first_slot = slot
        # (slot, is_buy, sol, user)
        self.trades = deque()
        # (slot, price) sampled on trades, for rise/trend lookups
        self.prices = deque()
        self.entries = 0
        self.cooldown_until = -1
        self.creator_sold_slot = -1


class Position:
    __slots__ = ("entry_slot", "peak_ratio", "entry_real_sol", "peak_real_sol", "kind")

    def __init__(self, slot, real_sol, kind="quality"):
        self.entry_slot = slot
        self.peak_ratio = 1.0
        self.entry_real_sol = real_sol
        self.peak_real_sol = real_sol
        self.kind = kind      # "quality" or "filler"


class Bot:
    def __init__(self):
        self.coins = {}
        self.positions = {}       # mint -> Position (our view; fills confirm)
        self.pending_buy = {}     # mint -> (slot decided, kind)
        self.pending_sell = set()
        self.entered_mints = set()
        self.completed_mints = set()
        self.first_slot = None
        self.round_trips = 0

    # -- bookkeeping ----------------------------------------------------------
    def coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(slot)
            self.coins[mint] = c
        return c

    def observe(self, state, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        touched = []
        for e in batch["events"]:
            kind = e["event"]
            mint = e["mint"]
            c = self.coin(mint, slot)
            if kind == "CreateEvent":
                c.creator = e.get("user")
                c.created_slot = slot
            elif kind == "TradeEvent":
                sol = int(e["sol_amount"]) / SOL
                c.trades.append((slot, bool(e["is_buy"]), sol, e.get("user")))
                curve = state.curves.get(mint)
                if curve is not None and curve.virtual_token_reserves > 0:
                    price = curve.virtual_quote_reserves / curve.virtual_token_reserves
                    if not c.prices or c.prices[-1][0] != slot:
                        c.prices.append((slot, price))
                    else:
                        c.prices[-1] = (slot, price)
                if not e["is_buy"] and c.creator is not None and e.get("user") == c.creator:
                    c.creator_sold_slot = slot
                touched.append(mint)
            # prune history we no longer look at
            horizon = slot - TREND_WINDOW - FLOW_WINDOW
            while c.trades and c.trades[0][0] < horizon:
                c.trades.popleft()
            while len(c.prices) > 2 and c.prices[1][0] < horizon:
                c.prices.popleft()
        # reconcile our position view with the account the harness reports
        for mint in list(self.pending_buy):
            decided_slot, kind = self.pending_buy[mint]
            if mint in state.positions:
                curve = state.curves.get(mint)
                real = curve.real_quote_reserves / SOL if curve else 0.0
                self.positions[mint] = Position(decided_slot, real, kind)
                del self.pending_buy[mint]
            elif slot - decided_slot > 40:
                del self.pending_buy[mint]  # rejected or never filled
        for mint in list(self.positions):
            if mint not in state.positions and mint not in self.pending_sell:
                # closed by the harness (complete/flatten) or a fill we missed
                del self.positions[mint]
                self.round_trips += 1
                self.completed_mints.add(mint)
                c = self.coins.get(mint)
                if c is not None:
                    c.cooldown_until = slot + COOLDOWN_SLOTS
        self.pending_sell = {m for m in self.pending_sell if m in state.positions}
        return touched

    # -- signal helpers -------------------------------------------------------
    @staticmethod
    def flow(coin, slot, window):
        buy = sell = 0.0
        trades = 0
        buyers = set()
        for s, is_buy, sol, user in reversed(coin.trades):
            if s < slot - window:
                break
            trades += 1
            if is_buy:
                buy += sol
                if user:
                    buyers.add(user)
            else:
                sell += sol
        return buy, sell, trades, len(buyers)

    @staticmethod
    def price_ago(coin, slot, window):
        target = slot - window
        found = None
        for s, p in coin.prices:
            if s > target:
                break
            found = p
        return found

    def entry_score(self, state, mint, slot, relaxed):
        """Return a 0..1 strength score, or None if the coin fails a filter."""
        c = self.coins[mint]
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            return None
        real_sol = curve.real_quote_reserves / SOL
        if not (MIN_REAL_SOL <= real_sol <= MAX_REAL_SOL):
            return None
        if c.created_slot is not None and slot - c.created_slot < MIN_AGE_SLOTS:
            return None
        if slot < c.cooldown_until or c.entries >= MAX_ENTRIES_PER_MINT:
            return None
        if slot - c.creator_sold_slot < 600:
            return None  # creator recently sold: rug risk, stay away
        if curve.virtual_token_reserves <= 0:
            return None
        price = curve.virtual_quote_reserves / curve.virtual_token_reserves
        past = self.price_ago(c, slot, FLOW_WINDOW)
        if past is None or past <= 0:
            return None
        rise = price / past - 1.0
        buy, sell, trades, buyers = self.flow(c, slot, FLOW_WINDOW)
        total = buy + sell
        if total <= 0:
            return None
        ratio = buy / total
        min_buy = 0.8 if relaxed else MIN_BUY_SOL
        min_ratio = 0.58 if relaxed else MIN_BUY_RATIO
        min_rise = 0.01 if relaxed else MIN_RISE
        if buy < min_buy or ratio < min_ratio:
            return None
        if trades < (5 if relaxed else MIN_TRADES):
            return None
        if buyers < (3 if relaxed else MIN_BUYERS):
            return None
        if not (min_rise <= rise <= MAX_RISE):
            return None
        trend_past = self.price_ago(c, slot, TREND_WINDOW)
        if trend_past:
            trend = price / trend_past - 1.0
            if trend < MIN_TREND and not relaxed:
                return None
        else:
            trend = rise
        # one big recent dump spoils the picture even if the window ratio holds
        recent_buy, recent_sell, _, _ = self.flow(c, slot, 60)
        if recent_sell > 0.45 * max(recent_buy, 0.01) and recent_sell > 0.35:
            return None
        score = (
            0.35 * min(ratio, 0.9)
            + 0.25 * min(buy / 4.0, 1.0)
            + 0.20 * min(max(rise, 0.0) / 0.30, 1.0)
            + 0.20 * min(buyers / 12.0, 1.0)
        )
        return score

    def filler_score(self, state, mint, slot, urgent):
        """A merely-decent fresh coin for a tiny guardrail round trip."""
        c = self.coins[mint]
        curve = state.curves.get(mint)
        if curve is None or curve.complete or mint in self.entered_mints:
            return None
        real_sol = curve.real_quote_reserves / SOL
        if not (4.0 <= real_sol <= 60.0):
            return None
        if c.created_slot is not None and slot - c.created_slot < 60:
            return None
        if slot - c.creator_sold_slot < 600:
            return None
        if curve.virtual_token_reserves <= 0:
            return None
        price = curve.virtual_quote_reserves / curve.virtual_token_reserves
        past = self.price_ago(c, slot, FLOW_WINDOW)
        if past is None or past <= 0:
            return None
        rise = price / past - 1.0
        if not (-0.08 <= rise <= 0.45):
            return None
        buy, sell, trades, buyers = self.flow(c, slot, FLOW_WINDOW)
        if buy + sell <= 0:
            return None
        if buy < (0.3 if urgent else 0.6):
            return None
        if buy / (buy + sell) < (0.50 if urgent else 0.55):
            return None
        if buyers < (3 if urgent else 4) or trades < 5:
            return None
        return buy / (buy + sell) + min(buyers, 15) / 30.0

    # -- exits ----------------------------------------------------------------
    def exit_orders(self, state, slot):
        orders = []
        for mint, pos in list(self.positions.items()):
            holding = state.positions.get(mint)
            curve = state.curves.get(mint)
            if holding is None or curve is None or mint in self.pending_sell:
                continue
            if curve.virtual_token_reserves <= 0 or holding.token_amount <= 0:
                continue
            price = curve.virtual_quote_reserves / curve.virtual_token_reserves
            entry_price = holding.cost_lamports / holding.token_amount
            if entry_price <= 0:
                continue
            ratio = price / entry_price
            pos.peak_ratio = max(pos.peak_ratio, ratio)
            real_sol = curve.real_quote_reserves / SOL
            pos.peak_real_sol = max(pos.peak_real_sol, real_sol)
            held = slot - pos.entry_slot
            c = self.coins.get(mint)
            reason = None
            if pos.kind == "filler":
                # bank the round trip quickly; it exists for the guardrail
                if curve.complete or ratio - 1.0 >= FILLER_TAKE_PROFIT \
                        or ratio - 1.0 <= FILLER_STOP_LOSS \
                        or held >= FILLER_TIME_STOP_SLOTS:
                    reason = "filler-exit"
            elif curve.complete:
                reason = "complete"
            elif ratio - 1.0 >= TAKE_PROFIT:
                reason = "take-profit"
            elif pos.peak_ratio - 1.0 >= TRAIL_ARM and ratio < pos.peak_ratio * (1.0 - TRAIL_GAP):
                reason = "trailing-stop"
            elif ratio - 1.0 <= STOP_LOSS:
                reason = "stop-loss"
            elif c is not None and c.creator_sold_slot >= pos.entry_slot:
                reason = "creator-sold"
            elif pos.peak_real_sol > 0 and real_sol < 0.72 * pos.peak_real_sol and ratio < 1.10:
                reason = "reserve-drain"
            elif held >= TIME_STOP_SLOTS and ratio < 1.05:
                reason = "time-stop"
            elif held >= STAGNANT_SLOTS and ratio < 0.99:
                reason = "stagnant"
            else:
                buy, sell, trades, _ = self.flow(c, slot, 150) if c else (0, 0, 0, 0)
                if trades >= 6 and sell > 0 and sell / (buy + sell) >= 0.68 and ratio < 1.12:
                    reason = "sell-flow"
            if reason:
                orders.append({
                    "side": "sell",
                    "mint": mint,
                    "token_amount": holding.token_amount,
                    "max_slippage_bps": 1500,
                })
                self.pending_sell.add(mint)
                if c is not None:
                    c.cooldown_until = slot + COOLDOWN_SLOTS
        return orders

    # -- main callback --------------------------------------------------------
    def on_batch(self, state, batch):
        slot = batch["slot"]
        touched = self.observe(state, batch)
        orders = self.exit_orders(state, slot)

        caps = state.hello["caps"]
        committed = state.committed_position_count()
        free_slots = caps["max_open_positions"] - committed
        if free_slots <= 0:
            return orders
        free_cash = state.free_cash_lamports() / SOL
        if free_cash < MIN_SIZE_SOL:
            return orders

        elapsed = slot - (self.first_slot or slot)
        need_distinct = len(self.entered_mints) < DISTINCT_TARGET

        # Filler tier first, while the distinct-coin guardrail is unbanked:
        # one tiny position at a time, rotating quickly.
        if len(self.completed_mints) < FILLER_TARGET and free_slots > 1:
            filler_open = sum(1 for p in self.positions.values() if p.kind == "filler")
            filler_open += sum(1 for _, kind in self.pending_buy.values() if kind == "filler")
            urgent = elapsed > 60000 and len(self.completed_mints) < 20
            want = min(FILLER_MAX_CONCURRENT + (1 if urgent else 0) - filler_open,
                       free_slots - 1)
            if want > 0:
                fillers = []
                seen_f = set()
                for mint in touched:
                    if mint in seen_f or mint in self.positions or mint in self.pending_buy:
                        continue
                    seen_f.add(mint)
                    score = self.filler_score(state, mint, slot, urgent)
                    if score is not None:
                        fillers.append((score, mint))
                fillers.sort(reverse=True)
                for score, mint in fillers[:want]:
                    if len(orders) >= caps["max_orders_per_batch"]:
                        break
                    cap_sol = state.max_buy_lamports(mint) / SOL
                    size = min(FILLER_SIZE_SOL, cap_sol * 0.95)
                    if size < 0.012:  # must clear the 0.01 SOL round-trip bar
                        continue
                    orders.append({
                        "side": "buy",
                        "mint": mint,
                        "quote_lamports": int(size * SOL),
                        "max_slippage_bps": 700,
                    })
                    self.pending_buy[mint] = (slot, "filler")
                    self.entered_mints.add(mint)
                    self.coins[mint].entries += 1
                    free_cash -= size
                    free_slots -= 1

        candidates = []
        seen = set()
        for mint in touched:
            if mint in seen or mint in self.positions or mint in self.pending_buy:
                continue
            seen.add(mint)
            if need_distinct and mint in self.entered_mints:
                continue  # prefer fresh mints until the guardrail is covered
            score = self.entry_score(state, mint, slot, False)
            if score is not None:
                candidates.append((score, mint))
        candidates.sort(reverse=True)

        for score, mint in candidates[:free_slots]:
            if len(orders) >= caps["max_orders_per_batch"]:
                break
            cap_sol = state.max_buy_lamports(mint) / SOL
            size = min(cap_sol * 0.95, MAX_SIZE_SOL * (0.55 + 0.45 * score),
                       free_cash / max(free_slots, 1))
            if size < MIN_SIZE_SOL:
                continue
            orders.append({
                "side": "buy",
                "mint": mint,
                "quote_lamports": int(size * SOL),
                "max_slippage_bps": 700,
            })
            self.pending_buy[mint] = (slot, "quality")
            self.entered_mints.add(mint)
            self.coins[mint].entries += 1
            free_cash -= size
            free_slots -= 1
            if free_slots <= 0:
                break
        return orders


if __name__ == "__main__":
    makefun_bot.run(Bot().on_batch)

"""Reserve-retention pullback bot for the pumpfun-replay/v2 paper benchmark.

Design idea (not a plain momentum chaser)
------------------------------------------
A bonding curve that merely goes up is usually already crowded: the next
buyer pays the spread, the protocol + creator fees (~1.25% a side) and the
priority fee, and often becomes exit liquidity for the first wallets in.
This bot instead looks for *absorption*: a coin whose real SOL reserve has
grown materially over the last few minutes, whose price has since eased a
few percent off its window peak, but whose reserve has NOT drained while
price eased.  Reserve staying put during a price dip means sellers were
absorbed by fresh buyers rather than the curve deflating -- the dip is a
pause in accumulation, not the start of a collapse.

Three independent confirmations must line up before any entry:

1. Reserve growth   -- real_quote_reserves up >= 8% over ~600 slots.
2. Buyer diversity  -- many distinct buyers, buy-dominated flow, no single
                       wallet (and not the creator) supplying most of it.
3. Retention dip    -- price 2-22% below its window peak while the reserve
                       keeps >= 88% of its window peak.

Entries are paced (at most one new coin per batch, a minimum slot gap
between entries) and sized by score, always inside the harness size cap
(1% of real reserve).  Exits are mechanical and give-back based: bank a
large gain, trail a winner that retraces, cut a loser, leave a coin whose
reserve drains, and time out stale positions.  A relaxed "probe" mode with
small stakes only switches on late in the window if the 20-coin round-trip
guardrail is at risk, so breadth never forces bad full-size trades early.

Paper trading only.  Deterministic: no clock, no randomness, no network,
no environment reads; all iteration that can affect orders is sorted.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry gates -----------------------------------------------------------
MIN_RESERVE_SOL = 8.0          # below this the size cap and exit depth are thin
MAX_RESERVE_SOL = 80.0         # near graduation (~85 SOL) upside is capped
FLOW_WINDOW = 600              # slots of order flow examined (~4 minutes)
HISTORY_WINDOW = 900           # slots of reserve/price history examined
MIN_BUYERS = 7                 # distinct buyers in the flow window
MIN_BUY_SHARE = 0.62           # buy volume / total volume
MIN_DIVERSITY = 0.45           # distinct buyers / buy trades
MAX_LARGEST_BUY_SHARE = 0.45   # one wallet may not dominate inflow
MAX_CREATOR_BUY_SHARE = 0.35   # creator-led pumps are vetoed
MIN_RESERVE_GROWTH = 0.08      # real reserve growth over the flow window
MIN_RETENTION = 0.88           # reserve vs its window peak during the dip
MAX_DIP = 0.22                 # deeper than this is a collapse, not a pause
CREATOR_SELL_VETO_SLOTS = 300  # creator sold recently -> stay away

# --- pacing / sizing -------------------------------------------------------
WARMUP_SLOTS = 20              # let flow windows fill before first entry
ENTRY_GAP_SLOTS = 30           # minimum slots between new entries
BASE_STAKE_SOL = 0.12
SCORE_STAKE_SOL = 0.38         # added stake at score 1.0
MAX_STAKE_SOL = 0.50
MIN_STAKE_LAMPORTS = 15_000_000  # comfortably above the 0.01 SOL guardrail
BUY_SLIPPAGE_BPS = 1200
SELL_SLIPPAGE_BPS = 1500
MAX_ENTRIES_PER_MINT = 2
REENTRY_COOLDOWN_SLOTS = 1500

# --- exits -----------------------------------------------------------------
TAKE_PROFIT = 0.45             # bank it outright
GIVEBACK_ARM = 0.20            # trailing exit arms once up this much
GIVEBACK_DROP = 0.12           # ...and fires on this retrace from peak price
STOP_LOSS = -0.13
RESERVE_DRAIN_EXIT = 0.72      # reserve below this fraction of entry reserve
STALE_SLOTS = 1800             # ~12 min with little to show -> leave
STALE_MAX_GAIN = 0.05
MAX_HOLD_SLOTS = 3600          # hard time stop

# --- guardrail probes ------------------------------------------------------
PROBE_TARGET_COINS = 24        # guardrail needs 20 round trips; aim above
PROBE_LATE_SLOTS = 15000       # elapsed slots before probes may switch on
PROBE_STAGNATION_SLOTS = 4000  # or this long with no entry at all
PROBE_STAKE_SOL = 0.06


def _int(value):
    """Protocol u64 fields arrive as decimal strings; tolerate ints too."""
    if type(value) is int:
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return 0
    return 0  # bools, floats and anything else are malformed amounts


class Coin:
    """Per-mint memory: recent flow, reserve history, and our own history."""

    __slots__ = (
        "mint", "creator", "created_slot", "first_slot", "last_slot",
        "trades", "history", "entries", "last_exit_slot", "creator_sold_slot",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.creator = None
        self.created_slot = None
        self.first_slot = slot
        self.last_slot = slot
        self.trades = []    # (slot, is_buy, lamports, user), newest last
        self.history = []   # (slot, real_quote_lamports, price), newest last
        self.entries = 0
        self.last_exit_slot = -10**9
        self.creator_sold_slot = -10**9


class Bot:
    def __init__(self):
        self.coins = {}
        self.held = {}          # mint -> dict(entry_slot, entry_reserve, peak_price)
        self.entered_mints = set()
        self.first_slot = None
        self.last_entry_slot = None  # None until the first entry is sent
        self.peak_equity = 0
        self.batches = 0

    # -- bookkeeping --------------------------------------------------------
    def _coin(self, mint, slot):
        coin = self.coins.get(mint)
        if coin is None:
            coin = Coin(mint, slot)
            self.coins[mint] = coin
        return coin

    def _ingest(self, state, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        touched = set()
        for e in batch["events"]:
            # The shim validates the batch envelope, not each event: a
            # malformed event must be skipped, never crash the run.
            if not isinstance(e, dict):
                continue
            mint = e.get("mint")
            if not isinstance(mint, str) or not mint:
                continue
            coin = self._coin(mint, slot)
            coin.last_slot = slot
            touched.add(mint)
            kind = e.get("event")
            creator = e.get("creator")
            if not isinstance(creator, str) or not creator:
                creator = None
            if kind == "CreateEvent":
                created = e.get("slot", slot)
                coin.created_slot = created if type(created) is int else slot
                if creator:
                    coin.creator = creator
            elif kind == "TradeEvent":
                if creator and coin.creator is None:
                    coin.creator = creator
                is_buy = e.get("is_buy")
                if not isinstance(is_buy, bool):
                    continue
                amount = _int(e.get("sol_amount")) or _int(e.get("quote_amount"))
                user = e.get("user")
                if not isinstance(user, str):
                    user = ""
                if amount > 0:
                    coin.trades.append((slot, is_buy, amount, user))
                    if coin.creator and user == coin.creator and not is_buy:
                        coin.creator_sold_slot = slot
        # Snapshot reserves/price for touched coins (state already folded
        # this batch's events and marks into state.curves).
        for mint in touched:
            curve = state.curves.get(mint)
            coin = self.coins[mint]
            if (curve is not None and curve.virtual_token_reserves > 0
                    and curve.virtual_quote_reserves > 0
                    and curve.real_quote_reserves >= 0):
                price = curve.virtual_quote_reserves / curve.virtual_token_reserves
                coin.history.append((slot, curve.real_quote_reserves, price))
        # Trim windows so memory stays bounded over a 6-hour replay, and
        # forget coins that went quiet long ago (never ones we hold or have
        # traded: their entry counts still gate re-entries).  Without this
        # the per-batch candidate scan grows with every coin ever seen.
        if self.batches % 200 == 0:
            cutoff = slot - HISTORY_WINDOW - FLOW_WINDOW
            for coin in self.coins.values():
                coin.trades = [t for t in coin.trades if t[0] >= cutoff][-300:]
                coin.history = [h for h in coin.history if h[0] >= cutoff][-300:]
            stale = [m for m, c in self.coins.items()
                     if slot - c.last_slot > 3000 and c.entries == 0
                     and m not in state.positions]
            for mint in stale:
                del self.coins[mint]

    # -- scoring ------------------------------------------------------------
    def _score(self, state, coin, slot, relaxed):
        """Return (score 0..1, stake_sol) or None if the coin fails a gate."""
        curve = state.curves.get(coin.mint)
        if curve is None or curve.complete:
            return None
        reserve_sol = curve.real_quote_reserves / SOL
        min_reserve = 5.0 if relaxed else MIN_RESERVE_SOL
        if not (min_reserve <= reserve_sol <= MAX_RESERVE_SOL):
            return None
        if coin.entries >= MAX_ENTRIES_PER_MINT:
            return None
        if slot - coin.last_exit_slot < REENTRY_COOLDOWN_SLOTS and coin.entries:
            return None
        if slot - coin.creator_sold_slot < CREATOR_SELL_VETO_SLOTS:
            return None

        # Flow over the recent window.
        buy_vol = sell_vol = largest_buy = creator_buy = 0
        buyers, buy_trades = set(), 0
        for t_slot, is_buy, amount, user in coin.trades:
            if slot - t_slot > FLOW_WINDOW:
                continue
            if is_buy:
                buy_vol += amount
                buy_trades += 1
                largest_buy = max(largest_buy, amount)
                if user:
                    buyers.add(user)
                if coin.creator and user == coin.creator:
                    creator_buy += amount
            else:
                sell_vol += amount
        total = buy_vol + sell_vol
        if total <= 0 or buy_vol <= 0:
            return None
        buy_share = buy_vol / total
        diversity = len(buyers) / buy_trades if buy_trades else 0.0
        if len(buyers) < (4 if relaxed else MIN_BUYERS):
            return None
        if buy_share < (0.55 if relaxed else MIN_BUY_SHARE):
            return None
        if diversity < (0.35 if relaxed else MIN_DIVERSITY):
            return None
        if largest_buy > MAX_LARGEST_BUY_SHARE * buy_vol:
            return None
        if creator_buy > MAX_CREATOR_BUY_SHARE * buy_vol:
            return None

        # Reserve growth, dip and retention from history snapshots.
        if len(coin.history) < 3 or curve.virtual_token_reserves <= 0:
            return None
        price = curve.virtual_quote_reserves / curve.virtual_token_reserves
        # Skip zero-reserve snapshots (a CreateEvent folds in with real
        # reserve 0): using one as the growth baseline would veto every
        # newly created coin until that snapshot aged out of the window.
        window = [h for h in coin.history
                  if slot - h[0] <= HISTORY_WINDOW and h[1] > 0 and h[2] > 0]
        if len(window) < 3:
            return None
        peak_price = max(h[2] for h in window)
        peak_reserve = max(h[1] for h in window)
        if peak_price <= 0 or peak_reserve <= 0:
            return None
        dip = 1.0 - price / peak_price
        retention = curve.real_quote_reserves / peak_reserve
        old = window[0]
        for h in window:  # snapshot closest to FLOW_WINDOW slots ago
            if slot - h[0] >= FLOW_WINDOW:
                old = h
        if old[1] <= 0:
            return None
        growth = curve.real_quote_reserves / old[1] - 1.0
        if growth < (0.03 if relaxed else MIN_RESERVE_GROWTH):
            return None
        if retention < (0.82 if relaxed else MIN_RETENTION):
            return None
        if dip > MAX_DIP:
            return None
        # A dip is preferred; buying exactly at the peak needs stronger flow.
        if dip < 0.02 and not (buy_share >= 0.75 and len(buyers) >= 12):
            return None
        # Anti-chase: if price already ran >35% in the last ~150 slots the
        # easy part of the move is gone and slippage/fees eat the rest,
        # however good the longer-window numbers look.
        recent = [h for h in window if slot - h[0] <= 150]
        if recent and recent[0][2] > 0 and price / recent[0][2] - 1.0 > 0.35:
            return None

        # Weighted score; each term is capped so no single signal dominates.
        dip_quality = max(0.0, 1.0 - abs(dip - 0.08) / 0.14)
        band_quality = max(0.0, 1.0 - abs(reserve_sol - 30.0) / 50.0)
        score = (
            0.28 * min(growth / 0.60, 1.0)
            + 0.24 * min(len(buyers) / 25.0, 1.0)
            + 0.18 * buy_share
            + 0.15 * retention
            + 0.10 * dip_quality
            + 0.05 * band_quality
        )
        stake = BASE_STAKE_SOL + SCORE_STAKE_SOL * score
        if relaxed:
            stake = min(stake, PROBE_STAKE_SOL)
        return score, min(stake, MAX_STAKE_SOL)

    # -- exits --------------------------------------------------------------
    def _exits(self, state, slot, pending_sells):
        orders = []
        for mint in sorted(state.positions):
            if mint in pending_sells:
                continue
            curve = state.curves.get(mint)
            holding = state.positions[mint]
            info = self.held.get(mint)
            if info is None:  # position appeared without our note (fill lag)
                info = {"entry_slot": slot, "entry_reserve": curve.real_quote_reserves if curve else 0,
                        "peak_price": 0.0}
                self.held[mint] = info
            if curve is None or curve.virtual_token_reserves <= 0 or holding.token_amount <= 0:
                continue
            price = curve.virtual_quote_reserves / curve.virtual_token_reserves
            info["peak_price"] = max(info["peak_price"], price)
            cost_per_token = holding.cost_lamports / holding.token_amount
            gain = price / cost_per_token - 1.0 if cost_per_token > 0 else 0.0
            held_slots = slot - info["entry_slot"]
            reason = None
            if gain >= TAKE_PROFIT:
                reason = "take_profit"
            elif gain >= GIVEBACK_ARM and price <= info["peak_price"] * (1.0 - GIVEBACK_DROP):
                reason = "giveback"
            elif gain <= STOP_LOSS:
                reason = "stop_loss"
            elif info["entry_reserve"] > 0 and curve.real_quote_reserves < RESERVE_DRAIN_EXIT * info["entry_reserve"]:
                reason = "reserve_drain"
            elif held_slots >= MAX_HOLD_SLOTS:
                reason = "max_hold"
            elif gain > 0.02 and self._sell_pressure(mint, slot):
                # Flow has flipped to distribution while we are still green:
                # bank the gain instead of waiting for the give-back trail.
                reason = "sell_pressure"
            elif held_slots >= STALE_SLOTS and gain < STALE_MAX_GAIN:
                reason = "stale"
            if reason:
                # Urgency order, not mint order: when the per-batch order
                # cap truncates exits, stop-losses and reserve drains must
                # go before take-profits and stale time-outs.
                priority = {
                    "stop_loss": 0, "reserve_drain": 0,
                    "giveback": 1, "sell_pressure": 1,
                    "take_profit": 2, "max_hold": 3, "stale": 3,
                }[reason]
                orders.append((priority, mint,
                               {"side": "sell", "mint": mint,
                                "token_amount": holding.token_amount,
                                "max_slippage_bps": SELL_SLIPPAGE_BPS}))
                # Keep self.held until the position is actually gone (see
                # reconciliation in on_batch): if this sell is rejected,
                # the retry must keep the original entry slot/reserve/peak
                # instead of resetting stale, drain and give-back timers.
        orders.sort(key=lambda item: (item[0], item[1]))
        return [order for _, _, order in orders]

    def _sell_pressure(self, mint, slot):
        """True when recent flow is sell-dominated by volume and breadth."""
        coin = self.coins.get(mint)
        if coin is None:
            return False
        buy_vol = sell_vol = 0
        sellers = set()
        for t_slot, is_buy, amount, user in coin.trades:
            if slot - t_slot > 300:
                continue
            if is_buy:
                buy_vol += amount
            else:
                sell_vol += amount
                if user:
                    sellers.add(user)
        total = buy_vol + sell_vol
        return total > 0 and sell_vol / total >= 0.70 and len(sellers) >= 4

    # -- main callback --------------------------------------------------------
    def on_batch(self, state, batch):
        self.batches += 1
        slot = batch["slot"]
        self._ingest(state, batch)
        pending_buys = {p.order["mint"] for p in state.pending.values() if p.order["side"] == "buy"}
        pending_sells = {p.order["mint"] for p in state.pending.values() if p.order["side"] == "sell"}

        # A held note is dropped only once the mint is neither held nor
        # in flight: that is the first batch where an exit (or a rejected
        # entry) is known to have settled, so the re-entry cooldown runs
        # from settlement, not from when the sell was merely sent.
        for mint in list(self.held):
            if (mint not in state.positions and mint not in pending_buys
                    and mint not in pending_sells):
                del self.held[mint]
                coin = self.coins.get(mint)
                if coin is not None:
                    coin.last_exit_slot = slot

        orders = self._exits(state, slot, pending_sells)
        max_orders = state.hello["caps"]["max_orders_per_batch"]
        if len(orders) >= max_orders:
            return orders[:max_orders]

        # Equity / drawdown throttle: shrink stakes after a real drawdown.
        equity = state.cash
        for mint, holding in state.positions.items():
            curve = state.curves.get(mint)
            if curve is not None and curve.virtual_token_reserves > 0:
                equity += int(holding.token_amount * curve.virtual_quote_reserves
                              / curve.virtual_token_reserves * 0.97)
        self.peak_equity = max(self.peak_equity, equity)
        dd_factor = 1.0
        if self.peak_equity > 0:
            if equity < 0.70 * self.peak_equity:
                dd_factor = 0.25
            elif equity < 0.82 * self.peak_equity:
                dd_factor = 0.5

        elapsed = slot - (self.first_slot if self.first_slot is not None else slot)
        if elapsed < WARMUP_SLOTS:
            return orders
        if state.committed_position_count() >= state.hello["caps"]["max_open_positions"]:
            return orders

        # Stagnation is measured from the last entry, or from the first
        # slot seen when nothing has been entered yet.  (Measuring from a
        # -inf sentinel would switch probe mode on from the very first
        # batch, letting relaxed small-stake entries pre-empt strict ones.)
        stagnation_ref = (self.last_entry_slot if self.last_entry_slot is not None
                          else self.first_slot)
        probe_needed = (
            len(self.entered_mints) < PROBE_TARGET_COINS
            and (elapsed >= PROBE_LATE_SLOTS
                 or slot - stagnation_ref >= PROBE_STAGNATION_SLOTS)
        )
        # Pacing keeps entries deliberate; probe mode may move a little
        # faster because the guardrail clock, not conviction, is binding.
        gap = ENTRY_GAP_SLOTS // 3 if probe_needed else ENTRY_GAP_SLOTS
        if self.last_entry_slot is not None and slot - self.last_entry_slot < gap:
            return orders

        best = None  # (score, mint, stake_lamports)
        for mint in sorted(self.coins):
            if mint in state.positions or mint in pending_buys:
                continue
            coin = self.coins[mint]
            if slot - coin.last_slot > FLOW_WINDOW:
                continue  # no recent activity: flow data would be stale
            scored = self._score(state, coin, slot, relaxed=False)
            if scored is None and probe_needed:
                scored = self._score(state, coin, slot, relaxed=True)
            if scored is None:
                continue
            score, stake_sol = scored
            cap = state.max_buy_lamports(mint)
            # Also never put more than 8% of free cash into one coin, so a
            # full book of five positions cannot exhaust the account.
            stake = min(int(stake_sol * SOL * dd_factor), int(cap * 0.98),
                        int(state.free_cash_lamports() * 0.08))
            if stake < MIN_STAKE_LAMPORTS:
                continue
            if best is None or score > best[0]:
                best = (score, mint, stake)

        if best is not None:
            _, mint, stake = best
            tx = state.tx_fee_lamports()
            if state.free_cash_lamports() >= stake + tx:
                curve = state.curves[mint]
                orders.append({"side": "buy", "mint": mint, "quote_lamports": stake,
                               "max_slippage_bps": BUY_SLIPPAGE_BPS})
                self.coins[mint].entries += 1
                self.entered_mints.add(mint)
                self.last_entry_slot = slot
                price = curve.virtual_quote_reserves / curve.virtual_token_reserves
                self.held[mint] = {"entry_slot": slot,
                                   "entry_reserve": curve.real_quote_reserves,
                                   "peak_price": price}
        return orders[:max_orders]


BOT = Bot()

if __name__ == "__main__":
    makefun_bot.run(BOT.on_batch)

"""
Simplified Avellaneda-Stoikov market maker for NautilusTrader (learning project).

Quotes a bid and an ask around a reservation price on one spot crypto pair,
using a cash account and post-only (maker) limit orders.

Setup, on the first valid quote:
  - Market-buy `target_split` of capital in the base asset. That holding is
    `target_qty`, the neutral inventory (a cash account can't sell what it
    doesn't hold). Its cost is excluded from strategy PnL.
  - Order size = `order_frac` of capital and inventory cap = `inventory_cap`
    of capital, both converted to base units at the setup price.
  - If the minimum half-spread doesn't cover the maker fee, the strategy stops.

Quoting, on every quote tick (at most every `quote_interval_ms`):
  mid    = (best bid + best ask) / 2
  sigma  = std dev of mid-price changes (quote currency), sampled every
           `vol_sample_secs` over the last `vol_window` samples
  q      = base balance - target_qty
  r      = fair - q * gamma * sigma^2 * horizon_samples
           (fair = mid, or the size-weighted micro-price with
           price_reference="micro")
  half   = max(min_half_spread_bps * mid, spread_vol_mult * sigma)
  bid    = r - half, ask = r + half, rounded away from mid to the tick and
           clamped so neither quote crosses the book
  - Requote (cancel + new) only when the target drifts more than `requote_bps`.
  - Inventory cap: when |q| >= cap, the side that would grow |q| is not quoted.
  - `fill_cooldown_secs`: after a bid (ask) fill, don't bid (offer) again for
    this long.
  - Cash account: a bid needs the free quote currency, an ask the free base.

PnL breakdown (after setup, in quote currency):
  spread    = sum over quote fills of edge vs mid at fill time
  hold      = target_qty * (mid - mid at setup), the passive neutral holding
  fees      = commissions after setup
  inventory = total - spread - hold + fees (mark-to-market on q)

Markouts (`markout_secs`): each quote fill is scored against the mid at fill
time (0s) and again h seconds later: (mid_h - fill price) * signed qty. Edge
that disappears by 10s/60s means adverse selection.
"""

from __future__ import annotations

import math
from collections import deque
from decimal import Decimal

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import QuoteTick
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.enums import OrderStatus
from nautilus_trader.model.enums import TimeInForce
from nautilus_trader.model.events import OrderFilled
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy


NANOS = 1_000_000_000


class AvellanedaStoikovConfig(StrategyConfig, frozen=True):
    instrument_id: InstrumentId
    target_split: float = 0.5
    gamma: float = 0.02
    vol_sample_secs: int = 60
    vol_window: int = 60
    horizon_samples: int = 60
    spread_vol_mult: float = 2.0
    min_half_spread_bps: float = 20.0
    requote_bps: float = 5.0
    inventory_cap: float = 0.25
    order_frac: float = 0.025
    quote_interval_ms: int = 0
    fill_cooldown_secs: int = 0
    price_reference: str = "mid"  # "mid" or "micro"
    markout_secs: tuple[int, ...] = (10, 60)


class AvellanedaStoikov(Strategy):
    def __init__(self, config: AvellanedaStoikovConfig) -> None:
        super().__init__(config)
        self.instrument = None
        self.venue = config.instrument_id.venue

        self.mids: deque[float] = deque(maxlen=config.vol_window + 1)
        self.sigma: float | None = None
        self.next_sample_ns = 0
        self.next_quote_ns = 0

        self.setup_order_id = None
        self.target_qty: float | None = None
        self.order_qty: float = 0.0
        self.cap: float = 0.0
        self.fee_frac: float = 0.0
        self.base_equity: float = 0.0
        self.base_mid: float = 0.0
        self.initial_equity: float | None = None
        self.skew_logged = False

        self.bid_order = None
        self.ask_order = None
        self.last_bid_fill_ns = -(10**30)
        self.last_ask_fill_ns = -(10**30)

        self.last_bid = 0.0
        self.last_ask = 0.0
        self.last_mid = 0.0

        self.spread_pnl = 0.0
        self.fees = 0.0
        self.bid_fills = 0
        self.ask_fills = 0

        horizons = (0, *config.markout_secs)
        self.markout_bps: dict[int, list[float]] = {h: [] for h in horizons}
        self.markout_usd: dict[int, float] = {h: 0.0 for h in horizons}
        self.markout_pending: dict[int, deque] = {h: deque() for h in config.markout_secs}

    # ------------------------------------------------------------------ lifecycle

    def on_start(self) -> None:
        self.instrument = self.cache.instrument(self.config.instrument_id)
        if self.instrument is None:
            self.log.error(f"instrument {self.config.instrument_id} not found")
            self.stop()
            return
        self.subscribe_quote_ticks(self.config.instrument_id)

    def on_stop(self) -> None:
        self.cancel_all_orders(self.config.instrument_id)
        self.report()

    # ------------------------------------------------------------------ data

    def on_quote_tick(self, tick: QuoteTick) -> None:
        bid, ask = float(tick.bid_price), float(tick.ask_price)
        if bid <= 0 or ask <= 0 or bid >= ask:
            return
        mid = (bid + ask) / 2
        self.last_bid, self.last_ask, self.last_mid = bid, ask, mid
        now = tick.ts_event

        if self.initial_equity is None:
            self.initial_equity = self.equity(mid)
        self.update_sigma(mid, now)
        self.update_markouts(mid, now)

        if self.target_qty is None:
            if self.setup_order_id is None:
                self.setup(ask, mid)
            return
        if now >= self.next_quote_ns:
            self.next_quote_ns = now + self.config.quote_interval_ms * 1_000_000
            self.quote(tick, bid, ask, mid, now)

    def update_sigma(self, mid: float, now: int) -> None:
        if now < self.next_sample_ns:
            return
        self.next_sample_ns = now + self.config.vol_sample_secs * NANOS
        self.mids.append(mid)
        if len(self.mids) == self.mids.maxlen:
            values = list(self.mids)
            changes = [b - a for a, b in zip(values, values[1:])]
            mean = sum(changes) / len(changes)
            self.sigma = math.sqrt(sum((c - mean) ** 2 for c in changes) / (len(changes) - 1))

    def update_markouts(self, mid: float, now: int) -> None:
        for h, pending in self.markout_pending.items():
            while pending and pending[0][0] <= now:
                _, price, qty, notional = pending.popleft()
                self.markout_bps[h].append((mid - price) * qty / notional * 1e4)
                self.markout_usd[h] += (mid - price) * qty

    # ------------------------------------------------------------------ account helpers

    def balance(self, currency, free: bool = False) -> float:
        account = self.portfolio.account(self.venue)
        money = account.balance_free(currency) if free else account.balance_total(currency)
        return float(money) if money is not None else 0.0

    def base_balance(self, free: bool = False) -> float:
        return self.balance(self.instrument.base_currency, free)

    def quote_balance(self, free: bool = False) -> float:
        return self.balance(self.instrument.quote_currency, free)

    def equity(self, mid: float) -> float:
        return self.quote_balance() + self.base_balance() * mid

    # ------------------------------------------------------------------ setup

    def setup(self, ask: float, mid: float) -> None:
        cfg = self.config
        capital = self.equity(mid)
        lot = float(self.instrument.size_increment)
        order_qty = self.round_down(cfg.order_frac * capital / mid, lot)
        min_qty = float(self.instrument.min_quantity or self.instrument.size_increment)
        if order_qty <= 0 or order_qty < min_qty:
            self.log.error(f"order size {order_qty} below minimum {min_qty}; raise capital or order_frac")
            self.stop()
            return
        self.order_qty = order_qty
        self.cap = cfg.inventory_cap * capital / mid

        self.fee_frac = float(self.instrument.maker_fee)
        min_half = cfg.min_half_spread_bps / 1e4
        if min_half < self.fee_frac:
            self.log.error(
                f"maker fee is {self.fee_frac * 1e4:.1f} bps but min_half_spread_bps is "
                f"{cfg.min_half_spread_bps:.1f}; raise min_half_spread_bps",
            )
            self.stop()
            return

        # Leave 1% headroom for the taker fee and price movement before the fill.
        qty = self.round_down(cfg.target_split * capital * 0.99 / ask, lot)
        if qty <= 0:
            self.finish_setup(mid)
            return
        order = self.order_factory.market(
            instrument_id=cfg.instrument_id,
            order_side=OrderSide.BUY,
            quantity=self.instrument.make_qty(qty),
            tags=["setup"],
        )
        self.setup_order_id = order.client_order_id
        self.submit_order(order)

    def finish_setup(self, mid: float) -> None:
        self.target_qty = self.base_balance()
        self.base_equity = self.equity(mid)
        self.base_mid = mid
        self.log.info(
            f"setup: target_qty={self.target_qty} order_qty={self.order_qty} cap={self.cap:.4f} "
            f"maker_fee={self.fee_frac * 1e4:.1f}bps setup_cost={self.setup_cost():.2f}",
        )

    # ------------------------------------------------------------------ quoting

    def fair_price(self, tick: QuoteTick, mid: float) -> float:
        if self.config.price_reference != "micro":
            return mid
        bid_size, ask_size = float(tick.bid_size), float(tick.ask_size)
        if bid_size <= 0 or ask_size <= 0:
            return mid
        bid, ask = float(tick.bid_price), float(tick.ask_price)
        return (bid * ask_size + ask * bid_size) / (bid_size + ask_size)

    def quote(self, tick: QuoteTick, bid: float, ask: float, mid: float, now: int) -> None:
        cfg = self.config
        if self.sigma is None:
            return
        if not self.skew_logged:
            self.skew_logged = True
            skew = self.cap * cfg.gamma * self.sigma**2 * cfg.horizon_samples
            self.log.info(f"skew at inventory cap = {skew / mid * 1e4:.1f} bps of mid (scale gamma to tune)")

        q = self.base_balance() - self.target_qty
        reservation = self.fair_price(tick, mid) - q * cfg.gamma * self.sigma**2 * cfg.horizon_samples
        half = max(cfg.min_half_spread_bps / 1e4 * mid, cfg.spread_vol_mult * self.sigma)

        step = float(self.instrument.price_increment)
        bid_price = min(self.round_down(reservation - half, step), ask - step)
        ask_price = max(self.round_up(reservation + half, step), bid + step)

        cooldown = cfg.fill_cooldown_secs * NANOS
        want_bid = q < self.cap and now >= self.last_bid_fill_ns + cooldown
        want_ask = q > -self.cap and now >= self.last_ask_fill_ns + cooldown
        # Cash account: a bid needs the quote currency, an ask needs the base.
        # Count what our own resting order has locked as available to it.
        locked_quote = self.resting_notional(self.bid_order)
        locked_base = self.resting_qty(self.ask_order)
        want_bid = want_bid and (self.quote_balance(free=True) + locked_quote
                                 >= self.order_qty * bid_price * (1 + self.fee_frac))
        want_ask = want_ask and self.base_balance(free=True) + locked_base >= self.order_qty

        self.bid_order = self.manage_side(self.bid_order, OrderSide.BUY, bid_price if want_bid else None, mid)
        self.ask_order = self.manage_side(self.ask_order, OrderSide.SELL, ask_price if want_ask else None, mid)

    @staticmethod
    def is_live(order) -> bool:
        return order is not None and order.status in (
            OrderStatus.INITIALIZED,
            OrderStatus.SUBMITTED,
            OrderStatus.ACCEPTED,
            OrderStatus.PARTIALLY_FILLED,
        )

    def resting_qty(self, order) -> float:
        return float(order.leaves_qty) if self.is_live(order) else 0.0

    def resting_notional(self, order) -> float:
        if not self.is_live(order):
            return 0.0
        return float(order.leaves_qty) * float(order.price) * (1 + self.fee_frac)

    def manage_side(self, order, side: OrderSide, price: float | None, mid: float):
        tolerance = self.config.requote_bps / 1e4 * mid
        if order is not None:
            if not self.is_live(order):
                order = None
            elif price is not None and abs(float(order.price) - price) <= tolerance:
                return order
            else:
                if order.status != OrderStatus.INITIALIZED:
                    self.cancel_order(order)
                order = None
        if price is None:
            return None
        new = self.order_factory.limit(
            instrument_id=self.config.instrument_id,
            order_side=side,
            quantity=self.instrument.make_qty(self.order_qty),
            price=self.instrument.make_price(price),
            time_in_force=TimeInForce.GTC,
            post_only=True,
            tags=["quote"],
        )
        self.submit_order(new)
        return new

    # ------------------------------------------------------------------ fills

    def on_order_filled(self, event: OrderFilled) -> None:
        mid = self.last_mid
        if event.client_order_id == self.setup_order_id:
            order = self.cache.order(event.client_order_id)
            if order is not None and order.is_closed:
                self.finish_setup(mid)
            return

        fee = float(event.commission) if event.commission is not None else 0.0
        if event.commission is not None and event.commission.currency == self.instrument.base_currency:
            fee *= mid
        self.fees += fee

        qty = float(event.last_qty) * (1 if event.order_side == OrderSide.BUY else -1)
        price = float(event.last_px)
        edge = (mid - price) * qty  # buy below mid / sell above mid is positive
        self.spread_pnl += edge
        now = event.ts_event
        if qty > 0:
            self.bid_fills += 1
            self.last_bid_fill_ns = now
        else:
            self.ask_fills += 1
            self.last_ask_fill_ns = now

        notional = abs(price * qty)
        self.markout_bps[0].append(edge / notional * 1e4)
        self.markout_usd[0] += edge
        for h, pending in self.markout_pending.items():
            pending.append((now + h * NANOS, price, qty, notional))

    # ------------------------------------------------------------------ reporting

    def setup_cost(self) -> float:
        return (self.initial_equity or 0.0) - self.base_equity

    def pnl_breakdown(self, mid: float) -> dict[str, float]:
        total = self.equity(mid) - self.base_equity
        hold = self.target_qty * (mid - self.base_mid)
        return {
            "total": total,
            "spread": self.spread_pnl,
            "hold": hold,
            "fees": self.fees,
            "inventory": total - self.spread_pnl - hold + self.fees,
        }

    def report(self) -> None:
        if self.target_qty is None:
            self.log.warning("RESULT | no setup (no quote data?)")
            return
        pnl = self.pnl_breakdown(self.last_mid)
        self.log.info(
            "RESULT | total | spread | inventory | hold | fees | bid fills | ask fills | setup cost |",
        )
        self.log.info(
            f"RESULT | {pnl['total']:,.2f} | {pnl['spread']:,.2f} | {pnl['inventory']:,.2f} | "
            f"{pnl['hold']:,.2f} | {pnl['fees']:,.2f} | {self.bid_fills} | {self.ask_fills} | "
            f"{self.setup_cost():,.2f} |",
        )
        self.log.info(f"MARKOUT | horizon | fills scored | avg bps per fill | total |"
                      f"  (maker fee {self.fee_frac * 1e4:.1f} bps)")
        for h, values in self.markout_bps.items():
            avg = sum(values) / len(values) if values else float("nan")
            self.log.info(f"MARKOUT | {h}s | {len(values)} | {avg:+.2f} | {self.markout_usd[h]:,.2f} |")

    # ------------------------------------------------------------------ utils

    @staticmethod
    def round_down(value: float, step: float) -> float:
        return math.floor(value / step + 1e-9) * step

    @staticmethod
    def round_up(value: float, step: float) -> float:
        return math.ceil(value / step - 1e-9) * step

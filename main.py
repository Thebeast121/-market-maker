# region imports
from AlgorithmImports import *
from collections import deque
import math
# endregion

"""
Simplified Avellaneda-Stoikov market maker (learning project).

One symbol per backtest, second- or tick-resolution trade and quote data.
`asset_type` picks the venue:
  "crypto": Kraken (`ticker` e.g. XMRUSD, ETHUSD), cash account, post-only
            maker orders (0.16% fee, charged in USD on both sides so coin
            inventory stays clean). Trades 24/7.
  "equity": US equity on the Interactive Brokers model (`ticker` e.g. a
            stock), margin account so inventory can go short, IB fixed
            commissions ($0.005/share, $1 minimum, 0.5% maximum per order).
            Raw (unadjusted) prices. Quotes only from `open_delay_minutes`
            after the open until `close_minutes` before the close. With
            `flatten_at_close`, from `unwind_minutes` before the close only
            the side that reduces inventory is quoted, as a maker order at
            the best bid/ask that follows the market; whatever is left at
            `close_minutes` is closed with a market order, so nothing is
            held overnight.

Setup, on the first valid quote:
  - Market-buy `target_split` of capital in the asset. That holding is
    `target_qty`, the neutral inventory. Crypto needs it (a cash account
    can't sell what it doesn't hold); equities default to 0 (start flat).
    Its cost is reported as "setup cost" and excluded from strategy PnL.
  - Order size = `order_frac` of capital, inventory cap = `inventory_cap`
    of capital, both converted to coins/shares at the setup price.
  - The fee model is asked what one quote fill costs; if the minimum
    half-spread doesn't cover it, the run stops with an error.

Quoting, re-evaluated at most every `quote_interval_ms`:
  mid    = (best bid + best ask) / 2
  sigma  = std dev of mid-price changes (USD) sampled every `vol_sample_seconds`
           (60s) over the last `vol_window` (60) samples. For equities the
           overnight gap is skipped: samples restart each session, keeping the
           previous session's sigma until the window refills.
  q      = position - target_qty
  r      = mid - q * gamma * sigma^2 * horizon_samples
           (horizon_samples plays the role of A-S's (T - t); with q in
           coins/shares and sigma in USD, gamma has units 1/(unit*USD), so its
           useful range depends on capital and price. The setup log prints the
           skew at the inventory cap in bps to help pick it.)
  half   = max(min_half_spread_bps * mid, spread_vol_mult * sigma)
  bid    = r - half, ask = r + half (rounded away from mid to the price tick)
  - Prices are clamped so quotes never cross the book.
  - Requote (cancel + new) only when the target price drifts more than
    `requote_bps` from the resting price.
  - Inventory cap: when |q| >= cap, the side that would grow |q| is not quoted.
  - `price_reference` = "micro": center quotes on the size-weighted
    micro-price (bid * ask_size + ask * bid_size) / (bid_size + ask_size)
    instead of the mid, so quotes lean toward where the price is likely to
    tick next. Spread width, requotes and markouts still use the mid.
  - `fill_cooldown_seconds`: after a bid (ask) fill, don't bid (offer) again
    for this long, to avoid a chain of fills into a move.
  - `stay_outside_spread`: never quote inside the market's spread (bid at or
    below the best bid, ask at or above the best ask), so we only fill when
    the market comes to us instead of being the first order hit.
  - `max_hold_minutes` (0 = off): once a position (long or short) has been
    open this long, counted from the fill that opened it, stop quoting
    normally and work only the reducing side at the best bid/ask, exactly
    like the pre-close unwind, until flat. Fills are tagged "max_hold".

Fill model (`fill_mode`), applied to limit orders after they were placed:
  "touch"         buy fills if a trade printed at or below the limit, or the
                  ask reached it (sells mirrored). Upper bound: ignores queue
                  position.
  "trade_through" buy fills only if a trade printed strictly below the limit,
                  or the ask moved strictly below it, i.e. the whole queue at
                  our price was consumed. More conservative.
  Both assume the full order fills at the limit price. There is no order-book
  depth or queue in the data, so treat all results as optimistic.
  `resolution` = "tick" checks fills against individual trade and quote ticks
  (millisecond timestamps) instead of one-second bars. `latency_ms` makes an
  order fillable only by data arriving that long after it was placed. Cancels
  are still instant, which flatters the strategy: live, a stale quote can be
  hit while its cancel is in flight.
  `lit_trades_only` (equities, tick resolution only): trade ticks reported by
  FINRA (exchange code "D", i.e. off-exchange: dark pools, wholesalers) are
  ignored, since they never interact with an order resting on an exchange.
  `confirm_with_quotes` (default false): a fill must be backed by the real
  market, not just a trade print. A buy counts only if the market ask came
  down to our limit, or our limit was at or above the market bid (we were the
  best bid, so a seller printing at or below it would have hit us first);
  sells mirrored. Lit venues also report trades far from the market, e.g.
  negotiated blocks of 1,000 to 750,000 shares on NYSE Chicago (exchange "M"),
  and without this a single such print fills a quote resting well outside
  the spread.

`use_nbbo` (default true; equities at tick resolution): build the national
best bid/offer from each exchange's latest quote tick (highest bid, lowest
ask across exchanges) and use it for the mid, sigma, quotes, markouts and
fill checks. Quote ticks arrive one exchange at a time, and the security's
own bid/ask is just the latest tick's, so it mixes exchanges (wide, jumpy,
sometimes crossed). If the book crosses, the older of the crossing quotes is
dropped as stale. The book is cleared each day.

Fill diagnostics: each bid/ask quote fill logs a "FILL |" line with the price
that triggered it (trade print or quote, with size, exchange and sale
condition), the market bid/ask at that moment, and whether the market backed
the fill (quote reached our price, or we were the best bid/ask). Markouts are also split into quote-confirmed fills and print-only
fills ("MARKOUT SPLIT |" lines). A real fill outside the spread needs the
market to come to us, so its 0s markout should be near zero; print-only fills
with a large 0s markout point to fills that couldn't have happened.

PnL breakdown (all after setup, in USD):
  spread  = sum over quote, unwind and max_hold fills of edge vs mid at fill time
            (positive = captured)
  hold    = target_qty * (mid - mid at setup): the passive neutral holding
  fees    = all fees after setup, including end-of-day flattening
  inventory = total - spread - hold + fees: mark-to-market on deviations q,
            plus the spread paid to flatten at the close
  total   = spread + hold + inventory - fees

Markouts (`markout_seconds`, default "10,60"): each bid/ask quote fill is
scored against the mid at fill time (0s) and again h seconds later:
(mid_h - fill price) * signed qty. Edge that survives at 10s/60s is real;
edge that vanishes means the counterparty knew where the price was going
(adverse selection). Equity fills still pending at the close are dropped.

Each run ends with a "RESULT |" log line formatted as a markdown table row,
followed by "MARKOUT |" lines: average bps per fill at each horizon, to
compare against the fee per fill.

Equities also log one "DAY |" line per session (and plot the "Daily" chart),
to check whether profitable days are the volatile ones:
  sigma avg   = average sigma over the session, in bps of mid (uses the whole
                day, so it isn't known in advance)
  sigma first = the first sigma of the session (known live, about an hour
                after quoting starts; this is what a live filter could use)
  range       = session high minus low mid, in bps of the low
  fills, pnl  = all fills that session and the change in equity, after fees

Parameters (config.json or the QC cloud "Parameters" panel):
  asset_type, ticker, fill_mode, resolution, latency_ms, quote_interval_ms,
  start_date, end_date, cash, target_split, gamma, vol_sample_seconds,
  vol_window, horizon_samples, spread_vol_mult, min_half_spread_bps,
  requote_bps, inventory_cap, order_frac, open_delay_minutes, unwind_minutes, close_minutes,
  lit_trades_only, stay_outside_spread, markout_seconds, price_reference,
  fill_cooldown_seconds, max_hold_minutes, confirm_with_quotes, use_nbbo
  flatten_at_close
"""

# Aim for about this many points per chart series, to stay under QC chart limits.
CHART_POINTS = 3000


class Nbbo:
    """Best bid/ask across exchanges, from each exchange's latest quote tick."""

    def __init__(self):
        self.bids = {}  # exchange code -> (price, time)
        self.asks = {}
        self.date = None
        self.stale_dropped = 0

    def update(self, tick) -> None:
        if tick.time.date() != self.date:
            self.bids.clear()
            self.asks.clear()
            self.date = tick.time.date()
        # A tick may carry one side only (price 0); size 0 means that exchange left the side.
        for book, price, size in ((self.bids, tick.bid_price, tick.bid_size),
                                  (self.asks, tick.ask_price, tick.ask_size)):
            if price <= 0:
                continue
            if size > 0:
                book[tick.exchange_code] = (float(price), tick.time)
            else:
                book.pop(tick.exchange_code, None)

    def best(self) -> tuple:
        # A crossed book means one exchange's quote is stale (its update is
        # missing); drop the older of the two crossing quotes until it uncrosses.
        while self.bids and self.asks:
            bid_ex = max(self.bids, key=lambda ex: self.bids[ex][0])
            ask_ex = min(self.asks, key=lambda ex: self.asks[ex][0])
            if self.bids[bid_ex][0] < self.asks[ask_ex][0]:
                return self.bids[bid_ex][0], self.asks[ask_ex][0]
            self.stale_dropped += 1
            if self.bids[bid_ex][1] <= self.asks[ask_ex][1]:
                del self.bids[bid_ex]
            else:
                del self.asks[ask_ex]
        return 0.0, 0.0


class MakerFillModel(FillModel):
    """Limit fills from trade prints and the opposite quote, at the limit price."""

    def __init__(self, mode: str, latency: timedelta, excluded_exchanges: set, confirm_with_quotes: bool,
                 nbbo: Nbbo = None):
        super().__init__()
        self.mode = mode
        # Market bid/ask across exchanges; None uses the security's own bid/ask.
        self.nbbo = nbbo
        # Require the market's quote to reach the limit, not just a trade print.
        self.confirm_with_quotes = confirm_with_quotes
        # What filled each order, by order id; popped by the algorithm for the "FILL |" log.
        self.triggers = {}
        # Quote ticks seen by the fill model; 0 means the tick cache only gave us trades.
        self.quote_ticks = 0
        self.latency = latency
        # Exchange codes whose trade ticks can't fill a resting lit order.
        self.excluded_exchanges = excluded_exchanges
        self.excluded_trades = 0
        self.get_all_ticks = True  # cleared if the generic cache.get_all[Tick]() isn't callable

    def limit_fill(self, asset, order):
        utc_time = Extensions.convert_to_utc(asset.local_time, asset.exchange.time_zone)
        fill = OrderEvent(order, utc_time, OrderFee.ZERO)
        if order.status == OrderStatus.CANCELED:
            return fill

        limit = order.limit_price
        is_buy = order.direction == OrderDirection.BUY
        # Prices that could have hit us since the last check: trade lows (highs)
        # and the ask low (bid high) for a resting buy (sell), from second bars
        # or from the latest time step's ticks.
        # Each candidate is (price, source description) for the fill diagnostics.
        trades, quotes = [], []
        trade_bar = asset.cache.get_data(TradeBar)
        if self._is_fresh(asset, trade_bar, order):
            trades.append((trade_bar.low if is_buy else trade_bar.high, "trade bar"))
        quote_bar = asset.cache.get_data(QuoteBar)
        if self._is_fresh(asset, quote_bar, order):
            side = quote_bar.ask if is_buy else quote_bar.bid
            if side is not None:
                quotes.append((side.low if is_buy else side.high, "quote bar"))
        for tick in self._ticks(asset):
            if tick.suspicious:
                continue
            if self.nbbo is not None and tick.tick_type == TickType.QUOTE:
                self.nbbo.update(tick)
            if not self._is_fresh(asset, tick, order):
                continue
            if tick.tick_type == TickType.TRADE:
                if self.excluded_exchanges and tick.exchange_code in self.excluded_exchanges:
                    self.excluded_trades += 1
                    continue
                trades.append((tick.price, f"trade {float(tick.quantity):g} sh exch {tick.exchange_code} "
                                            f"cond {getattr(tick, 'sale_condition', '') or '-'}"))
            elif is_buy and tick.ask_price > 0:
                self.quote_ticks += 1
                quotes.append((tick.ask_price, "quote ask"))
            elif not is_buy and tick.bid_price > 0:
                self.quote_ticks += 1
                quotes.append((tick.bid_price, "quote bid"))
        # The current market quote, in case the tick cache holds only one tick
        # type per time step. It counts once the order is live.
        market_bid, market_ask = self._market(asset)
        if utc_time > order.time + self.latency:
            side = market_ask if is_buy else market_bid
            if side > 0:
                quotes.append((side, "market ask" if is_buy else "market bid"))
        if not trades and not quotes:
            return fill

        pick = min if is_buy else max
        price_of = lambda candidate: candidate[0]
        best_price, source = pick(trades + quotes, key=price_of)
        if is_buy:
            hit = best_price <= limit if self.mode == "touch" else best_price < limit
        else:
            hit = best_price >= limit if self.mode == "touch" else best_price > limit
        # Did the market back the fill: its quote reached our price (touch is
        # enough), or our limit was the best price on our side of the book?
        quote_ok = False
        if quotes:
            quote_best = pick(quotes, key=price_of)[0]
            quote_ok = quote_best <= limit if is_buy else quote_best >= limit
        same_side = market_bid if is_buy else market_ask
        if same_side > 0 and (limit >= same_side if is_buy else limit <= same_side):
            quote_ok = True
        if hit and self.confirm_with_quotes and not quote_ok:
            hit = False
        if hit:
            fill.status = OrderStatus.FILLED
            fill.fill_price = limit
            fill.fill_quantity = order.quantity
            self.triggers[order.id] = (float(best_price), source, quote_ok)
        return fill

    def _market(self, asset) -> tuple:
        if self.nbbo is not None:
            return self.nbbo.best()
        return float(asset.bid_price), float(asset.ask_price)

    def _ticks(self, asset) -> list:
        # All trade and quote ticks from the latest time step. get_all is a generic
        # C# method; if Python can't call it, fall back to the single latest tick.
        if self.get_all_ticks:
            try:
                return list(asset.cache.get_all[Tick]())
            except Exception:
                self.get_all_ticks = False
        tick = asset.cache.get_data(Tick)
        return [tick] if tick is not None else []

    def _is_fresh(self, asset, data, order) -> bool:
        # Only data that arrived after the order reached the exchange can fill it.
        if data is None or data.is_fill_forward:
            return False
        end_utc = Extensions.convert_to_utc(data.end_time, asset.exchange.time_zone)
        return end_utc > order.time + self.latency


class SimpleAvellanedaStoikov(QCAlgorithm):

    def initialize(self) -> None:
        self.asset_type = self.get_parameter("asset_type", "crypto").lower()
        if self.asset_type not in ("crypto", "equity"):
            raise ValueError(f"asset_type must be 'crypto' or 'equity', got {self.asset_type!r}")
        self.is_crypto = self.asset_type == "crypto"
        ticker = self.get_parameter("ticker", "XMRUSD" if self.is_crypto else "SPY").upper()
        self.fill_mode = self.get_parameter("fill_mode", "touch").lower()
        if self.fill_mode not in ("touch", "trade_through"):
            raise ValueError(f"fill_mode must be 'touch' or 'trade_through', got {self.fill_mode!r}")
        resolution = self.get_parameter("resolution", "second").lower()
        if resolution not in ("second", "tick"):
            raise ValueError(f"resolution must be 'second' or 'tick', got {resolution!r}")
        latency = timedelta(milliseconds=float(self.get_parameter("latency_ms", 0)))
        # Fills are still checked on every tick; only repricing is throttled.
        self.quote_interval = timedelta(milliseconds=float(self.get_parameter("quote_interval_ms", 0)))
        self.next_quote = datetime.min
        start = datetime.strptime(self.get_parameter("start_date", "2017-01-01"), "%Y-%m-%d")
        end_text = self.get_parameter("end_date", "")
        end = datetime.strptime(end_text, "%Y-%m-%d") if end_text else None
        cash = float(self.get_parameter("cash", 100_000))
        self.initial_cash = cash
        self.target_split = float(self.get_parameter("target_split", 0.5 if self.is_crypto else 0.0))
        self.gamma = float(self.get_parameter("gamma", 0.02))
        self.vol_sample = timedelta(seconds=int(self.get_parameter("vol_sample_seconds", 60)))
        vol_window = int(self.get_parameter("vol_window", 60))
        self.horizon_samples = float(self.get_parameter("horizon_samples", 60))
        self.spread_vol_mult = float(self.get_parameter("spread_vol_mult", 2.0))
        self.min_half_spread = float(self.get_parameter("min_half_spread_bps", 20)) / 1e4
        self.requote = float(self.get_parameter("requote_bps", 5)) / 1e4
        self.inventory_cap = float(self.get_parameter("inventory_cap", 0.25))
        self.order_frac = float(self.get_parameter("order_frac", 0.025))
        open_delay = int(self.get_parameter("open_delay_minutes", 5))
        close_minutes = int(self.get_parameter("close_minutes", 10))
        unwind_minutes = int(self.get_parameter("unwind_minutes", 30))
        self.flatten_at_close = self.get_parameter("flatten_at_close", "true").lower() == "true"
        self.stay_outside_spread = self.get_parameter("stay_outside_spread", "false").lower() == "true"
        self.price_reference = self.get_parameter("price_reference", "mid").lower()
        if self.price_reference not in ("mid", "micro"):
            raise ValueError(f"price_reference must be 'mid' or 'micro', got {self.price_reference!r}")
        self.fill_cooldown = timedelta(seconds=float(self.get_parameter("fill_cooldown_seconds", 0)))
        self.last_bid_fill = self.last_ask_fill = datetime.min
        max_hold = float(self.get_parameter("max_hold_minutes", 0))
        self.max_hold = timedelta(minutes=max_hold) if max_hold > 0 else None
        self.position_opened = None   # time of the fill that opened the current position
        if self.inventory_cap <= 0 or self.order_frac <= 0:
            raise ValueError("inventory_cap and order_frac must be positive")
        if self.is_crypto and self.inventory_cap > min(self.target_split, 1 - self.target_split):
            # A cash account can't go below zero coin or zero USD.
            raise ValueError("crypto: inventory_cap must be <= target_split and <= 1 - target_split")

        self.set_start_date(start)
        if end:
            self.set_end_date(end)
        self.set_cash(cash)
        data_resolution = Resolution.TICK if resolution == "tick" else Resolution.SECOND
        # No fill-forward: a repeated stale bar must not look like fresh prints.
        if self.is_crypto:
            self.set_brokerage_model(BrokerageName.KRAKEN, AccountType.CASH)
            security = self.add_crypto(ticker, data_resolution, Market.KRAKEN, fill_forward=False)
        else:
            self.set_brokerage_model(BrokerageName.INTERACTIVE_BROKERS_BROKERAGE, AccountType.MARGIN)
            # Raw prices: quotes and fills must be at the prices that actually traded.
            security = self.add_equity(ticker, data_resolution, fill_forward=False,
                                       data_normalization_mode=DataNormalizationMode.RAW)
        # Off-exchange equity trades (dark pools, wholesalers) are reported via
        # FINRA, exchange code "D"; they never touch an order resting on an exchange.
        lit_only = not self.is_crypto and self.get_parameter("lit_trades_only", "true").lower() == "true"
        if lit_only and resolution != "tick":
            self.debug("lit_trades_only needs resolution=tick; second bars mix in off-exchange trades")
        confirm = self.get_parameter("confirm_with_quotes", "false").lower() == "true"
        # Tick quotes arrive one exchange at a time; rebuild the NBBO from them.
        use_nbbo = (not self.is_crypto and resolution == "tick"
                    and self.get_parameter("use_nbbo", "true").lower() == "true")
        self.nbbo = Nbbo() if use_nbbo else None
        self.fill_model = MakerFillModel(self.fill_mode, latency, {"D"} if lit_only else set(), confirm, self.nbbo)
        security.set_fill_model(self.fill_model)
        self._symbol = security.symbol
        self.tick = float(security.symbol_properties.minimum_price_variation)
        self.lot = float(security.symbol_properties.lot_size)
        self.min_order = float(security.symbol_properties.minimum_order_size or 0)
        self.set_benchmark(self._symbol)

        self.mids = deque(maxlen=vol_window + 1)
        self.next_sample = None
        self.sigma = None

        self.setup_ticket = None
        self.target_qty = None    # neutral holding, set at setup
        self.order_qty = None
        self.cap = None           # inventory cap in coins/shares
        self.fee_frac = None      # fee of one quote fill as a fraction of its value
        self.base_equity = None
        self.base_mid = None
        self.bid_ticket = None
        self.ask_ticket = None
        self.skew_logged = False

        self.spread_pnl = 0.0
        self.fees = 0.0
        self.bid_fills = 0
        self.ask_fills = 0
        self.flatten_fills = 0
        self.unwind_fills = 0
        self.max_hold_fills = 0
        # Per-session stats for the "DAY |" log.
        self.day_sigmas = []
        self.day_high = self.day_low = None
        self.day_start_equity = None
        self.day_start_fills = 0
        # Markouts of quote fills: horizon 0 is the edge at fill time.
        horizons = [int(h) for h in self.get_parameter("markout_seconds", "10,60").split(",") if h.strip()]
        self.markout_pending = {h: deque() for h in horizons if h > 0}
        self.markout_usd = {h: 0.0 for h in [0] + list(self.markout_pending)}
        self.markout_bps = {h: [] for h in self.markout_usd}
        # The same markouts split by whether the market backed the fill.
        self.markout_split = {ok: {h: [] for h in self.markout_usd} for ok in (True, False)}

        # Crypto quotes around the clock; equities only inside the session window.
        self.quoting = self.is_crypto
        self.unwinding = False
        if not self.is_crypto:
            self.schedule.on(self.date_rules.every_day(self._symbol),
                             self.time_rules.after_market_open(self._symbol, open_delay), self.start_session)
            if self.flatten_at_close and unwind_minutes > close_minutes:
                self.schedule.on(self.date_rules.every_day(self._symbol),
                                 self.time_rules.before_market_close(self._symbol, unwind_minutes), self.start_unwind)
            self.schedule.on(self.date_rules.every_day(self._symbol),
                             self.time_rules.before_market_close(self._symbol, close_minutes), self.end_session)

        span_days = ((end or datetime.now()) - start).days
        self.plot_every = timedelta(minutes=max(60, span_days * 1440 / CHART_POINTS))
        self.next_plot = None
        # Average market spread while quoting, as a check on the quote data.
        self.spread_bps_sum = 0.0
        self.spread_samples = 0

    def market_quote(self) -> tuple:
        if self.nbbo is not None:
            return self.nbbo.best()
        security = self.securities[self._symbol]
        return float(security.bid_price), float(security.ask_price)

    def on_data(self, data: Slice) -> None:
        if self.nbbo is not None and data.ticks.contains_key(self._symbol):
            for tick in data.ticks[self._symbol]:
                if tick.tick_type == TickType.QUOTE and not tick.suspicious:
                    self.nbbo.update(tick)
        bid, ask = self.market_quote()
        if bid <= 0 or ask <= 0 or bid >= ask:
            return
        mid = (bid + ask) / 2
        if self.quoting:
            self.spread_bps_sum += (ask - bid) / mid * 1e4
            self.spread_samples += 1
        self.update_sigma(mid)
        self.update_markouts(mid)

        if self.target_qty is None:
            if self.setup_ticket is None:
                self.setup(ask, mid)
            return

        if self.quoting and not self.is_crypto:
            self.day_high = mid if self.day_high is None else max(self.day_high, mid)
            self.day_low = mid if self.day_low is None else min(self.day_low, mid)
        if self.quoting and self.time >= self.next_quote:
            self.next_quote = self.time + self.quote_interval
            self.quote(bid, ask, mid)
        if self.time >= self.next_plot:
            self.next_plot = self.time + self.plot_every
            self.plot_state(mid)

    def update_sigma(self, mid: float) -> None:
        if self.next_sample is not None and self.time < self.next_sample:
            return
        self.next_sample = self.time + self.vol_sample
        self.mids.append(mid)
        if len(self.mids) == self.mids.maxlen:
            changes = [b - a for a, b in zip(self.mids, list(self.mids)[1:])]
            mean = sum(changes) / len(changes)
            self.sigma = math.sqrt(sum((c - mean) ** 2 for c in changes) / (len(changes) - 1))
            if self.quoting and not self.is_crypto:
                self.day_sigmas.append(self.sigma / mid * 1e4)

    def update_markouts(self, mid: float) -> None:
        # Score each quote fill against the mid `h` seconds later. Fills are queued
        # in time order, so each horizon's queue is ordered by due time.
        for h, pending in self.markout_pending.items():
            while pending and pending[0][0] <= self.time:
                _, price, qty, notional, quote_ok = pending.popleft()
                bps = (mid - price) * qty / notional * 1e4
                self.markout_usd[h] += (mid - price) * qty
                self.markout_bps[h].append(bps)
                self.markout_split[quote_ok][h].append(bps)

    def start_session(self) -> None:
        # Drop the previous session's samples so the overnight gap isn't a
        # return; sigma keeps its last value until the window refills.
        self.mids.clear()
        self.next_sample = None
        self.quoting = True
        self.unwinding = False
        self.day_sigmas = []
        self.day_high = self.day_low = None
        self.day_start_equity = float(self.portfolio.total_portfolio_value)
        self.day_start_fills = self.total_fills()

    def start_unwind(self) -> None:
        self.unwinding = True

    def end_session(self) -> None:
        self.quoting = False
        self.unwinding = False
        # Markouts still pending at the close would be scored against the next
        # session's open, across the overnight gap; drop them.
        for pending in self.markout_pending.values():
            pending.clear()
        for ticket in (self.bid_ticket, self.ask_ticket):
            if ticket is not None and ticket.status not in (OrderStatus.FILLED, OrderStatus.CANCELED, OrderStatus.INVALID):
                ticket.cancel("session end")
        self.bid_ticket = self.ask_ticket = None
        if self.flatten_at_close and self.target_qty is not None:
            q = float(self.portfolio[self._symbol].quantity) - self.target_qty
            if abs(q) >= self.lot:
                self.market_order(self._symbol, -q, tag="flatten")
        self.log_day()

    def total_fills(self) -> int:
        return self.bid_fills + self.ask_fills + self.unwind_fills + self.max_hold_fills + self.flatten_fills

    def log_day(self) -> None:
        # One line per session: was it volatile, and did it make money? The
        # flatten market order fills synchronously, so equity is already flat.
        if self.day_start_equity is None or self.day_low is None:
            return
        pnl = float(self.portfolio.total_portfolio_value) - self.day_start_equity
        fills = self.total_fills() - self.day_start_fills
        avg = sum(self.day_sigmas) / len(self.day_sigmas) if self.day_sigmas else float("nan")
        first = self.day_sigmas[0] if self.day_sigmas else float("nan")
        day_range = (self.day_high - self.day_low) / self.day_low * 1e4
        self.log(f"DAY | {self.time:%Y-%m-%d} | sigma avg {avg:.2f} | sigma first {first:.2f} | "
                 f"range {day_range:.0f} | fills {fills} | pnl {pnl:,.2f} |")
        if self.day_sigmas:
            self.plot("Daily", "sigma avg bps", avg)
            self.plot("Daily", "sigma first bps", first)
        self.plot("Daily", "range bps", day_range)
        self.plot("Daily", "fills", fills)
        self.plot("Daily", "pnl", pnl)

    def setup(self, ask: float, mid: float) -> None:
        capital = float(self.portfolio.total_portfolio_value)
        order_qty = self.round_down(self.order_frac * capital / mid, self.lot)
        if order_qty <= 0 or order_qty < self.min_order:
            self.error(f"order size {order_qty} below minimum {max(self.min_order, self.lot)}; raise cash or order_frac")
            self.quit()
            return
        self.order_qty = order_qty
        self.cap = self.inventory_cap * capital / mid

        # What does one quote fill cost? Ask the brokerage's fee model.
        security = self.securities[self._symbol]
        sample = LimitOrder(self._symbol, order_qty, mid * (1 - self.min_half_spread), self.utc_time, "",
                            self.order_properties())
        fee = security.fee_model.get_order_fee(OrderFeeParameters(security, sample)).value
        self.fee_frac = float(self.portfolio.cash_book.convert_to_account_currency(fee).amount) / (order_qty * mid)
        if self.min_half_spread < self.fee_frac:
            self.error(f"fee per fill is {self.fee_frac * 1e4:.1f} bps but min_half_spread_bps is "
                       f"{self.min_half_spread * 1e4:.1f}; raise min_half_spread_bps, cash or order_frac")
            self.quit()
            return

        # Leave 1% headroom for the taker fee and price movement before the fill.
        qty = self.round_down(self.target_split * capital * 0.99 / ask, self.lot)
        if qty > 0:
            self.setup_ticket = self.market_order(self._symbol, qty, tag="setup")
        else:
            self.finish_setup(mid)

    def finish_setup(self, mid: float) -> None:
        self.target_qty = float(self.portfolio[self._symbol].quantity)
        self.base_equity = float(self.portfolio.total_portfolio_value)
        self.base_mid = mid
        self.next_plot = self.time
        self.debug(f"setup: target_qty={self.target_qty} order_qty={self.order_qty} cap={self.cap:.4f} "
                   f"fee_per_fill={self.fee_frac * 1e4:.1f}bps setup_cost={self.setup_cost():.2f}")

    def quote(self, bid: float, ask: float, mid: float) -> None:
        if self.unwinding:
            self.quote_unwind(bid, ask, mid)
            return
        if (self.max_hold is not None and self.position_opened is not None
                and self.time >= self.position_opened + self.max_hold):
            # Held too long: stop waiting for the lean to work and get out.
            self.quote_unwind(bid, ask, mid, "max_hold")
            return
        if self.sigma is None:
            return
        if not self.skew_logged:
            self.skew_logged = True
            skew = self.cap * self.gamma * self.sigma ** 2 * self.horizon_samples
            self.debug(f"skew at inventory cap = {skew / mid * 1e4:.1f} bps of mid (scale gamma to tune)")
        q = self.portfolio[self._symbol].quantity - self.target_qty
        reservation = self.fair_price(bid, ask, mid) - q * self.gamma * self.sigma ** 2 * self.horizon_samples
        half = max(self.min_half_spread * mid, self.spread_vol_mult * self.sigma)

        # Round away from mid, then clamp so neither quote would cross the book.
        bid_price = min(self.round_down(reservation - half, self.tick), ask - self.tick)
        ask_price = max(self.round_up(reservation + half, self.tick), bid + self.tick)
        if self.stay_outside_spread:
            # Never improve the market: join or sit behind the best bid/ask, so we
            # aren't the first order hit when the price is about to move.
            bid_price = min(bid_price, bid)
            ask_price = max(ask_price, ask)

        # After a fill, leave that side empty for `fill_cooldown`: fills cluster
        # during a move (buy, buy, buy as the price falls).
        want_bid = q < self.cap and self.time >= self.last_bid_fill + self.fill_cooldown
        want_ask = q > -self.cap and self.time >= self.last_ask_fill + self.fill_cooldown
        if self.is_crypto:
            # Cash account: a bid needs the USD, an ask needs the coins.
            usd = self.portfolio.cash_book["USD"].amount
            coin = self.portfolio[self._symbol].quantity
            want_bid = want_bid and usd >= self.order_qty * bid_price * (1 + self.fee_frac)
            want_ask = want_ask and coin >= self.order_qty
        self.bid_ticket = self.manage_side(self.bid_ticket, self.order_qty, bid_price if want_bid else None, mid)
        self.ask_ticket = self.manage_side(self.ask_ticket, -self.order_qty, ask_price if want_ask else None, mid)

    def fair_price(self, bid: float, ask: float, mid: float) -> float:
        # Micro-price: weight toward the side with less size waiting, since that
        # side is more likely to be taken out next (5,000 bid vs 200 offered
        # means the price is more likely to tick up).
        if self.price_reference != "micro":
            return mid
        security = self.securities[self._symbol]
        bid_size, ask_size = float(security.bid_size), float(security.ask_size)
        if bid_size <= 0 or ask_size <= 0:
            return mid
        return (bid * ask_size + ask * bid_size) / (bid_size + ask_size)

    def quote_unwind(self, bid: float, ask: float, mid: float, tag: str = "unwind") -> None:
        # Before the close (or after `max_hold`): only work the side that reduces
        # inventory, joining the best bid (short) or best ask (long) as a maker,
        # and follow it tick by tick.
        q = float(self.portfolio[self._symbol].quantity) - self.target_qty
        size = self.round_down(abs(q), self.lot)
        buy_price = bid if q < 0 and size > 0 else None
        sell_price = ask if q > 0 and size > 0 else None
        tolerance = self.tick / 2
        self.bid_ticket = self.manage_side(self.bid_ticket, size, buy_price, mid, tag, tolerance)
        self.ask_ticket = self.manage_side(self.ask_ticket, -size, sell_price, mid, tag, tolerance)

    def manage_side(self, ticket, quantity: float, price, mid: float, tag: str = "", tolerance=None):
        if tolerance is None:
            tolerance = self.requote * mid
        if ticket is not None:
            if ticket.status in (OrderStatus.FILLED, OrderStatus.CANCELED, OrderStatus.INVALID):
                ticket = None
            elif (price is not None and abs(float(ticket.quantity) - quantity) < self.lot / 2
                  and abs(float(ticket.get(OrderField.LIMIT_PRICE)) - price) <= tolerance):
                return ticket
            else:
                ticket.cancel("requote")
                ticket = None
        if price is None:
            return None
        return self.limit_order(self._symbol, quantity, round(price, 10), tag=tag,
                                order_properties=self.order_properties())

    def order_properties(self):
        if not self.is_crypto:
            return None
        properties = KrakenOrderProperties()
        properties.post_only = True
        properties.fee_in_quote = True
        return properties

    def on_order_event(self, order_event: OrderEvent) -> None:
        if order_event.status not in (OrderStatus.FILLED, OrderStatus.PARTIALLY_FILLED):
            return
        fee = float(self.portfolio.cash_book.convert_to_account_currency(order_event.order_fee.value).amount)
        market_bid, market_ask = self.market_quote()
        mid = (market_bid + market_ask) / 2

        # Match setup and flatten fills by tag: in backtests a market order fills
        # inside market_order(), before its ticket is returned.
        tag = self.transactions.get_order_by_id(order_event.order_id).tag
        trigger = self.fill_model.triggers.pop(order_event.order_id, None)
        if tag == "setup":
            if order_event.status == OrderStatus.FILLED:
                self.finish_setup(mid)
            return
        self.fees += fee
        qty = float(order_event.fill_quantity)
        self.track_position_age(qty)
        if tag == "flatten":
            self.flatten_fills += 1
            return

        price = float(order_event.fill_price)
        self.spread_pnl += (mid - price) * qty  # buy below mid / sell above mid is positive
        if tag == "unwind":
            self.unwind_fills += 1
            return
        if tag == "max_hold":
            self.max_hold_fills += 1
            return
        if qty > 0:
            self.bid_fills += 1
            self.last_bid_fill = self.time
        else:
            self.ask_fills += 1
            self.last_ask_fill = self.time
        notional = abs(price * qty)
        bps = (mid - price) * qty / notional * 1e4
        self.markout_bps[0].append(bps)
        self.markout_usd[0] += (mid - price) * qty
        quote_ok = trigger[2] if trigger is not None else True
        self.markout_split[quote_ok][0].append(bps)
        for h, pending in self.markout_pending.items():
            pending.append((self.time + timedelta(seconds=h), price, qty, notional, quote_ok))
        if trigger is not None:
            trigger_price, source, _ = trigger
            self.log(f"FILL | {'buy' if qty > 0 else 'sell'} | limit {price:.2f} | trigger {trigger_price:.2f} "
                     f"{source} | market {market_bid:.2f} / {market_ask:.2f} | "
                     f"edge vs mid {bps:+.1f} bps | market backed {'yes' if quote_ok else 'no'} |")

    def track_position_age(self, fill_qty: float) -> None:
        # The clock for `max_hold` starts when a position opens from flat (or flips
        # sign); adding to a position doesn't reset it.
        q = float(self.portfolio[self._symbol].quantity) - self.target_qty
        before = q - fill_qty
        if abs(q) < self.lot / 2:
            self.position_opened = None
        elif abs(before) < self.lot / 2 or (q > 0) != (before > 0):
            self.position_opened = self.time

    def plot_state(self, mid: float) -> None:
        q = float(self.portfolio[self._symbol].quantity) - self.target_qty
        self.plot("Inventory", "q", q)
        self.plot("Inventory", "+cap", self.cap)
        self.plot("Inventory", "-cap", -self.cap)
        pnl = self.pnl_breakdown(mid)
        for name in ("total", "spread", "inventory", "hold", "fees"):
            self.plot("PnL", name, pnl[name])
        self.plot("Fills", "bid", self.bid_fills)
        self.plot("Fills", "ask", self.ask_fills)
        for h, usd in self.markout_usd.items():
            self.plot("Markouts", f"{h}s", usd)

    def pnl_breakdown(self, mid: float) -> dict:
        total = float(self.portfolio.total_portfolio_value) - self.base_equity
        hold = self.target_qty * (mid - self.base_mid)
        return {
            "total": total,
            "spread": self.spread_pnl,
            "hold": hold,
            "fees": self.fees,
            "inventory": total - self.spread_pnl - hold + self.fees,
        }

    def setup_cost(self) -> float:
        # Fee plus half-spread paid by the setup market buy (0 when starting flat).
        return self.initial_cash - self.base_equity

    def on_end_of_algorithm(self) -> None:
        if self.target_qty is None:
            self.log(f"RESULT | {self._symbol.value} | {self.fill_mode} | no setup (no quote data in range?)")
            return
        bid, ask = self.market_quote()
        pnl = self.pnl_breakdown((bid + ask) / 2)
        for name, value in pnl.items():
            self.set_runtime_statistic(f"PnL {name}", f"{value:,.2f}")
        self.set_runtime_statistic("Bid fills", str(self.bid_fills))
        self.set_runtime_statistic("Ask fills", str(self.ask_fills))
        self.set_runtime_statistic("Max hold fills", str(self.max_hold_fills))
        self.set_runtime_statistic("Off-exchange trades skipped", str(self.fill_model.excluded_trades))
        self.set_runtime_statistic("Quote ticks seen by fill model", str(self.fill_model.quote_ticks))
        avg_spread = self.spread_bps_sum / self.spread_samples if self.spread_samples else float("nan")
        self.set_runtime_statistic("Avg market spread bps", f"{avg_spread:.2f}")
        self.log(f"Average market spread while quoting: {avg_spread:.2f} bps "
                 f"({'NBBO from per-exchange quotes' if self.nbbo is not None else 'security bid/ask'}"
                 f"{f', {self.nbbo.stale_dropped} stale quotes dropped' if self.nbbo is not None else ''})")
        self.log(f"Off-exchange trades skipped by the fill model: {self.fill_model.excluded_trades} "
                 f"(all-ticks cache read {'ok' if self.fill_model.get_all_ticks else 'unavailable, latest tick only'})")
        fills = self.bid_fills + self.ask_fills
        fee_bps = self.fee_frac * 1e4
        self.log("RESULT | symbol | fill_mode | total | spread | inventory | hold | fees | "
                 "bid fills | ask fills | unwind fills | flatten fills | setup cost |")
        self.log(f"RESULT | {self._symbol.value} | {self.fill_mode} | {pnl['total']:,.2f} | {pnl['spread']:,.2f} | "
                 f"{pnl['inventory']:,.2f} | {pnl['hold']:,.2f} | {pnl['fees']:,.2f} | "
                 f"{self.bid_fills} | {self.ask_fills} | {self.unwind_fills} | {self.flatten_fills} | "
                 f"{self.setup_cost():,.2f} |")
        # Average edge per quote fill, measured at fill and h seconds later, vs
        # the fee per fill. A markout that stays above the fee is real edge.
        self.log(f"MARKOUT | horizon | fills scored | avg bps per fill | total USD |  (fee per fill {fee_bps:.1f} bps, "
                 f"{fills} quote fills)")
        for h, values in self.markout_bps.items():
            avg = sum(values) / len(values) if values else float("nan")
            self.log(f"MARKOUT | {h}s | {len(values)} | {avg:+.2f} | {self.markout_usd[h]:,.2f} |")
            self.set_runtime_statistic(f"Markout {h}s bps", f"{avg:+.2f}")
        confirmed = len(self.markout_split[True][0])
        self.set_runtime_statistic("Quote-confirmed fills", f"{confirmed} of {fills}")
        self.log(f"MARKOUT SPLIT | horizon | quote-confirmed fills | avg bps | print-only fills | avg bps |")
        for h in self.markout_bps:
            parts = []
            for ok in (True, False):
                values = self.markout_split[ok][h]
                parts.append(f"{len(values)} | {sum(values) / len(values) if values else float('nan'):+.2f}")
            self.log(f"MARKOUT SPLIT | {h}s | {parts[0]} | {parts[1]} |")
            if h in (0, 300):
                for ok, label in ((True, "confirmed"), (False, "print-only")):
                    values = self.markout_split[ok][h]
                    avg = sum(values) / len(values) if values else float("nan")
                    self.set_runtime_statistic(f"Markout {h}s {label}", f"{avg:+.2f}")

    @staticmethod
    def round_down(value: float, step: float) -> float:
        return math.floor(value / step + 1e-9) * step

    @staticmethod
    def round_up(value: float, step: float) -> float:
        return math.ceil(value / step - 1e-9) * step

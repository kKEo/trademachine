"""SignalEngine: the only place where data, strategies, risk and broker meet.

Flow per event:
    provider.stream() -> Tick/Bar
        -> BarAggregator (per symbol, per strategy timeframe)
        -> Strategy.on_bar / on_tick -> Signal
        -> SignalSink (log, callbacks, event bus)
        -> [execute mode] target position -> OrderRequest -> RiskManager -> Broker

Bar sources: ticks drive a symbol's aggregators only until the provider pushes its own bars
for that symbol; from then on provider bars win. Alpaca pushes both quotes and 1-minute bars,
and feeding both into one aggregator would hand every bucket to the strategy twice.

Observability: when an ``EventBus`` is given, the engine publishes signals, their outcomes,
orders, completed bars, throttled quotes and periodic account snapshots to it. Publishing never
blocks; without a bus the engine behaves exactly as before.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Awaitable
from uuid import uuid4

from .bars import BarAggregator
from .events import (
    BarEvent,
    Event,
    EventBus,
    OrderEvent,
    OutcomeKind,
    QuoteEvent,
    SignalEvent,
    SignalOutcome,
    SnapshotEvent,
    StatusEvent,
)
from .interfaces import Broker, MarketDataProvider
from .models import (
    Account,
    Bar,
    Order,
    OrderRequest,
    OrderStatus,
    OrderType,
    Position,
    Side,
    Signal,
    SignalKind,
    Tick,
    Timeframe,
    utcnow,
)
from .risk import RiskManager
from .strategies import Strategy

log = logging.getLogger("tradesignals.engine")

SignalCallback = Callable[[Signal], Awaitable[None] | None]
TickCallback = Callable[[Tick], None]

#: How many signals/orders the engine keeps in memory; the store holds the full history.
MAX_HISTORY = 1000
#: An order still open after this many seconds is re-read from the broker before the next order.
OPEN_ORDER_RECHECK_SEC = 30.0
#: ...and forgotten after this many seconds if the broker cannot tell us about it.
OPEN_ORDER_FORGET_SEC = 600.0
#: How long an exit waits for the broker to confirm that a resting order is cancelled, and how often it asks.
CANCEL_CONFIRM_SEC = 3.0
CANCEL_POLL_SEC = 0.25
#: A strategy's exit that failed is tried again after this long, doubling up to the maximum.
EXIT_RETRY_FIRST_SEC = 5.0
EXIT_RETRY_MAX_SEC = 300.0
EXIT_RETRY_CHECK_SEC = 1.0
#: How long the kill switch waits for an order that is being submitted, before it cancels again.
KILL_WAIT_SEC = 5.0

NO_POSITIONS = (
    "the broker did not return reliable positions, so nothing was sent; "
    "check the connection and try again, or use the broker's app"
)


class ActionRefused(Exception):
    """An operator action (halt, flatten, manual order, ...) cannot be carried out in this state."""


class KillSwitchIncomplete(RuntimeError):
    """The kill switch halted and stopped the engine, but some orders may still be open."""


@dataclass(slots=True)
class _ExitRetry:
    """A strategy's exit that did not reach the broker, or that the broker refused."""

    sig: Signal
    signal_id: str | None
    attempts: int
    due: float  # time.monotonic()
    client_order_id: str | None  # reused, so that a broker which did get the first try refuses a second
    strategy: Strategy | None  # the very instance that signalled: names are not unique


class SignalEngine:
    def __init__(
        self,
        data: MarketDataProvider,
        strategies: list[Strategy],
        broker: Broker | None = None,
        risk: RiskManager | None = None,
        execute: bool = False,
        default_qty: float = 1.0,
        on_signal: SignalCallback | None = None,
        warmup: bool = True,
        on_tick: TickCallback | None = None,
        bus: EventBus | None = None,
        snapshot_interval: float = 10.0,
        quote_interval: float = 1.0,
    ):
        self.data = data
        self.strategies = list(strategies)
        self._strategy_ids: dict[str, Strategy] = {}  # stable handle per running strategy, e.g. "sma_cross-1"
        self._strategy_seq: dict[str, int] = {}
        self._paused: set[str] = set()
        for st in self.strategies:
            self._register(st)
        self.broker = broker
        self.risk = risk
        self.execute = execute and broker is not None
        self.default_qty = default_qty
        self.on_signal = on_signal
        self.on_tick = on_tick  # e.g. feed PaperBroker.mark; called for every tick before strategies
        self.warmup = warmup
        self.bus = bus
        self.snapshot_interval = snapshot_interval  # seconds between account snapshots / heartbeats
        self.quote_interval = quote_interval  # at most one QuoteEvent per symbol in this many seconds
        self.started_at: datetime | None = None
        self.running = False

        self.symbols = sorted({s for st in strategies for s in st.symbols})
        self.last_tick: dict[str, Tick] = {}
        self.signals: list[Signal] = []
        self.orders: list[Order] = []
        self._aggs: dict[tuple[str, Timeframe], BarAggregator] = {}
        self._ticks_build_bars = not getattr(data, "pushes_bars", False)
        self._bar_symbols: set[str] = set()  # symbols seen pushing bars (safety net for undeclared providers)
        self._positions: dict[str, Position] = {}
        self._account: Account | None = None
        self._stop = asyncio.Event()
        self._quote_sent: dict[str, float] = {}
        self._open_orders: dict[str, Order] = {}  # orders in flight: submitted, not yet terminal
        self._order_lock = asyncio.Lock()  # one sizing-and-submit at a time (signals, flatten, manual)
        self._early: dict[str, Order] = {}  # latest update of orders we do not track (yet), see _submit
        self._exit_retries: dict[str, _ExitRetry] = {}  # symbol -> exit to try again
        self._exit_orders: dict[str, _ExitRetry] = {}  # strategy exits in flight, by order id
        self._unanswered: dict[str, tuple[OrderRequest, float]] = {}  # failed submits that may have got through
        self._killed = False
        self.feed_error: Exception | None = None  # why the data stream failed, if it did

    # ------------------------------------------------------------------ lifecycle
    async def run(self) -> None:
        tasks: list[asyncio.Task] = []
        try:
            await self.data.connect()
            if self.broker:
                await self.broker.connect()
                await self._refresh_broker_state()
                self._begin_loss_baseline()
            if self.warmup:
                await self._warmup()
            await self.data.subscribe(self.symbols)
            log.info(
                "engine running: symbols=%s strategies=%s execute=%s qty=%s",
                self.symbols,
                [st.name for st in self.strategies],
                self.execute,
                self.default_qty,
            )
            self.started_at, self.running = utcnow(), True
            self._publish_state()

            tasks.append(asyncio.create_task(self._consume_data()))
            if self.broker:
                tasks.append(asyncio.create_task(self._consume_order_updates()))
            if self.execute:
                tasks.append(asyncio.create_task(self._retry_exits()))
            if self.bus:
                tasks.append(asyncio.create_task(self._heartbeat()))
            await self._stop.wait()
        finally:
            for t in tasks:
                t.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            self.running = False
            if self.bus and self.started_at is not None:
                if self.broker:
                    await self._refresh_broker_state()  # final snapshot: the state the run ended in
                self._publish_state()
            for provider in (self.data, self.broker):
                try:
                    if provider:
                        await provider.close()
                except Exception:  # noqa: BLE001 - a failed goodbye must not turn a clean stop into a failure
                    log.warning("closing the %s connection failed", provider.name, exc_info=True)
            log.info("engine stopped")

    def stop(self) -> None:
        self._stop.set()

    @property
    def killed(self) -> bool:
        """True once the kill switch was pulled: this engine must not be started again automatically."""
        return self._killed

    async def kill_switch(self) -> None:
        """Halt risk, cancel open orders, stop the loop. Positions are NOT flattened.

        Raises ``KillSwitchIncomplete`` when orders may still be open; the engine stops regardless.
        """
        log.warning("KILL SWITCH: halting risk, cancelling open orders, stopping")
        self._killed = True  # from here on _submit() refuses everything, exits included
        self._exit_retries.clear()
        submitting = self._order_lock.locked()
        if self.risk:
            self.risk.halt("kill switch")
        self._publish_state()
        try:
            if self.broker:
                problem = await self._cancel_all()
                if submitting:  # that order may reach the broker after the first cancel
                    stuck = ""
                    try:
                        async with asyncio.timeout(KILL_WAIT_SEC), self._order_lock:
                            pass
                    except TimeoutError:
                        stuck = "an order was still being submitted"
                    problem = await self._cancel_all() or stuck
                if problem:
                    log.error("KILL SWITCH incomplete: %s", problem)
                    raise KillSwitchIncomplete(
                        "Trading is halted and the engine is stopping, but some orders may still be open "
                        f"({problem}). Check your open orders in the broker's app and cancel them there."
                    )
        finally:
            self.stop()

    async def _cancel_all(self) -> str:
        """Cancel every open order. Returns what went wrong, or an empty string."""
        assert self.broker is not None
        try:
            await self.broker.cancel_all()
        except Exception as e:  # noqa: BLE001
            return str(e) or type(e).__name__
        return ""

    # ------------------------------------------------------------------ operator controls
    @property
    def halted(self) -> bool:
        return bool(self.risk and self.risk.halted)

    def halt(self, reason: str = "halted by operator") -> None:
        """Stop opening or increasing positions. Orders that reduce a position still go through."""
        if self.risk is None:
            raise ActionRefused("there is no broker, so there is nothing to halt")
        self.risk.halt(reason)
        log.warning("HALT: %s", reason)
        self._publish_state()

    def resume(self) -> None:
        if self.risk is None:
            raise ActionRefused("there is no broker, so there is nothing to resume")
        self.risk.resume()
        self._begin_loss_baseline()
        log.warning("RESUME: trading halt cleared")
        self._publish_state()

    def _begin_loss_baseline(self) -> None:
        """Count losses from now on, not from the first order: held positions can lose before it."""
        if self.risk and self._account:
            self.risk.begin(self._account)

    @property
    def open_orders(self) -> list[Order]:
        """Orders submitted by this engine that have not reached a terminal state."""
        return list(self._open_orders.values())

    async def flatten(self, symbol: str | None = None) -> list[tuple[str, Order | None, str]]:
        """Close one position, or all of them, at market. Works while halted (exits always pass risk).

        Resting orders on a symbol are cancelled first: a take-profit would hold the shares, and a
        buy could reopen the position later. Returns one ``(symbol, order, detail)`` per position
        looked at; ``order`` is None when nothing was sent (already flat, an exit already in flight,
        a resting order that could not be cancelled, or the broker refused).
        """
        if self.broker is None:
            raise ActionRefused("there is no broker, so there are no positions to close")
        results: list[tuple[str, Order | None, str]] = []
        async with self._order_lock:
            await self._reconcile_open_orders()
            if not await self._refresh_broker_state():
                raise ActionRefused(NO_POSITIONS)
            targets = [s for s in self._positions if symbol is None or s == symbol]
            for sym in targets:
                problem = await self._prepare_exit(sym)
                if problem:
                    results.append((sym, None, problem))
                    continue
                pos = self._positions.get(sym)
                if pos is None:
                    results.append((sym, None, "it is already closed"))
                    continue
                remaining = pos.qty + self._pending_qty(sym)
                if abs(remaining) < 1e-9 or (remaining > 0) != (pos.qty > 0):
                    results.append((sym, None, "an order that closes it is already in flight"))
                    continue
                req = OrderRequest(
                    symbol=sym,
                    side=Side.SELL if remaining > 0 else Side.BUY,
                    qty=abs(remaining),
                    note="flatten",
                )
                order, _, detail = await self._submit(req, None)
                if order is not None:
                    self._exit_retries.pop(sym, None)  # the operator's exit replaces the strategy's
                results.append((sym, order, detail))
        if order_sent := [r for r in results if r[1] is not None]:
            log.warning("FLATTEN: %d order(s) sent", len(order_sent))
        return results

    async def submit_manual(self, req: OrderRequest) -> tuple[Order | None, OutcomeKind, str]:
        """Send an operator's order. It takes the same path as a strategy's: risk first."""
        if self.broker is None:
            raise ActionRefused("there is no broker to send an order to")
        if not req.note:
            req.note = "manual"
        async with self._order_lock:
            await self._reconcile_open_orders()
            if not await self._settle(req.symbol):
                return None, OutcomeKind.SUBMIT_FAILED, NO_POSITIONS
            result = await self._submit(req, None)
            if result[0] is not None:
                self._exit_retries.pop(req.symbol, None)  # the operator has taken over
            return result

    async def preview_order(self, req: OrderRequest) -> dict[str, object]:
        """What risk would say to this order right now, without sending it or changing any state."""
        if self.broker is None:
            raise ActionRefused("there is no broker to send an order to")
        await self._refresh_broker_state()
        tick = self.last_tick.get(req.symbol)
        positions = self._positions_with_pending()
        ok, why = (True, "ok")
        if self.risk:
            ok, why = self.risk.check(req, tick, self._exposure(req), self._account, commit=False)
        cur = next((p.qty for p in positions if p.symbol == req.symbol), 0.0)
        price = req.limit_price or (tick.price if tick else None)
        return {
            "ok": ok,
            "why": why,
            "price": price,
            "notional": req.qty * price if price is not None else None,
            "position_before": cur,
            "position_after": cur + (req.qty if req.side == Side.BUY else -req.qty),
        }

    def set_risk_limits(self, **changes: float) -> dict[str, tuple[float, float]]:
        """Change risk limits for the rest of this run. Returns ``{name: (old, new)}`` for what changed."""
        if self.risk is None:
            raise ActionRefused("there is no broker, so no risk limits apply")
        old = self.risk.limits
        new = replace(old, **changes)
        changed = {k: (getattr(old, k), getattr(new, k)) for k in changes if getattr(old, k) != getattr(new, k)}
        self.risk.limits = new
        if changed:
            log.warning("RISK LIMITS changed: %s", ", ".join(f"{k} {a:g} -> {b:g}" for k, (a, b) in changed.items()))
            self._publish_state()
        return changed

    # --- strategies
    def _register(self, st: Strategy) -> str:
        n = self._strategy_seq.get(st.name, 0) + 1
        self._strategy_seq[st.name] = n
        sid = f"{st.name}-{n}"
        self._strategy_ids[sid] = st
        return sid

    def strategy_id(self, st: Strategy) -> str:
        return next(sid for sid, s in self._strategy_ids.items() if s is st)

    def _is_paused(self, st: Strategy) -> bool:
        return bool(self._paused) and any(s is st for sid, s in self._strategy_ids.items() if sid in self._paused)

    def strategy_states(self) -> list[tuple[str, Strategy, bool]]:
        """``(id, strategy, paused)`` for every running strategy, in start order."""
        return [(sid, st, sid in self._paused) for sid, st in self._strategy_ids.items()]

    def _strategy(self, sid: str) -> Strategy:
        try:
            return self._strategy_ids[sid]
        except KeyError:
            raise ActionRefused(f"no strategy '{sid}' is running") from None

    def pause_strategy(self, sid: str) -> None:
        """Ignore a strategy's signals. It keeps receiving bars, so its indicators stay current."""
        self._strategy(sid)
        self._paused.add(sid)
        log.warning("STRATEGY %s paused", sid)
        self._publish_state()

    def resume_strategy(self, sid: str) -> None:
        self._strategy(sid)
        self._paused.discard(sid)
        log.warning("STRATEGY %s resumed", sid)
        self._publish_state()

    async def add_strategy(self, st: Strategy, warmup: bool = True) -> str:
        """Start a strategy on symbols the engine already receives. Returns its id."""
        unknown = [s for s in st.symbols if s not in self.symbols]
        if unknown:
            raise ActionRefused(
                f"{', '.join(unknown)} is not in this session's symbols ({', '.join(self.symbols)}); "
                "restart the engine with it in --symbols"
            )
        if not st.symbols:
            raise ActionRefused("a strategy needs at least one symbol")
        if warmup:
            await self._warmup_one(st)
        sid = self._register(st)
        self.strategies.append(st)
        log.warning("STRATEGY %s added: symbols=%s timeframe=%s", sid, st.symbols, st.timeframe.value)
        self._publish_state()
        return sid

    def remove_strategy(self, sid: str) -> None:
        """Stop a strategy. Its positions stay open; nothing is sold."""
        st = self._strategy(sid)
        self.strategies[:] = [s for s in self.strategies if s is not st]
        del self._strategy_ids[sid]
        self._paused.discard(sid)
        log.warning("STRATEGY %s removed", sid)
        self._publish_state()

    async def cancel_order(self, order_id: str) -> None:
        if self.broker is None:
            raise ActionRefused("there is no broker, so there are no orders to cancel")
        await self.broker.cancel_order(order_id)
        log.warning("CANCEL requested for order %s", order_id)

    # ------------------------------------------------------------------ observability
    @property
    def positions(self) -> list[Position]:
        """Positions as of the last broker refresh."""
        return list(self._positions.values())

    @property
    def account(self) -> Account | None:
        """Account as of the last broker refresh."""
        return self._account

    @property
    def late_events_dropped(self) -> int:
        """Ticks and bars ignored because their bar had already closed, over all aggregators."""
        return sum(a.dropped_late for a in self._aggs.values())

    def _publish(self, ev: Event) -> None:
        if self.bus:
            self.bus.publish(ev)

    def _publish_state(self) -> None:
        if not self.bus:
            return
        if self.broker:
            self.bus.publish(SnapshotEvent(self._account, tuple(self._positions.values())))
        self.bus.publish(
            StatusEvent(
                "running" if self.running else "stopped",
                halted=bool(self.risk and self.risk.halted),
                halt_reason=self.risk.halt_reason if self.risk else "",
            )
        )

    async def _heartbeat(self) -> None:
        """Periodic account snapshot + status, so observers see equity move and know we are alive."""
        while True:
            await asyncio.sleep(self.snapshot_interval)
            try:
                if self.broker:
                    await self._refresh_broker_state()
                    self._begin_loss_baseline()  # only matters if the first account read failed
                self._publish_state()
            except Exception:  # noqa: BLE001 - observability must never stop the engine
                log.exception("heartbeat failed")

    # ------------------------------------------------------------------ warm-up
    async def _warmup(self) -> None:
        for st in self.strategies:
            await self._warmup_one(st)

    async def _warmup_one(self, st: Strategy) -> None:
        if st.warmup_bars <= 0:
            return
        start = utcnow() - timedelta(seconds=st.timeframe.seconds * st.warmup_bars * 3)
        for sym in st.symbols:
            try:
                bars = await self.data.get_bars(sym, st.timeframe, start)
            except Exception as e:  # noqa: BLE001
                log.warning("warmup %s/%s failed: %s", st.name, sym, e)
                continue
            for b in bars[-st.warmup_bars :]:
                st.on_bar(b)  # signals during warm-up are discarded
            if len(bars) < st.warmup_bars:
                log.warning(
                    "warmup %s/%s: only %d of %d bars available; strategy starts cold",
                    st.name,
                    sym,
                    len(bars),
                    st.warmup_bars,
                )
            else:
                log.info("warmup %s/%s: %d bars", st.name, sym, len(bars))

    # ------------------------------------------------------------------ data loop
    async def _consume_data(self) -> None:
        try:
            async for ev in self.data.stream():
                try:
                    if isinstance(ev, Tick):
                        await self._on_tick(ev)
                    elif isinstance(ev, Bar):
                        await self._on_bar(ev)
                except Exception:  # noqa: BLE001
                    log.exception("error handling %s", ev)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            self.feed_error = e
            log.exception("data stream failed; stopping engine")
        finally:
            self.stop()  # end of stream or failure: without data there is nothing to do

    def _agg(self, symbol: str, tf: Timeframe) -> BarAggregator:
        key = (symbol, tf)
        if key not in self._aggs:
            self._aggs[key] = BarAggregator(symbol, tf)
        return self._aggs[key]

    async def _on_tick(self, tick: Tick) -> None:
        self.last_tick[tick.symbol] = tick
        if self.on_tick:
            self.on_tick(tick)
        if self.bus:
            now = time.monotonic()
            if now - self._quote_sent.get(tick.symbol, float("-inf")) >= self.quote_interval:
                self._quote_sent[tick.symbol] = now
                self.bus.publish(QuoteEvent(tick))
        strategies = [st for st in self.strategies if tick.symbol in st.symbols]
        for st in strategies:
            sig = st.on_tick(tick)
            if sig and not self._is_paused(st):
                await self._emit(sig, st.timeframe, st)
        if self._ticks_build_bars and tick.symbol not in self._bar_symbols:
            # One aggregator per (symbol, timeframe), fed once per event; its completed bar goes to
            # every strategy on that timeframe.
            for tf in dict.fromkeys(st.timeframe for st in strategies):
                done = self._agg(tick.symbol, tf).on_tick(tick)
                if done:
                    await self._deliver(done)

    async def _on_bar(self, bar: Bar) -> None:
        if bar.symbol not in self._bar_symbols:
            self._bar_symbols.add(bar.symbol)
            if self._ticks_build_bars:
                log.debug("%s: provider pushes bars; ticks no longer build bars for it", bar.symbol)
        timeframes = dict.fromkeys(st.timeframe for st in self.strategies if bar.symbol in st.symbols)
        for tf in timeframes:
            done = self._agg(bar.symbol, tf).on_bar(bar)
            if done:
                await self._deliver(done)

    async def _deliver(self, bar: Bar) -> None:
        """Hand a completed bar to every strategy that trades its symbol on its timeframe."""
        self._publish(BarEvent(bar))
        for st in list(self.strategies):  # a copy: the console may add or remove strategies meanwhile
            if bar.symbol not in st.symbols or st.timeframe != bar.timeframe:
                continue
            sig = st.on_bar(bar)  # paused strategies keep their indicators current
            if sig and not self._is_paused(st):
                await self._emit(sig, st.timeframe, st)

    # ------------------------------------------------------------------ signals
    async def _emit(self, sig: Signal, timeframe: Timeframe | None = None, strategy: Strategy | None = None) -> None:
        signal_id = uuid4().hex
        self.signals.append(sig)
        del self.signals[:-MAX_HISTORY]
        self._publish(SignalEvent(signal_id, sig, timeframe.value if timeframe else ""))
        log.info("SIGNAL %s %s %s strength=%.2f %s", sig.strategy, sig.symbol, sig.kind.value, sig.strength, sig.reason)
        if self.on_signal:
            r = self.on_signal(sig)
            if asyncio.iscoroutine(r):
                await r
        if self.execute:
            await self._act(sig, signal_id, strategy)

    async def _act(
        self,
        sig: Signal,
        signal_id: str | None = None,
        strategy: Strategy | None = None,
        retry: _ExitRetry | None = None,
    ) -> None:
        assert self.broker is not None
        async with self._order_lock:
            if retry is None:
                self._exit_retries.pop(sig.symbol, None)  # the newest signal decides
                retry = _ExitRetry(sig, signal_id, 0, 0.0, None, strategy)
            elif self._exit_retries.get(sig.symbol) is not retry:
                return  # replaced by a newer decision while waiting for the lock
            elif not self._still_runs(retry.strategy):
                log.warning("EXIT %s given up: its strategy is paused or removed; the position stays", sig.symbol)
                del self._exit_retries[sig.symbol]
                return
            await self._reconcile_open_orders()
            if not await self._settle(sig.symbol):
                self._not_sent(retry, NO_POSITIONS)
                return
            target = {
                SignalKind.LONG: self.default_qty * sig.strength,
                SignalKind.SHORT: -self.default_qty * sig.strength,
                SignalKind.FLAT: 0.0,
            }[sig.kind]
            cur_qty = self._held_qty(sig.symbol)
            if sig.kind == SignalKind.FLAT or (target - cur_qty) * cur_qty < 0:  # leaving, wholly or in part
                problem = await self._prepare_exit(sig.symbol)
                if problem:
                    self._not_sent(retry, problem)
                    return
                cur_qty = self._held_qty(sig.symbol)
            if self._exit_retries.get(sig.symbol) is retry:
                del self._exit_retries[sig.symbol]  # it runs now; a new failure schedules the next one
            delta = round(target - cur_qty, 4)
            if abs(delta) < 1e-9:
                log.info("no-op: %s already at %.2f", sig.symbol, cur_qty)
                self._publish(SignalOutcome(signal_id, OutcomeKind.NO_OP, f"already at {cur_qty:g}"))
                return
            req = OrderRequest(
                symbol=sig.symbol,
                side=Side.BUY if delta > 0 else Side.SELL,
                qty=abs(delta),
                note=f"{sig.strategy}:{sig.kind.value}",
            )
            if retry.client_order_id:
                req.client_order_id = retry.client_order_id
            order, kind, detail = await self._submit(req, signal_id)
            if sig.kind != SignalKind.FLAT:
                return
            if order is None and kind == OutcomeKind.SUBMIT_FAILED:
                self._retry_later(retry, detail, req.client_order_id)
            elif order is not None and order.status == OrderStatus.REJECTED:
                self._retry_later(retry, "the broker rejected the order")
            elif order is not None and not order.status.is_terminal:
                self._exit_orders[order.id] = retry

    # ------------------------------------------------------------------ failed exits
    def _still_runs(self, st: Strategy | None) -> bool:
        return st is None or any(s is st and not paused for _, s, paused in self.strategy_states())

    def _not_sent(self, r: _ExitRetry, why: str) -> None:
        """Record that a signal's order could not even be sized; an exit is tried again later."""
        sig = r.sig
        log.warning("NOT SENT %s %s: %s", sig.symbol, sig.kind.value, why)
        self._publish(SignalOutcome(r.signal_id, OutcomeKind.SUBMIT_FAILED, why))
        if sig.kind == SignalKind.FLAT:
            self._retry_later(r, why, r.client_order_id)

    def _retry_later(self, r: _ExitRetry, why: str, client_order_id: str | None = None) -> None:
        if self._killed:
            return
        wait = min(EXIT_RETRY_FIRST_SEC * 2 ** min(r.attempts, 20), EXIT_RETRY_MAX_SEC)
        self._exit_retries[r.sig.symbol] = replace(
            r, attempts=r.attempts + 1, due=time.monotonic() + wait, client_order_id=client_order_id
        )
        log.warning("EXIT %s failed (%s); trying again in %.0f s", r.sig.symbol, why, wait)

    async def _retry_exits(self) -> None:
        while True:
            await asyncio.sleep(EXIT_RETRY_CHECK_SEC)
            try:
                await self._retry_due_exits()
            except Exception:  # noqa: BLE001 - one bad round must not end the retries
                log.exception("retrying exits failed")

    async def _retry_due_exits(self) -> None:
        for r in list(self._exit_retries.values()):
            if r.due <= time.monotonic():
                await self._act(r.sig, r.signal_id, retry=r)

    # ------------------------------------------------------------------ positions and orders in flight
    def _pending_qty(self, symbol: str) -> float:
        """Signed quantity still to fill on this symbol's market orders.

        Limit orders are left out: they may never fill, so an exit sized as if they had would sell
        shares nobody holds.
        """
        return sum(_unfilled(o) for o in self._open_orders.values() if o.symbol == symbol and not _rests(o))

    def _held_qty(self, symbol: str) -> float:
        """The position once market orders in flight have filled. Without them a second signal
        before the first fill would duplicate the order."""
        cur = self._positions.get(symbol)
        return (cur.qty if cur else 0.0) + self._pending_qty(symbol)

    def _positions_with_pending(self) -> list[Position]:
        """Positions as they will be once every market order in flight has filled."""
        out = {p.symbol: p for p in self._positions.values()}
        for symbol in {o.symbol for o in self._open_orders.values()}:
            _set_qty(out, symbol, self._held_qty(symbol))
        return list(out.values())

    def _exposure(self, req: OrderRequest) -> list[Position]:
        """What risk must judge ``req`` against: the worst case over resting limit orders.

        On the order's own symbol, resting orders on the same side count as filled and those on the
        other side do not, so they neither free room under a cap nor make a sale look like an exit.
        On symbols without a position, a resting order counts as the position it would open.
        """
        out = {p.symbol: p for p in self._positions_with_pending()}
        held = set(out)
        for o in self._open_orders.values():
            if _rests(o) and (o.side == req.side if o.symbol == req.symbol else o.symbol not in held):
                cur = out.get(o.symbol)
                _set_qty(out, o.symbol, (cur.qty if cur else 0.0) + _unfilled(o))
        return list(out.values())

    async def _settle(self, symbol: str) -> bool:
        """Bring the position and this symbol's open orders to one consistent view.

        Positions are read first, orders second: an order that is still unfilled then was unfilled
        in the position too. If one moved, both are read again; otherwise a fill whose push update
        is still queued would count twice. False when the broker gave no usable answer, also about
        a single order: guessing whether it filled could sell shares twice.
        """
        if not await self._resolve_unanswered(symbol):
            return False
        for _ in range(3):
            if not await self._refresh_broker_state():
                return False
            changed = await self._reread_orders(symbol)
            if changed is None:
                return False
            if not changed:
                return True
        return False

    async def _resolve_unanswered(self, symbol: str) -> bool:
        """Find out whether failed submits on the symbol reached the broker. False while unknown."""
        assert self.broker is not None
        for cid, (req, since) in list(self._unanswered.items()):
            if req.symbol != symbol:
                continue
            try:
                found = await self.broker.find_order(cid)
            except Exception as e:  # noqa: BLE001
                if time.monotonic() - since < OPEN_ORDER_FORGET_SEC:
                    log.warning("cannot tell yet whether order %s on %s was placed: %s", cid, symbol, e)
                    return False
                log.warning("giving up on finding order %s on %s: %s", cid, symbol, e)
                found = None
            if self._unanswered.pop(cid, None) and found is not None:  # else an update identified it meanwhile
                self._adopt(found, req)
        return True

    def _adopt(self, o: Order, req: OrderRequest) -> None:
        """Track an order whose submit seemed to fail although the broker has it."""
        log.warning("order %s on %s did reach the broker although its submit failed", o.id, o.symbol)
        self._early.pop(o.id, None)
        if not o.status.is_terminal:
            self._open_orders[o.id] = replace(o, type=req.type)
        r = self._exit_retries.get(req.symbol)
        if r and r.client_order_id == o.client_order_id:
            r.client_order_id = None  # used up: a further try is a new order
            if not o.status.is_terminal:
                self._exit_orders[o.id] = r

    async def _reread_orders(self, symbol: str) -> bool | None:
        """Ask the broker about every open order on the symbol. True when any of them changed, None
        when one could not be read (``_reconcile_open_orders`` forgets it in the end)."""
        assert self.broker is not None
        changed = unread = False
        for o in [o for o in self._open_orders.values() if o.symbol == symbol]:
            try:
                fresh = await self.broker.get_order(o.id)
            except Exception as e:  # noqa: BLE001
                log.warning("could not re-read order %s: %s", o.id, e)
                unread |= o.id in self._open_orders
                continue
            if o.id not in self._open_orders:  # a push update finished it meanwhile
                changed = True
                continue
            changed |= fresh.status.is_terminal or fresh.filled_qty != o.filled_qty
            self._track(fresh)
        return None if unread else changed

    async def _prepare_exit(self, symbol: str) -> str:
        """Cancel the symbol's resting orders and settle. Returns why the exit cannot go ahead, or ''."""
        assert self.broker is not None
        for oid in [o.id for o in self._open_orders.values() if o.symbol == symbol and _rests(o)]:
            log.warning("cancelling resting order %s on %s: the position is being closed", oid, symbol)
            deadline = time.monotonic() + CANCEL_CONFIRM_SEC
            try:
                await self.broker.cancel_order(oid)
            except Exception as e:  # noqa: BLE001 - it may just have filled: the re-read below tells
                log.warning("cancel of order %s failed: %s", oid, e)
                deadline = 0.0
            await self._reread_orders(symbol)
            while oid in self._open_orders and time.monotonic() < deadline:
                await asyncio.sleep(CANCEL_POLL_SEC)
                await self._reread_orders(symbol)
            if oid in self._open_orders:
                return (
                    f"open order {oid} could not be cancelled, so nothing was sent; "
                    "cancel it in the broker's app, then try again"
                )
        return "" if await self._settle(symbol) else NO_POSITIONS

    async def _reconcile_open_orders(self) -> None:
        """Ask the broker about open orders we have not heard of for a while (a lost push update
        must not block trading for ever)."""
        assert self.broker is not None
        now = utcnow()
        for oid, o in list(self._open_orders.items()):
            age = (now - o.ts).total_seconds()
            if age < OPEN_ORDER_RECHECK_SEC:
                continue
            try:
                fresh = await self.broker.get_order(oid)
            except Exception as e:  # noqa: BLE001
                if age > OPEN_ORDER_FORGET_SEC:
                    log.warning("forgetting open order %s after %.0fs: %s", oid, age, e)
                    self._open_orders.pop(oid, None)
                    self._exit_orders.pop(oid, None)
                continue
            if oid in self._open_orders:  # else a push update finished it while we asked
                self._track(fresh)

    def _track(self, order: Order) -> None:
        """Remember an order while it is in flight; forget it once it is terminal."""
        if order.status.is_terminal:
            self._open_orders.pop(order.id, None)
            exit_ = self._exit_orders.pop(order.id, None)
            if exit_ and order.status == OrderStatus.REJECTED:  # a cancel, in contrast, is somebody's decision
                self._retry_later(exit_, "the broker rejected the order")
        elif order.id in self._open_orders or order.source == getattr(self.broker, "name", ""):
            prev = self._open_orders.get(order.id)
            # keep our own submit time (recheck/forget ages are measured from it) and the type we sent
            self._open_orders[order.id] = replace(order, ts=prev.ts, type=prev.type) if prev else order

    def _on_order_update(self, o: Order) -> None:
        if o.id in self._open_orders:
            self._track(o)
            return
        # Not ours, or the reply to our submit is still on its way: keep it for _submit().
        self._early.pop(o.id, None)
        self._early[o.id] = replace(o)
        if len(self._early) > MAX_HISTORY:
            del self._early[next(iter(self._early))]
        if lost := self._unanswered.pop(o.client_order_id, None):
            self._adopt(o, lost[0])

    async def _find_lost(self, req: OrderRequest) -> Order | None:
        """After a failed submit: did the broker get the order anyway? Remembers it when unsure."""
        assert self.broker is not None
        cid = req.client_order_id
        self._unanswered[cid] = (req, time.monotonic())
        found = next((o for o in self._early.values() if o.client_order_id == cid), None)
        if found is None:
            try:
                found = await self.broker.find_order(cid)
            except Exception as e:  # noqa: BLE001
                log.warning("cannot tell whether order %s on %s was placed: %s", cid, req.symbol, e)
        if found is not None:
            self._unanswered.pop(cid, None)
        return found  # None may also mean "not yet": _settle() asks again before the next order

    async def _submit(self, req: OrderRequest, signal_id: str | None) -> tuple[Order | None, OutcomeKind, str]:
        """The one path every order takes: risk check, submit, track, publish.

        Callers hold ``_order_lock`` and have refreshed the broker state. Returns the order (None
        when nothing was sent), what happened, and a human-readable detail.
        """
        assert self.broker is not None
        what = f"{req.side.value} {req.qty:g}"
        if self._killed:
            why = "the kill switch was used and the engine is stopping"
            self._publish(SignalOutcome(signal_id, OutcomeKind.SUBMIT_FAILED, f"{what}: {why}"))
            return None, OutcomeKind.SUBMIT_FAILED, why
        if self.risk:
            ok, why = self.risk.check(req, self.last_tick.get(req.symbol), self._exposure(req), self._account)
            if not ok:
                log.warning("RISK REJECT %s %s %s: %s", req.side.value, req.qty, req.symbol, why)
                self._publish(SignalOutcome(signal_id, OutcomeKind.RISK_REJECT, f"{what}: {why}"))
                if self.risk.halted:
                    self._publish_state()
                return None, OutcomeKind.RISK_REJECT, why
        try:
            order = await self.broker.submit_order(req)
        except Exception as e:  # noqa: BLE001
            log.exception("submit failed for %s", req)
            found = await self._find_lost(req)
            if found is None:
                self._publish(SignalOutcome(signal_id, OutcomeKind.SUBMIT_FAILED, f"{what}: {e}", req.client_order_id))
                return None, OutcomeKind.SUBMIT_FAILED, str(e)
            log.warning("order %s on %s did reach the broker although its submit failed", found.id, req.symbol)
            order = found
        early = self._early.pop(order.id, None)
        if early is not None and not order.status.is_terminal:
            order = early  # the push update overtook the reply, so it is the newer view
        order.type = req.type
        self.orders.append(order)
        del self.orders[:-MAX_HISTORY]
        if not order.status.is_terminal:
            self._open_orders[order.id] = replace(order)  # a copy: adapters may update theirs in place
        self._publish(SignalOutcome(signal_id, OutcomeKind.ORDER, what, req.client_order_id))
        self._publish(OrderEvent(order, origin=req.note, signal_id=signal_id))
        log.info(
            "ORDER %s %s %.4f %s -> %s (%s)",
            order.source,
            order.side.value,
            order.qty,
            order.symbol,
            order.status.value,
            order.id,
        )
        return order, OutcomeKind.ORDER, what

    async def _refresh_broker_state(self) -> bool:
        """Re-read positions and account. True when the positions are fresh (the account may not be)."""
        assert self.broker is not None
        fresh = False
        try:
            self._positions = {p.symbol: p for p in await self.broker.get_positions()}
            fresh = True
            self._account = await self.broker.get_account()
        except Exception as e:  # noqa: BLE001
            log.warning("broker state refresh failed: %s", e)
        return fresh

    async def _consume_order_updates(self) -> None:
        assert self.broker is not None
        try:
            async for o in self.broker.order_updates():
                log.info(
                    "ORDER UPDATE %s %s %s filled=%.4f @ %s",
                    o.symbol,
                    o.side.value,
                    o.status.value,
                    o.filled_qty,
                    o.avg_fill_price,
                )
                self._publish(OrderEvent(o, update=True))
                self._on_order_update(o)
                if o.status.is_terminal:
                    await self._refresh_broker_state()
                    self._publish_state()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            # Positions are re-read before every order anyway, so trading can continue.
            log.exception("order update stream failed; continuing without push updates")


def _rests(o: Order) -> bool:
    return o.type == OrderType.LIMIT


def _unfilled(o: Order) -> float:
    """Signed quantity an order may still add to the position."""
    return (o.qty - o.filled_qty) * (1 if o.side == Side.BUY else -1)


def _set_qty(positions: dict[str, Position], symbol: str, qty: float) -> None:
    cur = positions.get(symbol)
    if abs(qty) < 1e-9:
        positions.pop(symbol, None)
    else:
        positions[symbol] = replace(cur, qty=qty) if cur else Position(symbol, qty, 0.0)

"""Never sell more than is held, always be able to exit: resting orders, lost replies, failed exits, kill switch."""

import asyncio
from dataclasses import replace

import pytest
from console_helpers import Rig
from test_controls import AUTH, TOKEN, RestingBroker, live_engine, sig

from tradesignals import engine as engine_module
from tradesignals.engine import ActionRefused, KillSwitchIncomplete
from tradesignals.events import EventBus, OutcomeKind, SignalOutcome
from tradesignals.models import OrderRequest, OrderStatus, OrderType, Position, Side, SignalKind
from tradesignals.providers.fake import PaperBroker
from tradesignals.risk import RiskLimits


class BookBroker(RestingBroker):
    """Market orders fill at once, limit orders rest until filled or cancelled."""

    def __init__(self, held: float = 0.0, cancel_works: bool = True):
        super().__init__()
        self.cancel_works = cancel_works
        if held:
            self.positions["AAPL"] = Position("AAPL", held, 100.0)

    async def submit_order(self, req):
        order = await super().submit_order(req)
        if req.type == OrderType.MARKET:
            await self.fill(order.id)
        return replace(order)

    async def cancel_order(self, order_id):
        await super().cancel_order(order_id)
        if self.cancel_works:
            self.orders[order_id].status = OrderStatus.CANCELLED

    def qty(self) -> float:
        return self.positions["AAPL"].qty if "AAPL" in self.positions else 0.0

    def market_orders(self):
        return [(r.side, r.qty) for r in self.submitted if r.type == OrderType.MARKET]


def limit(side: Side, qty: float, price: float) -> OrderRequest:
    return OrderRequest("AAPL", side, qty, OrderType.LIMIT, price)


@pytest.fixture(autouse=True)
def quick_waits(monkeypatch):
    monkeypatch.setattr(engine_module, "CANCEL_CONFIRM_SEC", 0.03)
    monkeypatch.setattr(engine_module, "CANCEL_POLL_SEC", 0.01)
    monkeypatch.setattr(engine_module, "KILL_WAIT_SEC", 0.2)


# ---------------------------------------------------------------------- resting orders
async def test_flatten_ignores_a_resting_buy_and_sells_only_what_is_held():
    eng, broker = live_engine(BookBroker(held=3))
    await eng.submit_manual(limit(Side.BUY, 5, 50.0))
    eng.halt("stop")
    [(_, order, _)] = await eng.flatten()
    assert order.qty == 3 and broker.qty() == 0
    assert len(broker.cancelled) == 1 and eng.open_orders == []  # the buy must not reopen the position later


async def test_flat_signal_with_only_a_resting_buy_opens_no_short():
    eng, broker = live_engine(BookBroker())
    await eng.submit_manual(limit(Side.BUY, 5, 50.0))
    eng.halt("stop")
    await eng._emit(sig(SignalKind.FLAT))
    assert broker.market_orders() == [] and broker.qty() == 0


@pytest.mark.parametrize("how", ["flatten", "signal"])
async def test_a_resting_take_profit_does_not_block_an_exit(how):
    eng, broker = live_engine(BookBroker(held=3))
    await eng.submit_manual(limit(Side.SELL, 3, 200.0))
    await (eng.flatten() if how == "flatten" else eng._emit(sig(SignalKind.FLAT)))
    assert broker.market_orders() == [(Side.SELL, 3)] and broker.qty() == 0
    assert len(broker.cancelled) == 1


async def test_exit_is_not_sent_while_a_cancel_is_unconfirmed():
    eng, broker = live_engine(BookBroker(held=3, cancel_works=False))
    await eng.submit_manual(limit(Side.SELL, 3, 200.0))
    [(_, order, detail)] = await eng.flatten()
    assert order is None and broker.market_orders() == []
    assert "could not be cancelled" in detail and "broker's app" in detail  # says what to do


async def test_take_profit_that_fills_during_the_cancel_is_not_sold_twice():
    class FillsFirst(BookBroker):
        async def cancel_order(self, order_id):
            await self.fill(order_id)
            raise RuntimeError("order is already filled")

    eng, broker = live_engine(FillsFirst(held=3))
    await eng.submit_manual(limit(Side.SELL, 3, 200.0))
    await eng.flatten()
    assert broker.market_orders() == [] and broker.qty() == 0


async def test_resting_orders_still_count_towards_the_limits():
    limits = RiskLimits(max_position_qty=6, max_order_notional=10**6, max_quote_age_sec=10**9)
    eng, broker = live_engine(BookBroker(), limits=limits)
    await eng.submit_manual(limit(Side.BUY, 5, 50.0))
    order, kind, why = await eng.submit_manual(OrderRequest("AAPL", Side.BUY, 2))
    assert order is None and kind == OutcomeKind.RISK_REJECT and "position would be 7" in why
    # a resting sell is no promise that shares will be gone: it frees no room
    eng, broker = live_engine(BookBroker(held=5), limits=limits)
    await eng.submit_manual(limit(Side.SELL, 5, 200.0))
    order, kind, _ = await eng.submit_manual(OrderRequest("AAPL", Side.BUY, 2))
    assert order is None and kind == OutcomeKind.RISK_REJECT


async def test_second_sell_on_top_of_a_resting_sell_is_not_an_exempt_exit():
    eng, broker = live_engine(BookBroker(held=3))
    await eng.submit_manual(limit(Side.SELL, 3, 200.0))
    eng.halt("stop")
    order, kind, why = await eng.submit_manual(OrderRequest("AAPL", Side.SELL, 3))
    assert order is None and kind == OutcomeKind.RISK_REJECT and "halted" in why
    assert (await eng.preview_order(OrderRequest("AAPL", Side.SELL, 3)))["ok"] is False


# ---------------------------------------------------------------------- updates and replies out of order
class FillBeforeReply(BookBroker):
    """The push update is handled before submit_order returns its (older) view of the order."""

    async def submit_order(self, req):
        order = await RestingBroker.submit_order(self, req)
        reply = replace(order)
        await self.fill(order.id)
        await asyncio.sleep(0.01)
        return reply


async def test_fill_that_overtakes_the_submit_reply_leaves_no_ghost_order():
    eng, broker = live_engine(FillBeforeReply())
    updates = asyncio.create_task(eng._consume_order_updates())
    await eng._emit(sig(SignalKind.LONG))
    assert eng.open_orders == [] and eng.orders[-1].status == OrderStatus.FILLED
    await eng.flatten()
    assert broker.market_orders() == [(Side.BUY, 3), (Side.SELL, 3)] and broker.qty() == 0
    updates.cancel()


async def test_fill_without_any_update_is_not_counted_twice():
    eng, broker = live_engine(BookBroker())  # nobody consumes the updates: as if they were still queued
    await eng._emit(sig(SignalKind.LONG))
    await eng._emit(sig(SignalKind.FLAT))
    assert broker.market_orders() == [(Side.BUY, 3), (Side.SELL, 3)] and broker.qty() == 0


async def test_nothing_is_sent_from_positions_that_could_not_be_read():
    eng, broker = live_engine(BookBroker(held=3))

    async def down():
        raise RuntimeError("503")

    broker.get_positions = down
    with pytest.raises(ActionRefused, match="broker"):
        await eng.flatten()
    await eng._emit(sig(SignalKind.LONG))
    assert broker.submitted == []


# ---------------------------------------------------------------------- failed exits
class Flaky(BookBroker):
    """Fails the next ``failures`` submits; ``lost`` places the order anyway and loses only the reply."""

    def __init__(self, held=3.0, failures=1, lost=False):
        super().__init__(held=held)
        self.failures, self.lost, self.client_ids = failures, lost, []

    async def submit_order(self, req):
        self.client_ids.append(req.client_order_id)
        if self.failures:
            self.failures -= 1
            if self.lost:
                order = await RestingBroker.submit_order(self, req)
                await self._updates.put(replace(order))
            raise RuntimeError("503")
        return await super().submit_order(req)


def due(eng):
    for r in eng._exit_retries.values():
        r.due = 0.0


async def test_failed_exit_is_retried_until_the_position_is_closed():
    bus = EventBus()
    outcomes = bus.subscribe(types=(SignalOutcome,))
    eng, broker = live_engine(Flaky(failures=2), bus=bus)
    await eng._emit(sig(SignalKind.FLAT))
    await eng._retry_due_exits()
    assert len(broker.client_ids) == 1  # not due yet
    first = eng._exit_retries["AAPL"].due
    due(eng)
    await eng._retry_due_exits()
    assert eng._exit_retries["AAPL"].due > first  # backs off
    due(eng)
    await eng._retry_due_exits()
    assert broker.qty() == 0 and eng._exit_retries == {}
    assert len(set(broker.client_ids)) == 1  # same id: the broker can refuse a duplicate
    kinds = [e.kind for e in iter(outcomes.get_nowait, None)]
    assert kinds == [OutcomeKind.SUBMIT_FAILED, OutcomeKind.SUBMIT_FAILED, OutcomeKind.ORDER]


async def test_retry_is_resized_and_dropped_when_already_flat():
    eng, broker = live_engine(Flaky())
    await eng._emit(sig(SignalKind.FLAT))
    broker.positions["AAPL"] = Position("AAPL", 1, 100.0)
    due(eng)
    await eng._retry_due_exits()
    assert broker.market_orders() == [(Side.SELL, 1)]
    eng, broker = live_engine(Flaky())
    await eng._emit(sig(SignalKind.FLAT))
    broker.positions.clear()
    due(eng)
    await eng._retry_due_exits()
    assert broker.submitted == [] and eng._exit_retries == {}


async def test_exit_whose_reply_was_lost_is_not_sent_twice():
    eng, broker = live_engine(Flaky(lost=True))
    updates = asyncio.create_task(eng._consume_order_updates())
    await eng._emit(sig(SignalKind.FLAT))  # the broker has the order, we only saw an error
    await asyncio.sleep(0.01)
    assert len(eng.open_orders) == 1
    due(eng)
    await eng._retry_due_exits()
    assert len(broker.submitted) == 1
    updates.cancel()


async def test_newer_signal_pause_or_flatten_replaces_the_retry():
    eng, _ = live_engine(Flaky())
    await eng._emit(sig(SignalKind.FLAT))
    await eng._emit(sig(SignalKind.LONG))
    assert eng._exit_retries == {}

    eng, broker = live_engine(Flaky())
    await eng._emit(sig(SignalKind.FLAT))
    eng.pause_strategy("sma_cross-1")
    due(eng)
    await eng._retry_due_exits()
    assert eng._exit_retries == {} and broker.submitted == []

    eng, broker = live_engine(Flaky())
    await eng._emit(sig(SignalKind.FLAT))
    await eng.flatten()
    assert eng._exit_retries == {} and broker.qty() == 0


async def test_exit_rejected_later_by_the_broker_is_retried_but_a_cancelled_one_is_not():
    for status, retried in ((OrderStatus.REJECTED, True), (OrderStatus.CANCELLED, False)):
        broker = RestingBroker()
        broker.positions["AAPL"] = Position("AAPL", 3, 100.0)
        eng, _ = live_engine(broker)
        updates = asyncio.create_task(eng._consume_order_updates())
        await eng._emit(sig(SignalKind.FLAT))
        [o] = eng.open_orders
        await broker._updates.put(replace(o, status=status))
        await asyncio.sleep(0.01)
        assert ("AAPL" in eng._exit_retries) is retried
        updates.cancel()


async def test_failed_entry_is_not_retried():
    eng, _ = live_engine(Flaky(held=0))
    await eng._emit(sig(SignalKind.LONG))
    assert eng._exit_retries == {}


async def test_running_engine_retries_by_itself(monkeypatch):
    from helpers import ticks

    from tradesignals.providers.fake import ReplayProvider

    monkeypatch.setattr(engine_module, "EXIT_RETRY_FIRST_SEC", 0.02)
    monkeypatch.setattr(engine_module, "EXIT_RETRY_CHECK_SEC", 0.01)
    eng, broker = live_engine(Flaky())
    eng.data = ReplayProvider(ticks("AAPL", [100.0] * 500), delay=0.01)
    run = asyncio.create_task(eng.run())
    await asyncio.sleep(0.03)
    await eng._emit(sig(SignalKind.FLAT))
    await asyncio.sleep(0.15)
    assert broker.qty() == 0
    eng.stop()
    await asyncio.wait_for(run, timeout=2)


# ---------------------------------------------------------------------- kill switch
async def test_order_being_submitted_during_the_kill_switch_is_cancelled_too():
    class Slow(RestingBroker):
        def __init__(self):
            super().__init__()
            self.log = []

        async def submit_order(self, req):
            await asyncio.sleep(0.03)
            self.log.append("placed")
            return await super().submit_order(req)

        async def cancel_all(self):
            self.log.append("cancel_all")

    eng, broker = live_engine(Slow())
    first = asyncio.create_task(eng._emit(sig(SignalKind.LONG)))
    await asyncio.sleep(0.005)
    queued = asyncio.create_task(eng.submit_manual(OrderRequest("AAPL", Side.SELL, 1)))
    await asyncio.sleep(0.005)
    await eng.kill_switch()
    await first
    order, _, why = await queued
    assert broker.log == ["cancel_all", "placed", "cancel_all"]
    assert order is None and "kill switch" in why


async def test_kill_switch_reports_orders_that_could_not_be_cancelled():
    rig = Rig(token=TOKEN)

    async def refuse():
        raise RuntimeError("order 55: too late to cancel")

    rig.broker.cancel_all = refuse
    async with rig.client(headers=AUTH) as c:
        r = await c.post("/api/actions/kill-switch", json={"confirm": "STOP"})
    error = r.json()["error"]
    assert r.status_code == 502 and "order 55" in error and "engine is stopping" in error and "broker's app" in error
    assert rig.engine._stop.is_set() and rig.engine.halted
    assert rig.store.audit_log()[0]["result"].startswith("incomplete")
    with pytest.raises(KillSwitchIncomplete):
        await rig.engine.kill_switch()


async def test_orders_know_their_type():
    broker = PaperBroker()
    broker.mark("AAPL", 100.0)
    assert (await broker.submit_order(limit(Side.BUY, 1, 200.0))).type == OrderType.LIMIT
    assert (await broker.submit_order(OrderRequest("AAPL", Side.BUY, 1))).type == OrderType.MARKET

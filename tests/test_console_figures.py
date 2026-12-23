"""The console's money figures: one account at a time, and honest when the audit log cannot be written."""

import asyncio
import time
from datetime import timedelta

import pytest
from console_helpers import Rig
from helpers import T0

from tradesignals.events import OrderEvent, SignalEvent, SnapshotEvent
from tradesignals.models import Account, Bar, Order, OrderStatus, Side, Signal, SignalKind, Timeframe, utcnow

TOKEN = "a-token-for-tests"
AUTH = {"x-console-token": TOKEN, "origin": "http://127.0.0.1:8788"}


def trade(store, run_id, side, qty, price, minute, source="paper", signal_id=None):
    order = Order(
        id=f"{run_id}-{minute}-{side.value}",
        client_order_id="",
        symbol="AAPL",
        side=side,
        qty=qty,
        status=OrderStatus.FILLED,
        filled_qty=qty,
        avg_fill_price=price,
        source=source,
        ts=T0 + timedelta(minutes=minute),
    )
    store.apply(run_id, [OrderEvent(order, signal_id=signal_id)])


def equity_at(store, run_id, value, ts):
    store.apply(run_id, [SnapshotEvent(Account(value, value, value), (), ts=ts)])


@pytest.fixture
async def rig():
    r = Rig(events=[], token=TOKEN)
    yield r
    r.store.close()


async def test_a_new_paper_run_does_not_inherit_the_last_runs_position(rig):
    old = rig.store.start_run(broker="paper", paper=True)
    trade(rig.store, old, Side.BUY, 10, 100.0, 0)  # that run stopped while holding
    trade(rig.store, rig.run_id, Side.BUY, 10, 150.0, 60)
    trade(rig.store, rig.run_id, Side.SELL, 10, 160.0, 61)
    report = await rig.service.trade_report()
    assert (report["stats"]["trades"], report["stats"]["pnl"]) == (1, pytest.approx(100.0))
    assert report["stats"]["open"] == 0, "the old position vanished with its run"
    assert [t["run_ended"] for t in report["trips"]] == [False, True]
    async with rig.client() as c:
        assert "session ended" in (await c.get("/portfolio")).text


async def test_a_real_brokers_position_carries_over_to_the_next_run(rig):
    rig.broker.name = "alpaca"
    first, second = (rig.store.start_run(broker="alpaca", paper=True) for _ in range(2))
    trade(rig.store, first, Side.BUY, 10, 100.0, 0, source="alpaca")
    trade(rig.store, second, Side.SELL, 10, 105.0, 60, source="alpaca")
    [trip] = (await rig.service.trade_report())["trips"]
    assert not trip["open"] and trip["pnl"] == pytest.approx(50.0)


async def test_totals_count_the_connected_account_only(rig):
    trade(rig.store, rig.run_id, Side.BUY, 1, 10.0, 0)
    trade(rig.store, rig.run_id, Side.SELL, 1, 12.0, 1)
    for paper in (True, False):  # the same adapter, two accounts
        run = rig.store.start_run(broker="alpaca", paper=paper)
        trade(rig.store, run, Side.BUY, 1, 10.0, 2, source="alpaca")
        trade(rig.store, run, Side.SELL, 1, 510.0 if paper else 910.0, 3, source="alpaca")
    report = await rig.service.trade_report()
    assert report["stats"]["pnl"] == pytest.approx(2.0) and report["elsewhere"] == 2
    async with rig.client() as c:
        html = (await c.get("/portfolio")).text
    assert "pretend money" in html and "2 trades on other accounts not included" in html
    rig.broker.name, rig.broker.paper = "alpaca", False
    live = await rig.service.trade_report()
    assert live["stats"]["pnl"] == pytest.approx(900.0) and live["account"] == "alpaca (live account)"


async def test_without_a_broker_the_account_that_traded_last_is_shown():
    rig = Rig(events=[], broker=False, execute=False)
    paper, alpaca = rig.store.start_run(broker="paper", paper=True), rig.store.start_run(broker="alpaca", paper=True)
    trade(rig.store, paper, Side.BUY, 1, 10.0, 0)
    trade(rig.store, alpaca, Side.BUY, 1, 10.0, 5, source="alpaca")
    report = await rig.service.trade_report()
    assert report["account"] == "alpaca (paper or demo account)" and len(report["trips"]) == 1
    assert await rig.service.equity() == []
    rig.store.close()


async def test_today_and_the_equity_line_stay_on_one_account(rig):
    now = utcnow()
    other = rig.store.start_run(broker="alpaca", paper=True)
    earlier = rig.store.start_run(broker="paper", paper=True)
    equity_at(rig.store, other, 5_000.0, now - timedelta(seconds=3))
    equity_at(rig.store, earlier, 90_000.0, now - timedelta(seconds=2))  # a new paper run starts afresh
    equity_at(rig.store, rig.run_id, 100_000.0, now)
    rig.engine._account = Account(100_250.0, 0.0, 0.0)
    if now.date() == utcnow().date():
        assert (await rig.service.kpis())["day_pnl"] == pytest.approx(250.0)
    assert [p["value"] for p in await rig.service.equity()] == [100_000.0]
    rig.broker.name = "alpaca"
    assert [p["value"] for p in await rig.service.equity()] == [5_000.0]


async def test_signal_page_shows_its_own_trade_when_the_same_data_was_replayed(rig):
    """Two runs over the same prices raise signals at the same moment."""
    for run, sid, price in ((rig.store.start_run(broker="paper", paper=True), "old", 1.0), (rig.run_id, "new", 2.0)):
        rig.store.apply(run, [SignalEvent(sid, Signal("AAPL", SignalKind.LONG, "sma_cross", T0), "1m")])
        trade(rig.store, run, Side.BUY, 1, price, 0, signal_id=sid)
    for sid, price in (("old", 1.0), ("new", 2.0)):
        assert (await rig.service.signal_detail(sid))["trip"]["entry_price"] == price


# ---------------------------------------------------------------------- audit log
def broken_audit(*a, **k):
    raise OSError("disk full")


async def test_a_done_action_whose_record_fails_is_a_warning_not_an_error(rig):
    rig.store.audit = broken_audit
    async with rig.client(headers=AUTH) as c:
        r = await c.post("/api/actions/halt", json={})
    body = r.json()
    assert r.status_code == 200 and body["ok"] and rig.engine.halted
    assert body["message"].startswith("Trading halted.") and "Do not repeat it" in body["message"]
    assert "disk full" in body["warning"]


async def test_a_refused_action_keeps_its_reason_when_the_record_fails(rig):
    rig.store.audit = broken_audit
    async with rig.client(headers=AUTH) as c:
        r = await c.post("/api/actions/kill-switch", json={"confirm": "no"})
    assert r.status_code == 400 and "Type STOP" in r.json()["error"]


# ---------------------------------------------------------------------- signals report
def bars(n, start=T0):
    return [Bar("AAPL", Timeframe.M1, 1, 1, 1, 100.0 + i, 1, start + timedelta(minutes=i), "t") for i in range(n)]


async def test_a_signal_whose_bar_is_not_stored_has_no_reference_price(rig):
    rig.store.put_bars(bars(5))
    late = Signal("AAPL", SignalKind.LONG, "sma_cross", T0 + timedelta(days=3))
    known = Signal("AAPL", SignalKind.LONG, "sma_cross", T0 + timedelta(minutes=1, seconds=30))
    rig.store.apply(rig.run_id, [SignalEvent("late", late, "1m"), SignalEvent("known", known, "1m")])
    rows = {r["id"]: r for r in await rig.service.analysed_signals()}
    assert rows["late"]["ref"] is None, "a price from days before says nothing about this signal"
    assert rows["known"]["ref"] == 101.0 and rows["known"]["returns"][1] == pytest.approx(100 / 101)
    assert rows["known"]["returns"][5] is None


async def test_a_long_report_does_not_stall_the_engine(rig):
    """The report reads a slow database; the event loop must keep turning meanwhile."""
    original = rig.store.signals

    def slow(**filters):
        time.sleep(0.3)
        return original(**filters)

    rig.store.signals = slow
    turns = 0

    async def heartbeat():
        nonlocal turns
        while True:
            await asyncio.sleep(0.01)
            turns += 1

    beat = asyncio.create_task(heartbeat())
    await rig.service.signal_report()
    beat.cancel()
    assert turns >= 5

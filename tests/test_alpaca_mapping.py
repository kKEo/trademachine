"""Offline tests of the Alpaca adapter's pure mapping helpers (alpaca-py is optional)."""

import asyncio
from enum import Enum
from types import SimpleNamespace

import pytest

from tradesignals.config import ConfigError
from tradesignals.models import OrderStatus, OrderType, Side, Timeframe
from tradesignals.providers.alpaca import _TF, AlpacaBroker, AlpacaData, _check_login, _creds, _enum_value, _to_order


class FakeSide(str, Enum):
    BUY = "buy"
    SELL = "sell"


class FakeStatus(str, Enum):
    FILLED = "filled"
    PENDING_NEW = "pending_new"
    HELD = "held"


class FakeOrder:
    def __init__(self, side, status, qty="3", filled_qty="0", filled_avg_price=None):
        self.id, self.client_order_id, self.symbol = "o-1", "c-1", "AAPL"
        self.side, self.status = side, status
        self.qty, self.filled_qty, self.filled_avg_price = qty, filled_qty, filled_avg_price


def test_str_of_a_str_enum_is_not_its_value():
    assert str(FakeSide.BUY) == "FakeSide.BUY"  # the trap the old mapping fell into
    assert _enum_value(FakeSide.BUY) == "buy"
    assert _enum_value("Buy") == "buy"


@pytest.mark.parametrize(
    "side,expected",
    [
        (FakeSide.BUY, Side.BUY),
        (FakeSide.SELL, Side.SELL),
        ("buy", Side.BUY),
        ("sell", Side.SELL),
    ],
)
def test_to_order_maps_side_from_enum_or_string(side, expected):
    assert _to_order(FakeOrder(side, FakeStatus.FILLED)).side == expected


@pytest.mark.parametrize(
    "status,expected",
    [
        (FakeStatus.FILLED, OrderStatus.FILLED),
        (FakeStatus.PENDING_NEW, OrderStatus.NEW),
        (FakeStatus.HELD, OrderStatus.UNKNOWN),
        ("canceled", OrderStatus.CANCELLED),
    ],
)
def test_to_order_maps_status(status, expected):
    assert _to_order(FakeOrder(FakeSide.BUY, status)).status == expected


def test_to_order_numeric_fields():
    o = _to_order(FakeOrder(FakeSide.BUY, FakeStatus.FILLED, qty="3", filled_qty="3", filled_avg_price="101.5"))
    assert (o.qty, o.filled_qty, o.avg_fill_price, o.source, o.id) == (3.0, 3.0, 101.5, "alpaca", "o-1")
    assert _to_order(FakeOrder(FakeSide.BUY, FakeStatus.FILLED, qty=None)).qty == 0.0


def test_timeframe_units_are_enum_attribute_names():
    assert {unit for unit, _ in _TF.values()} <= {"Minute", "Hour", "Day"}
    assert _TF[Timeframe.M5] == ("Minute", 5)


def test_timeframe_lookup_against_real_alpaca_enum():
    tf_mod = pytest.importorskip("alpaca.data.timeframe")
    for unit, n in _TF.values():
        tf_mod.TimeFrame(n, tf_mod.TimeFrameUnit[unit])  # by name; TimeFrameUnit("Minute") would raise
    assert tf_mod.TimeFrameUnit["Minute"].value == "Min"


def test_creds_paper_flag_is_strict(monkeypatch):
    monkeypatch.setenv("ALPACA_API_KEY", "k")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "s")
    monkeypatch.delenv("ALPACA_PAPER", raising=False)
    assert _creds() == ("k", "s", True)
    monkeypatch.setenv("ALPACA_PAPER", "1")
    assert _creds()[2] is True
    monkeypatch.setenv("ALPACA_PAPER", "false")
    assert _creds()[2] is False
    monkeypatch.setenv("ALPACA_PAPER", "nope")
    with pytest.raises(ValueError):
        _creds()


def test_creds_require_both_keys(monkeypatch):
    monkeypatch.delenv("ALPACA_API_KEY", raising=False)
    monkeypatch.setenv("ALPACA_SECRET_KEY", "s")
    with pytest.raises(ConfigError, match=r"ALPACA_SECRET_KEY.*\.env"):
        _creds()


def test_to_order_maps_the_order_type():
    o = FakeOrder(FakeSide.BUY, FakeStatus.FILLED)
    assert _to_order(o).type == OrderType.MARKET
    o.type = "limit"
    assert _to_order(o).type == OrderType.LIMIT


async def test_cancel_all_raises_when_alpaca_could_not_cancel_an_order():
    class Reply:
        def __init__(self, id, status):
            self.id, self.status = id, status

    class Client:
        replies = [Reply("a", 200), Reply("b", 500)]

        def cancel_orders(self):
            return self.replies

    b = AlpacaBroker.__new__(AlpacaBroker)  # no keys, no network
    b._client = Client()
    with pytest.raises(RuntimeError, match="b"):
        await b.cancel_all()
    Client.replies = [Reply("a", 200)]
    await b.cancel_all()


async def test_find_order_returns_none_only_when_alpaca_says_not_found():
    class ApiError(Exception):
        def __init__(self, status_code):
            self.status_code = status_code

    class Client:
        error = ApiError(404)

        def get_order_by_client_id(self, client_id):
            raise self.error

    b = AlpacaBroker.__new__(AlpacaBroker)
    b._client = Client()
    assert await b.find_order("c-1") is None
    Client.error = ApiError(503)
    with pytest.raises(ApiError):
        await b.find_order("c-1")


# ---------------------------------------------------------------- streams and login (fake alpaca-py clients)
class Refused(Exception):
    def __init__(self, status_code):
        super().__init__("forbidden.")
        self.status_code = status_code


class FakeStream:
    """alpaca-py's stream object; `_run_forever` ends the way the test asks."""

    def __init__(self, end=None):
        self.end = end

    def subscribe_quotes(self, *a): ...

    def subscribe_bars(self, *a): ...

    def subscribe_trade_updates(self, *a): ...

    async def close(self): ...

    async def _run_forever(self):
        if self.end == "never":
            await asyncio.Event().wait()
        if self.end:
            raise self.end


def alpaca_data(end=None) -> AlpacaData:
    data = object.__new__(AlpacaData)
    data._feed, data._stream, data._q, data._task = "iex", FakeStream(end), asyncio.Queue(), None
    return data


@pytest.mark.parametrize("end", [None, ValueError("insufficient subscription")])
async def test_a_stream_task_that_ends_fails_the_stream_after_the_queued_events(end):
    data = alpaca_data(end)
    data._q.put_nowait("tick")
    await data.subscribe(["AAPL"])
    seen = []
    with pytest.raises(ConnectionError, match="ALPACA_FEED=iex") as e:
        async with asyncio.timeout(2):
            async for ev in data.stream():
                seen.append(ev)
    assert seen == ["tick"] and e.value.__cause__ is end


async def test_our_own_close_is_not_reported_as_a_lost_stream():
    data = alpaca_data("never")
    await data.subscribe(["AAPL"])
    await asyncio.sleep(0)
    await data.close()
    await asyncio.sleep(0.01)
    assert data._q.empty()


async def test_order_update_stream_that_ends_is_reported():
    broker = object.__new__(AlpacaBroker)
    broker._client, broker._updates = SimpleNamespace(get_account=lambda: None), FakeStream()
    broker.paper, broker._q, broker._task = True, asyncio.Queue(), None
    await broker.connect()
    with pytest.raises(ConnectionError, match="order update"):
        async with asyncio.timeout(2):
            await anext(broker.order_updates())


@pytest.mark.parametrize("status", [401, 403])
async def test_refused_login_stops_the_start_and_names_the_settings(status):
    def refuse():
        raise Refused(status)

    with pytest.raises(ConfigError, match=f"ALPACA_API_KEY.*HTTP {status}"):  # the body can be an HTML page
        await _check_login(refuse)


async def test_a_login_check_that_cannot_reach_alpaca_does_not_stop_the_start():
    def offline():
        raise OSError("no route to host")

    await _check_login(offline)

"""The exit code is what a supervisor sees: a failure must restart, a deliberate stop must stay stopped."""

import asyncio
import sys
from types import SimpleNamespace

import pytest
from helpers import ticks

from tradesignals import cli
from tradesignals.config import ConfigError
from tradesignals.engine import SignalEngine
from tradesignals.providers.fake import PaperBroker, ReplayProvider
from tradesignals.providers.xtb import XtbData
from tradesignals.store import Store


class DyingFeed(ReplayProvider):
    async def stream(self):
        for ev in self._events:
            yield ev
        raise ConnectionError("socket closed")


class QuietFeed(ReplayProvider):
    async def stream(self):
        await asyncio.Event().wait()
        yield  # pragma: no cover


@pytest.fixture
def run_cli(monkeypatch, tmp_path):
    """Run main() against a fake feed; returns the exit code or message (None: a clean exit 0)."""
    import dotenv

    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **k: False)
    monkeypatch.delenv("TRADESIGNALS_DB", raising=False)
    monkeypatch.chdir(tmp_path)

    def run(data, *extra):
        monkeypatch.setattr(cli, "make_data", lambda name: data)
        monkeypatch.setattr(
            sys, "argv", ["tradesignals", "--data", "alpaca", "--symbols", "AAPL", "--no-warmup", *extra]
        )
        try:
            cli.main()
        except SystemExit as e:
            return e.code
        return None

    return run


def stop_with(monkeypatch, action):
    """Run `action(engine)` as soon as the engine is up."""
    original = SignalEngine.run

    async def run(self):
        async def act():
            while not self.running:
                await asyncio.sleep(0)
            await action(self)

        acting = asyncio.create_task(act())
        await original(self)
        await acting

    monkeypatch.setattr(SignalEngine, "run", run)


def test_lost_feed_exits_non_zero_and_says_what_to_do(run_cli):
    message = run_cli(DyingFeed(ticks("AAPL", [1, 2])))
    first, detail = message.split("\n", 1)
    assert "start it again" in first and "socket closed" not in first
    assert "ConnectionError: socket closed" in detail


def test_feed_that_simply_ends_exits_zero(run_cli):
    assert run_cli(ReplayProvider(ticks("AAPL", [1, 2]))) is None


def test_stop_signal_exits_zero(run_cli, monkeypatch):
    async def stop(engine):
        engine.stop()

    stop_with(monkeypatch, stop)
    assert run_cli(QuietFeed([])) is None


def test_kill_switch_exits_zero_even_when_everything_else_fails(run_cli, monkeypatch):
    """Feed, broker, sockets and database all break around the kill switch: it must still stay stopped."""

    class Broken(PaperBroker):
        async def cancel_all(self):
            raise OSError("offline")

        async def close(self):
            raise OSError("offline")

    async def kill(engine):
        engine.feed_error = ConnectionError("offline")
        with pytest.raises(RuntimeError):
            await engine.kill_switch()

    def disk_full(self, run_id):
        raise OSError("disk full")

    stop_with(monkeypatch, kill)
    monkeypatch.setattr(cli, "make_broker", lambda name: Broken())
    monkeypatch.setattr(Store, "end_run", disk_full)
    assert run_cli(QuietFeed([]), "--broker", "paper", "--db", "run.db") is None


def test_kill_switch_during_a_failing_start_exits_zero(run_cli, monkeypatch):
    async def run(self):
        await self.kill_switch()
        raise OSError("offline")

    monkeypatch.setattr(SignalEngine, "run", run)
    assert run_cli(QuietFeed([])) is None


def test_refused_login_is_shown_as_written_by_the_adapter(run_cli):
    data = QuietFeed([])

    async def refuse():
        raise ConfigError("check ALPACA_API_KEY")

    data.connect = refuse
    assert run_cli(data) == "tradesignals could not start: check ALPACA_API_KEY"


async def test_xtb_hanging_up_is_a_failure_not_the_end_of_the_data():
    async def closed():  # websockets ends the iteration silently on a normal close
        return
        yield

    with pytest.raises(ConnectionError, match="XTB"):
        async for _ in XtbData(SimpleNamespace(stream_ws=closed())).stream():
            pass

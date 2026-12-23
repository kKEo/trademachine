"""What the operator sees when tradesignals cannot start: what to do first, the raw error second."""

import sys

import pytest

from tradesignals import cli
from tradesignals.engine import SignalEngine
from tradesignals.models import utcnow
from tradesignals.providers.fake import ReplayProvider


@pytest.fixture
def start(monkeypatch, tmp_path):
    """Run main() with the given arguments in an empty folder and return the exit message."""
    import dotenv

    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **k: False)  # never read the developer's own .env
    monkeypatch.chdir(tmp_path)
    for name in ("ALPACA_API_KEY", "ALPACA_SECRET_KEY", "XTB_USER_ID", "XTB_PASSWORD", "TRADESIGNALS_DB"):
        monkeypatch.delenv(name, raising=False)

    def run(*args: str) -> str:
        monkeypatch.setattr(sys, "argv", ["tradesignals", *args])
        with pytest.raises(SystemExit) as e:
            cli.main()
        assert isinstance(e.value.code, str), "a message on stderr, exit code 1"
        return e.value.code

    return run


@pytest.fixture
def replay(monkeypatch):
    data = ReplayProvider([])
    monkeypatch.setattr(cli, "make_data", lambda name: data)
    return data


@pytest.mark.parametrize("provider,key", [("alpaca", "ALPACA_SECRET_KEY"), ("xtb", "XTB_PASSWORD")])
def test_missing_keys_say_where_to_put_them(start, provider, key):
    if provider == "alpaca":
        pytest.importorskip("alpaca")
    message = start("--data", provider, "--symbols", "AAPL")
    assert message.startswith("tradesignals could not start") and key in message and ".env" in message


def test_bad_limit_names_the_setting(start, replay, monkeypatch):
    monkeypatch.setenv("RISK_MAX_DAILY_LOSS", "nan")
    message = start("--data", "alpaca", "--broker", "paper", "--symbols", "AAPL")
    assert "RISK_MAX_DAILY_LOSS" in message and "greater than 0" in message


def test_missing_provider_package_says_how_to_install_it(start, monkeypatch):
    def missing(name):
        raise ModuleNotFoundError("No module named 'alpaca'", name="alpaca")

    monkeypatch.setattr(cli, "make_data", missing)
    message = start("--data", "alpaca", "--symbols", "AAPL")
    assert "pip install -e '.[alpaca]'" in message and "No module named 'alpaca'" in message


def test_failed_connection_says_what_to_check_and_keeps_the_raw_error_as_detail(start, replay):
    async def refuse():
        raise OSError("Name or service not known")

    replay.connect = refuse
    message = start("--data", "alpaca", "--symbols", "AAPL")
    first, detail = message.split("\n", 1)
    assert "internet connection" in first and "Name or service" not in first
    assert "Name or service not known" in detail and "-v" in detail


def test_database_that_cannot_be_opened(start, replay, tmp_path):
    message = start("--data", "alpaca", "--symbols", "AAPL", "--db", str(tmp_path))  # a folder, not a file
    assert "--db" in message and str(tmp_path) in message


def test_no_symbols(start, replay):
    assert "--symbols" in start("--data", "alpaca", "--symbols", " , ")


def test_bad_console_port_variable_is_refused_before_anything_starts(start, replay, monkeypatch, tmp_path):
    monkeypatch.setenv("CONSOLE_PORT", "abc")
    assert "CONSOLE_PORT" in start("--data", "alpaca", "--symbols", "AAPL", "--console")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("qty", ["-5", "0", "nan", "inf", "x"])
def test_qty_must_be_a_positive_number(qty, capsys):
    """A negative target would turn LONG into a short; nan passes every risk comparison."""
    with pytest.raises(SystemExit) as e:
        cli.build_parser().parse_args(["--data", "alpaca", "--symbols", "AAPL", f"--qty={qty}"])
    assert e.value.code == 2 and "greater than 0" in capsys.readouterr().err


def test_console_port_flag_range(capsys):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["--data", "alpaca", "--symbols", "AAPL", "--console-port", "70000"])
    assert "65535" in capsys.readouterr().err


def test_errors_after_the_start_keep_their_traceback(replay, monkeypatch):
    async def broken(self):
        self.started_at = utcnow()
        raise RuntimeError("engine bug")

    monkeypatch.setattr(SignalEngine, "run", broken)
    monkeypatch.setattr(sys, "argv", ["tradesignals", "--data", "alpaca", "--symbols", "AAPL", "--no-warmup"])
    monkeypatch.delenv("TRADESIGNALS_DB", raising=False)
    with pytest.raises(RuntimeError, match="engine bug"):
        cli.main()

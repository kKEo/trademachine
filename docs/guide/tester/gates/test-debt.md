# Test debt and untested paths

The suite is green and covers the engine, the risk rules, the paper broker, the console, the exit codes and the offline parts of both adapters. This page lists what it does **not** cover, ranked by what the gap protects, so that the next test is the one that matters most. Each row names the suggested test.

## Untested paths

| Priority | Path | Why it matters | Suggested test |
|---|---|---|---|
| 1 | Live connectivity of `AlpacaData`/`AlpacaBroker` and `XtbSession` (login, subscribe, stream parsing, keep-alive, throttle timing) | the only code that talks to money is exercised by hand only | a recorded-session test: feed `XtbData.stream()` a fake websocket yielding captured `tickPrices` JSON and assert the `Tick`s; time the 0.21 s throttle with a fake clock |
| 2 | Alpaca reconnecting for hours without success | alpaca-py logs each attempt; the engine stays up without prices and raises no alarm | needs a rule first: how long without data in market hours is a failure |
| 3 | Reconnect of the XTB session | not implemented; a test would define the contract | once implemented: a session whose stream raises twice then succeeds, assert resubscribe |
| 6 | Partial fills delivered as several updates | sizing uses the unfilled part of an order; the fakes fill in one step | let `RestingBroker` in `tests/test_controls.py` fill in two steps, with a signal in between |
| 8 | `on_signal` callback: coroutine awaited, Future not awaited, exception drops the order | embedding programs rely on it | three small engine tests with a replay |
| 9 | Signal handlers and the live adapters' wiring in the CLI's `_run()` | the rest of `_run()` is covered with a replay feed (`tests/test_cli_console.py`, `tests/test_cli_startup.py`, `tests/test_exit_code.py`) | start the program in a subprocess on a replay feed, send `SIGTERM`, assert exit 0 |
| 10 | Warm-up overlapping the live bucket | first live bar can duplicate history | replay with history ending inside the current minute; assert one bar per bucket (fails today) |
| 11 | `SMA(0)`, `SmaCross(fast >= slow)`, RSI on a flat series, `Signal.strength` outside 0..1 | silent nonsense instead of an error | parameter-validation tests once validation exists |
| 13 | Models: `Tick.price` preferring `last`, `OrderStatus.is_terminal`, `Timeframe.seconds` | cheap, and they anchor every other test | one parametrised file |
| 14 | Browser scripts of the console (`app.js`, `charts.js`) | live updates, the action forms and the charts run only in a browser; a broken script leaves pages static but server tests green | a headless-browser smoke test against `scripts/console-demo.py`: open each page, assert no console error and that a quote updates the tape |
| 15 | Long-lived event streams of the console across a shutdown | a browser tab left open must not delay the exit | keep `/events` open in `tests/test_cli_console.py` and stop the engine |
| 17 | The deployment: playbook, container unit, restart policy, `make vm-backup` | tried by hand on a test container; the suite checks the files only (`tests/test_deployment.py`) | run the playbook in CI against a systemd container |
| 16 | Console actions against Alpaca paper and XTB demo | flatten, cancel and manual orders are tested on the in-memory brokers only | recorded-session tests once the adapters have them (see row 1) |

## Weak spots in existing tests

- `tests/test_engine.py::test_execute_mode_trades_paper_broker` asserts that buys and sells alternate and quantities equal 3; it does not assert the final position or the number of orders, so an extra duplicated order would not fail it.
- `tests/test_engine.py::test_risk_rejects_oversized_order` asserts `orders == []` without checking the reject reason; a rejection for an unrelated reason passes too. The direct rule tests in `tests/test_risk.py` cover the reasons.
- `tests/test_engine.py::test_warmup_uses_history` asserts on private strategy state (`_slow["AAPL"].ready`); a public "ready" property would make it honest.
- Adapter tests use hand-written fakes (`FakeSession`), not recorded protocol traffic; a drift in the real API would not be caught.
- Nothing enforces the architecture rule that the engine and strategies never import a provider module; a test walking `ast` imports under `tradesignals/` would take ten lines.

## Reading the gaps against the product

The operator guide's [Known gaps and roadmap](../../operator/develop/known-gaps.md) lists the product-level side of the same gaps (H4, H7, M3). When you fix one, write the test from this table first; it will fail, then pass, and the row can be deleted here.

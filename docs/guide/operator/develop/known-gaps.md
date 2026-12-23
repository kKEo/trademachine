# Known gaps and roadmap

This chapter is the consolidated, severity-ranked list of what the code base gets wrong or does not do, found while reading every file for this documentation. Each entry has a status tag and a code pointer so that it can be checked, fixed and ticked off. Items fixed during the documentation pass are listed at the end so that nobody hunts for them.

Status tags: **verified in code**, **library** (verified against library source), **spec** (from third-party copies of the xAPI spec), **unverified**.

## High: can lose money or hide a failure

| # | Finding | Where | Status |
|---|---|---|---|
| H1 | **Fixed.** Orders that only reduce a position (without flipping it) now bypass every risk rule, so a halt, the notional cap or a stale quote can no longer block an exit; the console can flatten one or all positions. Nothing flattens automatically. | `reduces_position()` in `tradesignals/risk.py` | fixed (`tests/test_risk.py::test_halt_blocks_new_risk_but_never_an_exit`) |
| H2 | **Fixed.** Market orders in flight count in sizing; resting limit orders count only towards the risk limits and are cancelled before an exit. A fill whose update overtakes the submit reply is not counted twice. An open order the broker stops reporting is re-read after 30 seconds and forgotten after ten minutes. Still open: orders placed by an earlier run or in the broker's app are not tracked, so they are neither counted nor cancelled before an exit. | `tradesignals/engine.py:712`, `tradesignals/engine.py:725` | fixed (`tests/test_controls.py::test_second_signal_before_the_fill_does_not_duplicate_the_order`, `tests/test_order_safety.py`) |
| H3 | **Mostly fixed.** The kill switch is reachable from the admin console and the terminal UI (typed confirmation, audited); there is still no CLI flag or signal for it, and `SIGINT`/`SIGTERM` remain a plain stop. Its `cancel_all()` is a no-op on paper, account-wide on Alpaca (cancels orders the engine never placed), pending-only on XTB; it never flattens (the console has a separate flatten). | `tradesignals/engine.py:221-251`, `tradesignals/providers/alpaca.py:278`, `tradesignals/providers/xtb.py:362` | verified in code (`tests/test_controls.py::test_console_kill_switch_needs_the_typed_word_and_stops_the_engine`) |
| H4 | **Partly fixed.** A lost price stream now always ends the run with exit code 1, so a service manager can restart it: the Alpaca stream task is watched, and XTB closing the socket counts as a failure. Still open: XTB does not reconnect, `XtbSession` logs `xtb ping failed` forever when a dead connection is not reported as closed, and nothing raises an alarm while alpaca-py keeps retrying. | `_watch()` in `tradesignals/providers/alpaca.py`, `XtbData.stream()` | fixed part: `tests/test_exit_code.py`, `tests/test_alpaca_mapping.py::test_a_stream_task_that_ends_fails_the_stream_after_the_queued_events` |
| H5 | The engine treats any position in a traded symbol as its own and corrects it towards the target, including positions opened by hand or by another program. The open-positions cap counts every position on the account. | `tradesignals/engine.py:610`, `tradesignals/risk.py:78` | verified in code |
| H6 | XTB's public xAPI is reported discontinued (14 March 2025) by third-party client libraries; the official documentation host no longer resolves. The adapter is tested offline only. | external | unverified |
| H7 | **Mostly fixed.** The deployed container restarts only after a failure, so it stays stopped after the kill switch. Still open: a reboot or a deploy starts it again, and any restart, also one after a lost price stream, clears a trading halt. Harmless while the VM runs signal-only. | `ansible/roles/tradesignals/templates/tradesignals.container.j2` | `tests/test_exit_code.py::test_kill_switch_exits_zero_even_when_everything_else_fails`; the restart policy was tried by hand on a systemd test container, not on a real VM |
| H8 | **Fixed.** Trades are paired within one account: broker, and paper or live. The built-in paper broker starts empty, so its trades are paired within one run. Totals, "Today" and the equity line cover the connected account only. Still open: two accounts at the same broker, both paper or both live, look like one, and a position opened before the database existed is unknown, so the sale that closes it is counted as a short. | `Store.fills()`, `ConsoleService.trade_report()` | fixed (`tests/test_console_figures.py`) |

## Medium: wrong numbers or surprising behaviour

| # | Finding | Where | Status |
|---|---|---|---|
| M1 | **Partly fixed.** The loss limit counts from the account value read at startup, or when trading is resumed, no longer from the first order (`tests/test_controls.py::test_loss_before_the_first_order_counts`). It is still per run, not per calendar day, and is only checked when an order wants to add risk. | `tradesignals/risk.py:42` | verified in code |
| M2 | The loss rule is skipped while the account is unknown, and a failed account refresh keeps the old account (fail open). Positions no longer fail open: without fresh ones no order is sent. | `tradesignals/risk.py:79`, `tradesignals/engine.py:941` | verified in code |
| M3 | Warm-up is anchored to the wall clock, so history is short near the open; warm-up may include the bucket in progress and the first live bar can be partial or duplicate it (no de-duplication by `start`). | `tradesignals/engine.py:508` | verified in code |
| M4 | Bars are emitted only when a later event arrives; the last bar of a session comes out with the next session's first event, carrying yesterday's `Signal.ts` and executing at today's price. Gaps produce no bars. | `tradesignals/bars.py:44-62` | verified in code |
| M5 | **Fixed.** Each `(symbol, timeframe)` aggregator is fed once per event and its completed bar goes to every strategy on that timeframe; rolled-up volume is counted once. | `tradesignals/engine.py:553-595` | fixed (`tests/test_management.py::test_two_strategies_on_one_symbol_and_timeframe_both_get_every_bar`) |
| M6 | XTB: a pending limit/stop order is reported `ACCEPTED` and polled every 2 s, but `tradeTransactionStatus` never reflects its later fill. Market fills are reported at the price sent, because the status reply carries no fill price. `get_order()` does look at `getTrades`, so sizing is not affected. A close acts on the first matching trade only; any remainder is neither closed nor opened. | `tradesignals/providers/xtb.py:314-331`, `tradesignals/providers/xtb.py:247-254` | spec, verified in code |
| M7 | XTB session robustness: no receive timeout; replies matched by order, not by `customTag`; stream-socket sends unthrottled; session cache is process-global across event loops; an order whose status maps to `UNKNOWN` is polled forever; one consumer per stream. | `tradesignals/providers/xtb.py:120-138`, `tradesignals/providers/xtb.py:62`, `tradesignals/providers/xtb.py:436-448` | verified in code |
| M8 | Alpaca: the adapter drives alpaca-py's private `_run_forever()` (the lock file keeps the version it was tested with); `subscribe()` twice starts two tasks; statuses outside the mapping (held, replaced, pending_cancel, ...) map to non-terminal `UNKNOWN`. | `tradesignals/providers/alpaca.py:184-186`, `tradesignals/providers/alpaca.py:242`, `tradesignals/providers/alpaca.py:45-54` | verified in code |
| M9 | Currency: order notional is checked in the quote currency, the loss limit in the account currency; `buying_power` and `cash` are never read. | `tradesignals/risk.py:69`, `tradesignals/risk.py:80` | verified in code |
| M10 | No order throttle, cooldown or hysteresis; a strategy that flips every bar trades every bar. | `tradesignals/engine.py:597-608` | verified in code |
| M11 | `on_signal` callbacks returning a Future (not a coroutine) are not awaited; an exception in a callback or strategy drops the order for that event. | `tradesignals/engine.py:603-608`, `tradesignals/engine.py:529-545` | verified in code |
| M12 | Quotes are not validated: a zero or crossed bid/ask produces a garbage mid that flows into bars, marks and the notional check. Naive datetimes are not rejected at the engine boundary. | `tradesignals/providers/alpaca.py:164-167`, `tradesignals/providers/xtb.py:173-180`, `tradesignals/bars.py:17` | verified in code |
| M13 | **Partly fixed.** `engine.signals` and `engine.orders` keep the latest 1000 entries (the database keeps everything). The adapters' queues still grow without bound. | `tradesignals/engine.py:68`, `tradesignals/providers/alpaca.py:147`, `tradesignals/providers/fake.py:88` | verified in code (`tests/test_events_store.py::test_engine_without_bus_is_unchanged_and_history_is_bounded`) |
| M14 | With a non-editable install, `.env` in the working directory is not found: python-dotenv searches upward from the calling module's directory. | `tradesignals/cli.py:271` | library |
| M15 | Windows is unsupported (`loop.add_signal_handler`). | `tradesignals/cli.py:221` | verified in code |

## Low: documentation, tooling and tidiness

| # | Finding | Where | Status |
|---|---|---|---|
| L1 | **Mostly fixed.** Signals, outcomes, orders, bars and equity are persisted to SQLite (`--db`); the admin console shows them with health figures and a log tail. Still missing: a metrics endpoint for external monitoring and a notification sink. | `tradesignals/store.py`, `tradesignals/console/` | verified in code |
| L2 | No backtester; `PaperBroker` needs tick marks, so a bar-only replay cannot fill orders. | `tradesignals/providers/fake.py:90-91` | verified in code |
| L3 | No configuration file; strategy parameters, mapper overrides, paper cash, poll interval and hosts are not configurable. | `tradesignals/providers/__init__.py:40-48` | verified in code |
| L4 | Alpaca bypasses `SymbolMapper`; `Order.raw` carries provider objects upward despite the models docstring. | `tradesignals/providers/alpaca.py:118-131` | verified in code |
| L5 | Unused by the built-in strategies: `EMA`, `SignalKind.SHORT`, `OrderType.LIMIT`, `TimeInForce.GTC`, `Strategy.on_tick`. | `tradesignals/indicators.py:30` | verified in code |
| L6 | `Signal.strength` is unvalidated; `SMA(0)` divides by zero; `SmaCross` does not check `fast < slow`; RSI on a flat series reads 100 and triggers FLAT. | `tradesignals/models.py:150`, `tradesignals/indicators.py:69-70` | verified in code |
| L7 | **Partly fixed.** `CLAUDE.md`'s import list now names `bars.py`, `indicators.py` and `events.py`; nothing enforces the rule. The README's pipeline diagram lists "Replay" as a provider although it is not a CLI data source. | `tradesignals/engine.py:30`, `README.md` | verified in code |
| L8 | **Partly fixed.** CI and the container image install hash-checked versions from the lock files. Still open: the container base image and the build tools are not locked, and the paper flags are trusted without asking the broker for the account type. | `requirements.lock`, `Dockerfile` | verified in code (`tests/test_deployment.py`) |

## Admin console: what it does not do

Found while building the console (`tradesignals/console/`, `tradesignals/tui.py`); all verified in code.

| # | Finding | Where |
|---|---|---|
| C1 | No user accounts and no HTTPS: one shared token, loopback only. Anyone with a shell on the machine and the token can act. Remote access needs an SSH tunnel; exposing the port through a proxy is unsupported and unsafe. | `tradesignals/console/security.py`, `tradesignals/console/server.py` |
| C2 | Changes made from the console (risk limits, added, paused or removed strategies, a halt) last until the engine restarts. Only the audit log remembers them. | `tradesignals/console/service.py` |
| C3 | The console trades paper and demo accounts only; on a live account it offers halt and the kill switch and refuses everything else, even with `--allow-live`. | `ConsoleService.capabilities()` |
| C4 | A strategy can be added only on symbols the engine subscribed to at startup, because subscribing twice is not safe on every adapter (see M8). | `SignalEngine.add_strategy()` |
| C5 | A paused strategy keeps receiving bars, so its private state can drift from the account (`RsiReversion` may believe it is in a position it never opened). After a resume, its next exit signal is then a harmless no-op. | `SignalEngine._deliver()` |
| C6 | The quote tape's change is measured from the first price seen in the session, not from the previous close; "Today" compares with the first equity snapshot of the UTC day on the same account (with the paper broker: of this run). | `ConsoleService._quote()`, `ConsoleService.kpis()` |
| C7 | Forward returns, slippage and chart markers need stored bars: signals older than the bar retention (one year for intraday bars) lose them. Latency is reported only when plausible, so replays show none. | `tradesignals/analytics.py`, `Store.prune()` |
| C8 | Round trips are rebuilt from every stored fill on each request; fine for thousands of orders, slow for hundreds of thousands. The per-strategy trade figures on the Signals page ignore that page's filters. Fills made outside the engine appear only if the broker pushes them. | `ConsoleService._trips()` |
| C9 | The terminal UI polls every two seconds and offers halt, resume and the kill switch only. | `tradesignals/tui.py` |
| C10 | The narrow-screen layout is defined in CSS but has not been checked on a phone-sized viewport. | `tradesignals/console/static/app.css` |

## Roadmap items from `CLAUDE.md` and their status

| Item | Status |
|---|---|
| 1. Backtester (`ReplayProvider` + history + `PaperBroker`, P&L and drawdown) | not started; blocked by L2 (marks come from ticks) |
| 2. Persist signals and orders to SQLite; Telegram/ntfy sink | persistence done (`--db`, `tradesignals/store.py`); the notification sink is not started, and would be one more event-bus subscriber |
| 3. Reconnect with backoff in `AlpacaData` and `XtbSession`, resubscribe after reconnect | not started (H4); Alpaca's library reconnects by itself, and the adapter now notices when it gives up |
| 4. XTB `getTrades` stream instead of polling | not started (M6) |
| 5. Position sizing by volatility or fraction of equity | not started; `--qty` × strength only |
| 6. Verify the XTB suffix via `getAllSymbols` at startup and fail fast | not started; a wrong suffix is silent |

Suggested order: H4 (reconnect with backoff, and an alarm for a long silence), then keeping a halt across restarts (H7, C2) before the VM ever runs with `--execute`, then M1 to M3 and the console gaps above.

## Resolved during the documentation pass

These were found by the same read and fixed, with tests, before the docs were written; they are listed so that older notes are not mistaken for current behaviour.

- `ALPACA_PAPER`/`XTB_DEMO` accepted only the literal `true` and treated `1`, `yes` or an empty value as live; now parsed strictly, and the CLI refuses live execution without `--allow-live` (`tests/test_config.py`, `tests/test_cli.py`).
- `-v` set the root logger to DEBUG, which made the websockets library log the XTB login frame including the password; `-v` now affects `tradesignals.*` loggers only.
- Alpaca reported every order as SELL (`str()` of a `(str, Enum)` is `'OrderSide.BUY'`) and failed warm-up for minute timeframes (`TimeFrameUnit("Minute")` raises; the value is `"Min"`); both mappings fixed (`tests/test_alpaca_mapping.py`).
- Alpaca quotes and 1-minute bars were both fed into one aggregator, handing every bucket to the strategy twice; providers now declare `pushes_bars` and ticks stop building bars (`tests/test_engine_robustness.py`).
- A late event for a closed bucket resurrected the old bucket and emitted it twice; late events are now dropped and counted (`tests/test_bars.py`).
- A failing data or order-update stream left the engine hanging silently; it now logs at ERROR and stops (data) or continues (updates).
- XTB `cancel_order()` sent transaction type 1 (PENDING) instead of 4 (DELETE) with empty symbol and cmd 0, so cancel-all could not delete anything; limit orders were reported FILLED on acceptance.
- `PaperBroker` reset the cost basis on a partial reduce and filled limit orders at the limit price regardless of the market.
- The warm-up test was pinned to a fixed date and failed from 21 October 2026 onwards; the kill switch skipped `stop()` when cancelling raised; `python -m tradesignals` did not exist; ruff was referenced but not declared; no CI, no LICENSE.

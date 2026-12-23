# Monitoring and logs

Without the admin console the log is the only window into the engine. This chapter lists every line it can write, what it means, and how to watch a process from outside. With `--console` there is a second window; see [The admin console](../console/README.md).

## Logging setup

`configure_logging()` (`tradesignals/cli.py:124-128`) calls `logging.basicConfig(level=INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")`, which writes to **stderr** with **local-time** timestamps, and sets the `tradesignals` logger to DEBUG when `-v` is given. Third-party loggers (`websockets`, `alpaca`) inherit the root's INFO. That split is deliberate: at DEBUG the websockets library logs every frame it sends, which for XTB includes the login message with the password (verified against websockets source). `-v` is therefore safe to use with real credentials.

Loggers in use: `tradesignals.cli`, `tradesignals.engine`, `tradesignals.alpaca`, `tradesignals.xtb`, and with a database or the console also `tradesignals.store`, `tradesignals.events` and `tradesignals.console`. There is no file handler and no rotation; redirect stderr (`2> session.log`) or let the service manager capture it.

## The log lines

| Logger | Level | Message | Meaning |
|---|---|---|---|
| cli | WARNING | `EXECUTE mode: broker=<name> paper=True` | `--execute` against a paper/demo broker |
| cli | WARNING | `EXECUTE mode against a LIVE <name> account (--allow-live given)` | real money |
| cli | WARNING | `--execute given without --broker: running signal-only` | flag combination downgraded |
| engine | INFO | `warmup <strategy>/<symbol>: N bars` | warm-up delivered at least `warmup_bars` bars |
| engine | WARNING | `warmup <strategy>/<symbol>: only N of M bars available; strategy starts cold` | not enough history; strategy silent until it has seen M live bars |
| engine | WARNING | `warmup <strategy>/<symbol> failed: <error>` | `get_bars()` raised; cold start |
| engine | INFO | `engine running: symbols=[...] strategies=[...] execute=<bool> qty=<float>` | subscribed; event loop running (`tradesignals/engine.py:178`) |
| engine | DEBUG | `<symbol>: provider pushes bars; ticks no longer build bars for it` | safety-net switch for an undeclared bar-pushing provider |
| engine | INFO | `SIGNAL <strategy> <symbol> <kind> strength=<f> <reason>` | a signal (`tradesignals/engine.py:602`) |
| engine | INFO | `no-op: <symbol> already at <qty>` | target equals held position (`tradesignals/engine.py:648`) |
| engine | WARNING | `RISK REJECT <side> <qty> <symbol>: <reason>` | a risk rule fired (`tradesignals/engine.py:905`) |
| engine | ERROR | `submit failed for <OrderRequest>` + traceback | broker raised on submit; an entry is dropped, a strategy's exit is tried again (`tradesignals/engine.py:913`) |
| engine | INFO | `ORDER <source> <side> <qty> <symbol> -> <status> (<id>)` | order accepted by the adapter (`tradesignals/engine.py:931`) |
| engine | INFO | `ORDER UPDATE <symbol> <side> <status> filled=<qty> @ <price>` | push or polled update |
| engine | WARNING | `broker state refresh failed: <error>` | positions/account not re-read; no order is sent without fresh positions; a stale account value may be used (`tradesignals/engine.py:950`) |
| engine | ERROR | `error handling <event>` + traceback | one event raised inside a strategy, callback or aggregator; skipped |
| engine | ERROR | `data stream failed; stopping engine` + traceback | provider stream raised; shutdown follows (`tradesignals/engine.py:543`) |
| engine | ERROR | `order update stream failed; continuing without push updates` + traceback | broker update stream raised; trading continues (`tradesignals/engine.py:974`) |
| engine | WARNING | `KILL SWITCH: halting risk, cancelling open orders, stopping` | the kill switch was used from the console, the terminal view or an embedding program |
| engine | ERROR | `KILL SWITCH incomplete: <reason>` | orders may still be open; check the broker's app |
| engine | WARNING | `NOT SENT <symbol> <kind>: <reason>` | positions or open orders could not be read, or a resting order could not be cancelled, so nothing was sent |
| engine | WARNING | `EXIT <symbol> failed (<reason>); trying again in N s` | a strategy's exit did not get through; retried with growing pauses up to 5 minutes |
| engine | WARNING | `EXIT <symbol> given up: ...` | the strategy was paused or removed; the position stays |
| engine | WARNING | `cancelling resting order <id> on <symbol>: the position is being closed` | an exit clears limit orders first, an operator's included |
| engine | WARNING | `cannot tell whether order <id> on <symbol> was placed: <error>` | a submit got no clear answer; the symbol is blocked until the broker answers, ten minutes at most |
| engine | WARNING | `order <id> on <symbol> did reach the broker although its submit failed` | only the reply was lost; the order is tracked |
| engine | WARNING | `closing the <name> connection failed` + traceback | shutdown went on without it |
| engine | INFO | `engine stopped` | shutdown complete (`tradesignals/engine.py:211`) |
| alpaca | INFO | `alpaca data: feed=<iex\|sip> symbols=[...]` | stream subscribed |
| alpaca | WARNING | `could not check the alpaca login, continuing: <error>` | Alpaca did not answer at startup; its stream keeps trying |
| alpaca | INFO | `alpaca broker connected (paper=<bool>)` | trade-update stream started |
| xtb | INFO | `XTB logged in (<url>, demo=<bool>)` | login done, stream socket open |
| xtb | WARNING | `xtb ping failed: <error>` | keep-alive failed; repeats every 10 s while the socket is dead |
| xtb | INFO | `xtb order <id>: <message>` | the broker's own message for a transaction |
| xtb | WARNING | `cancel <id> failed: <error>` | `cancel_all()` could not delete one pending order |
| xtb | WARNING | `refresh <id> failed: <error>` | status poll of a pending order failed; retried next poll |

Lines with a traceback, `KILL SWITCH incomplete` and repeated `EXIT ... failed` are the ones to alert on. `RISK REJECT` is expected in normal operation; a *burst* of them (every signal rejected) usually means a limit is mis-set or the manager is halted.

## What the log does not show, and where to look instead

Run the engine with `--console` (or at least `--db`) and most of what used to be invisible has a place:

| Question | Where |
|---|---|
| Which signals fired, and what became of each? | console, Signals page; table `signals` joined with `signal_outcomes` |
| Which orders were sent, and how did they fill? | console, Orders page; tables `orders` and `order_updates` |
| How has equity moved? | console, Overview; table `equity_snapshots` (one row every ten seconds and after each fill) |
| Is the engine alive, and how old is each quote? | console, System page (health); the engine publishes a heartbeat every ten seconds |
| Is an operator's action missing from `audit_log`? | the log: `could not write to the audit log: ...` holds the entry |
| Were late market events dropped, or events lost to a slow listener? | console, System page (`BarAggregator.dropped_late` summed; drops per event-bus subscriber) |
| What did an operator do from the console? | console, Risk or System page; table `audit_log` |
| Which settings are in effect? | console, System page; secrets are shown only as set or not set |

Still true without the console: startup configuration is only partly logged (`engine running` carries symbols, strategies, execute and qty; the adapters log feed and paper mode; risk limits are not logged), and there is no metrics endpoint for an external monitor to scrape.

New log lines since the console exists: `persisting to <path> (run <id>)`, `console: http://127.0.0.1:<port> (...)`, `console server stopped: ... (the engine keeps running)`, `HALT: <reason>`, `RESUME: trading halt cleared`, `FLATTEN: N order(s) sent`, `CANCEL requested for order <id>`, `RISK LIMITS changed: ...`, `STRATEGY <id> added|paused|resumed|removed`, `subscriber <name> is slow: N events dropped so far`, `could not persist N events; they are lost`.

## Watching from outside

Run the process under a service manager that captures stderr and restarts it, since the engine stops with exit code 1 when the data stream fails. A deliberate stop, the kill switch included, exits 0 and stays stopped with `Restart=on-failure`; never use `Restart=always`. A restart after a failure clears a trading halt:

```ini
# ~/.config/systemd/user/tradesignals.service (Linux); use launchd on macOS
[Service]
WorkingDirectory=/path/to/tradesignals
EnvironmentFile=/path/to/tradesignals/.env   # strip inline '#' comments first; systemd keeps them
ExecStart=/path/to/tradesignals/.venv/bin/tradesignals --data alpaca --broker paper --symbols AAPL --execute
Restart=on-failure
RestartSec=30
```

Then watch the journal:

```bash
journalctl --user -u tradesignals -f
journalctl --user -u tradesignals --since today | grep -E "RISK REJECT|error handling|stream failed"
```

A useful external check during market hours: alert if no `SIGNAL`, `ORDER` or `ORDER UPDATE` line has appeared for N minutes *and* the market is open. The engine itself cannot tell you that.

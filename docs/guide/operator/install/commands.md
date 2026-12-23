# Commands and flags

This chapter lists every flag of the `tradesignals` command, how flags combine, what happens at startup, and the exit codes. `scripts/docs-check.py` fails when a flag exists in the parser but not on this page.

```bash
tradesignals --data {alpaca,xtb} --symbols AAPL[,MSFT...] [options]
```

## Flags

| Flag | Default | Values | Meaning |
|---|---|---|---|
| `--data` | required | `alpaca`, `xtb` | market data provider (`DATA_PROVIDERS` registry) |
| `--broker` | none | `alpaca`, `paper`, `xtb` | broker to read positions from and, with `--execute`, to send orders to (`BROKERS` registry) |
| `--symbols` | required | comma-separated | canonical symbols; whitespace trimmed, upper-cased |
| `--strategy` | `sma_cross` | `sma_cross`, `rsi_reversion` | strategy name (`REGISTRY`) |
| `--timeframe` | the strategy's own | `1m`, `5m`, `15m`, `1h`, `1d` | bar size passed to the strategy constructor as `timeframe=` |
| `--execute` | off | flag | send orders; without it the run is signal-only whatever `--broker` says |
| `--allow-live` | off | flag | required to `--execute` against a broker whose `paper` attribute is false |
| `--qty` | `1.0` | float | target position in shares for a LONG signal, multiplied by signal strength |
| `--no-warmup` | off | flag | skip fetching history into the strategy at startup |
| `--db` | `$TRADESIGNALS_DB`, else off | path | persist signals, their outcomes, orders, completed bars and equity snapshots to this SQLite file; the directory is created when missing |
| `--console` | off | flag | serve the admin console on `http://127.0.0.1:<port>` from inside the engine process; needs the `console` extra and turns persistence on (`data/tradesignals.db` unless `--db` or `TRADESIGNALS_DB` says otherwise) |
| `--console-port` | `$CONSOLE_PORT`, else `8788` | int | port for `--console`; the bind address is always `127.0.0.1` |
| `-v`, `--verbose` | off | flag | DEBUG level for `tradesignals.*` loggers only; third-party loggers stay at INFO |
| `--version` | | | print `tradesignals <version>` and exit |
| `-h`, `--help` | | | usage, flag help and examples |

Strategy parameters other than the timeframe cannot be set from the command line. The admin console can start further strategies with their own parameters while the engine runs.

## The terminal view

`tradesignals-tui` is a separate command (extra `tui`) that talks to a running console. `scripts/docs-check.py` checks these flags too.

| Flag | Default | Meaning |
|---|---|---|
| `--url` | `http://127.0.0.1:$CONSOLE_PORT`, else port `8788` | address of the console |
| `--interval` | `2.0` | seconds between refreshes |

The console token is read from `CONSOLE_TOKEN` in the environment or `.env`, never from a flag. Keys and behaviour are in [Pages, API and database](../console/reference.md).

## How flags combine

| Combination | Effect |
|---|---|
| no `--broker`, no `--execute` | signal-only; no credentials needed beyond the data provider's |
| `--broker X`, no `--execute` | connects to the broker (credentials required), logs positions and `ORDER UPDATE` lines, sends nothing |
| `--execute`, no `--broker` | silently signal-only (`tradesignals/engine.py:134`); the CLI logs `--execute given without --broker: running signal-only` |
| `--execute --broker paper` | trades the in-memory paper broker; logs `EXECUTE mode: broker=paper paper=True` |
| `--execute --broker alpaca` with `ALPACA_PAPER=true` | trades the Alpaca paper account |
| `--execute --broker alpaca` with `ALPACA_PAPER=false` | refused: `refusing --execute: broker 'alpaca' is configured for a LIVE account ...`, exit 1 |
| `--execute --allow-live --broker alpaca` with `ALPACA_PAPER=false` | trades live; logs `EXECUTE mode against a LIVE alpaca account (--allow-live given)` at WARNING |

The same applies to `xtb` with `XTB_DEMO`.

## Startup sequence

`main()` and `_run()` in `tradesignals/cli.py`:

1. `load_dotenv()` (`tradesignals/cli.py:271`), then argument parsing.
2. `configure_logging()`: root at INFO, `tradesignals` at DEBUG if `-v` (`tradesignals/cli.py:124-128`).
3. Symbols are split, trimmed and upper-cased; the strategy is built as `REGISTRY[name](symbols, timeframe=...)`.
4. `make_data()` and, if given, `make_broker()` construct the adapters. Constructors read credentials and raise `ConfigError` when they are missing or a boolean is misspelt; Alpaca constructors build client objects without touching the network.
5. `check_live_guard()` (`tradesignals/cli.py:131`) refuses live execution without `--allow-live`.
6. `RiskManager(RiskLimits.from_env())` is created only when a broker is given (`tradesignals/cli.py:169`).
7. The engine is built with the paper-mark callback when the broker has a `mark()` method (`tradesignals/cli.py:146-156`).
8. `SIGINT` and `SIGTERM` are mapped to `engine.stop()` (`tradesignals/cli.py:221`).
9. With `--db`, `TRADESIGNALS_DB` or `--console`: an `EventBus` is created and handed to the engine, the SQLite store is opened (old rows pruned), a run row is written and the `StoreWriter` starts. With `--console`, `_start_console()` then starts the HTTP server on `127.0.0.1` and logs its address.
10. `engine.run()`: data connect, broker connect and state refresh, warm-up, subscribe, then the event loop until stopped. On the way out the console stops, the writer flushes and the database is closed.

## Exit codes

| Code | When |
|---|---|
| 0 | a deliberate stop: `Ctrl-C`, `SIGTERM` or the kill switch, even if closing a connection or the database then fails. Also a replay that reached its end |
| 1 | the live guard refused (`refusing --execute: ...`), or the program could not start: missing credentials, an unusable setting, a missing package, no symbols, a database that cannot be opened, or a failed connection. The message on stderr begins with `tradesignals could not start:` and says what to do; the raw error follows as a detail and `-v` adds the traceback. Also 1: the price stream failed while running (`tradesignals stopped: ...`), or an uncaught exception after the start, with a traceback. |
| 2 | argparse usage error: unknown flag, bad choice, missing required flag, a `--qty` that is not a positive number, a `--console-port` outside 1 to 65535 |

So a service manager can restart on failure and leave a deliberate stop alone. A restart clears a trading halt, whatever caused it; only the kill switch keeps the program stopped.

A wrong Alpaca key, or a feed your plan does not include, stops the start with `Alpaca refused the login; ...`. When Alpaca cannot be reached at that moment, the check is skipped with a warning.

## Examples

```bash
# signals only, two symbols, default strategy on 1-minute bars
tradesignals --data alpaca --symbols AAPL,MSFT

# hourly crossover, signals only
tradesignals --data alpaca --symbols AAPL --strategy sma_cross --timeframe 1h

# paper-trade with the in-memory broker, 2 shares per signal
tradesignals --data alpaca --broker paper --symbols NVDA --strategy rsi_reversion --execute --qty 2

# paper-trade two symbols with the admin console on http://127.0.0.1:8788
tradesignals --data alpaca --broker paper --symbols AAPL,MSFT --execute --console

# signals only, but keep a record in SQLite
tradesignals --data alpaca --symbols AAPL --db data/signals.db

# XTB demo end to end, keep a log
tradesignals --data xtb --broker xtb --symbols AAPL --execute --qty 1 2> session.log
```

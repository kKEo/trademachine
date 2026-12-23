# Operations runbook

This chapter is the procedure list: how to start, stop and restart safely, what to expect at the open, what to do when the stream dies, and a troubleshooting table with code pointers. Nothing here needs more than a terminal.

## Start

1. `source .venv/bin/activate`, confirm `.env` (or the service environment) holds the right keys and `ALPACA_PAPER=true` / `XTB_DEMO=true`.
2. Start signal-only first and watch for `warmup ...` and `engine running`. If warm-up reports `starts cold`, decide whether to wait or restart later.
3. For execution, add `--broker` and `--execute`, confirm the `EXECUTE mode: broker=... paper=True` line, and check the broker's own app once the first `ORDER` line appears.

## Stop

`Ctrl-C` or `systemctl --user stop tradesignals`. The engine cancels its tasks, closes the data provider, then the broker, and logs `engine stopped`. It does **not** cancel pending orders (strategies send market orders only, but a limit order placed from the console may still be waiting) and does **not** flatten. If you do not want to hold the position overnight, close it in the broker's app after stopping.

If the process hangs on shutdown, the likely spot is the XTB logout waiting for a reply on a dead socket (`XtbSession.close()`); send `SIGKILL`. The last few events may be missing from the database.

## Restart

Every restart is a cold process:

- Positions and account are re-read from the broker at start and before every order; the engine will act on positions it finds, including ones you opened by hand.
- Strategy state is rebuilt from warm-up history with the signals discarded. `sma_cross` waits for the next crossover; if you hold shares and the next signal is FLAT, it sells them. `rsi_reversion` can come out of warm-up believing it is "in" a trade; restart with `--no-warmup` if its first LONG never fires.
- A halt is cleared, whatever caused it, and the loss limit counts from the account value at the start. To clear a halt without a restart, resume on the console's Risk page.
- Exits waiting to be tried again are forgotten, and orders sent by the previous run are not tracked: check the broker's app for orders still open.
- Limits and strategies changed in the console go back to the settings. With a database, the history stays.

## At the open

The warm-up window is three times the strategy's need, measured backwards from the wall clock (`tradesignals/engine.py:508`). A 1-minute `sma_cross` started within 31 minutes of the open has fewer than 31 bars of today and starts cold; it begins signalling about half an hour later. A 5-minute `rsi_reversion` reaches into the previous session and is ready at once. The first live bar after warm-up may be partial because warm-up history can include the bucket in progress.

## When the data stream dies

You see `data stream failed; stopping engine` with a traceback, `engine stopped` and `tradesignals stopped: ...`, exit code 1. Restart the process (or let the service manager do it); positions are untouched. On Alpaca, short drops are repaired by alpaca-py itself; the run ends only when the library gives up for good, for example after an "insufficient subscription" error. While alpaca-py keeps failing to reconnect it logs each attempt and the engine keeps waiting. XTB does not reconnect: the run ends when XTB closes the price stream.

When only the order-update stream dies (`order update stream failed; continuing ...`), trading continues; positions are still re-read before every order. Restart at a quiet moment.

## XTB session notes

- One session per `(user, demo)` per process; the data and broker adapters share it.
- No receive timeout: a lost reply blocks every later command, including the keep-alive pings, and you see `xtb ping failed` every 10 s. Restart.
- Replies are matched by order, not by tag; cancelling a command between send and receive would offset every later reply. The engine does not do that, but an embedding program could.
- Pending limit orders are polled every 2 s and never progress past `ACCEPTED` through polling. Before sizing an order the engine asks `getTrades` instead.

## Upgrade

```bash
git pull && pip install -e ".[alpaca,console,tui,dev]" && pytest -q
```

The database adds missing columns by itself when it is opened. To get exactly the versions CI tests, install from the lock file instead; see [Install](../install/install.md).

## Backup and restore

The broker holds positions and orders. Two things exist only on your side: `.env` (or `deploy/vm.env`), and the database with signals, bars, equity and the audit log.

```bash
make vm-backup                                                     # VM: saves backups/tradesignals-<UTC time>.db here
python scripts/db-snapshot.py data/tradesignals.db > copy.db       # local: safe while the engine runs
```

Do not copy the file with `cp` while the engine runs: its newest rows are in a separate `-wal` file. `make vm-backup` checks the copy before it keeps it, and also works when the engine is stopped. Run it before `make vm-down`, which deletes the database. Nothing runs it for you.

To restore on the VM, stop the service, replace the file, give it back to the container user and start again:

```bash
scp -i ~/.ssh/id_rsa_linode backups/<file>.db root@<vm>:/var/lib/tradesignals/restore.db
make vm-ssh
systemctl stop tradesignals && cd /var/lib/tradesignals && rm -f tradesignals.db-wal tradesignals.db-shm
mv restore.db tradesignals.db && chown 10001:10001 tradesignals.db && systemctl start tradesignals
```

## Troubleshooting

| Symptom | Likely cause | Where to look | Action |
|---|---|---|---|
| `tradesignals could not start: ALPACA_API_KEY / ALPACA_SECRET_KEY not set; ...` | `.env` not found (non-editable install) or variables empty | `tradesignals/providers/alpaca.py:67-72`, [Install](../install/install.md) | export the variables or reinstall editable |
| `XTB_DEMO='...' is not a boolean` | bad boolean spelling | `tradesignals/config.py:21` | use `true`/`false` |
| `RISK_...='...' must be a number greater than 0` | blank is fine, but 0, a negative number, `nan` or text is not | `tradesignals/config.py:64` | correct the value, or leave it empty for the default |
| `the connection to ... failed` | no network, wrong login, or the service is down | the `Detail:` line; `-v` for the traceback | fix the cause and start again |
| `refusing --execute: ... LIVE account` | flags point at live | `tradesignals/cli.py:131-143` | set the paper flag, or pass `--allow-live` on purpose |
| `warmup ... failed: ...` on Alpaca | feed or plan issue, or history endpoint error | `tradesignals/providers/alpaca.py:202` | check `ALPACA_FEED`; the run continues cold |
| `engine running`, then silence in market hours | market closed, wrong symbol/suffix, or alpaca-py still trying to reconnect (it logs each attempt) | `tradesignals/providers/xtb.py:165` (suffix), `tradesignals/providers/alpaca.py:186` (stream task) | verify symbol; on Alpaca check the feed; restart |
| Every entry is `RISK REJECT ... halted` | loss halt latched | `tradesignals/risk.py:80-88` | exits still pass; resume from the console's Risk page once you have looked, or restart |
| `RISK REJECT sell ... notional` | the sale is larger than the position, so it would open a short; sales that only reduce a position skip the cap | `tradesignals/risk.py:69`, `tradesignals/risk.py:101` | sell no more than you hold |
| `RISK REJECT ... stale quote` persistently | feed stalled or thin instrument | `tradesignals/risk.py:67` | restart; consider a larger `RISK_MAX_QUOTE_AGE_SEC` |
| A signal is a `no-op` although the position looks wrong | an earlier order for the symbol is still in flight and already counted | `tradesignals/engine.py:704` | wait for the fill, or cancel the open order on the console's Portfolio page |
| `TypeError` from Alpaca positions | `None` numeric fields | `tradesignals/providers/alpaca.py:298-302` | fixed by `_opt_float`; report if seen again |
| `xtb ping failed` every 10 s | main socket dead | `tradesignals/providers/xtb.py:140-146` | restart; no reconnect exists |
| Process will not exit on `Ctrl-C` | XTB logout blocked on `recv` | `XtbSession.close()` | `SIGKILL`; the last few events may be missing from the database |
| Windows: error about signal handlers at start | unsupported platform | `tradesignals/cli.py:221` | use WSL |

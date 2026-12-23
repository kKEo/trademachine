# Execution and risk

This chapter follows a signal to the broker and back: how a target position becomes an order request, the seven risk rules in the order they run, what the engine does with the broker's answer, and what the kill switch really does.

![Order lifecycle from a signal through target-position sizing and the risk check to the broker, with no-ops and rejections logged and dropped, and terminal order updates refreshing the cached positions.](../images/order-lifecycle.svg)

## From signal to order request

`SignalEngine._emit()` (`tradesignals/engine.py:589-600`) records the signal, publishes it on the event bus, logs the `SIGNAL` line, calls the optional `on_signal` callback (a returned coroutine is awaited; a returned Future is not), and, only when `execute` is on, calls `_act()`.

`execute` is on only when both `--execute` was given *and* a broker exists (`tradesignals/engine.py:134`). `--execute` without `--broker` silently runs signal-only; the CLI logs a warning about it (`tradesignals/cli.py:167`).

`_act()` (`tradesignals/engine.py:519-544`) sizes the order while holding the engine's order lock, so that a signal, a flatten and a manual order can never size against each other's half-finished work:

1. Re-reads any order that has been open for more than 30 seconds (`_reconcile_open_orders()`, `tradesignals/engine.py:823`), in case its push update was lost.
2. Re-reads the positions, then every open order on the symbol, and repeats if an order moved in between (`_settle()`, `tradesignals/engine.py:732`), so a fill is never counted twice. If the broker does not return positions, or cannot say where an open order stands, nothing is sent and the outcome is `submit_failed`.
3. Held quantity = the broker's position **plus the unfilled part of every market order in flight** (`_held_qty()`, `tradesignals/engine.py:704`). Limit orders are left out: they may never fill.
4. Target position: `LONG` → `default_qty × strength`, `SHORT` → `−default_qty × strength`, `FLAT` → `0`.
5. If the signal leaves the position, wholly or in part, the symbol's resting limit orders are cancelled first, including an operator's (`_prepare_exit()`, `tradesignals/engine.py:801`). If the broker does not confirm the cancel within three seconds, nothing is sent. Then `delta = round(target − held, 4)`; if `|delta| < 1e-9` the engine logs `no-op` and returns.
6. Builds `OrderRequest(symbol, side=BUY if delta > 0 else SELL, qty=|delta|, note="<strategy>:<kind>")`. Every strategy order is a **market order, time-in-force DAY** (`tradesignals/models.py:97-99`); `note` is never sent to a broker; `client_order_id` is a fresh uuid4 hex.

`_submit()` (`tradesignals/engine.py:882-931`) is the one path every order takes, whether it comes from a strategy, from a flatten or from the console's order ticket:

1. If a `RiskManager` is present, `check()` runs against the worst case over open orders (`_exposure()`, `tradesignals/engine.py:717`): market orders and resting orders on the same side count as filled, resting orders on the other side do not. A rejection logs `RISK REJECT <side> <qty> <symbol>: <reason>` at WARNING and drops the order. Rejected orders are not retried.
2. `broker.submit_order(req)`. An exception logs `submit failed` with a traceback. An entry is dropped; a strategy's exit is tried again (see below).
3. The returned `Order` is appended to `engine.orders` (the latest 1000; the database keeps all of them), tracked as open until it reaches a terminal state, published on the event bus and logged as `ORDER <source> <side> <qty> <symbol> -> <status> (<id>)`.

Each of the four outcomes (order sent, nothing to do, blocked by risk, submit failed) is published as a `SignalOutcome`, which is how the console can say what happened to every signal.

An exception raised by a strategy or by the `on_signal` callback aborts handling of that event; the engine logs `error handling <event>` with a traceback and continues with the next event (`tradesignals/engine.py:522-537`).

### When a submit fails without a clear answer

An error can mean that only the reply was lost. The engine looks for the order by its `client_order_id`, in the updates it has received and with `broker.find_order()`. If found, it is tracked like any other. If the lookup itself fails, no further order is sent for that symbol until the broker answers, or for ten minutes at most. Alpaca supports the lookup. XTB does not, so there the engine relies on re-reading positions.

### Failed exits are retried

When a `FLAT` signal's order fails, or the broker rejects it, the engine tries again after 5 seconds, doubling up to 5 minutes (`_retry_later()`, `tradesignals/engine.py:673`). Each try re-reads the position and sizes the order again. After a failed submit the same `client_order_id` is reused, so a broker that enforces unique ids refuses a duplicate if only the reply was lost.

A retry ends when the position is closed, when a newer signal or an operator's order for the symbol takes over, or when the strategy instance that signalled is paused or removed. Retries live in memory: a restart forgets them. Entries, and a flatten started by an operator, are not retried.

## The risk rules

`RiskManager.check(req, last_tick, positions, account, now=None)` (`tradesignals/risk.py:47-89`) returns `(ok, reason)`. Rules run in this order and the first failure wins:

| # | Rule | Default limit | Reject reason | Line |
|---|---|---|---|---|
| 0 | The order only reduces an existing position, without crossing zero | — | passes at once with `ok: reduces position`; no later rule runs | `tradesignals/risk.py:59` |
| 1 | Manager is halted | — | `halted: <reason>` | `tradesignals/risk.py:61` |
| 2 | No last tick for the symbol | — | `no quote` | `tradesignals/risk.py:64` |
| 3 | `now − tick.ts > max_quote_age_sec` (`now` is the wall clock) | 15 s | `stale quote (Ns)` | `tradesignals/risk.py:67` |
| 4 | `qty × (limit_price or tick.price) > max_order_notional` | 2000 | `notional N > L` | `tradesignals/risk.py:69-70` |
| 5 | `abs(held + signed qty) > max_position_qty` | 50 | `position would be N > L` | `tradesignals/risk.py:76` |
| 6 | New symbol and `len(positions) >= max_open_positions` | 5 | `max open positions (L)` | `tradesignals/risk.py:78` |
| 7 | With an account: `start_equity − equity > max_daily_loss` sets `halted` and rejects | 200 | `daily loss N > L` | `tradesignals/risk.py:80-88` |

`start_equity` is set from the account read at startup (`RiskManager.begin()`, `tradesignals/risk.py:42`), or from the first later read if that one failed, so "daily" means "since this run started". The halt is a latch: once set it stays set until the process exits or an operator resumes trading from the console, which clears the halt and restarts the loss baseline at the last known account value (`RiskManager.resume()`, `tradesignals/risk.py:94`).

`check(..., commit=False)` answers "would this pass?" without latching a halt or fixing the baseline; the console's order preview uses it.

Facts that follow from the rules, all verified in code and covered by `tests/test_risk.py`:

- **Exits always pass.** An order that only shrinks a position towards zero skips every rule (`reduces_position()`, `tradesignals/risk.py:101`): a halt, the notional cap or a stale quote can no longer trap you in a position. An order that would cross zero opens new risk and is judged like any other. Nothing flattens automatically; the console can flatten on request.
- **The loss rule is skipped when the account is unknown** (`account is None`), which is the case when the first refresh failed. Refresh failures therefore fail open.
- **Limits are in the quote's currency** (order notional) and the account's currency (loss). On XTB with a non-USD account those differ.
- `buying_power` and `cash` are never read by the engine or the rules.
- Positions opened by hand or by another program count: rule 6 counts every position on the account, and `_act()` treats any position in the symbol as its own.
- There is no order throttle, cooldown or hysteresis: a strategy that flips every bar trades every bar.

`check()` accepts an event-time `now`, but the engine always lets it default to `utcnow()`. Replay tests therefore run with `max_quote_age_sec=10**9`.

## Broker state and order updates

`_consume_order_updates()` (`tradesignals/engine.py:945-966`) iterates `broker.order_updates()`, logs each update as `ORDER UPDATE ...`, keeps updates that arrive before the reply to our own submit (the reply is then the older view), and re-reads positions and account when the update is terminal. If that stream raises, the engine logs `order update stream failed; continuing without push updates` at ERROR and keeps trading: positions are re-read before every order anyway. If the *data* stream raises, the engine logs `data stream failed; stopping engine` and stops (`tradesignals/engine.py:535`), because without prices nothing useful can happen.

## Kill switch

`SignalEngine.kill_switch()` (`tradesignals/engine.py:214-244`): logs `KILL SWITCH ...` at WARNING, sets `risk.halted` with reason `kill switch`, calls `broker.cancel_all()`, and in a `finally` block calls `stop()` so the loop ends even if cancelling fails. No order is submitted after that point. If one was being submitted at that moment, the engine waits up to five seconds for it and cancels again. When orders may still be open it raises `KillSwitchIncomplete`, and the console tells the operator to check the broker's app.

What it does **not** do: flatten positions. And what cancels depends on the broker:

| Broker | `cancel_all()` |
|---|---|
| paper | no-op; nothing ever rests on a book |
| alpaca | cancels **every** open order on the account, including ones this engine did not place (`tradesignals/providers/alpaca.py:227`) |
| xtb | deletes every pending (limit/stop) order on the account; open positions untouched (`tradesignals/providers/xtb.py:360`) |

`SIGINT`/`SIGTERM` are mapped to `engine.stop()` (`tradesignals/cli.py:217`), a clean stop that cancels nothing and flattens nothing. The kill switch is reached from the admin console (Risk page) or the terminal UI (`k`), both of which ask for the word `STOP` first; see [The admin console](../console/README.md).

## Operator controls

These `SignalEngine` methods are what the console calls; a program embedding the engine can call them too. All of them go through `_submit()` when they send an order, so risk is never bypassed.

| Method | Effect |
|---|---|
| `halt(reason)` / `resume()` | set or clear the risk halt; a halt blocks new and larger positions, never exits |
| `flatten(symbol=None)` | market order closing one position or all; cancels the symbol's resting orders first; skips a position whose closing order is already in flight |
| `submit_manual(req)` / `preview_order(req)` | an operator's order through risk; the preview changes nothing |
| `cancel_order(order_id)` | pass a cancel to the broker |
| `set_risk_limits(**changes)` | replace limits for the rest of the run |
| `pause_strategy(id)` / `resume_strategy(id)` | ignore or accept a strategy's signals; it keeps receiving bars |
| `add_strategy(strategy)` / `remove_strategy(id)` | start (after warm-up, on symbols already subscribed) or stop a strategy; positions are left alone |

## Shutdown

`run()` (`tradesignals/engine.py:165-209`) wraps connect, warm-up, subscribe and the wait for `stop()` in one `try`; the `finally` cancels the consumer tasks, closes the data provider and then the broker even if closing the data provider raised, and logs `engine stopped`. A failure during `broker.connect()` therefore still closes the data connection.

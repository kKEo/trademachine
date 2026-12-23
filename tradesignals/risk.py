"""Pre-trade risk guards. These run in *our* code, before anything reaches a broker.

Orders that only reduce an existing position (without flipping it) are always allowed: they can
only lower risk, and a halt, a notional cap or a stale quote must never trap you in a position.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .config import env_number
from .models import Account, OrderRequest, Position, Side, Tick, utcnow


@dataclass
class RiskLimits:
    max_order_notional: float = 2000.0
    max_position_qty: float = 50.0
    max_open_positions: int = 5
    max_daily_loss: float = 200.0
    max_quote_age_sec: float = 15.0

    @classmethod
    def from_env(cls) -> "RiskLimits":
        return cls(
            max_order_notional=env_number("RISK_MAX_ORDER_NOTIONAL", cls.max_order_notional),
            max_position_qty=env_number("RISK_MAX_POSITION_QTY", cls.max_position_qty),
            max_open_positions=int(env_number("RISK_MAX_OPEN_POSITIONS", cls.max_open_positions, whole=True)),
            max_daily_loss=env_number("RISK_MAX_DAILY_LOSS", cls.max_daily_loss),
            max_quote_age_sec=env_number("RISK_MAX_QUOTE_AGE_SEC", cls.max_quote_age_sec),
        )


class RiskManager:
    def __init__(self, limits: RiskLimits):
        self.limits = limits
        self.start_equity: float | None = None
        self.halted = False
        self.halt_reason = ""

    def begin(self, account: Account) -> None:
        """Measure losses from this account's equity, unless a baseline is already set."""
        if self.start_equity is None:
            self.start_equity = account.equity

    def check(
        self,
        req: OrderRequest,
        last_tick: Tick | None,
        positions: list[Position],
        account: Account | None,
        now: datetime | None = None,
        commit: bool = True,
    ) -> tuple[bool, str]:
        """``commit=False`` asks "would this pass?" without latching a halt or fixing the loss baseline."""
        now = now or utcnow()
        L = self.limits
        if reduces_position(req, positions):
            return True, "ok: reduces position"
        if self.halted:
            return False, f"halted: {self.halt_reason}"
        if last_tick is None:
            return False, "no quote"
        age = (now - last_tick.ts).total_seconds()
        if age > L.max_quote_age_sec:
            return False, f"stale quote ({age:.0f}s)"
        price = req.limit_price or last_tick.price
        if req.qty * price > L.max_order_notional:
            return False, f"notional {req.qty * price:.0f} > {L.max_order_notional}"
        pos = {p.symbol: p for p in positions}
        cur = pos.get(req.symbol)
        cur_qty = cur.qty if cur else 0.0
        new_qty = cur_qty + (req.qty if req.side == Side.BUY else -req.qty)
        if abs(new_qty) > L.max_position_qty:
            return False, f"position would be {new_qty} > {L.max_position_qty}"
        if cur is None and new_qty != 0 and len(positions) >= L.max_open_positions:
            return False, f"max open positions ({L.max_open_positions})"
        if account is not None:
            start = self.start_equity if self.start_equity is not None else account.equity
            if commit:
                self.start_equity = start
            dd = start - account.equity
            if dd > L.max_daily_loss:
                reason = f"daily loss {dd:.0f} > {L.max_daily_loss}"
                if commit:
                    self.halted, self.halt_reason = True, reason
                return False, reason
        return True, "ok"

    def halt(self, reason: str) -> None:
        self.halted, self.halt_reason = True, reason

    def resume(self) -> None:
        """Clear a halt. The loss baseline restarts (see ``begin``), so a loss halt does not
        re-trigger at once; the operator has decided to carry on from here."""
        self.halted, self.halt_reason = False, ""
        self.start_equity = None


def reduces_position(req: OrderRequest, positions: list[Position]) -> bool:
    """True when the order shrinks an existing position towards zero without crossing it."""
    cur = next((p.qty for p in positions if p.symbol == req.symbol), 0.0)
    if abs(cur) < 1e-9:
        return False
    signed = req.qty if req.side == Side.BUY else -req.qty
    return (cur > 0) != (signed > 0) and abs(signed) <= abs(cur) + 1e-9

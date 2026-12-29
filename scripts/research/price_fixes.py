"""Shareholder payouts missing from the stored price evidence (GH-149)."""

from datetime import date
from decimal import Decimal
from typing import Any

from app.repositories.historical_price_repo import HistoricalEvidenceReadHandle
from app.services.backtest.market_planes import CorporateAction

#: (price revision, session) -> cash per share. Coca-Cola Enterprises holders
#: received $10 and one share in the new company when Coca-Cola bought the North
#: American business; without it the replay books a false 31% loss.
PAYOUTS = {
    (
        "6166779f8de0f1e21a95d7a9348209ae92baee9be1b6c5653c86e9544bd10bd7",
        date(2010, 10, 4),
    ): Decimal("10"),
}


def add_missing_payouts() -> None:
    """Serve the missing payouts through the replay's own dividend path."""
    stored = HistoricalEvidenceReadHandle.actions_on

    def actions_on(self: Any, session_date: date) -> tuple[CorporateAction, ...]:
        found = stored(self, session_date)
        cash = PAYOUTS.get((self.data_revision, session_date))
        if cash is None:
            return found
        assert not found, "the stored evidence already has an action on this day"
        return (CorporateAction(session_date, "dividend", cash, self.data_revision),)

    HistoricalEvidenceReadHandle.actions_on = actions_on

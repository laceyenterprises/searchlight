"""The desk's operation-scoped admission and metering interface."""

from dataclasses import dataclass
from typing import Literal, Protocol

Cost = float | Literal["unknown"]


@dataclass(frozen=True)
class BudgetContext:
    per_run_usd: float
    remaining_monthly_usd: float


class BudgetHooks(Protocol):
    def admit(self, amount: float) -> bool: ...
    def call_started(self, call_id: str) -> None: ...
    def call_finished(self, call_id: str, cost: Cost) -> None: ...
    def settle(self) -> None: ...


class _NoBudget:
    def admit(self, amount: float) -> bool:
        return True

    def call_started(self, call_id: str) -> None:
        pass

    def call_finished(self, call_id: str, cost: Cost) -> None:
        pass

    def settle(self) -> None:
        pass


NO_BUDGET: BudgetHooks = _NoBudget()

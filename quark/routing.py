"""Opt-in native routing and per-turn budgets."""

import json
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from .credentials import resolve_key

COMPLEXITY_MARKERS = re.compile(
    r"\b(?:architect(?:ure|ural)?|migrat(?:e|es|ion)|schema changes?|cross.cut(?:ting)?|"
    r"multiple (?:services|repositories|packages)|parallel workers?|concurren(?:t|cy)|"
    r"distributed|backwards? compatib(?:le|ility)|race conditions?|refactor)\b",
    re.IGNORECASE,
)
RISK_MARKERS = re.compile(
    r"\b(?:production|data loss|security.sensitive|authentication|authorization|"
    r"credential(?:s)?|permission boundaries|destructive)\b",
    re.IGNORECASE,
)
MIN_ROUTE_OUTPUT = 512
ESTIMATE_MARGIN = 256


def usd_amount(value, field: str, *, positive: bool = False) -> Decimal:
    if type(value) not in {int, float, str} or len(str(value)) > 32:
        raise ValueError(f"{field} must be a finite USD amount.")
    try:
        amount = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"{field} must be a finite USD amount.") from exc
    if (not amount.is_finite() or amount < 0 or amount > 1_000_000
            or not -18 <= amount.as_tuple().exponent <= 6 or (positive and not amount)):
        raise ValueError(f"{field} is outside the supported USD range.")
    return amount


@dataclass(frozen=True)
class Rate:
    input_usd_per_million: Decimal
    output_usd_per_million: Decimal

    @classmethod
    def parse(cls, record: dict) -> "Rate":
        fields = {"input_usd_per_million", "output_usd_per_million"}
        if not isinstance(record, dict) or record.keys() != fields:
            raise ValueError("A model rate needs both input_usd_per_million and output_usd_per_million.")
        return cls(*(usd_amount(record[field], field) for field in (
            "input_usd_per_million", "output_usd_per_million",
        )))

    def estimate(self, prompt: int, output: int) -> Decimal:
        return (self.input_usd_per_million * prompt + self.output_usd_per_million * output) / 1_000_000


@dataclass(frozen=True)
class ProviderTarget:
    name: str
    endpoint: str
    model: str
    effort: str | None = None
    api_key_env: str | None = None
    api_key_ref: str | None = None
    rate: Rate | None = None

    def key(self) -> str | None:
        return resolve_key(self.api_key_env, self.api_key_ref)


@dataclass(frozen=True)
class Route:
    model: str
    effort: str | None
    reason: str
    provider: ProviderTarget | None = None

    @property
    def identity(self) -> tuple[str | None, str]:
        return (self.provider.name if self.provider else None, self.model)


@dataclass(frozen=True)
class RoutingPolicy:
    advanced_model: str
    advanced_effort: str | None = None
    provider: ProviderTarget | None = None

    def choose(
        self, primary: Route, task: str, history: list[dict], remaining_calls: int, output_allowance: int,
    ) -> Route:
        if not self.may_promote(primary, remaining_calls, output_allowance):
            return primary
        words = task.split()
        if RISK_MARKERS.search(task):
            return self.promote(primary, "task mentions a higher-risk change")
        if len(words) >= 150 or COMPLEXITY_MARKERS.search(task):
            return self.promote(primary, "task has a broader implementation scope")
        history_chars = sum(len(message.get("content") or "") for message in history)
        if history_chars >= 6000:
            return self.promote(primary, "conversation context exceeds the routine routing threshold")
        return primary

    def may_promote(self, current: Route, remaining_calls: int, output_allowance: int) -> bool:
        return (
            current.identity != (self.provider.name if self.provider else None, self.advanced_model)
            and remaining_calls >= 2
            and output_allowance >= MIN_ROUTE_OUTPUT
        )

    def promote(self, current: Route, reason: str) -> Route:
        return Route(self.advanced_model, current.effort or self.advanced_effort, reason, self.provider)


class BudgetLimit(Exception):
    """No further model work can safely be attempted under the selected budget."""

def context_estimate(messages: list[dict], tools: list[dict]) -> int:
    payload = json.dumps({"messages": messages, "tools": tools}, ensure_ascii=False, separators=(",", ":"))
    # This deliberately overestimates typical tokenizers. It cannot see
    # provider-injected prompts or pricing rules.
    return len(payload.encode("utf-8", errors="replace")) + ESTIMATE_MARGIN



@dataclass
class TokenBudget:
    limit: int
    reported_used: int = 0
    complete: bool = True

    def output_allowance(self, messages: list[dict], tools: list[dict], output_cap: int) -> int:
        if not self.complete:
            raise BudgetLimit("Token budget cannot be tracked because an earlier request did not report usage.")
        remaining = self.limit - self.reported_used - context_estimate(messages, tools)
        if remaining < 1:
            raise BudgetLimit("The remaining token budget cannot cover the estimated request context.")
        return min(output_cap, remaining)

    def observe(self, usage) -> None:
        total = None
        if isinstance(usage, dict):
            reported = usage.get("total_tokens")
            prompt = usage.get("prompt_tokens")
            completion = usage.get("completion_tokens")
            if type(reported) is int and reported > 0:
                total = reported
            elif type(prompt) is int and type(completion) is int and min(prompt, completion) >= 0:
                total = prompt + completion
        if total is None or total == 0:
            self.complete = False
        else:
            self.reported_used += total

    def status(self) -> dict:
        return {
            "limit": self.limit,
            "reported_used": self.reported_used,
            "complete": self.complete,
            "limit_reached": self.reported_used >= self.limit,
        }


def usage_cost(usage, rate: Rate | None) -> tuple[Decimal | None, Decimal | None]:
    reported = estimated = None
    if isinstance(usage, dict):
        if usage.get("cost_usd") is not None:
            try:
                reported = usd_amount(usage["cost_usd"], "reported cost")
            except ValueError:
                pass
        prompt, output, total = (usage.get(field) for field in ("prompt_tokens", "completion_tokens", "total_tokens"))
        if rate and type(prompt) is int and type(output) is int and min(prompt, output) >= 0 and prompt + output > 0:
            estimated = rate.estimate(prompt, output)
            if type(total) is int and total > prompt + output:
                estimated += max(rate.input_usd_per_million, rate.output_usd_per_million) * (total - prompt - output) / 1_000_000
    return reported, estimated


@dataclass
class DollarBudget:
    limit: Decimal
    spent: Decimal = Decimal(0)
    complete: bool = True

    def output_allowance(self, messages: list[dict], tools: list[dict], output_cap: int, rate: Rate | None) -> int:
        if not self.complete:
            raise BudgetLimit("USD budget cannot be tracked because an earlier request did not report usable costs or tokens.")
        if rate is None:
            raise BudgetLimit("USD budget requires configured input and output prices for the selected model.")
        remaining = self.limit - self.spent - rate.estimate(context_estimate(messages, tools), 0)
        if remaining < 0 or self.spent >= self.limit:
            raise BudgetLimit("The remaining USD budget cannot cover the estimated request context.")
        if rate.output_usd_per_million:
            output_cap = min(output_cap, int(remaining * 1_000_000 / rate.output_usd_per_million))
        if output_cap < 1:
            raise BudgetLimit("The remaining USD budget cannot cover even one output token.")
        return output_cap

    def observe(self, reported: Decimal | None, estimated: Decimal | None) -> None:
        known = [amount for amount in (reported, estimated) if amount is not None]
        if known:
            self.spent += max(known)
        else:
            self.complete = False

    def status(self) -> dict:
        return {"limit_usd": str(self.limit), "accounted_usd": str(self.spent),
                "complete": self.complete, "limit_reached": self.spent >= self.limit}

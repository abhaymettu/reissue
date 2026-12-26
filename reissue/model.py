"""Portable inputs. Policy dates and case dates are independent civil days."""

from dataclasses import dataclass, field
from datetime import date
from typing import Iterable


def day(value: str) -> str:
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise ValueError(f"expected YYYY-MM-DD, got {value!r}")
    return value


def label(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip() or "\0" in value:
        raise ValueError(f"expected a nonempty trimmed string, got {value!r}")
    return value


def _facts(values: dict[str, str]) -> None:
    if not isinstance(values, dict):
        raise ValueError("expected a fact mapping")
    for k, v in values.items():
        label(k)
        label(v)


@dataclass(frozen=True)
class Case:
    key: str
    kind: str
    on: str
    facts: dict[str, str]
    owner: str = "desk"

    def __post_init__(self):
        label(self.key)
        label(self.kind)
        day(self.on)
        _facts(self.facts)
        label(self.owner)


@dataclass(frozen=True)
class Rule:
    key: str
    kind: str
    outcome: str
    when: dict[str, str] = field(default_factory=dict)
    start: str = "0001-01-01"
    end: str = "9999-12-31"
    priority: int = 0
    since: str = "0001-01-01"
    until: str = "9999-12-31"

    def __post_init__(self):
        label(self.key)
        label(self.kind)
        label(self.outcome)
        _facts(self.when)
        if day(self.start) > day(self.end) or day(self.since) > day(self.until):
            raise ValueError(f"{self.key}: inverted date range")
        if type(self.priority) is not int or not -(2**31) <= self.priority < 2**31:
            raise ValueError(f"{self.key}: expected an integer priority in the signed 32-bit range")

    def active(self, today: str) -> bool:
        return self.since <= today <= self.until


@dataclass(frozen=True)
class Verdict:
    outcome: str
    reason: str
    rules: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()


def decide(case: Case, rules: Iterable[Rule], today: str) -> Verdict:
    """Evaluate a case without a database. A possibly decisive missing fact stops automation."""
    day(today)
    possible = []
    best = None
    for rule in rules:
        if rule.kind != case.kind or not rule.active(today) or not rule.start <= case.on <= rule.end:
            continue
        if any(k in case.facts and case.facts[k] != v for k, v in rule.when.items()):
            continue
        missing = rule.when.keys() - case.facts.keys()
        possible.append((rule, missing))
        if not missing and (best is None or rule.priority > best):
            best = rule.priority
    if not possible:
        return Verdict("review", "no applicable rule")
    decisive = [(r, m) for r, m in possible if best is None or r.priority >= best]
    keys = tuple(sorted(r.key for r, _ in decisive))
    unknown = tuple(sorted({key for _, missing in decisive for key in missing}))
    if unknown:
        return Verdict("review", "missing facts", keys, unknown)
    outcomes = {r.outcome for r, _ in decisive}
    if len(outcomes) > 1:
        return Verdict("review", "conflicting rules", keys)
    outcome = outcomes.pop()
    return Verdict(outcome, "manual rule" if outcome == "review" else "matched", keys)

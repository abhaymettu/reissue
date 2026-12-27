"""Portable inputs. Policy dates and case dates are independent civil days."""

from dataclasses import dataclass, field
from datetime import date
from typing import Iterable

INT64_MIN = -(2**63)
INT64_MAX = 2**63 - 1


def day(value: str) -> str:
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise ValueError(f"expected YYYY-MM-DD, got {value!r}")
    return value


def _raw_str(value: str) -> str:
    return value if type(value) is str else str.__str__(value)


def label(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"expected a nonempty trimmed string, got {value!r}")
    raw = _raw_str(value)
    stripped = raw.strip()
    if not stripped or raw != stripped or "\0" in raw:
        raise ValueError(f"expected a nonempty trimmed string, got {value!r}")
    return value


def _int64(value: object) -> int:
    if type(value) is not int or not INT64_MIN <= value <= INT64_MAX:
        raise ValueError(f"expected a signed 64-bit integer, got {value!r}")
    return value


@dataclass(frozen=True)
class Range:
    """Inclusive signed 64-bit integer interval. At least one bound is required."""

    low: int | None = None
    high: int | None = None

    def __post_init__(self):
        if self.low is None and self.high is None:
            raise ValueError("Range requires at least one bound")
        if self.low is not None:
            _int64(self.low)
        if self.high is not None:
            _int64(self.high)
        if self.low is not None and self.high is not None and self.low > self.high:
            raise ValueError(f"empty integer range [{self.low}, {self.high}]")

    @classmethod
    def above(cls, value: int) -> "Range":
        """Strictly greater than value (> value)."""
        return cls(low=_int64(value) + 1)

    @classmethod
    def below(cls, value: int) -> "Range":
        """Strictly less than value (< value)."""
        return cls(high=_int64(value) - 1)

    def contains(self, value: int) -> bool:
        if self.low is not None and value < self.low:
            return False
        if self.high is not None and value > self.high:
            return False
        return True


def _case_facts(values: dict[str, str | int]) -> None:
    if not isinstance(values, dict):
        raise ValueError("expected a fact mapping")
    for k, v in values.items():
        label(k)
        if type(v) is int:
            _int64(v)
        else:
            label(v)


def _rule_when(values: dict[str, str | Range]) -> None:
    if not isinstance(values, dict):
        raise ValueError("expected a condition mapping")
    for k, v in values.items():
        label(k)
        if not isinstance(v, Range):
            label(v)


@dataclass(frozen=True)
class Case:
    key: str
    kind: str
    on: str
    facts: dict[str, str | int]
    owner: str = "desk"

    def __post_init__(self):
        label(self.key)
        label(self.kind)
        day(self.on)
        _case_facts(self.facts)
        label(self.owner)


@dataclass(frozen=True)
class Rule:
    key: str
    kind: str
    outcome: str
    when: dict[str, str | Range] = field(default_factory=dict)
    start: str = "0001-01-01"
    end: str = "9999-12-31"
    priority: int = 0
    since: str = "0001-01-01"
    until: str = "9999-12-31"

    def __post_init__(self):
        label(self.key)
        label(self.kind)
        label(self.outcome)
        _rule_when(self.when)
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
    """Evaluate a case without a database. A possibly decisive missing or mismatched fact stops automation."""
    tday = _raw_str(day(today))
    ckind = _raw_str(case.kind)
    con = _raw_str(case.on)
    raw_facts = case.facts
    if any(type(k) is not str for k in raw_facts):
        raw_facts = {_raw_str(k): v for k, v in raw_facts.items()}
    possible = []
    best = None
    for rule in rules:
        if (
            _raw_str(rule.kind) != ckind
            or not (_raw_str(rule.since) <= tday <= _raw_str(rule.until))
            or not (_raw_str(rule.start) <= con <= _raw_str(rule.end))
        ):
            continue
        falsified = False
        missing = set()
        for k, cond in rule.when.items():
            rk = _raw_str(k)
            if rk not in raw_facts:
                missing.add(rk)
                continue
            val = raw_facts[rk]
            if isinstance(cond, Range):
                if type(val) is int:
                    if not cond.contains(val):
                        falsified = True
                        break
                else:
                    # Non-integer evidence on a numeric predicate is ambiguous, not falsified.
                    missing.add(rk)
            else:
                if isinstance(val, str):
                    if _raw_str(val) != _raw_str(cond):
                        falsified = True
                        break
                else:
                    missing.add(rk)
        if falsified:
            continue
        possible.append((rule, missing))
        if not missing and (best is None or rule.priority > best):
            best = rule.priority
    if not possible:
        return Verdict("review", "no applicable rule")
    decisive = [(r, m) for r, m in possible if best is None or r.priority >= best]
    keys = tuple(sorted(_raw_str(r.key) for r, _ in decisive))
    unknown = tuple(sorted({key for _, missing in decisive for key in missing}))
    if unknown:
        return Verdict("review", "missing facts", keys, unknown)
    outcomes = {_raw_str(r.outcome) for r, _ in decisive}
    if len(outcomes) > 1:
        return Verdict("review", "conflicting rules", keys)
    outcome = outcomes.pop()
    return Verdict(outcome, "manual rule" if outcome == "review" else "matched", keys)

"""Reuse verifiable parts of local drafts across a change in their inputs."""

from dataclasses import dataclass
from typing import Callable

from .ledger import Change, Proposal, Stale
from .model import label


@dataclass(frozen=True)
class Render:
    value: str | None
    ran: tuple[str, ...]
    reused: tuple[str, ...]
    values: dict[str, str]


@dataclass(frozen=True)
class _Trace:
    result: str
    reads: tuple[tuple[str, str, str | None], ...]


class Inputs:
    """A step may depend only on values read through these methods."""

    def __init__(self, read):
        self._read = read

    def fact(self, name: str) -> str | None:
        return self._read("fact", label(name))

    def step(self, name: str) -> str:
        return self._read("step", label(name))

    def outcome(self) -> str:
        return self._read("outcome", "")


class Workflow:
    """One deterministic recipe. Give each worker its own instance."""

    def __init__(self, output: str, steps: dict[str, Callable[[Inputs], str]]):
        self._output = label(output)
        self._steps = {label(k): fn for k, fn in steps.items()}
        if output not in steps or not all(map(callable, steps.values())):
            raise ValueError("expected a named output and callable steps")
        self._drafts: dict[str, dict[str, _Trace]] = {}

    def forget(self, key: str):
        """Release a draft and its observed inputs when the worker is done."""
        self._drafts.pop(key, None)

    def draft(self, proposal: Proposal) -> Render:
        return self._render(proposal, proposal.verdict, remember=True)

    def preview(self, proposal: Proposal, change: Change) -> Render:
        """Rehearse a change. No hypothetical output enters the worker's cache."""
        if (proposal.case.key != change.key or proposal.case.owner != change.owner
                or proposal.version != change.version or proposal.verdict != change.before):
            raise Stale("change and draft refer to different proposals")
        return self._render(proposal, change.after, remember=False)

    def _render(self, proposal, verdict, *, remember):
        if proposal.closed:
            raise Stale("cannot draft a completed action")
        case = proposal.case
        if verdict.outcome == "review":
            if remember:
                self.forget(case.key)
            return Render(None, (), (), {})

        previous = self._drafts.get(case.key, {})
        current = {}
        active = set()
        ran, reused = [], []

        def resolve(kind, name):
            if kind == "fact":
                return case.facts.get(name)
            if kind == "outcome":
                return verdict.outcome
            return visit(name)

        def visit(name):
            if name in current:
                return current[name].result
            if name in active:
                raise ValueError(f"cyclic workflow at {name}")
            if name not in self._steps:
                raise ValueError(f"unknown step {name}")
            active.add(name)
            trace = previous.get(name)
            # Check in execution order. After a branch condition changes, even
            # reading its old children could evaluate code that no longer applies.
            if trace and all(resolve(k, n) == v for k, n, v in trace.reads):
                reused.append(name)
            else:
                reads = []

                def record(kind, key):
                    value = resolve(kind, key)
                    reads.append((kind, key, value))
                    return value

                result = self._steps[name](Inputs(record))
                if not isinstance(result, str):
                    raise TypeError(f"step {name} must return a string")
                trace = _Trace(result, tuple(reads))
                ran.append(name)
            current[name] = trace
            active.remove(name)
            return trace.result

        result = visit(self._output)
        if remember:
            self._drafts[case.key] = current
        return Render(result, tuple(ran), tuple(reused),
                      {name: trace.result for name, trace in current.items()})

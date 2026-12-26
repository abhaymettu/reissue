"""Minimal reusable adapter connecting preexisting typed Python records to a Ledger."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields, is_dataclass
from typing import Any, Callable

from .ledger import Ledger, Preview, Proposal, Stale
from .model import INT64_MAX, INT64_MIN, Case, Rule, Verdict

_MISSING = object()


def _strict_eq(a: Any, b: Any) -> bool:
    if a is b:
        return True
    if a is _MISSING or b is _MISSING:
        return False
    return type(a) is type(b) and a == b


def facts_from(
    obj: Any,
    *,
    derived: dict[str, str | int] | None = None,
    exclude: frozenset[str] = frozenset(),
) -> dict[str, str | int]:
    """Project nested dataclass/dict scalars into Case facts (str or signed 64-bit int).

    - Preserves signed 64-bit int natively for Range predicates (raises on int overflow).
    - Converts bool to 'true'/'false'; keeps nonempty trimmed str without NUL.
    - Omits None, collections (tuples/lists/sets), and unsupported types (e.g. float) so
      any policy rule referencing them routes to review rather than auto-approving.
    """
    facts: dict[str, str | int] = {}

    def walk(value: Any, prefix: str) -> None:
        if value is None or prefix in exclude:
            return
        if isinstance(value, bool):
            if prefix:
                facts[prefix] = "true" if value else "false"
            return
        if type(value) is int:
            if not INT64_MIN <= value <= INT64_MAX:
                raise ValueError(f"{prefix}: integer {value} outside signed 64-bit range")
            if prefix:
                facts[prefix] = value
            return
        if isinstance(value, str):
            stripped = value.strip()
            if prefix and stripped and stripped == value and "\0" not in value:
                facts[prefix] = value
            return
        if is_dataclass(value) and not isinstance(value, type):
            for f in fields(value):
                walk(getattr(value, f.name), f"{prefix}.{f.name}" if prefix else f.name)
            return
        if isinstance(value, Mapping):
            for k, v in value.items():
                if isinstance(k, str) and k.strip() and k == k.strip() and "\0" not in k:
                    walk(v, f"{prefix}.{k}" if prefix else k)

    walk(obj, "")
    if derived:
        for k, v in derived.items():
            if v is not None:
                facts[k] = v
    return facts


def _resolve_path(root: Any, path: tuple[str, ...]) -> Any:
    cur = root
    for part in path:
        if cur is None:
            return _MISSING
        if isinstance(cur, Mapping):
            if part not in cur:
                return _MISSING
            cur = cur[part]
        elif hasattr(cur, part):
            cur = getattr(cur, part)
        else:
            return _MISSING
    return cur


def _wrap(val: Any, path: tuple[str, ...], rec: Callable[[tuple], None]) -> Any:
    if is_dataclass(val) and not isinstance(val, type):
        return _TrackedView(val, path, rec)
    if isinstance(val, Mapping):
        return _TrackedMapping(val, path, rec)
    return val


class _TrackedMapping:
    __slots__ = ("_data", "_path", "_rec")

    def __init__(self, data: Mapping[str, Any], path: tuple[str, ...], rec: Callable[[tuple], None]):
        self._data = data
        self._path = path
        self._rec = rec

    def get(self, key: str, default: Any = None) -> Any:
        raw = self._data.get(key, _MISSING)
        self._rec(("key", self._path, key, raw))
        return default if raw is _MISSING else _wrap(raw, (*self._path, key), self._rec)

    def __getitem__(self, key: str) -> Any:
        raw = self._data.get(key, _MISSING)
        self._rec(("key", self._path, key, raw))
        if raw is _MISSING:
            raise KeyError(key)
        return _wrap(raw, (*self._path, key), self._rec)

    def __contains__(self, key: object) -> bool:
        present = key in self._data
        self._rec(("has", self._path, key, present))
        return present


class _TrackedView:
    __slots__ = ("_obj", "_path", "_rec")

    def __init__(self, obj: Any, path: tuple[str, ...], rec: Callable[[tuple], None]):
        object.__setattr__(self, "_obj", obj)
        object.__setattr__(self, "_path", path)
        object.__setattr__(self, "_rec", rec)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("tracked record view is read-only")

    def __getattr__(self, name: str) -> Any:
        obj = object.__getattribute__(self, "_obj")
        path = object.__getattribute__(self, "_path")
        rec = object.__getattribute__(self, "_rec")
        val = getattr(obj, name)
        child = (*path, name)
        wrapped = _wrap(val, child, rec)
        if wrapped is val:
            rec(("attr", child, val))
        return wrapped


@dataclass(frozen=True)
class _StepTrace:
    fn: Callable[..., Any]
    result: Any
    reads: tuple[tuple, ...]


class StepContext:
    """Typed context passed to each step. Tracks record, metadata, and step reads."""

    def __init__(self, record_view: Any, meta_reader: Callable[[str], Any], step_reader: Callable[[str], Any]):
        self.record = record_view
        self._meta = meta_reader
        self._step = step_reader

    def step(self, name: str) -> Any:
        return self._step(name)

    @property
    def key(self) -> str:
        return self._meta("key")

    @property
    def on(self) -> str:
        return self._meta("on")

    @property
    def owner(self) -> str:
        return self._meta("owner")

    @property
    def outcome(self) -> str:
        return self._meta("outcome")

    @property
    def rules(self) -> tuple[str, ...]:
        return self._meta("rules")

    @property
    def reason(self) -> str:
        return self._meta("reason")


@dataclass(frozen=True)
class TypedRender:
    value: Any
    ran: tuple[str, ...]
    reused: tuple[str, ...]
    values: dict[str, Any]


class _Pipeline:
    def __init__(self, output: str, steps: dict[str, Callable[[StepContext], Any]]):
        if output not in steps or not all(callable(fn) for fn in steps.values()):
            raise ValueError("expected a named output and callable steps")
        self._output = output
        self._steps = dict(steps)
        self._cache: dict[str, dict[str, _StepTrace]] = {}

    def replace_steps(self, updates: dict[str, Callable[[StepContext], Any]]) -> None:
        for name, fn in updates.items():
            if not callable(fn):
                raise ValueError(f"step {name!r} must be callable")
            self._steps[name] = fn

    def forget(self, key: str) -> None:
        self._cache.pop(key, None)

    def render(self, record: Any, proposal: Proposal, verdict: Verdict, *, remember: bool) -> TypedRender:
        if proposal.closed:
            raise Stale("cannot draft a completed action")
        if verdict.outcome == "review":
            if remember:
                self.forget(proposal.case.key)
            return TypedRender(None, (), (), {})

        meta = {
            "key": proposal.case.key,
            "on": proposal.case.on,
            "owner": proposal.case.owner,
            "outcome": verdict.outcome,
            "rules": verdict.rules,
            "reason": verdict.reason,
        }
        previous = self._cache.get(proposal.case.key, {})
        current: dict[str, _StepTrace] = {}
        active: set[str] = set()
        ran: list[str] = []
        reused: list[str] = []

        def valid(entry: tuple) -> bool:
            kind = entry[0]
            if kind == "attr":
                return _strict_eq(_resolve_path(record, entry[1]), entry[2])
            if kind == "key":
                m = _resolve_path(record, entry[1])
                cur = m.get(entry[2], _MISSING) if isinstance(m, Mapping) else _MISSING
                return _strict_eq(cur, entry[3])
            if kind == "has":
                m = _resolve_path(record, entry[1])
                return ((entry[2] in m) if isinstance(m, Mapping) else False) is entry[3]
            if kind == "meta":
                return _strict_eq(meta[entry[1]], entry[2])
            if kind == "step":
                return _strict_eq(visit(entry[1]), entry[2])
            raise ValueError(f"unknown read kind {kind!r}")

        def visit(name: str) -> Any:
            if name in current:
                return current[name].result
            if name in active:
                raise ValueError(f"cyclic pipeline at {name}")
            if name not in self._steps:
                raise ValueError(f"unknown step {name}")
            active.add(name)
            try:
                fn = self._steps[name]
                trace = previous.get(name)
                if trace is not None and trace.fn is fn and all(valid(r) for r in trace.reads):
                    reused.append(name)
                else:
                    reads: list[tuple] = []

                    def read_meta(field_name: str) -> Any:
                        val = meta[field_name]
                        reads.append(("meta", field_name, val))
                        return val

                    def read_step(dep_name: str) -> Any:
                        val = visit(dep_name)
                        reads.append(("step", dep_name, val))
                        return val

                    ctx = StepContext(_TrackedView(record, (), reads.append), read_meta, read_step)
                    trace = _StepTrace(fn=fn, result=fn(ctx), reads=tuple(reads))
                    ran.append(name)
                current[name] = trace
                return trace.result
            finally:
                active.remove(name)

        output_val = visit(self._output)
        if remember:
            self._cache[proposal.case.key] = current
        return TypedRender(output_val, tuple(ran), tuple(reused), {k: t.result for k, t in current.items()})


@dataclass(frozen=True)
class TeamSpec:
    """Declarative binding connecting one domain record type and step pipeline to a Ledger."""

    kind: str
    record_type: type
    key_of: Callable[[Any], str]
    date_of: Callable[[Any], str]
    owner_of: Callable[[Any], str]
    set_owner: Callable[[Any, str], Any]
    output: str
    steps: dict[str, Callable[[StepContext], Any]]
    derived_facts: Callable[[Any], dict[str, str | int]] | None = None
    exclude_fields: frozenset[str] = frozenset()


class Adapter:
    """Reusable multi-team runner over one SQLite Ledger with typed read-traced reuse."""

    def __init__(self, db_path: str = ":memory:"):
        self.db = Ledger(db_path)
        self._by_kind: dict[str, TeamSpec] = {}
        self._by_type: dict[type, TeamSpec] = {}
        self._pipelines: dict[str, _Pipeline] = {}
        self._records: dict[str, Any] = {}

    def __enter__(self) -> "Adapter":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        self.db.close()

    def register(self, spec: TeamSpec) -> None:
        self._by_kind[spec.kind] = spec
        self._by_type[spec.record_type] = spec
        self._pipelines[spec.kind] = _Pipeline(spec.output, spec.steps)

    def replace_steps(self, kind: str, updates: dict[str, Callable[[StepContext], Any]]) -> None:
        self._pipelines[kind].replace_steps(updates)

    def attach(self, records) -> None:
        """Re-attach domain records from application storage after reopening a persisted Ledger."""
        for rec in records:
            spec = self._by_type[type(rec)]
            self._records[spec.key_of(rec)] = rec

    def _to_case(self, rec: Any) -> Case:
        spec = self._by_type[type(rec)]
        derived = spec.derived_facts(rec) if spec.derived_facts else None
        facts = facts_from(rec, derived=derived, exclude=spec.exclude_fields)
        return Case(spec.key_of(rec), spec.kind, spec.date_of(rec), facts, spec.owner_of(rec))

    def load(self, records, rules: tuple[Rule, ...] | list[Rule], today: str) -> None:
        cases = []
        for rec in records:
            spec = self._by_type[type(rec)]
            self._records[spec.key_of(rec)] = rec
            cases.append(self._to_case(rec))
        self.db.load(cases, rules, today)

    def add(self, rec: Any) -> Proposal:
        spec = self._by_type[type(rec)]
        p = self.db.add(self._to_case(rec))
        self._records[spec.key_of(rec)] = rec
        return p

    def revise(self, rec: Any, version: int) -> Proposal:
        spec = self._by_type[type(rec)]
        p = self.db.revise(self._to_case(rec), version)
        self._records[spec.key_of(rec)] = rec
        return p

    def transfer(self, key: str, version: int, owner: str) -> Proposal:
        p = self.db.transfer(key, version, owner)
        if key in self._records:
            spec = self._by_kind[p.case.kind]
            self._records[key] = spec.set_owner(self._records[key], owner)
        return p

    def finish(self, key: str, version: int) -> Proposal:
        p = self.db.finish(key, version)
        self._pipelines[p.case.kind].forget(key)
        return p

    def draft(self, key: str) -> TypedRender:
        proposal = self.db.get(key)
        if key not in self._records:
            raise KeyError(f"{key}: domain record not attached; call attach() after restart")
        return self._pipelines[proposal.case.kind].render(
            self._records[key], proposal, proposal.verdict, remember=True
        )

    def preview(self, rules, today: str | None = None) -> tuple[Preview, dict[str, TypedRender]]:
        plan = self.db.preview(rules, today)
        rehearsed: dict[str, TypedRender] = {}
        for change in plan.changes:
            proposal = self.db.get(change.key)
            if (
                proposal.case.key != change.key
                or proposal.case.owner != change.owner
                or proposal.version != change.version
                or proposal.verdict != change.before
            ):
                raise Stale("change and draft refer to different proposals")
            rehearsed[change.key] = self._pipelines[proposal.case.kind].render(
                self._records[change.key], proposal, change.after, remember=False
            )
        return plan, rehearsed

    def approve(self, rules, token: str, today: str | None = None, *, by: str) -> Preview:
        return self.db.approve(rules, token, today, by=by)

    def get(self, key: str) -> Proposal:
        return self.db.get(key)

    def pending(self) -> tuple[Proposal, ...]:
        return self.db.pending()

    def rules(self, revision: int | None = None) -> tuple[Rule, ...]:
        return self.db.rules(revision)

    def history(self, key: str):
        return self.db.history(key)

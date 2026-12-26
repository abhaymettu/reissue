"""Smallest reusable portability bridge built strictly on top of reissue.Ledger.

Solves three concrete portability frictions when adopting Reissue into
preexisting typed Python application code (without modifying reissue/):
1. Automatic recursive scalar fact projection (flatten_facts) — eliminates
   per-field manual Case mappers and prevents missed invalidations when a new
   policy rule references an existing domain attribute (Maintenance Change M1/M2).
2. Read-tracking typed proxy (TrackedView + TypedPipeline) — lets preexisting
   typed domain functions stay intact (no JSON string round-tripping, no manual
   dependency tables), automatically exposes owner/on/key/rules metadata, and
   detects both new field reads and per-step function swaps (Maintenance Change M3).
3. Multi-team Ledger binding (TeamSpec + OrgCompiler) — shares one atomic
   reissue.Ledger across teams so adapting a second workflow is purely declarative.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields, is_dataclass
from typing import Any, Callable

from reissue import Case, Change, Ledger, Preview, Proposal, Rule, Stale, Verdict

from .oracle import PolicyRule


_MISSING = object()


def _strict_eq(a: Any, b: Any) -> bool:
    """Exact type + value equality so bool True does not match int 1."""
    if a is b:
        return True
    if a is _MISSING or b is _MISSING:
        return False
    return type(a) is type(b) and a == b


def flatten_facts(
    obj: Any,
    *,
    derived: dict[str, str] | None = None,
    exclude: frozenset[str] = frozenset(),
) -> dict[str, str]:
    """Deterministically project nested dataclass/dict scalars into Reissue string facts.

    - Omits None values so Reissue's missing-fact index treats them as unknown.
    - Converts bool -> 'true'/'false', int -> decimal string, nonempty trimmed str -> str.
    - Skips sequences (e.g. line_items) to avoid bloating SQLite postings with JSON blobs.
    """
    facts: dict[str, str] = {}

    def walk(value: Any, prefix: str) -> None:
        if value is None or prefix in exclude:
            return
        if isinstance(value, bool):
            if prefix:
                facts[prefix] = "true" if value else "false"
            return
        if isinstance(value, int):
            if prefix:
                facts[prefix] = str(value)
            return
        if isinstance(value, str):
            stripped = value.strip()
            if prefix and stripped and stripped == value and "\0" not in value:
                facts[prefix] = value
            return
        if is_dataclass(value) and not isinstance(value, type):
            for f in fields(value):
                child_path = f"{prefix}.{f.name}" if prefix else f.name
                walk(getattr(value, f.name), child_path)
            return
        if isinstance(value, Mapping):
            for k, v in value.items():
                if not isinstance(k, str) or not k.strip():
                    continue
                child_path = f"{prefix}.{k}" if prefix else k
                walk(v, child_path)
            return
        # Sequences / sets / opaque objects stay on the raw domain record for TrackedView.

    walk(obj, "")
    if derived:
        for k, v in derived.items():
            if v is not None:
                facts[k] = v
    return facts


def _resolve_attr_path(root: Any, path: tuple[str, ...]) -> Any:
    cur = root
    for part in path:
        if cur is None:
            return _MISSING
        if isinstance(cur, Mapping):
            if part not in cur:
                return _MISSING
            cur = cur[part]
        else:
            if not hasattr(cur, part):
                return _MISSING
            cur = getattr(cur, part)
    return cur


class TrackedMapping:
    """Read-tracking proxy for nested dicts (e.g. extra_attrs)."""

    __slots__ = ("_data", "_path", "_record")

    def __init__(self, data: Mapping[str, Any], path: tuple[str, ...], record: Callable[[tuple], None]):
        self._data = data
        self._path = path
        self._record = record

    def get(self, key: str, default: Any = None) -> Any:
        raw = self._data.get(key, _MISSING)
        self._record(("key", self._path, key, raw))
        if raw is _MISSING:
            return default
        return _wrap_if_structured(raw, (*self._path, key), self._record)

    def __getitem__(self, key: str) -> Any:
        raw = self._data.get(key, _MISSING)
        self._record(("key", self._path, key, raw))
        if raw is _MISSING:
            raise KeyError(key)
        return _wrap_if_structured(raw, (*self._path, key), self._record)

    def __contains__(self, key: object) -> bool:
        present = key in self._data
        self._record(("has", self._path, key, present))
        return present


class TrackedView:
    """Read-tracking proxy around preexisting Python dataclasses/objects.

    Nested dataclasses and mappings return child proxies lazily so reading
    vendor.country does not create a false dependency on vendor.tier.
    """

    __slots__ = ("_obj", "_path", "_record")

    def __init__(self, obj: Any, path: tuple[str, ...], record: Callable[[tuple], None]):
        object.__setattr__(self, "_obj", obj)
        object.__setattr__(self, "_path", path)
        object.__setattr__(self, "_record", record)

    def __getattr__(self, name: str) -> Any:
        obj = object.__getattribute__(self, "_obj")
        path = object.__getattribute__(self, "_path")
        rec = object.__getattribute__(self, "_record")
        val = getattr(obj, name)
        child_path = (*path, name)
        wrapped = _wrap_if_structured(val, child_path, rec)
        if wrapped is val:
            rec(("attr", child_path, val))
        return wrapped


def _wrap_if_structured(val: Any, path: tuple[str, ...], rec: Callable[[tuple], None]) -> Any:
    if is_dataclass(val) and not isinstance(val, type):
        return TrackedView(val, path, rec)
    if isinstance(val, Mapping):
        return TrackedMapping(val, path, rec)
    return val


@dataclass(frozen=True)
class _StepTrace:
    fn: Callable[..., Any]
    result: Any
    reads: tuple[tuple, ...]


class StepContext:
    """Typed context handed to each step. Tracks record, metadata, and step reads."""

    def __init__(self, record_view: TrackedView, meta_reader: Callable[[str], Any], step_reader: Callable[[str], Any]):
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


class TypedPipeline:
    """Read-traced typed step DAG with branch safety and per-step code-change detection."""

    def __init__(self, output: str, steps: dict[str, Callable[[StepContext], Any]]):
        if output not in steps or not all(callable(fn) for fn in steps.values()):
            raise ValueError("expected a named output and callable steps")
        self._output = output
        self._steps = dict(steps)
        self._cache: dict[str, dict[str, _StepTrace]] = {}

    def replace_steps(self, updates: dict[str, Callable[[StepContext], Any]]) -> None:
        """Swap one or more step functions without flushing unrelated cached steps."""
        for name, fn in updates.items():
            if not callable(fn):
                raise ValueError(f"step {name!r} must be callable")
            self._steps[name] = fn

    def forget(self, key: str) -> None:
        self._cache.pop(key, None)

    def render(
        self,
        record: Any,
        proposal: Proposal,
        verdict: Verdict,
        *,
        remember: bool,
    ) -> TypedRender:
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

        def read_valid(entry: tuple) -> bool:
            kind = entry[0]
            if kind == "attr":
                _, path, old_val = entry
                return _strict_eq(_resolve_attr_path(record, path), old_val)
            if kind == "key":
                _, path, map_key, old_val = entry
                m = _resolve_attr_path(record, path)
                cur = m.get(map_key, _MISSING) if isinstance(m, Mapping) else _MISSING
                return _strict_eq(cur, old_val)
            if kind == "has":
                _, path, map_key, old_val = entry
                m = _resolve_attr_path(record, path)
                cur = (map_key in m) if isinstance(m, Mapping) else False
                return cur is old_val
            if kind == "meta":
                _, name, old_val = entry
                return _strict_eq(meta[name], old_val)
            if kind == "step":
                _, dep_name, old_val = entry
                return _strict_eq(visit(dep_name), old_val)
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
                if trace is not None and trace.fn is fn and all(read_valid(r) for r in trace.reads):
                    reused.append(name)
                else:
                    reads: list[tuple] = []

                    def record_read(entry: tuple) -> None:
                        reads.append(entry)

                    def read_meta(field_name: str) -> Any:
                        val = meta[field_name]
                        reads.append(("meta", field_name, val))
                        return val

                    def read_step(dep_name: str) -> Any:
                        val = visit(dep_name)
                        reads.append(("step", dep_name, val))
                        return val

                    ctx = StepContext(TrackedView(record, (), record_read), read_meta, read_step)
                    result = fn(ctx)
                    trace = _StepTrace(fn=fn, result=result, reads=tuple(reads))
                    ran.append(name)
                current[name] = trace
                return trace.result
            finally:
                active.remove(name)

        output_val = visit(self._output)
        if remember:
            self._cache[proposal.case.key] = current
        return TypedRender(
            output_val,
            tuple(ran),
            tuple(reused),
            {name: t.result for name, t in current.items()},
        )


@dataclass(frozen=True)
class TeamSpec:
    """Declarative binding connecting one preexisting team workflow to a shared Ledger."""

    kind: str
    record_type: type
    key_of: Callable[[Any], str]
    date_of: Callable[[Any], str]
    owner_of: Callable[[Any], str]
    set_owner: Callable[[Any, str], Any]
    output: str
    steps: dict[str, Callable[[StepContext], Any]]
    derived_facts: Callable[[Any], dict[str, str]] | None = None
    exclude_fields: frozenset[str] = frozenset()


def to_reissue_rules(rules: tuple[PolicyRule, ...]) -> tuple[Rule, ...]:
    out = []
    for r in rules:
        if r.ranges:
            raise ValueError(
                f"Reissue Rule.when only supports exact string equality; cannot represent range predicates on {r.key}"
            )
        out.append(
            Rule(
                key=r.key,
                kind=r.kind,
                outcome=r.outcome,
                when=dict(r.when),
                start=r.start,
                end=r.end,
                priority=r.priority,
                since=r.since,
                until=r.until,
            )
        )
    return tuple(out)


class OrgCompiler:
    """Multi-team wrapper around one reissue.Ledger with automatic projection & typed reuse."""

    def __init__(self, db_path: str = ":memory:"):
        self.db = Ledger(db_path)
        self._specs_by_kind: dict[str, TeamSpec] = {}
        self._specs_by_type: dict[type, TeamSpec] = {}
        self._pipelines: dict[str, TypedPipeline] = {}
        self._records: dict[str, Any] = {}

    def close(self) -> None:
        self.db.close()

    def register_team(self, spec: TeamSpec) -> None:
        self._specs_by_kind[spec.kind] = spec
        self._specs_by_type[spec.record_type] = spec
        self._pipelines[spec.kind] = TypedPipeline(spec.output, spec.steps)

    def update_team_steps(self, kind: str, updates: dict[str, Callable[[StepContext], Any]]) -> None:
        self._pipelines[kind].replace_steps(updates)

    def _spec_for_record(self, rec: Any) -> TeamSpec:
        return self._specs_by_type[type(rec)]

    def _to_case(self, rec: Any) -> Case:
        spec = self._spec_for_record(rec)
        derived = spec.derived_facts(rec) if spec.derived_facts else None
        facts = flatten_facts(rec, derived=derived, exclude=spec.exclude_fields)
        return Case(spec.key_of(rec), spec.kind, spec.date_of(rec), facts, spec.owner_of(rec))

    def load(self, records, rules: tuple[PolicyRule, ...], today: str) -> None:
        cases = []
        for rec in records:
            spec = self._spec_for_record(rec)
            self._records[spec.key_of(rec)] = rec
            cases.append(self._to_case(rec))
        self.db.load(cases, to_reissue_rules(rules), today)

    def add(self, rec: Any) -> Proposal:
        spec = self._spec_for_record(rec)
        p = self.db.add(self._to_case(rec))
        self._records[spec.key_of(rec)] = rec
        return p

    def revise(self, rec: Any, version: int) -> Proposal:
        spec = self._spec_for_record(rec)
        p = self.db.revise(self._to_case(rec), version)
        self._records[spec.key_of(rec)] = rec
        return p

    def transfer(self, key: str, version: int, owner: str) -> Proposal:
        p = self.db.transfer(key, version, owner)
        spec = self._specs_by_kind[p.case.kind]
        self._records[key] = spec.set_owner(self._records[key], owner)
        return p

    def finish(self, key: str, version: int) -> Proposal:
        p = self.db.finish(key, version)
        self._pipelines[p.case.kind].forget(key)
        return p

    def draft(self, key: str) -> TypedRender:
        proposal = self.db.get(key)
        return self._pipelines[proposal.case.kind].render(
            self._records[key], proposal, proposal.verdict, remember=True
        )

    def preview(
        self, rules: tuple[PolicyRule, ...], today: str | None = None
    ) -> tuple[Preview, dict[str, TypedRender]]:
        plan = self.db.preview(to_reissue_rules(rules), today)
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

    def approve(
        self, rules: tuple[PolicyRule, ...], token: str, today: str | None = None, *, by: str
    ) -> Preview:
        return self.db.approve(to_reissue_rules(rules), token, today, by=by)

    def get(self, key: str) -> Proposal:
        return self.db.get(key)

    def pending(self) -> tuple[Proposal, ...]:
        return self.db.pending()

    def migrate_kind(self, kind: str) -> int:
        """Re-project pending cases of one kind after a derived-band change (M4)."""
        migrated = 0
        for p in self.db.pending():
            if p.case.kind == kind:
                self.db.revise(self._to_case(self._records[p.case.key]), p.version)
                migrated += 1
        return migrated

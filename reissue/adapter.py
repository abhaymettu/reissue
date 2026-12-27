"""Minimal reusable adapter connecting preexisting typed Python records to a Ledger."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields, is_dataclass
from typing import Any, Callable

from .ledger import Ledger, Preview, Proposal, Stale
from .model import INT64_MAX, INT64_MIN, Case, Rule, Verdict

_MISSING = object()
_SCALAR_TYPES = frozenset({str, int, bool, tuple, float, type(None)})

# Type-dispatch caches avoid repeated dataclasses.fields() / ABC Mapping checks.
# 0 = plain/unwrapped, 1 = dataclass, 2 = Mapping.
_KIND_CACHE: dict[type, int] = {t: 0 for t in _SCALAR_TYPES}
_KIND_CACHE[dict] = 2
_DC_FIELDS: dict[type, tuple[str, ...]] = {}


def _type_kind(cls: type) -> int:
    kind = _KIND_CACHE.get(cls)
    if kind is not None:
        return kind
    if is_dataclass(cls):
        kind = 1
        _DC_FIELDS[cls] = tuple(f.name for f in fields(cls))
    elif issubclass(cls, Mapping):
        kind = 2
    else:
        kind = 0
    _KIND_CACHE[cls] = kind
    return kind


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
        t = type(value)
        if t is str:
            if prefix and value and not value[0].isspace() and not value[-1].isspace() and "\0" not in value:
                facts[prefix] = value
            return
        if t is int:
            if not INT64_MIN <= value <= INT64_MAX:
                raise ValueError(f"{prefix}: integer {value} outside signed 64-bit range")
            if prefix:
                facts[prefix] = value
            return
        if t is bool:
            if prefix:
                facts[prefix] = "true" if value else "false"
            return
        if t in _SCALAR_TYPES:
            return
        kind = _KIND_CACHE.get(t)
        if kind is None:
            kind = _type_kind(t)
        if kind == 1:
            for name in _DC_FIELDS[t]:
                walk(getattr(value, name), f"{prefix}.{name}" if prefix else name)
        elif kind == 2:
            for k, v in value.items():
                if type(k) is str and k and not k[0].isspace() and not k[-1].isspace() and "\0" not in k:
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
        t = type(cur)
        if t is dict:
            cur = cur.get(part, _MISSING)
            if cur is _MISSING:
                return _MISSING
        else:
            kind = _KIND_CACHE.get(t)
            if kind is None:
                kind = _type_kind(t)
            if kind == 2:
                cur = cur.get(part, _MISSING)
                if cur is _MISSING:
                    return _MISSING
            else:
                cur = getattr(cur, part, _MISSING)
                if cur is _MISSING:
                    return _MISSING
    return cur


class _TrackedMapping:
    __slots__ = ("_data", "_path", "_rec", "_seen")

    def __init__(
        self,
        data: Mapping[str, Any],
        path: tuple[str, ...],
        rec: Callable[[tuple], None],
        seen: set[tuple],
    ):
        self._data = data
        self._path = path
        self._rec = rec
        self._seen = seen

    def _record_key(self, key: str, raw: Any) -> None:
        sig = ("key", self._path, key)
        if sig not in self._seen:
            self._seen.add(sig)
            self._rec(("key", self._path, key, raw))

    def get(self, key: str, default: Any = None) -> Any:
        raw = self._data.get(key, _MISSING)
        self._record_key(key, raw)
        if raw is _MISSING:
            return default
        t = type(raw)
        if t in _SCALAR_TYPES:
            return raw
        kind = _KIND_CACHE.get(t)
        if kind is None:
            kind = _type_kind(t)
        if kind == 1:
            return _TrackedView(raw, (*self._path, key), self._rec, self._seen)
        if kind == 2:
            return _TrackedMapping(raw, (*self._path, key), self._rec, self._seen)
        return raw

    def __getitem__(self, key: str) -> Any:
        raw = self._data.get(key, _MISSING)
        self._record_key(key, raw)
        if raw is _MISSING:
            raise KeyError(key)
        t = type(raw)
        if t in _SCALAR_TYPES:
            return raw
        kind = _KIND_CACHE.get(t)
        if kind is None:
            kind = _type_kind(t)
        if kind == 1:
            return _TrackedView(raw, (*self._path, key), self._rec, self._seen)
        if kind == 2:
            return _TrackedMapping(raw, (*self._path, key), self._rec, self._seen)
        return raw

    def __contains__(self, key: object) -> bool:
        present = key in self._data
        sig = ("has", self._path, key)
        if sig not in self._seen:
            self._seen.add(sig)
            self._rec(("has", self._path, key, present))
        return present


class _TrackedView:
    __slots__ = ("_t_obj", "_t_path", "_t_rec", "_t_seen", "_t_children")

    def __init__(
        self,
        obj: Any,
        path: tuple[str, ...],
        rec: Callable[[tuple], None],
        seen: set[tuple],
    ):
        object.__setattr__(self, "_t_obj", obj)
        object.__setattr__(self, "_t_path", path)
        object.__setattr__(self, "_t_rec", rec)
        object.__setattr__(self, "_t_seen", seen)
        object.__setattr__(self, "_t_children", None)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("tracked record view is read-only")

    def __getattr__(self, name: str) -> Any:
        children = self._t_children
        if children is not None:
            cached = children.get(name)
            if cached is not None:
                return cached
        val = getattr(self._t_obj, name)
        path = self._t_path
        t = type(val)
        if t in _SCALAR_TYPES:
            child = (*path, name)
            sig = ("a", child)
            seen = self._t_seen
            if sig not in seen:
                seen.add(sig)
                n = len(child)
                if n == 1:
                    self._t_rec(("a1", name, val))
                elif n == 2:
                    self._t_rec(("a2", child[0], name, val))
                else:
                    self._t_rec(("attr", child, val))
            return val
        kind = _KIND_CACHE.get(t)
        if kind is None:
            kind = _type_kind(t)
        child = (*path, name)
        if kind == 1:
            wrapped = _TrackedView(val, child, self._t_rec, self._t_seen)
            if children is None:
                children = {}
                object.__setattr__(self, "_t_children", children)
            children[name] = wrapped
            return wrapped
        if kind == 2:
            wrapped = _TrackedMapping(val, child, self._t_rec, self._t_seen)
            if children is None:
                children = {}
                object.__setattr__(self, "_t_children", children)
            children[name] = wrapped
            return wrapped
        sig = ("a", child)
        seen = self._t_seen
        if sig not in seen:
            seen.add(sig)
            n = len(child)
            if n == 1:
                self._t_rec(("a1", name, val))
            elif n == 2:
                self._t_rec(("a2", child[0], name, val))
            else:
                self._t_rec(("attr", child, val))
        return val


@dataclass(frozen=True)
class _StepTrace:
    fn: Callable[..., Any]
    result: Any
    reads: tuple[tuple, ...]


class StepContext:
    """Typed context passed to each step. Tracks record, metadata, and step reads."""

    __slots__ = ("record", "_meta", "_step")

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
        previous = self._cache.get(proposal.case.key)
        current: dict[str, _StepTrace] = {}
        active: set[str] = set()
        ran: list[str] = []
        reused: list[str] = []

        def valid(entry: tuple) -> bool:
            kind = entry[0]
            if kind == "a1":
                cur = getattr(record, entry[1], _MISSING)
                old = entry[2]
                return cur is old or (cur is not _MISSING and type(cur) is type(old) and cur == old)
            if kind == "a2":
                c1 = getattr(record, entry[1], _MISSING)
                if c1 is _MISSING or c1 is None:
                    cur = _MISSING
                elif type(c1) is dict:
                    cur = c1.get(entry[2], _MISSING)
                else:
                    cur = getattr(c1, entry[2], _MISSING)
                old = entry[3]
                return cur is old or (cur is not _MISSING and type(cur) is type(old) and cur == old)
            if kind == "meta":
                cur = meta[entry[1]]
                old = entry[2]
                return cur is old or (type(cur) is type(old) and cur == old)
            if kind == "step":
                cur = visit(entry[1])
                old = entry[2]
                return cur is old or (type(cur) is type(old) and cur == old)
            if kind == "attr":
                return _strict_eq(_resolve_path(record, entry[1]), entry[2])
            if kind == "key":
                path = entry[1]
                m = getattr(record, path[0], _MISSING) if len(path) == 1 else _resolve_path(record, path)
                if type(m) is dict:
                    cur = m.get(entry[2], _MISSING)
                elif m is _MISSING or m is None:
                    cur = _MISSING
                else:
                    k = _KIND_CACHE.get(type(m))
                    if k is None:
                        k = _type_kind(type(m))
                    cur = m.get(entry[2], _MISSING) if k == 2 else _MISSING
                return _strict_eq(cur, entry[3])
            if kind == "has":
                path = entry[1]
                m = getattr(record, path[0], _MISSING) if len(path) == 1 else _resolve_path(record, path)
                if type(m) is dict:
                    return (entry[2] in m) is entry[3]
                if m is _MISSING or m is None:
                    return False is entry[3]
                k = _KIND_CACHE.get(type(m))
                if k is None:
                    k = _type_kind(type(m))
                return ((entry[2] in m) if k == 2 else False) is entry[3]
            raise ValueError(f"unknown read kind {kind!r}")

        def visit(name: str) -> Any:
            hit = current.get(name)
            if hit is not None:
                return hit.result
            if name in active:
                raise ValueError(f"cyclic pipeline at {name}")
            fn = self._steps.get(name)
            if fn is None:
                raise ValueError(f"unknown step {name}")
            active.add(name)
            try:
                trace = previous.get(name) if previous is not None else None
                reusable = trace is not None and trace.fn is fn
                if reusable:
                    for entry in trace.reads:
                        kind = entry[0]
                        if kind == "a1":
                            cur = getattr(record, entry[1], _MISSING)
                            old = entry[2]
                            if not (cur is old or (cur is not _MISSING and type(cur) is type(old) and cur == old)):
                                reusable = False
                                break
                        elif kind == "a2":
                            c1 = getattr(record, entry[1], _MISSING)
                            if c1 is _MISSING or c1 is None:
                                cur = _MISSING
                            elif type(c1) is dict:
                                cur = c1.get(entry[2], _MISSING)
                            else:
                                cur = getattr(c1, entry[2], _MISSING)
                            old = entry[3]
                            if not (cur is old or (cur is not _MISSING and type(cur) is type(old) and cur == old)):
                                reusable = False
                                break
                        elif kind == "meta":
                            cur = meta[entry[1]]
                            old = entry[2]
                            if not (cur is old or (type(cur) is type(old) and cur == old)):
                                reusable = False
                                break
                        elif kind == "step":
                            cur = visit(entry[1])
                            old = entry[2]
                            if not (cur is old or (type(cur) is type(old) and cur == old)):
                                reusable = False
                                break
                        elif not valid(entry):
                            reusable = False
                            break
                if reusable:
                    reused.append(name)
                else:
                    reads: list[tuple] = []
                    seen: set[tuple] = set()
                    append = reads.append

                    def read_meta(field_name: str) -> Any:
                        val = meta[field_name]
                        sig = ("meta", field_name)
                        if sig not in seen:
                            seen.add(sig)
                            append(("meta", field_name, val))
                        return val

                    def read_step(dep_name: str) -> Any:
                        val = visit(dep_name)
                        sig = ("step", dep_name)
                        if sig not in seen:
                            seen.add(sig)
                            append(("step", dep_name, val))
                        return val

                    ctx = StepContext(_TrackedView(record, (), append, seen), read_meta, read_step)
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

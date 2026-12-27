"""Minimal reusable adapter connecting preexisting typed Python records to a Ledger."""

from __future__ import annotations

from collections.abc import Mapping, MappingView
from dataclasses import dataclass, fields, is_dataclass, replace
import math
from typing import Any, Callable, Iterable

from .ledger import Ledger, Preview, Proposal, Stale, _json
from .model import INT64_MAX, INT64_MIN, Case, Rule, Verdict, _raw_str

_MISSING = object()
_PRIMITIVE_EQ_TYPES = frozenset({str, int, bool, float, type(None)})
_IMMUTABLE_SCALARS = frozenset({str, int, bool, float, bytes, type(None)})
_UNWRAPPED_TYPES = frozenset({str, int, bool, tuple, float, type(None)})

# Type-dispatch caches avoid repeated dataclasses.fields() / ABC Mapping checks.
# 0 = plain/unwrapped, 1 = dataclass, 2 = Mapping, 3 = str subclass (e.g. StrEnum).
_KIND_CACHE: dict[type, int] = {t: 0 for t in _UNWRAPPED_TYPES}
_KIND_CACHE[dict] = 2
_DC_FIELDS: dict[type, tuple[str, ...]] = {}
_FROZEN_CACHE: dict[type, bool] = {}


def _type_kind(cls: type) -> int:
    kind = _KIND_CACHE.get(cls)
    if kind is not None:
        return kind
    if is_dataclass(cls):
        kind = 1
        _DC_FIELDS[cls] = tuple(f.name for f in fields(cls))
        params = getattr(cls, "__dataclass_params__", None)
        _FROZEN_CACHE[cls] = bool(params is not None and params.frozen)
    elif issubclass(cls, Mapping):
        kind = 2
        _FROZEN_CACHE[cls] = False
    elif issubclass(cls, str):
        kind = 3
        _FROZEN_CACHE[cls] = True
    else:
        kind = 0
        _FROZEN_CACHE[cls] = cls in _IMMUTABLE_SCALARS
    _KIND_CACHE[cls] = kind
    return kind


def _is_frozen_dc(cls: type) -> bool:
    frozen = _FROZEN_CACHE.get(cls)
    if frozen is not None:
        return frozen and _KIND_CACHE.get(cls) == 1
    return _type_kind(cls) == 1 and _FROZEN_CACHE[cls]


def _is_deeply_immutable(val: Any) -> bool:
    if val is _MISSING:
        return True
    t = type(val)
    if t in _IMMUTABLE_SCALARS:
        return True
    if t is tuple or t is frozenset:
        return all(_is_deeply_immutable(x) for x in val)
    kind = _KIND_CACHE.get(t)
    if kind is None:
        kind = _type_kind(t)
    if kind == 3:
        return True
    if kind == 1 and _FROZEN_CACHE.get(t):
        return all(_is_deeply_immutable(getattr(val, f)) for f in _DC_FIELDS[t])
    return False


def _valid_text(value: str) -> bool:
    raw = _raw_str(value)
    stripped = raw.strip()
    return bool(stripped) and stripped == raw and "\0" not in raw


def _contains_tracked_proxy(val: Any, _seen: set[int] | None = None) -> bool:
    t = type(val)
    if t in _IMMUTABLE_SCALARS:
        return False
    if t is _TrackedView or t is _TrackedMapping:
        return True
    oid = id(val)
    if _seen is None:
        _seen = {oid}
    elif oid in _seen:
        return False
    else:
        _seen.add(oid)
    if isinstance(val, (tuple, list, set, frozenset)):
        return any(_contains_tracked_proxy(x, _seen) for x in val)
    if isinstance(val, MappingView):
        return any(_contains_tracked_proxy(x, _seen) for x in val)
    kind = _KIND_CACHE.get(t)
    if kind is None:
        kind = _type_kind(t)
    if kind == 1:
        return any(_contains_tracked_proxy(getattr(val, f), _seen) for f in _DC_FIELDS[t])
    if kind == 2:
        return any(_contains_tracked_proxy(k, _seen) or _contains_tracked_proxy(v, _seen) for k, v in val.items())
    d = getattr(val, "__dict__", None)
    if d:
        if any(_contains_tracked_proxy(v, _seen) for v in d.values()):
            return True
    slots = getattr(t, "__slots__", ())
    if isinstance(slots, str):
        slots = (slots,)
    for slot in slots:
        v = getattr(val, slot, _MISSING)
        if v is not _MISSING and _contains_tracked_proxy(v, _seen):
            return True
    return False


def _strict_eq(a: Any, b: Any) -> bool:
    """Strict structural & representation equality; fails closed on opaque types when `a is not b`."""
    if a is b:
        return True
    if a is _MISSING or b is _MISSING:
        return False
    ta = type(a)
    if ta is not type(b):
        return False
    if ta is float:
        return a == b and math.copysign(1.0, a) == math.copysign(1.0, b)
    if ta in _IMMUTABLE_SCALARS:
        return a == b
    if isinstance(a, (tuple, list)):
        return len(a) == len(b) and all(_strict_eq(x, y) for x, y in zip(a, b))
    if ta is set or ta is frozenset:
        if len(a) != len(b):
            return False
        b_rem = list(b)
        for x in a:
            for idx, y in enumerate(b_rem):
                if _strict_eq(x, y):
                    b_rem.pop(idx)
                    break
            else:
                return False
        return True
    kind = _KIND_CACHE.get(ta)
    if kind is None:
        kind = _type_kind(ta)
    if kind == 3:
        return _raw_str(a) == _raw_str(b)
    if kind == 1:
        return all(_strict_eq(getattr(a, f), getattr(b, f)) for f in _DC_FIELDS[ta])
    if kind == 2:
        if len(a) != len(b):
            return False
        # Preserve insertion order as well as key/value types (Python 3.7+ dicts are ordered).
        return all(
            _strict_eq(ka, kb) and _strict_eq(va, vb)
            for (ka, va), (kb, vb) in zip(a.items(), b.items())
        )
    # Fail closed for distinct objects whose custom __eq__ or attributes can hide observable state
    # (e.g. Decimal scale, timezone-aware datetime, MappingView.mapping).
    return False


def facts_from(
    obj: Any,
    *,
    derived: dict[str, str | int] | None = None,
    exclude: frozenset[str] = frozenset(),
) -> dict[str, str | int]:
    """Project nested dataclass/dict scalars into Case facts (str or signed 64-bit int).

    - Preserves signed 64-bit int natively for Range predicates (raises on int overflow).
    - Converts bool to 'true'/'false'; keeps nonempty trimmed str and str subclasses
      (including StrEnum) without NUL for both values and mapping keys.
    - Omits None, collections (tuples/lists/sets), invalid text controls, and unsupported
      types (e.g. float) so any rule referencing them routes to review rather than auto-approving.
    """
    facts: dict[str, str | int] = {}

    def _put(path: str, val: str | int) -> None:
        if path in facts:
            raise ValueError(f"conflicting fact path {path!r}")
        facts[path] = val

    def walk(value: Any, prefix: str) -> None:
        if value is None or prefix in exclude:
            return
        t = type(value)
        if t is str:
            if prefix:
                stripped = value.strip()
                if stripped and stripped == value and "\0" not in value:
                    _put(prefix, value)
            return
        if t is int:
            if not INT64_MIN <= value <= INT64_MAX:
                raise ValueError(f"{prefix}: integer {value} outside signed 64-bit range")
            if prefix:
                _put(prefix, value)
            return
        if t is bool:
            if prefix:
                _put(prefix, "true" if value else "false")
            return
        if t in _UNWRAPPED_TYPES:
            return
        kind = _KIND_CACHE.get(t)
        if kind is None:
            kind = _type_kind(t)
        if kind == 3:
            if prefix and _valid_text(value):
                _put(prefix, value)
        elif kind == 1:
            if prefix:
                for name in _DC_FIELDS[t]:
                    walk(getattr(value, name), f"{prefix}.{name}")
            else:
                for name in _DC_FIELDS[t]:
                    if name not in exclude:
                        walk(getattr(value, name), name)
        elif kind == 2:
            for k, v in value.items():
                tk = type(k)
                if tk is str:
                    stripped = k.strip()
                    if stripped and stripped == k and "\0" not in k:
                        walk(v, f"{prefix}.{k}" if prefix else k)
                elif isinstance(k, str) and _valid_text(k):
                    rk = _raw_str(k)
                    walk(v, f"{prefix}.{rk}" if prefix else rk)

    walk(obj, "")
    if derived:
        for k, v in derived.items():
            if v is not None:
                _put(_raw_str(k), v)
    return facts


# Typed hops: (0, attr_name) = attribute access, (1, map_key) = mapping item lookup.
def _resolve_hops(root: Any, hops: tuple[tuple[int, Any], ...]) -> Any:
    cur = root
    for hop_kind, key in hops:
        if cur is None or cur is _MISSING:
            return _MISSING
        if hop_kind == 0:
            cur = getattr(cur, key, _MISSING)
            if cur is _MISSING:
                return _MISSING
        else:
            t = type(cur)
            if t is dict:
                cur = cur.get(key, _MISSING)
            else:
                k = _KIND_CACHE.get(t)
                if k is None:
                    k = _type_kind(t)
                if k != 2:
                    return _MISSING
                cur = cur.get(key, _MISSING)
            if cur is _MISSING:
                return _MISSING
    return cur


class _TrackedMapping:
    __slots__ = ("_data", "_hops", "_mrec", "_seen")

    def __init__(
        self,
        data: Mapping[str, Any],
        hops: tuple[tuple[int, Any], ...],
        mrec: Callable[[tuple], None],
        seen: set[Any],
    ):
        self._data = data
        self._hops = hops
        self._mrec = mrec
        self._seen = seen

    def _record_key(self, key: Any, raw: Any) -> None:
        sig = ("key", self._hops, type(key), key)
        if sig not in self._seen:
            self._seen.add(sig)
            self._mrec(("key", self._hops, key, raw))

    def _record_key_type(self, key: Any, value_type: type) -> None:
        sig = ("key_type", self._hops, type(key), key)
        if sig not in self._seen:
            self._seen.add(sig)
            self._mrec(("key_type", self._hops, key, value_type))

    def _record_all(self) -> None:
        sig = ("map_items", self._hops)
        if sig not in self._seen:
            self._seen.add(sig)
            self._mrec(("map_items", self._hops, tuple(self._data.items())))

    def _wrap_value(self, key: Any, raw: Any) -> Any:
        t = type(raw)
        if t in _UNWRAPPED_TYPES:
            self._record_key(key, raw)
            return raw
        kind = _KIND_CACHE.get(t)
        if kind is None:
            kind = _type_kind(t)
        if kind == 1:
            self._record_key_type(key, t)
            return _TrackedView(raw, (*self._hops, (1, key)), self._mrec, self._mrec, self._seen, None, 2)
        if kind == 2:
            self._record_key_type(key, t)
            return _TrackedMapping(raw, (*self._hops, (1, key)), self._mrec, self._seen)
        self._record_key(key, raw)
        return raw

    def get(self, key: Any, default: Any = None) -> Any:
        raw = self._data.get(key, _MISSING)
        if raw is _MISSING:
            self._record_key(key, _MISSING)
            return default
        return self._wrap_value(key, raw)

    def __getitem__(self, key: Any) -> Any:
        raw = self._data.get(key, _MISSING)
        if raw is _MISSING:
            self._record_key(key, _MISSING)
            raise KeyError(key)
        return self._wrap_value(key, raw)

    def __contains__(self, key: object) -> bool:
        present = key in self._data
        sig = ("has", self._hops, type(key), key)
        if sig not in self._seen:
            self._seen.add(sig)
            self._mrec(("has", self._hops, key, present))
        return present

    def __bool__(self) -> bool:
        nonempty = bool(self._data)
        sig = ("map_bool", self._hops)
        if sig not in self._seen:
            self._seen.add(sig)
            self._mrec(("map_bool", self._hops, nonempty))
        return nonempty

    def __len__(self) -> int:
        n = len(self._data)
        sig = ("map_len", self._hops)
        if sig not in self._seen:
            self._seen.add(sig)
            self._mrec(("map_len", self._hops, n))
        return n

    def __eq__(self, other: object) -> bool:
        self._record_all()
        if isinstance(other, _TrackedMapping):
            other._record_all()
            return self._data == other._data
        return self._data == other

    def __iter__(self):
        self._record_all()
        return iter(self._data)

    def keys(self):
        self._record_all()
        return self._data.keys()

    def values(self):
        self._record_all()
        return tuple(self._wrap_value(k, v) for k, v in self._data.items())

    def items(self):
        self._record_all()
        return tuple((k, self._wrap_value(k, v)) for k, v in self._data.items())


class _TrackedView:
    __slots__ = ("_t_obj", "_t_hops", "_t_rec", "_t_mrec", "_t_seen", "_t_parent", "_t_depth", "_t_children")

    def __init__(
        self,
        obj: Any,
        hops: tuple[tuple[int, Any], ...],
        rec: Callable[[tuple], None],
        mrec: Callable[[tuple], None],
        seen: set[Any],
        parent: str | None = None,
        depth: int = 0,
    ):
        object.__setattr__(self, "_t_obj", obj)
        object.__setattr__(self, "_t_hops", hops)
        object.__setattr__(self, "_t_rec", rec)
        object.__setattr__(self, "_t_mrec", mrec)
        object.__setattr__(self, "_t_seen", seen)
        object.__setattr__(self, "_t_parent", parent)
        object.__setattr__(self, "_t_depth", depth)
        object.__setattr__(self, "_t_children", None)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("tracked record view is read-only")

    def __bool__(self) -> bool:
        truth = bool(self._t_obj)
        hops = self._t_hops
        sig = ("obj_bool", hops)
        seen = self._t_seen
        if sig not in seen:
            seen.add(sig)
            self._t_mrec(("obj_bool", hops, truth))
        return truth

    def __eq__(self, other: object) -> bool:
        hops = self._t_hops
        sig = ("eq", hops)
        seen = self._t_seen
        if sig not in seen:
            seen.add(sig)
            self._t_mrec(("attr", hops, self._t_obj))
        if isinstance(other, _TrackedView):
            osig = ("eq", other._t_hops)
            if osig not in other._t_seen:
                other._t_seen.add(osig)
                other._t_mrec(("attr", other._t_hops, other._t_obj))
            return self._t_obj == other._t_obj
        return self._t_obj == other

    def __getattr__(self, name: str) -> Any:
        children = self._t_children
        if children is not None:
            cached = children.get(name)
            if cached is not None:
                return cached
        val = getattr(self._t_obj, name, _MISSING)
        depth = self._t_depth
        seen = self._t_seen
        if val is _MISSING:
            if not (name.startswith("__") and name.endswith("__")):
                if depth == 0:
                    sig = ("a1", name)
                    if sig not in seen:
                        seen.add(sig)
                        self._t_rec(("a1", name, _MISSING))
                elif depth == 1:
                    parent = self._t_parent
                    sig = ("a2", parent, name)
                    if sig not in seen:
                        seen.add(sig)
                        self._t_rec(("a2", parent, name, _MISSING))
                else:
                    hops = (*self._t_hops, (0, name))
                    sig = ("attr", hops)
                    if sig not in seen:
                        seen.add(sig)
                        self._t_rec(("attr", hops, _MISSING))
            raise AttributeError(name)
        t = type(val)
        if t in _UNWRAPPED_TYPES:
            if depth == 0:
                sig = ("a1", name)
                if sig not in seen:
                    seen.add(sig)
                    self._t_rec(("a1", name, val))
            elif depth == 1:
                parent = self._t_parent
                sig = ("a2", parent, name)
                if sig not in seen:
                    seen.add(sig)
                    self._t_rec(("a2", parent, name, val))
            else:
                hops = (*self._t_hops, (0, name))
                sig = ("attr", hops)
                if sig not in seen:
                    seen.add(sig)
                    self._t_rec(("attr", hops, val))
            return val
        kind = _KIND_CACHE.get(t)
        if kind is None:
            kind = _type_kind(t)
        if kind == 1:
            if depth == 0:
                hops = ((0, name),)
                tsig = ("t1", name)
                if tsig not in seen:
                    seen.add(tsig)
                    self._t_rec(("t1", name, t))
                wrapped = _TrackedView(val, hops, self._t_rec, self._t_mrec, seen, name, 1)
            else:
                hops = (*self._t_hops, (0, name))
                tsig = ("t", hops)
                if tsig not in seen:
                    seen.add(tsig)
                    self._t_rec(("type", hops, t))
                wrapped = _TrackedView(val, hops, self._t_rec, self._t_mrec, seen, None, 2)
            if children is None:
                children = {}
                object.__setattr__(self, "_t_children", children)
            children[name] = wrapped
            return wrapped
        if kind == 2:
            if depth == 0:
                hops = ((0, name),)
                tsig = ("t1", name)
                if tsig not in seen:
                    seen.add(tsig)
                    self._t_rec(("t1", name, t))
            else:
                hops = (*self._t_hops, (0, name))
                tsig = ("t", hops)
                if tsig not in seen:
                    seen.add(tsig)
                    self._t_rec(("type", hops, t))
            wrapped = _TrackedMapping(val, hops, self._t_mrec, seen)
            if children is None:
                children = {}
                object.__setattr__(self, "_t_children", children)
            children[name] = wrapped
            return wrapped
        # Other leaf object (e.g. StrEnum, custom str subclass, list, frozenset, custom object)
        if depth == 0:
            sig = ("a1", name)
            if sig not in seen:
                seen.add(sig)
                self._t_rec(("a1", name, val))
        elif depth == 1:
            parent = self._t_parent
            sig = ("a2", parent, name)
            if sig not in seen:
                seen.add(sig)
                self._t_rec(("a2", parent, name, val))
        else:
            hops = (*self._t_hops, (0, name))
            sig = ("attr", hops)
            if sig not in seen:
                seen.add(sig)
                self._t_rec(("attr", hops, val))
        return val


@dataclass(frozen=True)
class _StepTrace:
    fn: Callable[..., Any]
    result: Any
    record: Any
    all_frozen: bool
    record_reads: tuple[tuple, ...]
    always_reads: tuple[tuple, ...]
    meta_reads: tuple[tuple[str, Any], ...]
    step_reads: tuple[tuple[str, Any], ...]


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


def _resolve_mapping(record: Any, hops: tuple[tuple[int, Any], ...]) -> Any:
    if len(hops) == 1 and hops[0][0] == 0:
        m = getattr(record, hops[0][1], _MISSING)
    else:
        m = _resolve_hops(record, hops)
    if m is _MISSING or m is None:
        return _MISSING
    t = type(m)
    if t is dict:
        return m
    k = _KIND_CACHE.get(t)
    if k is None:
        k = _type_kind(t)
    return m if k == 2 else _MISSING


def _valid_entry(record: Any, entry: tuple) -> bool:
    kind = entry[0]
    if kind == "a1":
        cur = getattr(record, entry[1], _MISSING)
        old = entry[2]
        if cur is old:
            return True
        return _strict_eq(cur, old)
    if kind == "a2":
        c1 = getattr(record, entry[1], _MISSING)
        if c1 is _MISSING or c1 is None:
            return False
        cur = getattr(c1, entry[2], _MISSING)
        old = entry[3]
        if cur is old:
            return True
        return _strict_eq(cur, old)
    if kind == "t1":
        cur = getattr(record, entry[1], _MISSING)
        return cur is not _MISSING and type(cur) is entry[2]
    if kind == "type":
        cur = _resolve_hops(record, entry[1])
        return cur is not _MISSING and type(cur) is entry[2]
    if kind == "attr":
        hops, old = entry[1], entry[2]
        if not hops:
            return _strict_eq(record, old)
        parent = _resolve_hops(record, hops[:-1])
        if parent is _MISSING or parent is None:
            return False
        hop_kind, key = hops[-1]
        if hop_kind == 0:
            cur = getattr(parent, key, _MISSING)
        else:
            t = type(parent)
            if t is dict:
                cur = parent.get(key, _MISSING)
            else:
                k = _KIND_CACHE.get(t)
                if k is None:
                    k = _type_kind(t)
                if k != 2:
                    return False
                cur = parent.get(key, _MISSING)
        return _strict_eq(cur, old)
    if kind == "obj_bool":
        cur = _resolve_hops(record, entry[1])
        return cur is not _MISSING and bool(cur) is entry[2]
    if kind == "key":
        m = _resolve_mapping(record, entry[1])
        return m is not _MISSING and _strict_eq(m.get(entry[2], _MISSING), entry[3])
    if kind == "key_type":
        m = _resolve_mapping(record, entry[1])
        if m is _MISSING:
            return False
        cur = m.get(entry[2], _MISSING)
        return cur is not _MISSING and type(cur) is entry[3]
    if kind == "has":
        m = _resolve_mapping(record, entry[1])
        return m is not _MISSING and ((entry[2] in m) is entry[3])
    if kind == "map_bool":
        m = _resolve_mapping(record, entry[1])
        return m is not _MISSING and (bool(m) is entry[2])
    if kind == "map_len":
        m = _resolve_mapping(record, entry[1])
        return m is not _MISSING and len(m) == entry[2]
    if kind == "map_items":
        m = _resolve_mapping(record, entry[1])
        return m is not _MISSING and _strict_eq(tuple(m.items()), entry[2])
    raise ValueError(f"unknown read kind {kind!r}")


def _trace_all_frozen(record: Any, record_reads: list[tuple]) -> bool:
    rt = type(record)
    if not _is_frozen_dc(rt):
        return False
    root_fields = _DC_FIELDS[rt]
    for entry in record_reads:
        kind = entry[0]
        if kind == "a1":
            if entry[1] not in root_fields or not _is_deeply_immutable(entry[2]):
                return False
        elif kind == "a2":
            if entry[1] not in root_fields or not _is_deeply_immutable(entry[3]):
                return False
            parent_obj = getattr(record, entry[1], _MISSING)
            pt = type(parent_obj)
            if not _is_frozen_dc(pt) or entry[2] not in _DC_FIELDS[pt]:
                return False
        elif kind == "t1":
            t = entry[2]
            if entry[1] not in root_fields or not (_is_frozen_dc(t) or _type_kind(t) == 2):
                return False
        elif kind == "type":
            t = entry[2]
            if not (_is_frozen_dc(t) or _type_kind(t) == 2):
                return False
        elif kind == "attr":
            return False
        else:
            return False
    return True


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

    def render_meta(
        self,
        record: Any,
        *,
        key: str,
        on: str,
        owner: str,
        closed: bool,
        verdict: Verdict,
        remember: bool,
    ) -> TypedRender:
        if closed:
            raise Stale("cannot draft a completed action")
        if verdict.outcome == "review":
            if remember:
                self.forget(key)
            return TypedRender(None, (), (), {})

        meta = {
            "key": key,
            "on": on,
            "owner": owner,
            "outcome": verdict.outcome,
            "rules": verdict.rules,
            "reason": verdict.reason,
        }
        previous = self._cache.get(key)
        current: dict[str, _StepTrace] = {}
        active: set[str] = set()
        ran: list[str] = []
        reused: list[str] = []
        steps = self._steps

        def visit(name: str) -> Any:
            hit = current.get(name)
            if hit is not None:
                return hit.result
            if name in active:
                raise ValueError(f"cyclic pipeline at {name}")
            fn = steps.get(name)
            if fn is None:
                raise ValueError(f"unknown step {name}")
            active.add(name)
            try:
                trace = previous.get(name) if previous is not None else None
                reusable = trace is not None and trace.fn is fn
                if reusable:
                    # 1. Fast check meta reads first (cheapest fail on policy cutover).
                    for mfield, old in trace.meta_reads:
                        cur = meta[mfield]
                        if cur is not old and not _strict_eq(cur, old):
                            reusable = False
                            break
                if reusable and not (trace.record is record and trace.all_frozen):
                    # 2. Record changed (or non-frozen): verify all attribute/type reads.
                    for entry in trace.record_reads:
                        if not _valid_entry(record, entry):
                            reusable = False
                            break
                if reusable and trace.always_reads:
                    # 3. Always verify mapping/equality/bool reads (even if record ref matches).
                    for entry in trace.always_reads:
                        if not _valid_entry(record, entry):
                            reusable = False
                            break
                if reusable and trace.step_reads:
                    # 4. Verify upstream step dependencies.
                    for dep_name, old in trace.step_reads:
                        cur = visit(dep_name)
                        if cur is not old and not _strict_eq(cur, old):
                            reusable = False
                            break
                if reusable:
                    reused.append(name)
                else:
                    rec_reads: list[tuple] = []
                    always_reads: list[tuple] = []
                    meta_reads: list[tuple[str, Any]] = []
                    step_reads: list[tuple[str, Any]] = []
                    seen: set[Any] = set()

                    def read_meta(field_name: str) -> Any:
                        val = meta[field_name]
                        sig = ("meta", field_name)
                        if sig not in seen:
                            seen.add(sig)
                            meta_reads.append((field_name, val))
                        return val

                    def read_step(dep_name: str) -> Any:
                        val = visit(dep_name)
                        sig = ("step", dep_name)
                        if sig not in seen:
                            seen.add(sig)
                            step_reads.append((dep_name, val))
                        return val

                    ctx = StepContext(
                        _TrackedView(record, (), rec_reads.append, always_reads.append, seen, None, 0),
                        read_meta,
                        read_step,
                    )
                    res = fn(ctx)
                    if _contains_tracked_proxy(res):
                        raise TypeError(
                            f"step {name!r} returned a tracked record view; extract concrete values instead"
                        )
                    trace = _StepTrace(
                        fn=fn,
                        result=res,
                        record=record,
                        all_frozen=_trace_all_frozen(record, rec_reads),
                        record_reads=tuple(rec_reads),
                        always_reads=tuple(always_reads),
                        meta_reads=tuple(meta_reads),
                        step_reads=tuple(step_reads),
                    )
                    ran.append(name)
                current[name] = trace
                return trace.result
            finally:
                active.remove(name)

        output_val = visit(self._output)
        if remember:
            self._cache[key] = current
        return TypedRender(output_val, tuple(ran), tuple(reused), {k: t.result for k, t in current.items()})

    def render(self, record: Any, proposal: Proposal, verdict: Verdict, *, remember: bool) -> TypedRender:
        return self.render_meta(
            record,
            key=proposal.case.key,
            on=proposal.case.on,
            owner=proposal.case.owner,
            closed=proposal.closed,
            verdict=verdict,
            remember=remember,
        )


@dataclass(frozen=True)
class TeamSpec:
    """Declarative binding connecting one domain record type and step pipeline to a Ledger."""

    kind: str
    record_type: type
    key_of: Callable[[Any], str]
    date_of: Callable[[Any], str]
    owner_of: Callable[[Any], str]
    set_owner: Callable[[Any, str], Any] | None
    output: str
    steps: dict[str, Callable[[StepContext], Any]]
    derived_facts: Callable[[Any], dict[str, str | int]] | None = None
    exclude_fields: frozenset[str] = frozenset()

    @classmethod
    def for_dataclass(
        cls,
        kind: str,
        record_type: type,
        *,
        key: str | Callable[[Any], str],
        on: str | Callable[[Any], str],
        owner: str | Callable[[Any], str],
        steps: dict[str, Callable[[StepContext], Any]],
        output: str | None = None,
        set_owner: Callable[[Any, str], Any] | None = None,
        derived: Callable[[Any], dict[str, str | int]] | None = None,
        exclude: Iterable[str] = (),
    ) -> "TeamSpec":
        """Build a TeamSpec from dataclass field names without writing lambda boilerplate.

        Any field name passed for ``key``, ``on``, or ``owner`` must exist on ``record_type``
        and is automatically excluded from ``facts_from()`` so identifiers and assignees never
        leak into rule postings. ``output`` defaults to the final step in ``steps``.
        """
        if not is_dataclass(record_type):
            raise TypeError(f"{record_type!r} must be a dataclass")
        if not steps:
            raise ValueError("steps must not be empty")
        dc_field_names = {f.name for f in fields(record_type)}
        auto_exclude: set[str] = set(exclude)

        if isinstance(key, str):
            if key not in dc_field_names:
                raise ValueError(f"{record_type.__name__} has no field {key!r}")
            key_field = key
            key_of: Callable[[Any], str] = lambda r, _f=key_field: getattr(r, _f)
            auto_exclude.add(key_field)
        else:
            key_of = key

        if isinstance(on, str):
            if on not in dc_field_names:
                raise ValueError(f"{record_type.__name__} has no field {on!r}")
            on_field = on
            date_of: Callable[[Any], str] = lambda r, _f=on_field: getattr(r, _f)
            auto_exclude.add(on_field)
        else:
            date_of = on

        if isinstance(owner, str):
            if owner not in dc_field_names:
                raise ValueError(f"{record_type.__name__} has no field {owner!r}")
            owner_field = owner
            owner_of: Callable[[Any], str] = lambda r, _f=owner_field: getattr(r, _f)
            auto_exclude.add(owner_field)
            if set_owner is None:
                set_owner = lambda r, new_owner, _f=owner_field: replace(r, **{_f: new_owner})
        else:
            owner_of = owner

        out_name = output if output is not None else next(reversed(steps))
        return cls(
            kind=kind,
            record_type=record_type,
            key_of=key_of,
            date_of=date_of,
            owner_of=owner_of,
            set_owner=set_owner,
            output=out_name,
            steps=steps,
            derived_facts=derived,
            exclude_fields=frozenset(auto_exclude),
        )


def _canonical_facts_json(case: Case) -> str:
    raw = {_raw_str(k): v if type(v) is int else _raw_str(v) for k, v in case.facts.items()}
    return _json(raw)


class Adapter:
    """Reusable multi-team runner over one SQLite Ledger with typed read-traced reuse."""

    def __init__(self, db_path: str = ":memory:"):
        self.db = Ledger(db_path)
        self._by_kind: dict[str, TeamSpec] = {}
        self._by_type: dict[type, TeamSpec] = {}
        self._pipelines: dict[str, _Pipeline] = {}
        self._records: dict[str, Any] = {}
        # Cache (rec_obj, kind, event_day, owner, facts_json, input_ver) to detect stale attachments.
        self._record_sig: dict[str, tuple[Any, str, str, str, str, int | None]] = {}

    def __enter__(self) -> "Adapter":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        self.db.close()

    def register(self, spec: TeamSpec, *, replace_existing: bool = False) -> None:
        # Validate pipeline BEFORE mutating any registry map so failed registration is atomic.
        pipeline = _Pipeline(spec.output, spec.steps)
        old_kind_spec = self._by_kind.get(spec.kind)
        old_type_spec = self._by_type.get(spec.record_type)
        if not replace_existing:
            if old_kind_spec is not None:
                raise ValueError(f"kind {spec.kind!r} is already registered")
            if old_type_spec is not None:
                raise ValueError(f"record type {spec.record_type.__name__!r} is already registered")
        else:
            if old_type_spec is not None and old_type_spec.kind != spec.kind:
                raise ValueError(
                    f"record type {spec.record_type.__name__!r} is already registered under kind {old_type_spec.kind!r}"
                )
            if old_kind_spec is not None:
                if old_kind_spec.record_type is not spec.record_type:
                    self._by_type.pop(old_kind_spec.record_type, None)
                # Drop all attachments and pinned signatures for the replaced kind so
                # callers must explicitly re-attach verified records after replacing a binding.
                for k, rec in list(self._records.items()):
                    if type(rec) is old_kind_spec.record_type or type(rec) is spec.record_type:
                        self._records.pop(k, None)
                        self._record_sig.pop(k, None)
        self._by_kind[spec.kind] = spec
        self._by_type[spec.record_type] = spec
        self._pipelines[spec.kind] = pipeline

    def bind(
        self,
        kind: str,
        record_type: type,
        *,
        key: str | Callable[[Any], str],
        on: str | Callable[[Any], str],
        owner: str | Callable[[Any], str],
        steps: dict[str, Callable[[StepContext], Any]],
        output: str | None = None,
        set_owner: Callable[[Any, str], Any] | None = None,
        derived: Callable[[Any], dict[str, str | int]] | None = None,
        exclude: Iterable[str] = (),
        replace_existing: bool = False,
    ) -> "Adapter":
        """Register a dataclass workflow in one declarative call and return self."""
        self.register(
            TeamSpec.for_dataclass(
                kind,
                record_type,
                key=key,
                on=on,
                owner=owner,
                steps=steps,
                output=output,
                set_owner=set_owner,
                derived=derived,
                exclude=exclude,
            ),
            replace_existing=replace_existing,
        )
        return self

    def replace_steps(self, kind: str, updates: dict[str, Callable[[StepContext], Any]]) -> None:
        self._pipelines[kind].replace_steps(updates)

    def attach(self, records) -> None:
        """Re-attach domain records from application storage and pin them to current ledger input revisions.

        Trust boundary: the caller asserts the supplied records match the latest persisted inputs
        for any fields omitted from policy facts (such as tuples or lists).
        """
        rec_list = list(records)
        if not rec_list:
            return
        by_key: dict[str, Any] = {}
        for rec in rec_list:
            spec = self._by_type[type(rec)]
            by_key[_raw_str(spec.key_of(rec))] = rec
        # Pin each attached record to SQLite's current input_ver so later cross-worker edits
        # (even to unprojected tuples/lists) are detected as Stale.
        meta_by_key = self.db._proposal_meta_many(by_key.keys())
        missing = [k for k in by_key if k not in meta_by_key]
        if missing:
            raise KeyError(f"{missing[0]}: case does not exist in ledger")
        for key, rec in by_key.items():
            row = meta_by_key[key]
            self._records[key] = rec
            # Defer facts_json projection until first draft/preview, but pin input_ver now!
            self._record_sig[key] = (rec, "", "", "", "", row[8])

    def _to_case(self, rec: Any) -> Case:
        spec = self._by_type[type(rec)]
        derived = spec.derived_facts(rec) if spec.derived_facts else None
        facts = facts_from(rec, derived=derived, exclude=spec.exclude_fields)
        return Case(spec.key_of(rec), spec.kind, spec.date_of(rec), facts, spec.owner_of(rec))

    def _verified_record(
        self, key: str, kind: str, event_day: str, owner: str, row_facts: str, row_input_ver: int
    ) -> Any:
        rec = self._records.get(key)
        if rec is None:
            raise KeyError(f"{key}: domain record not attached; call attach() after restart")
        spec = self._by_type.get(type(rec))
        if spec is None or _raw_str(spec.kind) != kind:
            raise Stale(f"{key}: attached record type does not match registered kind {kind!r}")
        sig = self._record_sig.get(key)
        if sig is None or sig[0] is not rec or sig[5] is None:
            raise Stale(f"{key}: attached record has no verified input revision; call attach() with the latest record")
        if sig[1]:
            _r, r_kind, r_day, r_owner, r_facts, r_input_ver = sig
        else:
            pinned_ver = sig[5]
            case = self._to_case(rec)
            if _raw_str(case.key) != key:
                raise Stale(f"{key}: attached record key does not match ledger key")
            r_kind = _raw_str(case.kind)
            r_day = _raw_str(case.on)
            r_owner = _raw_str(case.owner)
            r_facts = _canonical_facts_json(case)
            r_input_ver = pinned_ver
            self._record_sig[key] = (rec, r_kind, r_day, r_owner, r_facts, r_input_ver)
        if (
            r_input_ver != row_input_ver
            or r_kind != kind
            or r_day != event_day
            or r_owner != owner
            or r_facts != row_facts
        ):
            raise Stale(f"{key}: attached record is out of sync with ledger; call attach() with the latest record")
        return rec

    def load(self, records, rules: tuple[Rule, ...] | list[Rule], today: str) -> None:
        cases = []
        staged_recs: dict[str, Any] = {}
        staged_sigs: dict[str, tuple[Any, str, str, str, str, int | None]] = {}
        for rec in records:
            case = self._to_case(rec)
            key = _raw_str(case.key)
            staged_recs[key] = rec
            staged_sigs[key] = (
                rec,
                _raw_str(case.kind),
                _raw_str(case.on),
                _raw_str(case.owner),
                _canonical_facts_json(case),
                1,  # initial load always writes history version 1
            )
            cases.append(case)
        self.db.load(cases, rules, today)
        self._records.update(staged_recs)
        self._record_sig.update(staged_sigs)

    def add(self, rec: Any) -> Proposal:
        case = self._to_case(rec)
        p = self.db.add(case)
        key = _raw_str(case.key)
        self._records[key] = rec
        self._record_sig[key] = (
            rec,
            _raw_str(case.kind),
            _raw_str(case.on),
            _raw_str(case.owner),
            _canonical_facts_json(case),
            p.version,
        )
        return p

    def revise(self, rec: Any, version: int) -> Proposal:
        case = self._to_case(rec)
        p = self.db.revise(case, version)
        key = _raw_str(case.key)
        self._records[key] = rec
        self._record_sig[key] = (
            rec,
            _raw_str(case.kind),
            _raw_str(case.on),
            _raw_str(case.owner),
            _canonical_facts_json(case),
            p.version,
        )
        return p

    def transfer(self, key: str, version: int, owner: str) -> Proposal:
        rkey = _raw_str(key)
        rowner = _raw_str(owner)
        p_key, kind, event_day, cur_owner, cur_ver, _verdict, closed, row_facts, row_input_ver = self.db._proposal_meta(rkey)
        if closed or type(version) is not int or cur_ver != version:
            raise Stale(f"{rkey}: closed or superseded proposal")
        rec = self._verified_record(p_key, kind, event_day, cur_owner, row_facts, row_input_ver)
        spec = self._by_type[type(rec)]
        if spec.set_owner is None:
            raise ValueError(f"{spec.kind!r}: transfer requires a set_owner handler on TeamSpec")
        # Validate and project updated record BEFORE committing to SQLite.
        updated_rec = spec.set_owner(rec, rowner)
        if type(updated_rec) is not spec.record_type:
            raise ValueError(f"{spec.kind!r}: set_owner must return {spec.record_type.__name__}")
        if _raw_str(spec.key_of(updated_rec)) != rkey:
            raise ValueError(f"{spec.kind!r}: set_owner cannot change record key {rkey!r}")
        if _raw_str(spec.owner_of(updated_rec)) != rowner:
            raise ValueError(f"{spec.kind!r}: set_owner did not update record owner to {owner!r}")
        updated_case = self._to_case(updated_rec)
        new_facts = _canonical_facts_json(updated_case)
        if new_facts != row_facts or _raw_str(updated_case.on) != event_day:
            p = self.db.revise(updated_case, version)
        else:
            p = self.db.transfer(rkey, version, rowner)
        self._records[rkey] = updated_rec
        self._record_sig[rkey] = (
            updated_rec,
            _raw_str(updated_case.kind),
            _raw_str(updated_case.on),
            rowner,
            new_facts,
            p.version,
        )
        return p

    def finish(self, key: str, version: int) -> Proposal:
        p = self.db.finish(key, version)
        self._pipelines[p.case.kind].forget(_raw_str(key))
        return p

    def draft(self, key: str) -> TypedRender:
        p_key, kind, event_day, owner, _version, verdict, closed, row_facts, row_input_ver = self.db._proposal_meta(key)
        rec = self._verified_record(p_key, kind, event_day, owner, row_facts, row_input_ver)
        return self._pipelines[kind].render_meta(
            rec,
            key=p_key,
            on=event_day,
            owner=owner,
            closed=closed,
            verdict=verdict,
            remember=True,
        )

    def preview(self, rules, today: str | None = None) -> tuple[Preview, dict[str, TypedRender]]:
        plan = self.db.preview(rules, today)
        if not plan.changes:
            return plan, {}
        meta_by_key = self.db._proposal_meta_many(c.key for c in plan.changes)
        rehearsed: dict[str, TypedRender] = {}
        for change in plan.changes:
            row = meta_by_key.get(change.key)
            if row is None:
                raise Stale("change and draft refer to different proposals")
            p_key, kind, event_day, owner, version, verdict, closed, row_facts, row_input_ver = row
            if (
                p_key != change.key
                or owner != change.owner
                or version != change.version
                or verdict != change.before
            ):
                raise Stale("change and draft refer to different proposals")
            rec = self._verified_record(p_key, kind, event_day, owner, row_facts, row_input_ver)
            rehearsed[change.key] = self._pipelines[kind].render_meta(
                rec,
                key=p_key,
                on=event_day,
                owner=owner,
                closed=closed,
                verdict=change.after,
                remember=False,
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

"""Competent SQLite indexed rules workflow with EQUIVALENT changed-range selection.

Matches frozen Reissue 54edbc1 on every algorithmic and durability guarantee:
- Identical inclusive signed-64-bit Range semantics and interval symmetric-diff
  selection on overlapping threshold shifts (including INT64_MIN/INT64_MAX).
- Identical missing-fact AND wrong-type ambiguity handling (NUL-tagged numeric
  shape keys -> fail-safe review, never silent auto-approval).
- Identical cost-based probe selection across string postings, num_postings,
  and missing shapes.
- Identical SQLite transaction boundaries (works on :memory: and on-disk files),
  content-addressed preview tokens, stale approval/finish guards, audit history,
  and restart attach().
- Zero band mappers (native int indexing on amount_cents / spend_cents).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from itertools import groupby
from operator import attrgetter
from typing import Any, Callable

from reissue import Range
from reissue.model import INT64_MAX, INT64_MIN

from experiments.portability.preexisting_app import (
    ApprovalPacket,
    HardwarePO,
    MarketingPO,
    StepMeter,
    assess_vendor_compliance,
    assess_vendor_compliance_v2,
    build_hardware_packet,
    build_hardware_packet_v2,
    build_marketing_brief,
    build_marketing_brief_v2,
    check_legal_readiness,
    compute_campaign_budget,
    compute_quote,
)


def deterministic_step_work(tag: str, work_rounds: int) -> None:
    """Optional pure-Python deterministic CPU work to probe tracing break-even cost."""
    if work_rounds <= 0:
        return
    buf = tag.encode("utf-8")
    for _ in range(work_rounds):
        buf = hashlib.sha256(buf).digest()


# --- RIVAL ENGINE CORE ---


class MatchedRivalStale(RuntimeError):
    """Preview token, version, or pending work is stale."""


class MatchedRivalNeedsReview(RuntimeError):
    """Cannot complete an item held for manual review."""


@dataclass(frozen=True)
class RivalVerdict:
    outcome: str
    reason: str
    rules: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()


@dataclass(frozen=True)
class RivalRule:
    key: str
    kind: str
    outcome: str
    when: dict[str, str | Range]
    start: str = "0001-01-01"
    end: str = "9999-12-31"
    priority: int = 0
    since: str = "0001-01-01"
    until: str = "9999-12-31"

    def active(self, today: str) -> bool:
        return self.since <= today <= self.until


@dataclass(frozen=True)
class RivalProposal:
    key: str
    kind: str
    on: str
    owner: str
    facts: dict[str, str | int]
    verdict: RivalVerdict
    version: int
    closed: bool


@dataclass(frozen=True)
class RivalChange:
    key: str
    owner: str
    before: RivalVerdict
    after: RivalVerdict
    effect: str
    version: int


@dataclass(frozen=True)
class RivalPreview:
    token: str
    candidates: int
    changes: tuple[RivalChange, ...]


_SCHEMA = """
CREATE TABLE IF NOT EXISTS state (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    identity TEXT, epoch INTEGER, revision INTEGER
);
CREATE TABLE IF NOT EXISTS policies (
    revision INTEGER PRIMARY KEY, today TEXT, rules TEXT, reviewer TEXT
);
CREATE TABLE IF NOT EXISTS work (
    key TEXT PRIMARY KEY, kind TEXT, event_day TEXT, shape TEXT,
    facts TEXT, owner TEXT, version INTEGER, verdict TEXT, closed INTEGER
);
CREATE INDEX IF NOT EXISTS mr_dates ON work(kind, event_day) WHERE closed=0;
CREATE INDEX IF NOT EXISTS mr_shapes ON work(kind, shape, event_day) WHERE closed=0;
CREATE TABLE IF NOT EXISTS fields (
    kind TEXT, shape TEXT, PRIMARY KEY(kind, shape)
);
CREATE TABLE IF NOT EXISTS postings (
    kind TEXT, field TEXT, value TEXT, event_day TEXT, item TEXT,
    PRIMARY KEY(kind, field, value, event_day, item)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS mr_postings_item ON postings(item);
CREATE TABLE IF NOT EXISTS num_postings (
    kind TEXT, field TEXT, value INTEGER, event_day TEXT, item TEXT,
    PRIMARY KEY(kind, field, value, event_day, item)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS mr_num_item ON num_postings(item);
CREATE TABLE IF NOT EXISTS history (
    item TEXT, version INTEGER, revision INTEGER, event TEXT, owner TEXT, verdict TEXT,
    PRIMARY KEY(item, version)
);
"""


def _jdump(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def _encode_rule(r: RivalRule) -> dict[str, Any]:
    d = asdict(r)
    d["when"] = {
        k: {"low": v.low, "high": v.high} if isinstance(v, Range) else v
        for k, v in r.when.items()
    }
    return d


def _decode_rule(d: dict[str, Any]) -> RivalRule:
    when = {
        k: Range(v["low"], v["high"]) if isinstance(v, dict) else v
        for k, v in d["when"].items()
    }
    return RivalRule(**{**d, "when": when})


def _eval_row(
    kind: str,
    on: str,
    facts: dict[str, str | int],
    rules: tuple[RivalRule, ...],
    today: str,
) -> RivalVerdict:
    active = [r for r in rules if r.kind == kind and r.active(today) and r.start <= on <= r.end]
    active.sort(key=attrgetter("priority"), reverse=True)
    evidence: list[str] = []
    unknown: set[str] = set()
    outcomes: set[str] = set()
    for _, tier in groupby(active, key=attrgetter("priority")):
        for rule in tier:
            falsified = False
            missing: list[str] = []
            for k, cond in rule.when.items():
                if k not in facts:
                    missing.append(k)
                    continue
                val = facts[k]
                if isinstance(cond, Range):
                    if type(val) is int:
                        if not cond.contains(val):
                            falsified = True
                            break
                    else:
                        missing.append(k)
                else:
                    if type(val) is str:
                        if val != cond:
                            falsified = True
                            break
                    else:
                        missing.append(k)
            if falsified:
                continue
            evidence.append(rule.key)
            if missing:
                unknown.update(missing)
            else:
                outcomes.add(rule.outcome)
        if outcomes:
            break
    keys = tuple(sorted(evidence))
    if unknown:
        return RivalVerdict("review", "missing facts", keys, tuple(sorted(unknown)))
    if not outcomes:
        return RivalVerdict("review", "no applicable rule")
    if len(outcomes) > 1:
        return RivalVerdict("review", "conflicting rules", keys)
    (outcome,) = outcomes
    return RivalVerdict(outcome, "manual rule" if outcome == "review" else "matched", keys)


def _row_to_proposal(row: sqlite3.Row, facts: dict[str, str | int] | None = None) -> RivalProposal:
    if facts is None:
        facts = json.loads(row["facts"])
    v = json.loads(row["verdict"])
    verdict = RivalVerdict(v["outcome"], v["reason"], tuple(v["rules"]), tuple(v["missing"]))
    return RivalProposal(
        key=row["key"],
        kind=row["kind"],
        on=row["event_day"],
        owner=row["owner"],
        facts=facts,
        verdict=verdict,
        version=row["version"],
        closed=bool(row["closed"]),
    )


# --- RIVAL RANGE-DIFF EXTENSION ---


def _range_symmetric_diff(a: Range, b: Range) -> tuple[Range, ...] | None:
    """Equivalent symmetric-difference interval selection on signed 64-bit bounds."""
    a_lo = INT64_MIN if a.low is None else a.low
    b_lo = INT64_MIN if b.low is None else b.low
    a_hi = INT64_MAX if a.high is None else a.high
    b_hi = INT64_MAX if b.high is None else b.high
    if a_lo == b_lo and a_hi == b_hi:
        return ()
    if a_lo > b_hi or b_lo > a_hi:
        return None
    parts = []
    if a_lo != b_lo:
        parts.append(Range(min(a_lo, b_lo), max(a_lo, b_lo) - 1))
    if a_hi != b_hi:
        parts.append(Range(min(a_hi, b_hi) + 1, max(a_hi, b_hi)))
    return tuple(parts)


def _rule_delta_matched(old: tuple[RivalRule, ...], new: tuple[RivalRule, ...], before: str, after: str):
    past = {r.key: r for r in old if r.active(before)}
    future = {r.key: r for r in new if r.active(after)}
    for key in sorted(past.keys() | future.keys()):
        r_old, r_new = past.get(key), future.get(key)
        if r_old == r_new:
            continue
        if (
            r_old is not None
            and r_new is not None
            and (r_old.kind, r_old.outcome, r_old.priority, r_old.start, r_old.end)
            == (r_new.kind, r_new.outcome, r_new.priority, r_new.start, r_new.end)
            and r_old.when.keys() == r_new.when.keys()
        ):
            changed = [k for k in r_old.when if r_old.when[k] != r_new.when[k]]
            if len(changed) == 1:
                f = changed[0]
                a, b = r_old.when[f], r_new.when[f]
                if isinstance(a, Range) and isinstance(b, Range):
                    diff = _range_symmetric_diff(a, b)
                    if diff is not None:
                        for sub in diff:
                            yield replace(r_new, when={**r_new.when, f: sub})
                        continue
        if r_old is not None:
            yield r_old
        if r_new is not None:
            yield r_new


def _possible(facts: dict[str, str | int], when: dict[str, str | Range]) -> bool:
    for k, cond in when.items():
        if k not in facts:
            continue
        val = facts[k]
        if isinstance(cond, Range):
            if type(val) is int and not cond.contains(val):
                return False
        else:
            if type(val) is str and val != cond:
                return False
    return True


def _range_clause(cond: Range, prefix: str = "") -> tuple[str, tuple[int, ...]]:
    col = f"{prefix}value"
    if cond.low is not None and cond.high is not None:
        return f"{col} BETWEEN ? AND ?", (cond.low, cond.high)
    if cond.low is not None:
        return f"{col} >= ?", (cond.low,)
    return f"{col} <= ?", (cond.high,)


# --- RIVAL ENGINE CORE ---


class MatchedIndexedEngine:
    """Competent SQLite indexed engine matching Reissue 54edbc1 on indexing & durability."""

    def __init__(self, db_path: str = ":memory:"):
        self._db = sqlite3.connect(db_path, isolation_level=None, timeout=10)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(_SCHEMA)

    def close(self) -> None:
        self._db.close()

    @contextmanager
    def _tx(self, *, write: bool):
        self._db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        try:
            yield
            self._db.commit()
        except BaseException:
            self._db.rollback()
            raise

    def _state(self) -> sqlite3.Row:
        row = self._db.execute("SELECT * FROM state JOIN policies USING(revision)").fetchone()
        if row is None:
            raise ValueError("empty engine")
        return row

    @property
    def today(self) -> str:
        return self._state()["today"]

    @property
    def revision(self) -> int:
        return self._state()["revision"]

    def rules(self, revision: int | None = None) -> tuple[RivalRule, ...]:
        row = self._state() if revision is None else self._db.execute(
            "SELECT rules FROM policies WHERE revision=?", (revision,)
        ).fetchone()
        return tuple(_decode_rule(r) for r in json.loads(row["rules"]))

    def history(self, key: str) -> list[dict[str, Any]]:
        return [
            dict(row) | {"verdict": json.loads(row["verdict"])}
            for row in self._db.execute(
                """SELECT version, revision, event, owner, verdict, reviewer, today
                   FROM history JOIN policies USING(revision) WHERE item=? ORDER BY version""",
                (key,),
            )
        ]

    def _index_item(self, key: str, kind: str, on: str, facts: dict[str, str | int], shape: str) -> None:
        self._db.execute("INSERT OR IGNORE INTO fields VALUES (?,?)", (kind, shape))
        str_rows, num_rows = [], []
        for k, v in facts.items():
            if type(v) is int:
                num_rows.append((kind, k, v, on, key))
            else:
                str_rows.append((kind, k, v, on, key))
        if str_rows:
            self._db.executemany("INSERT INTO postings VALUES (?,?,?,?,?)", str_rows)
        if num_rows:
            self._db.executemany("INSERT INTO num_postings VALUES (?,?,?,?,?)", num_rows)

    def _save_item(
        self,
        key: str,
        kind: str,
        on: str,
        facts: dict[str, str | int],
        owner: str,
        verdict: RivalVerdict,
        epoch: int,
        revision: int,
        event: str,
    ) -> None:
        v_json = _jdump(asdict(verdict))
        if event in ("initial", "added", "facts"):
            shape = _jdump(sorted(f"\0{k}" if type(v) is int else k for k, v in facts.items()))
            if event == "facts":
                self._db.execute("DELETE FROM postings WHERE item=?", (key,))
                self._db.execute("DELETE FROM num_postings WHERE item=?", (key,))
                self._db.execute(
                    """UPDATE work SET kind=?,event_day=?,shape=?,facts=?,
                       owner=?,version=?,verdict=? WHERE key=?""",
                    (kind, on, shape, _jdump(facts), owner, epoch, v_json, key),
                )
            else:
                self._db.execute(
                    """INSERT INTO work
                       (key,kind,event_day,shape,facts,owner,version,verdict,closed)
                       VALUES (?,?,?,?,?,?,?,?,0)""",
                    (key, kind, on, shape, _jdump(facts), owner, epoch, v_json),
                )
            self._index_item(key, kind, on, facts, shape)
        else:
            self._db.execute(
                "UPDATE work SET owner=?,version=?,verdict=?,closed=? WHERE key=?",
                (owner, epoch, v_json, int(event == "finished"), key),
            )
            if event == "finished":
                self._db.execute("DELETE FROM postings WHERE item=?", (key,))
                self._db.execute("DELETE FROM num_postings WHERE item=?", (key,))
        self._db.execute(
            "INSERT INTO history VALUES (?,?,?,?,?,?)",
            (key, epoch, revision, event, owner, v_json),
        )

    def load(
        self,
        items: list[tuple[str, str, str, dict[str, str | int], str]],
        rules: tuple[RivalRule, ...],
        today: str,
    ) -> None:
        ordered = tuple(sorted(rules, key=attrgetter("key")))
        blob = _jdump([_encode_rule(r) for r in ordered])
        with self._tx(write=True):
            self._db.execute("INSERT INTO state VALUES (1,?,1,1)", (uuid.uuid4().hex,))
            self._db.execute("INSERT INTO policies VALUES (1,?,?,?)", (today, blob, "initial"))
            for key, kind, on, facts, owner in items:
                verdict = _eval_row(kind, on, facts, ordered, today)
                self._save_item(key, kind, on, facts, owner, verdict, 1, 1, "initial")

    def add(self, key: str, kind: str, on: str, facts: dict[str, str | int], owner: str) -> RivalProposal:
        with self._tx(write=True):
            state = self._state()
            verdict = _eval_row(kind, on, facts, self.rules(), state["today"])
            self._save_item(key, kind, on, facts, owner, verdict, state["epoch"] + 1, state["revision"], "added")
            self._db.execute("UPDATE state SET epoch=epoch+1")
            return self.get(key)

    def get(self, key: str) -> RivalProposal:
        row = self._db.execute("SELECT * FROM work WHERE key=?", (key,)).fetchone()
        if row is None:
            raise KeyError(key)
        return _row_to_proposal(row)

    def pending(self) -> tuple[RivalProposal, ...]:
        return tuple(
            _row_to_proposal(r)
            for r in self._db.execute("SELECT * FROM work WHERE closed=0 ORDER BY key")
        )

    def _matches(self, rule: RivalRule):
        if not rule.when:
            yield from self._db.execute(
                "SELECT * FROM work WHERE closed=0 AND kind=? AND event_day BETWEEN ? AND ?",
                (rule.kind, rule.start, rule.end),
            )
            return
        shapes = [
            (shape, set(json.loads(shape)))
            for (shape,) in self._db.execute("SELECT shape FROM fields WHERE kind=?", (rule.kind,))
        ]

        def cost(field: str) -> int:
            cond = rule.when[field]
            if isinstance(cond, Range):
                clause, vals = _range_clause(cond)
                known = self._db.execute(
                    f"""SELECT count(*) FROM num_postings
                        WHERE kind=? AND field=? AND {clause} AND event_day BETWEEN ? AND ?""",
                    (rule.kind, field, *vals, rule.start, rule.end),
                ).fetchone()[0]
                shape_key = f"\0{field}"
            else:
                known = self._db.execute(
                    """SELECT count(*) FROM postings
                       WHERE kind=? AND field=? AND value=? AND event_day BETWEEN ? AND ?""",
                    (rule.kind, field, cond, rule.start, rule.end),
                ).fetchone()[0]
                shape_key = field
            return known + sum(
                self._db.execute(
                    """SELECT count(*) FROM work WHERE closed=0
                       AND kind=? AND shape=? AND event_day BETWEEN ? AND ?""",
                    (rule.kind, shape, rule.start, rule.end),
                ).fetchone()[0]
                for shape, keys in shapes
                if shape_key not in keys
            )

        field = min(rule.when, key=cost) if len(rule.when) > 1 else next(iter(rule.when))
        cond = rule.when[field]
        if isinstance(cond, Range):
            clause, vals = _range_clause(cond, "p.")
            yield from self._db.execute(
                f"""SELECT w.* FROM num_postings p JOIN work w ON w.key=p.item
                    WHERE p.kind=? AND p.field=? AND {clause} AND p.event_day BETWEEN ? AND ?""",
                (rule.kind, field, *vals, rule.start, rule.end),
            )
            shape_key = f"\0{field}"
        else:
            yield from self._db.execute(
                """SELECT w.* FROM postings p JOIN work w ON w.key=p.item
                   WHERE p.kind=? AND p.field=? AND p.value=? AND p.event_day BETWEEN ? AND ?""",
                (rule.kind, field, cond, rule.start, rule.end),
            )
            shape_key = field
        for shape, keys in shapes:
            if shape_key not in keys:
                yield from self._db.execute(
                    """SELECT * FROM work WHERE closed=0 AND kind=?
                       AND shape=? AND event_day BETWEEN ? AND ?""",
                    (rule.kind, shape, rule.start, rule.end),
                )

    def _candidates(self, scopes):
        seen: set[str] = set()
        for rule in scopes:
            for row in self._matches(rule):
                if row["key"] in seen:
                    continue
                facts = json.loads(row["facts"])
                if _possible(facts, rule.when):
                    seen.add(row["key"])
                    yield _row_to_proposal(row, facts)

    def _plan(self, policy: tuple[RivalRule, ...], today: str, state: sqlite3.Row, blob: str) -> RivalPreview:
        old = self.rules(state["revision"])
        scopes = _rule_delta_matched(old, policy, state["today"], today)
        changes: list[RivalChange] = []
        count = 0
        for prop in self._candidates(scopes):
            count += 1
            new_v = _eval_row(prop.kind, prop.on, prop.facts, policy, today)
            if prop.verdict == new_v:
                continue
            if new_v.outcome == prop.verdict.outcome:
                effect = "evidence"
            else:
                effect = "review" if new_v.outcome == "review" else "repair"
            changes.append(RivalChange(prop.key, prop.owner, prop.verdict, new_v, effect, prop.version))
        changes.sort(key=lambda c: c.key)
        snap = [
            state["identity"],
            state["revision"],
            today,
            blob,
            [
                (
                    c.key, c.version, c.owner, c.before.outcome, c.after.outcome,
                    c.after.reason, c.after.rules, c.after.missing, c.effect,
                )
                for c in changes
            ],
        ]
        return RivalPreview(hashlib.sha256(_jdump(snap).encode()).hexdigest(), count, tuple(changes))

    def _compile(self, rules: tuple[RivalRule, ...], today: str | None, *, approval=None) -> RivalPreview:
        ordered = tuple(sorted(rules, key=attrgetter("key")))
        blob = _jdump([_encode_rule(r) for r in ordered])
        with self._tx(write=approval is not None):
            state = self._state()
            target = state["today"] if today is None else today
            if target < state["today"]:
                raise ValueError("day cannot move backwards")
            plan = self._plan(ordered, target, state, blob)
            if approval is None:
                return plan
            token, reviewer = approval
            if token != plan.token:
                raise MatchedRivalStale("policy or work changed, preview again")
            if target == state["today"] and blob == state["rules"]:
                return plan
            rev = state["revision"] + 1
            epoch = state["epoch"] + 1
            self._db.execute("INSERT INTO policies VALUES (?,?,?,?)", (rev, target, blob, reviewer))
            encoded = {v: _jdump(asdict(v)) for v in {c.after for c in plan.changes}}
            self._db.executemany(
                "UPDATE work SET verdict=?, version=? WHERE key=?",
                ((encoded[c.after], epoch, c.key) for c in plan.changes),
            )
            self._db.executemany(
                """INSERT INTO history
                   SELECT key, version, ?, ?, owner, verdict FROM work WHERE key=?""",
                ((rev, c.effect, c.key) for c in plan.changes),
            )
            self._db.execute("UPDATE state SET revision=?, epoch=?", (rev, epoch))
            return plan

    def preview(self, rules: tuple[RivalRule, ...], today: str | None = None) -> RivalPreview:
        return self._compile(rules, today)

    def approve(self, rules: tuple[RivalRule, ...], token: str, today: str | None = None, *, by: str) -> RivalPreview:
        return self._compile(rules, today, approval=(token, by))

    def revise(
        self, key: str, kind: str, on: str, facts: dict[str, str | int], owner: str, version: int
    ) -> RivalProposal:
        with self._tx(write=True):
            state = self._state()
            old = self.get(key)
            if old.closed or old.version != version:
                raise MatchedRivalStale(f"{key}: stale revision")
            verdict = _eval_row(kind, on, facts, self.rules(), state["today"])
            self._save_item(key, kind, on, facts, owner, verdict, state["epoch"] + 1, state["revision"], "facts")
            self._db.execute("UPDATE state SET epoch=epoch+1")
            return self.get(key)

    def transfer(self, key: str, version: int, owner: str) -> RivalProposal:
        with self._tx(write=True):
            state = self._state()
            old = self.get(key)
            if old.closed or old.version != version:
                raise MatchedRivalStale(f"{key}: stale transfer")
            verdict = _eval_row(old.kind, old.on, old.facts, self.rules(), state["today"])
            self._save_item(key, old.kind, old.on, old.facts, owner, verdict, state["epoch"] + 1, state["revision"], "transfer")
            self._db.execute("UPDATE state SET epoch=epoch+1")
            return self.get(key)

    def finish(self, key: str, version: int) -> RivalProposal:
        with self._tx(write=True):
            state = self._state()
            old = self.get(key)
            if old.closed or old.version != version:
                raise MatchedRivalStale(f"{key}: closed or superseded")
            if old.verdict.outcome == "review":
                raise MatchedRivalNeedsReview(f"{key}: {old.verdict.reason}")
            fresh = _eval_row(old.kind, old.on, old.facts, self.rules(), state["today"])
            if fresh != old.verdict:
                raise MatchedRivalStale(f"{key}: decision changed")
            self._save_item(key, old.kind, old.on, old.facts, old.owner, fresh, state["epoch"] + 1, state["revision"], "finished")
            self._db.execute("UPDATE state SET epoch=epoch+1")
            return self.get(key)


# --- TEAM 1: HARDWARE EXTRACT ---


def _bool_str(v: bool) -> str:
    return "true" if v else "false"


def hw_extract_facts(po: HardwarePO) -> dict[str, str | int]:
    facts: dict[str, str | int] = {
        "cost_center": po.cost_center,
        "amount_cents": po.amount_cents,
        "tax_rate_bps": po.tax_rate_bps,
        "urgent": _bool_str(po.urgent),
        "vendor.vendor_id": po.vendor.vendor_id,
    }
    if po.category is not None:
        facts["category"] = po.category
    if po.security_review is not None:
        facts["security_review"] = po.security_review
    if po.vendor.country is not None:
        facts["vendor.country"] = po.vendor.country
    if po.vendor.tier is not None:
        facts["vendor.tier"] = po.vendor.tier
    if po.vendor.sanctions_checked is not None:
        facts["vendor.sanctions_checked"] = _bool_str(po.vendor.sanctions_checked)
    for k, v in po.extra_attrs.items():
        if v is None:
            continue
        if isinstance(v, bool):
            facts[f"extra_attrs.{k}"] = _bool_str(v)
        elif type(v) is int:
            facts[f"extra_attrs.{k}"] = v
        elif isinstance(v, str) and v.strip():
            facts[f"extra_attrs.{k}"] = v
    return facts


# --- TEAM 1: HARDWARE WHOLE DRAFT ---


def _render_hw_whole(
    po: HardwarePO,
    verdict: RivalVerdict,
    cache: dict[str, tuple[Any, Any]],
    meter: StepMeter,
    *,
    code_version: int,
    work_rounds: int,
    remember: bool,
) -> ApprovalPacket | None:
    if verdict.outcome == "review":
        if remember:
            cache.clear()
        return None
    sig = (po, verdict)
    if "packet" in cache and cache["packet"][0] == sig:
        return cache["packet"][1]
    deterministic_step_work(f"q:{po.po_id}", work_rounds)
    q = compute_quote(po.line_items, po.tax_rate_bps, meter=meter)
    deterministic_step_work(f"c:{po.po_id}", work_rounds)
    comp_fn = assess_vendor_compliance if code_version == 1 else assess_vendor_compliance_v2
    comp = comp_fn(po.vendor, po.category, po.security_review, meter=meter)
    if code_version == 1:
        pkt = build_hardware_packet(
            po.po_id, po.requested_on, po.buyer, po.cost_center,
            q, comp, verdict.outcome, verdict.rules, meter=meter,
        )
    else:
        pkt = build_hardware_packet_v2(
            po.po_id, po.requested_on, po.buyer, po.cost_center, po.urgent,
            q, comp, verdict.outcome, verdict.rules, meter=meter,
        )
    if remember:
        cache["packet"] = (sig, pkt)
    return pkt


# --- TEAM 1: HARDWARE MANUAL DEPS ---


def _hw_dep_keys(po: HardwarePO, verdict: RivalVerdict, *, synced_v2: bool) -> dict[str, Any]:
    comp_key = (po.vendor.vendor_id, po.vendor.country, po.vendor.tier, po.category, po.security_review)
    pkt_key = (po.po_id, po.requested_on, po.buyer, po.cost_center, verdict.outcome, verdict.rules)
    if synced_v2:
        comp_key = (*comp_key, po.vendor.sanctions_checked)
        pkt_key = (*pkt_key, po.urgent)
    return {"quote": (po.line_items, po.tax_rate_bps), "compliance": comp_key, "packet": pkt_key}


def _render_hw_manual(
    po: HardwarePO,
    verdict: RivalVerdict,
    cache: dict[str, tuple[Any, Any]],
    meter: StepMeter,
    *,
    code_version: int,
    sync_deps_on_m3: bool,
    work_rounds: int,
    remember: bool,
) -> ApprovalPacket | None:
    if verdict.outcome == "review":
        if remember:
            cache.clear()
        return None
    keys = _hw_dep_keys(po, verdict, synced_v2=(code_version >= 2 and sync_deps_on_m3))
    if "quote" in cache and cache["quote"][0] == keys["quote"]:
        q = cache["quote"][1]
    else:
        deterministic_step_work(f"q:{po.po_id}", work_rounds)
        q = compute_quote(po.line_items, po.tax_rate_bps, meter=meter)
        if remember:
            cache["quote"] = (keys["quote"], q)
    if "compliance" in cache and cache["compliance"][0] == keys["compliance"]:
        comp = cache["compliance"][1]
    else:
        deterministic_step_work(f"c:{po.po_id}", work_rounds)
        comp_fn = assess_vendor_compliance if code_version == 1 else assess_vendor_compliance_v2
        comp = comp_fn(po.vendor, po.category, po.security_review, meter=meter)
        if remember:
            cache["compliance"] = (keys["compliance"], comp)
    pkt_sig = (keys["packet"], q, comp)
    if "packet" in cache and cache["packet"][0] == pkt_sig:
        return cache["packet"][1]
    if code_version == 1:
        pkt = build_hardware_packet(
            po.po_id, po.requested_on, po.buyer, po.cost_center,
            q, comp, verdict.outcome, verdict.rules, meter=meter,
        )
    else:
        pkt = build_hardware_packet_v2(
            po.po_id, po.requested_on, po.buyer, po.cost_center, po.urgent,
            q, comp, verdict.outcome, verdict.rules, meter=meter,
        )
    if remember:
        cache["packet"] = (pkt_sig, pkt)
    return pkt


# --- TEAM 2: MARKETING EXTRACT ---


def mkt_extract_facts(po: MarketingPO) -> dict[str, str | int]:
    facts: dict[str, str | int] = {
        "campaign_code": po.campaign_code,
        "spend_cents": po.spend_cents,
        "quarter": po.quarter,
        "agency.agency_id": po.agency.agency_id,
    }
    if po.channel is not None:
        facts["channel"] = po.channel
    if po.agency.region is not None:
        facts["agency.region"] = po.agency.region
    if po.agency.msa_on_file is not None:
        facts["agency.msa_on_file"] = _bool_str(po.agency.msa_on_file)
    if po.agency.uses_customer_data is not None:
        facts["agency.uses_customer_data"] = _bool_str(po.agency.uses_customer_data)
    for k, v in po.extra_attrs.items():
        if v is None:
            continue
        if isinstance(v, bool):
            facts[f"extra_attrs.{k}"] = _bool_str(v)
        elif type(v) is int:
            facts[f"extra_attrs.{k}"] = v
        elif isinstance(v, str) and v.strip():
            facts[f"extra_attrs.{k}"] = v
    return facts


# --- TEAM 2: MARKETING WHOLE DRAFT ---


def _render_mkt_whole(
    po: MarketingPO,
    verdict: RivalVerdict,
    cache: dict[str, tuple[Any, Any]],
    meter: StepMeter,
    *,
    code_version: int,
    work_rounds: int,
    remember: bool,
) -> ApprovalPacket | None:
    if verdict.outcome == "review":
        if remember:
            cache.clear()
        return None
    sig = (po, verdict)
    if "brief" in cache and cache["brief"][0] == sig:
        return cache["brief"][1]
    deterministic_step_work(f"b:{po.request_id}", work_rounds)
    b = compute_campaign_budget(po.deliverables, po.quarter, meter=meter)
    deterministic_step_work(f"l:{po.request_id}", work_rounds)
    leg = check_legal_readiness(po.agency, po.channel, meter=meter)
    if code_version == 1:
        pkt = build_marketing_brief(
            po.request_id, po.submitted_on, po.coordinator, po.campaign_code,
            b, leg, verdict.outcome, verdict.rules, meter=meter,
        )
    else:
        pkt = build_marketing_brief_v2(
            po.request_id, po.submitted_on, po.coordinator, po.campaign_code, po.agency.region,
            b, leg, verdict.outcome, verdict.rules, meter=meter,
        )
    if remember:
        cache["brief"] = (sig, pkt)
    return pkt


# --- TEAM 2: MARKETING MANUAL DEPS ---


def _mkt_dep_keys(po: MarketingPO, verdict: RivalVerdict, *, synced_v2: bool) -> dict[str, Any]:
    brief_key = (po.request_id, po.submitted_on, po.coordinator, po.campaign_code, verdict.outcome, verdict.rules)
    if synced_v2:
        brief_key = (*brief_key, po.agency.region)
    return {
        "budget": (po.deliverables, po.quarter),
        "legal": (po.agency.agency_id, po.agency.msa_on_file, po.agency.uses_customer_data, po.channel),
        "brief": brief_key,
    }


def _render_mkt_manual(
    po: MarketingPO,
    verdict: RivalVerdict,
    cache: dict[str, tuple[Any, Any]],
    meter: StepMeter,
    *,
    code_version: int,
    sync_deps_on_m3: bool,
    work_rounds: int,
    remember: bool,
) -> ApprovalPacket | None:
    if verdict.outcome == "review":
        if remember:
            cache.clear()
        return None
    keys = _mkt_dep_keys(po, verdict, synced_v2=(code_version >= 2 and sync_deps_on_m3))
    if "budget" in cache and cache["budget"][0] == keys["budget"]:
        b = cache["budget"][1]
    else:
        deterministic_step_work(f"b:{po.request_id}", work_rounds)
        b = compute_campaign_budget(po.deliverables, po.quarter, meter=meter)
        if remember:
            cache["budget"] = (keys["budget"], b)
    if "legal" in cache and cache["legal"][0] == keys["legal"]:
        leg = cache["legal"][1]
    else:
        deterministic_step_work(f"l:{po.request_id}", work_rounds)
        leg = check_legal_readiness(po.agency, po.channel, meter=meter)
        if remember:
            cache["legal"] = (keys["legal"], leg)
    brief_sig = (keys["brief"], b, leg)
    if "brief" in cache and cache["brief"][0] == brief_sig:
        return cache["brief"][1]
    if code_version == 1:
        pkt = build_marketing_brief(
            po.request_id, po.submitted_on, po.coordinator, po.campaign_code,
            b, leg, verdict.outcome, verdict.rules, meter=meter,
        )
    else:
        pkt = build_marketing_brief_v2(
            po.request_id, po.submitted_on, po.coordinator, po.campaign_code, po.agency.region,
            b, leg, verdict.outcome, verdict.rules, meter=meter,
        )
    if remember:
        cache["brief"] = (brief_sig, pkt)
    return pkt


# --- RIVAL COORDINATOR ---


class MatchedRivalIntegration:
    """Two-team integration built on MatchedIndexedEngine (equal indexing & durability)."""

    def __init__(
        self,
        db_path: str = ":memory:",
        *,
        mode: str = "whole_draft",
        sync_deps_on_m3: bool = True,
        work_rounds: int = 0,
    ):
        assert mode in ("whole_draft", "manual_deps")
        self.engine = MatchedIndexedEngine(db_path)
        self.mode = mode
        self.sync_deps_on_m3 = sync_deps_on_m3
        self.work_rounds = work_rounds
        self.code_version = 1
        self.meter = StepMeter()
        self._records: dict[str, HardwarePO | MarketingPO] = {}
        self._caches: dict[str, dict[str, tuple[Any, Any]]] = {}

    def close(self) -> None:
        self.engine.close()

    def attach(self, records) -> None:
        for rec in records:
            k = rec.po_id if isinstance(rec, HardwarePO) else rec.request_id
            self._records[k] = rec

    def _extract(self, rec: HardwarePO | MarketingPO):
        if isinstance(rec, HardwarePO):
            return rec.po_id, "hardware_po", rec.requested_on, hw_extract_facts(rec), rec.buyer
        return rec.request_id, "marketing_po", rec.submitted_on, mkt_extract_facts(rec), rec.coordinator

    def upgrade_step_code(self, code_version: int, *, flush_on_deploy: bool = False) -> None:
        self.code_version = code_version
        if self.mode == "whole_draft" or flush_on_deploy:
            self._caches.clear()
        elif self.sync_deps_on_m3:
            for cache in self._caches.values():
                cache.pop("compliance", None)
                cache.pop("packet", None)
                cache.pop("brief", None)

    def load(self, records, rules: tuple[RivalRule, ...], today: str) -> None:
        items = []
        for rec in records:
            k = rec.po_id if isinstance(rec, HardwarePO) else rec.request_id
            self._records[k] = rec
            items.append(self._extract(rec))
        self.engine.load(items, rules, today)

    def add(self, rec: HardwarePO | MarketingPO) -> RivalProposal:
        k = rec.po_id if isinstance(rec, HardwarePO) else rec.request_id
        self._records[k] = rec
        return self.engine.add(*self._extract(rec))

    def revise(self, rec: HardwarePO | MarketingPO, version: int) -> RivalProposal:
        k = rec.po_id if isinstance(rec, HardwarePO) else rec.request_id
        p = self.engine.revise(*self._extract(rec), version)
        self._records[k] = rec
        return p

    def transfer(self, key: str, version: int, owner: str) -> RivalProposal:
        p = self.engine.transfer(key, version, owner)
        if key in self._records:
            rec = self._records[key]
            self._records[key] = replace(rec, buyer=owner) if isinstance(rec, HardwarePO) else replace(rec, coordinator=owner)
        return p

    def finish(self, key: str, version: int) -> RivalProposal:
        p = self.engine.finish(key, version)
        self._caches.pop(key, None)
        return p

    def _render(self, key: str, verdict: RivalVerdict, *, remember: bool) -> ApprovalPacket | None:
        if key not in self._records:
            raise KeyError(f"{key}: domain record not attached")
        rec = self._records[key]
        cache = self._caches.setdefault(key, {}) if remember else dict(self._caches.get(key, {}))
        if isinstance(rec, HardwarePO):
            if self.mode == "whole_draft":
                return _render_hw_whole(
                    rec, verdict, cache, self.meter,
                    code_version=self.code_version, work_rounds=self.work_rounds, remember=remember,
                )
            return _render_hw_manual(
                rec, verdict, cache, self.meter,
                code_version=self.code_version, sync_deps_on_m3=self.sync_deps_on_m3,
                work_rounds=self.work_rounds, remember=remember,
            )
        if self.mode == "whole_draft":
            return _render_mkt_whole(
                rec, verdict, cache, self.meter,
                code_version=self.code_version, work_rounds=self.work_rounds, remember=remember,
            )
        return _render_mkt_manual(
            rec, verdict, cache, self.meter,
            code_version=self.code_version, sync_deps_on_m3=self.sync_deps_on_m3,
            work_rounds=self.work_rounds, remember=remember,
        )

    def draft(self, key: str) -> ApprovalPacket | None:
        prop = self.engine.get(key)
        if prop.closed:
            raise MatchedRivalStale("cannot draft completed work")
        return self._render(key, prop.verdict, remember=True)

    def preview(
        self, rules: tuple[RivalRule, ...], today: str | None = None
    ) -> tuple[RivalPreview, dict[str, ApprovalPacket | None]]:
        plan = self.engine.preview(rules, today)
        rehearsed = {c.key: self._render(c.key, c.after, remember=False) for c in plan.changes}
        return plan, rehearsed

    def approve(
        self, rules: tuple[RivalRule, ...], token: str, today: str | None = None, *, by: str
    ) -> RivalPreview:
        return self.engine.approve(rules, token, today, by=by)

    def get(self, key: str) -> RivalProposal:
        return self.engine.get(key)

    def pending(self) -> tuple[RivalProposal, ...]:
        return self.engine.pending()

    def rules(self, revision: int | None = None) -> tuple[RivalRule, ...]:
        return self.engine.rules(revision)

    def history(self, key: str):
        return self.engine.history(key)

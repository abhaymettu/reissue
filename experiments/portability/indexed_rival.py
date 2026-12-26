"""Strong ordinary indexed rules workflow built WITHOUT Reissue.

This is a genuine, transactional SQLite-backed indexed rules engine with:
- Missing-fact-aware inverted indexing (catches new exceptions outside prior reads)
- Native numeric range predicates (handles threshold shifts like M4 directly)
- Atomic preview -> approve with content-addressed token binding
- Optimistic version checks at revise/transfer/finish and full audit history
- Two realistic draft-invalidation strategies:
    * "whole_draft": recompute all steps when record or verdict changes (no manual dep table)
    * "manual_deps": per-step manual dependency map (optimal reuse until a code edit drifts)
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from hashlib import sha256
from itertools import groupby
from operator import attrgetter
from typing import Any, Callable

from .oracle import (
    OracleChange,
    OracleVerdict,
    PolicyRule,
    RangePredicate,
    record_date,
    record_key,
    record_kind,
    record_owner,
    with_owner,
)
from .preexisting_app import (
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
    hardware_amount_band,
    marketing_spend_band,
)


# --- RIVAL ENGINE ---


class RivalStale(RuntimeError):
    """Preview token, version, or pending work is stale."""


class RivalNeedsReview(RuntimeError):
    """Cannot complete an item held for manual review."""


@dataclass(frozen=True)
class RivalProposal:
    key: str
    kind: str
    on: str
    owner: str
    verdict: OracleVerdict
    version: int
    closed: bool


@dataclass(frozen=True)
class RivalPreview:
    token: str
    candidates: int
    changes: tuple[OracleChange, ...]


_RIVAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS state (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    identity TEXT, epoch INTEGER, revision INTEGER
);
CREATE TABLE IF NOT EXISTS policies (
    revision INTEGER PRIMARY KEY, today TEXT, rules TEXT, reviewer TEXT
);
CREATE TABLE IF NOT EXISTS work (
    key TEXT PRIMARY KEY, kind TEXT, event_day TEXT, shape TEXT,
    facts TEXT, nums TEXT, owner TEXT, version INTEGER, verdict TEXT, closed INTEGER
);
CREATE INDEX IF NOT EXISTS r_dates ON work(kind, event_day) WHERE closed=0;
CREATE INDEX IF NOT EXISTS r_shapes ON work(kind, shape, event_day) WHERE closed=0;
CREATE TABLE IF NOT EXISTS fields (
    kind TEXT, shape TEXT, PRIMARY KEY(kind, shape)
);
CREATE TABLE IF NOT EXISTS postings (
    kind TEXT, field TEXT, value TEXT, event_day TEXT, item TEXT,
    PRIMARY KEY(kind, field, value, event_day, item)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS r_postings_item ON postings(item);
CREATE TABLE IF NOT EXISTS num_postings (
    kind TEXT, field TEXT, num_val INTEGER, event_day TEXT, item TEXT,
    PRIMARY KEY(kind, field, num_val, event_day, item)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS r_num_item ON num_postings(item);
CREATE TABLE IF NOT EXISTS history (
    item TEXT, version INTEGER, revision INTEGER, event TEXT, owner TEXT, verdict TEXT,
    PRIMARY KEY(item, version)
);
"""


def _jdump(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def _rule_to_dict(r: PolicyRule) -> dict[str, Any]:
    return {
        "key": r.key,
        "kind": r.kind,
        "outcome": r.outcome,
        "when": dict(sorted(r.when.items())),
        "ranges": [asdict(p) for p in r.ranges],
        "start": r.start,
        "end": r.end,
        "priority": r.priority,
        "since": r.since,
        "until": r.until,
    }


def _dict_to_rule(d: dict[str, Any]) -> PolicyRule:
    return PolicyRule(
        key=d["key"],
        kind=d["kind"],
        outcome=d["outcome"],
        when=dict(d["when"]),
        ranges=tuple(RangePredicate(**p) for p in d["ranges"]),
        start=d["start"],
        end=d["end"],
        priority=d["priority"],
        since=d["since"],
        until=d["until"],
    )


def _eval_indexed_row(
    kind: str, on: str, facts: dict[str, str], nums: dict[str, int], rules: tuple[PolicyRule, ...], today: str
) -> OracleVerdict:
    active = [r for r in rules if r.kind == kind and r.active(today) and r.start <= on <= r.end]
    active.sort(key=attrgetter("priority"), reverse=True)
    evidence: list[str] = []
    unknown: set[str] = set()
    outcomes: set[str] = set()
    for _, tier in groupby(active, key=attrgetter("priority")):
        for rule in tier:
            falsified = False
            missing: list[str] = []
            for k, v in rule.when.items():
                if k not in facts:
                    missing.append(k)
                elif facts[k] != v:
                    falsified = True
                    break
            if falsified:
                continue
            for pred in rule.ranges:
                res = pred.matches(nums.get(pred.field))
                if res is False:
                    falsified = True
                    break
                if res is None:
                    missing.append(pred.field)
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
        return OracleVerdict("review", "missing facts", keys, tuple(sorted(unknown)))
    if not outcomes:
        return OracleVerdict("review", "no applicable rule")
    if len(outcomes) > 1:
        return OracleVerdict("review", "conflicting rules", keys)
    (outcome,) = outcomes
    return OracleVerdict(outcome, "manual rule" if outcome == "review" else "matched", keys)


def _row_to_proposal(row: sqlite3.Row) -> RivalProposal:
    v = json.loads(row["verdict"])
    verdict = OracleVerdict(v["outcome"], v["reason"], tuple(v["rules"]), tuple(v["missing"]))
    return RivalProposal(
        key=row["key"],
        kind=row["kind"],
        on=row["event_day"],
        owner=row["owner"],
        verdict=verdict,
        version=row["version"],
        closed=bool(row["closed"]),
    )


def _rule_delta(old: tuple[PolicyRule, ...], new: tuple[PolicyRule, ...], before: str, after: str):
    past = {r.key: r for r in old if r.active(before)}
    future = {r.key: r for r in new if r.active(after)}
    for key in sorted(past.keys() | future.keys()):
        if past.get(key) != future.get(key):
            if key in past:
                yield past[key]
            if key in future:
                yield future[key]


class IndexedRulesEngine:
    """Reusable SQLite indexed-rules core written by an outside team without Reissue."""

    def __init__(self, db_path: str = ":memory:"):
        self._db = sqlite3.connect(db_path, isolation_level=None, timeout=10)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(_RIVAL_SCHEMA)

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

    def rules(self, revision: int | None = None) -> tuple[PolicyRule, ...]:
        row = self._state() if revision is None else self._db.execute(
            "SELECT rules FROM policies WHERE revision=?", (revision,)
        ).fetchone()
        return tuple(_dict_to_rule(r) for r in json.loads(row["rules"]))

    def _index_item(self, key: str, kind: str, on: str, facts: dict[str, str], nums: dict[str, int], shape: str):
        self._db.execute("INSERT OR IGNORE INTO fields VALUES (?,?)", (kind, shape))
        self._db.executemany(
            "INSERT INTO postings VALUES (?,?,?,?,?)",
            ((kind, k, v, on, key) for k, v in facts.items()),
        )
        self._db.executemany(
            "INSERT INTO num_postings VALUES (?,?,?,?,?)",
            ((kind, k, v, on, key) for k, v in nums.items()),
        )

    def _save_item(
        self,
        key: str,
        kind: str,
        on: str,
        facts: dict[str, str],
        nums: dict[str, int],
        owner: str,
        verdict: OracleVerdict,
        epoch: int,
        revision: int,
        event: str,
    ) -> None:
        v_json = _jdump(asdict(verdict))
        if event in ("initial", "added", "facts"):
            all_keys = sorted(set(facts) | set(nums))
            shape = _jdump(all_keys)
            if event == "facts":
                self._db.execute("DELETE FROM postings WHERE item=?", (key,))
                self._db.execute("DELETE FROM num_postings WHERE item=?", (key,))
                self._db.execute(
                    """UPDATE work SET kind=?,event_day=?,shape=?,facts=?,nums=?,
                       owner=?,version=?,verdict=? WHERE key=?""",
                    (kind, on, shape, _jdump(facts), _jdump(nums), owner, epoch, v_json, key),
                )
            else:
                self._db.execute(
                    """INSERT INTO work
                       (key,kind,event_day,shape,facts,nums,owner,version,verdict,closed)
                       VALUES (?,?,?,?,?,?,?,?,?,0)""",
                    (key, kind, on, shape, _jdump(facts), _jdump(nums), owner, epoch, v_json),
                )
            self._index_item(key, kind, on, facts, nums, shape)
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
        items: list[tuple[str, str, str, dict[str, str], dict[str, int], str]],
        rules: tuple[PolicyRule, ...],
        today: str,
    ) -> None:
        ordered = tuple(sorted(rules, key=attrgetter("key")))
        blob = _jdump([_rule_to_dict(r) for r in ordered])
        with self._tx(write=True):
            self._db.execute("INSERT INTO state VALUES (1,?,1,1)", (uuid.uuid4().hex,))
            self._db.execute("INSERT INTO policies VALUES (1,?,?,?)", (today, blob, "initial"))
            for key, kind, on, facts, nums, owner in items:
                verdict = _eval_indexed_row(kind, on, facts, nums, ordered, today)
                self._save_item(key, kind, on, facts, nums, owner, verdict, 1, 1, "initial")

    def add(self, key: str, kind: str, on: str, facts: dict[str, str], nums: dict[str, int], owner: str) -> RivalProposal:
        with self._tx(write=True):
            state = self._state()
            verdict = _eval_indexed_row(kind, on, facts, nums, self.rules(), state["today"])
            self._save_item(key, kind, on, facts, nums, owner, verdict, state["epoch"] + 1, state["revision"], "added")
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

    def _matches(self, rule: PolicyRule):
        if not rule.when and not rule.ranges:
            yield from self._db.execute(
                "SELECT * FROM work WHERE closed=0 AND kind=? AND event_day BETWEEN ? AND ?",
                (rule.kind, rule.start, rule.end),
            )
            return
        shapes = [
            (shape, set(json.loads(shape)))
            for (shape,) in self._db.execute("SELECT shape FROM fields WHERE kind=?", (rule.kind,))
        ]
        if rule.when:
            def cost(field: str) -> int:
                known = self._db.execute(
                    """SELECT count(*) FROM postings
                       WHERE kind=? AND field=? AND value=? AND event_day BETWEEN ? AND ?""",
                    (rule.kind, field, rule.when[field], rule.start, rule.end),
                ).fetchone()[0]
                return known + sum(
                    self._db.execute(
                        """SELECT count(*) FROM work WHERE closed=0
                           AND kind=? AND shape=? AND event_day BETWEEN ? AND ?""",
                        (rule.kind, shape, rule.start, rule.end),
                    ).fetchone()[0]
                    for shape, keys in shapes
                    if field not in keys
                )
            field = min(rule.when, key=cost) if len(rule.when) > 1 else next(iter(rule.when))
            yield from self._db.execute(
                """SELECT w.* FROM postings p JOIN work w ON w.key=p.item
                   WHERE p.kind=? AND p.field=? AND p.value=? AND p.event_day BETWEEN ? AND ?""",
                (rule.kind, field, rule.when[field], rule.start, rule.end),
            )
            for shape, keys in shapes:
                if field not in keys:
                    yield from self._db.execute(
                        """SELECT * FROM work WHERE closed=0 AND kind=?
                           AND shape=? AND event_day BETWEEN ? AND ?""",
                        (rule.kind, shape, rule.start, rule.end),
                    )
            return

        # Range-only rule: probe num_postings index + shapes missing that field.
        pred = rule.ranges[0]
        clauses = ["p.kind=?", "p.field=?", "p.event_day BETWEEN ? AND ?"]
        params: list[Any] = [rule.kind, pred.field, rule.start, rule.end]
        if pred.min_inclusive is not None:
            clauses.append("p.num_val >= ?")
            params.append(pred.min_inclusive)
        if pred.max_exclusive is not None:
            clauses.append("p.num_val < ?")
            params.append(pred.max_exclusive)
        yield from self._db.execute(
            f"SELECT w.* FROM num_postings p JOIN work w ON w.key=p.item WHERE {' AND '.join(clauses)}",
            params,
        )
        for shape, keys in shapes:
            if pred.field not in keys:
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
                nums = json.loads(row["nums"])
                if not all(facts.get(k, v) == v for k, v in rule.when.items()):
                    continue
                if any(pred.matches(nums.get(pred.field)) is False for pred in rule.ranges):
                    continue
                seen.add(row["key"])
                yield row, facts, nums

    def _plan(self, policy: tuple[PolicyRule, ...], today: str, state: sqlite3.Row, blob: str) -> RivalPreview:
        old = self.rules(state["revision"])
        scopes = _rule_delta(old, policy, state["today"], today)
        changes: list[OracleChange] = []
        count = 0
        for row, facts, nums in self._candidates(scopes):
            count += 1
            prop = _row_to_proposal(row)
            new_verdict = _eval_indexed_row(prop.kind, prop.on, facts, nums, policy, today)
            if prop.verdict == new_verdict:
                continue
            if new_verdict.outcome == prop.verdict.outcome:
                effect = "evidence"
            else:
                effect = "review" if new_verdict.outcome == "review" else "repair"
            changes.append(OracleChange(prop.key, prop.owner, prop.verdict, new_verdict, effect, prop.version))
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
        return RivalPreview(sha256(_jdump(snap).encode()).hexdigest(), count, tuple(changes))

    def _compile(self, rules: tuple[PolicyRule, ...], today: str | None, *, approval=None) -> RivalPreview:
        ordered = tuple(sorted(rules, key=attrgetter("key")))
        blob = _jdump([_rule_to_dict(r) for r in ordered])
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
                raise RivalStale("policy or work changed, preview again")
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

    def preview(self, rules: tuple[PolicyRule, ...], today: str | None = None) -> RivalPreview:
        return self._compile(rules, today)

    def approve(self, rules: tuple[PolicyRule, ...], token: str, today: str | None = None, *, by: str) -> RivalPreview:
        return self._compile(rules, today, approval=(token, by))

    def revise(
        self, key: str, kind: str, on: str, facts: dict[str, str], nums: dict[str, int], owner: str, version: int
    ) -> RivalProposal:
        with self._tx(write=True):
            state = self._state()
            old = self.get(key)
            if old.closed or old.version != version:
                raise RivalStale(f"{key}: stale revision")
            verdict = _eval_indexed_row(kind, on, facts, nums, self.rules(), state["today"])
            self._save_item(key, kind, on, facts, nums, owner, verdict, state["epoch"] + 1, state["revision"], "facts")
            self._db.execute("UPDATE state SET epoch=epoch+1")
            return self.get(key)

    def transfer(self, key: str, version: int, owner: str) -> RivalProposal:
        with self._tx(write=True):
            state = self._state()
            row = self._db.execute("SELECT * FROM work WHERE key=?", (key,)).fetchone()
            old = _row_to_proposal(row)
            if old.closed or old.version != version:
                raise RivalStale(f"{key}: stale transfer")
            facts = json.loads(row["facts"])
            nums = json.loads(row["nums"])
            verdict = _eval_indexed_row(old.kind, old.on, facts, nums, self.rules(), state["today"])
            self._save_item(key, old.kind, old.on, facts, nums, owner, verdict, state["epoch"] + 1, state["revision"], "transfer")
            self._db.execute("UPDATE state SET epoch=epoch+1")
            return self.get(key)

    def finish(self, key: str, version: int) -> RivalProposal:
        with self._tx(write=True):
            state = self._state()
            row = self._db.execute("SELECT * FROM work WHERE key=?", (key,)).fetchone()
            old = _row_to_proposal(row)
            if old.closed or old.version != version:
                raise RivalStale(f"{key}: closed or superseded")
            if old.verdict.outcome == "review":
                raise RivalNeedsReview(f"{key}: {old.verdict.reason}")
            facts = json.loads(row["facts"])
            nums = json.loads(row["nums"])
            fresh = _eval_indexed_row(old.kind, old.on, facts, nums, self.rules(), state["today"])
            if fresh != old.verdict:
                raise RivalStale(f"{key}: decision changed")
            self._save_item(key, old.kind, old.on, facts, nums, old.owner, fresh, state["epoch"] + 1, state["revision"], "finished")
            self._db.execute("UPDATE state SET epoch=epoch+1")
            return self.get(key)


# --- TEAM 1: HARDWARE EXTRACT ---


def _bool_str(v: bool) -> str:
    return "true" if v else "false"


def hw_extract_index_fields(po: HardwarePO) -> tuple[dict[str, str], dict[str, int]]:
    facts: dict[str, str] = {
        "cost_center": po.cost_center,
        "amount_cents": str(po.amount_cents),
        "amount_band": hardware_amount_band(po.amount_cents),
        "tax_rate_bps": str(po.tax_rate_bps),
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
    nums: dict[str, int] = {"amount_cents": po.amount_cents, "tax_rate_bps": po.tax_rate_bps}
    for k, v in po.extra_attrs.items():
        if v is None:
            continue
        facts[f"extra_attrs.{k}"] = _bool_str(v) if isinstance(v, bool) else str(v)
        if isinstance(v, int) and not isinstance(v, bool):
            nums[f"extra_attrs.{k}"] = v
    return facts, nums


# --- TEAM 1: HARDWARE WHOLE DRAFT ---


def _render_hw_whole_draft(
    po: HardwarePO,
    verdict: OracleVerdict,
    cache: dict[str, tuple[Any, Any]],
    meter: StepMeter,
    *,
    code_version: int,
    remember: bool,
) -> ApprovalPacket | None:
    if verdict.outcome == "review":
        if remember:
            cache.clear()
        return None
    sig = (po, verdict)
    if "packet" in cache and cache["packet"][0] == sig:
        return cache["packet"][1]
    q = compute_quote(po.line_items, po.tax_rate_bps, meter=meter)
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


def _hw_step_keys(po: HardwarePO, verdict: OracleVerdict, *, synced_v2: bool) -> dict[str, Any]:
    """Human-maintained dependency signatures for Team 1 manual_deps mode."""
    comp_key = (po.vendor.vendor_id, po.vendor.country, po.vendor.tier, po.category, po.security_review)
    pkt_key = (po.po_id, po.requested_on, po.buyer, po.cost_center, verdict.outcome, verdict.rules)
    if synced_v2:
        comp_key = (*comp_key, po.vendor.sanctions_checked)
        pkt_key = (*pkt_key, po.urgent)
    return {
        "quote": (po.line_items, po.tax_rate_bps),
        "compliance": comp_key,
        "packet": pkt_key,
    }


def _render_hw_manual_deps(
    po: HardwarePO,
    verdict: OracleVerdict,
    cache: dict[str, tuple[Any, Any]],
    meter: StepMeter,
    *,
    code_version: int,
    sync_deps_on_m3: bool,
    remember: bool,
) -> ApprovalPacket | None:
    if verdict.outcome == "review":
        if remember:
            cache.clear()
        return None
    keys = _hw_step_keys(po, verdict, synced_v2=(code_version >= 2 and sync_deps_on_m3))
    if "quote" in cache and cache["quote"][0] == keys["quote"]:
        q = cache["quote"][1]
    else:
        q = compute_quote(po.line_items, po.tax_rate_bps, meter=meter)
        if remember:
            cache["quote"] = (keys["quote"], q)

    if "compliance" in cache and cache["compliance"][0] == keys["compliance"]:
        comp = cache["compliance"][1]
    else:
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


def mkt_extract_index_fields(po: MarketingPO) -> tuple[dict[str, str], dict[str, int]]:
    facts: dict[str, str] = {
        "campaign_code": po.campaign_code,
        "spend_cents": str(po.spend_cents),
        "spend_band": marketing_spend_band(po.spend_cents),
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
    nums: dict[str, int] = {"spend_cents": po.spend_cents}
    for k, v in po.extra_attrs.items():
        if v is None:
            continue
        facts[f"extra_attrs.{k}"] = _bool_str(v) if isinstance(v, bool) else str(v)
        if isinstance(v, int) and not isinstance(v, bool):
            nums[f"extra_attrs.{k}"] = v
    return facts, nums


# --- TEAM 2: MARKETING WHOLE DRAFT ---


def _render_mkt_whole_draft(
    po: MarketingPO,
    verdict: OracleVerdict,
    cache: dict[str, tuple[Any, Any]],
    meter: StepMeter,
    *,
    code_version: int,
    remember: bool,
) -> ApprovalPacket | None:
    if verdict.outcome == "review":
        if remember:
            cache.clear()
        return None
    sig = (po, verdict)
    if "brief" in cache and cache["brief"][0] == sig:
        return cache["brief"][1]
    b = compute_campaign_budget(po.deliverables, po.quarter, meter=meter)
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


def _mkt_step_keys(po: MarketingPO, verdict: OracleVerdict, *, synced_v2: bool) -> dict[str, Any]:
    """Human-maintained dependency signatures for Team 2 manual_deps mode."""
    brief_key = (po.request_id, po.submitted_on, po.coordinator, po.campaign_code, verdict.outcome, verdict.rules)
    if synced_v2:
        brief_key = (*brief_key, po.agency.region)
    return {
        "budget": (po.deliverables, po.quarter),
        "legal": (po.agency.agency_id, po.agency.msa_on_file, po.agency.uses_customer_data, po.channel),
        "brief": brief_key,
    }


def _render_mkt_manual_deps(
    po: MarketingPO,
    verdict: OracleVerdict,
    cache: dict[str, tuple[Any, Any]],
    meter: StepMeter,
    *,
    code_version: int,
    sync_deps_on_m3: bool,
    remember: bool,
) -> ApprovalPacket | None:
    if verdict.outcome == "review":
        if remember:
            cache.clear()
        return None
    keys = _mkt_step_keys(po, verdict, synced_v2=(code_version >= 2 and sync_deps_on_m3))
    if "budget" in cache and cache["budget"][0] == keys["budget"]:
        b = cache["budget"][1]
    else:
        b = compute_campaign_budget(po.deliverables, po.quarter, meter=meter)
        if remember:
            cache["budget"] = (keys["budget"], b)

    if "legal" in cache and cache["legal"][0] == keys["legal"]:
        leg = cache["legal"][1]
    else:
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


class IndexedRivalIntegration:
    """Two-team purchase approval built on the custom IndexedRulesEngine."""

    def __init__(
        self,
        db_path: str = ":memory:",
        *,
        mode: str = "whole_draft",
        sync_deps_on_m3: bool = True,
    ):
        assert mode in ("whole_draft", "manual_deps")
        self.engine = IndexedRulesEngine(db_path)
        self.mode = mode
        self.sync_deps_on_m3 = sync_deps_on_m3
        self.code_version = 1
        self.meter = StepMeter()
        self._records: dict[str, HardwarePO | MarketingPO] = {}
        self._caches: dict[str, dict[str, tuple[Any, Any]]] = {}

    def close(self) -> None:
        self.engine.close()

    def _extract(self, rec: HardwarePO | MarketingPO):
        if isinstance(rec, HardwarePO):
            facts, nums = hw_extract_index_fields(rec)
        else:
            facts, nums = mkt_extract_index_fields(rec)
        return record_key(rec), record_kind(rec), record_date(rec), facts, nums, record_owner(rec)

    def upgrade_step_code(self, code_version: int, *, flush_on_deploy: bool = False) -> None:
        self.code_version = code_version
        if self.mode == "whole_draft" or flush_on_deploy:
            self._caches.clear()
        elif self.sync_deps_on_m3:
            for cache in self._caches.values():
                cache.pop("compliance", None)
                cache.pop("packet", None)
                cache.pop("brief", None)

    def load(self, records, rules: tuple[PolicyRule, ...], today: str) -> None:
        items = []
        for rec in records:
            self._records[record_key(rec)] = rec
            items.append(self._extract(rec))
        self.engine.load(items, rules, today)

    def add(self, rec: HardwarePO | MarketingPO) -> RivalProposal:
        self._records[record_key(rec)] = rec
        return self.engine.add(*self._extract(rec))

    def revise(self, rec: HardwarePO | MarketingPO, version: int) -> RivalProposal:
        p = self.engine.revise(*self._extract(rec), version)
        self._records[record_key(rec)] = rec
        return p

    def transfer(self, key: str, version: int, owner: str) -> RivalProposal:
        p = self.engine.transfer(key, version, owner)
        self._records[key] = with_owner(self._records[key], owner)
        return p

    def finish(self, key: str, version: int) -> RivalProposal:
        p = self.engine.finish(key, version)
        self._caches.pop(key, None)
        return p

    def _render(self, key: str, verdict: OracleVerdict, *, remember: bool) -> ApprovalPacket | None:
        rec = self._records[key]
        cache = self._caches.setdefault(key, {}) if remember else dict(self._caches.get(key, {}))
        if isinstance(rec, HardwarePO):
            if self.mode == "whole_draft":
                return _render_hw_whole_draft(
                    rec, verdict, cache, self.meter,
                    code_version=self.code_version, remember=remember,
                )
            return _render_hw_manual_deps(
                rec, verdict, cache, self.meter,
                code_version=self.code_version, sync_deps_on_m3=self.sync_deps_on_m3, remember=remember,
            )
        if self.mode == "whole_draft":
            return _render_mkt_whole_draft(
                rec, verdict, cache, self.meter,
                code_version=self.code_version, remember=remember,
            )
        return _render_mkt_manual_deps(
            rec, verdict, cache, self.meter,
            code_version=self.code_version, sync_deps_on_m3=self.sync_deps_on_m3, remember=remember,
        )

    def draft(self, key: str) -> ApprovalPacket | None:
        prop = self.engine.get(key)
        if prop.closed:
            raise RivalStale("cannot draft completed work")
        return self._render(key, prop.verdict, remember=True)

    def preview(
        self, rules: tuple[PolicyRule, ...], today: str | None = None
    ) -> tuple[RivalPreview, dict[str, ApprovalPacket | None]]:
        plan = self.engine.preview(rules, today)
        rehearsed: dict[str, ApprovalPacket | None] = {}
        for change in plan.changes:
            rehearsed[change.key] = self._render(change.key, change.after, remember=False)
        return plan, rehearsed

    def approve(
        self, rules: tuple[PolicyRule, ...], token: str, today: str | None = None, *, by: str
    ) -> RivalPreview:
        return self.engine.approve(rules, token, today, by=by)

    def get(self, key: str) -> RivalProposal:
        return self.engine.get(key)

    def pending(self) -> tuple[RivalProposal, ...]:
        return self.engine.pending()

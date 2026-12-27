"""A single SQLite transaction owns the simulated action boundary and policy cutover."""

import json
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from hashlib import sha256

from .model import INT64_MAX, INT64_MIN, Case, Range, Rule, Verdict, _raw_str, day, decide, label


class Stale(RuntimeError):
    """The preview, owner or pending proposal has been superseded."""


class NeedsReview(RuntimeError):
    """The rules cannot authorize an automatic decision."""


@dataclass(frozen=True)
class Proposal:
    case: Case
    verdict: Verdict
    version: int
    closed: bool


@dataclass(frozen=True)
class Change:
    key: str
    owner: str
    before: Verdict
    after: Verdict
    effect: str
    version: int


@dataclass(frozen=True)
class Preview:
    token: str
    candidates: int
    changes: tuple[Change, ...]


_SCHEMA = """
CREATE TABLE IF NOT EXISTS state (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), identity TEXT, epoch INTEGER, revision INTEGER
);
CREATE TABLE IF NOT EXISTS policies (
    revision INTEGER PRIMARY KEY, today TEXT, rules TEXT, reviewer TEXT
);
CREATE TABLE IF NOT EXISTS work (
    key TEXT PRIMARY KEY, kind TEXT, event_day TEXT, shape TEXT, facts TEXT, owner TEXT,
    version INTEGER, verdict TEXT, closed INTEGER
);
CREATE INDEX IF NOT EXISTS dates ON work(kind, event_day) WHERE closed=0;
CREATE INDEX IF NOT EXISTS shapes ON work(kind, shape, event_day) WHERE closed=0;
CREATE TABLE IF NOT EXISTS fields (
    kind TEXT, shape TEXT, PRIMARY KEY(kind, shape)
);
CREATE TABLE IF NOT EXISTS postings (
    kind TEXT, field TEXT, value TEXT, event_day TEXT, item TEXT,
    PRIMARY KEY(kind, field, value, event_day, item)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS postings_item ON postings(item);
CREATE TABLE IF NOT EXISTS num_postings (
    kind TEXT, field TEXT, value INTEGER, event_day TEXT, item TEXT,
    PRIMARY KEY(kind, field, value, event_day, item)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS num_postings_item ON num_postings(item);
CREATE TABLE IF NOT EXISTS history (
    item TEXT, version INTEGER, revision INTEGER, event TEXT, owner TEXT, verdict TEXT,
    PRIMARY KEY(item, version)
);
"""


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _encode_rule(rule: Rule) -> dict:
    data = asdict(rule)
    data["when"] = {
        _raw_str(k): {"low": v.low, "high": v.high} if isinstance(v, Range) else _raw_str(v)
        for k, v in rule.when.items()
    }
    return data


def _decode_rule(data: dict) -> Rule:
    when = {
        k: Range(v["low"], v["high"]) if isinstance(v, dict) else v
        for k, v in data["when"].items()
    }
    return Rule(**{**data, "when": when})


def _policy(rules):
    # Copy and canonicalize text subtypes to plain str so preview, JSON, and SQLite agree.
    by_key = {}
    for rule in rules:
        rkey = _raw_str(rule.key)
        if rkey in by_key:
            raise ValueError(f"duplicate rule {rule.key}")
        when = {
            _raw_str(k): v if isinstance(v, Range) else _raw_str(v)
            for k, v in rule.when.items()
        }
        by_key[rkey] = Rule(
            rkey, _raw_str(rule.kind), _raw_str(rule.outcome), when,
            _raw_str(rule.start), _raw_str(rule.end), rule.priority,
            _raw_str(rule.since), _raw_str(rule.until),
        )
    return tuple(by_key[k] for k in sorted(by_key))


def _proposal(row, facts=None):
    if facts is None:
        facts = json.loads(row["facts"])
    case = Case(row["key"], row["kind"], row["event_day"], facts, row["owner"])
    v = json.loads(row["verdict"])
    verdict = Verdict(v["outcome"], v["reason"], tuple(v["rules"]), tuple(v["missing"]))
    return Proposal(case, verdict, row["version"], bool(row["closed"]))


def _range_symmetric_diff(a: Range, b: Range) -> tuple[Range, ...] | None:
    """When two integer intervals overlap, return the 1-2 disjoint intervals where membership changed."""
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


def _delta(old, new, before, after):
    # Treat a move or an edit as a retraction and an insertion. A clock tick
    # can produce the same delta with no change in the source files. When only
    # one numeric range shifted while overlapping, scan only the changed band.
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


def _possible(facts: dict, when: dict) -> bool:
    for k, cond in when.items():
        rk = _raw_str(k)
        if rk not in facts:
            continue
        val = facts[rk]
        if isinstance(cond, Range):
            if type(val) is int and not cond.contains(val):
                return False
        else:
            if isinstance(val, str) and _raw_str(val) != _raw_str(cond):
                return False
    return True


def _range_clause(cond: Range, prefix: str = ""):
    col = f"{prefix}value"
    if cond.low is not None and cond.high is not None:
        return f"{col} BETWEEN ? AND ?", (cond.low, cond.high)
    if cond.low is not None:
        return f"{col} >= ?", (cond.low,)
    return f"{col} <= ?", (cond.high,)


class Ledger:
    def __init__(self, path=":memory:"):
        self._db = sqlite3.connect(path, isolation_level=None, timeout=10)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(_SCHEMA)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self._db.close()

    @contextmanager
    def _transaction(self, *, write):
        self._db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        try:
            yield
            self._db.commit()
        except BaseException:
            self._db.rollback()
            raise

    def _state(self):
        row = self._db.execute("SELECT * FROM state JOIN policies USING(revision)").fetchone()
        if row is None:
            raise ValueError("empty ledger, load cases and a policy first")
        return row

    @property
    def today(self):
        return self._state()["today"]

    @property
    def revision(self):
        return self._state()["revision"]

    def rules(self, revision=None):
        row = self._state() if revision is None else self._db.execute(
            "SELECT rules FROM policies WHERE revision=?", (revision,)
        ).fetchone()
        if row is None:
            raise KeyError(revision)
        return tuple(_decode_rule(r) for r in json.loads(row["rules"]))

    def get(self, key):
        row = self._db.execute("SELECT * FROM work WHERE key=?", (label(key),)).fetchone()
        if row is None:
            raise KeyError(key)
        return _proposal(row)

    def _proposal_meta(self, key):
        row = self._db.execute(
            """SELECT w.key, w.kind, w.event_day, w.owner, w.version, w.verdict, w.closed, w.facts,
                      (SELECT COALESCE(MAX(h.version), 0) FROM history h
                       WHERE h.item = w.key AND h.event IN ('initial', 'added', 'facts', 'transfer')) AS input_ver
               FROM work w WHERE w.key=?""",
            (_raw_str(label(key)),),
        ).fetchone()
        if row is None:
            raise KeyError(key)
        v = json.loads(row["verdict"])
        verdict = Verdict(v["outcome"], v["reason"], tuple(v["rules"]), tuple(v["missing"]))
        return (
            row["key"], row["kind"], row["event_day"], row["owner"],
            row["version"], verdict, bool(row["closed"]), row["facts"], row["input_ver"],
        )

    def _proposal_meta_many(self, keys):
        key_list = [_raw_str(label(k)) for k in keys]
        if not key_list:
            return {}
        out = {}
        # Chunk below SQLite's default 999 bind parameter limit.
        for start in range(0, len(key_list), 500):
            chunk = key_list[start : start + 500]
            placeholders = ",".join("?" for _ in chunk)
            for row in self._db.execute(
                f"""SELECT w.key, w.kind, w.event_day, w.owner, w.version, w.verdict, w.closed, w.facts,
                           (SELECT COALESCE(MAX(h.version), 0) FROM history h
                            WHERE h.item = w.key AND h.event IN ('initial', 'added', 'facts', 'transfer')) AS input_ver
                    FROM work w WHERE w.key IN ({placeholders})""",
                chunk,
            ):
                v = json.loads(row["verdict"])
                verdict = Verdict(v["outcome"], v["reason"], tuple(v["rules"]), tuple(v["missing"]))
                out[row["key"]] = (
                    row["key"], row["kind"], row["event_day"], row["owner"],
                    row["version"], verdict, bool(row["closed"]), row["facts"], row["input_ver"],
                )
        return out

    def pending(self):
        return tuple(_proposal(r) for r in self._db.execute(
            "SELECT * FROM work WHERE closed=0 ORDER BY key"
        ))

    def history(self, key):
        """Decision changes with the policy revision and reviewer at that point."""
        return [dict(row) | {"verdict": json.loads(row["verdict"])} for row in self._db.execute(
            """SELECT version, revision, event, owner, verdict, reviewer, today
               FROM history JOIN policies USING(revision) WHERE item=? ORDER BY version""", (key,)
        )]

    def _index(self, case, shape):
        ckind = _raw_str(case.kind)
        con = _raw_str(case.on)
        ckey = _raw_str(case.key)
        self._db.execute("INSERT OR IGNORE INTO fields VALUES (?,?)", (ckind, shape))
        str_rows = []
        num_rows = []
        for k, v in case.facts.items():
            rk = _raw_str(k)
            if type(v) is int:
                num_rows.append((ckind, rk, v, con, ckey))
            else:
                str_rows.append((ckind, rk, _raw_str(v), con, ckey))
        if str_rows:
            self._db.executemany("INSERT INTO postings VALUES (?,?,?,?,?)", str_rows)
        if num_rows:
            self._db.executemany("INSERT INTO num_postings VALUES (?,?,?,?,?)", num_rows)

    def _save(self, case, verdict, epoch, revision, event):
        v = _json(asdict(verdict))
        ckey = _raw_str(case.key)
        ckind = _raw_str(case.kind)
        con = _raw_str(case.on)
        cowner = _raw_str(case.owner)
        if event in ("initial", "added", "facts"):
            # Tag integer keys with a leading NUL (forbidden in label()) using raw text so
            # (str, Enum) keys agree with SQLite/JSON serialization.
            raw_facts = {_raw_str(k): val if type(val) is int else _raw_str(val) for k, val in case.facts.items()}
            shape = _json(sorted(f"\0{k}" if type(val) is int else k for k, val in raw_facts.items()))
            values = (ckind, con, shape, _json(raw_facts), cowner, epoch, v, ckey)
            if event == "facts":
                self._db.execute("DELETE FROM postings WHERE item=?", (ckey,))
                self._db.execute("DELETE FROM num_postings WHERE item=?", (ckey,))
                self._db.execute("""UPDATE work SET kind=?,event_day=?,shape=?,facts=?,
                                    owner=?,version=?,verdict=? WHERE key=?""", values)
            else:
                self._db.execute("""INSERT INTO work
                    (kind,event_day,shape,facts,owner,version,verdict,key,closed)
                    VALUES (?,?,?,?,?,?,?,?,0)""", values)
            self._index(case, shape)
        else:
            self._db.execute("UPDATE work SET owner=?,version=?,verdict=?,closed=? WHERE key=?",
                             (cowner, epoch, v, event == "finished", ckey))
            if event == "finished":
                self._db.execute("DELETE FROM postings WHERE item=?", (ckey,))
                self._db.execute("DELETE FROM num_postings WHERE item=?", (ckey,))
        self._db.execute("INSERT INTO history VALUES (?,?,?,?,?,?)",
                         (ckey, epoch, revision, event, cowner, v))

    def load(self, cases, rules, today):
        policy = _policy(rules)
        with self._transaction(write=True):
            if self._db.execute("SELECT 1 FROM state").fetchone():
                raise ValueError("ledger already initialized")
            self._db.execute("INSERT INTO state VALUES (1,?,1,1)", (uuid.uuid4().hex,))
            self._db.execute("INSERT INTO policies VALUES (1,?,?,?)",
                             (day(today), _json([_encode_rule(r) for r in policy]), "initial"))
            for case in cases:
                self._save(case, decide(case, policy, today), 1, 1, "initial")

    def add(self, case):
        with self._transaction(write=True):
            state = self._state()
            verdict = decide(case, self.rules(), state["today"])
            self._save(case, verdict, state["epoch"] + 1, state["revision"], "added")
            self._db.execute("UPDATE state SET epoch=epoch+1")
            return self.get(case.key)

    def _matches(self, rule):
        bounds = (rule.kind, rule.start, rule.end)
        if not rule.when:
            yield from self._db.execute("""SELECT * FROM work WHERE closed=0 AND kind=?
                AND event_day BETWEEN ? AND ?""", bounds)
            return
        # Price each index probe before fetching whole cases. Missing or wrong-type
        # values matter just as much as positive matches when choosing an index.
        shapes = [(shape, set(json.loads(shape))) for (shape,) in
                  self._db.execute("SELECT shape FROM fields WHERE kind=?", (rule.kind,))]

        def cost(field):
            rfield = _raw_str(field)
            cond = rule.when[field]
            if isinstance(cond, Range):
                clause, vals = _range_clause(cond)
                known = self._db.execute(
                    f"""SELECT count(*) FROM num_postings
                        WHERE kind=? AND field=? AND {clause} AND event_day BETWEEN ? AND ?""",
                    (rule.kind, rfield, *vals, rule.start, rule.end),
                ).fetchone()[0]
                shape_key = f"\0{rfield}"
            else:
                known = self._db.execute("""SELECT count(*) FROM postings
                    WHERE kind=? AND field=? AND value=? AND event_day BETWEEN ? AND ?""",
                    (rule.kind, rfield, _raw_str(cond), rule.start, rule.end)).fetchone()[0]
                shape_key = rfield
            return known + sum(self._db.execute("""SELECT count(*) FROM work WHERE closed=0
                AND kind=? AND shape=? AND event_day BETWEEN ? AND ?""",
                (rule.kind, shape, rule.start, rule.end)).fetchone()[0]
                for shape, keys in shapes if shape_key not in keys)

        field = min(rule.when, key=cost) if len(rule.when) > 1 else next(iter(rule.when))
        rfield = _raw_str(field)
        cond = rule.when[field]
        if isinstance(cond, Range):
            clause, vals = _range_clause(cond, "p.")
            yield from self._db.execute(
                f"""SELECT w.* FROM num_postings p JOIN work w ON w.key=p.item
                    WHERE p.kind=? AND p.field=? AND {clause} AND p.event_day BETWEEN ? AND ?""",
                (rule.kind, rfield, *vals, rule.start, rule.end),
            )
            shape_key = f"\0{rfield}"
        else:
            yield from self._db.execute("""SELECT w.* FROM postings p JOIN work w ON w.key=p.item
                WHERE p.kind=? AND p.field=? AND p.value=? AND p.event_day BETWEEN ? AND ?""",
                (rule.kind, rfield, _raw_str(cond), rule.start, rule.end))
            shape_key = rfield
        for shape, keys in shapes:
            if shape_key not in keys:
                yield from self._db.execute("""SELECT * FROM work WHERE closed=0 AND kind=?
                    AND shape=? AND event_day BETWEEN ? AND ?""", (rule.kind, shape, rule.start, rule.end))

    def _candidates(self, scopes):
        seen = set()
        for rule in scopes:
            for row in self._matches(rule):
                if row["key"] in seen:
                    continue
                facts = json.loads(row["facts"])
                if _possible(facts, rule.when):
                    seen.add(row["key"])
                    yield _proposal(row, facts)

    def _plan(self, policy, today, state, blob):
        old = self.rules(state["revision"])
        scopes = _delta(old, policy, state["today"], today)
        changes = []
        count = 0
        for p in self._candidates(scopes):
            count += 1
            new = decide(p.case, policy, today)
            if p.verdict == new:
                continue
            if new.outcome == p.verdict.outcome:
                effect = "evidence"
            else:
                effect = "review" if new.outcome == "review" else "repair"
            changes.append(Change(p.case.key, p.case.owner, p.verdict, new, effect, p.version))
        # Compare the decision being approved. An unrelated case may finish
        # during review. A change to an affected case, even just its balance,
        # must invalidate the review. Approval recomputes this under lock.
        changes.sort(key=lambda c: c.key)
        snapshot = [state["identity"], state["revision"], today, blob, [
            (c.key, c.version, c.owner, c.before.outcome, c.after.outcome, c.after.reason,
             c.after.rules, c.after.missing, c.effect) for c in changes
        ]]
        return Preview(sha256(_json(snapshot).encode()).hexdigest(), count, tuple(changes))

    def _compile(self, rules, today, *, approval=None):
        policy = _policy(rules)
        blob = _json([_encode_rule(r) for r in policy])
        with self._transaction(write=approval is not None):
            state = self._state()
            target = state["today"] if today is None else day(today)
            if target < state["today"]:
                raise ValueError("operational day cannot move backwards")
            plan = self._plan(policy, target, state, blob)
            if approval is None:
                return plan
            token, reviewer = approval
            if token != plan.token:
                raise Stale("policy or work changed, preview again")
            if target == state["today"] and blob == state["rules"]:
                return plan
            revision = state["revision"] + 1
            epoch = state["epoch"] + 1
            self._db.execute("INSERT INTO policies VALUES (?,?,?,?)", (revision, target, blob, reviewer))
            encoded = {v: _json(asdict(v)) for v in {c.after for c in plan.changes}}
            self._db.executemany("UPDATE work SET verdict=?, version=? WHERE key=?", (
                (encoded[c.after], epoch, c.key) for c in plan.changes
            ))
            self._db.executemany("""INSERT INTO history
                SELECT key, version, ?, ?, owner, verdict FROM work WHERE key=?""", (
                (revision, c.effect, c.key) for c in plan.changes
            ))
            self._db.execute("UPDATE state SET revision=?, epoch=?", (revision, epoch))
            return plan

    def preview(self, rules, today=None):
        return self._compile(rules, today)

    def approve(self, rules, token, today=None, *, by):
        return self._compile(rules, today, approval=(token, label(by)))

    def _edit(self, key, version, event, *, case=None, owner=None):
        with self._transaction(write=True):
            state = self._state()
            old = self.get(key)
            if old.closed or type(version) is not int or old.version != version:
                raise Stale(f"{key}: closed or superseded proposal")
            if event == "finished" and old.verdict.outcome == "review":
                raise NeedsReview(f"{key}: {old.verdict.reason}")
            if case is None:
                case = old.case if owner is None else replace(old.case, owner=owner)
            new = decide(case, self.rules(), state["today"])
            if event == "finished" and old.verdict != new:
                raise Stale(f"{key}: decision no longer valid")
            self._save(case, new, state["epoch"] + 1, state["revision"], event)
            self._db.execute("UPDATE state SET epoch=epoch+1")
            return self.get(key)

    def revise(self, case, version):
        return self._edit(case.key, version, "facts", case=case)

    def transfer(self, key, version, owner):
        return self._edit(key, version, "transfer", owner=label(owner))

    def finish(self, key, version):
        """Record the current result under the lock. No external side effects."""
        return self._edit(key, version, "finished")

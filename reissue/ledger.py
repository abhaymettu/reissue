"""A single SQLite transaction owns the simulated action boundary and policy cutover."""

import json
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from hashlib import sha256

from .model import Case, Rule, Verdict, day, decide, label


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
CREATE TABLE IF NOT EXISTS history (
    item TEXT, version INTEGER, revision INTEGER, event TEXT, owner TEXT, verdict TEXT,
    PRIMARY KEY(item, version)
);
"""


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _policy(rules):
    # Copy the mappings too, so the blob and the objects evaluated agree.
    by_key = {}
    for rule in rules:
        if rule.key in by_key:
            raise ValueError(f"duplicate rule {rule.key}")
        by_key[rule.key] = Rule(**asdict(rule))
    return tuple(by_key[k] for k in sorted(by_key))


def _proposal(row, facts=None):
    if facts is None:
        facts = json.loads(row["facts"])
    case = Case(row["key"], row["kind"], row["event_day"], facts, row["owner"])
    v = json.loads(row["verdict"])
    verdict = Verdict(v["outcome"], v["reason"], tuple(v["rules"]), tuple(v["missing"]))
    return Proposal(case, verdict, row["version"], bool(row["closed"]))


def _delta(old, new, before, after):
    # Treat a move or an edit as a retraction and an insertion. A clock tick
    # can produce the same delta with no change in the source files.
    past = {r.key: r for r in old if r.active(before)}
    future = {r.key: r for r in new if r.active(after)}
    for key in sorted(past.keys() | future.keys()):
        if past.get(key) != future.get(key):
            if key in past:
                yield past[key]
            if key in future:
                yield future[key]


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
        return tuple(Rule(**r) for r in json.loads(row["rules"]))

    def get(self, key):
        row = self._db.execute("SELECT * FROM work WHERE key=?", (label(key),)).fetchone()
        if row is None:
            raise KeyError(key)
        return _proposal(row)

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
        self._db.execute("INSERT OR IGNORE INTO fields VALUES (?,?)", (case.kind, shape))
        self._db.executemany("INSERT INTO postings VALUES (?,?,?,?,?)", (
            (case.kind, k, v, case.on, case.key) for k, v in case.facts.items()
        ))

    def _save(self, case, verdict, epoch, revision, event):
        v = _json(asdict(verdict))
        if event in ("initial", "added", "facts"):
            shape = _json(sorted(case.facts))
            values = (case.kind, case.on, shape, _json(case.facts), case.owner, epoch, v, case.key)
            if event == "facts":
                self._db.execute("DELETE FROM postings WHERE item=?", (case.key,))
                self._db.execute("""UPDATE work SET kind=?,event_day=?,shape=?,facts=?,
                                    owner=?,version=?,verdict=? WHERE key=?""", values)
            else:
                self._db.execute("""INSERT INTO work
                    (kind,event_day,shape,facts,owner,version,verdict,key,closed)
                    VALUES (?,?,?,?,?,?,?,?,0)""", values)
            self._index(case, shape)
        else:
            self._db.execute("UPDATE work SET owner=?,version=?,verdict=?,closed=? WHERE key=?",
                             (case.owner, epoch, v, event == "finished", case.key))
            if event == "finished":
                self._db.execute("DELETE FROM postings WHERE item=?", (case.key,))
        self._db.execute("INSERT INTO history VALUES (?,?,?,?,?,?)",
                         (case.key, epoch, revision, event, case.owner, v))

    def load(self, cases, rules, today):
        policy = _policy(rules)
        with self._transaction(write=True):
            if self._db.execute("SELECT 1 FROM state").fetchone():
                raise ValueError("ledger already initialized")
            self._db.execute("INSERT INTO state VALUES (1,?,1,1)", (uuid.uuid4().hex,))
            self._db.execute("INSERT INTO policies VALUES (1,?,?,?)",
                             (day(today), _json([asdict(r) for r in policy]), "initial"))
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
        # Price each index probe before fetching whole cases. Missing values
        # matter just as much as positive matches when choosing an index.
        shapes = [(shape, set(json.loads(shape))) for (shape,) in
                  self._db.execute("SELECT shape FROM fields WHERE kind=?", (rule.kind,))]

        def cost(field):
            known = self._db.execute("""SELECT count(*) FROM postings
                WHERE kind=? AND field=? AND value=? AND event_day BETWEEN ? AND ?""",
                (rule.kind, field, rule.when[field], rule.start, rule.end)).fetchone()[0]
            return known + sum(self._db.execute("""SELECT count(*) FROM work WHERE closed=0
                AND kind=? AND shape=? AND event_day BETWEEN ? AND ?""",
                (rule.kind, shape, rule.start, rule.end)).fetchone()[0]
                for shape, keys in shapes if field not in keys)

        field = min(rule.when, key=cost) if len(rule.when) > 1 else next(iter(rule.when))
        yield from self._db.execute("""SELECT w.* FROM postings p JOIN work w ON w.key=p.item
            WHERE p.kind=? AND p.field=? AND p.value=? AND p.event_day BETWEEN ? AND ?""",
            (rule.kind, field, rule.when[field], rule.start, rule.end))
        for shape, keys in shapes:
            if field not in keys:
                yield from self._db.execute("""SELECT * FROM work WHERE closed=0 AND kind=?
                    AND shape=? AND event_day BETWEEN ? AND ?""", (rule.kind, shape, rule.start, rule.end))

    def _candidates(self, scopes):
        seen = set()
        for rule in scopes:
            for row in self._matches(rule):
                if row["key"] in seen:
                    continue
                facts = json.loads(row["facts"])
                if all(facts.get(k, v) == v for k, v in rule.when.items()):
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
        blob = _json([asdict(r) for r in policy])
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

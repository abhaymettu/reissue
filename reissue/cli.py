"""Inspect a cutover from the terminal, or use the same interface as JSON."""

import argparse
import json
import sqlite3
import sys
from collections import Counter
from dataclasses import asdict
from pathlib import Path

from .ledger import Ledger, NeedsReview, Stale
from .model import Case, Rule
from .sources import load_rules


def _explain(v):
    reason = ", ".join(v.rules) or v.reason
    if v.missing:
        reason += " needs " + ", ".join(v.missing)
    elif v.reason == "conflicting rules":
        reason += " conflict"
    return f"{v.outcome} ({reason})"


def _display(plan):
    counts = Counter(c.effect for c in plan.changes)
    print(f"{plan.candidates} rechecked  ·  {counts['repair']} repair  ·  "
          f"{counts['review']} review  ·  {counts['evidence']} evidence only")
    for c in plan.changes:
        print(f"  {c.key}  {c.owner}  {_explain(c.before)} → {_explain(c.after)}")


def _demo(machine):
    day = "2026-12-26"
    fare = Rule("fare", "cancellation", "credit")
    waiver = Rule("storm", "cancellation", "refund", {"origin": "ORD"}, day, day, 10)
    cases = [
        Case("ORD-7", fare.kind, day, {"origin": "ORD"}, "desk"),
        Case("JFK-5", fare.kind, day, {"origin": "JFK"}, "desk"),
        Case("TBD-2", fare.kind, day, {}, "email"),
        Case("ORD-4", fare.kind, day, {"origin": "ORD"}, "email"),
    ]
    with Ledger() as db:
        db.load(cases, [fare], day)
        db.finish("ORD-4", 1)
        draft = db.get("ORD-7")
        rules = [fare, waiver]
        plan = db.preview(rules)
        if not machine:
            print("Proposed storm waiver  ·  ORD  ·  26 Dec 2026")
            _display(plan)
        db.approve(rules, plan.token, by="operations")
        try:
            db.finish("ORD-7", draft.version)
        except Stale:
            pass
        else:
            raise RuntimeError("obsolete proposal was accepted")
        if machine:
            print(json.dumps({"plan": asdict(plan), "stale_blocked": True,
                              "cases": [asdict(db.get(c.key)) for c in cases]}))
        else:
            print("  JFK-5  unchanged credit")
            print("  ORD-4  completed credit preserved")
            print("Approved  ·  old ORD-7 proposal blocked")


def _parser():
    parser = argparse.ArgumentParser(prog="reissue", description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("reissue.sqlite"), help="SQLite ledger path")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("demo", help="run an isolated airline example in memory")
    init = sub.add_parser("init", help="load a baseline policy and a JSON array of cases")
    init.add_argument("policy")
    init.add_argument("cases", type=Path)
    init.add_argument("--today", required=True, metavar="YYYY-MM-DD")
    for name in ("preview", "approve"):
        cmd = sub.add_parser(name, help=f"{name} a complete replacement policy")
        cmd.add_argument("policy")
        cmd.add_argument("--today", help="advance the operational day, inclusive")
        if name == "approve":
            cmd.add_argument("--token", required=True, help="token from the preview")
            cmd.add_argument("--by", required=True, help="reviewer's name for the local history")
    for name in ("show", "history", "finish", "transfer"):
        cmd = sub.add_parser(name, help=f"{name} a case by key")
        cmd.add_argument("key")
        if name in ("finish", "transfer"):
            cmd.add_argument("version", type=int)
        if name == "transfer":
            cmd.add_argument("owner")
    sub.add_parser("pending", help="show unfinished work")
    return parser


def _read_cases(path):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate key in case input")
        return result
    items = json.loads(path.read_text(encoding="utf8"), object_pairs_hook=unique)
    if not isinstance(items, list):
        raise ValueError("cases must be a JSON array")
    for i, record in enumerate(items):
        try:
            yield Case(**record)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"case {i}: {exc}") from exc


def _run(args):
    cmd = args.command
    if cmd == "demo":
        return _demo(args.json)
    if cmd != "init" and not args.db.is_file():
        raise ValueError(f"{args.db} does not exist, use init first")
    with Ledger(args.db) as db:
        if cmd == "init":
            db.load(_read_cases(args.cases), load_rules(args.policy), args.today)
            count = len(db.pending())
            print(json.dumps({"loaded": count}) if args.json else f"Loaded {count} cases")
        elif cmd in ("preview", "approve"):
            rules = load_rules(args.policy)
            if cmd == "preview":
                plan = db.preview(rules, args.today)
            else:
                plan = db.approve(rules, args.token, args.today, by=args.by)
            if args.json:
                print(json.dumps(asdict(plan)))
            else:
                _display(plan)
                print(f"Preview token  {plan.token}" if cmd == "preview" else "Approved")
        elif cmd == "history":
            db.get(args.key)
            print(json.dumps(db.history(args.key), indent=None if args.json else 2))
        else:
            if cmd == "show":
                rows = [db.get(args.key)]
            elif cmd == "pending":
                rows = db.pending()
            elif cmd == "finish":
                rows = [db.finish(args.key, args.version)]
            elif cmd == "transfer":
                rows = [db.transfer(args.key, args.version, args.owner)]
            if args.json:
                print(json.dumps([asdict(p) for p in rows] if cmd == "pending" else asdict(rows[0])))
            else:
                for p in rows:
                    status = "closed" if p.closed else "pending"
                    print(f"{p.case.key}  v{p.version}  {p.case.owner}  {status}  {_explain(p.verdict)}")


def main(argv=None):
    args = _parser().parse_args(argv)
    try:
        _run(args)
    except (ValueError, KeyError, OSError, sqlite3.Error, Stale, NeedsReview) as exc:
        print(f"reissue: {exc}", file=sys.stderr)
        return 3 if isinstance(exc, Stale) else 4 if isinstance(exc, NeedsReview) else 2
    return 0

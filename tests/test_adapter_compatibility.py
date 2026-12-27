"""Permanent compatibility & cache-soundness regression tests for Adapter, facts_from, and str subtypes."""

from __future__ import annotations

import enum
import tempfile
import unittest
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType

from reissue import Adapter, Case, Ledger, Range, Rule, Stale, TeamSpec, decide, facts_from


class Country(enum.StrEnum):
    US = "US"
    DE = "DE"
    PADDED = " DE "
    EMPTY = ""
    WITH_NUL = "D\0E"


class AttrKey(enum.StrEnum):
    LICENSE = "export_license"
    TIER = "partner_tier"
    PADDED_KEY = " bad "
    NUL_KEY = "a\0b"


class CustomText(str):
    """Plain str subclass (non-Enum)."""


@dataclass(frozen=True)
class Inner:
    val: object = None
    extra: object = field(default_factory=dict)


@dataclass(frozen=True)
class InnerWithTag:
    val: object = None
    extra: object = field(default_factory=dict)
    tag: str = "vip"


@dataclass(frozen=True)
class Record:
    key: str
    on: str
    owner: str
    country: object = "US"
    note: object = None
    amount: object = 100
    inner: object = None
    attrs: object = field(default_factory=dict)


class _FreshCtx:
    def __init__(self, rec: Record, outcome: str = "ok", rules: tuple[str, ...] = ("base",)):
        self.record = rec
        self.key = rec.key
        self.on = rec.on
        self.owner = rec.owner
        self.outcome = outcome
        self.rules = rules


class StrSubclassCompatibilityTests(unittest.TestCase):
    def test_facts_from_accepts_valid_str_subclasses_and_rejects_invalid_controls(self):
        rec = Record(
            key="R1",
            on="2027-03-01",
            owner="alice",
            country=Country.DE,
            note=CustomText("priority-note"),
            amount=500,
            inner=Inner(val=CustomText("ok"), extra={AttrKey.LICENSE: Country.DE}),
            attrs={
                AttrKey.LICENSE: CustomText("LIC-42"),
                AttrKey.TIER: Country.US,
                AttrKey.PADDED_KEY: "should-drop",
                AttrKey.NUL_KEY: "should-drop",
                "plain": "hello",
                "bad_empty": "",
                "bad_spaces": "   ",
                "bad_pad": " lead",
                "bad_nul": "a\0b",
                "bad_enum_pad": Country.PADDED,
                "bad_enum_empty": Country.EMPTY,
                "bad_enum_nul": Country.WITH_NUL,
            },
        )
        facts = facts_from(rec, exclude=frozenset({"key", "on", "owner"}))
        self.assertEqual(
            facts,
            {
                "country": Country.DE,
                "note": CustomText("priority-note"),
                "amount": 500,
                "inner.val": CustomText("ok"),
                "inner.extra.export_license": Country.DE,
                "attrs.export_license": CustomText("LIC-42"),
                "attrs.partner_tier": Country.US,
                "attrs.plain": "hello",
            },
        )
        # Unchanged control: valid plain text still works and invalid text is omitted
        for bad in ("bad_empty", "bad_spaces", "bad_pad", "bad_nul", "bad_enum_pad", "bad_enum_empty", "bad_enum_nul"):
            self.assertNotIn(f"attrs.{bad}", facts)
        self.assertNotIn("attrs. bad ", facts)

    def test_end_to_end_policy_decision_with_strenum_and_str_subclass_and_restart(self):
        day = "2027-03-01"
        rules = (
            Rule("base", "rec", "standard"),
            Rule("de-hold", "rec", "customs_hold", {"country": "DE"}, priority=10),
            Rule("licensed", "rec", "cleared", {"country": Country.DE, "attrs.export_license": CustomText("LIC-42")}, priority=20),
            Rule("high-val", "rec", "audit", {"amount": Range(low=1000)}, priority=5),
        )
        rec_licensed = Record(
            "R-LIC", day, "alice",
            country=Country.DE,
            amount=500,
            attrs={AttrKey.LICENSE: CustomText("LIC-42")},
        )
        rec_hold = Record("R-HOLD", day, "alice", country=Country.DE, amount=500, attrs={AttrKey.LICENSE: "NONE"})
        rec_review = Record("R-REVIEW", day, "alice", country=Country.DE, amount=500, attrs={})
        rec_plain = Record("R-PLAIN", day, "bob", country="US", amount=500, attrs={"export_license": "LIC-42"})

        # Sibling case: direct Case + decide() MUST match StrEnum and str subclass facts identically
        direct_case = Case("R-LIC", "rec", day, {"country": Country.DE, "attrs.export_license": CustomText("LIC-42"), "amount": 500})
        self.assertEqual(decide(direct_case, rules, day).outcome, "cleared")
        self.assertEqual(decide(direct_case, rules, day).rules, ("licensed",))

        def make_spec():
            return TeamSpec(
                kind="rec",
                record_type=Record,
                key_of=lambda r: r.key,
                date_of=lambda r: r.on,
                owner_of=lambda r: r.owner,
                set_owner=lambda r, o: replace(r, owner=o),
                exclude_fields=frozenset({"key", "on", "owner"}),
                output="out",
                steps={"out": lambda ctx: f"{ctx.outcome}:{ctx.record.country}:{ctx.record.attrs.get(AttrKey.LICENSE)}"},
            )

        with tempfile.TemporaryDirectory() as td:
            db_path = str(Path(td) / "compat.sqlite")
            with Adapter(db_path) as app:
                app.register(make_spec())
                app.load([rec_licensed, rec_hold, rec_review, rec_plain], rules, day)
                self.assertEqual(app.get("R-LIC").verdict.outcome, "cleared")
                self.assertEqual(app.get("R-HOLD").verdict.outcome, "customs_hold")
                self.assertEqual(app.get("R-REVIEW").verdict.outcome, "review")
                self.assertEqual(app.get("R-REVIEW").verdict.missing, ("attrs.export_license",))
                self.assertEqual(app.get("R-PLAIN").verdict.outcome, "standard")

                # Adding an unrelated rule MUST NOT cause phantom diffs on StrEnum records!
                unrelated = (*rules, Rule("zz-rule", "rec", "hold", {"country": "ZZ"}, priority=15))
                plan, _ = app.preview(unrelated)
                self.assertEqual(plan.changes, ())

                # Finishing R-LIC succeeds (no Stale mismatch between pre-JSON and post-JSON decide!)
                self.assertTrue(app.finish("R-LIC", 1).closed)

                # Policy change on R-HOLD while open
                new_rules = (*rules, Rule("de-override", "rec", "expedite", {"country": "DE"}, priority=12))
                plan2, rehearsed = app.preview(new_rules)
                self.assertEqual([(c.key, c.effect) for c in plan2.changes], [("R-HOLD", "repair"), ("R-REVIEW", "evidence")])
                self.assertEqual(rehearsed["R-HOLD"].value, "expedite:DE:NONE")
                app.approve(new_rules, plan2.token, by="ops")

            # Persisted restart keeps exact verdict and rejects stale version
            with Adapter(db_path) as reopened:
                reopened.register(make_spec())
                reopened.attach([rec_licensed, rec_hold, rec_review, rec_plain])
                self.assertTrue(reopened.get("R-LIC").closed)
                self.assertEqual(reopened.get("R-HOLD").verdict.outcome, "expedite")
                self.assertEqual(reopened.draft("R-HOLD").value, "expedite:DE:NONE")
                with self.assertRaises(Stale):
                    reopened.finish("R-HOLD", 1)


class CachedDraftVsFreshRenderTests(unittest.TestCase):
    def _assert_cached_matches_fresh(self, step_fn, r1: Record, r2: Record, *, expect_reuse: bool | None = None):
        with Adapter() as app:
            app.register(TeamSpec(
                kind="rec",
                record_type=Record,
                key_of=lambda r: r.key,
                date_of=lambda r: r.on,
                owner_of=lambda r: r.owner,
                set_owner=lambda r, o: replace(r, owner=o),
                exclude_fields=frozenset({"key", "on", "owner"}),
                output="out",
                steps={"out": step_fn},
            ))
            app.load([r1], [Rule("base", "rec", "ok")], "2027-03-01")
            try:
                d1 = app.draft("R1")
                v1 = ("ok", d1.value)
            except Exception as exc:
                v1 = ("err", type(exc))
            try:
                fresh1 = ("ok", step_fn(_FreshCtx(r1)))
            except Exception as exc:
                fresh1 = ("err", type(exc))
            self.assertEqual(v1[0], fresh1[0], f"r1 status mismatch: {v1} vs {fresh1}")
            if v1[0] == "ok":
                self.assertIs(type(v1[1]), type(fresh1[1]))
                self.assertEqual(v1[1], fresh1[1])

            app.revise(r2, app.get("R1").version)
            ran_r2 = None
            try:
                d2 = app.draft("R1")
                v2 = ("ok", d2.value)
                ran_r2 = d2.ran
            except Exception as exc:
                v2 = ("err", type(exc))
            try:
                fresh2 = ("ok", step_fn(_FreshCtx(r2)))
            except Exception as exc:
                fresh2 = ("err", type(exc))
            self.assertEqual(v2[0], fresh2[0], f"r2 status mismatch: {v2} vs {fresh2}")
            if v2[0] == "ok":
                self.assertIs(type(v2[1]), type(fresh2[1]))
                self.assertEqual(v2[1], fresh2[1])
            else:
                self.assertIs(v2[1], fresh2[1])
            if expect_reuse is True:
                self.assertEqual(ran_r2, (), "expected cached step reuse on unchanged control")
            elif expect_reuse is False and v2[0] == "ok":
                self.assertEqual(ran_r2, ("out",), "expected invalidation on changed read")

    def test_absent_appearing_and_changing_nested_fields(self):
        # Absent nested attr via getattr -> appears
        self._assert_cached_matches_fresh(
            lambda ctx: getattr(ctx.record.inner, "tag", "none"),
            Record("R1", "2027-03-01", "a", inner=Inner(1)),
            Record("R1", "2027-03-01", "a", inner=InnerWithTag(1, tag="vip")),
            expect_reuse=False,
        )
        # Absent nested attr via hasattr -> appears
        self._assert_cached_matches_fresh(
            lambda ctx: hasattr(ctx.record.inner, "tag"),
            Record("R1", "2027-03-01", "a", inner=Inner(1)),
            Record("R1", "2027-03-01", "a", inner=InnerWithTag(1, tag="vip")),
            expect_reuse=False,
        )
        # Present nested attr -> disappears
        self._assert_cached_matches_fresh(
            lambda ctx: getattr(ctx.record.inner, "tag", "none"),
            Record("R1", "2027-03-01", "a", inner=InnerWithTag(1, tag="vip")),
            Record("R1", "2027-03-01", "a", inner=Inner(1)),
            expect_reuse=False,
        )
        # Dataclass -> dict with same key name must NOT reuse attribute read!
        self._assert_cached_matches_fresh(
            lambda ctx: ctx.record.inner.val,
            Record("R1", "2027-03-01", "a", inner=Inner(val=1)),
            Record("R1", "2027-03-01", "a", inner={"val": 1}),
        )
        # Dict -> dataclass with same attr name must NOT reuse mapping lookup!
        self._assert_cached_matches_fresh(
            lambda ctx: ctx.record.inner["val"],
            Record("R1", "2027-03-01", "a", inner={"val": 1}),
            Record("R1", "2027-03-01", "a", inner=Inner(val=1)),
        )
        # Dataclass -> None when step only checks presence (`is None` / truthiness)
        self._assert_cached_matches_fresh(
            lambda ctx: "absent" if ctx.record.inner is None else "present",
            Record("R1", "2027-03-01", "a", inner=Inner(val=1)),
            Record("R1", "2027-03-01", "a", inner=None),
            expect_reuse=False,
        )
        # Whole nested dataclass equality check
        self._assert_cached_matches_fresh(
            lambda ctx: ctx.record.inner == Inner(val=1),
            Record("R1", "2027-03-01", "a", inner=Inner(val=1)),
            Record("R1", "2027-03-01", "a", inner=Inner(val=2)),
            expect_reuse=False,
        )
        # Unchanged control: editing unread sibling field reuses cached step!
        self._assert_cached_matches_fresh(
            lambda ctx: ctx.record.inner.val,
            Record("R1", "2027-03-01", "a", note="x", inner=Inner(val=1)),
            Record("R1", "2027-03-01", "a", note="y", inner=Inner(val=1)),
            expect_reuse=True,
        )

    def test_mapping_get_indexing_membership_bool_and_iteration(self):
        # .get absent -> None -> value -> absent
        self._assert_cached_matches_fresh(
            lambda ctx: repr(ctx.record.attrs.get("k", "ABSENT")),
            Record("R1", "2027-03-01", "a", attrs={}),
            Record("R1", "2027-03-01", "a", attrs={"k": None}),
            expect_reuse=False,
        )
        self._assert_cached_matches_fresh(
            lambda ctx: repr(ctx.record.attrs.get("k", "ABSENT")),
            Record("R1", "2027-03-01", "a", attrs={"k": None}),
            Record("R1", "2027-03-01", "a", attrs={}),
            expect_reuse=False,
        )
        # .get when mapping disappears (becomes None) must raise AttributeError, not reuse default!
        self._assert_cached_matches_fresh(
            lambda ctx: repr(ctx.record.attrs.get("k", "ABSENT")),
            Record("R1", "2027-03-01", "a", attrs={}),
            Record("R1", "2027-03-01", "a", attrs=None),
        )
        # Indexing with caught KeyError on absent key -> key appears
        def idx_with_fallback(ctx):
            try:
                return f"val:{ctx.record.attrs['k']}"
            except KeyError:
                return "missing"

        self._assert_cached_matches_fresh(
            idx_with_fallback,
            Record("R1", "2027-03-01", "a", attrs={}),
            Record("R1", "2027-03-01", "a", attrs={"k": "found"}),
            expect_reuse=False,
        )
        # Membership absent -> present (with None), and mapping -> None
        self._assert_cached_matches_fresh(
            lambda ctx: "k" in ctx.record.attrs,
            Record("R1", "2027-03-01", "a", attrs={}),
            Record("R1", "2027-03-01", "a", attrs={"k": None}),
            expect_reuse=False,
        )
        self._assert_cached_matches_fresh(
            lambda ctx: "k" in ctx.record.attrs,
            Record("R1", "2027-03-01", "a", attrs={}),
            Record("R1", "2027-03-01", "a", attrs=None),
        )
        # bool(empty mapping) matches False, and invalidates when non-empty
        self._assert_cached_matches_fresh(
            lambda ctx: "nonempty" if ctx.record.attrs else "empty",
            Record("R1", "2027-03-01", "a", attrs={}),
            Record("R1", "2027-03-01", "a", attrs={"x": 1}),
            expect_reuse=False,
        )
        # len and iteration over MappingProxyType
        self._assert_cached_matches_fresh(
            lambda ctx: (len(ctx.record.attrs), sorted(ctx.record.attrs.keys())),
            Record("R1", "2027-03-01", "a", attrs=MappingProxyType({"a": 1})),
            Record("R1", "2027-03-01", "a", attrs=MappingProxyType({"a": 1, "b": 2})),
            expect_reuse=False,
        )
        # Mapping presence (`is None`) and equality (`== {}`)
        self._assert_cached_matches_fresh(
            lambda ctx: "absent" if ctx.record.attrs is None else "present",
            Record("R1", "2027-03-01", "a", attrs={"a": 1}),
            Record("R1", "2027-03-01", "a", attrs=None),
            expect_reuse=False,
        )
        self._assert_cached_matches_fresh(
            lambda ctx: ctx.record.attrs == {"a": 1},
            Record("R1", "2027-03-01", "a", attrs={"a": 1}),
            Record("R1", "2027-03-01", "a", attrs={"a": 2}),
            expect_reuse=False,
        )
        # Unchanged control: editing an UNREAD mapping key (including nested) reuses cached step!
        self._assert_cached_matches_fresh(
            lambda ctx: ctx.record.attrs.get("a"),
            Record("R1", "2027-03-01", "a", attrs={"a": 1, "b": 2}),
            Record("R1", "2027-03-01", "a", attrs={"a": 1, "b": 999}),
            expect_reuse=True,
        )
        self._assert_cached_matches_fresh(
            lambda ctx: ctx.record.attrs["sub"]["a"],
            Record("R1", "2027-03-01", "a", attrs={"sub": {"a": 1, "b": 2}}),
            Record("R1", "2027-03-01", "a", attrs={"sub": {"a": 1, "b": 999}}),
            expect_reuse=True,
        )

    def test_type_changing_python_equal_values_invalidate_everywhere(self):
        # Top-level scalar: 1 -> True, 1 -> 1.0, "DE" -> Country.DE
        for old_v, new_v in ((1, True), (0, False), (1, 1.0), ("DE", Country.DE), (Country.DE, "DE")):
            with self.subTest(old_v=old_v, new_v=new_v):
                self._assert_cached_matches_fresh(
                    lambda ctx: f"{type(ctx.record.note).__name__}:{ctx.record.note}",
                    Record("R1", "2027-03-01", "a", note=old_v),
                    Record("R1", "2027-03-01", "a", note=new_v),
                    expect_reuse=False,
                )
        # Inside tuple: (1,) -> (True,), (1,) -> (1.0,), ("DE",) -> (Country.DE,)
        for old_t, new_t in (((1,), (True,)), ((1,), (1.0,)), (("DE",), (Country.DE,))):
            with self.subTest(old_t=old_t, new_t=new_t):
                self._assert_cached_matches_fresh(
                    lambda ctx: f"{type(ctx.record.note[0]).__name__}:{ctx.record.note[0]}",
                    Record("R1", "2027-03-01", "a", note=old_t),
                    Record("R1", "2027-03-01", "a", note=new_t),
                    expect_reuse=False,
                )
        # Inside nested dataclass inside tuple: (Inner(1),) -> (Inner(True),)
        self._assert_cached_matches_fresh(
            lambda ctx: f"{type(ctx.record.note[0].val).__name__}:{ctx.record.note[0].val}",
            Record("R1", "2027-03-01", "a", note=(Inner(1),)),
            Record("R1", "2027-03-01", "a", note=(Inner(True),)),
            expect_reuse=False,
        )
        # Inside mapping value (both direct and nested): {"k": 1} -> {"k": True}, {"sub": {"a": 1}} -> {"sub": {"a": 1.0}}
        self._assert_cached_matches_fresh(
            lambda ctx: f"{type(ctx.record.attrs['k']).__name__}:{ctx.record.attrs['k']}",
            Record("R1", "2027-03-01", "a", attrs={"k": 1}),
            Record("R1", "2027-03-01", "a", attrs={"k": True}),
            expect_reuse=False,
        )
        self._assert_cached_matches_fresh(
            lambda ctx: f"{type(ctx.record.attrs['sub']['a']).__name__}:{ctx.record.attrs['sub']['a']}",
            Record("R1", "2027-03-01", "a", attrs={"sub": {"a": 1}}),
            Record("R1", "2027-03-01", "a", attrs={"sub": {"a": 1.0}}),
            expect_reuse=False,
        )
        # Inside frozenset: frozenset({1}) -> frozenset({True})
        self._assert_cached_matches_fresh(
            lambda ctx: sorted((type(x).__name__, str(x)) for x in ctx.record.note),
            Record("R1", "2027-03-01", "a", note=frozenset({1})),
            Record("R1", "2027-03-01", "a", note=frozenset({True})),
            expect_reuse=False,
        )
        # Mapping iteration over {1: "x"} -> {True: "x"} (Python-equal key with different type!)
        self._assert_cached_matches_fresh(
            lambda ctx: [(type(k).__name__, k, v) for k, v in ctx.record.attrs.items()],
            Record("R1", "2027-03-01", "a", attrs={1: "x"}),
            Record("R1", "2027-03-01", "a", attrs={True: "x"}),
            expect_reuse=False,
        )


class ErgonomicBindingAndFrozenFastPathTests(unittest.TestCase):
    def test_bind_for_dataclass_auto_excludes_meta_fields_and_transfers_owner(self):
        day = "2027-03-01"
        rules = (
            Rule("base", "rec", "standard"),
            Rule("high", "rec", "escalate", {"amount": Range(low=500)}, priority=10),
        )
        r1 = Record("R1", day, "alice", country="DE", amount=250)
        with Adapter() as app:
            bound = app.bind(
                "rec",
                Record,
                key="key",
                on="on",
                owner="owner",
                steps={
                    "part": lambda ctx: ctx.record.amount * 2,
                    "summary": lambda ctx: f"{ctx.outcome}:{ctx.owner}:{ctx.step('part')}",
                },
            )
            self.assertIs(bound, app)
            app.load([r1], rules, day)
            # key/on/owner fields must be auto-excluded from Case facts
            stored_facts = app.get("R1").case.facts
            for meta_key in ("key", "on", "owner"):
                self.assertNotIn(meta_key, stored_facts)
            self.assertEqual(stored_facts["amount"], 250)
            self.assertEqual(app.draft("R1").value, "standard:alice:500")

            # transfer() updates owner via auto-generated dataclasses.replace
            p2 = app.transfer("R1", 1, "bob")
            self.assertEqual(p2.case.owner, "bob")
            d2 = app.draft("R1")
            self.assertEqual(d2.value, "standard:bob:500")
            self.assertEqual(d2.reused, ("part",))
            self.assertEqual(d2.ran, ("summary",))

            # Policy cutover reuses upstream `part` while updating `summary`
            new_rules = (*rules, Rule("de", "rec", "customs", {"country": "DE"}, priority=5))
            plan, rehearsed = app.preview(new_rules)
            self.assertEqual(len(plan.changes), 1)
            self.assertEqual(rehearsed["R1"].value, "customs:bob:500")
            self.assertEqual(rehearsed["R1"].reused, ("part",))
            app.approve(new_rules, plan.token, by="ops")
            d3 = app.draft("R1")
            self.assertEqual(d3.value, "customs:bob:500")
            self.assertEqual(d3.reused, ("part",))

    def test_frozen_fast_path_respects_dynamic_property_and_non_frozen_records(self):
        @dataclass(frozen=True)
        class DynPropRecord:
            key: str
            on: str
            owner: str
            bag: dict

            @property
            def dyn_tag(self) -> str:
                return self.bag.get("tag", "none")

        bag = {"tag": "v1"}
        rec = DynPropRecord("D1", "2027-03-01", "alice", bag)
        with Adapter() as app:
            app.bind("dyn", DynPropRecord, key="key", on="on", owner="owner", steps={"out": lambda ctx: ctx.record.dyn_tag})
            app.load([rec], [Rule("base", "dyn", "ok")], "2027-03-01")
            self.assertEqual(app.draft("D1").value, "v1")
            # Even if underlying bag mutates between drafts, non-field @property is not skipped!
            bag["tag"] = "v2"
            d2 = app.draft("D1")
            self.assertEqual(d2.value, "v2")
            self.assertEqual(d2.ran, ("out",))


if __name__ == "__main__":
    unittest.main()

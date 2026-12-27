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

    def test_audit_regressions_collisions_escaping_views_dict_order_attachments_transfers_and_enums(self):
        day = "2026-12-26"
        base = [Rule("base", "job", "ok")]

        @dataclass(frozen=True)
        class Meta:
            owner: str

        @dataclass(frozen=True)
        class StepField:
            value: str = "note"

        @dataclass(frozen=True)
        class JobRow:
            key: str = "K"
            day: str = "2026-12-26"
            owner: str = "alice"
            meta: Meta = Meta("A")
            step: StepField = StepField()
            val: int = 1

        row = JobRow()

        # 1. No seen-key collision between ctx.owner ("meta","owner") and ctx.record.meta.owner,
        #    or between ctx.record.step.value and ctx.step("value").
        with Adapter() as a:
            a.bind("job", JobRow, key="key", on="day", owner="owner", steps={"out": lambda c: (c.owner, c.record.meta.owner)})
            a.load([row], base, day)
            self.assertEqual(a.draft("K").value, ("alice", "A"))
            a.revise(replace(row, meta=Meta("B")), 1)
            self.assertEqual(a.draft("K").value, ("alice", "B"))

        with Adapter() as a:
            a.bind("job", JobRow, key="key", on="day", owner="owner", steps={
                "value": lambda c: c.record.val,
                "out": lambda c: (c.record.step.value, c.step("value")),
            })
            a.load([row], base, day)
            self.assertEqual(a.draft("K").value, ("note", 1))
            a.revise(replace(row, val=2), 1)
            self.assertEqual(a.draft("K").value, ("note", 2))

        # 2. Escaping tracked views (direct or nested) are rejected explicitly rather than cached stale.
        for bad_steps in (
            {"m": lambda c: c.record.meta, "out": lambda c: c.step("m").owner},
            {"row": lambda c: c.record, "out": lambda c: c.step("row").val},
            {"m": lambda c: (c.record.meta,), "out": lambda c: c.step("m")[0].owner},
        ):
            with Adapter() as a:
                a.bind("job", JobRow, key="key", on="day", owner="owner", steps=bad_steps)
                a.load([row], base, day)
                with self.assertRaises(TypeError):
                    a.draft("K")

        # 3. Reordered dict step results invalidate downstream steps that iterate keys.
        with Adapter() as a:
            a.bind("job", JobRow, key="key", on="day", owner="owner", steps={
                "m": lambda c: dict.fromkeys("ab" if c.record.val == 1 else "ba"),
                "out": lambda c: "".join(c.step("m")),
            })
            a.load([row], base, day)
            self.assertEqual(a.draft("K").value, "ab")
            a.revise(replace(row, val=2), 1)
            self.assertEqual(a.draft("K").value, "ba")

        # 4. Failed reload does not corrupt local attachments; cross-worker revise raises Stale until re-attached.
        with Adapter() as a:
            a.bind("job", JobRow, key="key", on="day", owner="owner", steps={"out": lambda c: c.record.val})
            a.load([row], base, day)
            with self.assertRaises(ValueError):
                a.load([replace(row, val=2)], base, day)
            self.assertEqual(a.draft("K").value, 1)

        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "shared.sqlite")
            steps = {"out": lambda c: (c.outcome, c.record.val)}
            with Adapter(db) as a, Adapter(db) as b:
                a.bind("job", JobRow, key="key", on="day", owner="owner", steps=steps).load([row], base, day)
                b.bind("job", JobRow, key="key", on="day", owner="owner", steps=steps).attach([row])
                revised = replace(row, val=2)
                b.revise(revised, 1)
                rules = [*base, Rule("large", "job", "large", {"val": Range(low=2)}, priority=5)]
                with self.assertRaises(Stale):
                    a.preview(rules)
                with self.assertRaises(Stale):
                    a.draft("K")
                a.attach([revised])
                plan, rehearsed = a.preview(rules)
                self.assertEqual(rehearsed["K"].value, ("large", 2))
                a.approve(rules, plan.token, by="ops")
                self.assertEqual(a.draft("K").value, ("large", 2))

        # 5. Transfer atomicity, derived-from-owner facts, setter failures, misspelled owner, and duplicate bindings.
        with Adapter() as a:
            with self.assertRaises(ValueError):
                a.bind("job", JobRow, key="key", on="day", owner="owenr", steps={"out": lambda c: c.owner})

        with Adapter() as a:
            a.bind("job", JobRow, key="key", on="day", owner=lambda r: r.owner, steps={"out": lambda c: c.owner})
            a.load([row], base, day)
            with self.assertRaises(ValueError):
                a.transfer("K", 1, "bob")
            self.assertEqual(a.get("K").case.owner, "alice")

        with Adapter() as a:
            def fail_set(r, _owner):
                raise ValueError("no transfer")

            a.bind("job", JobRow, key="key", on="day", owner="owner", set_owner=fail_set, steps={"out": lambda c: c.record.owner})
            a.load([row], base, day)
            with self.assertRaises(ValueError):
                a.transfer("K", 1, "bob")
            self.assertEqual(a.get("K").case.owner, "alice")
            self.assertEqual(a.get("K").version, 1)

        with Adapter() as a:
            a.bind(
                "job", JobRow, key="key", on="day", owner="owner",
                derived=lambda r: {"team": r.owner},
                steps={"out": lambda c: (c.record.owner, c.outcome)},
            )
            a.load([row], [*base, Rule("alice", "job", "alice-only", {"team": "alice"}, priority=2)], day)
            self.assertEqual(a.draft("K").value, ("alice", "alice-only"))
            a.transfer("K", 1, "bob")
            self.assertEqual(a.get("K").verdict.outcome, "ok")
            self.assertEqual(a.draft("K").value, ("bob", "ok"))

        with Adapter() as a:
            a.bind("job", JobRow, key="key", on="day", owner="owner", steps={"out": lambda c: c.record.val})
            with self.assertRaises(ValueError):
                a.bind("job", JobRow, key="key", on="day", owner="owner", steps={"out": lambda c: "dup"})

        # 6. (str, Enum) numeric shape consistency, StrEnum outcome canonicalization, and dotted-path conflict rejection.
        class StrOnlyEnum(str, enum.Enum):
            VALUE = "val"

        self.assertEqual(facts_from({"sub": {StrOnlyEnum.VALUE: 2}}), {"sub.val": 2})
        with self.assertRaises(ValueError):
            facts_from({"a": {"b": 1}, "a.b": 2})

        with Ledger() as db:
            c1 = Case("K", "job", day, {"StrOnlyEnum.VALUE": 2})
            db.load([c1], base, day)
            r_num = [*base, Rule("high", "job", "high", {StrOnlyEnum.VALUE: Range(low=2)}, priority=1)]
            p = db.preview(r_num)
            self.assertEqual(p.candidates, 1)
            db.approve(r_num, p.token, by="ops")
            self.assertEqual(db.get("K").verdict, decide(c1, db.rules(), day))
            self.assertEqual(db.get("K").verdict.outcome, "review")

        with Ledger() as db:
            c2 = Case("K", "job", day, {StrOnlyEnum.VALUE: 2})
            db.load([c2], base, day)
            r_num = [*base, Rule("high", "job", "high", {"StrOnlyEnum.VALUE": Range(low=2)}, priority=1)]
            p = db.preview(r_num)
            self.assertEqual(p.candidates, 1)
            db.approve(r_num, p.token, by="ops")
            self.assertEqual(db.get("K").verdict, decide(c2, db.rules(), day))
            self.assertEqual(db.get("K").verdict.outcome, "review")

        class Status(enum.StrEnum):
            OK = "ok"

        with Adapter() as a:
            a.bind("job", JobRow, key="key", on="day", owner="owner", steps={"out": lambda c: type(c.outcome).__name__})
            a.load([row], base, day)
            rules = [Rule("other", "job", Status.OK)]
            plan, rehearsed = a.preview(rules)
            a.approve(rules, plan.token, by="ops")
            self.assertEqual(rehearsed["K"].value, "str")
            self.assertEqual(a.draft("K").value, "str")

    def test_recheck_blockers_unprojected_tuples_transfer_guards_replace_namedtuple_and_custom_str_eq(self):
        from collections import OrderedDict
        from typing import NamedTuple

        day = "2026-12-26"
        base = [Rule("base", "job", "ok")]

        @dataclass(frozen=True)
        class Meta:
            note: str = "A"

        @dataclass(frozen=True)
        class Row:
            key: str = "K"
            day: str = "2026-12-26"
            owner: str = "alice"
            val: int = 1
            parcels: tuple = ("old",)
            meta: object = Meta()

        row = Row()
        derived = lambda r: {"team": r.owner}

        # 1. Cross-worker revise on unprojected tuple raises Stale on Worker A's preview/draft/transfer!
        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "unproj.sqlite")
            steps = {"out": lambda c: (c.outcome, c.record.parcels, c.record.val)}
            with Adapter(db) as a, Adapter(db) as b:
                a.bind("job", Row, key="key", on="day", owner="owner", steps=steps).load([row], base, day)
                b.bind("job", Row, key="key", on="day", owner="owner", steps=steps).attach([row])
                updated = replace(row, parcels=("new",))
                b.revise(updated, 1)
                with self.assertRaises(Stale):
                    a.preview([Rule("two", "job", "go")])
                with self.assertRaises(Stale):
                    a.draft("K")
                with self.assertRaises(Stale):
                    a.transfer("K", a.get("K").version, "bob")
                a.attach([updated])
                self.assertEqual(a.draft("K").value, ("ok", ("new",), 1))

        # 2. Transfer guards: stale attachment blocked, unattached worker blocked, key-mutating setter blocked!
        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "xfer.sqlite")
            steps = {"out": lambda c: (c.outcome, c.record.val)}
            with Adapter(db) as a, Adapter(db) as b:
                a.bind("job", Row, key="key", on="day", owner="owner", derived=derived, steps=steps).load(
                    [row], [*base, Rule("hold", "job", "review", {"val": Range(low=2)}, priority=2)], day
                )
                b.bind("job", Row, key="key", on="day", owner="owner", derived=derived, steps=steps).attach([row])
                b.revise(replace(row, val=2), 1)
                cur = a.get("K")
                with self.assertRaises(Stale):
                    a.transfer("K", cur.version, "bob")
                self.assertEqual(a.get("K").verdict.outcome, "review")

        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "unattached.sqlite")
            with Adapter(db) as a, Adapter(db) as b:
                a.bind("job", Row, key="key", on="day", owner="owner", derived=derived, steps={"out": lambda c: c.outcome}).load(
                    [row], [*base, Rule("alice", "job", "alice-only", {"team": "alice"}, priority=2)], day
                )
                b.bind("job", Row, key="key", on="day", owner="owner", derived=derived, steps={"out": lambda c: c.outcome})
                with self.assertRaises(KeyError):
                    b.transfer("K", 1, "bob")

        with Adapter() as a:
            a.bind(
                "job", Row, key="key", on="day", owner="owner", derived=derived,
                set_owner=lambda r, v: replace(r, owner=v, key="L"),
                steps={"out": lambda c: c.record.val},
            ).load([row, replace(row, key="L", val=50)], base, day)
            with self.assertRaises(ValueError):
                a.transfer("K", 1, "bob")
            self.assertEqual(a.get("L").case.facts["val"], 50)

        # 3. replace_existing atomicity, derived signature invalidation, and cross-type cleanup!
        with Adapter() as a:
            a.bind("job", Row, key="key", on="day", owner="owner", derived=lambda r: {"tier": "first"}, steps={"out": lambda c: c.outcome}).load(
                [row], [*base, Rule("hold", "job", "review", {"tier": "second"}, priority=1)], day
            )
            a.bind("job", Row, key="key", on="day", owner="owner", derived=lambda r: {"tier": "second"}, steps={"out": lambda c: c.outcome}, replace_existing=True)
            with self.assertRaises(KeyError):
                a.draft("K")
            a.attach([row])
            with self.assertRaises(Stale):
                a.draft("K")

        @dataclass(frozen=True)
        class Other(Row):
            extra: str = "X"

        with Adapter() as a:
            a.bind("job", Row, key="key", on="day", owner="owner", steps={"out": lambda c: c.record.val}).load([row], base, day)
            a.bind("job", Other, key="key", on="day", owner="owner", steps={"out": lambda c: c.record.extra}, replace_existing=True)
            with self.assertRaises(KeyError):
                a.draft("K")
            with self.assertRaises(KeyError):
                a.add(replace(row, key="J"))

        with Adapter() as a:
            a.bind("job", Row, key="key", on="day", owner="owner", steps={"out": lambda c: c.record.val}).load([row], base, day)
            with self.assertRaises(ValueError):
                a.bind("job", Row, key="key", on="day", owner="owner", derived=derived, steps={"out": None}, replace_existing=True)
            self.assertNotIn("team", a.revise(row, 1).case.facts)

        # 4. NamedTuple escaping proxy, NamedTuple ordered/typed equality, dict_keys order, and signed zero (-0.0)!
        class Box(NamedTuple):
            entry: object

        for bad_row, steps in (
            (row, {"m": lambda c: Box(c.record.meta), "out": lambda c: c.step("m").entry.note}),
            (replace(row, meta={"note": "A"}), {"m": lambda c: Box(c.record.meta), "out": lambda c: c.step("m").entry["note"]}),
        ):
            with Adapter() as a:
                a.bind("job", Row, key="key", on="day", owner="owner", steps=steps).load([bad_row], base, day)
                with self.assertRaises(TypeError):
                    a.draft("K")

        for steps, exp1, exp2 in (
            ({"m": lambda c: Box(dict.fromkeys("ab" if c.record.val == 1 else "ba")), "out": lambda c: "".join(c.step("m").entry)}, "ab", "ba"),
            ({"m": lambda c: Box(OrderedDict.fromkeys("ab" if c.record.val == 1 else "ba")), "out": lambda c: "".join(c.step("m").entry)}, "ab", "ba"),
            ({"m": lambda c: Box(1 if c.record.val == 1 else True), "out": lambda c: type(c.step("m").entry).__name__}, "int", "bool"),
            ({"m": lambda c: dict.fromkeys("ab" if c.record.val == 1 else "ba").keys(), "out": lambda c: "".join(c.step("m"))}, "ab", "ba"),
            ({"m": lambda c: 0.0 if c.record.val == 1 else -0.0, "out": lambda c: str(c.step("m"))}, "0.0", "-0.0"),
        ):
            with Adapter() as a:
                a.bind("job", Row, key="key", on="day", owner="owner", steps=steps).load([row], base, day)
                self.assertEqual(a.draft("K").value, exp1)
                a.revise(replace(row, val=2), 1)
                self.assertEqual(a.draft("K").value, exp2)

        # 5. Case-insensitive str subclass follows exact underlying text semantics; derived conflicts raise ValueError!
        class CaseInsensitive(str):
            def __eq__(self, other):
                return self.lower() == str(other).lower()

            def __ne__(self, other):
                return not self.__eq__(other)

            def __hash__(self):
                return hash(self.lower())

        with Ledger() as db:
            rules = [*base, Rule("special", "job", "special", {"code": "abc"}, priority=1)]
            db.load([Case("K", "job", day, {"code": CaseInsensitive("ABC")})], rules, day)
            p = db.get("K")
            self.assertEqual(p.verdict, decide(p.case, db.rules(), day))
            self.assertEqual(p.verdict.outcome, "ok")

        with self.assertRaises(ValueError):
            facts_from({"a": {"b": 1}}, derived={"a.b": 2})

        # 6. Final cross-check probes: replace_existing drops stale pins, attach rejects absent keys,
        #    and fail-closed _strict_eq catches Token case change, Decimal scale, dict_keys.mapping, and tz datetime!
        from datetime import datetime
        from decimal import Decimal

        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "rebind.sqlite")
            steps = {"out": lambda c: (c.outcome, c.record.parcels)}
            with Adapter(db) as a, Adapter(db) as b:
                a.bind("job", Row, key="key", on="day", owner="owner", steps=steps).load([row], base, day)
                b.bind("job", Row, key="key", on="day", owner="owner", steps=steps).attach([row])
                b.revise(replace(row, parcels=("new",)), 1)
                a.bind("job", Row, key="key", on="day", owner="owner", steps=steps, replace_existing=True)
                with self.assertRaises(KeyError):
                    a.draft("K")
                with self.assertRaises(KeyError):
                    a.preview([Rule("two", "job", "go")])

        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "absent.sqlite")
            with Adapter(db) as a, Adapter(db) as b:
                a.bind("job", Row, key="key", on="day", owner="owner", steps={"out": lambda c: c.record.parcels}).load([], base, day)
                b.bind("job", Row, key="key", on="day", owner="owner", steps={"out": lambda c: c.record.parcels})
                with self.assertRaises(KeyError):
                    b.attach([row])

        for steps, exp1, exp2 in (
            ({"m": lambda c: CaseInsensitive("ABC" if c.record.val == 1 else "abc"), "out": lambda c: str(c.step("m"))}, "ABC", "abc"),
            ({"m": lambda c: Decimal("1.00" if c.record.val == 1 else "1.0"), "out": lambda c: str(c.step("m"))}, "1.00", "1.0"),
            ({"m": lambda c: {"price": c.record.val}.keys(), "out": lambda c: c.step("m").mapping["price"]}, 1, 2),
            (
                {
                    "m": lambda c: datetime.fromisoformat("2026-12-26T23:00:00-06:00" if c.record.val == 1 else "2026-12-27T05:00:00+00:00"),
                    "out": lambda c: c.step("m").date().isoformat(),
                },
                "2026-12-26",
                "2026-12-27",
            ),
        ):
            with Adapter() as a:
                a.bind("job", Row, key="key", on="day", owner="owner", steps=steps).load([row], base, day)
                self.assertEqual(a.draft("K").value, exp1)
                a.revise(replace(row, val=2), 1)
                self.assertEqual(a.draft("K").value, exp2)

        with Adapter() as a:
            a.bind("job", Row, key="key", on="day", owner="owner", steps={"out": lambda c: str(c.record.meta.note)}).load(
                [replace(row, meta=Meta(CaseInsensitive("ABC")))], base, day
            )
            self.assertEqual(a.draft("K").value, "ABC")
            a.revise(replace(row, meta=Meta(CaseInsensitive("abc"))), 1)
            self.assertEqual(a.draft("K").value, "abc")


if __name__ == "__main__":
    unittest.main()

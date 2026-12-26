from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
import unittest

from examples import rehearse
from reissue import Case, Ledger
from reissue.sources import load_rules


class Rehearsal(unittest.TestCase):
    def test_support_drafts(self):
        output = StringIO()
        with redirect_stdout(output):
            rehearse.run()
        text = output.getvalue()
        self.assertIn("ORD-7 before  credit-desk", text)
        self.assertIn("ORD-7 preview  refund-desk", text)
        self.assertIn("ORD-7 after approval  refund-desk", text)
        self.assertIn("TBD-2 preview  Held for review. Missing origin.", text)
        self.assertIn("TBD-2 after approval  Held for review. Missing origin.", text)
        self.assertIn("JFK-5 unchanged  We can offer you $218.40 in travel credit", text)
        self.assertIn("We can refund $193.40 to your original payment method.", text)

    def test_waiver_and_fare_edit_reuse_different_steps(self):
        flow = rehearse.workflow()
        facts = {"origin": "ORD", "paid_cents": "34120", "used_cents": "12280"}
        ticket = Case("ORD-7", "cancellation", rehearse.DAY, facts)
        db = self.enterContext(Ledger())
        db.load([ticket], load_rules(rehearse.HERE / "before.md"), ticket.on)
        original = db.get(ticket.key)
        credit = flow.draft(original)
        self.assertEqual(credit.values["balance"], "21840")
        self.assertIn("$218.40 in travel credit", credit.value)

        rules = load_rules(rehearse.HERE / "storm.md")
        plan = db.preview(rules)
        preview = flow.preview(original, plan.changes[0])
        self.assertEqual(preview.reused, ("balance",))
        self.assertCountEqual(preview.ran, ("destination", "message"))
        self.assertEqual(preview.values["destination"], "refund-desk")
        self.assertIn("refund $218.40", preview.value)

        db.approve(rules, plan.token, by="operations")
        approved = db.get(ticket.key)
        self.assertEqual(flow.draft(approved), preview)
        correction = replace(ticket, facts={**facts, "used_cents": "14780"})
        updated = flow.draft(db.revise(correction, approved.version))
        self.assertEqual(updated.reused, ("destination",))
        self.assertCountEqual(updated.ran, ("balance", "message"))
        self.assertEqual(updated.values["balance"], "19340")
        self.assertIn("refund $193.40", updated.value)

    def test_missing_origin_prevents_even_an_invalid_balance_from_running(self):
        db = self.enterContext(Ledger())
        ticket = Case("TBD-2", "cancellation", rehearse.DAY, {"paid_cents": "bad"})
        db.load([ticket], load_rules(rehearse.HERE / "before.md"), ticket.on)
        flow = rehearse.workflow()
        rules = load_rules(rehearse.HERE / "storm.md")
        plan = db.preview(rules)
        preview = flow.preview(db.get(ticket.key), plan.changes[0])
        db.approve(rules, plan.token, by="operations")
        held = db.get(ticket.key)
        for draft in (preview, flow.draft(held)):
            self.assertIsNone(draft.value)
            self.assertEqual(draft.ran, ())
            self.assertEqual(draft.values, {})
        # Supplying an origin makes the bad balance observable again.
        known = replace(ticket, facts={**ticket.facts, "origin": "ORD"})
        with self.assertRaisesRegex(ValueError, "whole, nonnegative cents"):
            flow.draft(db.revise(known, held.version))

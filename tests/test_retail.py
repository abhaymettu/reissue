from contextlib import redirect_stdout
from io import StringIO
import unittest

from examples import retail
from reissue import Case, Ledger, NeedsReview, Stale


class Retail(unittest.TestCase):
    def test_return_slips(self):
        output = StringIO()
        with redirect_stdout(output):
            retail.run()
        text = output.getvalue()
        self.assertIn("WEB-1 approved  Bring your scarf to the returns counter to exchange it", text)
        self.assertIn("TBD-4  Held for review. Missing channel.", text)
        self.assertIn("WEB-1 restored  Bring your scarf to the returns counter for store credit.", text)
        self.assertIn("WEB-2 completed  exchange", text)
        self.assertIn("SHOP-3 unchanged", text)

    def test_only_a_decisive_missing_channel_blocks_the_slip(self):
        controls = (
            Case("early", "return", "2026-11-30", {"item": "scarf", "channel": "web"}),
            Case("late", "return", "2026-12-25", {"item": "hat", "channel": "web"}),
            Case("other", "return", "2026-12-10", {"item": "coat"}),
        )
        db = self.enterContext(Ledger())
        db.load(retail.RETURNS + controls, retail.RULES, "2026-12-31")
        before = db.pending()
        plan = db.preview(db.rules(), today="2027-01-01")
        changes = {c.key: c for c in plan.changes}
        self.assertEqual(set(changes), {"WEB-1", "WEB-2", "TBD-4"})
        slip = retail.workflow().preview(db.get("TBD-4"), changes["TBD-4"])
        self.assertIsNone(slip.value)
        self.assertEqual(slip.ran, ())
        self.assertEqual(db.pending(), before)
        db.approve(db.rules(), plan.token, today="2027-01-01", by="manager")
        with self.assertRaises(NeedsReview):
            db.finish("TBD-4", db.get("TBD-4").version)

    def test_expiry_retracts_only_unfinished_exchanges(self):
        db = self.enterContext(Ledger())
        db.load(retail.RETURNS, retail.RULES, "2027-01-07")
        rules = db.rules()
        pending = db.get("WEB-1")
        completed = db.finish("WEB-2", db.get("WEB-2").version)
        store = db.get("SHOP-3")
        self.assertEqual(pending.verdict.outcome, "exchange")
        self.assertEqual(completed.verdict.outcome, "exchange")

        plan = db.preview(rules, today="2027-01-08")
        self.assertCountEqual([c.key for c in plan.changes], ["WEB-1", "TBD-4"])
        db.approve(rules, plan.token, today="2027-01-08", by="manager")
        self.assertEqual(db.rules(), rules)
        self.assertEqual(db.get("WEB-2"), completed)
        self.assertEqual(db.get("SHOP-3"), store)
        for key in ("WEB-1", "TBD-4"):
            self.assertEqual(db.get(key).verdict.outcome, "credit")
        with self.assertRaises(Stale):
            db.finish("WEB-1", pending.version)

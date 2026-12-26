from contextlib import redirect_stdout
import io
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from examples import handoff
from reissue import Case, Ledger, Rule


@unittest.skipUnless(shutil.which("node"), "the handoff example requires Node.js")
class Handoff(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.path = Path(folder) / "two desks.sqlite"

    def test_policy_repair_crosses_processes_and_keeps_the_balance(self):
        output = io.StringIO()
        with redirect_stdout(output):
            handoff.run(self.path)
        self.assertIn("Blocked stale T41", output.getvalue())
        self.assertIn("Node.js recorded a simulated refund of $218.40", output.getvalue())

        with Ledger(self.path) as db:
            history = db.history("T41")
            self.assertEqual([entry["event"] for entry in history],
                             ["initial", "repair", "transfer", "finished"])
            self.assertEqual(history[0]["verdict"]["outcome"], "credit")
            self.assertEqual(history[1]["reviewer"], "operations")
            done = db.get("T41")
            self.assertTrue(done.closed)
            self.assertEqual(done.case.owner, "refund-desk")
            self.assertEqual(done.case.facts["unused_cents"], "21840")
            self.assertEqual(done.verdict.outcome, "refund")
            held, = db.pending()
            self.assertEqual(held.case.key, "T42")
            self.assertEqual(held.verdict.missing, ("origin",))

    def submit(self, proposal, status):
        result = subprocess.run(
            ["node", handoff.HERE / "desk.mjs", sys.executable, self.path,
             proposal.case.key, str(proposal.version)],
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, status, result.stderr)
        if status:
            self.assertEqual(result.stdout, "")
            self.assertTrue(result.stderr)
        return result.stdout

    def test_desk_rejects_stale_and_unusable_assignments(self):
        with Ledger(self.path) as db:
            ticket = Case("A", "cancellation", handoff.DAY, {"unused_cents": "45"})
            db.load([ticket], [Rule("rule", ticket.kind, "refund")], handoff.DAY)
            old = db.get(ticket.key)
            self.submit(old, 3)  # wrong owner
            assigned = db.transfer(ticket.key, old.version, "refund-desk")
            self.submit(old, 3)  # superseded version
            missing = db.add(Case("B", ticket.kind, ticket.on, {}, "refund-desk"))
            review = db.add(Case("C", "delay", ticket.on, ticket.facts, "refund-desk"))
            self.submit(missing, 4)
            self.submit(review, 4)
            self.assertIn("$0.45", self.submit(assigned, 0))
            self.submit(assigned, 3)  # duplicate delivery
            self.assertEqual(db.pending(), (missing, review))

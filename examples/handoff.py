"""Run a local cancellation desk and hand one repaired draft to Node.js."""

from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from reissue import Case, Ledger, NeedsReview, Stale
from reissue.sources import load_rules

HERE = Path(__file__).resolve().parent
DAY = "2026-12-26"


def run(path):
    # The airline calculates the unused value once, before consulting policy.
    paid_cents, used_cents = 34120, 12280
    balance = paid_cents - used_cents
    cases = [
        Case("T41", "cancellation", DAY,
             {"origin": "ORD", "unused_cents": str(balance)}, "reservations"),
        Case("T42", "cancellation", DAY, {}, "reservations"),
    ]
    with Ledger(path) as db:
        db.load(cases, load_rules(HERE / "before.md"), DAY)
        draft = db.get("T41")
        amount = f"${balance // 100}.{balance % 100:02d}"
        print(f"Python drafted a {amount} {draft.verdict.outcome} for T41 v{draft.version}.")

        storm = load_rules(HERE / "storm.md")
        preview = db.preview(storm)
        for change in preview.changes:
            print(f"Preview {change.key}  {change.before.outcome} -> {change.after.outcome}")
        db.approve(storm, preview.token, by="operations")
        print(f"Operations approved policy revision {db.revision}.")

        # The original job wakes up with its original version.
        try:
            db.finish("T41", draft.version)
        except Stale:
            print(f"Blocked stale T41 v{draft.version}.")
        else:
            raise RuntimeError("The old draft slipped through.")

        unknown = db.get("T42")
        try:
            db.finish("T42", unknown.version)
        except NeedsReview:
            print(f"T42 stays open for review. Missing {', '.join(unknown.verdict.missing)}.")
        else:
            raise RuntimeError("The incomplete ticket slipped through.")

        repaired = db.get("T41")
        job = db.transfer("T41", repaired.version, "refund-desk")
        print(f"Transferred T41 v{job.version} to {job.case.owner}.")

    # The new worker gets a reference, never a copy of the draft or its amount.
    receipt = subprocess.run(
        ["node", HERE / "desk.mjs", sys.executable, path, job.case.key, str(job.version)],
        check=True, text=True, stdout=subprocess.PIPE,
    )
    print(receipt.stdout, end="")


if __name__ == "__main__":
    if not shutil.which("node"):
        sys.exit("This two-client example requires Node.js on PATH.")
    with TemporaryDirectory() as directory:
        run(Path(directory) / "tickets.sqlite")

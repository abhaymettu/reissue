import io
import json
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from tempfile import TemporaryDirectory

from reissue.cli import main


class Commands(unittest.TestCase):
    def setUp(self):
        self.db = Path(self.enterContext(TemporaryDirectory())) / "case file.sqlite"
        self.root = Path(__file__).resolve().parents[1] / "examples"

    def invoke(self, *args, exit_code=0):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            code = main(["--db", str(self.db), "--json", *map(str, args)])
        self.assertEqual(code, exit_code, err.getvalue())
        if exit_code:
            self.assertEqual(out.getvalue(), "")
            return err.getvalue()
        return json.loads(out.getvalue())

    def test_demo_never_touches_real_ledger(self):
        self.assertTrue(self.invoke("demo")["stale_blocked"])
        self.assertFalse(self.db.exists())

    def test_cross_format_cutover(self):
        policy = self.root / "storm.md"
        self.invoke("show", "ORD-7", exit_code=2)
        self.assertFalse(self.db.exists())
        result = self.invoke("init", self.root / "before.md", self.root / "cases.json",
                             "--today", "2026-12-26")
        self.assertEqual(result["loaded"], 4)
        self.invoke("finish", "ORD-4", 1)
        change = self.invoke("preview", policy)
        self.assertEqual(len(self.invoke("pending")), 3)
        self.assertEqual(self.invoke("show", "ORD-7")["verdict"]["outcome"], "credit")
        self.assertEqual(change, self.invoke("approve", self.root / "storm.json",
                                           "--by", "ops", "--token", change["token"]))
        self.invoke("finish", "ORD-7", 1, exit_code=3)
        version = self.invoke("show", "TBD-2")["version"]
        self.invoke("finish", "TBD-2", version, exit_code=4)
        self.assertEqual(self.invoke("history", "ORD-7")[-1]["event"], "repair")
        self.assertEqual(self.invoke("transfer", "JFK-5", 1, "helpdesk")["case"]["owner"], "helpdesk")
        self.invoke("approve", policy, "--by", "ops", "--token", change["token"], exit_code=3)

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from reissue.model import Case, Rule, decide
from reissue.sources import load_rules

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
FARE = "fare: For cancellation, issue credit."


def block(text):
    return f"```reissue\n{text}\n```\n"


def workspace():
    return json.loads((EXAMPLES / "storm.json").read_text(encoding="utf-8"))


class SourceTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def read(self, text, name="note.md"):
        path = self.root / name
        path.write_text(text, encoding="utf-8")
        return load_rules(str(path))

    def pages(self, data):
        return self.read(json.dumps(data), "export.json")

    def test_one_new_sentence_and_new_page_have_the_same_effect(self):
        day = "2026-12-26"
        fare = Rule("fare", "cancellation", "credit")
        storm = Rule("storm", "cancellation", "refund", {"origin": "ORD"}, day, day, 10)
        self.assertEqual(load_rules(EXAMPLES / "before.md"), (fare,))
        for name in ("storm.md", "storm.json"):
            rules = load_rules(EXAMPLES / name)
            self.assertEqual(rules, (fare, storm))
            for on, facts, expected in [
                (day, {"origin": "ORD"}, "refund"),
                ("2026-12-25", {"origin": "ORD"}, "credit"),
                (day, {"origin": "MSN"}, "credit"),
                (day, {}, "review"),
            ]:
                case = Case("case", "cancellation", on, facts)
                self.assertEqual(decide(case, rules, "2027-01-03").outcome, expected)

    def test_two_date_ranges_and_conjunction_in_both_formats(self):
        text = ("gift: For return on 2026-12-01 through 2026-12-31 when receipt=no and item=gift, "
                "issue exchange at priority -2 active on 2027-01-01 through 2027-01-07.")
        data = workspace()
        data["results"].pop()
        props = data["results"][0]["properties"]
        props["Key"]["title"] = [{"type": "text", "plain_text": "gi", "text": {"content": "gi"}},
                                  {"type": "text", "plain_text": "ft"}]
        props["Kind"]["select"]["name"] = "return"
        props["Outcome"]["select"]["name"] = "exchange"
        props["Conditions"]["multi_select"] = [{"name": "item=gift"}, {"name": "receipt=no"}]
        props["Priority"]["number"] = -2
        props["Case dates"]["date"] = {"start": "2026-12-01", "end": "2026-12-31"}
        props["Active dates"]["date"] = {"start": "2027-01-01", "end": "2027-01-07"}
        expected = Rule("gift", "return", "exchange", {"item": "gift", "receipt": "no"},
                        "2026-12-01", "2026-12-31", -2, "2027-01-01", "2027-01-07")
        self.assertEqual(self.read(block(text)), (expected,))
        self.assertEqual(self.pages(data), (expected,))

    def test_sort_across_blocks_and_ignore_prose_and_nested_examples(self):
        sample = "~~~~markdown\n" + block(FARE) + "~~~~\n"
        note = "\ufeff# Desk\n" + FARE + "\n" + sample + block(FARE) + block("a: For sale, issue review.")
        rules = self.read(note.replace("\n", "\r\n"))
        self.assertEqual([r.key for r in rules], ["a", "fare"])
        data = workspace()
        data["results"].reverse()
        self.assertEqual(self.pages(data), load_rules(EXAMPLES / "storm.md"))

    def test_empty_requires_an_explicit_declaration(self):
        self.assertEqual(self.read(block("No rules.")), ())
        data = {"object": "list", "results": [], "has_more": False, "empty": True}
        self.assertEqual(self.pages(data), ())
        for invalid in ({}, [], dict(data, empty=False), dict(workspace(), empty=True)):
            with self.subTest(data=invalid), self.assertRaises(ValueError):
                self.pages(invalid)
        for note in ("", FARE, block(""), block("No rules.") + block(FARE),
                     block(FARE) + block("No rules."), block(FARE) + block("")):
            with self.subTest(note=note), self.assertRaises(ValueError):
                self.read(note)

    def test_invalid_sentence_rejects_entire_note_with_line_number(self):
        for line in (
            "Text that is not a rule.", FARE,
            "b: For sale when channel=mail and channel=app, issue hold.",
            "b: For sale when channel=mail or store=US, issue hold.",
            "b: For sale on 2026-02-29, issue hold.",
            "b: For sale, issue hold at priority 2147483648.",
            "b: For sale, issue hold active on 2026-01-03 through 2026-01-01.",
            "b: For sale, issue hold. More text.",
            "b: For sale when x=eval(0), issue hold.",
        ):
            with self.subTest(line=line), self.assertRaisesRegex(ValueError, r"note.md: line 3"):
                self.read(block(FARE + "\n" + line))
        with self.assertRaisesRegex(ValueError, "unclosed"):
            self.read("```reissue\n" + FARE)
        with self.assertRaisesRegex(ValueError, "duplicate rule"):
            self.read(block(FARE) + block(FARE))
        with self.assertRaisesRegex(ValueError, "expected a .md or .json"):
            self.read(block(FARE), "note.txt")

    def test_invalid_export_rejects_entire_snapshot(self):
        for field, value in (
            ("Kind", None),
            ("Outcome", {"type": "select", "select": None}),
            ("Key", {"type": "title", "title": []}),
            ("Priority", {"type": "number", "number": True}),
            ("Priority", {"type": "number", "number": 10.5}),
            ("Conditions", {"type": "multi_select", "multi_select": [{"name": "a=b"}, {"name": "a=c"}]}),
            ("Case dates", {"type": "date", "date": {"start": "2026-02-30"}}),
            ("Active dates", {"type": "date", "date": {"start": "2026-03-01", "time_zone": "UTC"}}),
            ("Extra condition", {"type": "checkbox", "checkbox": True}),
        ):
            data = workspace()
            data["results"][1]["properties"][field] = value
            with self.subTest(field=field, value=value), self.assertRaisesRegex(
                ValueError, r"export.json: results\[1\]"
            ):
                self.pages(data)
        data = workspace()
        del data["results"][1]["properties"]["Conditions"]
        with self.assertRaisesRegex(ValueError, "Conditions"):
            self.pages(data)

    def test_partial_or_ambiguous_exports(self):
        for changes in ({"next_cursor": "more"}, {"has_more": True}, {"has_more": 0}):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "complete export"):
                self.pages(dict(workspace(), **changes))
        for field, message in (("id", "duplicate page ID"), ("properties", "duplicate rule")):
            data = workspace()
            data["results"][1][field] = data["results"][0][field]
            with self.assertRaisesRegex(ValueError, message):
                self.pages(data)
        data = workspace()
        data["results"][1]["archived"] = True
        with self.assertRaisesRegex(ValueError, "unarchived"):
            self.pages(data)
        with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
            self.read('{"results": [], "results": []}', "export.json")

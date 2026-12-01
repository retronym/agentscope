"""python3 -m unittest discover -s tests   (a made-up insights directory; no sessions, no network)"""
import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from insights import history as H  # noqa: E402


class Ledger(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = H.OUT, H.HIST, H.LEDGER
        H.OUT = self.tmp.name
        H.HIST = os.path.join(H.OUT, "history")
        H.LEDGER = os.path.join(H.HIST, "items.jsonl")
        os.makedirs(os.path.join(H.OUT, "synthesis"))
        json.dump({"loose_ends": [{"title": "Quiet PR a/b#1 needs a nudge", "body": "x"}, {"title": "Another thing", "body": "y"}]},
                  open(os.path.join(H.OUT, "synthesis", "loose_ends.json"), "w"))
        H.assign_ids()
        self.items = json.load(open(os.path.join(H.OUT, "synthesis", "loose_ends.json")))["loose_ends"]
        self.prs = {"a/b#1": dict(merged=None, closed=None)}

    def tearDown(self):
        H.OUT, H.HIST, H.LEDGER = self.saved
        self.tmp.cleanup()

    def record(self, items, now, first_of=None):
        return H.record({"loose_ends": items}, [], first_of or {}, self.prs, now)

    def events(self, it):
        return [e["event"] for e in it["history"]]

    def test_ids_follow_the_item_not_the_title(self):
        self.assertEqual([i["id"] for i in self.items], ["loose-quiet-pr-a-b-1-needs-a", "loose-another-thing"])
        self.record(self.items, 1000)
        self.items[1]["title"] = "The same thing, reworded"
        self.record(self.items, 2000)
        self.assertEqual(self.events(self.items[1]), ["raised", "revised"])

    def test_what_the_build_derives(self):
        a, b = self.items
        self.record(self.items, 1000)
        a["followups"] = [dict(sid="s1", how="started for this")]
        self.prs["a/b#1"]["merged"] = 2000
        self.record(self.items, 3000, {"s1": 1500})
        self.assertEqual(self.events(a), ["raised", "picked-up", "pr-merged"])
        self.assertEqual(a["state"], "landed")
        self.assertEqual(b["state"], "open")
        n = len(self.record(self.items, 3500, {"s1": 1500})["log"])
        self.assertEqual(n, 4, "a second build of the same data adds nothing")

    def test_a_pr_settled_before_the_item_was_raised_is_not_news(self):
        self.prs["a/b#1"]["merged"] = 500
        self.record(self.items, 1000)
        self.assertEqual(self.events(self.items[0]), ["raised"])
        self.assertEqual(self.items[0]["state"], "open")

    def test_dropped_items_are_kept_and_can_return(self):
        self.record(self.items, 1000)
        r = self.record(self.items[:1], 2000)
        self.assertEqual([x["id"] for x in r["dropped"]["loose_ends"]], ["loose-another-thing"])
        self.record(self.items, 3000)
        self.assertEqual(self.events(self.items[1]), ["raised", "dropped", "raised"])
        self.assertEqual(self.items[1]["state"], "open")

    def test_an_unread_section_drops_nothing(self):
        self.record(self.items, 1000)
        self.assertEqual(len(self.record([], 2000)["log"]), 2)

    def test_resolved_is_written_by_hand(self):
        self.record(self.items, 1000)
        H.main(["resolve", self.items[1]["id"], "settled", "elsewhere"])
        self.record(self.items, 2000)
        self.assertEqual(self.items[1]["state"], "resolved")
        self.assertEqual(H.open_by_day([H.day(1500)])["loose_ends"], [2])

    def test_editions_are_written_when_the_text_changes(self):
        H.edition("week", {"a": 1}, "2026-01-01")
        H.edition("week", {"a": 1}, "2026-01-08")
        self.assertEqual([d for d, _ in H.editions("week")], ["2026-01-01"])
        H.edition("week", {"a": 2}, "2026-01-08")
        self.assertEqual([d for d, _ in H.editions("week")], ["2026-01-01", "2026-01-08"])

    def test_commit_only_when_something_changed(self):
        self.record(self.items, 1000)
        H.commit("first")
        H.commit("nothing new")
        log = subprocess.run(["git", "-C", H.OUT, "log", "--format=%s"], capture_output=True, text=True).stdout.split("\n")
        self.assertEqual([line for line in log if line], ["first"])


if __name__ == "__main__":
    unittest.main()

"""python3 -m unittest discover -s tests   (a made-up insights.json; no sessions, no server)"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from insights import brief as B  # noqa: E402

ITEM = dict(id="fri-slow-builds", title="Slow builds", body="They are slow.", fix="Cache them.", state="picked-up", threads=["t1"],
            evidence=[dict(sid="aaaaaaaa", quote="so slow")], history=[dict(t=1000, event="raised"), dict(t=2000, event="picked-up", sid="aaaaaaaa")])
WEEK = dict(start=0, end=6 * 86400, sessions=1, active_min=60, merged_upstream=[], opened_upstream=[], threads=[dict(id="t1", min=60, sessions=["aaaaaaaa-1"])],
            written=dict(to="2026-01-07", headline="A week.", groups=[dict(title="Landed", items=[dict(title="A thing", text="It landed.", prs=["a/b#1"])])]))
DATA = dict(generated=0, since="2026-01-01", narrative="Once.", stats=dict(sessions=1, active_hours=1, threads=1, prs_opened=1, prs_merged=0),
            last_week=dict(WEEK, editions=[WEEK]), bug_hunt={}, themes=[dict(id="th", title="Theme")], prs=[dict(key="a/b#1", state="OPEN", title="A PR")],
            threads=[dict(id="t1", title="Thread one", theme="th", status="active", summary="About it.", first=0, last=10, active_min=60,
                          sessions=["aaaaaaaa-1"], prs=["a/b#1"], parents=[])],
            sessions=[dict(sid="aaaaaaaa-1", title="A session", first=0, active_min=60, status="landed", goal="Do it.", outcome="Done.")],
            sections=dict(friction=[ITEM] + [dict(id=f"fri-{n}", title=f"Other {n}", state="open") for n in range(8)]), infra=dict(gaps=[]), history=dict(dropped={}))


class Brief(unittest.TestCase):
    def test_the_brief_names_the_top_items_and_says_where_the_rest_are(self):
        b = B.brief(DATA)
        self.assertIn("`fri-slow-builds` Slow builds [picked-up]", b)
        self.assertIn(f"and {9 - B.TOP} more", b)
        self.assertIn("/insights/section/friction.md", b)
        self.assertIn("Thread one (`t1`)", b)

    def test_an_item_carries_its_history_and_evidence(self):
        i = B.item(DATA, "fri-slow-builds")
        self.assertIn("History: raised", i)
        self.assertIn("> so slow (A session", i)
        self.assertIn("Fix: Cache them.", i)
        self.assertIsNone(B.item(DATA, "nope"))

    def test_sections_threads_and_weeks(self):
        self.assertIn("## Slow builds", B.section(DATA, "friction"))
        self.assertIsNone(B.section(DATA, "nope"))
        self.assertIn("Goal: Do it.", B.thread(DATA, "t1"))
        self.assertIn("a/b#1 (open): A PR", B.thread(DATA, "t1"))
        self.assertIn("**A thing.** It landed. (a/b#1)", B.week(DATA))
        self.assertIsNone(B.week(DATA, "2020-01-01"))

    def test_llms_txt_points_only_at_what_is_served(self):
        for name in ("brief", "week", "perf", "report"):
            self.assertIn(f"/insights/{name}.md", B.LLMS)
        for key, _, _ in B.SECTIONS:
            self.assertIn(key, B.LLMS)


if __name__ == "__main__":
    unittest.main()

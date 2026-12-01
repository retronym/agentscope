#!/usr/bin/env python3
"""What the insights said before: a ledger of events per item, dated editions of the pieces rewritten whole, and a local git
repository over both. HISTORY.md says why it is shaped this way.

    python3 -m insights.history log [<id>]            # the ledger, or one item's part of it
    python3 -m insights.history open                  # items not dropped or resolved, for a synthesis agent to emit against
    python3 -m insights.history resolve <id> "why"    # also: reopen, note

The build calls assign_ids, record, edition and commit. Everything is under ~/.cache/agentscope/insights/history/.
"""
import collections
import glob
import hashlib
import json
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import agentscope as A  # noqa: E402

OUT = os.path.join(A.CACHE, "insights")
HIST = os.path.join(OUT, "history")
LEDGER = os.path.join(HIST, "items.jsonl")
# synthesis file -> the sections it holds (None: the file is the list itself, named by the file)
FILES = {"patterns_friction": ["patterns", "friction"], "research_ideas": ["research_ideas"], "lost_ideas": ["lost_ideas"],
         "last_mile": ["last_mile"], "loose_ends": ["loose_ends"], "prompting": None}
PREFIX = dict(patterns="pat", friction="fri", research_ideas="res", lost_ideas="lost", last_mile="mile", loose_ends="loose", prompting="prompt")
TRACKS_PRS = {"last_mile", "loose_ends"}  # sections whose items are about the PRs they name
TEXT = ("title", "body", "instead", "consider", "next_step", "missing", "action", "fix", "exists", "why")
PR = re.compile(r"\b[\w.-]+/[\w.-]+#\d+\b")
day = lambda t: time.strftime("%Y-%m-%d", time.localtime(t))


def assign_ids():
    """Give every synthesis item without an `id` one, and write it back: the id, not the title, is what the ledger follows."""
    taken = {e["id"] for e in events()}
    for name, keys in FILES.items():
        path = os.path.join(OUT, "synthesis", name + ".json")
        try:
            doc = json.load(open(path))
        except (OSError, ValueError):
            continue
        lists = [(name, doc)] if keys is None else [(k, doc.get(k) or []) for k in keys]
        taken |= {it["id"] for _, items in lists for it in items if it.get("id")}
        changed = False
        for section, items in lists:
            for it in items:
                if not it.get("id"):
                    slug = "-".join(re.findall(r"[a-z0-9]+", (it.get("title") or "").lower())[:7])[:52] or "item"
                    base = n = f"{PREFIX.get(section, section)}-{slug}"
                    k = 2
                    while n in taken:
                        n, k = f"{base}-{k}", k + 1
                    it["id"] = n
                    taken.add(n)
                    changed = True
        if changed:
            json.dump(doc, open(path, "w"), indent=1, ensure_ascii=False)


def events():
    try:
        return sorted((json.loads(line) for line in open(LEDGER) if line.strip()), key=lambda e: e["t"])
    except OSError:
        return []


def append(evs):
    if evs:
        os.makedirs(HIST, exist_ok=True)
        with open(LEDGER, "a") as f:
            for e in evs:
                f.write(json.dumps(dict(e, day=day(e["t"])), ensure_ascii=False) + "\n")


def fold(evs):
    """Each item as its events leave it: {id: {section, item (as last raised or revised), raised, state, sids, prs, sig, nev, events}}."""
    items = {}
    for e in evs:
        x = items.setdefault(e["id"], dict(section=e.get("section"), item={}, raised=e["t"], state="open", sids=set(), prs={}, sig=None, nev=0,
                                           filled=False, events=[]))
        x["events"].append(e)
        ev = e["event"]
        if ev in ("raised", "revised"):
            x.update(item=e.get("item") or x["item"], sig=e.get("sig"), nev=e.get("nev", x["nev"]))
            if ev == "raised" and x["state"] == "dropped":
                x["state"] = "open"
        elif ev == "evidence":
            x["nev"] = e.get("nev", x["nev"])
        elif ev == "picked-up":
            x["sids"].add(e["sid"])
        elif ev in ("pr-merged", "pr-closed"):
            x["prs"][e["pr"]] = ev
        elif ev == "filled":
            x["filled"] = True
        elif ev in ("dropped", "resolved"):
            x["state"] = ev
        elif ev == "reopened":
            x["state"] = "open"
    return items


def sig(it):
    return hashlib.sha1("\x1f".join(str(it.get(k) or "") for k in TEXT).encode()).hexdigest()[:12]


def named_prs(it):
    keys = [e["pr"] for e in it.get("evidence") or [] if isinstance(e, dict) and e.get("pr")]
    return list(dict.fromkeys(keys + PR.findall(" ".join(str(it.get(k) or "") for k in TEXT))))


def record(sections, gaps, first_of, prs, now=None):
    """Bring the ledger up to what this build sees, and hand each item its history.

    sections: {section: [item]}, items already carrying `followups`; gaps: the infra gaps; first_of: {sid: when the session
    started}; prs: {key: pr}. Sets `raised`, `state` and `history` on each item and returns
    {dropped: {section: [item as last seen, with its history]}, log: [every event, without the item bodies]}."""
    now = now or time.time()
    state, new = fold(events()), []
    current = [(s, it) for s, items in sections.items() for it in items if it.get("id")] + [("gaps", g) for g in gaps if g.get("id")]
    seen = set()
    for section, it in current:
        i, x = it["id"], state.get(it["id"])
        seen.add(i)
        body = {k: v for k, v in it.items() if k not in ("followups", "history", "state", "raised", "first_seen", "weekly")}
        ev = lambda event, t=now, **kw: new.append(dict(t=t, id=i, section=section, event=event, **kw))
        nev = len(it.get("evidence") or [])
        if x is None or x["state"] == "dropped":
            ev("raised", item=body, sig=sig(it), nev=nev)
            x = dict(raised=now, sids=set(), prs={}, filled=False) if x is None else x
        elif x["sig"] != sig(it):
            ev("revised", item=body, sig=sig(it), nev=nev)
        elif nev > x["nev"]:
            ev("evidence", nev=nev)
        for f in it.get("followups") or []:
            if f["sid"] not in x["sids"]:
                ev("picked-up", t=first_of.get(f["sid"], now), sid=f["sid"], note=f.get("how"))
        if section == "gaps" and it.get("fill") == "done" and not x["filled"]:
            ev("filled", note=it.get("what"))
        if section in TRACKS_PRS:
            for k in named_prs(it):
                p = prs.get(k)
                for field, event in (("merged", "pr-merged"), ("closed", "pr-closed")):
                    # a PR settled before the item was raised is context, not news
                    if p and p.get(field) and p[field] >= x["raised"] and k not in x["prs"] and not (field == "closed" and p.get("merged")):
                        ev(event, t=p[field], pr=k)
    live = {s for s, items in sections.items() if items} | ({"gaps"} if gaps else set())
    for i, x in state.items():  # gone from a section that was read: dropped, and kept in the archive
        if i not in seen and x["state"] != "dropped" and x["section"] in live:
            new.append(dict(t=now, id=i, section=x["section"], event="dropped"))
    append(new)
    state = fold(events())
    slim = lambda e: {k: v for k, v in e.items() if k != "item"}
    for section, it in current:
        x = state[it["id"]]
        tracked = [k for k in named_prs(it) if k in prs and not ((prs[k].get("merged") or prs[k].get("closed") or now + 1) < x["raised"])] if section in TRACKS_PRS else []
        it["raised"] = x["raised"]
        it["state"] = (x["state"] if x["state"] != "open" else "filled" if x["filled"]
                       else "landed" if tracked and all(prs[k].get("merged") for k in tracked) else "picked-up" if x["sids"] else "open")
        it["history"] = [slim(e) for e in x["events"]]
    dropped = collections.defaultdict(list)
    for i, x in state.items():
        if x["state"] == "dropped" and x["item"]:
            dropped[x["section"]].append(dict(x["item"], id=i, raised=x["raised"], state="dropped", history=[slim(e) for e in x["events"]]))
    titles = {i: (x["item"].get("title") or x["item"].get("name") or i) for i, x in state.items()}
    return dict(dropped=dropped, log=[dict(slim(e), title=titles.get(e["id"], e["id"])) for e in events()])


def open_by_day(days):
    """How many items of each section were open at the end of each day, from the ledger."""
    evs, out = events(), collections.defaultdict(list)
    for d in days:
        st = {}
        for e in evs:
            if e["day"] > d:
                break
            if e["event"] in ("raised", "reopened"):
                st[e["id"]] = e["section"]
            elif e["event"] in ("dropped", "resolved"):
                st.pop(e["id"], None)
        n = collections.Counter(st.values())
        for s in list(PREFIX) + ["gaps"]:
            out[s].append(n.get(s, 0))
    return dict(out)


def prompt_weeks(items, index):
    """For each item with `match` (regexes for the prompts it would replace), how many prompts matched in each week: sets
    `weekly` to [[monday, n], ...] over the weeks any session ran."""
    want = [(it, [re.compile(m, re.I) for m in it["match"]]) for it in items if it.get("match")]
    if not want:
        return
    monday = lambda t: day(t - ((time.localtime(t).tm_wday) * 86400))
    counts = [collections.Counter() for _ in want]
    weeks = set()
    for i in index:
        try:
            text = open(os.path.join(OUT, "digests", i["sid"] + ".md")).read()
        except OSError:
            continue
        year = time.localtime(i["first"]).tm_year
        for when, body in re.findall(r"^## \[(\d\d-\d\d) \d\d:\d\d\] human\n(.*?)(?=^## \[)", text, re.M | re.S):
            if body.startswith("<") or "This session is being continued" in body[:300]:
                continue
            t = time.mktime(time.strptime(f"{year}-{when}", "%Y-%m-%d"))
            if t < i["first"] - 2 * 86400:  # a session that ran over new year
                t = time.mktime(time.strptime(f"{year + 1}-{when}", "%Y-%m-%d"))
            w = monday(t)
            weeks.add(w)
            for n, (_, res) in enumerate(want):
                if any(r.search(body) for r in res):
                    counts[n][w] += 1
    for n, (it, _) in enumerate(want):
        it["weekly"] = [[w, counts[n][w]] for w in sorted(weeks)]


def edition(name, content, d):
    """Keep `content` as the edition of `d` (YYYY-MM-DD) unless it says what the latest one already says."""
    folder = os.path.join(HIST, "editions", name)
    os.makedirs(folder, exist_ok=True)
    have = sorted(glob.glob(os.path.join(folder, "*.json")))
    if have and json.load(open(have[-1])) == content and os.path.basename(have[-1])[:-5] <= d:
        return
    json.dump(content, open(os.path.join(folder, d + ".json"), "w"), indent=1, ensure_ascii=False)


def editions(name):
    return [(os.path.basename(f)[:-5], json.load(open(f))) for f in sorted(glob.glob(os.path.join(HIST, "editions", name, "*.json")))]


def commit(message, when=None):
    """Commit the synthesis, cards and history to the data directory's own repository (local, no remote), if anything changed."""
    git = lambda *a, **kw: subprocess.run(["git", "-C", OUT, *a], capture_output=True, text=True, **kw)
    if not os.path.isdir(os.path.join(OUT, ".git")):
        git("init", "-q")
        open(os.path.join(OUT, ".gitignore"), "w").write(
            "/*\n!/.gitignore\n!/synthesis/\n!/cards/\n!/history/\n!/followups.json\n!/gaps_filled.json\n!/*.md\n/REPORT.md\n/PERF.md\n")
    git("add", "-A")
    if git("diff", "--cached", "--quiet").returncode:
        env = dict(os.environ, **(dict(GIT_AUTHOR_DATE=when, GIT_COMMITTER_DATE=when) if when else {}))
        git("commit", "-q", "-m", message, env=env)


def main(argv):
    cmd = argv[0] if argv else "log"
    if cmd in ("resolve", "reopen", "note") and len(argv) >= 2:
        st = fold(events())
        if argv[1] not in st:
            sys.exit(f"no item {argv[1]}")
        append([dict(t=time.time(), id=argv[1], section=st[argv[1]]["section"], event=dict(resolve="resolved", reopen="reopened", note="note")[cmd],
                     note=" ".join(argv[2:]) or None, by="hand")])
    elif cmd == "open":
        json.dump([dict(x["item"], id=i, section=x["section"], raised=day(x["raised"])) for i, x in fold(events()).items()
                   if x["state"] == "open" and x["item"]], sys.stdout, indent=1, ensure_ascii=False)
    elif cmd == "log":
        for e in events():
            if len(argv) < 2 or e["id"] == argv[1]:
                print(e["day"], f"{e['event']:10}", e["id"], e.get("sid", "")[:8] or e.get("pr") or (e.get("note") or "")[:80])
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])

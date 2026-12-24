#!/usr/bin/env python3
"""agentscope: one page for all Claude Code agent sessions, their PRs and their machine load.

Sources (all local except GitHub):
  - ~/Library/Application Support/Claude/claude-code-sessions/**/local_*.json  desktop session metadata
      (title, branch, archived, prs, postTurnSummary, spawnedFrom)
  - <config dir>/sessions/<pid>.json   live CLI processes: pid -> sessionId, status (busy/idle/waiting)
  - <config dir>/projects/**/*.jsonl   transcripts: activity timeline, prompts, proposals, tokens
    Config dirs: --claude-dir (repeatable) or AGENTSCOPE_CLAUDE_DIRS (colon-separated); by default ~/.claude,
    $CLAUDE_CONFIG_DIR if set, and any ~/.claude-* sibling holding sessions (multi-account setups that alias
    `claude` with a different CLAUDE_CONFIG_DIR).
  - ps / lsof                       process tree; CPU/RSS attributed to sessions by ancestry, else by cwd
  - <tmp>/hsperfdata_<user>/<pid>   every JVM's GC, heap, thread and class counters, without attaching (jvm.py)
  - gh api graphql                  your PRs (open + recently closed), CI and review state

Load history goes to ~/.cache/agentscope/agentscope.db (SQLite): per-minute averages per session and per machine
group, and per-minute samples of each non-trivial process (what ran, under which session, how hard).

Usage: python3 agentscope.py [--port 8377]   then open http://localhost:8377
       AGENTSCOPE_SYSTEM_HINTS="MyAntivirus:mdm-agent" python3 agentscope.py   # extra "system / security" processes
"""
import argparse, atexit, collections, faulthandler, glob, json, os, re, signal, sqlite3, subprocess, sys, threading, time, traceback
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from datetime import datetime, timezone

import captures, disk, helper, jvm, profiles, recording

HOME = os.path.expanduser("~")
DESKTOP_META = os.path.join(HOME, "Library/Application Support/Claude/claude-code-sessions")
CLAUDE_DIRS = []  # set by configure_claude_dirs(); every Claude Code config dir to read sessions and transcripts from


def discover_claude_dirs():
    """~/.claude, $CLAUDE_CONFIG_DIR if set, and ~/.claude-* siblings that look like config dirs."""
    dirs = [os.path.join(HOME, ".claude")] + ([os.environ["CLAUDE_CONFIG_DIR"]] if os.environ.get("CLAUDE_CONFIG_DIR") else [])
    for d in sorted(glob.glob(os.path.join(HOME, ".claude-*"))):
        if os.path.isdir(os.path.join(d, "projects")) or os.path.isdir(os.path.join(d, "sessions")):
            dirs.append(d)
    return dirs


def configure_claude_dirs(explicit=None):
    """Explicit dirs (--claude-dir / AGENTSCOPE_CLAUDE_DIRS) replace discovery; duplicates and missing dirs are dropped."""
    env = [d for d in os.environ.get("AGENTSCOPE_CLAUDE_DIRS", "").split(":") if d]
    chosen = explicit or env or discover_claude_dirs()
    out = []
    for d in chosen:
        d = os.path.realpath(os.path.expanduser(d))
        if os.path.isdir(d) and d not in out:
            out.append(d)
    CLAUDE_DIRS[:] = out
    return out


def config_label(path):
    """Short name of the config dir a path lives under: '.claude-vl' -> 'claude-vl'."""
    for d in CLAUDE_DIRS:
        if path and (path == d or path.startswith(d + os.sep)):
            return os.path.basename(d).lstrip(".")
    return None


configure_claude_dirs()
CACHE = os.path.join(HOME, ".cache/agentscope")
HERE = os.path.dirname(os.path.abspath(__file__))
BUCKET = 300  # seconds per activity bucket
NCPU = os.cpu_count() or 1

os.makedirs(CACHE, exist_ok=True)


def iso_to_epoch(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def run(cmd, timeout=30):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except Exception:
        return ""


# ---------------------------------------------------------------------------------------------
# Repo / lane naming

_remote_cache = {}


def repo_of(path):
    """owner/repo from the git remote of `path`, or None."""
    if not path or not os.path.isdir(path):
        return None
    if path in _remote_cache:
        return _remote_cache[path]
    url = run(["git", "-C", path, "config", "--get", "remote.origin.url"], 5).strip()
    m = re.search(r"github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?$", url)
    _remote_cache[path] = f"{m.group(1)}/{m.group(2)}" if m else None
    return _remote_cache[path]


def lane_of(cwd, origin=None):
    """A short lane name. Forks and upstream share a lane (sbt/zinc + retronym/zinc -> zinc)."""
    r = repo_of(origin) or repo_of(cwd)
    if r:
        return r.split("/")[1]
    p = cwd or ""
    if "scratch-workspaces" in p:
        return "scratch"
    m = re.search(r"/code/\.worktrees/([^/]+)/", p)
    if m:
        return m.group(1)
    m = re.search(r"/code/(?:[^/]+/)?([^/]+)$", p)
    if m:
        return m.group(1)
    return os.path.basename(p.rstrip("/")) or "?"


# ---------------------------------------------------------------------------------------------
# Transcript index (incremental, cached by mtime/size)

INDEX_FILE = os.path.join(CACHE, "transcripts.json")
INDEX_VERSION = 6
_index = {}
_index_lock = threading.Lock()
_index_ready = threading.Event()

WORKTREE_PATH = re.compile(r"(/[\w./-]*?/\.worktrees/[\w.-]+/[\w.-]+)")
PR_URL = re.compile(r"github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")
ISSUE_URL = re.compile(r"github\.com/([\w.-]+/[\w.-]+)/issues/(\d+)")
NOISE_PREFIX = ("<command-", "<local-command", "<system-reminder", "Caveat:", "[Request interrupted", "<task-notification", "<side-sessions-event", "<ci-monitor-event")


def _text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


LEADING_REMINDERS = re.compile(r"\A(?:\s*<system-reminder>.*?</system-reminder>)+\s*", re.S)


def _is_human_prompt(rec):
    if rec.get("type") != "user" or rec.get("isMeta") or rec.get("isSidechain"):
        return None
    c = (rec.get("message") or {}).get("content")
    if isinstance(c, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c):
        return None
    t = LEADING_REMINDERS.sub("", _text_of(c).strip())  # the app prefixes a prompt with status blocks; what follows is still the prompt
    if not t or t.startswith(NOISE_PREFIX):
        return None
    return t


def parse_transcript(path):
    sid = os.path.splitext(os.path.basename(path))[0]
    d = dict(sid=sid, cwd=None, branches=[], first=None, last=None, act={}, prompts=0, first_prompt=None,
             last_prompt=None, last_prompt_t=None, last_text=None, out_tokens=0, title=None, pr_mentions={}, issues={},
             proposals=[], subagents=0, paths={})
    pending_props = {}
    branches = collections.Counter()
    for line in open(path, errors="replace"):
        if ".worktrees/" in line and '"type":"assistant"' in line and '"tool_use"' in line:  # the agent acting on it, not reading about it
            m = re.search(r'"timestamp":"([^"]+)"', line)
            lt = iso_to_epoch(m.group(1)) if m else 0
            for wp in set(WORKTREE_PATH.findall(line)):
                d["paths"][wp] = max(d["paths"].get(wp, 0), lt or 0)
        try:
            r = json.loads(line)
        except ValueError:
            continue
        typ = r.get("type")
        if typ == "custom-title":
            d["title"] = r.get("customTitle")
            continue
        if typ == "agent-name" and not d["title"]:
            d["title"] = r.get("agentName")
            continue
        t = iso_to_epoch(r.get("timestamp"))
        if r.get("cwd") and not d["cwd"]:
            d["cwd"] = r["cwd"]
        if r.get("gitBranch") and r["gitBranch"] != "HEAD":
            branches[r["gitBranch"]] += 1
        if t is None or typ not in ("user", "assistant"):
            continue
        d["first"] = t if d["first"] is None else min(d["first"], t)
        d["last"] = t if d["last"] is None else max(d["last"], t)
        b = str(int(t // BUCKET))
        slot = d["act"].setdefault(b, [0, 0])
        msg = r.get("message") or {}
        if typ == "assistant":
            slot[1] += 1
            d["out_tokens"] += ((msg.get("usage") or {}).get("output_tokens") or 0)
            for blk in msg.get("content") or []:
                if not isinstance(blk, dict):
                    continue
                if blk.get("type") == "text" and blk.get("text", "").strip():
                    d["last_text"] = blk["text"].strip()[-1500:]
                    for repo, n in PR_URL.findall(blk["text"]):
                        d["pr_mentions"][f"{repo}#{n}"] = d["pr_mentions"].get(f"{repo}#{n}", 0) + 1
                    for repo, n in ISSUE_URL.findall(blk["text"]):
                        d["issues"][f"{repo}#{n}"] = d["issues"].get(f"{repo}#{n}", 0) + 1
                if blk.get("type") == "tool_use" and "start_session" in blk.get("name", ""):
                    inp = blk.get("input") or {}
                    if inp.get("initiation") in ("own_initiative", "offer"):
                        pending_props[blk["id"]] = dict(t=t, title=inp.get("title"), prompt=(inp.get("prompt") or "")[:1200],
                                                        initiation=inp.get("initiation"))
        else:
            c = msg.get("content")
            if isinstance(c, list):
                for blk in c:
                    if isinstance(blk, dict) and blk.get("type") == "tool_result" and blk.get("tool_use_id") in pending_props:
                        m = re.search(r"task_id: (task_\w+)", json.dumps(blk.get("content")))
                        p = pending_props.pop(blk["tool_use_id"])
                        p["task_id"] = m.group(1) if m else None
                        d["proposals"].append(p)
            hp = _is_human_prompt(r)
            if hp:
                for repo, n in ISSUE_URL.findall(hp):
                    d["issues"][f"{repo}#{n}"] = d["issues"].get(f"{repo}#{n}", 0) + 1
                slot[0] += 1
                d["prompts"] += 1
                if d["first_prompt"] is None:
                    d["first_prompt"] = hp[:1500]
                d["last_prompt"], d["last_prompt_t"] = hp[:1500], t
    d["branches"] = [b for b, _ in branches.most_common(5)]
    # Fold subagent transcripts' activity into the parent (as agent activity).
    subdir = os.path.join(os.path.dirname(path), sid, "subagents")
    for sp in glob.glob(os.path.join(subdir, "*.jsonl")):
        d["subagents"] += 1
        for line in open(sp, errors="replace"):
            m = re.search(r'"timestamp":"([^"]+)"', line)
            t = iso_to_epoch(m.group(1)) if m else None
            if t:
                d["act"].setdefault(str(int(t // BUCKET)), [0, 0])[1] += 1
    return d


def _tool_summary(blk):
    inp = blk.get("input") or {}
    name = blk.get("name", "?").replace("mcp__", "").split("__")[-1]
    detail = inp.get("description") or inp.get("command") or inp.get("file_path") or inp.get("pattern") or inp.get("url") or inp.get("title") or ""
    return name, str(detail).strip().splitlines()[0][:140] if detail else ""


def thread_items(path):
    """A transcript as display items: user prompts, assistant text, and runs of tool calls collapsed.
    An item's position in this list is its `idx`, shared by the thread view and the search index."""
    items = []
    for line in open(path, errors="replace"):
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get("isSidechain"):
            continue
        t = iso_to_epoch(r.get("timestamp"))
        if r.get("type") == "user":
            hp = _is_human_prompt(r)
            if hp:
                items.append(dict(role="user", t=t, text=hp[:20000]))
        elif r.get("type") == "assistant":
            for blk in (r.get("message") or {}).get("content") or []:
                if not isinstance(blk, dict):
                    continue
                if blk.get("type") == "text" and blk.get("text", "").strip():
                    items.append(dict(role="assistant", t=t, text=blk["text"][:20000]))
                elif blk.get("type") == "tool_use":
                    if items and items[-1]["role"] == "tools":
                        items[-1]["calls"].append(_tool_summary(blk))
                        items[-1]["t1"] = t
                    else:
                        items.append(dict(role="tools", t=t, t1=t, calls=[_tool_summary(blk)]))
    for i, it in enumerate(items):
        it["idx"] = i
    return items


def _path_of(sid):
    with _index_lock:
        return next((p for p, e in _index.items() if e["d"]["sid"] == sid), None)


def read_thread(sid, limit=60, around=None):
    """The last `limit` items, extended back far enough to include item `around` (a search hit) if given."""
    path = _path_of(sid)
    if not path:
        return None
    items = thread_items(path)
    for it in items:
        if it["role"] == "tools" and len(it["calls"]) > 40:
            it["more"] = len(it["calls"]) - 40
            it["calls"] = it["calls"][-40:]
    if around is not None:
        limit = max(limit, len(items) - around + 6)
    return dict(total=len(items), limit=limit, items=items[-limit:])


# ---------------------------------------------------------------------------------------------
# Full-text search over prompts and agent messages (SQLite FTS5)

def fts_refresh(paths_and_keys):
    """(Re)index transcripts whose content key changed since they were last indexed."""
    with db() as c:
        done = dict(c.execute("SELECT path, key FROM fts_file"))
    n = 0
    for path, key, sid in paths_and_keys:
        k = json.dumps(key)
        if done.get(path) == k:
            continue
        try:
            rows = [(it["text"], sid, it["role"], it["t"], it["idx"]) for it in thread_items(path) if it["role"] != "tools"]
        except OSError:
            continue
        with db() as c:
            c.execute("DELETE FROM msg_fts WHERE sid = ?", (sid,))
            c.executemany("INSERT INTO msg_fts (text, sid, role, t, idx) VALUES (?,?,?,?,?)", rows)
            c.execute("INSERT OR REPLACE INTO fts_file VALUES (?,?)", (path, k))
        n += 1
    return n


def fts_query(q):
    """User text -> FTS5 query: every term required, quoted (so punctuation is literal), last one a prefix."""
    toks = re.findall(r'"[^"]+"|\S+', q)
    out = []
    for i, t in enumerate(toks):
        quoted = t.startswith('"')
        term = '"' + t.strip('"').replace('"', '""') + '"'
        out.append(term + ("*" if i == len(toks) - 1 and not quoted else ""))
    return " ".join(out)


def search(q, per_session=3, sessions=30):
    fq = fts_query(q)
    if not fq:
        return []
    with db() as c:
        try:
            rows = c.execute("""SELECT sid, role, t, idx, snippet(msg_fts, 0, char(2), char(3), '…', 24), bm25(msg_fts)
                                FROM msg_fts WHERE msg_fts MATCH ? ORDER BY bm25(msg_fts) LIMIT 400""", (fq,)).fetchall()
        except sqlite3.OperationalError:
            return []
    by = collections.OrderedDict()
    for sid, role, t, idx, snip, rank in rows:
        g = by.setdefault(sid, dict(sid=sid, best=rank, n=0, hits=[]))
        g["n"] += 1
        if len(g["hits"]) < per_session:
            g["hits"].append(dict(role=role, t=t, idx=idx, snippet=snip))
    return list(by.values())[:sessions]


def refresh_index():
    global _index
    if not _index:
        try:
            cached = json.load(open(INDEX_FILE))
            if cached.get("v") == INDEX_VERSION:
                _index = cached["files"]
        except Exception:
            pass
    seen, changed = set(), 0
    for path in (p for d in CLAUDE_DIRS for p in glob.glob(os.path.join(d, "projects", "*", "*.jsonl"))):
        seen.add(path)
        try:
            st = os.stat(path)
        except OSError:
            continue
        # subagent files change without the parent changing; key on the newest of both
        subs = glob.glob(os.path.join(os.path.dirname(path), os.path.splitext(os.path.basename(path))[0], "subagents", "*.jsonl"))
        key = [st.st_size, max([st.st_mtime] + [os.path.getmtime(s) for s in subs])]
        e = _index.get(path)
        if e and e["key"] == key:
            continue
        try:
            data = parse_transcript(path)
        except Exception:
            traceback.print_exc()
            continue
        with _index_lock:
            _index[path] = dict(key=key, d=data)
        changed += 1
    for p in list(_index):
        if p not in seen:
            del _index[p]
    with _index_lock:
        todo = [(p, e["key"], e["d"]["sid"]) for p, e in _index.items()]
    n = fts_refresh(todo)
    if n:
        print(f"search-indexed {n} transcripts")
    if changed:
        tmp = INDEX_FILE + ".tmp"
        json.dump(dict(v=INDEX_VERSION, files=_index), open(tmp, "w"))
        os.replace(tmp, INDEX_FILE)
    _index_ready.set()
    return changed


# ---------------------------------------------------------------------------------------------
# Live sessions + process attribution

def read_live():
    live = {}
    for f in (f for d in CLAUDE_DIRS for f in glob.glob(os.path.join(d, "sessions", "*.json"))):
        try:
            j = json.load(open(f))
            os.kill(j["pid"], 0)
        except Exception:
            continue
        j["_cfg"] = config_label(f)
        live[j["pid"]] = j
    return live


def parse_cputime(s):
    days = 0
    if "-" in s:
        dd, s = s.split("-", 1)
        days = int(dd)
    parts = [float(x) for x in s.split(":")]
    secs = 0.0
    for p in parts:
        secs = secs * 60 + p
    return days * 86400 + secs


def ps_snapshot():
    out = run(["ps", "-axww", "-o", "pid=,ppid=,time=,rss=,args="])
    procs = {}
    for line in out.splitlines():
        parts = line.split(None, 4)
        if len(parts) < 5:
            continue
        try:
            pid, ppid, rss = int(parts[0]), int(parts[1]), int(parts[3])
            procs[pid] = dict(pid=pid, ppid=ppid, cpu_s=parse_cputime(parts[2]), rss=rss * 1024, args=parts[4])
        except ValueError:
            continue
    return procs


def proc_label(args):
    exe = args.split()[0] if args else "?"
    base = os.path.basename(exe)
    if "claude.app/Contents/MacOS/claude" in args:
        return "claude (agent)"
    if "sbtn" in base or "sbt-launch" in args or "xsbt.boot" in args or "sbt.ForkMain" in args:
        if "sbt.ForkMain" in args:
            return "sbt forked test JVM"
        return "sbt" if base != "java" else "sbt server (java)"
    if base == "java":
        m = re.search(r"\s-jar\s+(\S+)", args)
        if m:
            return f"java -jar {os.path.basename(m.group(1))}"
        toks = args.split()[1:]
        skip = False
        for t in toks:
            if skip:
                skip = False
                continue
            if t in ("-cp", "-classpath", "--class-path", "-p", "--module-path", "--add-opens", "--add-exports"):
                skip = True
                continue
            if not t.startswith("-"):
                return f"java {t.rsplit('.', 1)[-1]}"
        return "java"
    if "node" == base or base.startswith("node"):
        m = re.search(r"node_modules/(@?[\w.-]+(?:/[\w.-]+)?)", args)
        return f"node {m.group(1)}" if m else "node " + " ".join(args.split()[1:2])
    if base.startswith("python"):
        return "python " + os.path.basename(" ".join(args.split()[1:2]))
    return base[:40]


def batch_cwds(pids):
    if not pids:
        return {}
    out = run(["lsof", "-a", "-d", "cwd", "-Fpn", "-p", ",".join(map(str, pids))], 10)
    res, cur = {}, None
    for line in out.splitlines():
        if line.startswith("p"):
            cur = int(line[1:])
        elif line.startswith("n") and cur:
            res[cur] = line[1:]
    return res


# Command-line substrings of OS / endpoint-security processes, bucketed as "system / security" rather than "other".
# Add site-specific ones (antivirus, MDM agents...) via AGENTSCOPE_SYSTEM_HINTS, colon-separated.
# ---------------------------------------------------------------------------------------------
# Load history (SQLite)

DB_FILE = os.path.join(CACHE, "agentscope.db")
PROC_RETENTION_DAYS, AGG_RETENTION_DAYS = 30, 365
# a process gets per-minute rows only when it matters: >= 0.5% CPU or >= 50 MB, or it is an agent's own claude
PROC_MIN_CPU, PROC_MIN_RSS = 0.5, 50e6

SCHEMA = """
CREATE TABLE IF NOT EXISTS session_minute (t INTEGER NOT NULL, sid TEXT NOT NULL, cpu REAL, rss INTEGER, PRIMARY KEY (t, sid)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS bucket_minute (t INTEGER NOT NULL, bucket TEXT NOT NULL, cpu REAL, rss INTEGER, PRIMARY KEY (t, bucket)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS proc (
  id INTEGER PRIMARY KEY, pid INTEGER NOT NULL, label TEXT, args TEXT, cwd TEXT, sid TEXT, how TEXT,
  first_t INTEGER, last_t INTEGER);
CREATE INDEX IF NOT EXISTS proc_sid ON proc (sid, last_t);
CREATE TABLE IF NOT EXISTS proc_minute (t INTEGER NOT NULL, proc_id INTEGER NOT NULL, cpu REAL, rss INTEGER, PRIMARY KEY (proc_id, t)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS proc_minute_t ON proc_minute (t);
CREATE VIRTUAL TABLE IF NOT EXISTS msg_fts USING fts5(text, sid UNINDEXED, role UNINDEXED, t UNINDEXED, idx UNINDEXED, tokenize='porter unicode61');
CREATE TABLE IF NOT EXISTS fts_file (path TEXT PRIMARY KEY, key TEXT);
"""


def db(readonly=False):
    """A connection per use; WAL lets the HTTP threads read while the sampler writes."""
    c = sqlite3.connect(DB_FILE, timeout=10)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA synchronous=NORMAL")
    return c


def db_init():
    with db() as c:
        c.executescript(SCHEMA)
        c.executescript(jvm.SCHEMA)
        c.executescript(profiles.SCHEMA)
        c.executescript(captures.SCHEMA)
        c.executescript(disk.SCHEMA)
        # one-off import of the JSONL history written by earlier versions
        for f in sorted(glob.glob(os.path.join(CACHE, "load-*.jsonl"))):
            rows_s, rows_b = [], []
            for line in open(f):
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                for k, (cpu, rss) in r["s"].items():
                    (rows_b if k.startswith("@") else rows_s).append((r["t"], k.lstrip("@"), cpu, rss))
            c.executemany("INSERT OR IGNORE INTO session_minute VALUES (?,?,?,?)", rows_s)
            c.executemany("INSERT OR IGNORE INTO bucket_minute VALUES (?,?,?,?)", rows_b)
            os.replace(f, f + ".imported")
            print(f"imported {os.path.basename(f)}: {len(rows_s)} session rows")


def db_prune():
    now = time.time()
    with db() as c:
        c.execute("DELETE FROM proc_minute WHERE t < ?", (now - PROC_RETENTION_DAYS * 86400,))
        c.execute("DELETE FROM proc WHERE last_t < ?", (now - PROC_RETENTION_DAYS * 86400,))
        c.execute("DELETE FROM session_minute WHERE t < ?", (now - AGG_RETENTION_DAYS * 86400,))
        c.execute("DELETE FROM bucket_minute WHERE t < ?", (now - AGG_RETENTION_DAYS * 86400,))
        jvm.prune(c, now)
        profiles.prune(c, now)
        disk.prune(c, now)
        if _captures:
            _captures.prune(c, now)
    swept = profiles.gc(db, now)
    if swept and (swept["nodes"] or swept["vacuumed"]):
        print(f"profiles gc: {swept}")


SYSTEM_HINTS = ("/System/", "/usr/libexec", "/usr/sbin", "/sbin/", "/Library/SystemExtensions", "/Library/Apple/") + \
    tuple(h for h in os.environ.get("AGENTSCOPE_SYSTEM_HINTS", "").split(":") if h)


class Sampler:
    """Samples the process tree every few seconds, attributing CPU (from cputime deltas) and RSS to sessions."""

    def __init__(self, period=5):
        self.period = period
        self.prev = {}  # pid -> (cpu_s, t)
        self.lock = threading.Lock()
        self.current = dict(t=0, sessions={}, buckets={}, orphans=[])
        self.hist = collections.deque(maxlen=int(3 * 3600 / period))  # (t, {sid: [cpu, rss]}, {bucket: [cpu, rss]})
        self.minute_acc = collections.defaultdict(lambda: [0.0, 0, 0])  # sid / @bucket -> [cpu sum, rss sum, n present]
        self.proc_acc = {}  # (pid, args) -> dict(cpu, rss, n, label, cwd, sid, how)
        self.n_samples = 0  # samples taken in the current minute
        self.minute = None
        self.proc_ids = {}  # (pid, args) -> proc.id; a pid reused for a different command line is a new process
        self._cwd_cache = {}  # pid -> cwd (pids are not reused quickly enough to matter here)
        self.sticky = {}  # pid -> (sid, how): a daemonized child keeps the session it was first seen under
        self.jvms = jvm.JvmTracker(db)
        self.recorder = None  # set by serve(): recording only runs in the server

    def attribute(self, procs, live, meta_by_cli, mentions):
        claude_pids = {pid: j for pid, j in live.items() if pid in procs}
        owner = {}

        def find_owner(pid, depth=0):
            if pid in owner:
                return owner[pid]
            if pid in claude_pids:
                owner[pid] = (claude_pids[pid]["sessionId"], "tree")
                return owner[pid]
            p = procs.get(pid)
            if not p or p["ppid"] <= 1 or depth > 40:
                owner[pid] = None
                return None
            owner[pid] = find_owner(p["ppid"], depth + 1)
            return owner[pid]

        for pid in procs:
            find_owner(pid)

        # cwd fallback for heavy unowned processes and any JVM (detached sbt servers, nohup'd builds...)
        jvm_pids = self.jvms.pids()
        cands = [p for p in procs.values() if owner.get(p["pid"]) is None and (p["rss"] > 150e6 or p["pid"] in jvm_pids)
                 and not any(h in p["args"] for h in SYSTEM_HINTS) and not p["args"].startswith("/Applications/")]
        need = [p["pid"] for p in cands if p["pid"] not in self._cwd_cache]
        self._cwd_cache.update(batch_cwds(need))
        # candidate dirs per session, most recently active first
        dirs = []
        for pid, j in claude_pids.items():
            dirs.append((j.get("cwd") or "", j["sessionId"], j.get("updatedAt") or 0))
        for cli, m in meta_by_cli.items():
            for k in ("worktreePath", "cwd"):
                if m.get(k):
                    dirs.append((m[k], cli, m.get("lastActivityAt") or 0))
        # A session rooted at a broad dir (~, ~/code) would claim everything below it; only use specific dirs.
        dirs = [x for x in dirs if x[0] and len(os.path.relpath(x[0], HOME).split(os.sep)) >= 2]
        dirs.sort(key=lambda x: (-len(x[0]), -x[2]))
        for p in cands:
            cwd = self._cwd_cache.get(p["pid"]) or ""
            m = re.search(r"/claude-\d+/[^/]+/([0-9a-f-]{36})/", cwd + "/")  # scratchpad encodes the session id
            if m:
                owner[p["pid"]] = (m.group(1), "scratchpad")
                continue
            for d, sid, _ in dirs:
                if d and (cwd == d or cwd.startswith(d.rstrip("/") + "/")):
                    owner[p["pid"]] = (sid, "cwd")
                    break
        for p in cands:
            pid = p["pid"]
            if owner.get(pid) is None and pid in self.sticky:
                owner[pid] = (self.sticky[pid][0], "sticky")
            if owner.get(pid) is None:
                # an extra worktree an agent made for itself: credit whoever mentioned that path most recently
                cwd = self._cwd_cache.get(pid) or ""
                best = max(((t, sid) for wp, hits in mentions.items() if cwd == wp or cwd.startswith(wp + "/") for sid, t in hits), default=None)
                if best:
                    owner[pid] = (best[1], "mentioned")
        for pid, o in owner.items():
            if o and pid in procs:
                self.sticky.setdefault(pid, o)
        for pid in [k for k in self.sticky if k not in procs]:
            del self.sticky[pid]
        return owner

    def sample(self, meta_by_cli):
        now = time.time()
        procs = ps_snapshot()
        live = read_live()
        owner = self.attribute(procs, live, meta_by_cli, worktree_mentions())
        sess = {}
        buckets = collections.defaultdict(lambda: dict(cpu=0.0, rss=0))
        orphans = []
        newprev, cpu_of = {}, {}
        for pid, p in procs.items():
            pc, pt = self.prev.get(pid, (None, None))
            cpu = max(0.0, (p["cpu_s"] - pc) / (now - pt) * 100) if pc is not None and now > pt else 0.0
            newprev[pid] = (p["cpu_s"], now)
            cpu_of[pid] = cpu
            o = owner.get(pid)
            if o:
                s = sess.setdefault(o[0], dict(cpu=0.0, rss=0, procs=[]))
                s["cpu"] += cpu
                s["rss"] += p["rss"]
                s["procs"].append(dict(pid=pid, label=proc_label(p["args"]), cpu=round(cpu, 1), rss=p["rss"], how=o[1],
                                       self=pid in live, args=p["args"][:400], cwd=self._cwd_cache.get(pid)))
                buckets["agents"]["cpu"] += cpu
                buckets["agents"]["rss"] += p["rss"]
            else:
                a = p["args"]
                if "Claude.app/Contents/" in a and "claude-code/" not in a:
                    k = "Claude app"
                elif any(h in a for h in SYSTEM_HINTS):
                    k = "system / security"
                else:
                    k = "other"
                    if cpu > 20 or p["rss"] > 500e6:
                        orphans.append(dict(pid=pid, label=proc_label(a), cpu=round(cpu, 1), rss=p["rss"], args=a[:300],
                                            cwd=self._cwd_cache.get(pid)))
                buckets[k]["cpu"] += cpu
                buckets[k]["rss"] += p["rss"]
        warm = bool(self.prev)
        self.prev = newprev
        if not warm:
            return
        for s in sess.values():
            s["procs"].sort(key=lambda x: (-x["cpu"], -x["rss"]))
            s["cpu"] = round(s["cpu"], 1)
        live_by_sid = {j["sessionId"]: j for j in live.values()}
        with self.lock:
            self.current = dict(t=now, ncpu=NCPU, sessions=sess, buckets=dict(buckets), orphans=sorted(orphans, key=lambda o: -o["cpu"])[:15],
                                live=live_by_sid)
            self.hist.append((now, {k: [round(v["cpu"], 1), v["rss"]] for k, v in sess.items()},
                              {k: [round(v["cpu"], 1), v["rss"]] for k, v in buckets.items()}))
        self._persist(now, sess, buckets, orphans)
        try:
            self.jvms.sample(now, procs, cpu_of, owner)
            if self.recorder:
                self.recorder.reconcile()
        except Exception:
            traceback.print_exc()

    def _persist(self, now, sess, buckets, orphans):
        minute = int(now // 60)
        if self.minute is None:
            self.minute = minute
        if minute != self.minute:
            try:
                self._flush(self.minute * 60)
            except Exception:
                traceback.print_exc()
            self.minute_acc.clear()
            self.proc_acc.clear()
            self.n_samples = 0
            self.minute = minute
        self.n_samples += 1
        for k, v in list(sess.items()) + [("@" + k, v) for k, v in buckets.items()]:
            a = self.minute_acc[k]
            a[0] += v["cpu"]
            a[1] += v["rss"]
            a[2] += 1
        for sid, v in sess.items():
            for p in v["procs"]:
                self._acc_proc(p, sid, p["how"])
        for o in orphans:
            self._acc_proc(o, None, None)

    def _acc_proc(self, p, sid, how):
        k = (p["pid"], p.get("args") or p["label"])
        a = self.proc_acc.get(k)
        if not a:
            a = self.proc_acc[k] = dict(cpu=0.0, rss=0, n=0, label=p["label"], cwd=p.get("cwd"), sid=sid, how=how, self=p.get("self"))
        a["cpu"] += p["cpu"]
        a["rss"] += p["rss"]
        a["n"] += 1

    def _flush(self, t):
        n = max(self.n_samples, 1)
        # CPU averages over the whole minute (a process alive for 10s of it counts for 10s); RSS over when it was seen
        agg = [(t, k, round(v[0] / n, 1), int(v[1] / max(v[2], 1))) for k, v in self.minute_acc.items()]
        with db() as c:
            c.executemany("INSERT OR REPLACE INTO session_minute VALUES (?,?,?,?)", [r for r in agg if not r[1].startswith("@")])
            c.executemany("INSERT OR REPLACE INTO bucket_minute VALUES (?,?,?,?)", [(r[0], r[1][1:], r[2], r[3]) for r in agg if r[1].startswith("@")])
            rows = []
            for (pid, args), a in self.proc_acc.items():
                cpu, rss = a["cpu"] / n, a["rss"] / a["n"]
                if cpu < PROC_MIN_CPU and rss < PROC_MIN_RSS and not a["self"]:
                    continue
                pk = (pid, args)
                if pk not in self.proc_ids:
                    cur = c.execute("INSERT INTO proc (pid, label, args, cwd, sid, how, first_t, last_t) VALUES (?,?,?,?,?,?,?,?)",
                                    (pid, a["label"], args, a["cwd"], a["sid"], a["how"], t, t))
                    self.proc_ids[pk] = cur.lastrowid
                else:
                    c.execute("UPDATE proc SET last_t=?, sid=COALESCE(sid, ?), how=COALESCE(how, ?), cwd=COALESCE(cwd, ?) WHERE id=?",
                              (t, a["sid"], a["how"], a["cwd"], self.proc_ids[pk]))
                rows.append((t, self.proc_ids[pk], round(cpu, 1), int(rss)))
            c.executemany("INSERT OR REPLACE INTO proc_minute VALUES (?,?,?,?)", rows)
        # forget identities of processes that are gone
        live = set(self.proc_acc)
        for pk in [k for k in self.proc_ids if k not in live]:
            del self.proc_ids[pk]
        if int(t) % 3600 == 0:
            db_prune()

    def loop(self, meta_fn):
        while True:
            try:
                self.sample(meta_fn())
            except Exception:
                traceback.print_exc()
            time.sleep(self.period)


_mentions = dict(t=0, d={})


def worktree_mentions():
    """worktree path -> [(sid, last time mentioned)], from the transcript index."""
    if time.time() - _mentions["t"] > 20:
        d = collections.defaultdict(list)
        with _index_lock:
            for e in _index.values():
                for wp, t in (e["d"].get("paths") or {}).items():
                    d[wp].append((e["d"]["sid"], t))
        _mentions.update(t=time.time(), d=dict(d))
    return _mentions["d"]


def path_owner(path, kind, sessions):
    """The session that last touched a measured directory (disk.py), or None: a scratchpad's is in its path; otherwise
    the latest of the sessions running in it, created with it as their worktree, or whose tool calls named it."""
    if kind == "scratch":
        return os.path.basename(path)
    inside = lambda p: p and (p == path or p.startswith(path + "/"))  # noqa: E731
    last = {s["sid"]: s["last"] or 0 for s in sessions}
    cands = [(s["last"] or 0, s["sid"]) for s in sessions if inside(s["cwd"])]
    cands += [(last.get(sid, 0), sid) for sid, m in meta_cached().items() if inside(m.get("worktreePath"))]
    cands += [(t, sid) for wp, ms in worktree_mentions().items() if inside(wp) for sid, t in ms]
    return max(cands)[1] if cands else None


def disk_state(sessions):
    """disk.py's state, each grower with its session. None when nothing monitors the disk (the demo export)."""
    if not _disk:
        return None
    st = _disk.state()
    known = {s["sid"] for s in sessions}
    for g in st["growers"]:
        sid = path_owner(g["path"], g["kind"], sessions)
        g["sid"] = sid if sid in known else None
    return st


def load_history(since, until=None):
    """[{t, s: {sid: [cpu, rss], "@bucket": [cpu, rss]}}] per minute, oldest first."""
    until = until or time.time() + 60
    out = collections.OrderedDict()
    with db() as c:
        for t, sid, cpu, rss in c.execute("SELECT t, sid, cpu, rss FROM session_minute WHERE t >= ? AND t < ? ORDER BY t", (since, until)):
            out.setdefault(t, {})[sid] = [cpu, rss]
        for t, b, cpu, rss in c.execute("SELECT t, bucket, cpu, rss FROM bucket_minute WHERE t >= ? AND t < ? ORDER BY t", (since, until)):
            out.setdefault(t, {})["@" + b] = [cpu, rss]
    return [dict(t=t, s=v) for t, v in sorted(out.items())]


def session_procs(sid, since=0):
    """Every recorded process of a session: identity, CPU-seconds, peaks, and a per-minute series."""
    with db() as c:
        procs = {r[0]: dict(id=r[0], pid=r[1], label=r[2], args=r[3], cwd=r[4], how=r[5], first=r[6], last=r[7], series=[])
                 for r in c.execute("SELECT id, pid, label, args, cwd, how, first_t, last_t FROM proc WHERE sid = ? AND last_t >= ?", (sid, since))}
        if procs:
            q = f"SELECT proc_id, t, cpu, rss FROM proc_minute WHERE proc_id IN ({','.join('?' * len(procs))}) AND t >= ? ORDER BY t"
            for pid, t, cpu, rss in c.execute(q, (*procs, since)):
                procs[pid]["series"].append([t, cpu, rss])
    for p in procs.values():
        ser = p["series"]
        p["cpu_s"] = round(sum(x[1] for x in ser) / 100 * 60)  # % of a core for a minute -> CPU-seconds
        p["peak_cpu"] = max((x[1] for x in ser), default=0)
        p["peak_rss"] = max((x[2] for x in ser), default=0)
    return sorted(procs.values(), key=lambda p: -p["cpu_s"])


def top_procs(t0, t1, limit=15):
    """Heaviest processes in a time window, across all sessions (and unattributed ones)."""
    with db() as c:
        rows = c.execute("""SELECT p.id, p.pid, p.label, p.sid, p.how, p.cwd, SUM(m.cpu) * 0.6 AS cpu_s, MAX(m.cpu), MAX(m.rss)
                            FROM proc_minute m JOIN proc p ON p.id = m.proc_id WHERE m.t >= ? AND m.t < ?
                            GROUP BY p.id ORDER BY cpu_s DESC LIMIT ?""", (t0, t1, limit)).fetchall()
    return [dict(id=r[0], pid=r[1], label=r[2], sid=r[3], how=r[4], cwd=r[5], cpu_s=round(r[6]), peak_cpu=r[7], peak_rss=r[8]) for r in rows]


# ---------------------------------------------------------------------------------------------
# Desktop metadata

def read_desktop_meta():
    out = {}
    for f in glob.glob(os.path.join(DESKTOP_META, "*", "*", "local_*.json")):
        try:
            j = json.load(open(f))
        except Exception:
            continue
        cli = j.get("cliSessionId")
        if not cli:
            continue
        keep = {k: j.get(k) for k in ("sessionId", "cliSessionId", "cwd", "originCwd", "worktreePath", "worktreeName", "branch",
                                      "sourceBranch", "writtenBranches", "createdAt", "lastActivityAt", "lastFocusedAt", "isArchived",
                                      "title", "prs", "postTurnSummary", "spawnedFrom", "forkedFromSessionId", "model", "effort",
                                      "lastTurnReport", "publishedArtifacts", "isStarred", "completedTurns", "scheduledTaskId",
                                      "resolvedBackgroundTaskSuggestions")}
        prev = out.get(cli)
        if not prev or (keep.get("lastActivityAt") or 0) > (prev.get("lastActivityAt") or 0):
            out[cli] = keep
    return out


# ---------------------------------------------------------------------------------------------
# GitHub

PR_FIELDS = """number title url state isDraft createdAt updatedAt mergedAt closedAt headRefName baseRefName
  reviewDecision mergeable additions deletions repository { nameWithOwner }
  comments { totalCount } reviewRequests(first:5){ nodes { requestedReviewer { ... on User { login } } } }
  commits(last:1){ nodes { commit { committedDate statusCheckRollup { state } } } }"""

_gh = dict(t=0, prs=[], err=None, login=None)
_gh_lock = threading.Lock()


def gh_search(query, pages=2):
    q = f"""query($q:String!,$after:String){{ search(query:$q, type:ISSUE, first:50, after:$after){{
      pageInfo {{ hasNextPage endCursor }} nodes {{ ... on PullRequest {{ {PR_FIELDS} }} }} }} }}"""
    nodes, after = [], None
    for _ in range(pages):
        cmd = ["gh", "api", "graphql", "-f", f"query={q}", "-f", f"q={query}"] + (["-f", f"after={after}"] if after else [])
        for attempt in range(3):  # GitHub's GraphQL search 502s intermittently
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            if not r.returncode:
                break
            time.sleep(2 * (attempt + 1))
        else:
            raise RuntimeError(f"gh: {r.stderr.strip()[:300]}")
        sr = json.loads(r.stdout)["data"]["search"]
        nodes += sr["nodes"]
        if not sr["pageInfo"]["hasNextPage"]:
            break
        after = sr["pageInfo"]["endCursor"]
    return nodes


def fetch_prs(days=45):
    since = datetime.fromtimestamp(time.time() - days * 86400, timezone.utc).strftime("%Y-%m-%d")
    nodes = gh_search("is:pr author:@me is:open archived:false sort:updated-desc", 3) + \
        gh_search(f"is:pr author:@me is:closed closed:>={since} sort:updated-desc", 2)
    prs = {}
    for n in nodes:
        if not n:
            continue
        c = (n.get("commits") or {}).get("nodes") or []
        roll = ((c[0]["commit"].get("statusCheckRollup") or {}).get("state")) if c else None
        key = f"{n['repository']['nameWithOwner']}#{n['number']}"
        prs[key] = dict(key=key, repo=n["repository"]["nameWithOwner"], lane=n["repository"]["nameWithOwner"].split("/")[1],
                        number=n["number"], title=n["title"], url=n["url"], state=n["state"], draft=n["isDraft"],
                        created=iso_to_epoch(n["createdAt"]), updated=iso_to_epoch(n["updatedAt"]),
                        merged=iso_to_epoch(n.get("mergedAt")), closed=iso_to_epoch(n.get("closedAt")),
                        head=n["headRefName"], base=n["baseRefName"], review=n.get("reviewDecision"),
                        mergeable=n.get("mergeable"), ci=roll, comments=n["comments"]["totalCount"],
                        adds=n.get("additions"), dels=n.get("deletions"),
                        last_commit=iso_to_epoch(c[0]["commit"]["committedDate"]) if c else None,
                        reviewers=[r["requestedReviewer"].get("login") for r in n["reviewRequests"]["nodes"] if r.get("requestedReviewer")])
    return list(prs.values())


def gh_loop(period=120):
    while True:
        try:
            login = _gh["login"] or run(["gh", "api", "user", "-q", ".login"], 30).strip() or None
            prs = fetch_prs()
            with _gh_lock:
                _gh.update(t=time.time(), prs=prs, err=None, login=login)
        except Exception as e:
            with _gh_lock:
                _gh["err"] = str(e)[:500]
        time.sleep(period)


# ---------------------------------------------------------------------------------------------
# Model assembly

_meta = dict(t=0, d={})


def meta_cached():
    if time.time() - _meta["t"] > 10:
        _meta.update(t=time.time(), d=read_desktop_meta())
    return _meta["d"]


def build_state(sampler):
    meta = meta_cached()
    with _index_lock:
        idx = {e["d"]["sid"]: dict(e["d"], _cfg=config_label(p)) for p, e in _index.items()}
    with sampler.lock:
        cur = dict(sampler.current)
        hist = list(sampler.hist)
    with _gh_lock:
        gh = dict(_gh)
    live = cur.get("live", {})
    jobs = read_jobs(time.time())
    sessions = []
    for sid in set(idx) | set(meta) | set(live):
        t, m, l = idx.get(sid, {}), meta.get(sid, {}), live.get(sid)
        cwd = m.get("cwd") or t.get("cwd") or (l or {}).get("cwd")
        if cwd and "/private/tmp/claude-" in cwd and "scratchpad" in cwd:
            continue  # sessions started inside another session's scratchpad: noise
        if not t.get("prompts") and not l and not m:
            continue
        load = cur["sessions"].get(sid)
        spark = [[round(h[0]), h[1].get(sid, [0, 0])[0]] for h in hist[-240:]] if load else []
        last = max(filter(None, [t.get("last"), (m.get("lastActivityAt") or 0) / 1000 or None, ((l or {}).get("updatedAt") or 0) / 1000 or None]), default=None)
        sessions.append(dict(
            sid=sid, local=m.get("sessionId"), account=t.get("_cfg") or (l or {}).get("_cfg"), title=m.get("title") or (l or {}).get("name") or t.get("title") or (t.get("first_prompt") or "")[:80] or sid[:8],
            cwd=cwd, lane=lane_of(cwd, m.get("originCwd")), repo=repo_of(m.get("originCwd")) or repo_of(cwd), branch=m.get("branch") or (t.get("branches") or [None])[0],
            branches=list(dict.fromkeys([b for b in [m.get("branch")] + (m.get("writtenBranches") or []) + (t.get("branches") or []) if b])),
            first=t.get("first") or (m.get("createdAt") or 0) / 1000 or None, last=last,
            act=t.get("act", {}), prompts=t.get("prompts", 0), out_tokens=t.get("out_tokens", 0), subagents=t.get("subagents", 0),
            first_prompt=t.get("first_prompt"), last_prompt=t.get("last_prompt"), last_prompt_t=t.get("last_prompt_t"),
            last_text=t.get("last_text"), proposals=t.get("proposals", []),
            archived=bool(m.get("isArchived")), starred=bool(m.get("isStarred")),
            summary=m.get("postTurnSummary"), report=m.get("lastTurnReport"), spawned_from=(m.get("spawnedFrom") or {}).get("sessionId"),
            meta_prs=m.get("prs") or [], artifacts=[dict(url=a.get("url"), title=a.get("title")) for a in (m.get("publishedArtifacts") or [])],
            resolved=m.get("resolvedBackgroundTaskSuggestions") or {}, model=m.get("model"), scheduled=bool(m.get("scheduledTaskId")),
            pr_mentions=t.get("pr_mentions", {}), issues=t.get("issues", {}),
            live=dict(pid=l["pid"], status=l.get("status"), waiting=l.get("waitingFor"), name=l.get("name")) if l else None,
            load=load,
            spark=spark,
            jobs=jobs.get(sid, [])[:8],
        ))
    # map local_* ids to cli ids for spawn edges
    local2cli = {s["local"]: s["sid"] for s in sessions if s["local"]}
    for s in sessions:
        s["spawned_from"] = local2cli.get(s["spawned_from"])
    # link PRs to sessions: desktop binding, then head branch == session branch in the same lane
    prs = {p["key"]: p for p in gh["prs"]}
    for s in sessions:
        keys = []
        for mp in s["meta_prs"]:
            k = f"{mp['repo']}#{mp['prNumber']}"
            keys.append(k)
            if k not in prs:
                prs[k] = dict(key=k, repo=mp["repo"], lane=mp["repo"].split("/")[1], number=mp["prNumber"], title=f"{mp['repo']}#{mp['prNumber']}",
                              url=mp["url"], state=mp.get("state"), head=mp.get("branch"), base=mp.get("baseRef"), foreign=True)
        for p in gh["prs"]:
            if p["lane"] == s["lane"] and p["head"] in s["branches"] and p["key"] not in keys:
                keys.append(p["key"])
        s["prs"] = keys
    for p in prs.values():
        p["sessions"] = [s["sid"] for s in sessions if p["key"] in s["prs"]]
    # proposals and their fates
    resolved = {}
    for s in sessions:
        resolved.update(s["resolved"])
    proposals = []
    for s in sessions:
        for p in s["proposals"]:
            proposals.append(dict(p, sid=s["sid"], lane=s["lane"], fate=resolved.get(p.get("task_id"), "unresolved")))
    return dict(now=time.time(), ncpu=NCPU, jvms=sampler.jvms.snapshot(time.time()), jvm_helper=_helper.unavailable(),
                record=sampler.recorder.state(time.time()) if sampler.recorder else None,
                asprof=bool(captures.asprof()) if sampler.recorder else False, capture_options=dict(options={k: v[1] for k, v in captures.OPTIONS.items()}, features=captures.FEATURES), claude_dirs=[os.path.basename(d).lstrip(".") for d in CLAUDE_DIRS], ui=max(os.path.getmtime(os.path.join(HERE, f)) for f in ("index.html", *STATIC)), mem_total=_memsize(), disk=disk_state(sessions), sessions=sessions, prs=list(prs.values()), proposals=proposals,
                machine=cur.get("buckets", {}), orphans=cur.get("orphans", []), gh_t=gh["t"], gh_err=gh["err"], gh_login=gh["login"],
                index_ready=_index_ready.is_set(), bucket=BUCKET,
                machine_hist=[[round(h[0]), {k: v[0] for k, v in h[2].items()},
                               sorted(([sid, v[0]] for sid, v in h[1].items() if v[0] >= 5), key=lambda x: -x[1])[:8]]
                              for h in hist[-720:]])


JOBS = os.path.join(CACHE, "jobs")


def read_jobs(now, keep=86400):
    """Long commands started with bin/bgrun, by session: what each last printed and how it ended. A job with no exit
    code whose supervisor is gone is "lost". Finished jobs drop off after a day; their files after two weeks."""
    out = {}
    for f in glob.glob(os.path.join(JOBS, "*", "*.json")):
        try:
            j = json.load(open(f))
            if j.get("exit") is not None:
                state = "done" if j["exit"] == 0 else "failed"
            else:
                try:
                    os.kill(j["supervisor"], 0)
                    state = "running"
                except (ProcessLookupError, TypeError):
                    state = "lost"
            t = j.get("end") or j.get("updated") or j["start"]
            if state != "running" and now - t > keep:
                if now - t > 14 * 86400:
                    for x in (f, j.get("log")):
                        if x and os.path.dirname(os.path.dirname(x)) == JOBS and os.path.exists(x):
                            os.remove(x)
                continue
            out.setdefault(j["sid"], []).append(dict(
                id=j["id"], label=j.get("label"), state=state, start=j["start"], end=j.get("end"), exit=j.get("exit"), pid=j.get("pid"),
                last_line=j.get("progress") or j.get("last_line") or "", last_output=j.get("last_output"), lines=j.get("lines", 0),
                cmd=" ".join(j.get("cmd") or [])[:300], cwd=j.get("cwd"), log=j.get("log")))
        except (OSError, ValueError, KeyError):
            continue
    for js in out.values():
        js.sort(key=lambda j: (j["state"] != "running", -j["start"]))
    return out


JOB_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
LOG_CHUNK = 256 << 10


def job_log(sid, jid, start=None, first=64 << 10):
    """Part of a bgrun job's log, for the drawer: its last `first` bytes when start is None, else what was written from
    byte `start` on (at most LOG_CHUNK), so a reader can follow a running job by asking again from `size`. sid and jid
    are single file names and the file must sit in the jobs directory: this reads nothing else."""
    if not (JOB_NAME.fullmatch(sid or "") and JOB_NAME.fullmatch(jid or "")):
        raise ValueError("bad job name")
    path = os.path.realpath(os.path.join(JOBS, sid, jid + ".log"))
    if os.path.dirname(os.path.dirname(path)) != os.path.realpath(JOBS):
        raise ValueError("bad job name")
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            at = max(0, size - first) if start is None else min(max(0, start), size)
            f.seek(at)
            data = f.read(LOG_CHUNK)
    except OSError:
        return None
    if start is None and at:  # begin on a whole line
        cut = data.find(b"\n") + 1
        at, data = at + cut, data[cut:]
    return dict(start=at, size=at + len(data), total=size, text=data.decode("utf-8", "replace"))


def zoom_path(q):
    """A flame graph's zoom path, from ?path=<JSON list of frame names>."""
    from urllib.parse import unquote
    try:
        p = json.loads(unquote(q.get("path", "")) or "[]")
        return [str(x) for x in p] if isinstance(p, list) else []
    except ValueError:
        return []


def jvm_labels(jvm_id, _cache={}):
    """(session title, JVM label) for the machine-wide flame graph's first two levels: JVMs of one kind merge."""
    if time.time() - _cache.get(jvm_id, (0,))[0] > 60:  # sessions get attributed late; don't keep "no session" forever
        with db() as c:
            r = c.execute("SELECT sid, label, pid FROM jvm WHERE id = ?", (jvm_id,)).fetchone()
        sid, label, pid = r or (None, "?", 0)
        m, t = meta_cached().get(sid) or {}, {}
        if sid:
            with _index_lock:
                t = next((e["d"] for e in _index.values() if e["d"]["sid"] == sid), {})
        title = m.get("title") or t.get("title") or (t.get("first_prompt") or "")[:60] or (sid[:8] if sid else "no session")
        _cache[jvm_id] = (time.time(), (title, label))  # not the pid: a session restarts its sbt server many times a week
    return _cache[jvm_id][1]


_mem = []


def _memsize():
    if not _mem:
        _mem.append(int(run(["sysctl", "-n", "hw.memsize"]).strip() or 0))
    return _mem[0]


# ---------------------------------------------------------------------------------------------
# HTTP

_helper = helper.Helper()
_captures = None  # set by serve()
_disk = None  # set by serve(): a disk.Monitor
STATIC = ("static/jvm.js", "static/profile.js", "static/flame.js", "static/captures.js", "static/activity.js", "static/demo.js", "static/keys.js", "static/disk.js", "static/jvm.css")  # scripts index.html loads; the demo export inlines them

def serve(port):
    db_init()
    sampler = Sampler()
    with db() as c:  # keep the identity of processes still running across a restart
        for pid_, pid, args in c.execute("SELECT id, pid, args FROM proc WHERE last_t >= ?", (time.time() - 600,)):
            sampler.proc_ids[(pid, args)] = pid_
    # seed the in-memory history from the persisted per-minute samples so a restart doesn't blank the charts
    for r in load_history(time.time() - sampler.hist.maxlen * sampler.period):
        sess = {k: v for k, v in r["s"].items() if not k.startswith("@")}
        buckets = {k[1:]: v for k, v in r["s"].items() if k.startswith("@")}
        sampler.hist.append((r["t"], sess, buckets))
    sampler.recorder = recording.Recorder(sampler.jvms, _helper, os.path.join(os.path.dirname(DB_FILE), "recording.json"), db)  # beside the db: a dev copy keeps its own
    sampler.recorder.stored_first()
    global _captures, _disk
    _captures = captures.Captures(db, _helper, sampler.jvms, os.path.join(os.path.dirname(DB_FILE), "captures"), sampler.recorder)
    atexit.register(sampler.recorder.stop_all)
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))  # run atexit (stop recordings) on kill, too
    threading.Thread(target=sampler.loop, args=(meta_cached,), daemon=True).start()
    threading.Thread(target=gh_loop, daemon=True).start()
    _disk = disk.Monitor(db)
    _disk.start()

    def index_loop():
        while True:
            try:
                n = refresh_index()
                if n:
                    print(f"indexed {n} transcripts")
            except Exception:
                traceback.print_exc()
            time.sleep(20)

    threading.Thread(target=index_loop, daemon=True).start()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype):
            b = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            try:
                path, _, qs = self.path.partition("?")
                q = dict(p.split("=", 1) for p in qs.split("&") if "=" in p)
                if path == "/":
                    self._send(200, open(os.path.join(HERE, "index.html")).read(), "text/html; charset=utf-8")
                elif path == "/insights":  # the retrospective: insights/README.md
                    self._send(200, open(os.path.join(HERE, "insights.html")).read(), "text/html; charset=utf-8")
                elif path == "/insights/perf":  # the perf write-up, a document of its own over the same data
                    self._send(200, open(os.path.join(HERE, "insights-perf.html")).read(), "text/html; charset=utf-8")
                elif path == "/llms.txt" or (path.startswith("/insights/") and path.endswith(".md")):
                    # the insights as text for a model to read: insights/brief.py
                    from insights import brief as B
                    from urllib.parse import unquote
                    name, md = path[len("/insights/"):-3], "text/markdown; charset=utf-8"
                    kind, _, arg = name.partition("/")
                    if path == "/llms.txt":
                        self._send(200, B.LLMS, "text/plain; charset=utf-8")
                    elif name in ("report", "perf"):
                        f = os.path.join(CACHE, "insights", name.upper() + ".md")
                        self._send(200 if os.path.exists(f) else 404, open(f).read() if os.path.exists(f) else "", md)
                    else:
                        d = B.load()
                        body = (B.brief(d) if name == "brief" else B.week(d, q.get("to")) if name == "week" else
                                dict(section=B.section, item=B.item, thread=B.thread).get(kind, lambda *_: None)(d, unquote(arg)))
                        self._send(200 if body else 404, body or "not found: see /llms.txt\n", md)
                elif path == "/api/insights":
                    f = os.path.join(CACHE, "insights", "insights.json")
                    self._send(200 if os.path.exists(f) else 404, open(f).read() if os.path.exists(f) else "{}", "application/json")
                elif path == "/api/state":
                    self._send(200, json.dumps(build_state(sampler)), "application/json")
                elif path == "/api/thread":
                    th = read_thread(q.get("sid", ""), int(q.get("limit", 60)), int(q["around"]) if q.get("around") else None)
                    self._send(200 if th else 404, json.dumps(th), "application/json")
                elif path == "/api/search":
                    from urllib.parse import unquote_plus
                    self._send(200, json.dumps(search(unquote_plus(q.get("q", "")))), "application/json")
                elif path == "/api/procs":
                    self._send(200, json.dumps(session_procs(q.get("sid", ""), float(q.get("since", 0)))), "application/json")
                elif path == "/api/job/log":
                    log = job_log(q.get("sid"), q.get("id"), int(q["from"]) if q.get("from") else None)
                    self._send(200 if log else 404, json.dumps(log), "application/json")
                elif path == "/api/top":
                    self._send(200, json.dumps(top_procs(float(q.get("t0", 0)), float(q.get("t1", time.time())), int(q.get("limit", 15)))), "application/json")
                elif path.startswith("/static/") and path[1:] in STATIC:
                    self._send(200, open(os.path.join(HERE, path[1:])).read(), ("text/css" if path.endswith(".css") else "text/javascript") + "; charset=utf-8")
                elif path == "/api/jvm":
                    self._send(200, json.dumps(jvm.history(db, int(q.get("id", 0)), float(q.get("since", time.time() - 3 * 3600)))), "application/json")
                elif path == "/api/jvm/summary":
                    pid = sampler.recorder.pid_of(int(q.get("id", 0)))
                    r = _helper.call("summary", pid=pid, since=int(float(q.get("since", 0)) * 1000), bins=int(q.get("bins", 300)))
                    self._send(200, json.dumps(r["summary"]), "application/json")
                elif path == "/api/jvm/flame":
                    pid = sampler.recorder.pid_of(int(q.get("id", 0)))
                    threads = [int(x) for x in q.get("threads", "").split(",") if x.lstrip("-").isdigit()]
                    r = _helper.call("flame", pid=pid, t0=int(float(q.get("t0", 0)) * 1000), t1=int(float(q.get("t1", 1e12)) * 1000),
                                     kind=q.get("kind", "cpu"), threads=threads, group=q.get("group") or None, reverse=q.get("reverse") == "1", path=zoom_path(q),
                                     classes=q.get("classes") == "1")
                    self._send(200, json.dumps(r["flame"]), "application/json")
                elif path == "/api/activity":
                    w = int(q.get("window", 300))
                    self._send(200, json.dumps(sampler.recorder.thread_activity(w, 150 if w <= 600 else 180)), "application/json")
                elif path == "/api/jvm/info":  # a JVM by id, running or long gone: what its full view shows once it has exited
                    with db() as c:
                        r = c.execute("SELECT id, pid, start_t, label, main, version, gc, args, sid, last_t FROM jvm WHERE id = ?", (int(q.get("id", 0)),)).fetchone()
                    if not r:
                        raise ValueError("no such JVM")
                    self._send(200, json.dumps(dict(zip(("id", "pid", "start", "label", "main", "version", "gc", "args", "sid", "last"), r))), "application/json")
                elif path == "/api/captures":
                    self._send(200, json.dumps(_captures.list(int(q["jvm"]) if q.get("jvm") else None)), "application/json")
                elif path == "/api/capture/flame":
                    self._send(200, json.dumps(_captures.flame(int(q.get("id", 0)), q.get("kind", "cpu"), q.get("reverse") == "1",
                                                               int(q["base"]) if q.get("base") else None, zoom_path(q), q.get("frames", ""),
                                                               q.get("classes") == "1", q.get("categories") == "1",
                                                               float(q["t0"]) if q.get("t0") else None, float(q["t1"]) if q.get("t1") else None,
                                                               [int(x) for x in q.get("threads", "").split(",") if x.lstrip("-").isdigit()],
                                                               q.get("group") or None)), "application/json")
                elif path == "/api/capture/summary":
                    self._send(200, json.dumps(_captures.summary(int(q.get("id", 0)), int(q.get("bins", 300)))), "application/json")
                elif path == "/api/capture/html":
                    self._send(200, _captures.html(int(q.get("id", 0)), q.get("kind", "cpu"), q.get("frames", ""), q.get("reverse") == "1"), "text/html; charset=utf-8")
                elif path == "/api/capture/file":
                    p = _captures.path(int(q.get("id", 0)))
                    data = open(p, "rb").read()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Disposition", f'attachment; filename="{os.path.basename(p)}"')
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                elif path == "/api/jvms/flame":
                    self._send(200, json.dumps(profiles.flame(db, float(q.get("t0", 0)), float(q.get("t1", time.time() + 60)), q.get("kind", "cpu"),
                                                              q.get("reverse") == "1", jvm_labels, path=zoom_path(q))), "application/json")
                elif path == "/api/load":
                    self._send(200, json.dumps(load_history(float(q.get("since", time.time() - 86400)))), "application/json")
                else:
                    self._send(404, "not found", "text/plain")
            except (ValueError, RuntimeError) as e:
                self._send(400, json.dumps(dict(error=str(e))), "application/json")
            except Exception:
                self._send(500, traceback.format_exc(), "text/plain")

        def do_POST(self):
            # Anything that touches another process is a POST with a JSON body, and only from this page: a cross-site
            # page can't send application/json without a preflight we never answer, and its Origin wouldn't match. Any
            # loopback name is accepted so a local proxy (portless: https://agentscope.localhost) can front us; browsers
            # pin *.localhost to loopback, so a DNS-rebound page can't claim one.
            origin = self.headers.get("Origin")
            host = re.sub(r"^https?://|:\d+$", "", origin or "")
            if origin and not (host in ("localhost", "127.0.0.1", "[::1]") or host.endswith(".localhost")):
                return self._send(403, "cross-origin request refused", "text/plain")
            if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                return self._send(415, "expected application/json", "text/plain")
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                if self.path == "/api/jvm/snapshot":
                    self._send(200, json.dumps(jvm.snapshot(sampler.jvms, _helper, int(body.get("id", 0)), str(body.get("kind")))), "application/json")
                elif self.path == "/api/record":
                    sampler.recorder.set(bool(body.get("on")), body.get("scope"))
                    self._send(200, json.dumps(sampler.recorder.state(time.time())), "application/json")
                elif self.path == "/api/jvm/capture":
                    cid = _captures.start(int(body.get("id", 0)), str(body.get("mode", "cpu")), int(body.get("seconds", 30)),
                                          sampler.recorder.settings["capture_depth"], body.get("opts") if isinstance(body.get("opts"), dict) else None)
                    self._send(200, json.dumps(dict(id=cid)), "application/json")
                elif self.path == "/api/capture/stop":
                    _captures.stop(int(body.get("id", 0)))
                    self._send(200, json.dumps(dict(ok=True)), "application/json")
                elif self.path == "/api/settings":
                    self._send(200, json.dumps(sampler.recorder.set_settings(**{k: body.get(k) for k in recording.DEFAULTS})), "application/json")
                elif self.path == "/api/jvm/record":
                    sampler.recorder.set_jvm(int(body.get("id", 0)), bool(body.get("on")))
                    self._send(200, json.dumps(sampler.recorder.state(time.time())), "application/json")
                else:
                    self._send(404, "not found", "text/plain")
            except (ValueError, RuntimeError) as e:
                self._send(400, json.dumps(dict(error=str(e))), "application/json")
            except Exception:
                self._send(500, json.dumps(dict(error=traceback.format_exc())), "application/json")

    print(f"agentscope on http://localhost:{port}  (reading {', '.join(CLAUDE_DIRS) or 'no Claude config dirs found'})")
    print(f"JVMs from {', '.join(sampler.jvms.dirs) or 'nowhere: no hsperfdata directory found'}")
    # socketserver listens with a backlog of 5: a page load's seven scripts and stylesheets at once overflowed it, and
    # macOS reset the extra connections (activity.js went missing, now and then, on reload)
    ThreadingHTTPServer.request_queue_size = 128
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8377)
    ap.add_argument("--db", metavar="FILE", help=f"history database (default {DB_FILE}); a scratch one keeps a dev server off your real history")
    ap.add_argument("--claude-dir", action="append", metavar="DIR",
                    help="a Claude Code config dir to read (repeatable); default: ~/.claude, $CLAUDE_CONFIG_DIR, and ~/.claude-* siblings")
    a = ap.parse_args()
    faulthandler.register(signal.SIGUSR1, all_threads=True)  # kill -USR1 <pid>: every thread's stack to the log, to see what's busy
    configure_claude_dirs(a.claude_dir)
    if a.db:
        DB_FILE = os.path.abspath(a.db)
        os.makedirs(os.path.dirname(DB_FILE), exist_ok=True)
    serve(a.port)

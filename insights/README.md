# insights: a retrospective over weeks of sessions

agentscope's main page answers "what is happening now". This answers "what happened, and what fell on the floor": which lines of work the sessions formed, what recurring friction cost, which ideas were voiced once and buried by the next prompt, what is one push from shipping, and what is dangling.

Open `http://localhost:8377/insights` once the data is built.

## Why it's shaped this way

A transcript is mostly tool output. Six weeks of sessions here was 2.7 GB, far more than any model can read, and almost none of it says how a session went. What does is small: what you typed, what the agent said at the end of each turn, what it asked or proposed, and where it was stopped, corrected or denied. So the pipeline is three passes, each cheaper to redo than the one before:

1. **Extract** (deterministic, seconds). `extract.py` reduces each transcript to a digest of a few KB and an index row; `github.py` collects the PRs, issues and repos of the same period. 2.7 GB became 4.5 MB.
2. **Read** (cheap model, parallel). One agent per ~250 KB of digests reads every digest in full and writes a card per session: goal, outcome, status, ideas and whether they were pursued, friction with a verbatim quote, last mile, loose ends, infra touched. The brief is `CARD_PROMPT.md` in the data directory. Cards carry quotes so a claim can be traced.
3. **Synthesize** (strong model, few agents). Each gets one condensed view of all the cards (threads, ideas, friction, ends, infra) and writes one part: the themes and threads with their lineage, patterns and friction, research ideas, lost ideas, last mile, loose ends, the infra map and its gaps.

`build.py` joins all of it into `insights.json`, which the page reads, and a self-contained `insights-standalone.html`.

To bring it up to date later, rerun the extract and build; sessions without a card show as unclassified until a reading pass cards them (write new batch files under `batches/`), and new thread slugs need a home in `synthesis/threads.json`. When a section of the synthesis is rewritten, keep each item's `id`: that is what its history follows.

The reading and synthesis passes are run by a Claude Code session, not by these scripts: start one in this repo and ask it to redo the retrospective for a date range.

## The page

- **Timeline × mindmap.** Time runs left to right. Themes fan out into threads; a thread is a ribbon whose thickness is the agent-active time that day, so the effort reads as a flow. Dashed curves join a thread to the one it grew out of. Diamonds are PRs. Clicking a ribbon opens its sessions, PRs, ideas (unpursued first), last mile and loose ends, each session with a link back into the Claude app.
- **The perf write-up** (`/insights/perf`, [insights-perf.html](../insights-perf.html)). A document of its own over the same data: what the compiler performance work achieved, how it was done and where the next opportunities are, typeset as an essay with three figures (where on the pipeline each change acts, the measured branch commit by commit, kind of waste against phase). Its text is `synthesis/perf_process.json`, written from a second read of the sessions for method: `perf/PROMPT.md` is the brief the readers followed over `perf/batches/*.txt`, their notes are `perf/notes/*.json`, and `perf/SYNTH.md` is the brief for merging them. `insights.report` writes the same text as `PERF.md`, and the build writes a self-contained `perf-standalone.html`.
- **During the last week.** A standup summary of the seven days up to the last day anything ran: what landed, what is in review, what is in progress and what is next, beside where the time went and the PRs merged upstream. "Copy as Markdown" gives the same thing to paste. The figures and PR lists are derived on every build; the prose is `synthesis/last_week.json`, rewritten each week from that week's cards, and the page says when it has fallen behind the data.
- **A coordinated review, written up.** A panel of its own for one large effort (first: the overnight bug hunt on Scala 2.13.x): what it found by kind, how it ran, a few of the findings, and what they say taken together, with links to its status page and PR searches. The text is `synthesis/bug_hunt.json`, which can list later waves; the sessions of its threads, their hours, the PRs opened on the fork and the ones promoted upstream are read from the data on every build.
- **As text, for a model.** The page is drawn by a script, so a session that fetches it gets nothing. `/llms.txt` says what to read instead: `/insights/brief.md` first (the story, the latest week, the themes and the top items of each section with their ids), then one section, item, thread or week at a time, each as Markdown. `python3 -m insights.brief` prints the same without the server.
- **History.** The synthesis is rewritten on a refresh, so what it said before is kept beside it: a ledger of events per item (raised, picked up, a named PR merged, dropped, resolved), earlier editions of the week summary and of a review panel, and a local git repository over both. Each card shows its line of history, "What changed" lists the events since a chosen analysis beside counts over time, and the week panel pages back through earlier weeks. [HISTORY.md](HISTORY.md) has the reasoning and the commands.
- **Since the analysis.** The items that sessions picked up after the synthesis was written, each with the sessions started for it and what those started in turn, linked back into the Claude app. The same links appear on the item's own card. They are found from prompts that paste an item ("start a session for: …"); `followups.json` in the data directory corrects what that misses.
- **Prompting suggestions.** "Rather than prompting directly for X, consider prompting for Z": reframings drawn from your own prompts and what happened next, each with the prompt to paste and the prompts it would have replaced. The text is `synthesis/prompting.json`, written by one agent over `views/prompts.md` (every prompt typed, grouped by session) with the digests for what followed.
- **Patterns, Friction points, Research ideas, Lost ideas, Last mile needed, Loose ends.** Ranked cards, each with evidence quotes that link to the session they came from.
- **Dev infra map.** What was built or leaned on, by layer, with a gap analysis: dashed red is a hole, green one that has since been filled (`gaps_filled.json`).

## Data and privacy

Everything derived lives in `~/.cache/agentscope/insights/` and none of it is committed: digests, cards and the built JSON quote your sessions. Only `gh` queries leave the machine, apart from what the reading agents send to the model you run them on.

```
python3 -m insights.extract --since 2026-10-01     # digests/ and index.json
python3 -m insights.github  --since 2026-10-01     # github.json
python3 -m insights.build                          # insights.json, insights-standalone.html
```

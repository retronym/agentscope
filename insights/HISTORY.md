# History for the insights

Every refresh used to overwrite the synthesis, so the page could not say when a friction point was first raised, whether an idea was picked up, what an earlier standup said, or how the counts moved. This keeps that history, in the data directory beside the synthesis and, like it, never committed here.

## What is kept

- **A ledger of events per item** (`history/items.jsonl`, append-only). An item is a card in one of the ranked sections or an infra gap. Each gets an `id` the first time it is seen, written back into its synthesis file, so a reworded title is still the same item. Events: `raised`, `revised`, `evidence` (more of it), `picked-up` (a session started for it), `pr-merged` and `pr-closed` (a PR it names), `filled` (an infra gap), `dropped` (gone from the synthesis), and `resolved`, `reopened` and `note`, which only a person or an agent acting for one writes.
- **Editions** of the pieces that are rewritten whole: the week summary and a review panel (`history/editions/<name>/<date>.json`). A new edition is written when the text changes.
- **A local git repository** over the synthesis, the cards and the history, committed by each build, for diffs the ledger does not carry. It has no remote.

Counts over time are not stored. Sessions carry their days and PRs their created, merged and closed times, so any day's figures are recomputed; open items per day come from the ledger.

## Why a ledger and not snapshots alone

A snapshot answers "what did the page say then". The questions asked of history are about one item across refreshes: was it acted on, did it come back. That needs identity and events; diffing titles between snapshots does not survive an agent rewording them.

## What the build derives, and what it does not

The build writes the events it can see: an item appearing, changing or going, a session started from a pasted item, a named PR merging, a gap marked filled. It does not decide that an item is resolved. A merged PR is recorded as that, and an item whose named PRs have all merged is shown as landed, but `resolved` is a judgement:

```
python3 -m insights.history resolve <id> "what settled it"
python3 -m insights.history note <id> "..."
python3 -m insights.history log [<id>]
```

A prompting suggestion may carry `match`, a list of regular expressions for the prompts it would replace; the build then counts matching prompts per week, so adoption shows as a count falling.

## Refreshing the synthesis

A refresh should emit against the ledger, not start again: give the synthesis agent the new cards and the open items (`python3 -m insights.history open`), and have it keep each item's `id` when it rewrites or extends it, add new items without one, and leave out only what it means to drop. A full re-read of every card is still worth doing now and then, since a pattern can show only across old and new together; it follows the same rule.

## Done

- Ledger, ids, editions, the local repository, the derived events and the CLI: `insights/history.py`, called from the build.
- Backfill of the analyses of 12 and 16 November, 20 November and 2 December: raised dates, follow-up sessions, merged PRs, filled gaps, three week summaries and two editions of the bug hunt.
- On the page: each card's history line and state, dropped items kept in an archive, earlier editions of the week, "What changed" since a chosen date, and counts over time.

## Future work

- Weekly prompt counts need a `match` per suggestion; only some have one.
- A resolved or dropped item still ranks where the synthesis put it; ranking could take state into account.
- The perf write-up has no editions: it is large and changes rarely, so the local repository is its history.
- An agent pass that proposes `resolved` events with evidence, for a person to accept.

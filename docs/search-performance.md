<!-- SPDX-License-Identifier: AGPL-3.0-or-later | Copyright (C) 2026 Chris Means -->
# Search quality and speed

What to expect from `search`: how often it finds the right entry, how long it
takes, and what its limits are. The numbers compare 0.19.0 with 0.18.4.

**In short:** 0.19.0 finds more of what you stored. In exchange, a single search
takes longer, about twice as long in our main test, and that time grows with
your store. Other requests wait much less while searches run. Give the database
2 CPUs if several searches run at once.

Finding entries by meaning needs an embedding provider, which is off by default:
see [Enable semantic search](deployment-guide.md#optional-enable-semantic-search).
Without one, search matches words only.

## Finding the right entry

The same queries went to both versions, on copies of the same store:

| | 0.18.4 | 0.19.0 |
|---|---|---|
| Questions in English: a right answer in the top 5 | 39 of 45 | 45 of 45 |
| The same kind of question in 4 other languages: a right answer in the top 5 | 37 of 48 | 46 of 48 |
| Keyword searches: a right answer in the top 10 | 71 of 160 | 132 of 160 |

Why it's better:

- **It compares the query with every entry.** 0.18.4 used an approximate index
  that could skip the closest entries. How many it skips changes each time the
  index is built, so 0.18.4's numbers can vary by a few.
- **Word forms match without setting `language`**, so `activated` finds
  `activate`.
- **More kinds of entry can be found by meaning**, including intentions and
  preferences.
- **If the embedding provider is down, search still answers**, matching by
  words only, and says so. If the provider is slow, a search waits up to 10
  seconds for it first.

## Speed

Typical times through the server, with `docker-compose.yaml`'s limits and 50 ms
allowed for the embedding provider to process the query. Only the database's CPU
limit changes. Each cell shows 0.18.4 → 0.19.0:

| Postgres CPU limit | One search | Ten at once: wait for each | A `get_knowledge` call while ten searches keep running |
|---|---|---|---|
| 2 (the default) | 72 → 149 ms | 637 → 441 ms | 697 → 147 ms |
| 1 | 73 → 146 ms | 625 → 803 ms | 700 → 207 ms |
| 0.5 (the default before 0.19.0) | 71 → 193 ms | 627 → 1,420 ms | 710 → 382 ms |

- **One search takes longer** because of the comparison with every entry.
- **Several at once are faster with 2 CPUs**, because 0.19.0 runs up to four side
  by side. With less, they're slower than in 0.18.4.
- **Other requests wait less while searches run.** 0.18.4 did one thing at a time,
  so another request had to wait for the searches ahead of it. The more CPU the
  database has, the bigger the gain. With nothing else running, the call takes
  about 45 ms in both versions.
- **People who share a server also share its speed.** One person's searches can
  slow down another person's requests, as in the last column. A search compares
  only that person's own entries.
- **A faster embedding provider changes the comparison.** With one that takes
  5 ms and 2 CPUs, one search went from 23 to 105 ms, and ten at once from 212 to
  392 ms each. 0.18.4 handled one search at a time, so it gained the most from a
  fast provider.

**Update your Compose file when you upgrade.** Before 0.19.0, it gave Postgres
half a CPU, and the server a tenth of a CPU and 64 MB of memory, which is too
little for either version. `AWARENESS_PG_CPUS` changes the limit for Postgres: see
the [README](../README.md#docker-compose). If Docker has only one CPU, set it to
`1` first, or Postgres won't start.

## Limits to know about

- **Search time grows with the store**, roughly in line with the number of
  entries your filters let through. Filtering by `source`, `tags` or dates
  usually makes a search faster. `get_knowledge` with `hint` compares only the
  entries on the page you ask for, so it doesn't slow down this way.
- **It depends on the database's CPU**, as the table above shows. If searches
  feel slow, check with `docker stats` which container is at its limit. 100% there
  is one CPU, so by default Postgres is at its limit at 200%, and the server at
  50%.
- **An embedding provider on the same machine can slow it down.** On one server
  running 0.19.0, the search query took about 50% longer right after Ollama had
  processed the query. The timings above used a stand-in for the provider, so they don't
  include this.
- **Postgres needs more memory as the store grows.** The Compose files give it
  256 MB, which is enough for the roughly 10,000 entries tested here. In a test
  with about 38,000 made-up entries it wasn't: searches read from disk every
  time. Raise `memory` for Postgres in your Compose file if yours is that large.
- **Searching takes more memory than before.** With ten searches running all the
  time, the server leveled off at about 270 to 340 MB, against about 105 MB for
  0.18.4. Many clients asking for large pages of large entries can need more
  ([#561](https://github.com/cmeans/mcp-awareness/issues/561)).
- **A very large store may need another approach.** The timings above stop at
  about 10,000 entries.
- **When it can search by meaning, `search` returns something even when nothing
  fits**, unless no entry passes your filters. You can set a
  [relevance cutoff](language-guide.md#marking-weak-matches), which is off by
  default, to mark weak results. It's a guide, not a guarantee: with the cutoff
  at 0.625, search said that nothing reached it for 41 of 60 questions about
  things that weren't stored. It also marked the right answer as weak for 2 of
  the 48 questions in other languages. It never drops a result.
- **Everyday questions may not get better results overall.** In a small blind
  test, each result in the top 5 got 2 points if it answered the search, 1 if it
  was on topic and 0 if it was unrelated. Of the most points possible, 16
  keyword searches went from 41% in 0.18.4 to 59%, but 16 everyday questions
  stayed about the same (45% and 42.5%).
- **Some searches still miss.** Keyword searches had no right answer in the top
  10 for 28 of 160.
- **Other requests can still wait briefly** while searches run, partly because
  the server records which entries were read
  ([#552](https://github.com/cmeans/mcp-awareness/issues/552)).

## How this was measured

- **Store:** a copy of one real store with about 9,600 entries, mostly in
  English. Yours will differ, so treat these numbers as a guide.
- **Queries:** 45 questions in English and 48 in other languages, each with a
  known right answer; 160 keyword searches, whose right answers are the entries
  containing those words; and 60 questions about things that aren't stored.
- **Blind test:** run separately, on 2026-12-21, with an earlier build of 0.19.0
  and a copy of the same store. Its 32 searches aren't among the ones above.
  Results were graded without knowing which version they came from.
- **Embedding model:** the default, `granite-embedding:278m`. Another model
  gives other results and needs its own cutoff.
- **Finding the right entry:** measured on 2026-12-28 on a workstation, with query
  embeddings made ahead of time.
- **Speed:** measured the same day over HTTP, with both versions' server images
  limited to 0.5 CPU and 512 MB, and Postgres to 256 MB. A stand-in for the
  embedding provider took a fixed 50 ms, or 5 ms where noted. Each figure is the
  middle one of three runs. For the `get_knowledge` column, ten clients each kept
  one search running, while another client asked for one entry at a time. The
  Compose files' database role bypasses row-level security, so times can differ
  where it applies.
- **Versions:** 0.18.4, and 0.19.0's code just before its release.

To time the search query on your own hardware, with made-up entries, see
[Benchmarks](../README.md#benchmarks) in the README.

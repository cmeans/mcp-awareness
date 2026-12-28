<!-- SPDX-License-Identifier: AGPL-3.0-or-later | Copyright (C) 2026 Chris Means -->
# Search quality and speed

What to expect from `search`: how often it finds the right entry, how long it
takes, and what its limits are. The numbers compare 0.19.0 with 0.18.4.

**In short:** 0.19.0 finds more of what you stored, and other requests wait
much less while it searches. In exchange, a single search takes longer, and that
time grows with your store.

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

Median times, with the database limited to 2 CPUs and 50 ms allowed for the
embedding provider to process the query:

| | 0.18.4 | 0.19.0 |
|---|---|---|
| One search | 77 ms | 139 ms |
| Ten searches at once: wait for each | 436 ms | 348 ms |
| Ten searches at once: how long the server's other requests wait | 778 ms | 78 ms |

One search is slower because of the comparison with every entry. With 2 CPUs,
0.19.0 makes up for that when several searches arrive at once, by running up to
four side by side.

**With less CPU, several searches at once are slower than in 0.18.4.** The
second test used the Compose files' Postgres settings, and changed only the CPU
limit. Each cell shows 0.18.4 → 0.19.0:

| Postgres CPU limit | One search | Ten at once: wait for each | Ten at once: how long other requests wait |
|---|---|---|---|
| 2 (the default) | 68 → 161 ms | 376 → 379 ms | 666 → 102 ms |
| 1 | 70 → 167 ms | 379 → 754 ms | 676 → 197 ms |
| 0.5 (the default before 0.19.0) | 66 → 202 ms | 364 → 1,584 ms | 651 → 423 ms |

Compose files from before 0.19.0 still have the 0.5 limit, so update yours when
you upgrade. `AWARENESS_PG_CPUS` changes it: see the
[README](../README.md#docker-compose). If Docker has only one CPU, set it to `1`
first, or Postgres won't start.

## Limits to know about

- **Search time grows with the store**, roughly in line with the number of
  entries your filters let through. Filtering by `source`, `tags` or dates
  usually makes a search faster. `get_knowledge` with `hint` compares only the
  entries on the page you ask for, so it doesn't slow down this way.
- **It depends on the database's CPU**, as the table above shows. If searches
  feel slow, give Postgres more.
- **A very large store may need another approach.** These tests stop at about
  10,000 entries.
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
- **Other requests can still wait briefly**, mostly while the server records
  which entries were read
  ([#552](https://github.com/cmeans/mcp-awareness/issues/552)).

## How this was measured

- **Store:** a copy of one real store with about 9,600 entries, mostly in
  English. Yours will differ, so treat these numbers as a guide.
- **Queries:** 45 questions in English and 48 in other languages, each with a
  known right answer; 160 keyword searches, whose right answers are the entries
  containing those words; and 60 questions about things that aren't stored.
- **Blind test:** run separately, on 2026-12-21, with an earlier build of 0.19.0
  and a copy of the same store. Its 32 searches aren't among the ones above.
  They were written before seeing any results, and graded without knowing which
  version each result came from.
- **Embedding model:** the default, `granite-embedding:278m`. Another model
  gives other results and needs its own cutoff.
- **Setup:** measured on 2026-12-28 on a workstation. The query embeddings were
  made ahead of time, and a fixed 50 ms stood in for the provider in the speed
  tests. The database role differed: row-level security applied to it in the
  first speed test and in the test of which entries are found. The Compose files'
  own role, used in the second speed test, bypasses it.
- **Runs:** the 0.5 CPU row averages two runs. The other rows are one run each.
- **Versions:** 0.18.4, and 0.19.0's code just before its release.

To time the search query on your own hardware, with made-up entries, see
[Benchmarks](../README.md#benchmarks) in the README.

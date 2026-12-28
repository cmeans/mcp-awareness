<!-- SPDX-License-Identifier: AGPL-3.0-or-later | Copyright (C) 2026 Chris Means -->
# Search quality and speed

What to expect from `search`: how often it finds the right entry, how long it
takes, and what its limits are. The numbers compare 0.19.0 with 0.18.4.

**In short:** 0.19.0 finds more of what you stored and doesn't freeze the
server while it searches. In exchange, a single search takes longer, and that
time grows with your store.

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
  words only, and says so.

## Speed

Median times, with the database limited to 2 CPUs and 50 ms allowed for the
embedding provider to process the query:

| | 0.18.4 | 0.19.0 |
|---|---|---|
| One search | 77 ms | 139 ms |
| Ten searches at once: wait for each | 436 ms | 348 ms |
| Ten searches at once: how long the server's other requests wait | 778 ms | 78 ms |

One search is slower because of the comparison with every entry. Ten at once
are faster because 0.19.0 runs up to four searches side by side, while other
requests carry on.

## Limits to know about

- **Search time grows with the store**, roughly in line with the number of
  entries your filters let through. Filtering by `source`, `tags` or dates
  usually makes a search faster. `get_knowledge` with `hint` compares only the
  entries on the page you ask for, so it doesn't slow down this way.
- **It depends on the database's CPU.** `docker-compose.yaml` limits Postgres
  to half a CPU. In an earlier test with 10,000 made-up entries, that limit
  took the search query from about 40 ms to about 85 ms, and to 300-400 ms with
  five searches at once. Raise the limit if searches feel slow.
- **A very large store may need another approach.** These tests stop at about
  10,000 entries.
- **`search` returns something even when nothing fits**, unless no entry passes
  your filters. A [relevance cutoff](language-guide.md#marking-weak-matches)
  marks weak results. It's a guide, not a guarantee: with the cutoff at 0.625,
  search said that nothing reached it for 41 of 60 questions about things that
  weren't stored. It also marked the right answer as weak for 2 of the 48
  questions in other languages. It never drops a result.
- **Some searches still miss.** Keyword searches had no right answer in the top
  10 for 28 of 160.
- **Other requests can still wait briefly**, mostly while the server records
  which entries a search returned
  ([#552](https://github.com/cmeans/mcp-awareness/issues/552)).

## How this was measured

- **Store:** a copy of one real store with about 9,600 entries, mostly in
  English. Yours will differ, so treat these numbers as a guide.
- **Queries:** 45 questions in English and 48 in other languages, each with a
  known right answer; 160 keyword searches, whose right answers are the entries
  containing those words; and 60 questions about things that aren't stored.
- **Embedding model:** the default, `granite-embedding:278m`. Another model
  gives other results and needs its own cutoff.
- **Setup:** measured on 2026-12-28 on a workstation. Row-level security
  applied to the database role, as it should in production. The query
  embeddings were made ahead of time, and a fixed 50 ms stood in for the
  provider in the speed test.
- **Versions:** 0.18.4, and 0.19.0's code just before its release.

To measure your own setup, see [Benchmarks](../README.md#benchmarks) in the
README.

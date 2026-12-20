/* name: semantic_search */
/* mode: templated */
/* Hybrid retrieval: fuse vector (exact scan) and lexical (FTS/GIN) results via
   Reciprocal Rank Fusion (k=60).  Either branch may be empty — an empty
   branch contributes zero rows to the UNION ALL, so the query gracefully
   degrades to vector-only or FTS-only depending on what's available.
   The vector branch scans exactly, on purpose: "+ 0" keeps the planner off the
   HNSW index.  An HNSW scan is approximate and applies the filters only after it
   has picked about hnsw.ef_search candidates, so it dropped the closest entries
   and sometimes returned no rows at all (#426).  The cost usually grows with the
   number of embeddings that pass the filters.
   The lexical branch parses the query once per language, because a tsv holds
   words stemmed in its own entry's language (#427).  queries holds one parsed
   query per language among the owner's entries, so that each can use the GIN
   index; calling plainto_tsquery(e.language, ...) per row could not.  An
   explicit query_language replaces the entry's language in every one.
   Each branch keeps its branch_limit best rows: at least 50, and at least the
   caller's limit, so a page can fill from one branch alone (#428).  The floor
   of 50 keeps the gate's counts (removed, removed_word_matches) covering the
   same candidates for small pages as they did before.
   {{where}} — conditional WHERE clauses (e.owner_id, e.deleted IS NULL,
               optionally AND e.type/source/tags/updated/id filters)
   Params (positional):
     1: query_vector (vector_hits distance; NULL = words only, no vector branch)
     2: model        (embedding model name)
     3: [...filter params from {{where}}, for vector_hits]
     4: branch_limit (rows the vector branch keeps)
     5: query_language (regconfig for plainto_tsquery; NULL = each entry's own)
     6: query_text     (text for plainto_tsquery)
     7: owner_id       (languages to parse the query in)
     8: [...filter params from {{where}}, for lexical_hits]
     9: branch_limit (rows the lexical branch keeps)
    10: query_vector (cosine of each hit)
    11: model        (embedding model name)
    12: min_cosine   (NULL = no gate)
    13: min_cosine
    14: limit
   Each hit carries its raw cosine, whichever branch found it; it's NULL if the
   entry has no embedding for the model.  It's rounded here, so the score a
   caller sees is the one the gate compares.  With min_cosine, hits that pass sort
   first, so the limit can't be used up by hits that don't.  Those still come
   back if there's room (passes = false), for the caller to drop: without them,
   an empty result couldn't say how many were removed, or how many of those
   the lexical branch had found.
*/
WITH vector_hits AS (
  SELECT id, ROW_NUMBER() OVER (ORDER BY distance) AS rnk
  FROM (
    SELECT e.id, (emb.embedding <=> %s::vector) + 0 AS distance
    FROM entries e
    JOIN embeddings emb ON e.id = emb.entry_id AND emb.model = %s
    WHERE {where}
  ) d
  WHERE distance IS NOT NULL
  ORDER BY distance
  LIMIT %s
),
queries AS MATERIALIZED (
  SELECT language, plainto_tsquery(COALESCE(%s::regconfig, language), %s) AS q
  FROM (SELECT DISTINCT language FROM entries WHERE owner_id = %s) l
),
lexical_hits AS (
  SELECT e.id, ROW_NUMBER() OVER (ORDER BY ts_rank_cd(e.tsv, queries.q) DESC) AS rnk
  FROM queries JOIN entries e ON e.language = queries.language AND e.tsv @@ queries.q
  WHERE {where}
  ORDER BY ts_rank_cd(e.tsv, queries.q) DESC
  LIMIT %s
),
fused AS (
  SELECT id, SUM(1.0 / (60 + rnk)) AS score, BOOL_OR(lexical) AS lexical
  FROM (
    SELECT id, rnk, false AS lexical FROM vector_hits
    UNION ALL
    SELECT id, rnk, true FROM lexical_hits
  ) r
  GROUP BY id
),
scored AS (
  SELECT f.id, f.score, f.lexical,
         ROUND(NULLIF(1 - (emb.embedding <=> %s::vector), 'NaN'::float8)::numeric, 4)::float8
           AS cosine
  FROM fused f LEFT JOIN embeddings emb ON emb.entry_id = f.id AND emb.model = %s
),
gated AS (
  SELECT id, score, lexical, cosine,
         %s::float8 IS NULL OR COALESCE(cosine >= %s::float8, false) AS passes
  FROM scored
),
counted AS (
  SELECT id, score, cosine, passes,
         COUNT(*) FILTER (WHERE NOT passes) OVER () AS removed,
         MAX(cosine) FILTER (WHERE NOT passes) OVER () AS best_removed,
         COUNT(*) FILTER (WHERE NOT passes AND lexical) OVER () AS removed_word_matches
  FROM gated
)
SELECT e.*, c.score AS similarity, c.cosine, c.passes, c.removed, c.best_removed,
       c.removed_word_matches
FROM counted c JOIN entries e ON e.id = c.id
ORDER BY c.passes DESC, c.score DESC
LIMIT %s

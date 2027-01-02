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
   Only the query vector is checked for NULL (a stored one can't be): a condition
   on distance would make Postgres read every vector and compute its distance twice.
   The lexical branch parses the query once per language, because a tsv holds
   words stemmed in its own entry's language (#427).  queries holds one parsed
   query per language among the owner's entries, so that each can use the GIN
   index; calling plainto_tsquery(e.language, ...) per row could not.  An
   explicit query_language replaces the entry's language in every one.
   Each branch keeps its branch_limit best rows: at least 50, and at least the
   caller's limit, so a page can fill from one branch alone (#428).
   {{where}} — conditional WHERE clauses (e.owner_id, e.deleted IS NULL,
               optionally AND e.type/source/tags/updated/id/expires filters)
   Params (positional):
     1: query_vector (vector_hits distance; NULL = words only, no vector branch)
     2: model        (embedding model name)
     3: query_vector (NULL check)
     4: [...filter params from {{where}}, for vector_hits]
     5: branch_limit (rows the vector branch keeps)
     6: query_language (regconfig for plainto_tsquery; NULL = each entry's own)
     7: query_text     (text for plainto_tsquery)
     8: owner_id       (languages to parse the query in)
     9: [...filter params from {{where}}, for lexical_hits]
    10: branch_limit (rows the lexical branch keeps)
    11: query_vector (cosine of each hit)
    12: model        (embedding model name)
    13: limit
   Each hit carries its raw cosine, whichever branch found it; it's NULL if the
   entry has no embedding for the model.  It's rounded here, so the score a
   caller sees is the one a relevance cutoff is compared with.  best_cosine is
   the highest cosine among all the candidates, not only the rows returned, so a
   caller can tell whether any reached a cutoff past the limit.
   word_match is true for a hit that contains every word of the query: one the
   lexical branch kept, or one past its limit that the vector branch found;
   any_word_match says whether any candidate is one.
*/
WITH vector_hits AS (
  SELECT id, ROW_NUMBER() OVER (ORDER BY distance) AS rnk
  FROM (
    SELECT e.id, (emb.embedding <=> %s::vector) + 0 AS distance
    FROM entries e
    JOIN embeddings emb ON e.id = emb.entry_id AND emb.model = %s
    WHERE %s::vector IS NOT NULL AND {where}
  ) d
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
  SELECT id, SUM(1.0 / (60 + rnk)) AS score, BOOL_OR(lexical) AS word_match
  FROM (
    SELECT id, rnk, false AS lexical FROM vector_hits
    UNION ALL
    SELECT id, rnk, true FROM lexical_hits
  ) r
  GROUP BY id
),
scored AS (
  SELECT f.id, f.score, f.word_match,
         ROUND(NULLIF(1 - (emb.embedding <=> %s::vector), 'NaN'::float8)::numeric, 4)::float8
           AS cosine
  FROM fused f LEFT JOIN embeddings emb ON emb.entry_id = f.id AND emb.model = %s
)
SELECT e.id, e.type, e.source, e.tags, e.created, e.updated, e.expires,
       e.logical_key, e.language, e.created_by, e.updated_by,
       e.data - 'changelog' AS data, c.score AS similarity, c.cosine, w.word_match,
       MAX(c.cosine) OVER () AS best_cosine, BOOL_OR(w.word_match) OVER () AS any_word_match
FROM scored c JOIN entries e ON e.id = c.id
CROSS JOIN LATERAL (
  SELECT c.word_match OR EXISTS (
    SELECT 1 FROM queries qq WHERE qq.language = e.language AND e.tsv @@ qq.q
  ) AS word_match
) w
ORDER BY c.score DESC
LIMIT %s

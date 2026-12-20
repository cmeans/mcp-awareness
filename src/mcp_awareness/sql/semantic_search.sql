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
   {{where}} — conditional WHERE clauses (e.owner_id, e.deleted IS NULL,
               optionally AND e.type/source/tags/updated filters)
   Params (positional):
     1: query_vector (vector_hits distance)
     2: model        (embedding model name)
     3: [...filter params from {{where}}, for vector_hits]
     4: query_language (regconfig for plainto_tsquery)
     5: query_text     (text for plainto_tsquery)
     6: [...filter params from {{where}}, for lexical_hits]
     7: limit
*/
WITH vector_hits AS (
  SELECT id, ROW_NUMBER() OVER (ORDER BY distance) AS rnk
  FROM (
    SELECT e.id, (emb.embedding <=> %s::vector) + 0 AS distance
    FROM entries e
    JOIN embeddings emb ON e.id = emb.entry_id AND emb.model = %s
    WHERE {where}
  ) d
  ORDER BY distance
  LIMIT 50
),
lexical_hits AS (
  SELECT e.id, ROW_NUMBER() OVER (ORDER BY ts_rank_cd(e.tsv, q) DESC) AS rnk
  FROM entries e, plainto_tsquery(%s::regconfig, %s) q
  WHERE e.tsv @@ q AND {where}
  ORDER BY ts_rank_cd(e.tsv, q) DESC
  LIMIT 50
),
fused AS (
  SELECT id, SUM(1.0 / (60 + rnk)) AS score
  FROM (
    SELECT id, rnk FROM vector_hits
    UNION ALL
    SELECT id, rnk FROM lexical_hits
  ) r
  GROUP BY id
)
SELECT e.*, f.score AS similarity
FROM fused f JOIN entries e ON e.id = f.id
ORDER BY f.score DESC
LIMIT %s

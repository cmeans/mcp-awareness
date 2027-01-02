/* name: get_stale_embeddings */
/* mode: literal */
/* One page of the entries with an embedding for a model, along with its text_hash.
   Python-side compares emb_text_hash against the current content hash
   to identify stale embeddings that need re-generation.
   Pages run in ID order; pass the last ID of one page to get the next.
   Params: model, owner_id, last ID seen ('' for the first page), page size
*/
SELECT id, type, source, tags, created, updated, expires, logical_key, language, created_by, updated_by,
       data - 'changelog' AS data, emb_text_hash
FROM (
  SELECT e.*, emb.text_hash AS emb_text_hash
  FROM entries e JOIN embeddings emb ON e.id = emb.entry_id AND emb.model = %s
  WHERE e.owner_id = %s AND e.deleted IS NULL AND e.id > %s
  ORDER BY e.id LIMIT %s
) page
ORDER BY id

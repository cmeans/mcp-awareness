/* name: get_unread */
/* mode: templated */
/* Get entries with zero reads, optionally scoped to reads since a timestamp.
   {{since_clause}} — AND t.last_read >= (since) when provided, else empty
   {{limit_clause}} — LIMIT clause when limit is provided, else empty
   Params: owner_id, [since], [limit]
*/
SELECT id, type, source, tags, created, updated, expires, logical_key, language, created_by, updated_by,
       data - 'changelog' AS data
FROM (
  SELECT e.* FROM entries e WHERE e.owner_id = %s AND e.deleted IS NULL
  AND NOT EXISTS (SELECT 1 FROM read_totals t WHERE t.entry_id = e.id AND t.owner_id = e.owner_id {since_clause})
  ORDER BY e.created DESC{limit_clause}
) page
ORDER BY created DESC

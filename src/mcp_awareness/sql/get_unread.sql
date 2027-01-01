/* name: get_unread */
/* mode: templated */
/* Get entries with zero reads, optionally scoped to reads since a timestamp.
   {{since_clause}} — AND t.last_read >= (since) when provided, else empty
   {{limit_clause}} — LIMIT clause when limit is provided, else empty
   Params: owner_id, [since], [limit]
*/
SELECT e.id, e.type, e.source, e.tags, e.created, e.updated, e.expires,
       e.logical_key, e.language, e.created_by, e.updated_by,
       e.data - 'changelog' AS data
FROM entries e WHERE e.owner_id = %s AND e.deleted IS NULL AND NOT EXISTS (SELECT 1 FROM read_totals t WHERE t.entry_id = e.id AND t.owner_id = e.owner_id {since_clause}) ORDER BY e.created DESC{limit_clause}

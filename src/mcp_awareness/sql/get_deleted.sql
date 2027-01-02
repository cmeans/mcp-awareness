/* name: get_deleted */
/* mode: templated */
/* Get soft-deleted entries from the trash with optional filters and pagination.
   {{data}} — data without its change history, or data_with_history (see query_entries.sql)
   {{where}} — conditional WHERE clauses built by caller (owner_id, deleted IS NOT NULL, optionally since)
   {{limit_clause}} — LIMIT and/or OFFSET clause appended when provided
   Params: owner_id, [since], [limit], [offset]
*/
SELECT id, type, source, tags, created, updated, expires, logical_key, language, created_by, updated_by, {data} AS data
FROM (
  SELECT * FROM entries WHERE {where} ORDER BY deleted DESC{limit_clause}
) page
ORDER BY deleted DESC

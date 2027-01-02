/* name: _query_entries */
/* mode: templated */
/* Select entries with dynamic owner, filter, ordering, and pagination.
   {{data}} — data without its change history, or data_with_history. The history holds every
   old version of the text, so loading it only to drop it can take many times the memory and
   time (#561).
   Outside the subquery, so that only the rows of the page are unpacked for it, not
   every row that matches
   {{where}} — conditional WHERE clauses built by caller from optional filters
   {{order_by}} — ORDER BY clause, default "updated DESC"
   {{limit_clause}} — LIMIT and/or OFFSET clause appended when provided
   Params: owner_id, ...filter params from {{where}}, [limit], [offset]
*/
SELECT id, type, source, tags, created, updated, expires, logical_key, language, created_by, updated_by, {data} AS data
FROM (
  SELECT * FROM entries WHERE owner_id = %s AND deleted IS NULL AND ({where})
  ORDER BY {order_by}{limit_clause}
) page
ORDER BY {order_by}

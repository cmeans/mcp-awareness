/* name: find_deleted_schema */
/* mode: literal */
/* The caller's schema with this logical_key that was deleted last.
   Params: owner_id, logical_key
*/
SELECT id FROM entries
WHERE owner_id = %s AND type = 'schema' AND logical_key = %s AND deleted IS NOT NULL
ORDER BY deleted DESC
LIMIT 1

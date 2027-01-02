/* name: get_all_patterns */
/* mode: literal */
/* Get all pattern entries.
   Params: owner_id, type
*/
SELECT id, type, source, tags, created, updated, expires, logical_key, language, created_by, updated_by,
       data - 'changelog' AS data
FROM entries
WHERE owner_id = %s AND type = %s AND deleted IS NULL
ORDER BY COALESCE(updated, created) DESC

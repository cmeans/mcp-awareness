/* name: restore_by_id */
/* mode: literal */
/* Restore a soft-deleted entry by ID and clear its deleted timestamp. It gets back the
   expires value in data._original_expires, unless that has passed: then it has none, or
   the next cleanup would delete it for good.
   Params: owner_id, id
*/
UPDATE entries SET deleted = NULL,
 expires = CASE WHEN (data->>'_original_expires')::timestamptz > now()
   THEN (data->>'_original_expires')::timestamptz END,
 data = data - '_original_expires'
 WHERE owner_id = %s AND id = %s AND deleted IS NOT NULL

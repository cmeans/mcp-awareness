/* name: restore_entries */
/* mode: literal */
/* Restore soft-deleted entries and clear their deleted timestamp. Each gets back the
   expires value in data._original_expires, unless that has passed: then it has none, or
   the next cleanup would delete it for good.
   Params: owner_id, ids (array)
*/
UPDATE entries SET deleted = NULL,
 expires = CASE WHEN (data->>'_original_expires')::timestamptz > now()
   THEN (data->>'_original_expires')::timestamptz END,
 data = data - '_original_expires'
 WHERE owner_id = %s AND id = ANY(%s) AND deleted IS NOT NULL
RETURNING id

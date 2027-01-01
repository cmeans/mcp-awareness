/* name: find_by_logical_key */
/* mode: literal */
/* The entry, not deleted, that has this source and logical_key.
   Params: owner_id, source, logical_key
*/
SELECT id FROM entries
WHERE owner_id = %s AND source = %s AND logical_key = %s AND deleted IS NULL

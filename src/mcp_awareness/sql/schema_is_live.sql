/* name: schema_is_live */
/* mode: literal */
/* Check that a schema entry hasn't been deleted since content was validated
   against it: the caller's own, or a shared _system one.
   Params: id, owner_id
*/
SELECT 1 FROM entries
WHERE id = %s
  AND type = 'schema'
  AND owner_id IN (%s, '_system')
  AND deleted IS NULL

/* name: schema_is_live */
/* mode: literal */
/* Check that a schema entry hasn't been deleted since content was validated
   against it. By ID, so it works for a shared _system schema too.
   Params: id
*/
SELECT 1 FROM entries WHERE id = %s AND type = 'schema' AND deleted IS NULL

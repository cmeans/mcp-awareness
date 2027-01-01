/* name: find_existing_ids */
/* mode: literal */
/* Which of these IDs are the owner's entries, those in the trash included.
   Params: owner_id, ids (text[])
*/
SELECT id FROM entries WHERE owner_id = %s AND id = ANY(%s)
